-- One webhook subscription per owner and URL.
--
-- A client makes sure its subscription exists before it relies on it, by POSTing the same
-- URL again; the API then updates the row it already has. The index makes that one row even
-- when two such calls race.

CREATE UNIQUE INDEX IF NOT EXISTS idx_notification_subs_webhook_url
    ON notification_subscriptions (owner_id, (config->>'url'))
    WHERE channel = 'webhook';
