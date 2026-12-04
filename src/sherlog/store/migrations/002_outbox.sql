-- Slack delivery becomes an outbox drained by the worker: a finished (done or dead) job without slack_ts still
-- owes its message, and refire_pending marks a re-fire note owed to the message's thread. notify_after is a
-- short lease on one delivery attempt (and the backoff after a failed one); notify_attempts bounds retries.
-- alerts_dropped counts alerts beyond the per-job cap that were not stored.
-- (The running-lease index the claim needs already exists: investigations_leased in 001.)

ALTER TABLE investigations
    ADD COLUMN notify_after timestamptz,
    ADD COLUMN notify_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN refire_pending boolean NOT NULL DEFAULT false,
    ADD COLUMN alerts_dropped integer NOT NULL DEFAULT 0;

CREATE INDEX investigations_unnotified ON investigations (finished_at)
    WHERE state IN ('done', 'dead') AND slack_ts IS NULL;
CREATE INDEX investigations_refire_pending ON investigations (finished_at) WHERE refire_pending;
