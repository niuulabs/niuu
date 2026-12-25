"""present-file: stage a host file, emit a durable present_file turn, serve it by opaque id.

Covers the in-app SendUserFile analogue end to end at the broker app: POST /api/present-file stages
copy + emits a self-contained conversation.turn carrying a present_file tool_use part, and
GET /api/files/presented/{file_id} serves the staged bytes by opaque id (traversal-safe).
"""

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch, module_broker_runtime):
    from skuld import broker as bmod
    from skuld import broker_api as api_mod

    # Stage into a temp dir and capture durable-log and live-broadcast parity.
    monkeypatch.setattr(api_mod, "_presented_staging_dir", lambda: tmp_path / "staging")
    monkeypatch.setattr(bmod.broker, "workspace_dir", str(tmp_path))
    logged: list = []
    broadcast: list = []

    async def _fake_broadcast(frame):
        broadcast.append(frame)

    monkeypatch.setattr(bmod.broker, "_enqueue_event_log", logged.append)
    monkeypatch.setattr(bmod.broker, "_save_conversation_history", lambda: None)
    monkeypatch.setattr(bmod.broker._channels, "broadcast", _fake_broadcast)
    monkeypatch.setattr(bmod.broker, "_conversation_turns", [])
    api_mod._presented_registry.clear()
    c = TestClient(
        bmod.app,
        headers={
            "authorization": module_broker_runtime.authorization,
            "x-niuu-room-role": "owner",
        },
    )
    c.logged = logged  # type: ignore[attr-defined]
    c.broadcast = broadcast  # type: ignore[attr-defined]
    return c


def test_present_file_end_to_end(client, tmp_path):
    payload = b"%PDF-1.4 hello world"
    src = tmp_path / "report.pdf"
    src.write_bytes(payload)

    r = client.post("/api/present-file", json={"path": str(src), "caption": "the report"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "report.pdf"
    assert body["mime"] == "application/pdf"
    assert body["size"] == len(payload)
    fid = body["file_id"]
    assert fid.startswith("pf_") and len(fid) == 35

    # One identical turn lands in live memory, durable log, and broadcast.
    from skuld import broker as bmod

    assert len(bmod.broker._conversation_turns) == 1
    mem = bmod.broker._conversation_turns[0]
    assert mem.role == "assistant"
    assert mem.parts[0]["name"] == "present_file"

    assert len(client.logged) == 1
    frame = client.logged[0]
    assert frame["type"] == "conversation.turn"
    turn = frame["turn"]
    assert turn["role"] == "assistant"
    assert turn["id"] == mem.id
    part = turn["parts"][0]
    assert part["type"] == "tool_use" and part["name"] == "present_file"
    assert part["input"]["file_id"] == fid
    assert part["input"]["caption"] == "the report"
    assert turn["metadata"].get("present_file") is True

    assert len(client.broadcast) == 1
    assert client.broadcast[0]["turn"]["id"] == mem.id

    hist = client.get("/api/conversation/history").json()
    assert mem.id in [item["id"] for item in hist["turns"]]

    # download by opaque id returns the staged bytes verbatim
    d = client.get(f"/api/files/presented/{fid}")
    assert d.status_code == 200
    assert d.content == payload


def test_a_presented_file_records_where_it_was_in_the_session(client, tmp_path, monkeypatch):
    """Its links in the conversation find the durable copy once the session's files are gone."""
    from skuld import broker as bmod

    home = tmp_path / "home"
    (tmp_path / "docs").mkdir()
    (home / "artifacts").mkdir(parents=True)
    monkeypatch.setattr(bmod.broker._settings, "home_dir", str(home))
    (tmp_path / "docs" / "plan.md").write_text("# Plan")
    (home / "artifacts" / "diagram.svg").write_text("<svg/>")

    client.post("/api/present-file", json={"path": str(tmp_path / "docs" / "plan.md")})
    client.post(
        "/api/present-file", json={"path": "~/artifacts/diagram.svg".replace("~", str(home))}
    )

    paths = [frame["turn"]["parts"][0]["input"]["path"] for frame in client.logged]
    assert paths == ["/workspace/docs/plan.md", "/home/artifacts/diagram.svg"]


def test_a_run_member_shares_what_it_presents_with_the_runs_room(client, tmp_path, monkeypatch):
    from skuld import broker as bmod

    shared: list = []

    class _Sharer:
        async def presented(self, record):
            shared.append(record)

    monkeypatch.setattr(bmod.broker, "_work_sharer", _Sharer())
    (tmp_path / "review.md").write_text("# Review")

    r = client.post("/api/present-file", json={"path": str(tmp_path / "review.md")})

    assert r.status_code == 200, r.text
    [record] = shared
    assert record["file_id"] == r.json()["file_id"]
    assert record["name"] == "review.md"


def test_title_overrides_name(client, tmp_path):
    src = tmp_path / "raw.bin"
    src.write_bytes(b"x")
    r = client.post("/api/present-file", json={"path": str(src), "title": "Pretty Name.bin"})
    assert r.status_code == 200
    assert r.json()["name"] == "Pretty Name.bin"


def test_present_file_log_escapes_forged_newline(client, tmp_path, caplog):
    src = tmp_path / "raw.bin"
    src.write_bytes(b"x")
    title = "report\nFORGED"
    caplog.set_level("INFO", logger="skuld.broker")

    response = client.post("/api/present-file", json={"path": str(src), "title": title})

    assert response.status_code == 200
    message = next(
        record.getMessage() for record in caplog.records if "staged" in record.getMessage()
    )
    assert title not in message
    assert "report\\nFORGED" in message


def test_present_file_rejects_bad_input(client):
    assert client.post("/api/present-file", json={}).status_code == 400
    response = client.post("/api/present-file", json={"path": "/no/such/file/xyz"})
    assert response.status_code == 400
    # opaque-id guard: a client-supplied path can never reach the filesystem
    assert client.get("/api/files/presented/not-an-id").status_code == 400
    assert client.get("/api/files/presented/../../etc/passwd").status_code in (400, 404)
    assert client.get("/api/files/presented/pf_" + "0" * 32).status_code == 404


def test_present_file_size_cap(client, tmp_path, monkeypatch):
    from skuld import broker as bmod

    monkeypatch.setattr(bmod.broker._settings, "max_presented_file_bytes", 8)
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 100)
    assert client.post("/api/present-file", json={"path": str(big)}).status_code == 413


def test_registry_rebuild_recovers_after_restart(client, tmp_path):
    from skuld import broker_api as api_mod

    src = tmp_path / "doc.txt"
    src.write_bytes(b"recovered")
    fid = client.post("/api/present-file", json={"path": str(src)}).json()["file_id"]
    # Simulate a broker restart: the in-memory registry is lost, then rebuilt from the staging dir.
    api_mod._presented_registry.clear()
    api_mod._rebuild_presented_registry()
    assert fid in api_mod._presented_registry
    assert client.get(f"/api/files/presented/{fid}").content == b"recovered"


@pytest.mark.parametrize("authorization", [None, "Bearer wrong", "Basic abc", "Bearer "])
def test_present_file_requires_the_loopback_secret(client, tmp_path, authorization):
    src = tmp_path / "doc.txt"
    src.write_bytes(b"secret-guarded")
    headers = {"authorization": authorization} if authorization is not None else {}
    unauthenticated = TestClient(client.app, headers=headers)
    response = unauthenticated.post("/api/present-file", json={"path": str(src)})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert client.logged == []


def test_configured_staging_dir_is_created_outside_the_home(tmp_path, monkeypatch):
    from skuld import broker as bmod
    from skuld import broker_api as api_mod

    target = tmp_path / "presented" / "session-1"
    monkeypatch.setattr(bmod.broker._settings, "presented_files_dir", str(target))
    monkeypatch.setattr(bmod.broker._settings, "home_dir", str(tmp_path / "missing-home"))
    staged = api_mod._presented_staging_dir()
    assert staged == target.resolve()
    assert (target.stat().st_mode & 0o777) == 0o700


def test_local_mode_accepts_files_from_the_real_home(tmp_path, monkeypatch, module_broker_runtime):
    """Local mode: home_dir is the HOME the agent runs with and staging is explicit."""
    from skuld import broker as bmod
    from skuld import broker_api as api_mod

    home = tmp_path / "home"
    (home / "notes").mkdir(parents=True)
    report = home / "notes" / "report.md"
    report.write_text("# from home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    staging = tmp_path / "state" / "presented"
    monkeypatch.setattr(bmod.broker, "workspace_dir", str(workspace))
    monkeypatch.setattr(bmod.broker._settings, "home_dir", str(home))
    monkeypatch.setattr(bmod.broker._settings, "presented_files_dir", str(staging))
    monkeypatch.setattr(bmod.broker, "_enqueue_event_log", lambda frame: None)
    monkeypatch.setattr(bmod.broker, "_save_conversation_history", lambda: None)
    monkeypatch.setattr(bmod.broker, "_conversation_turns", [])

    async def _no_broadcast(frame):
        return None

    monkeypatch.setattr(bmod.broker._channels, "broadcast", _no_broadcast)
    api_mod._presented_registry.clear()
    client = TestClient(bmod.app, headers={"authorization": module_broker_runtime.authorization})

    response = client.post("/api/present-file", json={"path": str(report)})

    assert response.status_code == 200, response.text
    fid = response.json()["file_id"]
    assert (staging / fid / "content").read_text() == "# from home"
    assert client.get(f"/api/files/presented/{fid}").content == b"# from home"
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("x")
    refused = client.post("/api/present-file", json={"path": str(outside)})
    assert refused.status_code == 400
    # LEX-1515: the refusal names both roots and how to get a scratch file in.
    detail = refused.json()["detail"]
    assert "outside the session roots" in detail
    assert bmod.broker._settings.home_path in detail or "home (" in detail
    assert "~/tmp" in detail


def test_broker_serves_presented_files_inline_and_sandboxed(client, tmp_path):
    """Judge R16-1 at the source: the broker's own route (and so every proxy in front of it,
    /s/{id}/api/... included) sends the sandbox, nosniff and no caching, inline like the
    durable copy. A PDF keeps nosniff but no sandbox, which would stop Chrome showing it."""
    html = tmp_path / "page.html"
    html.write_text("<script>alert(1)</script>")
    fid = client.post("/api/present-file", json={"path": str(html)}).json()["file_id"]
    r = client.get(f"/api/files/presented/{fid}")
    assert r.headers["content-security-policy"] == "sandbox"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, no-store"
    assert r.headers["content-disposition"].startswith("inline")
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    fid = client.post("/api/present-file", json={"path": str(pdf)}).json()["file_id"]
    r = client.get(f"/api/files/presented/{fid}")
    assert "content-security-policy" not in r.headers
    assert r.headers["x-content-type-options"] == "nosniff"


def test_the_session_prompt_states_where_present_file_reads_from():
    """LEX-1515: the prompt every session gets must not promise /tmp."""
    from skuld.transports.session_tools import capability_instructions

    text = capability_instructions(forge_mcp_server=None)
    assert "workspace or your home directory" in text
    assert "~/tmp/" in text
    assert "ANY path" not in text


def test_keyed_presents_are_numbered_versions_of_one_artifact(client, tmp_path):
    from skuld import broker as bmod

    src = tmp_path / "plan.md"
    src.write_text("# Plan v1")
    first = client.post("/api/present-file", json={"path": str(src), "artifact_key": "plan"})
    src.write_text("# Plan v2")
    second = client.post("/api/present-file", json={"path": str(src), "artifact_key": "plan"})
    other = client.post("/api/present-file", json={"path": str(src), "artifact_key": "spec"})
    plain = client.post("/api/present-file", json={"path": str(src)})
    assert {r.status_code for r in (first, second, other, plain)} == {200}

    one, two = first.json(), second.json()
    provider_key = f"{bmod.broker.session_id}:plan"
    assert (one["provider_key"], one["revision_id"], one["version_label"]) == (
        provider_key,
        one["file_id"],
        "v1",
    )
    assert (two["provider_key"], two["version_label"]) == (provider_key, "v2")
    assert other.json()["version_label"] == "v1"
    assert "provider_key" not in plain.json() and "version_label" not in plain.json()

    parts = [frame["turn"]["parts"][0]["input"] for frame in client.logged]
    assert [(p.get("artifact_key"), p.get("version_label")) for p in parts] == [
        ("plan", "v1"),
        ("plan", "v2"),
        ("spec", "v1"),
        (None, None),
    ]


def test_malformed_artifact_key_is_refused(client, tmp_path):
    src = tmp_path / "plan.md"
    src.write_text("x")
    response = client.post("/api/present-file", json={"path": str(src), "artifact_key": "../p"})
    assert response.status_code == 400
    assert "artifact_key" in response.json()["detail"]
    assert client.logged == []


async def test_a_flock_member_presents_a_workspace_file_over_the_mesh(client, tmp_path):
    from skuld import broker_api as api_mod

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "plan.md").write_text("# Plan")
    reply = await api_mod.present_peer_file(
        {"type": "present_file", "path": "docs/plan.md", "artifact_key": "plan", "title": "Plan"}
    )
    assert reply["status"] == "complete"
    assert (reply["name"], reply["version_label"]) == ("Plan", "v1")
    assert client.logged[0]["turn"]["parts"][0]["input"]["artifact_key"] == "plan"


async def test_a_flock_member_cannot_present_outside_the_workspace(client, tmp_path, monkeypatch):
    from skuld import broker as bmod
    from skuld import broker_api as api_mod

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(bmod.broker, "workspace_dir", str(workspace))
    (tmp_path / "secret.txt").write_text("token")

    absolute = await api_mod.present_peer_file({"path": str(tmp_path / "secret.txt")})
    escaped = await api_mod.present_peer_file({"path": "../secret.txt"})
    missing = await api_mod.present_peer_file({})
    assert [r["status"] for r in (absolute, escaped, missing)] == ["error"] * 3
    assert "relative" in absolute["error"] and "outside the session workspace" in escaped["error"]
    assert escaped["http_status"] == 400
    assert client.logged == []


def test_a_missing_home_names_itself_and_the_remedy(tmp_path, monkeypatch, module_broker_runtime):
    """A Mac host session once ran with Skuld's home at the cluster layout
    (/volundr/sessions/<id>/home), which does not exist there: every present-file failed
    with a bare "could not stage file". The answer must say why."""
    from skuld import broker as bmod
    from skuld import broker_api as api_mod

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    report = workspace / "plan.md"
    report.write_text("# rev 4")
    missing = tmp_path / "volundr" / "sessions" / "s1" / "home"
    monkeypatch.setattr(bmod.broker, "workspace_dir", str(workspace))
    monkeypatch.setattr(bmod.broker._settings, "home_dir", str(missing))
    monkeypatch.setattr(bmod.broker._settings, "presented_files_dir", "")
    api_mod._presented_registry.clear()
    client = TestClient(bmod.app, headers={"authorization": module_broker_runtime.authorization})

    response = client.post("/api/present-file", json={"path": str(report)})

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail.startswith("could not stage file: ")
    assert f"the session home {missing} does not exist" in detail
    assert "SKULD__HOME_DIR" in detail


def test_registry_rebuild_with_a_missing_home_logs_the_reason_as_an_error(
    tmp_path, monkeypatch, caplog
):
    from skuld import broker as bmod
    from skuld import broker_api as api_mod

    monkeypatch.setattr(bmod.broker._settings, "home_dir", str(tmp_path / "missing-home"))
    monkeypatch.setattr(bmod.broker._settings, "presented_files_dir", "")

    with caplog.at_level("ERROR", logger="skuld.broker"):
        api_mod._rebuild_presented_registry()

    assert any(
        record.levelname == "ERROR" and "does not exist" in record.getMessage()
        for record in caplog.records
    )


def test_present_file_has_no_size_cap_unless_one_is_set(client, tmp_path, monkeypatch):
    from skuld import broker as bmod
    from skuld.config import SkuldSettings

    assert SkuldSettings().max_presented_file_bytes == 0
    monkeypatch.setattr(bmod.broker._settings, "max_presented_file_bytes", 0)
    big = tmp_path / "big.bin"
    with big.open("wb") as handle:
        handle.truncate(60 * 1024 * 1024)  # sparse: past the old 50 MiB cap
    response = client.post("/api/present-file", json={"path": str(big)})
    assert response.status_code == 200, response.text
    assert response.json()["size"] == 60 * 1024 * 1024


# --- card: false — forge-notify --attach stages without a card (LEX-3058) ------------


def test_card_false_stages_the_same_way_without_a_card(client, tmp_path):
    from skuld import broker as bmod
    from skuld import broker_api as api_mod

    src = tmp_path / "q3.pdf"
    src.write_bytes(b"%PDF-1.4 q3")
    response = client.post("/api/present-file", json={"path": str(src), "card": False})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "q3.pdf" and body["mime"] == "application/pdf"
    fid = body["file_id"]
    # Staged and servable like any presented file ...
    assert fid in api_mod._presented_registry
    served = client.get(f"/api/files/presented/{fid}")
    assert served.status_code == 200 and served.content == b"%PDF-1.4 q3"
    # ... but no turn: nothing in history, the durable log or the live channel.
    assert bmod.broker._conversation_turns == []
    assert client.logged == [] and client.broadcast == []


def test_card_must_be_a_boolean(client, tmp_path):
    src = tmp_path / "a.md"
    src.write_text("# a")
    response = client.post("/api/present-file", json={"path": str(src), "card": "false"})
    assert response.status_code == 400
    assert response.json()["detail"] == "card must be true or false"


def test_card_false_refusals_are_coded_and_card_true_ones_unchanged(
    client, tmp_path, tmp_path_factory, monkeypatch
):
    from skuld import broker as bmod

    outside = tmp_path_factory.mktemp("outside") / "report.pdf"
    outside.write_bytes(b"%PDF")
    plain = client.post("/api/present-file", json={"path": str(outside)})
    coded = client.post("/api/present-file", json={"path": str(outside), "card": False})
    assert plain.status_code == coded.status_code == 400
    message = plain.json()["detail"]
    assert isinstance(message, str) and "/tmp is outside both" in message
    # The same message present-file gives, with a code.
    assert coded.json()["detail"] == {"code": "path_outside_roots", "message": message}

    missing = client.post(
        "/api/present-file", json={"path": str(tmp_path / "nope.pdf"), "card": False}
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == {"code": "file_not_found", "message": "no such file"}
    folder = client.post("/api/present-file", json={"path": str(tmp_path), "card": False})
    assert folder.json()["detail"]["code"] == "not_a_file"
    assert client.post("/api/present-file", json={"card": False}).json()["detail"] == {
        "code": "path_required",
        "message": "path is required",
    }

    monkeypatch.setattr(bmod.broker._settings, "max_presented_file_bytes", 2)
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 10)
    too_big = client.post("/api/present-file", json={"path": str(big), "card": False})
    assert too_big.status_code == 413
    assert too_big.json()["detail"]["code"] == "file_too_large"
    assert client.post("/api/present-file", json={"path": str(big)}).json()["detail"] == (
        "file exceeds max_presented_file_bytes"
    )


# --- keyed stages: a forge-notify retry reuses its copy (LEX-3058 r1) ---------------


@pytest.fixture
def offline(monkeypatch):
    """No durable upload: the copy stays staged as is (other broker tests in the same
    process can leave the module broker pointed at a Forge)."""
    from skuld import broker_api as api_mod

    async def not_uploaded(*_args, **_kwargs):
        return None

    monkeypatch.setattr(api_mod, "upload_presented_file", not_uploaded)


def _keyed(client, src, key="digest-1400", index=0):
    return client.post(
        "/api/present-file",
        json={"path": str(src), "card": False, "idempotency_key": key, "index": index},
    )


def test_a_keyed_stage_gets_the_keys_id_and_a_retry_reuses_the_copy(client, tmp_path, offline):
    from skuld import broker as bmod
    from skuld import broker_api as api_mod
    from skuld.forge_mcp.host import keyed_attachment_file_id

    src = tmp_path / "q3.pdf"
    src.write_bytes(b"%PDF-1.4 q3")
    first = _keyed(client, src)
    assert first.status_code == 200, first.text
    expected = keyed_attachment_file_id(str(bmod.broker.session_id), "digest-1400", 0)
    assert first.json()["file_id"] == expected
    assert "reused" not in first.json()

    again = [_keyed(client, src) for _ in range(2)]
    for response in again:
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["file_id"] == expected and body["reused"] is True
        assert body["name"] == "q3.pdf" and body["size"] == len(b"%PDF-1.4 q3")
    # One staged copy, whatever the number of tries.
    assert sorted(p.name for p in (tmp_path / "staging").iterdir()) == [expected]
    assert api_mod._presented_registry[expected].endswith("content")
    # Another position or key is another file.
    assert _keyed(client, src, index=1).json()["file_id"] != expected
    assert _keyed(client, src, key="other").json()["file_id"] != expected
    assert client.logged == [] and client.broadcast == []


def test_a_refused_keyed_copy_is_staged_again_under_the_same_id(client, tmp_path, monkeypatch):
    """r2 A: a copy Forge refused once (quota, a rotated token) does not block its key."""
    from skuld import broker_api as api_mod
    from skuld.presented_durable import REFUSED_MARKER

    uploads: list[str] = []

    async def refuse_then_keep(_broker, file_id, staged, **_kwargs):
        uploads.append(file_id)
        if len(uploads) == 1:
            (staged.parent / REFUSED_MARKER).write_text('{"status": 401}')
            return None
        return {"url": f"/files/{file_id}"}

    monkeypatch.setattr(api_mod, "upload_presented_file", refuse_then_keep)
    src = tmp_path / "q3.pdf"
    src.write_bytes(b"%PDF q3")
    first = _keyed(client, src).json()
    assert first["durable"] is False
    again = _keyed(client, src)
    assert again.status_code == 200, again.text
    body = again.json()
    assert body["file_id"] == first["file_id"]
    assert body["durable"] is True and "reused" not in body
    assert uploads == [first["file_id"], first["file_id"]]
    staged = tmp_path / "staging" / first["file_id"]
    assert not (staged / REFUSED_MARKER).exists()
    assert (staged / "content").read_bytes() == b"%PDF q3"


def test_rebuilt_bytes_under_a_stored_key_answer_the_duplicate(
    client, tmp_path, offline, monkeypatch
):
    """r2 B: Forge already has the key's notification, so new bytes are a duplicate."""
    from skuld import broker_api as api_mod

    duplicate = {"notification_id": "n-1", "state": "duplicate", "attachments": []}
    asked: list[str] = []

    async def stored(key):
        asked.append(key)
        return duplicate

    monkeypatch.setattr(api_mod, "_keyed_notification", stored)
    src = tmp_path / "report.pdf"
    src.write_bytes(b"%PDF built 10:00")
    file_id = _keyed(client, src).json()["file_id"]
    src.write_bytes(b"%PDF built 10:05")
    again = _keyed(client, src)
    assert again.status_code == 200, again.text
    assert again.json() == {"duplicate": duplicate}
    assert asked == ["digest-1400"]
    # The stored copy is untouched.
    assert client.get(f"/api/files/presented/{file_id}").content == b"%PDF built 10:00"


def test_a_keyed_restage_with_other_bytes_is_refused(client, tmp_path, offline, monkeypatch):
    from skuld import broker_api as api_mod

    async def never_sent(_key):
        return None

    monkeypatch.setattr(api_mod, "_keyed_notification", never_sent)
    src = tmp_path / "q3.pdf"
    src.write_bytes(b"%PDF one")
    file_id = _keyed(client, src).json()["file_id"]
    src.write_bytes(b"%PDF two")
    refused = _keyed(client, src)
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert detail["code"] == "idempotency_key_conflict"
    assert file_id in detail["message"] and "new key" in detail["message"]
    served = client.get(f"/api/files/presented/{file_id}")
    assert served.content == b"%PDF one"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"idempotency_key": "has space", "index": 0}, "invalid_idempotency_key"),
        ({"idempotency_key": "k"}, "invalid_index"),
        ({"idempotency_key": "k", "index": 6}, "invalid_index"),
        ({"idempotency_key": "k", "index": True}, "invalid_index"),
    ],
)
def test_a_keyed_stage_checks_its_key_and_index(client, tmp_path, body, code):
    src = tmp_path / "a.md"
    src.write_text("# a")
    response = client.post("/api/present-file", json={"path": str(src), "card": False, **body})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == code
    assert not (tmp_path / "staging").exists() or not any((tmp_path / "staging").iterdir())


def test_a_key_needs_card_false(client, tmp_path):
    src = tmp_path / "a.md"
    src.write_text("# a")
    response = client.post(
        "/api/present-file", json={"path": str(src), "idempotency_key": "k", "index": 0}
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "idempotency_key goes with card: false only"


def test_card_false_reports_a_full_store_as_storage_full(client, tmp_path, monkeypatch):
    from skuld import broker_api as api_mod
    from skuld.presented_durable import PresentedFileQuotaRefusedError

    async def _refuse(*_args, **_kwargs):
        raise PresentedFileQuotaRefusedError("raise presented_files.max_total_bytes")

    monkeypatch.setattr(api_mod, "upload_presented_file", _refuse)
    src = tmp_path / "a.md"
    src.write_text("# a")
    response = client.post("/api/present-file", json={"path": str(src), "card": False})
    assert response.status_code == 507
    assert response.json()["detail"] == {
        "code": "storage_full",
        "message": "raise presented_files.max_total_bytes",
    }
    assert api_mod._presented_registry == {}
