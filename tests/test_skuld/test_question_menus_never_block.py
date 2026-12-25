"""LEX-3081: a Claude question menu in a tmux session never blocks.

Field incident, 8 Dec 2026: Claude Code 2.1.331 asked a multi-select question with an
"Other" answer and a review/Submit step. The app's answer typed the Other text, then
Skuld stopped: 2.1.331 wraps a long typed answer onto a second line, so the editor
matcher never saw it. The card was left "answer uncertain" for good, every message was
refused, and Dismiss only hid the card while the menu stayed on screen.

The ``claude-2-1-331-*`` screens were captured from Claude Code 2.1.331 on Thor with
synthetic questions. A few are derived from them (a moved focus, a review with another
answer); each derivation says so.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from niuu.domain.transcript_rebuild import rebuild_turns
from niuu.domain.transcript_reducer import QUESTION_CLOSURE_SOURCE
from skuld.control_errors import NativeControlDismissError
from skuld.delivery_errors import NativeControlPendingError
from skuld.transports.tmux_interactive import (
    DISMISS_BY_OPERATOR,
    DISMISS_RESOLVED_IN_TERMINAL,
    TmuxInteractiveTransport,
)
from tests.test_skuld.test_question_never_holds import COMPOSER, ESC_RESULT, KeyedTransport
from tests.test_skuld.test_tmux_interactive_transport import (
    _ask_user_questions,
    _collect_events,
)

SCREENS = Path(__file__).parents[1] / "support/forge/screens"
NATIVE = "5b0c6a4e-2f7d-4c51-9a63-0d8e1f2a3b4c"
QTOOL = "toolu_01SyntheticQuestionMenus331"

FRUIT = "Which fruits should go in the salad?"
FRUITS = [
    {
        "question": FRUIT,
        "header": "Fruit",
        "multiSelect": True,
        "options": [
            {"label": "Apple", "description": "Crisp"},
            {"label": "Banana", "description": "Soft"},
            {"label": "Cherry", "description": "Sweet"},
        ],
    }
]
COLOUR = "Which colour for the bike?"
SIZE = "Which size of frame?"
BIKE = [
    {
        "question": COLOUR,
        "header": "Colour",
        "multiSelect": False,
        "options": [
            {"label": "Red", "description": "Red bike"},
            {"label": "Blue", "description": "Blue bike"},
        ],
    },
    {
        "question": SIZE,
        "header": "Size",
        "multiSelect": False,
        "options": [
            {"label": "Small", "description": "Small frame"},
            {"label": "Large", "description": "Large frame"},
        ],
    },
]
FRUIT_TEXT = (
    "A custom fruit answer that is long enough to wrap past the right edge of this pane, "
    "which is one hundred and twenty columns wide"
)
COLOUR_TEXT = (
    "A custom colour answer that is long enough to wrap past the right edge of the pane, "
    "which is one hundred and twenty columns"
)


def screen(name: str) -> str:
    return (SCREENS / f"claude-2-1-331-{name}.txt").read_text()


def colour_focus_blue() -> str:
    """Derived from s06: the focus moved down one row (↓ from Red)."""
    return (
        screen("s06-colour-revisited")
        .replace("❯ 1. Red", "  1. Red")
        .replace("  2. Blue", "❯ 2. Blue")
    )


def review_purple() -> str:
    """Derived from s04: the review after the Colour answer was retyped as "Purple"."""
    lines = screen("s04-review").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip().startswith("→ A custom"))
    return "\n".join([*lines[:start], "   → Purple", *lines[start + 2 :]])


class Session:
    def __init__(self, tmp_path: Path) -> None:
        self.transport = PasteKeyedTransport(str(tmp_path))
        self.transport._claude_native_session_id = NATIVE
        self.transcript = tmp_path / f"{NATIVE}.jsonl"
        self.transcript.write_text("")
        self.events: list[dict[str, Any]] = []

    async def __aenter__(self) -> Session:
        self.events = await _collect_events(self.transport)
        await self.transport.start()
        self.transport._startup_ready = True
        self.transport.capture_stdout = COMPOSER
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.transport.stop()

    def record(self, record: dict[str, Any]) -> None:
        with self.transcript.open("a") as stream:
            stream.write(json.dumps({"sessionId": NATIVE, **record}) + "\n")

    async def ask(self, questions: list, first_screen: str) -> str:
        self.transport._begin_turn()
        self.record(
            {
                "type": "assistant",
                "uuid": "a1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": QTOOL,
                            "name": "AskUserQuestion",
                            "input": {"questions": questions},
                        }
                    ],
                },
            }
        )
        self.transport.capture_stdout = first_screen
        await self.transport.handle_claude_hook(
            {
                "hook_event_name": "PreToolUse",
                "session_id": NATIVE,
                "transcript_path": str(self.transcript),
                "tool_name": "AskUserQuestion",
                "tool_input": {"questions": questions},
                "tool_use_id": QTOOL,
            }
        )
        return _ask_user_questions(self.events)[-1]["request_id"]

    def result(self, *, answers: dict | None, content: str, is_error: bool) -> None:
        self.record(
            {
                "type": "user",
                "uuid": "u1",
                "parentUuid": "a1",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": QTOOL,
                            "content": content,
                            "is_error": is_error,
                        }
                    ],
                },
                "toolUseResult": (
                    {"answers": answers, "annotations": {}}
                    if answers is not None
                    else "User rejected tool use"
                ),
            }
        )

    def answered(self, answers: dict):
        def step() -> None:
            self.result(answers=answers, content="The user answered.", is_error=False)
            self.transport.capture_stdout = COMPOSER

        return step

    def declined(self) -> None:
        """Esc, as Claude Code 2.1.331 records it: the tool fails, a prompt-snapshot
        attachment follows, and the turn is interrupted, with no Stop hook and no
        ``turn_duration`` record after it."""
        self.result(answers=None, content=ESC_RESULT, is_error=True)
        self.record(
            {
                "type": "attachment",
                "uuid": "att1",
                "parentUuid": "u1",
                "attachment": {"type": "prompt_snapshot"},
            }
        )
        self.record(
            {
                "type": "user",
                "uuid": "u2",
                "parentUuid": "att1",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[Request interrupted by user for tool use]"}
                    ],
                },
            }
        )
        self.transport.capture_stdout = COMPOSER

    def shows(self, text: str):
        def step() -> None:
            self.transport.capture_stdout = text

        return step

    def on_paste(self, text: str) -> None:
        """Claude's editor shows the pasted text (the paste is not a send-keys)."""
        self.transport.react("paste-buffer", self.shows(text))

    def keys(self) -> list[str]:
        return [args[-1] for args, _ in self.transport.commands if args and args[0] == "send-keys"]

    def resolved(self) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("type") == "ask_user_resolved"]

    def result_blocks(self) -> list[dict[str, Any]]:
        return [
            block
            for e in self.events
            if e.get("type") == "user"
            for block in (e.get("message") or {}).get("content") or []
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]


class PasteKeyedTransport(KeyedTransport):
    async def _run_tmux(self, *args: str, **kwargs: Any):
        result = await super()._run_tmux(*args, **kwargs)
        if args and args[0] == "paste-buffer" and self.on_key.get("paste-buffer"):
            self.on_key["paste-buffer"].pop(0)()
        return result


# -- 1. Multi-select + Other + review/Submit, single + Other, two questions --------------


async def test_multi_select_with_a_wrapped_other_answer_submits_through_the_review(tmp_path):
    """The incident's menu shape: two boxes' worth of answer, one of them typed text that
    2.1.331 wraps onto a second line, then the review page with no "Ready to submit"."""
    async with Session(tmp_path) as s:
        rid = await s.ask(FRUITS, screen("m00-initial"))
        s.transport.react("2", s.shows(screen("m01-banana")))
        s.transport.react("Down", s.shows(screen("m02-down1")))
        s.transport.react("Down", s.shows(screen("m03-down2")))
        s.transport.react("Down", s.shows(screen("m04-other-focus")))
        s.on_paste(screen("m05-other-typed"))
        s.transport.react("Down", s.shows(screen("m06-submit-focus")))
        s.transport.react("Enter", s.shows(screen("m07-review")))
        # Claude writes a value holding a comma as a JSON string.
        s.transport.react("1", s.answered({FRUIT: f"Banana, {json.dumps(FRUIT_TEXT)}"}))

        await s.transport.send_control(
            "ask_user_answer",
            request_id=rid,
            answers=[
                {"question": FRUIT, "answer": ["Banana", FRUIT_TEXT], "free_text": FRUIT_TEXT}
            ],
        )

        assert s.keys() == ["2", "Down", "Down", "Down", "Down", "Enter", "1"]
        assert s.transport.loaded_buffers == [FRUIT_TEXT]
        [receipt] = s.resolved()
        assert receipt["accepted"] is True and receipt["decision"] == "answered"
        assert not s.transport._pending_tty_prompts


async def test_single_select_other_and_a_second_question_submit_through_the_review(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s00-initial"))
        s.transport.react("3", s.shows(screen("s01-other-focus")))
        s.on_paste(screen("s02-other-typed"))
        s.transport.react("Enter", s.shows(screen("s03-size")))
        s.transport.react("2", s.shows(screen("s04-review")))
        s.transport.react("1", s.answered({COLOUR: COLOUR_TEXT, SIZE: "Large"}))

        await s.transport.send_control(
            "ask_user_answer",
            request_id=rid,
            answers=[
                {"question": COLOUR, "answer": COLOUR_TEXT, "free_text": COLOUR_TEXT},
                {"question": SIZE, "answer": "Large", "option_indexes": [1]},
            ],
        )

        assert s.keys() == ["3", "Enter", "2", "1"]
        assert s.transport.loaded_buffers == [COLOUR_TEXT]
        assert [r["accepted"] for r in s.resolved()] == [True]


def test_the_331_review_page_reads_without_its_ready_line():
    plans = TmuxInteractiveTransport._question_answer_plans(
        BIKE,
        [
            {"question": COLOUR, "answer": COLOUR_TEXT, "free_text": COLOUR_TEXT},
            {"question": SIZE, "answer": "Large"},
        ],
    )
    assert "Ready to submit" not in screen("s04-review")
    assert TmuxInteractiveTransport._question_review_matches(screen("s04-review"), plans)
    assert TmuxInteractiveTransport._question_close_key(screen("s04-review"), BIKE) == "Escape"


@pytest.mark.parametrize(
    ("actual", "values"),
    [
        ('Bell, "A \\"loud\\" horn, please"', ["Bell", 'A "loud" horn, please']),
        ('Banana, "x, y"', ["Banana", "x, y"]),
        ('"x, y", Banana', ["Banana", "x, y"]),
    ],
)
def test_a_checkbox_answer_reads_claude_s_quoting(actual, values):
    assert TmuxInteractiveTransport._question_answer_matches(
        actual, {"values": values, "multi": True}
    )
    # Unquoted or broken text still proves nothing.
    for wrong in ("x, y, Banana", 'Banana, "x, y'):
        assert not TmuxInteractiveTransport._question_answer_matches(
            wrong, {"values": ["Banana", "x, y"], "multi": True}
        )


def test_a_revisited_page_and_its_wrapped_answer_still_match():
    plan = TmuxInteractiveTransport._question_page_plan(BIKE[0])
    revisited = screen("s06-colour-revisited")
    assert TmuxInteractiveTransport._question_page_matches(revisited, plan)
    shown = TmuxInteractiveTransport._question_row_text(revisited, 3)
    assert shown.split("\n")[0].endswith("hundred and")  # the "✔" left the wrapped row
    assert TmuxInteractiveTransport._same_text(shown, COLOUR_TEXT)
    size = TmuxInteractiveTransport._question_page_plan(BIKE[1])
    assert TmuxInteractiveTransport._question_page_matches(screen("s05-size-revisited"), size)


# -- 2. An uncertain answer is recovered, never a permanent lock -------------------------


async def test_an_uncertain_card_whose_menu_is_still_up_is_answered_from_the_review(tmp_path):
    """The incident's state: a partly driven answer left the menu on its review page
    holding typed text, and the card uncertain. The next answer re-reads the screen,
    goes back to the first page, clears the old text and answers."""
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s04-review"))
        s.transport._pending_tty_prompts[rid]["answer_uncertain"] = True
        s.transport.react("Left", s.shows(screen("s05-size-revisited")))
        s.transport.react("Left", s.shows(screen("s06-colour-revisited")))
        s.transport.react("Down", s.shows(colour_focus_blue()))
        s.transport.react("Down", s.shows(screen("s07-colour-custom-focus")))
        s.transport.react("C-u", s.shows(screen("s08-cleared-once")))
        s.transport.react("C-u", s.shows(screen("s09-cleared")))
        s.on_paste(screen("s10-purple"))
        s.transport.react("Enter", s.shows(screen("s11-size-again")))
        s.transport.react("2", s.shows(review_purple()))
        s.transport.react("1", s.answered({COLOUR: "Purple", SIZE: "Large"}))

        await s.transport.send_control(
            "ask_user_answer",
            request_id=rid,
            answers=[
                {"question": COLOUR, "answer": "Purple", "free_text": "Purple"},
                {"question": SIZE, "answer": "Large"},
            ],
        )

        assert s.keys() == ["Left", "Left", "Down", "Down", "C-u", "C-u", "Enter", "2", "1"]
        assert s.transport.loaded_buffers == ["Purple"]
        assert [r["accepted"] for r in s.resolved()] == [True]
        assert s.transport.list_native_controls()["counts"]["uncertain.live"] == 1


async def test_a_check_reopens_an_uncertain_card_whose_menu_is_up(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s00-initial"))
        s.transport._pending_tty_prompts[rid]["answer_uncertain"] = True
        assert await s.transport.sweep_native_controls() == []
        assert "answer_uncertain" not in s.transport._pending_tty_prompts[rid]
        card = _ask_user_questions(s.events)[-1]
        assert card["request_id"] == rid and "answerable" not in card["metadata"]
        assert s.keys() == []


async def test_a_check_settles_an_uncertain_card_claude_already_answered(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s00-initial"))
        pending = s.transport._pending_tty_prompts[rid]
        pending["answer_uncertain"] = True
        pending["answer_plans"] = TmuxInteractiveTransport._question_answer_plans(
            BIKE, [{"question": COLOUR, "answer": "Red"}, {"question": SIZE, "answer": "Small"}]
        )
        s.answered({COLOUR: "Red", SIZE: "Small"})()
        assert await s.transport.sweep_native_controls() == [rid]
        [receipt] = s.resolved()
        assert receipt["accepted"] is True and receipt["decision"] == "answered"


async def test_an_uncertain_card_whose_menu_is_gone_goes_to_the_absent_checks(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s00-initial"))
        s.transport._pending_tty_prompts[rid]["answer_uncertain"] = True
        s.transport.capture_stdout = COMPOSER
        s.transport._menu_render_wait_s = 0.0
        s.transport._native_control_sweep_interval_s = 0.0
        for _ in range(s.transport._native_control_absent_checks):
            await s.transport.sweep_native_controls()
        assert rid not in s.transport._pending_tty_prompts
        [receipt] = s.resolved()
        assert receipt["dismiss_reason"] == "menu_not_shown"


# -- 3. Dismiss closes the live menu with Esc ---------------------------------------------


async def test_dismiss_sends_esc_closes_the_card_and_lets_a_message_through(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s00-initial"))
        s.transport.react("Escape", s.declined)

        closed = await s.transport.dismiss_native_control(rid, dismissed_by="operator-1")

        assert s.keys() == ["Escape"]
        assert closed["dismiss_reason"] == DISMISS_BY_OPERATOR
        assert "Esc closed its menu" in closed["dismiss_detail"]
        assert not s.transport._pending_tty_prompts
        [receipt] = s.resolved()
        assert receipt["dismissed"] is True and receipt["dismiss_reason"] == DISMISS_BY_OPERATOR
        [block] = s.result_blocks()
        assert block["metadata"] == {"dismissed": True, "dismiss_reason": DISMISS_BY_OPERATOR}
        assert not s.transport._turn_active  # Esc ended Claude's turn with no Stop hook
        await s.transport.send_message("next message")
        assert s.transport.loaded_buffers == ["next message"]


async def test_a_message_closes_a_331_review_page_with_esc_and_is_delivered(tmp_path):
    """LEX-2016's close for a message, on 2.1.331: its review page and its declined turn,
    which ends at the interrupt record (no turn_duration), are both read."""
    async with Session(tmp_path) as s:
        await s.ask(BIKE, screen("s04-review"))
        s.transport.react("Escape", s.declined)
        await s.transport.send_message("never mind")
        assert s.keys() == ["Escape", "Enter"]
        assert s.transport.loaded_buffers == ["never mind"]
        [receipt] = s.resolved()
        assert receipt["dismiss_reason"] == "closed_for_message"
        [block] = s.result_blocks()
        assert block["metadata"]["dismiss_reason"] == "closed_for_message"


async def test_dismiss_on_the_review_page_is_its_cancel(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s04-review"))
        s.transport.react("Escape", s.declined)
        await s.transport.dismiss_native_control(rid, dismissed_by="operator-1")
        assert s.keys() == ["Escape"] and not s.transport._pending_tty_prompts


async def test_dismiss_that_esc_does_not_close_is_refused_and_the_card_stays(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s00-initial"))
        with pytest.raises(NativeControlDismissError, match="did not close"):
            await s.transport.dismiss_native_control(rid, dismissed_by="operator-1")
        assert s.keys() == ["Escape"]
        pending = s.transport._pending_tty_prompts[rid]
        assert "closing_for_message" not in pending and "answer_in_flight" not in pending
        assert s.transport.list_native_controls()["controls"][0]["answerable"] is True
        assert s.resolved() == []
    # A card whose menu is not on screen closes with no key, as before.
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, COMPOSER)
        closed = await s.transport.dismiss_native_control(rid, dismissed_by="operator-1")
        assert s.keys() == [] and closed["dismiss_reason"] == DISMISS_BY_OPERATOR


# -- 4. A live menu with no card gets a card built from the screen -----------------------


async def test_a_menu_with_no_card_gets_a_generic_card_answered_from_the_app(tmp_path):
    async with Session(tmp_path) as s:
        s.transport.capture_stdout = screen("s00-initial")
        assert await s.transport.sweep_native_controls() == []
        assert not s.transport._pending_tty_prompts  # one check: the hook may be on its way
        await s.transport.sweep_native_controls()
        [card] = _ask_user_questions(s.events)
        assert card["metadata"]["generic"] is True and card["metadata"]["dismiss_key"] == "Escape"
        assert "answerable" not in card["metadata"]
        [question] = card["questions"]
        assert question["question"] == COLOUR and question["multiSelect"] is False
        assert [o["label"] for o in question["options"]] == ["Red", "Blue", "Chat about this"]

        s.transport.react("2", s.shows(screen("s03-size")))
        await s.transport.send_control(
            "ask_user_answer", request_id=card["request_id"], answers=[{"answer": "Blue"}]
        )
        assert s.keys() == ["2"]
        [receipt] = s.resolved()
        assert receipt["accepted"] is True and receipt["decision"] == "Blue"


async def test_no_generic_card_while_a_hook_card_may_still_be_opening(tmp_path):
    """Between a PreToolUse hook and the card it leads to, the menu may already be up."""
    async with Session(tmp_path) as s:
        s.transport._menu_render_wait_s = 60.0
        s.transport._last_hook_monotonic = time.monotonic()
        s.transport.capture_stdout = screen("s00-initial")
        await s.transport.sweep_native_controls()
        await s.transport.sweep_native_controls()
        assert not s.transport._pending_tty_prompts
        s.transport._last_hook_monotonic -= 120.0
        await s.transport.sweep_native_controls()
        assert [p.get("generic") for p in s.transport._pending_tty_prompts.values()] == [True]


async def test_a_message_refused_by_an_untracked_menu_names_its_new_card(tmp_path):
    async with Session(tmp_path) as s:
        s.transport.capture_stdout = screen("m00-initial")
        with pytest.raises(NativeControlPendingError) as refused:
            await s.transport.send_message("hello")
        rid = refused.value.control_request_id
        assert rid and rid in str(refused.value)
        [question] = s.transport._pending_tty_prompts[rid]["questions"]
        assert question["multiSelect"] is True
        assert [o["label"] for o in question["options"]] == ["Apple", "Banana", "Cherry"]
        assert s.transport.loaded_buffers == []
    # Only a menu that cannot be read is refused with no card.
    async with Session(tmp_path) as s:
        s.transport.capture_stdout = "Pick one\n❯ 1. Type something.\n"
        with pytest.raises(NativeControlPendingError) as refused:
            await s.transport.send_message("hello")
        assert refused.value.control_request_id == ""
        assert not s.transport._pending_tty_prompts


async def test_a_generic_card_is_dismissed_with_esc(tmp_path):
    async with Session(tmp_path) as s:
        s.transport.capture_stdout = screen("s00-initial")
        await s.transport.sweep_native_controls()
        await s.transport.sweep_native_controls()
        [card] = _ask_user_questions(s.events)
        s.transport.react("Escape", s.shows(COMPOSER))
        closed = await s.transport.dismiss_native_control(
            card["request_id"], dismissed_by="operator-1"
        )
        assert s.keys() == ["Escape"] and closed["dismiss_reason"] == DISMISS_BY_OPERATOR


async def test_a_hook_card_retires_a_generic_one(tmp_path):
    async with Session(tmp_path) as s:
        s.transport.capture_stdout = screen("s00-initial")
        await s.transport.sweep_native_controls()
        await s.transport.sweep_native_controls()
        [generic] = list(s.transport._pending_tty_prompts)
        rid = await s.ask(BIKE, screen("s00-initial"))
        assert list(s.transport._pending_tty_prompts) == [rid]
        [receipt] = s.resolved()
        assert receipt["request_id"] == generic and receipt["dismiss_reason"] == "superseded"


# -- 5. A question declined in the terminal reads as a dismissal --------------------------


async def test_esc_in_the_terminal_marks_the_result_and_the_resolution(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s00-initial"))
        s.declined()
        assert await s.transport.sweep_native_controls() == [rid]
        [receipt] = s.resolved()
        assert receipt["dismissed"] is True
        assert receipt["dismiss_reason"] == DISMISS_RESOLVED_IN_TERMINAL
        assert receipt["dismiss_detail"] == "declined in the terminal"
        [block] = s.result_blocks()
        assert block["content"] == ESC_RESULT
        assert block["metadata"] == {
            "dismissed": True,
            "dismiss_reason": DISMISS_RESOLVED_IN_TERMINAL,
        }
    # An answer given in the terminal is an answer, not a dismissal.
    async with Session(tmp_path) as s:
        await s.ask(BIKE, screen("s00-initial"))
        s.answered({COLOUR: "Red", SIZE: "Small"})()
        await s.transport.sweep_native_controls()
        [block] = s.result_blocks()
        assert "metadata" not in block


async def test_a_declined_hook_result_carries_the_marker(tmp_path):
    async with Session(tmp_path) as s:
        rid = await s.ask(BIKE, screen("s00-initial"))
        await s.transport.handle_claude_hook(
            {
                "hook_event_name": "PostToolUseFailure",
                "session_id": NATIVE,
                "transcript_path": str(s.transcript),
                "tool_name": "AskUserQuestion",
                "tool_use_id": QTOOL,
                "error": ESC_RESULT,
            }
        )
        [receipt] = s.resolved()
        assert receipt["request_id"] == rid
        assert receipt["dismiss_reason"] == DISMISS_RESOLVED_IN_TERMINAL
        [block] = s.result_blocks()
        assert block["metadata"]["dismissed"] is True


def _row(seq: int, kind: str, payload: dict) -> SimpleNamespace:
    return SimpleNamespace(
        session_id="session", seq=seq, kind=kind, ts=None, request_id=None, payload=payload
    )


def _ask_frame(seq: int, name: str = "AskUserQuestion") -> SimpleNamespace:
    return _row(
        seq,
        "assistant",
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": QTOOL, "name": name, "input": {}}]},
        },
    )


def _result_frame(seq: int, **block: Any) -> SimpleNamespace:
    return _row(
        seq,
        "user",
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": QTOOL,
                        "content": ESC_RESULT,
                        "is_error": True,
                        **block,
                    }
                ]
            },
        },
    )


def _result_parts(frames: list) -> list[dict]:
    return [
        part
        for turn in rebuild_turns(frames).turns
        for part in turn.get("parts") or []
        if part.get("type") == "tool_result"
    ]


def test_history_keeps_the_marker_skuld_put_on_the_result():
    marker = {"dismissed": True, "dismiss_reason": "closed_for_message"}
    resolved = _row(
        3,
        "ask_user_resolved",
        {
            "type": "ask_user_resolved",
            "request_id": "tty-1",
            "tool_use_id": QTOOL,
            "dismissed": True,
            "dismiss_reason": "closed_for_message",
            "control_kind": "question",
        },
    )
    [part] = _result_parts([_ask_frame(1), _result_frame(2, metadata=marker), resolved])
    assert part["content"] == ESC_RESULT and part["metadata"] == marker
    assert part["metadata"].get("source") != QUESTION_CLOSURE_SOURCE


def test_history_marks_an_unmarked_esc_result_of_a_question():
    [part] = _result_parts([_ask_frame(1), _result_frame(2)])
    assert part["metadata"] == {
        "dismissed": True,
        "dismiss_reason": DISMISS_RESOLVED_IN_TERMINAL,
    }
    # Another tool's declined result is not a question's dismissal.
    [part] = _result_parts([_ask_frame(1, name="Bash"), _result_frame(2)])
    assert "metadata" not in part
