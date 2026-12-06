# Run progress webhooks

An owner can subscribe an outside service to their workflow runs' progress. Ting POSTs each
event as signed JSON to the service's URL: a member took up a step, a step closed, a gate is
waiting, a gate was answered, a run ended.

## Subscribe

Subscriptions are the owner's own: the routes answer to the owner's login or personal access
token, never to a session or a delegated credential, and a caller only sees and changes their
own.

```bash
curl -X POST https://niuu.example.com/api/v1/ting/notification-subscriptions \
  -H "Authorization: Bearer $NIUU_TOKEN" -H "Content-Type: application/json" \
  -d '{
    "channel": "webhook",
    "config": {
      "url": "https://hooks.example.com/niuu",
      "secret": "a-long-random-string",
      "event_types": ["workflow."]
    }
  }'
```

| Route | What it does |
|---|---|
| `POST /api/v1/ting/notification-subscriptions` | Makes sure the caller has a webhook for `config.url`. A new one answers `201`; one the caller already has for that URL takes the body's `config` and `enabled` and answers `200`. A client can post the subscription it relies on before each run. |
| `GET /api/v1/ting/notification-subscriptions` | Lists the caller's webhooks; the secret and header values read `***`. |
| `PATCH /api/v1/ting/notification-subscriptions/{id}` | Changes the `config` fields given (`null` removes `event_types` or `headers`) and `enabled`. |
| `DELETE /api/v1/ting/notification-subscriptions/{id}` | Deletes one. Another owner's subscription is `404`. |

`config` takes:

- `url`: an `https` URL (`http` only when Ting runs with `auth.allow_anonymous_dev`).
- `secret`: required; every delivery is signed with it.
- `event_types` (optional): a non-empty list. A subscription receives a notification whose
  type equals an entry, or starts with an entry that ends in `.` or `*` (`workflow.` and
  `workflow.*` match every event below). Without it, the subscription receives every
  notification of its owner.
- `headers` (optional): extra request headers, such as a receiver's own token.

The owner's messaging integrations (Telegram, Slack, a webhook integration) keep receiving
what they did before: run progress goes only to subscriptions. Deliveries need the
notification service on (`notification.enabled`, the default).

## Event types

| `event_type` | When | Urgency |
|---|---|---|
| `workflow.step.picked_up` | A member took up a step. | low |
| `workflow.step.closed` | A step closed: with a verdict, done, or failed. | low; high when failed |
| `workflow.gate.waiting` | A gate opened and waits for a person. | high |
| `workflow.gate.resolved` | A gate was answered. | low |
| `workflow.campaign.completed` | The run completed. | low |
| `workflow.campaign.failed` | The run failed. | high |
| `workflow.campaign.canceled` | The run was canceled. | low |

Ting emits the step and gate events once the change is recorded in the run's ledger, never
before, and once per change; a report Ting already recorded is not told again. A receiver
should still tolerate a repeat (de-duplicate on `event_type` and `activation_id`). A delivery
that fails is counted on Ting's detailed health and not retried, and an event emitted while
Ting stops can be lost: the run's state on Ting stays the source of truth.

## Metadata

Every value in `metadata` is a string; an absent value is `""`.

| Events | Fields |
|---|---|
| Step and gate events | `owner_id`, `run_id`, `run_slug`, `run_name`, `node_id`, `activation_id`, `attempt` |
| `workflow.step.*` | also `member`, `session_id`, `step_kind` (`stage_member`, `offer`, `wait`) |
| `workflow.step.closed` | also `ending` (`verdict`, `done`, `failed`), `verdict`, `produced_event` |
| `workflow.gate.resolved` | also `decision` (`approved`, `changes_requested`) |
| `workflow.campaign.*` | `owner_id`, `run_id`, `run_slug`, `run_name`, `status`, `error` |

A delivery looks like this:

```json
{
  "event_type": "workflow.gate.waiting",
  "title": "Workflow gate is waiting for you",
  "body": "Run \"Add login\": gate review-gate is waiting for your decision.",
  "urgency": "high",
  "owner_id": "user-123",
  "metadata": {
    "owner_id": "user-123",
    "run_id": "0b5e4c1e-6f0a-4c43-9a51-3d6f0f0e8a10",
    "run_slug": "add-login-3f2a",
    "run_name": "Add login",
    "node_id": "review-gate",
    "activation_id": "9d3c0d1b-2c55-5f0e-8a8b-1f6e2b7c4d21",
    "attempt": "1"
  },
  "timestamp": "2026-12-06T10:15:02.114233+00:00"
}
```

## Check the signature

`X-Niuu-Signature` is `sha256=` and the hex HMAC-SHA256 of the exact request body, keyed with
the subscription's secret. Compute it over the raw bytes before parsing the JSON, and reject a
request whose signature does not match:

```python
import hashlib
import hmac


def is_from_niuu(body: bytes, header: str, secret: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)
```

## Code map

| Concern | Code |
|---|---|
| The events and their data | [`src/ting/domain/workflow_progress.py`](https://github.com/niuulabs/niuu/blob/dev/src/ting/domain/workflow_progress.py), emitted by [`WorkflowStepEngine`](https://github.com/niuulabs/niuu/blob/dev/src/ting/domain/services/workflow_step_engine.py) after each commit |
| Events to notifications | [`src/ting/domain/services/notification.py`](https://github.com/niuulabs/niuu/blob/dev/src/ting/domain/services/notification.py) |
| Subscriptions and `event_types` | [`src/ting/domain/notification_subscriptions.py`](https://github.com/niuulabs/niuu/blob/dev/src/ting/domain/notification_subscriptions.py), [`src/ting/adapters/subscription_channels.py`](https://github.com/niuulabs/niuu/blob/dev/src/ting/adapters/subscription_channels.py) |
| Routes | [`src/ting/api/notification_subscriptions.py`](https://github.com/niuulabs/niuu/blob/dev/src/ting/api/notification_subscriptions.py) |
| Signed POST | [`src/niuu/adapters/notifications/webhook.py`](https://github.com/niuulabs/niuu/blob/dev/src/niuu/adapters/notifications/webhook.py) |

## Related

- [Runs, steps and gates](runs.md)
