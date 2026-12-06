"""The webhook subscription routes: the owner's own, with their own login."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from niuu.domain.models import Principal
from tests.test_ting.stubs import InMemoryNotificationSubscriptions
from ting.adapters.inbound.auth import extract_principal
from ting.api.notification_subscriptions import create_notification_subscriptions_router

OWNER = Principal(user_id="owner-1", email="owner@example.com", tenant_id="default", roles=[])
OTHER = Principal(user_id="owner-2", email="other@example.com", tenant_id="default", roles=[])
PATH = "/api/v1/ting/notification-subscriptions"
HOOK = "https://hooks.example.com/ting"


class Api:
    def __init__(self, *, allow_anonymous_dev: bool = False) -> None:
        self.rows = InMemoryNotificationSubscriptions()
        self.principal = OWNER
        self.app = FastAPI()
        self.app.include_router(create_notification_subscriptions_router())
        self.app.state.notification_sub_repo = self.rows
        self.app.state.settings = SimpleNamespace(
            auth=SimpleNamespace(allow_anonymous_dev=allow_anonymous_dev)
        )
        self.app.dependency_overrides[extract_principal] = lambda: self.principal
        self.client = TestClient(self.app)

    def create(self, **config: object) -> dict:
        response = self.client.post(
            PATH,
            json={"channel": "webhook", "config": {"url": HOOK, "secret": "s3cret", **config}},
        )
        assert response.status_code == 201, response.text
        return response.json()


@pytest.fixture
def api() -> Api:
    return Api()


def test_an_owner_subscribes_a_webhook_and_reads_it_back_redacted(api: Api) -> None:
    created = api.create(event_types=["workflow."], headers={"Authorization": "Bearer t"})

    assert created["owner_id"] == "owner-1"
    assert created["channel"] == "webhook"
    assert created["enabled"] is True
    assert created["config"] == {
        "url": HOOK,
        "secret": "***",
        "event_types": ["workflow."],
        "headers": {"Authorization": "***"},
    }
    (row,) = api.rows.rows
    assert row.config["secret"] == "s3cret"
    assert row.config["headers"] == {"Authorization": "Bearer t"}

    listed = api.client.get(PATH)
    assert listed.status_code == 200
    assert listed.json() == [created]
    assert "s3cret" not in listed.text and "Bearer t" not in listed.text


def test_a_subscription_can_be_added_disabled(api: Api) -> None:
    response = api.client.post(
        PATH,
        json={"channel": "webhook", "config": {"url": HOOK, "secret": "s"}, "enabled": False},
    )

    assert response.status_code == 201
    assert api.rows.rows[0].enabled is False


def test_posting_the_same_url_again_updates_the_row_it_has(api: Api) -> None:
    first = api.create(event_types=["workflow."], headers={"X-Team": "a"})

    again = api.client.post(
        PATH,
        json={
            "channel": "webhook",
            "config": {"url": HOOK, "secret": "rotated", "event_types": ["workflow.gate."]},
            "enabled": False,
        },
    )

    assert again.status_code == 200
    assert again.json()["id"] == first["id"]
    assert again.json()["config"] == {
        "url": HOOK,
        "secret": "***",
        "event_types": ["workflow.gate."],
    }
    assert again.json()["enabled"] is False
    (row,) = api.rows.rows
    # The body is the whole subscription: what it leaves out (headers) is gone.
    assert row.config == {"url": HOOK, "secret": "rotated", "event_types": ["workflow.gate."]}
    assert row.enabled is False


def test_the_same_url_is_one_row_per_owner(api: Api) -> None:
    mine = api.create()
    api.principal = OTHER

    theirs = api.create()

    assert theirs["id"] != mine["id"]
    assert len(api.rows.rows) == 2


def test_an_owner_patches_their_own_webhook(api: Api) -> None:
    created = api.create(event_types=["workflow."], headers={"X-Team": "a"})
    path = f"{PATH}/{created['id']}"

    secret = api.client.patch(path, json={"config": {"secret": "rotated"}})
    assert secret.status_code == 200
    assert api.rows.rows[0].config == {
        "url": HOOK,
        "secret": "rotated",
        "event_types": ["workflow."],
        "headers": {"X-Team": "a"},
    }

    cleared = api.client.patch(
        path, json={"config": {"event_types": None, "headers": None}, "enabled": False}
    )
    assert cleared.status_code == 200
    assert cleared.json()["config"] == {"url": HOOK, "secret": "***"}
    assert cleared.json()["enabled"] is False

    enabled = api.client.patch(path, json={"enabled": True})
    assert enabled.json()["enabled"] is True
    assert api.rows.rows[0].config == {"url": HOOK, "secret": "rotated"}


def test_a_patch_is_checked_like_a_new_webhook(api: Api) -> None:
    created = api.create()
    path = f"{PATH}/{created['id']}"

    for config, detail in [
        ({"url": "http://example.com/x"}, "https"),
        ({"secret": ""}, "secret is required"),
        ({"event_types": []}, "non-empty list"),
        ({"min_urgency": "high"}, "not min_urgency"),
    ]:
        response = api.client.patch(path, json={"config": config})
        assert response.status_code == 422, config
        assert detail in response.json()["detail"]
    assert api.rows.rows[0].config == {"url": HOOK, "secret": "s3cret"}
    assert api.client.patch(path, json={"channel": "telegram"}).status_code == 422


def test_a_patch_to_a_url_the_owner_already_has_is_a_conflict(api: Api) -> None:
    api.create()
    other = api.create(url="https://other.example.com/hook")

    response = api.client.patch(f"{PATH}/{other['id']}", json={"config": {"url": HOOK}})

    assert response.status_code == 409
    assert api.rows.rows[1].config["url"] == "https://other.example.com/hook"


async def test_another_owners_webhook_cannot_be_patched(api: Api) -> None:
    created = api.create()
    api.principal = OTHER

    response = api.client.patch(f"{PATH}/{created['id']}", json={"enabled": False})

    assert response.status_code == 404
    assert api.rows.rows[0].enabled is True
    telegram = await api.rows.create("owner-2", "telegram", {"chat_id": "42"}, enabled=True)
    assert api.client.patch(f"{PATH}/{telegram.id}", json={"enabled": False}).status_code == 404
    assert api.client.delete(f"{PATH}/{telegram.id}").status_code == 404


def test_an_owner_lists_only_their_own_webhooks(api: Api) -> None:
    mine = api.create()
    api.principal = OTHER
    api.create(url="https://other.example.com/hook")
    api.principal = OWNER

    assert [row["id"] for row in api.client.get(PATH).json()] == [mine["id"]]


async def test_the_list_holds_webhooks_only(api: Api) -> None:
    await api.rows.create("owner-1", "telegram", {"chat_id": "42"}, enabled=True)

    assert api.client.get(PATH).json() == []


def test_an_owner_deletes_their_own_webhook(api: Api) -> None:
    created = api.create()

    response = api.client.delete(f"{PATH}/{created['id']}")

    assert response.status_code == 204
    assert api.rows.rows == []
    assert api.client.delete(f"{PATH}/{created['id']}").status_code == 404


def test_another_owners_webhook_is_not_found(api: Api) -> None:
    created = api.create()
    api.principal = OTHER

    response = api.client.delete(f"{PATH}/{created['id']}")

    assert response.status_code == 404
    assert len(api.rows.rows) == 1
    assert api.client.delete(f"{PATH}/{uuid4()}").status_code == 404


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({"channel": "webhook", "config": {"url": "http://example.com/x", "secret": "s"}}, "https"),
        ({"channel": "webhook", "config": {"url": "not a url", "secret": "s"}}, "https"),
        ({"channel": "webhook", "config": {"url": HOOK}}, "secret is required"),
        ({"channel": "webhook", "config": {"url": HOOK, "secret": ""}}, "secret is required"),
        (
            {"channel": "webhook", "config": {"url": HOOK, "secret": "s", "event_types": [""]}},
            "non-empty string",
        ),
        (
            {"channel": "webhook", "config": {"url": HOOK, "secret": "s", "event_types": []}},
            "non-empty list",
        ),
    ],
)
def test_a_webhook_that_cannot_deliver_is_refused(api: Api, body: dict, detail: str) -> None:
    response = api.client.post(PATH, json=body)

    assert response.status_code == 422
    assert detail in response.json()["detail"]
    assert api.rows.rows == []


def test_only_the_webhook_channel_is_added_here(api: Api) -> None:
    response = api.client.post(PATH, json={"channel": "telegram", "config": {"chat_id": "42"}})

    assert response.status_code == 422
    assert api.rows.rows == []


def test_http_is_accepted_only_in_anonymous_dev_mode() -> None:
    dev = Api(allow_anonymous_dev=True)

    created = dev.create(url="http://localhost:9000/hook")

    assert created["config"]["url"] == "http://localhost:9000/hook"


@pytest.mark.parametrize(
    "principal",
    [
        Principal("owner-1", "", "default", [], token_use="forge_session", scopes=("ting:read",)),
        Principal("owner-1", "", "default", [], actor="system:serviceaccount:ns:agent"),
    ],
)
def test_a_session_or_delegated_credential_is_refused(api: Api, principal: Principal) -> None:
    api.principal = principal

    assert api.client.get(PATH).status_code == 403
    response = api.client.post(
        PATH, json={"channel": "webhook", "config": {"url": HOOK, "secret": "s"}}
    )
    assert response.status_code == 403
    assert api.rows.rows == []


def test_without_a_database_the_routes_say_so() -> None:
    api = Api()
    api.app.state.notification_sub_repo = None

    response = api.client.get(PATH)

    assert response.status_code == 503
