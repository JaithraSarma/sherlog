# 0003 — Alertmanager auth by bearer token, not HMAC

**Context.** The original blueprint (§6) called for HMAC signature verification on the Alertmanager webhook. Stock
Alertmanager cannot sign webhook bodies: its `webhook_config` has no signing option, and adding one would mean a
proxy or a patched Alertmanager in every user's cluster. What it does support is `http_config.authorization` with
`credentials_file`, which sends `Authorization: Bearer <token>` read from a mounted Secret. Slack, by contrast,
signs every interaction request (v0 HMAC-SHA256 over `v0:<timestamp>:<body>` with the app's signing secret).

**Decision.** The Alertmanager endpoint authenticates with a static bearer token (`SHERLOG_ALERTMANAGER_TOKEN` /
`_FILE`), compared in constant time by `sherlog.api.auth.verify_bearer`; operators point
`http_config.authorization.credentials_file` at the same Secret. Slack interactions keep HMAC verification with a
300-second replay window (`verify_slack_signature`). Both checks return `False` on malformed input so a hostile
request yields 401, never 500, and refuse to run against an empty configured secret.

**Consequences.** A bearer token authenticates the sender but does not bind the body, so it relies on TLS between
Alertmanager and Sherlog (in-cluster traffic should still be TLS or kept inside a NetworkPolicy-restricted path)
and has no replay protection; replays are absorbed by alert coalescing, and the endpoint can only enqueue
investigations, never act. Rotation is a Secret update on both sides. If Alertmanager ever gains native webhook
signing, HMAC can be added alongside without changing the Slack path.
