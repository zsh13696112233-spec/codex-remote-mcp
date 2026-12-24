package com.codexflow.configcenter.domain;

import java.sql.Timestamp;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.springframework.context.ApplicationEventPublisher;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import tools.jackson.databind.node.ObjectNode;

/** 持久化采集与启动意图；工单互斥仍只在中央网关。 */
@Service
public class JiraRequestStore {
  private final JdbcTemplate jdbc;
  private final WorkflowRunStore runs;
  private final TaskDefinitionRepository tasks;
  private final TaskScheduleStore schedules;
  private final DomainJsonMapper json;
  private final TaskLaunchStore launches;
  private final ApplicationEventPublisher events;

  public record Enqueued(String requestId) {}

  JiraRequestStore(
      JdbcTemplate jdbc,
      WorkflowRunStore runs,
      TaskDefinitionRepository tasks,
      TaskScheduleStore schedules,
      DomainJsonMapper json,
      TaskLaunchStore launches,
      ApplicationEventPublisher events) {
    this.jdbc = jdbc;
    this.runs = runs;
    this.tasks = tasks;
    this.schedules = schedules;
    this.json = json;
    this.launches = launches;
    this.events = events;
  }

  private TaskDefinitionEntity lockTask(String taskId) {
    return tasks.findForUpdate(taskId).orElseThrow(() -> new NotFoundFailure("任务不存在。"));
  }

  private ObjectNode spec(TaskDefinitionEntity task) {
    if (task.deleted || !task.enabled || task.sop.deleted || !task.sop.enabled)
      throw new ConflictFailure("任务或 SOP 已停用。");
    ObjectNode value = runs.jiraSchedulingSpec(task.id);
    if (value == null) throw new ConflictFailure("任务已关闭 Jira 领取。");
    value.remove("workflowId");
    return value;
  }

  private String schedule(String taskId) {
    var rows =
        jdbc.queryForList(
            "SELECT * FROM codex_task_schedules WHERE task_definition_id=? AND enabled=TRUE",
            taskId);
    if (rows.isEmpty()) throw new ConflictFailure("定时规则已停止。");
    var row = rows.get(0);
    // 时段规则的版本在编辑时间或启停时更新，只改名称保留已排队的请求。
    if ("window".equals(row.get("mode"))) return (String) row.get("window_revision");
    // 调度游标和历史检查状态不是配置版本。保留旧检查配置列参与快照比较，
    // 避免升级后使已有待派发请求失效；这些列不再控制执行。
    for (String key :
        List.of(
            "next_at",
            "dispatch_pending",
            "dispatch_token",
            "dispatch_expires_at",
            "resource_pending",
            "window_run_id",
            "window_start",
            "window_end",
            "window_revision",
            "last_check_at",
            "last_check_status",
            "last_check_reason")) row.remove(key);
    return row.toString();
  }

  private String snapshot(ObjectNode value) {
    String encoded = value.toString();
    String id;
    try {
      id =
          java.util.HexFormat.of()
              .formatHex(
                  java.security.MessageDigest.getInstance("SHA-256")
                      .digest(encoded.getBytes(java.nio.charset.StandardCharsets.UTF_8)));
    } catch (java.security.NoSuchAlgorithmException error) {
      throw new IllegalStateException("无法计算派发配置摘要。", error);
    }
    // enqueue 已持有全局写锁，相同配置只写一次；快照后续不可修改。
    if (jdbc.queryForList("SELECT id FROM codex_jira_request_specs WHERE id=?", String.class, id)
        .isEmpty()) {
      jdbc.update("INSERT INTO codex_jira_request_specs(id,spec_json) VALUES(?,?)", id, encoded);
    }
    return id;
  }

  private tools.jackson.databind.JsonNode requestSpec(Map<String, Object> row) {
    Object snapshotId = row.get("spec_snapshot_id");
    String encoded =
        snapshotId == null
            ? row.get("spec_json").toString()
            : jdbc.queryForObject(
                "SELECT spec_json FROM codex_jira_request_specs WHERE id=?",
                String.class,
                snapshotId);
    return json.read(encoded);
  }

  @Transactional
  public ObjectNode enqueue(String taskId, String source, String token) {
    return enqueue(taskId, source, token, null);
  }

  @Transactional
  public ObjectNode enqueue(String taskId, String source, String token, String debugExecutorId) {
    jdbc.queryForObject(
        "SELECT id FROM codex_group_write_lock WHERE id=1 FOR UPDATE", Integer.class);
    ObjectNode value = spec(lockTask(taskId));
    String scheduleValue = null;
    Instant windowEnd = null;
    if (source.equals("schedule")) {
      windowEnd = schedules.consumeForJiraPool(taskId, token);
      scheduleValue = schedule(taskId);
    }
    if (!source.equals("schedule")) {
      var existing =
          jdbc.queryForList(
              "SELECT id FROM codex_jira_requests WHERE task_definition_id=? AND source=? AND state IN ('pending','waiting','dispatching') ORDER BY created_at LIMIT 1",
              String.class,
              taskId,
              source);
      if (!existing.isEmpty()) {
        var pending = status(existing.get(0));
        String selected = pending.path("spec").path("debugExecutorId").asText(null);
        if (!java.util.Objects.equals(selected, debugExecutorId))
          throw new ConflictFailure(
              "已有待处理请求，执行机选择为" + (selected == null ? "自动分配" : selected) + "。请等待该请求结束。");
        return pending;
      }
    }
    if (debugExecutorId != null) runs.selectDebugExecutor(value, debugExecutorId);
    String snapshotId = snapshot(value);
    if (windowEnd != null) {
      // 同一时段内持续推进当前批次，等待机器或预约期间不堆积新请求。
      var pending =
          jdbc.queryForList(
              "SELECT id,schedule_json FROM codex_jira_requests WHERE task_definition_id=? AND source='schedule' AND window_ends_at=? AND spec_snapshot_id=? AND state IN ('pending','waiting','dispatching') ORDER BY created_at",
              taskId,
              Timestamp.from(windowEnd),
              snapshotId);
      for (var row : pending)
        if (scheduleValue.equals(row.get("schedule_json"))) return status(row.get("id").toString());
    } else if (scheduleValue != null) {
      var waiting =
          jdbc.queryForList(
              "SELECT id,schedule_json FROM codex_jira_requests WHERE task_definition_id=? AND awaiting_collection=TRUE AND spec_snapshot_id=? AND source='schedule' AND state IN ('pending','waiting') AND reservation_id IS NULL AND workflow_id IS NULL ORDER BY created_at FOR UPDATE",
              taskId,
              snapshotId);
      for (var row : waiting)
        if (scheduleValue.equals(row.get("schedule_json"))) return status(row.get("id").toString());
    }
    String id = UUID.randomUUID().toString();
    var now = Timestamp.from(Instant.now());
    jdbc.update(
        "INSERT INTO codex_jira_requests(id,task_definition_id,source,spec_json,spec_snapshot_id,schedule_json,window_ends_at,awaiting_collection,state,created_at,updated_at) VALUES(?,?,?,'{}',?,?,?,?,'pending',?,?)",
        id,
        taskId,
        source,
        snapshotId,
        scheduleValue,
        windowEnd == null ? null : Timestamp.from(windowEnd),
        scheduleValue != null,
        now,
        now);
    events.publishEvent(new Enqueued(id));
    return status(id);
  }

  public tools.jackson.databind.node.ArrayNode sopOptions(String group) {
    var result = json.newObject().arrayNode();
    for (var row :
        jdbc.queryForList(
            "SELECT id,name FROM codex_sop_sops WHERE deleted=FALSE AND (?='' OR group_id=?) ORDER BY name,id",
            group,
            group)) {
      result
          .addObject()
          .put("sopId", row.get("id").toString())
          .put("sopName", row.get("name").toString());
    }
    return result;
  }

  public tools.jackson.databind.node.ArrayNode scheduleOverview(String group) {
    var result = json.newObject().arrayNode();
    for (var row :
        jdbc.queryForList(
            "SELECT s.name,s.next_at,t.group_id FROM codex_task_schedules s JOIN codex_sop_task_definitions t ON t.id=s.task_definition_id WHERE s.enabled=TRUE AND (?='' OR t.group_id=?)",
            group,
            group)) {
      var item = json.newObject().put("name", row.get("name").toString());
      if (row.get("next_at") != null)
        item.put("nextAt", ((Timestamp) row.get("next_at")).toInstant().toString());
      result.add(item);
    }
    return result;
  }

  public List<String> pending() {
    return jdbc.queryForList(
        "SELECT id FROM codex_jira_requests WHERE state IN ('pending','waiting','dispatching') ORDER BY updated_at LIMIT 20",
        String.class);
  }

  public ObjectNode status(String id) {
    var rows = jdbc.queryForList("SELECT * FROM codex_jira_requests WHERE id=?", id);
    if (rows.isEmpty()) throw new NotFoundFailure("找不到启动请求。");
    var r = rows.get(0);
    ObjectNode out =
        json.newObject()
            .put("requestId", id)
            .put("taskDefinitionId", r.get("task_definition_id").toString())
            .put("source", r.get("source").toString())
            .put("state", r.get("state").toString())
            .put("reason", r.get("reason").toString());
    if (r.get("window_ends_at") instanceof Timestamp deadline)
      out.put("windowEndsAt", deadline.toInstant().toString());
    out.set("spec", requestSpec(r));
    if (r.get("reservation_id") != null)
      out.put("reservationId", r.get("reservation_id").toString());
    if (r.get("workflow_id") != null) {
      out.put("workflowId", r.get("workflow_id").toString());
      out.put("monitorUrl", runs.monitorUrl(r.get("workflow_id").toString()));
      var binding =
          runs.getPrepared(r.get("workflow_id").toString()).payload().path("jiraReservation");
      out.set(
          "jiraIssue",
          json.newObject()
              .put("issueKey", binding.path("issueKey").asText())
              .put("title", binding.path("title").asText()));
      if (binding.path("people").isObject()) {
        var source = binding.path("people");
        var people =
            json.newObject()
                .put("assignee", source.path("assignee").asText())
                .put("collectedAt", source.path("collectedAt").asText());
        var names = people.putArray("developers");
        for (var name : source.path("developers")) if (name.isTextual()) names.add(name.asText());
        ((ObjectNode) out.path("jiraIssue")).set("people", people);
      }
    }
    return out;
  }

  @Transactional
  public void validate(String id, String taskId) {
    var task = lockTask(taskId);
    validate(lockedRequest(id, taskId), task);
  }

  // 入队、校验和建运行均先锁任务再锁请求，避免定时入队与派发相互等待。
  private Map<String, Object> lockedRequest(String id, String taskId) {
    return jdbc.queryForMap(
        "SELECT * FROM codex_jira_requests WHERE id=? AND task_definition_id=? FOR UPDATE",
        id,
        taskId);
  }

  private void validate(Map<String, Object> r, TaskDefinitionEntity task) {
    checkWindow(r);
    ObjectNode frozen = (ObjectNode) requestSpec(r);
    frozen.remove("debugExecutorId");
    ObjectNode current = spec(task);
    // 升级前已入队的业务请求沿用当时冻结的资料版本。
    if (frozen.has("projectProfile")
        && "business".equals(frozen.at("/projectProfile/mode").asText())
        && frozen.at("/projectProfile/id").equals(current.at("/jira/defaultProfileId"))) {
      current.set("projectProfile", frozen.get("projectProfile"));
      current.set("jira", frozen.get("jira"));
    }
    if (!frozen.equals(current)) throw new ConflictFailure("任务配置已变化，旧待办停止派发。");
    if (r.get("schedule_json") != null && !r.get("schedule_json").equals(schedule(task.id)))
      throw new ConflictFailure("定时配置已变化，旧待办停止派发。");
  }

  public static final class WindowEnded extends ConflictFailure {
    WindowEnded() {
      super("本次定时时段已结束，停止派发。");
    }
  }

  private static void checkWindow(Map<String, Object> request) {
    Timestamp deadline = (Timestamp) request.get("window_ends_at");
    if (deadline != null && !deadline.toInstant().isAfter(Instant.now())) throw new WindowEnded();
  }

  public void collectionReady(String id) {
    jdbc.update(
        "UPDATE codex_jira_requests SET awaiting_collection=FALSE WHERE id=? AND awaiting_collection=TRUE",
        id);
  }

  public void state(String id, String state, String reason) {
    jdbc.update(
        "UPDATE codex_jira_requests SET state=?,reason=?,updated_at=? WHERE id=?",
        state,
        reason,
        Timestamp.from(Instant.now()),
        id);
  }

  @Transactional
  public String reservation(String id) {
    var r =
        jdbc.queryForMap(
            "SELECT reservation_id FROM codex_jira_requests WHERE id=? FOR UPDATE", id);
    if (r.get("reservation_id") != null) return r.get("reservation_id").toString();
    String value = UUID.randomUUID().toString();
    jdbc.update(
        "UPDATE codex_jira_requests SET reservation_id=?,state='dispatching' WHERE id=?",
        value,
        id);
    return value;
  }

  @Transactional
  public TaskLaunchStore.LaunchReservation prepare(String id, String taskId, ObjectNode binding) {
    var task = lockTask(taskId);
    var r = lockedRequest(id, taskId);
    if (r.get("workflow_id") == null) validate(r, task);
    PreparedRun prepared =
        r.get("workflow_id") == null
            ? launches
                .reserveBound(
                    taskId, r.get("source").toString(), binding, (ObjectNode) requestSpec(r))
                .prepared()
            : runs.getPrepared(r.get("workflow_id").toString());
    // 预约和建单可能跨过截止点。在事务内复核，超时则连同新运行一起回滚。
    if (r.get("workflow_id") == null) checkWindow(r);
    jdbc.update(
        "UPDATE codex_jira_requests SET workflow_id=? WHERE id=?", prepared.workflowId(), id);
    return new TaskLaunchStore.LaunchReservation(
        taskId, prepared, task.notifyDingTalk && !"dingtalk".equals(r.get("source")));
  }

  @Transactional
  public void dispatched(String id, boolean remaining) {
    jdbc.update(
        "UPDATE codex_jira_requests SET state=?,reservation_id=NULL,updated_at=? WHERE id=?",
        remaining ? "waiting" : "started",
        Timestamp.from(Instant.now()),
        id);
    if (remaining) jdbc.update("UPDATE codex_jira_requests SET workflow_id=NULL WHERE id=?", id);
  }
}
