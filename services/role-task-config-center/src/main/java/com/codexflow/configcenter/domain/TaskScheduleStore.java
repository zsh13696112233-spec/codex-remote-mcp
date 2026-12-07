package com.codexflow.configcenter.domain;

import com.codexflow.configcenter.dto.TaskScheduleRequest;
import java.sql.Timestamp;
import java.time.Duration;
import java.time.Instant;
import java.time.LocalDate;
import java.time.LocalTime;
import java.time.ZoneId;
import java.time.ZonedDateTime;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Objects;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/** 独立定时配置与持久化领取；所有时间按北京时间解释。 */
@Service
public class TaskScheduleStore {
  private static final ZoneId ZONE = ZoneId.of("Asia/Shanghai");
  private final JdbcTemplate jdbc;
  private final TaskDefinitionRepository tasks;

  public TaskScheduleStore(JdbcTemplate jdbc, TaskDefinitionRepository tasks) {
    this.jdbc = jdbc;
    this.tasks = tasks;
  }

  private record Rule(
      String id,
      String taskId,
      String mode,
      String time,
      Integer minutes,
      boolean enabled,
      Instant next,
      String token,
      Instant expires,
      boolean resourcePending,
      String start,
      String end,
      String lastRun) {}

  private List<Rule> rules(String suffix, Object... args) {
    return jdbc.query(
        "SELECT * FROM codex_task_schedules " + suffix,
        (rs, n) ->
            new Rule(
                rs.getString("id"),
                rs.getString("task_definition_id"),
                rs.getString("mode"),
                rs.getString("daily_time"),
                (Integer) rs.getObject("interval_minutes"),
                rs.getBoolean("enabled"),
                rs.getTimestamp("next_at") == null ? null : rs.getTimestamp("next_at").toInstant(),
                rs.getString("dispatch_token"),
                instant(rs.getTimestamp("dispatch_expires_at")),
                rs.getBoolean("resource_pending"),
                rs.getString("window_start"),
                rs.getString("window_end"),
                rs.getString("window_run_id")),
        args);
  }

  @Transactional(readOnly = true)
  public List<Map<String, Object>> list(String query) {
    return list(query, "");
  }

  @Transactional(readOnly = true)
  public List<Map<String, Object>> list(String query, String groupId) {
    GroupService.validateFilter(groupId);
    String filter = "";
    Object[] args = new Object[0];
    if ("unassigned".equals(groupId)) filter = "WHERE t.group_id IS NULL ";
    else if (groupId != null && !groupId.isEmpty()) {
      filter = "WHERE t.group_id=? ";
      args = new Object[] {groupId};
    }
    String q = query.trim().toLowerCase(Locale.ROOT);
    var rows = views(filter + "ORDER BY r.name, r.id", args);
    if (q.isEmpty()) return rows;
    return rows.stream()
        .filter(row -> ((String) row.get("name")).toLowerCase(Locale.ROOT).contains(q))
        .toList();
  }

  private List<Map<String, Object>> views(String suffix, Object... args) {
    // JDBC 读取前同步同一事务中刚归组的任务和 SOP。
    tasks.flush();
    return jdbc.query(
        """
        SELECT r.id, r.name, r.mode, r.daily_time, r.interval_minutes, r.enabled, r.next_at,
               r.resource_pending, r.window_start, r.window_end, w.status AS window_status,
               w.submitted_at AS window_submitted_at, t.id AS task_id, t.name AS task_name, t.group_id,
               s.id AS sop_id, s.name AS sop_name, s.group_id AS sop_group_id,
               (t.enabled AND NOT t.deleted AND s.enabled AND NOT s.deleted) AS active
        FROM codex_task_schedules r
        LEFT JOIN codex_sop_task_runs w ON w.workflow_id=r.window_run_id
        JOIN codex_sop_task_definitions t ON t.id=r.task_definition_id
        JOIN codex_sop_sops s ON s.id=t.sop_id
        """
            + suffix,
        (rs, n) -> {
          String groupId = rs.getString("group_id");
          boolean enabled = rs.getBoolean("enabled");
          boolean available =
              groupId != null
                  && groupId.equals(rs.getString("sop_group_id"))
                  && rs.getBoolean("active");
          Instant next = instant(rs.getTimestamp("next_at"));
          Map<String, Object> row = new LinkedHashMap<>();
          row.put("waitingResources", rs.getBoolean("resource_pending"));
          row.put("id", rs.getString("id"));
          row.put("groupId", groupId);
          row.put("name", rs.getString("name"));
          row.put("taskDefinitionId", rs.getString("task_id"));
          row.put("taskName", rs.getString("task_name"));
          row.put("sopId", rs.getString("sop_id"));
          row.put("sopName", rs.getString("sop_name"));
          row.put("mode", rs.getString("mode"));
          row.put("dailyTime", rs.getString("daily_time"));
          row.put("windowStart", rs.getString("window_start"));
          row.put("windowEnd", rs.getString("window_end"));
          if (enabled && rs.getString("window_status") != null) {
            Instant now = Instant.now();
            var window = Window.at(rs.getString("window_start"), rs.getString("window_end"), now);
            if (window.open(now)
                && window.stopped(
                    rs.getString("window_status"), rs.getTimestamp("window_submitted_at"))) {
              row.put("windowPaused", true);
              next = window.nextOpening();
            }
          }
          row.put("intervalMinutes", rs.getObject("interval_minutes"));
          row.put("enabled", enabled);
          row.put("available", available);
          row.put("nextScheduleAt", enabled && available && next != null ? next.toString() : null);
          return row;
        },
        args);
  }

  @Transactional
  public Map<String, Object> save(String id, TaskScheduleRequest b) {
    if (b.name() == null
        || b.name().isBlank()
        || b.name().trim().length() > 160
        || b.enabled() == null) throw new IllegalArgumentException("请填写名称和启停状态。");
    TaskDefinitionEntity task =
        tasks
            .findForUpdate(b.taskDefinitionId())
            .orElseThrow(() -> new NotFoundFailure("找不到任务定义。"));
    GroupService.same(b.groupId(), task.groupId);
    GroupService.same(task.groupId, task.sop.groupId);
    if (task.deleted || !Objects.equals(task.sop.id, b.sopId()))
      throw new ConflictFailure("请选择所选 SOP 下的有效任务定义。");
    if (b.enabled() && (!task.enabled || task.sop.deleted || !task.sop.enabled))
      throw new ConflictFailure("任务定义或 SOP 已停用。");
    Rule old = id == null ? null : required(id);
    if (old != null && !old.taskId().equals(task.id))
      throw new ConflictFailure("已有定时配置不能更换任务，请删除后重新创建。");
    if (old == null && !rules("WHERE task_definition_id = ?", task.id).isEmpty())
      throw new ConflictFailure("该任务已有定时配置，请编辑现有配置。");
    String time = null;
    Integer minutes = null;
    String start = null, end = null;
    if ("daily".equals(b.mode())) {
      if (!validTime(b.dailyTime())) throw new IllegalArgumentException("请填写每天执行时间（HH:mm）。");
      time = b.dailyTime();
    } else if ("interval".equals(b.mode())) {
      minutes = b.intervalMinutes();
      if (minutes == null || minutes < 1 || minutes > 1440)
        throw new IllegalArgumentException("间隔分钟数必须在 1 到 1440 之间。");
    } else if ("window".equals(b.mode())) {
      start = b.windowStart();
      end = b.windowEnd();
      if (!validTime(start) || !validTime(end) || start.equals(end))
        throw new IllegalArgumentException("请填写有效且不同的开始和结束时间（HH:mm）。");
    } else throw new IllegalArgumentException("请选择有效的定时模式。");
    boolean changed =
        old == null
            || !old.mode().equals(b.mode())
            || !Objects.equals(old.time(), time)
            || !Objects.equals(old.minutes(), minutes)
            || !Objects.equals(old.start(), start)
            || !Objects.equals(old.end(), end)
            || old.enabled() != b.enabled();
    Instant next =
        !b.enabled()
            ? null
            : changed ? next(b.mode(), time, minutes, start, end, Instant.now()) : old.next();
    String key = id == null ? UUID.randomUUID().toString() : id;
    if (old == null)
      jdbc.update(
          "INSERT INTO codex_task_schedules (id,name,task_definition_id,mode,daily_time,interval_minutes,window_start,window_end,enabled,next_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
          key,
          b.name().trim(),
          task.id,
          b.mode(),
          time,
          minutes,
          start,
          end,
          b.enabled(),
          stamp(next));
    else
      jdbc.update(
          "UPDATE codex_task_schedules SET name=?,mode=?,daily_time=?,interval_minutes=?,window_start=?,window_end=?,enabled=?,next_at=? WHERE id=?",
          b.name().trim(),
          b.mode(),
          time,
          minutes,
          start,
          end,
          b.enabled(),
          stamp(next),
          key);
    if (changed)
      jdbc.update(
          "UPDATE codex_task_schedules SET window_run_id=NULL,window_revision=?,resource_pending=FALSE,dispatch_pending=FALSE,dispatch_token=NULL,dispatch_expires_at=NULL WHERE id=?",
          start == null ? null : UUID.randomUUID().toString(),
          key);
    return views("WHERE r.id=?", key).get(0);
  }

  private Rule required(String id) {
    return rules("WHERE id = ? FOR UPDATE", id).stream()
        .findFirst()
        .orElseThrow(() -> new NotFoundFailure("找不到定时任务。"));
  }

  @Transactional
  public void delete(String id) {
    Rule r =
        rules("WHERE id = ?", id).stream()
            .findFirst()
            .orElseThrow(() -> new NotFoundFailure("找不到定时任务。"));
    tasks.findForUpdate(r.taskId()).orElseThrow();
    jdbc.update("DELETE FROM codex_task_schedules WHERE id = ?", id);
  }

  @Transactional
  public void disableTask(String taskId) {
    jdbc.update(
        "UPDATE codex_task_schedules SET enabled=FALSE,next_at=NULL,resource_pending=FALSE,dispatch_pending=FALSE,dispatch_token=NULL WHERE task_definition_id=?",
        taskId);
  }

  public void resetAfterGrouping(String taskId) {
    for (Rule r : rules("WHERE task_definition_id=? FOR UPDATE", taskId)) {
      jdbc.update(
          "UPDATE codex_task_schedules SET next_at=?,resource_pending=FALSE,dispatch_pending=FALSE WHERE id=?",
          r.enabled()
              ? stamp(next(r.mode(), r.time(), r.minutes(), r.start(), r.end(), Instant.now()))
              : null,
          r.id());
    }
  }

  public Instant consumeForJiraPool(String taskId, String token) {
    if (token == null) throw new ConflictFailure("本次定时触发已失效。");
    return consumeDispatch(taskId, token, null);
  }

  public void requireEnabled(String taskId) {
    requireEnabled(taskId, null);
  }

  public void requireEnabled(String taskId, String token) {
    consumeDispatch(taskId, token, null);
  }

  /** 在创建运行或派发请求的同一事务消费触发；时段截止时间随 Jira 请求冻结。 */
  public Instant consumeDispatch(String taskId, String token, String workflowId) {
    Rule rule =
        rules(
                "WHERE task_definition_id=? AND enabled=TRUE AND dispatch_pending=TRUE FOR UPDATE",
                taskId)
            .stream()
            .findFirst()
            .orElseThrow(() -> new ConflictFailure("定时配置已变更或本次触发已失效，不再启动。"));
    Instant now = Instant.now();
    if (token != null && !token.equals(rule.token())
        || rule.expires() == null
        || !rule.expires().isAfter(now)) throw new ConflictFailure("本次定时触发已失效，不再启动。");
    Instant deadline = null;
    if ("window".equals(rule.mode())) {
      Window window = Window.at(rule.start(), rule.end(), now);
      if (!window.open(now)) throw new ConflictFailure("本次定时时段已结束。");
      deadline = window.end();
    }
    jdbc.update(
        "UPDATE codex_task_schedules SET window_run_id=?,resource_pending=FALSE,dispatch_pending=FALSE,dispatch_token=NULL,dispatch_expires_at=NULL WHERE id=?",
        deadline == null ? null : workflowId,
        rule.id());
    return deadline;
  }

  /** 一条定时规则最多保留一次资源等待；重复 tick 不累计启动次数。 */
  @Transactional
  public void deferResources(String taskId, String token) {
    int updated =
        jdbc.update(
            "UPDATE codex_task_schedules SET resource_pending=TRUE,dispatch_pending=FALSE,dispatch_token=NULL,dispatch_expires_at=NULL WHERE task_definition_id=? AND enabled=TRUE AND dispatch_pending=TRUE AND dispatch_token=?",
            taskId,
            token);
    if (updated != 1) throw new ConflictFailure("定时触发已失效，不能继续等待资源。");
  }

  public record Dispatch(String taskId, String token, String groupId) {}

  @Transactional
  public void abandonDispatch(Dispatch dispatch) {
    jdbc.update(
        "UPDATE codex_task_schedules SET dispatch_pending=FALSE,dispatch_token=NULL,dispatch_expires_at=NULL WHERE task_definition_id=? AND dispatch_token=? AND dispatch_pending=TRUE",
        dispatch.taskId(),
        dispatch.token());
  }

  private static Instant instant(Timestamp value) {
    return value == null ? null : value.toInstant();
  }

  private static Timestamp stamp(Instant value) {
    return value == null ? null : Timestamp.from(value);
  }

  private static boolean validTime(String time) {
    return time != null && time.matches("([01]\\d|2[0-3]):[0-5]\\d");
  }

  /** 返回正在进行或即将开始的北京时间段，结束点属于时段外。 */
  private record Window(Instant start, Instant end) {
    static Window at(String start, String end, Instant now) {
      ZonedDateTime local = now.atZone(ZONE);
      ZonedDateTime opening = local.toLocalDate().atTime(LocalTime.parse(start)).atZone(ZONE);
      if (opening.isAfter(local)) opening = opening.minusDays(1);
      ZonedDateTime closing = opening.toLocalDate().atTime(LocalTime.parse(end)).atZone(ZONE);
      if (!closing.isAfter(opening)) closing = closing.plusDays(1);
      if (!closing.isAfter(local)) {
        opening = opening.plusDays(1);
        closing = closing.plusDays(1);
      }
      return new Window(opening.toInstant(), closing.toInstant());
    }

    boolean open(Instant now) {
      return !now.isBefore(start);
    }

    Instant nextOpening() {
      return start.atZone(ZONE).plusDays(1).toInstant();
    }

    boolean stopped(String status, Timestamp submitted) {
      return List.of("failed", "submit_failed", "cancelled").contains(status)
          && !submitted.toInstant().isBefore(start);
    }
  }

  private static Instant next(
      String mode, String time, Integer minutes, String start, String end, Instant now) {
    if ("window".equals(mode)) {
      Window window = Window.at(start, end, now);
      return window.open(now) ? now : window.start();
    }
    if ("interval".equals(mode)) return now.plus(minutes, ChronoUnit.MINUTES);
    ZonedDateTime candidate =
        now.atZone(ZONE).toLocalDate().atTime(LocalTime.parse(time)).atZone(ZONE);
    if (!candidate.toInstant().isAfter(now)) candidate = candidate.plusDays(1);
    return candidate.toInstant();
  }

  @Transactional
  public List<String> claim(LocalDate date, LocalTime time) {
    return claim(date.atTime(time).atZone(ZONE));
  }

  @Transactional
  public List<String> claim(ZonedDateTime now) {
    return claim(now, Integer.MAX_VALUE);
  }

  @Transactional
  public List<String> claim(ZonedDateTime now, int limit) {
    return claimDispatches(now, limit).stream().map(Dispatch::taskId).toList();
  }

  @Transactional
  public List<Dispatch> claimDispatches(ZonedDateTime now, int limit) {
    List<Dispatch> claimed = new ArrayList<>();
    if (limit <= 0) return claimed;
    for (Rule r :
        rules(
            "WHERE enabled=TRUE AND (next_at<=? OR resource_pending=TRUE) AND (dispatch_pending=FALSE OR dispatch_expires_at<=?) ORDER BY next_at,id FOR UPDATE",
            stamp(now.toInstant()),
            stamp(now.toInstant()))) {
      if (claimed.size() >= limit) break;
      TaskDefinitionEntity task = tasks.findById(r.taskId()).orElseThrow();
      boolean available =
          task.groupId != null
              && task.groupId.equals(task.sop.groupId)
              && !task.deleted
              && task.enabled
              && !task.sop.deleted
              && task.sop.enabled;
      if ("window".equals(r.mode())) {
        claimWindow(r, now.toInstant(), task, available, claimed);
        continue;
      }
      Instant future;
      if (r.next().isAfter(now.toInstant())) future = r.next();
      else if ("interval".equals(r.mode())) {
        long elapsed = Duration.between(r.next(), now.toInstant()).toMinutes();
        future = r.next().plus((elapsed / r.minutes() + 1) * r.minutes(), ChronoUnit.MINUTES);
      } else future = next(r.mode(), r.time(), r.minutes(), r.start(), r.end(), now.toInstant());

      boolean ready =
          available
              && (r.resourcePending()
                  || Duration.between(r.next(), now.toInstant()).compareTo(Duration.ofMinutes(1))
                      <= 0);
      recordClaim(r, task.groupId, ready, future, Instant.now().plusSeconds(150), claimed);
    }
    return claimed;
  }

  private void claimWindow(
      Rule rule,
      Instant now,
      TaskDefinitionEntity task,
      boolean available,
      List<Dispatch> claimed) {
    Window window = Window.at(rule.start(), rule.end(), now);
    boolean ready = available && window.open(now);
    Instant nextScan = now.plusSeconds(30);
    Instant future =
        !window.open(now)
            ? window.start()
            : nextScan.isBefore(window.end()) ? nextScan : window.nextOpening();
    if (ready && rule.lastRun() != null) {
      var run =
          jdbc.queryForMap(
              "SELECT status, submitted_at FROM codex_sop_task_runs WHERE workflow_id=?",
              rule.lastRun());
      String status = (String) run.get("status");
      Timestamp submitted = (Timestamp) run.get("submitted_at");
      if (window.stopped(status, submitted)) {
        ready = false;
        future = window.nextOpening();
      } else if (!submitted.toInstant().isBefore(window.start()) && !"completed".equals(status))
        ready = false;
    }
    if (task.sop.jiraJql == null
        && (task.activeWorkflowId != null || task.dingtalkActiveWorkflowId != null)) ready = false;
    Instant expiry = now.plusSeconds(150);
    recordClaim(
        rule,
        task.groupId,
        ready,
        future,
        expiry.isBefore(window.end()) ? expiry : window.end(),
        claimed);
  }

  private void recordClaim(
      Rule r,
      String groupId,
      boolean ready,
      Instant future,
      Instant expiry,
      List<Dispatch> claimed) {
    String token = ready ? UUID.randomUUID().toString() : null;
    jdbc.update(
        "UPDATE codex_task_schedules SET resource_pending=FALSE,next_at=?,dispatch_pending=?,dispatch_token=?,dispatch_expires_at=? WHERE id=?",
        stamp(future),
        ready,
        token,
        ready ? stamp(expiry) : null,
        r.id());
    if (ready) claimed.add(new Dispatch(r.taskId(), token, groupId));
  }
}
