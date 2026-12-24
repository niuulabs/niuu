-- Signed cross-Forge requests already served (LEX-1710, option B). A row is only
-- needed until the request's signature is refused for its age anyway.
CREATE TABLE IF NOT EXISTS forge_request_nonces (
    audience TEXT NOT NULL,
    signer TEXT NOT NULL,
    nonce TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (audience, signer, nonce)
);

CREATE INDEX IF NOT EXISTS idx_forge_request_nonces_expiry
    ON forge_request_nonces (expires_at);
