"""The StandBy slide show's pure parts (LEX-3052): order and timing, privacy,
redaction, Markdown trimming, the size guard and the ``slide`` contract."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from tests.support.push_fakes import guild_notification
from tests.support.standby_golden import (
    DISCREET,
    DWELL_ENDS,
    GOLDEN_PATH,
    GRACE,
    STEVE,
    TALL,
    TEXT,
    TEXT_NOTIFICATION,
    UPDATED_AT,
    WIDE,
)
from volundr.domain.push import (
    GuildNotification,
    live_activity_content_state,
    swift_reference_seconds,
)
from volundr.domain.standby import (
    EMAIL_REDACTED,
    REDACTED,
    SLIDE_MARKDOWN_MAX_BYTES,
    AgentIdentity,
    SlideImage,
    SlideMessage,
    SlideShow,
    SlideTooLargeError,
    StandbyPolicy,
    build_slide,
    fit_slide,
    markdown_blocks,
    message_markdown,
    redact,
    slide_message,
    standby_image_path,
    standby_link_expires,
    thumbnail_key,
    trim_markdown,
)

T0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
PROJECT = "ec956870-f116-4730-85be-ae5c97c0e89c"


def message(n: int, *, at: datetime | None = None, kind: str = "milestone") -> SlideMessage:
    return SlideMessage(
        notification_id=f"n-{n}",
        owner_id="owner-1",
        session_id=f"s-{n}",
        instance_id="inst-thor",
        session_name=f"worker-{n}",
        engine="claude",
        kind=kind,
        at=at or T0 + timedelta(seconds=n),
        title=f"Update {n}",
        body="Body",
    )


def ids(show: SlideShow, now: datetime, steps: int, *, every: float = 30) -> list[str | None]:
    """Advance ``steps`` dwells; the id put up each time (``None``: nothing)."""
    shown: list[str | None] = []
    for index in range(steps):
        result = show.advance(now + timedelta(seconds=every * index))
        shown.append(result.step.message.notification_id if result.step else None)
    return shown


class TestShowOrder:
    def test_new_messages_go_newest_first(self):
        show = SlideShow(dwell_seconds=30, cycle_slides=12)
        for n in (1, 3, 2):
            show.offer(message(n))

        assert ids(show, T0, 3) == ["n-3", "n-2", "n-1"]

    def test_with_nothing_new_it_cycles_then_holds_on_the_newest(self):
        show = SlideShow(dwell_seconds=30, cycle_slides=12)
        for n in (1, 2, 3):
            show.offer(message(n))

        shown = ids(show, T0, 8)

        # 3 new, then one cycle starting after the newest and ending on it, then hold.
        assert shown == ["n-3", "n-2", "n-1", "n-2", "n-1", "n-3", None, None]
        assert show.holding
        assert show.current is not None and show.current.message.notification_id == "n-3"

    def test_the_hold_is_reported_once_with_the_completed_cycle(self):
        show = SlideShow(dwell_seconds=30, cycle_slides=12)
        show.offer(message(1))
        show.offer(message(2))
        results = [show.advance(T0 + timedelta(seconds=30 * i)) for i in range(6)]

        holds = [r for r in results if r.hold_started]
        assert len(holds) == 1 and holds[0].cycle_completed

    def test_a_single_message_holds_without_a_cycle(self):
        show = SlideShow(dwell_seconds=30, cycle_slides=12)
        show.offer(message(1))

        assert ids(show, T0, 3) == ["n-1", None, None]
        assert show.holding

    def test_the_cycle_covers_only_the_last_twelve(self):
        show = SlideShow(dwell_seconds=30, cycle_slides=12)
        for n in range(1, 15):
            show.offer(message(n))

        assert show.superseded == 2  # n-1 and n-2 can never come round
        shown = ids(show, T0, 26)
        assert shown[:12] == [f"n-{n}" for n in range(14, 2, -1)]
        assert shown[12:24] == [f"n-{n}" for n in range(13, 2, -1)] + ["n-14"]
        assert shown[24:] == [None, None]

    def test_each_slide_dwells_and_a_mid_dwell_arrival_waits(self):
        show = SlideShow(dwell_seconds=30, cycle_slides=12)
        show.offer(message(1))
        first = show.advance(T0)
        assert first.step is not None and first.step.dwell_ends == T0 + timedelta(seconds=30)

        show.offer(message(2))
        assert show.advance(T0 + timedelta(seconds=10)).step is None
        assert show.advance(T0 + timedelta(seconds=29.9)).step is None
        assert show.next_due(T0 + timedelta(seconds=10)) == T0 + timedelta(seconds=30)

        later = show.advance(T0 + timedelta(seconds=30))
        assert later.step is not None and later.step.message.notification_id == "n-2"

    def test_a_new_message_ends_a_hold_and_restarts_the_cycle(self):
        show = SlideShow(dwell_seconds=30, cycle_slides=12)
        show.offer(message(1))
        show.offer(message(2))
        ids(show, T0, 6)
        assert show.holding and show.next_due(T0 + timedelta(hours=1)) is None

        show.offer(message(3))
        later = T0 + timedelta(hours=1)
        assert show.next_due(later) == show.current.dwell_ends
        assert ids(show, later, 5) == ["n-3", "n-2", "n-1", "n-3", None]

    def test_an_empty_show_is_never_due(self):
        show = SlideShow(dwell_seconds=30, cycle_slides=12)
        assert show.next_due(T0) is None
        assert show.advance(T0).step is None and not show.holding
        show.offer(message(1))
        assert show.next_due(T0) == T0

    def test_an_offered_message_is_not_offered_twice(self):
        show = SlideShow(dwell_seconds=30, cycle_slides=12)
        assert show.offer(message(1))
        assert not show.offer(message(1))
        show.advance(T0)
        assert not show.offer(message(1))
        assert show.message_ids() == {"n-1"}

    def test_settings_are_checked(self):
        with pytest.raises(ValueError):
            SlideShow(dwell_seconds=0, cycle_slides=12)
        with pytest.raises(ValueError):
            SlideShow(dwell_seconds=30, cycle_slides=0)


def policy(**overrides) -> StandbyPolicy:
    values = {
        "projects": frozenset({PROJECT}),
        "kinds": frozenset({"milestone", "reply_ready", "attention", "decision", "error", "info"}),
        "sources": frozenset({"agent"}),
        "exclude_words": frozenset({"private", "personal", "health", "family"}),
        "exclude_session_patterns": ("*voice-runner*", "*voice-call*"),
        "exclude_agents": frozenset({"mail"}),
    }
    values.update(overrides)
    return StandbyPolicy(**values)


def allowed(**overrides) -> GuildNotification:
    values = {"project_id": PROJECT, "session_name": "lex-3052-forge"}
    values.update(overrides)
    return guild_notification(**values)


class TestPrivacy:
    def test_an_allowlisted_session_message_shows(self):
        assert policy().hidden_reason(allowed(), None) is None

    def test_an_empty_allowlist_shows_nothing(self):
        assert policy(projects=frozenset()).hidden_reason(allowed(), None) is not None

    @pytest.mark.parametrize(
        ("overrides", "fragment"),
        [
            ({"project_id": "other-project"}, "allowlist"),
            ({"project_id": None}, "allowlist"),
            ({"session_id": None}, "not a session message"),
            ({"kind": "unknown"}, "kind"),
            ({"source": "system"}, "source"),
            ({"session_name": "lexi-voice-runner-g2"}, "excluded"),
            ({"session_name": "Ring-Voice-Call-1"}, "excluded"),
            ({"session_name": "my-private-notes"}, "excluded word"),
            ({"session_name": "family_trip"}, "excluded word"),
        ],
    )
    def test_filtered_messages_never_show(self, overrides, fragment):
        reason = policy().hidden_reason(allowed(**overrides), None)
        assert reason is not None and fragment in reason

    def test_a_voice_feature_worker_is_not_mistaken_for_a_voice_session(self):
        notification = allowed(session_name="lex-3054-both-voice-answer-once-tag")
        assert policy().hidden_reason(notification, None) is None

    def test_an_excluded_or_personal_agent_never_shows(self):
        mail = AgentIdentity(agent_id="mail", display_name="Mail", session="work-mail")
        lexi = AgentIdentity(
            agent_id="lexi",
            display_name="Lexi",
            session="lexi",
            role="Damien's personal assistant",
        )
        travel = AgentIdentity(
            agent_id="travel", display_name="Travel", session="travel", role="the family's trips"
        )
        for agent in (mail, lexi, travel):
            reason = policy().hidden_reason(allowed(session_name=agent.session), agent)
            assert reason is not None and agent.agent_id in reason
        assert policy().hidden_reason(allowed(session_name=STEVE.session), STEVE) is None


class TestRedaction:
    @pytest.mark.parametrize(
        "secret",
        [
            "sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
            "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            "AKIAABCDEFGHIJKLMNOP",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl",
            "Bearer abc.def-ghi",
            "password=hunter2hunter2",
            "api_key: 12345678abcdef",
            "xoxb-1234567890-abcdefghij",
        ],
    )
    def test_secrets_are_removed(self, secret):
        out = redact(f"before {secret} after")
        assert secret not in out and REDACTED in out
        assert out.startswith("before") and out.endswith("after")

    @pytest.mark.parametrize(
        ("text", "secret"),
        [
            ('{"password": "hunter2"}', "hunter2"),
            ('{"api_key": "x", "n": 2}', '"x"'),
            ("{'secret': 'ab'}", "'ab'"),
            ("config = {'token': 'q1'}", "q1"),
            ("password: x", ": x"),
            ("db:\n  password: pw1\n  user: app", "pw1"),
            ("DB_PASSWORD=pw1 make run", "pw1"),
            ("client_secret = s3", "s3"),
            ('export GITHUB_TOKEN="t0"', "t0"),
            ('pwd="a b c"', "a b c"),
            ("api-key: k", ": k"),
            ('```json\n{\n  "user": "app",\n  "password": "hunter2"\n}\n```', "hunter2"),
            ("```\nSECRET=x\n```", "=x"),
        ],
    )
    def test_credential_assignments_lose_their_value_however_short(self, text, secret):
        """LEX-3052 r2 item 3: quoted keys (JSON, Python), YAML, env files and code
        blocks; short values too. The key stays so the slide still reads."""
        out = redact(text)
        assert secret not in out and REDACTED in out

    def test_words_that_only_contain_a_secret_word_stay(self):
        text = "max_tokens: 1500 and the token count; passwords rotate weekly"
        assert redact(text) == text

    def test_a_credential_in_the_slide_markdown_never_ships(self):
        message = replace(
            TEXT, body='Use this:\n\n```json\n{"password": "hunter2", "port": 5432}\n```'
        )
        built = build_slide(
            message, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=False
        )
        assert "hunter2" not in json.dumps(built.slide)
        assert '"port": 5432' in built.slide["markdown"]

    def test_a_private_key_block_is_removed_whole(self):
        block = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----"
        text = f"Key:\n{block}\nok"
        assert redact(text) == f"Key:\n{REDACTED}\nok"

    def test_emails_are_removed(self):
        assert redact("mail someone@example.com now") == f"mail {EMAIL_REDACTED} now"

    def test_urls_keep_only_their_host(self):
        assert redact("see https://github.com/x/y/pull/3?token=1#a now") == "see github.com now"
        assert redact("[the PR](https://github.com/x/y/pull/3)") == "the PR (github.com)"
        assert redact("![](https://img.example.com/a.png)") == "img.example.com"

    def test_long_hex_and_base64_runs_are_removed_and_shas_stay(self):
        digest = "a" * 20 + "0123456789abcdef0123"
        blob = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0MTIzNDU2Nzg5"
        out = redact(f"sha 4f5d903 and 4f5d9031a2b3 digest {digest} blob {blob}")
        assert "4f5d903 " in out and "4f5d9031a2b3" in out
        assert digest not in out and blob not in out

    def test_a_long_word_without_digits_stays(self):
        word = "Supercalifragilisticexpialidocious-and-more-letters"
        assert redact(word) == word

    def test_home_directories_lose_the_user_name(self):
        assert redact("edit /home/thor/repos/x.py and /Users/xteo/a") == "edit ~/repos/x.py and ~/a"


class TestMarkdown:
    def test_blocks_split_at_blank_lines_and_keep_fences_whole(self):
        text = "# Title\n\npara one\nline two\n\n```\ncode\n\nmore code\n```\n\n- a\n- b"
        assert markdown_blocks(text) == [
            "# Title",
            "para one\nline two",
            "```\ncode\n\nmore code\n```",
            "- a\n- b",
        ]

    def test_short_markdown_is_kept(self):
        trimmed = trim_markdown("  hello  ", 100)
        assert trimmed.text == "hello" and not trimmed.trimmed

    def test_long_markdown_is_cut_at_a_block_boundary(self):
        blocks = [f"Paragraph {n} " + "x" * 80 for n in range(30)]
        trimmed = trim_markdown("\n\n".join(blocks), SLIDE_MARKDOWN_MAX_BYTES)
        assert trimmed.trimmed
        assert len(trimmed.text.encode()) <= SLIDE_MARKDOWN_MAX_BYTES
        assert trimmed.text.split("\n\n") == blocks[: len(trimmed.text.split("\n\n"))]

    def test_one_huge_block_is_cut_at_a_line_then_a_word(self):
        lines = "\n".join(f"line {n} " + "é" * 50 for n in range(40))
        cut = trim_markdown(lines, 300)
        assert cut.trimmed and len(cut.text.encode()) <= 300
        assert all(line.startswith("line ") for line in cut.text.split("\n"))
        words = trim_markdown("word " * 200, 50)
        assert words.text.endswith("word") and len(words.text.encode()) <= 50

    def test_a_cut_code_fence_is_closed(self):
        fence = "```python\n" + "\n".join(f"x = {n}" for n in range(200)) + "\n```"
        cut = trim_markdown(fence, 120)
        assert cut.text.startswith("```python") and cut.text.endswith("\n```")
        assert len(cut.text.encode()) <= 120

    def test_a_zero_budget_leaves_nothing(self):
        assert trim_markdown("abc", 0).text == ""

    def test_the_message_is_its_title_over_its_body(self):
        assert message_markdown("Done", "All green") == "## Done\n\nAll green"
        assert message_markdown("Done", "") == "## Done"
        assert message_markdown("Done", "## Done\n\nAll green") == "## Done\n\nAll green"


LINK = (
    "/api/v1/forge/notifications/n-9/standby-image?expires=1790000000&signature=s"
    "&instance_id=inst-thor"
)


class TestSlides:
    def test_a_slide_carries_the_agent_name_never_the_session_name_as_title(self):
        built = build_slide(
            TEXT, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=False
        )
        assert built.slide["agentName"] == "Steve" and built.slide["agentID"] == "steve"
        assert built.slide["sessionName"] == "lexi-coordinator"

    def test_a_plain_worker_has_no_agent_and_names_its_provider(self):
        built = build_slide(
            TALL, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=True
        )
        assert "agentName" not in built.slide and "agentID" not in built.slide
        assert built.slide["provider"] == "codex"

    def test_media_waits_for_the_thumbnail_notification(self):
        waiting = build_slide(
            WIDE, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=False
        )
        assert "media" not in waiting.slide and waiting.text_fallback and not waiting.media
        ready = build_slide(
            WIDE, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=True
        )
        assert ready.slide["media"]["key"] == thumbnail_key(WIDE.notification_id)
        assert ready.media and not ready.text_fallback

    def test_wide_and_tall_split_at_1_3(self):
        def shape(aspect: float) -> str:
            image = SlideImage(path="/p", aspect=aspect, caption=None)
            item = SlideMessage(**{**TEXT.__dict__, "image": image})
            built = build_slide(
                item, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=True
            )
            return built.slide["media"]["shape"]

        assert shape(1.3) == "wide" and shape(16 / 9) == "wide"
        assert shape(1.29) == "tall" and shape(1.0) == "tall"

    def test_images_off_drops_media_without_counting_a_fallback(self):
        built = build_slide(
            WIDE, dwell_ends=DWELL_ENDS, discreet=False, images=False, media_ready=True
        )
        assert "media" not in built.slide and not built.text_fallback

    def test_discreet_shows_who_and_when_only(self):
        built = build_slide(
            DISCREET, dwell_ends=DWELL_ENDS, discreet=True, images=True, media_ready=True
        )
        assert built.slide["markdown"] == "" and built.slide["discreet"] is True
        assert "media" not in built.slide and not built.text_fallback

    def test_every_shipped_string_is_redacted_and_clipped(self):
        item = SlideMessage(
            **{
                **TEXT.__dict__,
                "session_name": "x" * 40,
                "body": "token=abcdefgh12345678 mail a@b.co see https://h.example/p",
                "image": SlideImage(path="/p", aspect=2.0, caption="https://h.example/" + "c" * 80),
                "agent": AgentIdentity(agent_id="a", display_name="N" * 30, session="s"),
            }
        )
        slide = build_slide(
            item, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=True
        ).slide
        assert len(slide["sessionName"]) == 32 and len(slide["agentName"]) == 20
        assert "abcdefgh12345678" not in slide["markdown"] and "a@b.co" not in slide["markdown"]
        assert "/p" not in slide["markdown"] and "h.example" in slide["markdown"]
        assert slide["media"]["caption"] == "h.example"

    def test_an_unknown_kind_goes_as_info(self):
        item = SlideMessage(**{**TEXT.__dict__, "kind": "something-new"})
        built = build_slide(
            item, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=False
        )
        assert built.slide["kind"] == "info"

    def test_a_long_message_is_trimmed_to_the_contract(self):
        item = SlideMessage(**{**TEXT.__dict__, "body": "\n\n".join(["para " + "y" * 200] * 20)})
        built = build_slide(
            item, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=False
        )
        assert built.markdown_trimmed
        assert len(built.slide["markdown"].encode()) <= SLIDE_MARKDOWN_MAX_BYTES

    def test_a_notification_becomes_a_show_message(self):
        notification = guild_notification(
            "n-9",
            project_id=PROJECT,
            image_url="/api/v1/forge/notifications/n-9/image?instance_id=inst-thor",
            image_width=1600,
            image_height=900,
            image_alt="chart.png",
            image_standby_url=LINK,
        )
        item = slide_message(notification, GRACE, now=T0)
        assert item.image is not None and item.image.shape == "wide"
        assert item.image.path == LINK
        assert standby_link_expires(LINK) == 1_790_000_000
        assert item.agent is GRACE and item.at == notification.created_at

    def test_an_image_without_a_signed_link_has_no_path(self):
        notification = guild_notification(
            "n-9", image_url="/x", image_width=10, image_height=10, image_standby_url=None
        )
        assert standby_image_path(notification) is None
        assert slide_message(notification, None, now=T0).image.path is None
        assert standby_link_expires("/x?signature=s") is None

    def test_a_pending_image_has_no_standby_rendition_yet(self):
        pending = guild_notification(image_url="/api/v1/forge/notifications/n-1/image")
        assert standby_image_path(pending) is None
        assert slide_message(pending, None, now=T0).image is None

    def test_a_message_without_a_session_is_refused(self):
        with pytest.raises(ValueError):
            slide_message(guild_notification(session_id=None), None, now=T0)

    def test_a_message_without_a_time_takes_now(self):
        assert slide_message(guild_notification(created_at=None), None, now=T0).at == T0


class TestSizeGuard:
    def measure(self, overhead: int):
        return lambda slide: overhead + len(json.dumps(slide, ensure_ascii=False).encode())

    def test_a_slide_that_fits_is_left_alone(self):
        slide = build_slide(
            TEXT, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=False
        ).slide
        fitted = fit_slide(slide, self.measure(100), 3800)
        assert fitted.slide == slide and fitted.trims == ()

    def test_an_oversize_slide_loses_blocks_then_the_caption(self):
        body = "\n\n".join(f"Block {n} " + "z" * 100 for n in range(12))
        item = SlideMessage(**{**WIDE.__dict__, "body": body})
        slide = build_slide(
            item, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=True
        ).slide
        size = self.measure(0)(slide)

        fitted = fit_slide(slide, self.measure(0), size - 400)
        assert fitted.trims and fitted.trims[0].startswith("markdown")
        assert self.measure(0)(fitted.slide) <= size - 400
        assert fitted.slide["media"]["caption"] == WIDE.image.caption
        kept = fitted.slide["markdown"].split("\n\n")
        assert all(block in slide["markdown"].split("\n\n") for block in kept[:-1])

        bare = {**slide, "markdown": ""}
        tight = fit_slide(slide, self.measure(0), self.measure(0)(bare) - 5)
        assert tight.slide["markdown"] == "" and "caption" not in tight.slide["media"]
        assert tight.trims[-1] == "caption dropped"

    def test_a_slide_that_cannot_fit_raises(self):
        slide = build_slide(
            TEXT, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=False
        ).slide
        with pytest.raises(SlideTooLargeError):
            fit_slide(slide, self.measure(5000), 3800)


#: ``Slide``'s keys, exactly as the Swift contract names them (LEX-3051).
SLIDE_KEYS = {
    "sessionID",
    "instanceID",
    "agentID",
    "agentName",
    "sessionName",
    "provider",
    "kind",
    "at",
    "markdown",
    "media",
    "dwellEnds",
    "discreet",
}
REQUIRED_SLIDE_KEYS = {
    "sessionID",
    "sessionName",
    "kind",
    "at",
    "markdown",
    "dwellEnds",
    "discreet",
}
MEDIA_KEYS = {"key", "shape", "aspect", "caption"}


class TestContract:
    """S1's golden fixture, copied verbatim (LEX-3051 bc3a151be): Forge builds it."""

    @staticmethod
    def golden() -> dict:
        return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))

    def test_the_golden_slides_are_what_forge_sends(self):
        built = {
            "text": build_slide(
                TEXT, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=False
            ),
            "wide": build_slide(
                WIDE, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=True
            ),
            "tall": build_slide(
                TALL, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=True
            ),
            "discreet": build_slide(
                DISCREET, dwell_ends=DWELL_ENDS, discreet=True, images=True, media_ready=True
            ),
        }
        slides = self.golden()["slides"]
        assert set(slides) == {"text", "wide", "tall", "discreet"}
        for name, slide in built.items():
            assert json.loads(json.dumps(slide.slide, ensure_ascii=False)) == slides[name], name

    def test_the_golden_content_state_is_what_forge_sends(self):
        state = live_activity_content_state(
            [TEXT_NOTIFICATION], unread_count=1, updated_at=UPDATED_AT, origin="Thor"
        )
        state["slide"] = build_slide(
            TEXT, dwell_ends=DWELL_ENDS, discreet=False, images=True, media_ready=False
        ).slide
        assert json.loads(json.dumps(state, ensure_ascii=False)) == self.golden()["contentState"]

    def test_the_golden_keys_and_types_match_the_swift_slide(self):
        slides = self.golden()["slides"]
        for slide in slides.values():
            assert REQUIRED_SLIDE_KEYS <= set(slide) <= SLIDE_KEYS
            assert isinstance(slide["at"], float) and isinstance(slide["dwellEnds"], float)
            assert isinstance(slide["discreet"], bool)
            if "media" in slide:
                media = slide["media"]
                assert {"key", "shape", "aspect"} <= set(media) <= MEDIA_KEYS
                assert media["shape"] in {"wide", "tall"}
                assert isinstance(media["aspect"], float)
        assert slides["wide"]["media"]["shape"] == "wide"
        assert slides["tall"]["media"]["shape"] == "tall"
        assert slides["discreet"]["markdown"] == "" and "media" not in slides["discreet"]

    def test_dates_are_swift_reference_seconds(self):
        text = self.golden()["slides"]["text"]
        assert text["at"] == swift_reference_seconds(TEXT.at) == 817_999_980.0
        assert swift_reference_seconds(DWELL_ENDS) == text["dwellEnds"]
