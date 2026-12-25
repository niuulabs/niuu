"""The synthetic messages behind ``tests/fixtures/standby/slide-golden.json`` (LEX-3052).

The fixture is S1's file, copied verbatim from lexi-ios
``apps/chat/LexiChatTests/Fixtures/WidgetContract/slide-golden.json`` (LEX-3051 at
bc3a151be): the ``slide`` contract both repos test against. ``slides`` holds one slide
of each type (text, wide image, tall image, discreet) and ``contentState`` a whole
Live Activity content-state carrying the text slide. These messages are what Forge
needs to produce exactly those values.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from volundr.domain.push import SWIFT_REFERENCE_DATE_UNIX, GuildNotification
from volundr.domain.standby import AgentIdentity, SlideImage, SlideMessage

GOLDEN_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "standby" / "slide-golden.json"

_REFERENCE = datetime.fromtimestamp(SWIFT_REFERENCE_DATE_UNIX, UTC)


def swift(seconds: float) -> datetime:
    """The instant ``seconds`` after Swift's reference date."""
    return _REFERENCE + timedelta(seconds=seconds)


DWELL_ENDS = swift(818_000_030)
UPDATED_AT = swift(818_000_000)
INSTANCE = "thor"

STEVE = AgentIdentity(agent_id="steve", display_name="Steve", session="lexi-coordinator")
GRACE = AgentIdentity(agent_id="grace", display_name="Grace", session="horde-coordinator")
DREAM = AgentIdentity(agent_id="dream", display_name="Dream", session="dream")

TEXT_TITLE = "Build 2634 is on TestFlight"
TEXT_BODY = (
    "- **What’s in it:** the Mac sidebar search, the quieter Voice tab top, and the "
    "transcript scroll fix.\n"
    "- **Waiting on you:** nothing; the StandBy design round runs in "
    "`lex-3037-clock-design`.\n"
    "- **Next:** release notes go out with the 8:00 train.\n\n"
    "Merged as `4f5d903` on `integration`."
)

TEXT = SlideMessage(
    notification_id="n-3051",
    owner_id="owner-1",
    session_id="00000000-0000-4000-8000-000000003051",
    instance_id=INSTANCE,
    session_name="lexi-coordinator",
    engine="claude",
    kind="milestone",
    at=swift(817_999_980),
    title=TEXT_TITLE,
    body=TEXT_BODY,
    agent=STEVE,
)
WIDE = SlideMessage(
    notification_id="thumb-3052-chart",
    owner_id="owner-1",
    session_id="00000000-0000-4000-8000-000000003052",
    instance_id=INSTANCE,
    session_name="horde-coordinator",
    engine="claude",
    kind="info",
    at=swift(817_999_820),
    title="Fleet is busy tonight",
    body="42 sessions on three nodes; quota at **61%**.",
    image=SlideImage(path="/signed", aspect=1.78, caption="GPU quota, last 8 hours"),
    agent=GRACE,
)
TALL = SlideMessage(
    notification_id="thumb-3053-screen",
    owner_id="owner-1",
    session_id="00000000-0000-4000-8000-000000003053",
    instance_id=INSTANCE,
    session_name="lexisim-voice-tab",
    engine="codex",
    kind="reply_ready",
    at=swift(817_999_460),
    title="New Voice tab top",
    body=(
        "- **Smaller:** the header is one line now.\n"
        "- **Screenshot:** `voice-tab-top.png`, beside this."
    ),
    image=SlideImage(path="/signed", aspect=0.46, caption="voice-tab-top.png"),
)
DISCREET = SlideMessage(
    notification_id="n-3054",
    owner_id="owner-1",
    session_id="00000000-0000-4000-8000-000000003054",
    instance_id=INSTANCE,
    session_name="dream",
    engine="claude",
    kind="decision",
    at=swift(817_999_640),
    title="Which morning brief?",
    body="Two drafts.",
    agent=DREAM,
)

#: The content-state's one item: the text slide's notification.
TEXT_NOTIFICATION = GuildNotification(
    id=TEXT.notification_id,
    instance_id=INSTANCE,
    seq=1,
    owner_id="owner-1",
    kind="milestone",
    severity="success",
    source="agent",
    title=TEXT_TITLE,
    body=TEXT_BODY,
    session_id=TEXT.session_id,
    session_name=TEXT.session_name,
    engine="claude",
    created_at=TEXT.at,
)
