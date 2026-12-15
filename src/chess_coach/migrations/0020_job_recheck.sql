-- 0020: a running `explain` or `drills` job takes in the triggers that arrive during its run (plan 093, B-02).

-- Set by `queue_new` when a trigger finds the job running; the job checks for new work again before it
-- ends, and a flag still set when it finishes queues one more job of its kind.
ALTER TABLE jobs ADD COLUMN recheck INTEGER NOT NULL DEFAULT 0;
