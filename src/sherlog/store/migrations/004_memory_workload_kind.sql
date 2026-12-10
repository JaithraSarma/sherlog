-- The alerted workload's kind (deployment, statefulset, daemonset), so `sherlog maintain` checks exactly that
-- object instead of guessing among kinds: a 404 for a guessed kind is not proof the workload is gone. Rows
-- remembered before this column existed keep NULL and are never pruned.
ALTER TABLE incident_memory ADD COLUMN IF NOT EXISTS workload_kind text
    CHECK (workload_kind IN ('deployment', 'statefulset', 'daemonset'));
