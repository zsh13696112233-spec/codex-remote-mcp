ALTER TABLE codex_task_schedules ADD COLUMN window_start VARCHAR(5);
ALTER TABLE codex_task_schedules ADD COLUMN window_end VARCHAR(5);
ALTER TABLE codex_task_schedules ADD COLUMN window_revision VARCHAR(36);
ALTER TABLE codex_task_schedules ADD COLUMN window_run_id VARCHAR(128);
ALTER TABLE codex_jira_requests ADD COLUMN window_ends_at TIMESTAMP(6) NULL;
CREATE INDEX idx_jira_request_window ON codex_jira_requests(task_definition_id, window_ends_at, state);
