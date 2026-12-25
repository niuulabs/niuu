"""LEX-3081 review round 2: the lead's fix round.

Every screen here is derived from a 2.1.331 capture (`claude-2-1-331-*`) and says how.
"""

from __future__ import annotations

import asyncio

import pytest

from skuld.control_errors import ControlRecoveryError, NativeControlDismissError
from skuld.transports.tmux_interactive import (
    DISMISS_BY_OPERATOR,
    DISMISS_SUPERSEDED,
    TmuxInteractiveTransport,
)
from tests.test_skuld.test_question_menus_never_block import COLOUR, Session, screen
from tests.test_skuld.test_question_menus_never_block_r2 import _generic_card
from tests.test_skuld.test_question_never_holds import COMPOSER
from tests.test_skuld.test_tmux_interactive_transport import _ask_user_questions

T = TmuxInteractiveTransport


def yes_no_page(*, tabs: bool = True) -> str:
    """Derived from s00: a question whose options are Yes and No (without the tab bar,
    the single-question shape)."""
    page = (
        screen("s00-initial")
        .replace("1. Red", "1. Yes")
        .replace("Red bike", "Yes please")
        .replace("2. Blue", "2. No")
        .replace("Blue bike", "No thanks")
    )
    return page if tabs else "\n".join(page.splitlines()[1:])


def rewrapped(command_lines: list[str]) -> str:
    """Derived from p00: the same dialog for a long command, as wrapped at one width."""
    return screen("p00-permission").replace(
        " rm -r alpha\n", "".join(f" {line}\n" for line in command_lines)
    )


LONG = "rm -r alpha/" + "x" * 30
WIDE = rewrapped([f"{LONG}/y and/z"])
NARROW = rewrapped([LONG, "/y and/z"])  # A mid-word wrap.
NARROWER = rewrapped([LONG, "/y", "and/z"])  # And a wrap at the space.


# -- 1. A Yes/No question page is a question, not a permission (Codex P2) ----------------


def test_a_yes_no_question_page_keeps_its_custom_row_out_of_the_options():
    for page in (yes_no_page(), yes_no_page(tabs=False)):
        menu = T._generic_menu(page)
        assert menu is not None
        labels = [option["label"] for option in menu["question"]["options"]]
        assert labels == ["Yes", "No", "Chat about this"]  # Never "Type something."
        assert menu["question"]["question"] == COLOUR
    # A real permission dialog still reads as one: its whole dialog, all its rows.
    permission = T._generic_menu(screen("p00-permission"))
    assert permission["question"]["question"].endswith("rm -r alpha\nDo you want to proceed?")
    assert len(permission["question"]["options"]) == 4


# -- 2. An unreadable capture during the Esc hold proves nothing (Opus M1, Codex P2) -----


async def test_an_unreadable_capture_during_the_esc_hold_proves_nothing(tmp_path):
    # One capture fails in the middle of the hold: the menu is still up, so Esc is sent.
    async with Session(tmp_path) as s:
        card = await _generic_card(s, screen("s00-initial"))
        s.transport._menu_render_wait_s = 0.3
        s.transport._menu_poll_step_s = 0.01
        captures = s.transport._capture_pane_text
        seen: list[str] = []

        async def one_blank(*args, **kwargs):
            seen.append("capture")
            return "" if len(seen) == 3 else await captures(*args, **kwargs)

        s.transport._capture_pane_text = one_blank
        s.transport.react("Escape", s.shows(COMPOSER))
        closed = await s.transport.dismiss_native_control(
            card["request_id"], dismissed_by="operator-1"
        )
        assert s.keys() == ["Escape"] and closed["dismiss_reason"] == DISMISS_BY_OPERATOR
        assert "Esc closed its menu" in closed["dismiss_detail"]
        assert "operator_dismiss.answered_first" not in s.transport.list_native_controls()["counts"]
    # The screen cannot be read for the rest of the hold: no key, and the card stays.
    async with Session(tmp_path) as s:
        card = await _generic_card(s, screen("s00-initial"))
        rid = card["request_id"]
        s.transport._menu_render_wait_s = 0.05
        s.transport._menu_poll_step_s = 0.01
        captures = s.transport._capture_pane_text
        seen = []

        async def unreadable_after_first_look(*args, **kwargs):
            seen.append("capture")
            return "" if len(seen) > 1 else await captures(*args, **kwargs)

        s.transport._capture_pane_text = unreadable_after_first_look
        with pytest.raises(NativeControlDismissError, match="could not be read before Esc"):
            await s.transport.dismiss_native_control(rid, dismissed_by="operator-1")
        assert s.keys() == [] and s.resolved() == []
        assert rid in s.transport._pending_tty_prompts
        counts = s.transport.list_native_controls()["counts"]
        assert "operator_dismiss.answered_first" not in counts
        assert counts["operator_dismiss.unreadable"] == 1


# -- 3. A pane resize re-wraps a permission dialog: the same menu (Opus L1) --------------


async def test_a_rewrapped_permission_dialog_is_the_same_menu_and_its_card_stays(tmp_path):
    async with Session(tmp_path) as s:
        card = await _generic_card(s, WIDE)
        rid = card["request_id"]
        s.transport.capture_stdout = NARROW  # The pane was resized.
        for _ in range(4):
            await s.transport.sweep_native_controls()
        assert s.resolved() == [] and list(s.transport._pending_tty_prompts) == [rid]
        assert [c["request_id"] for c in _ask_user_questions(s.events)] == [rid]
        # The card answers the re-wrapped menu.
        s.transport.react("4", s.shows(COMPOSER))
        await s.transport.send_control(
            "ask_user_answer", request_id=rid, answers=[{"answer": "No"}]
        )
        assert s.keys() == ["4"]
        [receipt] = s.resolved()
        assert receipt["accepted"] is True and receipt["decision"] == "No"
    wide, narrow, narrower = (T._generic_menu(text) for text in (WIDE, NARROW, NARROWER))
    assert T._same_menu(wide["signature"], narrow["signature"])
    assert T._same_menu(wide["signature"], narrower["signature"])
    assert T._same_menu(narrow["signature"], narrower["signature"])
    # A space moved or dropped is another command, wrapped or not.
    for other in (f"{LONG}/y an d/z", f"{LONG}/yand/z"):
        assert not T._same_menu(wide["signature"], T._generic_menu(rewrapped([other]))["signature"])


# -- 4. A hook closing the card during the replaced-menu recovery (Opus L2) --------------


async def test_a_hook_closing_an_uncertain_card_during_its_recovery_breaks_no_sweep(tmp_path):
    async with Session(tmp_path) as s:
        card = await _generic_card(s, screen("s00-initial"))
        rid = card["request_id"]
        s.transport._pending_tty_prompts[rid]["answer_uncertain"] = True
        s.transport.capture_stdout = screen("s03-size")  # Another menu is on screen.
        captures = s.transport._capture_pane_text
        hook: list[asyncio.Task] = []

        async def hook_arrives_during_the_recheck(*args, **kwargs):
            if not hook:
                # Claude's hook lands while the recovery waits to look again.
                hook.append(asyncio.create_task(s.transport._retire_generic_cards()))
            return await captures(*args, **kwargs)

        s.transport._capture_pane_text = hook_arrives_during_the_recheck
        await s.transport.sweep_native_controls()
        await hook[0]
        [receipt] = s.resolved()
        assert receipt["request_id"] == rid and receipt["dismiss_reason"] == DISMISS_SUPERSEDED
        assert "uncertain.replaced" not in s.transport.list_native_controls()["counts"]
        assert s.keys() == []


# -- 5. One readable capture of the menu gone is not yet proof (Opus N1) -----------------


async def test_one_capture_of_the_menu_gone_does_not_prove_a_generic_answer(tmp_path):
    async with Session(tmp_path) as s:
        card = await _generic_card(s, screen("s00-initial"))
        rid = card["request_id"]
        s.transport._question_result_wait_s = 0.1
        s.transport._menu_poll_step_s = 0.01
        captures = s.transport._capture_pane_text
        after_key: list[str] = []

        async def menu_flickers_then_stays(*args, **kwargs):
            if s.keys():
                after_key.append("capture")
                # One frame of the composer while Claude redraws; the menu is still up.
                s.transport.capture_stdout = (
                    COMPOSER if len(after_key) == 1 else screen("s00-initial")
                )
            return await captures(*args, **kwargs)

        s.transport._capture_pane_text = menu_flickers_then_stays
        with pytest.raises(ControlRecoveryError, match="did not show the menu closing"):
            await s.transport.send_control(
                "ask_user_answer", request_id=rid, answers=[{"answer": "Blue"}]
            )
        assert s.keys() == ["2"] and s.resolved() == []
        assert rid in s.transport._pending_tty_prompts
