-- 新定时触发仅在等待采集时合并。升级前的请求继续各自完成。
ALTER TABLE codex_jira_requests ADD COLUMN awaiting_collection BOOLEAN NOT NULL DEFAULT FALSE;
CREATE INDEX idx_jira_request_collection_wait ON codex_jira_requests(task_definition_id, awaiting_collection, state);
