-- name: migration_0001_create_dispatches#
CREATE TABLE dispatches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    session_id TEXT NOT NULL,
    dispatched_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS dispatches_pr_head ON dispatches (pr_number, head_sha);

-- name: migration_0002_create_reviews#
CREATE TABLE reviews (
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    state TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY (pr_number, head_sha)
);

-- name: list-dispatches
-- All dispatches for a PR, newest first.
SELECT * FROM dispatches
WHERE pr_number = :pr_number
ORDER BY dispatched_at DESC;

-- name: get-dispatch?
SELECT * FROM dispatches
WHERE pr_number = :pr_number AND head_sha = :head_sha;

-- name: count-by-state
SELECT
    state,
    count(*) AS n
FROM reviews
GROUP BY state;

-- name: record-dispatch<!
INSERT INTO dispatches (pr_number, head_sha, session_id, dispatched_at)
VALUES (:pr_number, :head_sha, :session_id, :dispatched_at)
RETURNING *;

-- name: upsert-review!
INSERT INTO reviews (pr_number, head_sha, state, note)
VALUES (:pr_number, :head_sha, :state, :note)
ON CONFLICT (pr_number, head_sha) DO UPDATE SET state = :state, note = :note;

-- name: delete-dispatch!
DELETE FROM dispatches
WHERE id = :id;
