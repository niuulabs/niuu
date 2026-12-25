"""An option description that begins with a number is not a menu row.

Claude writes an option's description on the lines under its row, indented to
where the row's text starts. A description reading "1. Dry-fit every joint…"
once replaced option 1's label, so the live menu never matched the pending
question and every web answer was refused (valhalla, 2026-12-13). The first
page below is the screen captured from that session.
"""

from __future__ import annotations

import pytest

from skuld.transports.tmux_interactive import TmuxInteractiveTransport
from tests.test_skuld.test_tmux_interactive_transport import _collect_events, _send_keys
from tests.test_skuld.test_tmux_native_question_consumption import (
    NativeQuestionTransport,
    receipts,
    tool_results,
)

TIPS = (
    'Your preset asks for "the three standard tips" on the assembly sheet, but they '
    "aren't written anywhere I can read. Use these three, or give me yours?"
)
NAMING = "How should the exported files be named?"
TIPS_QUESTION = {
    "header": "Sheet tips",
    "question": TIPS,
    "options": [
        {
            "label": "Use these three (Recommended)",
            "description": (
                "1. Dry-fit every joint before any glue. 2. Cut supports off the glue "
                "faces with flush cutters before the final cure, and leave the clean "
                "faces alone. 3. Paint the pieces before final assembly, then glue with "
                "thin CA, a little at a time."
            ),
        },
        {
            "label": "I'll type mine",
            "description": (
                "Pick Other and type your three standard tips; I'll use them word for word."
            ),
        },
    ],
    "multiSelect": False,
}
NAMING_QUESTION = {
    "header": "File naming",
    "question": NAMING,
    "options": [
        {"label": "Part number first", "description": "1. number, 2. piece: 04-crank.stl"},
        {"label": "Piece name first", "description": "2. piece, 1. number: crank-04.stl"},
    ],
    "multiSelect": False,
}
RULE = "─" * 76
# One screen row, as the 200-column pane drew it.
WRAPPED_DESCRIPTION = (
    "     1. Dry-fit every joint before any glue. 2. Cut supports off the glue faces with "
    "flush cutters before the final cure, and leave the clean faces alone. 3. Paint the "
    "pieces before final assembly,"
)
TIPS_BODY = f"""
│ {TIPS}

❯ 1. Use these three (Recommended)
{WRAPPED_DESCRIPTION}
     then glue with thin CA, a little at a time.
  2. I'll type mine
     Pick Other and type your three standard tips; I'll use them word for word.
  3. Type something.
{RULE}
  4. Chat about this

Enter to select · Tab/Arrow keys to navigate · Esc to cancel
"""
# Captured from the valhalla session on 2026-12-13.
TIPS_PAGE = "←  ☐ Sheet tips  ☐ File naming  ✔ Submit  →\n" + TIPS_BODY
NAMING_PAGE = f"""←  ☒ Sheet tips  ☐ File naming  ✔ Submit  →

{NAMING}

❯ 1. Part number first
     1. number, 2. piece: 04-crank.stl
  2. Piece name first
     2. piece, 1. number: crank-04.stl
  3. Type something.
{RULE}
  4. Chat about this

Enter to select · Tab/Arrow keys to navigate · Esc to cancel
"""
REVIEW_PAGE = """←  ☒ Sheet tips  ☒ File naming  ✔ Submit  →

Review your answers

 ● Your preset asks for "the three standard tips" on the assembly sheet, but they aren't
   written anywhere I can read. Use these three, or give me yours?
   → Use these three (Recommended)
 ● How should the exported files be named?
   → Piece name first

Ready to submit your answers?

❯ 1. Submit answers
  2. Cancel
"""
SINGLE_PAGE = " ☐ Sheet tips\n" + TIPS_BODY


@pytest.fixture
async def native_bridge(tmp_path):
    transport = NativeQuestionTransport(str(tmp_path))
    events = await _collect_events(transport)
    await transport.start()
    try:
        yield transport, events
    finally:
        await transport.stop()


def plan(question: dict) -> dict:
    return {
        "question": question,
        "text": question["question"],
        "labels": [option["label"] for option in question["options"]],
        "multi": bool(question.get("multiSelect")),
    }


def test_a_numbered_description_does_not_replace_its_option():
    assert TmuxInteractiveTransport._menu_rows(TIPS_PAGE) == [
        (1, "Use these three (Recommended)"),
        (2, "I'll type mine"),
        (3, "Type something."),
        (4, "Chat about this"),
    ]
    assert TmuxInteractiveTransport._question_page_matches(TIPS_PAGE, plan(TIPS_QUESTION))


def test_a_description_that_reads_like_the_expected_row_never_stands_in_for_it():
    """The menu must show the option itself; its text in a description proves nothing."""
    shown = TIPS_PAGE.replace("❯ 1. Use these three (Recommended)", "❯ 1. Something else")
    shown = shown.replace(
        "     1. Dry-fit every joint", "     1. Use these three (Recommended) Dry-fit every joint"
    )
    assert TmuxInteractiveTransport._menu_rows(shown)[0] == (1, "Something else")
    assert not TmuxInteractiveTransport._question_page_matches(shown, plan(TIPS_QUESTION))


def test_a_numbered_question_line_is_not_the_first_row():
    """The question's own words stay above the menu even when a line starts "1. "."""
    question = {**TIPS_QUESTION, "question": "Two ways to go:\n1. reuse the tips\n2. type yours"}
    shown = TIPS_PAGE.replace(
        f"│ {TIPS}", "│ Two ways to go:\n│ 1. reuse the tips\n│ 2. type yours"
    )
    assert TmuxInteractiveTransport._question_page_matches(shown, plan(question))


def test_a_menu_below_a_numbered_line_is_read_whole():
    """A numbered line's text column binds only the lines directly under it."""
    screen = "1. Read the file\n\n Do you want to proceed?\n   ❯ 1. Yes\n     2. No\n"
    assert TmuxInteractiveTransport._menu_rows(screen) == [(1, "Yes"), (2, "No")]


def test_checkbox_descriptions_and_a_wrapped_typed_answer_stay_in_their_rows():
    question = {**TIPS_QUESTION, "multiSelect": True}
    screen = f"""←  ☒ Sheet tips  ☐ File naming  ✔ Submit  →

{TIPS}

  1. [ ] Use these three (Recommended)
         1. Dry-fit every joint before any glue. 2. Cut supports off the glue faces.
  2. [ ] I'll type mine
         2. Pick Other and type your three standard tips.
❯ 3. [✔] 1. Sand the faces. 2. Prime them.
         3. Glue with thin CA.
     Next
{RULE}
  4. Chat about this
"""
    assert TmuxInteractiveTransport._menu_rows(screen) == [
        (1, "[ ] Use these three (Recommended)"),
        (2, "[ ] I'll type mine"),
        (3, "[✔] 1. Sand the faces. 2. Prime them."),
        (4, "Chat about this"),
    ]
    checkbox = {
        **plan(question),
        "custom": "1. Sand the faces. 2. Prime them. 3. Glue with thin CA.",
    }
    assert TmuxInteractiveTransport._question_page_matches(screen, checkbox)
    assert TmuxInteractiveTransport._ticked_answers(screen, checkbox) == {checkbox["custom"]}


async def test_two_questions_with_numbered_descriptions_are_answered(native_bridge):
    transport, events = native_bridge
    transport.capture_stdout = TIPS_PAGE
    rid = await transport.surface([TIPS_QUESTION, NAMING_QUESTION])
    transport.steps.extend([("1", NAMING_PAGE), ("2", REVIEW_PAGE), ("1", "❯\n")])
    transport.consumed = {
        "answers": {TIPS: "Use these three (Recommended)", NAMING: "Piece name first"}
    }
    await transport.send_control(
        "ask_user_answer",
        request_id=rid,
        answers=[
            {"question": TIPS, "answer": "Use these three (Recommended)", "option_indexes": [0]},
            {"question": NAMING, "answer": "Piece name first", "option_indexes": [1]},
        ],
    )
    assert _send_keys(transport) == ["1", "2", "1"]
    assert receipts(events)[-1]["accepted"] is True
    assert len(tool_results(events)) == 1


async def test_one_question_with_a_numbered_description_is_answered(native_bridge):
    transport, events = native_bridge
    transport.capture_stdout = SINGLE_PAGE
    rid = await transport.surface([TIPS_QUESTION])
    transport.steps.append(("1", "❯\n"))
    transport.consumed = {"answers": {TIPS: "Use these three (Recommended)"}}
    await transport.send_control(
        "ask_user_answer",
        request_id=rid,
        answers=[{"answer": "Use these three (Recommended)", "option_indexes": [0]}],
    )
    assert _send_keys(transport) == ["1"]
    assert receipts(events)[-1]["accepted"] is True


async def test_a_typed_answer_that_wraps_onto_a_numbered_line_is_submitted(native_bridge):
    transport, events = native_bridge
    text = "1. Sand the faces before any glue. 2. Prime them. 3. Glue with thin CA."
    editor = SINGLE_PAGE.replace("  3. Type something.", "❯ 3. Type something.").replace(
        "❯ 1. Use", "  1. Use"
    )
    editor = editor.replace("Esc to cancel", "ctrl+g to edit in Vim · Esc to cancel")
    pasted = editor.replace(
        "❯ 3. Type something.",
        "❯ 3. 1. Sand the faces before any glue.\n     2. Prime them. 3. Glue with thin CA.",
    )
    transport.capture_stdout = SINGLE_PAGE
    rid = await transport.surface([TIPS_QUESTION])
    transport.steps.extend([("3", editor), ("paste", pasted), ("Enter", "❯\n")])
    transport.consumed = {"answers": {TIPS: text}}
    await transport.send_control(
        "ask_user_answer",
        request_id=rid,
        answers=[{"answer": text, "free_text": text, "option_indexes": []}],
    )
    assert _send_keys(transport) == ["3", "Enter"]
    assert transport.loaded_buffers == [text]
    assert receipts(events)[-1]["accepted"] is True
