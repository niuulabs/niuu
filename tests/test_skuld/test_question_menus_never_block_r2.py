"""LEX-3081 review round 1: the cards Skuld builds from the screen, and recovery.

The ``claude-2-1-331-p00-permission`` and ``-s20-midword-typed`` screens were captured
from Claude Code 2.1.331 on Thor with a synthetic command and question (the workspace
path is shortened). Screens derived from a capture say so.
"""

from __future__ import annotations

import pytest

from skuld.control_errors import ControlRecoveryError
from skuld.transports.tmux_interactive import (
    DISMISS_BY_OPERATOR,
    DISMISS_MENU_NOT_SHOWN,
    MENU_LIVE,
    MENU_UNKNOWN,
    TmuxInteractiveTransport,
)
from tests.test_skuld.test_question_menus_never_block import (
    BIKE,
    COLOUR,
    SIZE,
    Session,
    screen,
)
from tests.test_skuld.test_question_never_holds import COMPOSER, PERMISSION_MENU
from tests.test_skuld.test_tmux_interactive_transport import _ask_user_questions

T = TmuxInteractiveTransport

#: Text typed in the composer that reads like a menu row (Opus review M1).
COMPOSER_TYPING = "\n".join(
    ["● Sure.", "", "─" * 40, "❯ 1. first thing", "─" * 40, "  ⏵⏵ auto mode on", ""]
)
#: A numbered prompt in the scrollback, and more text in the composer.
SCROLLBACK_AND_TYPING = "\n".join(
    [
        "❯ 1. rename the module",
        "  2. update the tests",
        "",
        "● Done: both changes are in.",
        "",
        "─" * 40,
        "❯ 3. and also the docs",
        "  4. and the changelog",
        "─" * 40,
        "  ⏵⏵ auto mode on (shift+tab to cycle)",
        "",
    ]
)
MIDWORD_TEXT = "Lilac" + "abcdefghij" * 13 + " tail end"


async def _generic_card(s: Session, menu: str) -> dict:
    s.transport.capture_stdout = menu
    await s.transport.sweep_native_controls()
    await s.transport.sweep_native_controls()
    return _ask_user_questions(s.events)[-1]


def _other_command(menu: str) -> str:
    """Derived from the 2.1.331 permission capture: the same dialog for another command."""
    assert " rm -r alpha\n" in menu
    return menu.replace(" rm -r alpha\n", " rm -r beta\n")


# -- 1. A permission card built from the screen carries its command (Codex P1) -----------


async def test_a_generic_permission_card_names_its_command_and_a_new_command_retires_it(
    tmp_path,
):
    menu = screen("p00-permission")
    async with Session(tmp_path) as s:
        card = await _generic_card(s, menu)
        [question] = card["questions"]
        assert question["question"].split("\n") == [
            "Bash command",
            'Tip: auto mode handles these prompts for you — choose "switch to auto mode" below',
            "Remove the alpha directory",
            "rm -r alpha",
            "Do you want to proceed?",
        ]
        # A different command on the same dialog is another menu: the old approval is
        # refused with no key, and the next check retires the card.
        s.transport.capture_stdout = _other_command(menu)
        with pytest.raises(ValueError, match="no longer shows this menu"):
            await s.transport.send_control(
                "ask_user_answer", request_id=card["request_id"], answers=[{"answer": "Yes"}]
            )
        assert s.keys() == []
        await s.transport.sweep_native_controls()
        [receipt] = s.resolved()
        assert receipt["request_id"] == card["request_id"]
        assert receipt["dismiss_reason"] == DISMISS_MENU_NOT_SHOWN
    # The older dialog shape: the command sits above a blank line.
    blank_line_shape = [PERMISSION_MENU, PERMISSION_MENU.replace("   ls\n", "   ls /private\n")]
    first, second = (T._generic_menu(text) for text in blank_line_shape)
    assert first["question"]["question"] == "Bash command\nls\nDo you want to proceed?"
    assert first["signature"] != second["signature"]


# -- 2. Text in the composer is never a menu (Opus M1) -----------------------------------


async def test_text_typed_in_the_composer_gets_no_card_and_no_key(tmp_path):
    for typed in (COMPOSER_TYPING, SCROLLBACK_AND_TYPING):
        assert T._native_menu_state(typed) == MENU_UNKNOWN
        assert T._generic_menu(typed) is None
        async with Session(tmp_path) as s:
            s.transport.capture_stdout = typed
            for _ in range(3):
                await s.transport.sweep_native_controls()
            assert not s.transport._pending_tty_prompts and s.keys() == []
    # A menu's focused "Chat about this" row also sits right under a rule: still a menu.
    chat_focused = (
        screen("s00-initial")
        .replace("❯ 1. Red", "  1. Red")
        .replace("  4. Chat about this", "❯ 4. Chat about this")
    )  # Derived from s00: the focus moved to the last row.
    assert T._native_menu_state(chat_focused) == MENU_LIVE
    assert T._generic_menu(chat_focused) is not None


# -- 3. An unreadable capture is no proof (Codex P2, Opus L1) ----------------------------


async def test_an_unreadable_screen_after_a_generic_answer_proves_nothing(tmp_path):
    async with Session(tmp_path) as s:
        card = await _generic_card(s, screen("s00-initial"))
        rid = card["request_id"]
        # The key did nothing that can be seen: every capture after it fails ("").
        s.transport.react("2", s.shows(""))
        with pytest.raises(ControlRecoveryError, match="did not show the menu closing"):
            await s.transport.send_control(
                "ask_user_answer", request_id=rid, answers=[{"answer": "Blue"}]
            )
        assert s.resolved() == []
        assert s.transport._pending_tty_prompts[rid]["answer_uncertain"] is True
        # Once the menu is readable again, unchanged, the card can be answered again.
        s.transport.capture_stdout = screen("s00-initial")
        await s.transport.sweep_native_controls()
        assert "answer_uncertain" not in s.transport._pending_tty_prompts[rid]


# -- 4. An uncertain generic card whose menu was replaced (Codex P2) ---------------------


async def test_an_uncertain_generic_card_is_replaced_by_the_menu_on_screen(tmp_path):
    async with Session(tmp_path) as s:
        card = await _generic_card(s, screen("s00-initial"))
        old = card["request_id"]
        s.transport._pending_tty_prompts[old]["answer_uncertain"] = True
        s.transport.capture_stdout = screen("s03-size")  # The key landed after all.
        assert await s.transport.sweep_native_controls() == [old]
        [receipt] = s.resolved()
        assert receipt["request_id"] == old and receipt["dismiss_reason"] == DISMISS_MENU_NOT_SHOWN
        # The next check opens the menu on screen its own card (after the hook guard).
        await s.transport.sweep_native_controls()
        [(new, pending)] = s.transport._pending_tty_prompts.items()
        assert new != old and pending["generic"] is True
        assert pending["questions"][0]["question"] == SIZE
        assert _ask_user_questions(s.events)[-1]["request_id"] == new
        assert s.transport.list_native_controls()["counts"]["uncertain.replaced"] == 1


# -- 5. A custom row holding text keeps its identity (Codex P2) --------------------------


def test_a_populated_custom_row_is_not_an_option_of_a_generic_card():
    typed = screen("m05-other-typed")
    menu = T._generic_menu(typed)
    assert [o["label"] for o in menu["question"]["options"]] == ["Apple", "Banana", "Cherry"]
    plan = {"labels": ["Apple", "Banana", "Cherry"], "multi": True}
    assert T._custom_row_digit(typed, plan) == 4


# -- 6. A generic answer claims its card before the first await (Opus L2) ----------------


async def test_a_hook_during_a_generic_answer_does_not_retire_it_and_a_closed_card_gets_no_key(
    tmp_path,
):
    async with Session(tmp_path) as s:
        card = await _generic_card(s, screen("s00-initial"))
        capture = s.transport._capture_pane_text
        hooked: list[bool] = []

        async def hook_arrives_during_capture(*args, **kwargs):
            if not hooked:
                hooked.append(True)
                await s.transport._retire_generic_cards()
            return await capture(*args, **kwargs)

        s.transport._capture_pane_text = hook_arrives_during_capture
        s.transport.react("2", s.shows(screen("s03-size")))
        await s.transport.send_control(
            "ask_user_answer", request_id=card["request_id"], answers=[{"answer": "Blue"}]
        )
        assert s.keys() == ["2"]
        [receipt] = s.resolved()
        assert receipt["accepted"] is True and receipt["decision"] == "Blue"
    async with Session(tmp_path) as s:
        card = await _generic_card(s, screen("s00-initial"))
        rid = card["request_id"]
        capture = s.transport._capture_pane_text

        async def closed_during_capture(*args, **kwargs):
            s.transport._pending_tty_prompts.pop(rid, None)
            return await capture(*args, **kwargs)

        s.transport._capture_pane_text = closed_during_capture
        with pytest.raises(ValueError, match="closed while its answer started"):
            await s.transport.send_control(
                "ask_user_answer", request_id=rid, answers=[{"answer": "Blue"}]
            )
        assert s.keys() == []


# -- 7. Dismiss reads Claude's record and the screen again right before Esc (Opus L3) ----


async def test_dismiss_sends_no_esc_after_an_answer_made_in_the_terminal(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s00-initial"))
        # Answered in the terminal; the screen has not redrawn yet.
        s.answered({COLOUR: "Red", SIZE: "Small"})()
        s.transport.capture_stdout = screen("s00-initial")
        closed = await s.transport.dismiss_native_control(rid, dismissed_by="operator-1")
        assert s.keys() == [] and closed["dismiss_reason"] == DISMISS_BY_OPERATOR
    async with Session(tmp_path) as s:
        card = await _generic_card(s, screen("s00-initial"))
        captures = s.transport._capture_pane_text
        seen: list[str] = []

        async def menu_closes_after_first_look(*args, **kwargs):
            seen.append("capture")
            if len(seen) > 1:
                s.transport.capture_stdout = COMPOSER
            return await captures(*args, **kwargs)

        s.transport._capture_pane_text = menu_closes_after_first_look
        closed = await s.transport.dismiss_native_control(
            card["request_id"], dismissed_by="operator-1"
        )
        assert s.keys() == [] and closed["dismiss_reason"] == DISMISS_BY_OPERATOR
    # Found live: a key pressed in the terminal a moment before Dismiss shows only after
    # Claude redraws. The menu must stay unchanged for the render window before Esc.
    async with Session(tmp_path) as s:
        card = await _generic_card(s, screen("s00-initial"))
        s.transport._menu_render_wait_s = 60.0
        captures = s.transport._capture_pane_text
        seen = []

        async def claude_redraws_a_beat_later(*args, **kwargs):
            seen.append("capture")
            if len(seen) == 5:
                s.transport.capture_stdout = screen("s03-size")
            return await captures(*args, **kwargs)

        s.transport._capture_pane_text = claude_redraws_a_beat_later
        await s.transport.dismiss_native_control(card["request_id"], dismissed_by="operator-1")
        assert s.keys() == []
        assert s.transport.list_native_controls()["counts"]["operator_dismiss.answered_first"] == 1


# -- 8. A gone recovery keeps the answer, so a late record settles it (Opus L4) ----------


async def test_a_late_record_after_a_gone_recovery_settles_the_card_as_answered(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s00-initial"))
        pending = s.transport._pending_tty_prompts[rid]
        pending["answer_uncertain"] = True
        pending["answer_plans"] = T._question_answer_plans(
            BIKE, [{"question": COLOUR, "answer": "Blue"}, {"question": SIZE, "answer": "Large"}]
        )
        s.transport.capture_stdout = COMPOSER
        s.transport._menu_render_wait_s = 0.0
        await s.transport.sweep_native_controls()
        assert "answer_uncertain" not in pending and rid in s.transport._pending_tty_prompts
        s.answered({COLOUR: "Blue", SIZE: "Large"})()
        assert await s.transport.sweep_native_controls() == [rid]
        [receipt] = s.resolved()
        assert receipt["accepted"] is True and receipt["decision"] == "answered"
        assert s.transport.list_native_controls()["counts"]["uncertain.settled_late"] == 1


# -- 9. Wrapped text is compared exactly (Opus L5) ---------------------------------------


async def test_a_mid_word_wrap_matches_and_moved_spaces_do_not(tmp_path):
    typed = screen("s20-midword-typed")
    shown = T._question_row_text(typed, 3)
    assert shown.count("\n") == 1  # 2.1.331 broke this row inside a word
    assert T._same_text(shown, MIDWORD_TEXT)
    assert not T._same_text(shown, MIDWORD_TEXT.replace("Lilac", "Lil ac"))
    assert not T._same_text(shown, MIDWORD_TEXT.replace(" tail", "tail"))
    assert not T._same_text("ab c", "a bc")
    assert T._same_text("ab c", "ab c")
    # Driven end to end: the paste shows the mid-word wrap and Enter commits it.
    lines = typed.split("\n")
    row = next(i for i, line in enumerate(lines) if line.startswith("❯ 3."))
    # Derived from s20: the custom row before anything was typed.
    editor = "\n".join([*lines[:row], "❯ 3. Type something.", *lines[row + 2 :]])
    question = [BIKE[0]]
    async with Session(tmp_path) as s:
        rid = await s.ask(question, editor)
        s.on_paste(typed)
        s.transport.react("Enter", s.answered({COLOUR: MIDWORD_TEXT}))
        await s.transport.send_control(
            "ask_user_answer",
            request_id=rid,
            answers=[{"question": COLOUR, "answer": MIDWORD_TEXT, "free_text": MIDWORD_TEXT}],
        )
        assert s.keys() == ["3", "Enter"]
        [receipt] = s.resolved()
        assert receipt["accepted"] is True
    # A paste that shows the text with a space moved is not the answer: no Enter.
    async with Session(tmp_path) as s:
        rid = await s.ask(question, editor)
        s.on_paste(typed.replace("❯ 3. Lilac", "❯ 3. Lil ac"))
        with pytest.raises((ValueError, ControlRecoveryError)):
            await s.transport.send_control(
                "ask_user_answer",
                request_id=rid,
                answers=[{"question": COLOUR, "answer": MIDWORD_TEXT, "free_text": MIDWORD_TEXT}],
            )
        assert "Enter" not in s.keys()
