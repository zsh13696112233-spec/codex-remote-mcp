package com.codexflow.configcenter.application;

import com.codexflow.configcenter.client.GatewayClient;
import com.codexflow.configcenter.client.GatewayFailure;
import com.codexflow.configcenter.domain.ConflictFailure;
import com.codexflow.configcenter.domain.JiraRequestStore;
import com.codexflow.configcenter.domain.NotFoundFailure;
import com.codexflow.configcenter.domain.WorkflowRunStore;
import java.time.LocalDate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;
import org.springframework.transaction.event.TransactionalEventListener;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.node.ObjectNode;

/** 采集后派发；后台异常保留原请求编号，沿用运行提交对账。 */
@Service
public class JiraPoolService {
  private final JiraRequestStore requests;
  private final GatewayClient gateway;
  private final WorkflowRunService workflows;

  private final WorkflowRunStore runs;
  private final BoundedWork worker = new BoundedWork("jira-pool", 1, 1);
  // 仅由单个派发 worker 使用；只保留当前待处理批次的连续失败记录。
  private final java.util.Set<String> warnedRequests = new java.util.HashSet<>();
  private static final org.slf4j.Logger LOGGER =
      org.slf4j.LoggerFactory.getLogger(JiraPoolService.class);

  public JiraPoolService(
      JiraRequestStore requests,
      GatewayClient gateway,
      WorkflowRunService workflows,
      WorkflowRunStore runs) {
    this.requests = requests;
    this.gateway = gateway;
    this.workflows = workflows;
    this.runs = runs;
  }

  public ObjectNode enqueue(String taskId, String source, String token) {
    return enqueue(taskId, source, token, null);
  }

  public ObjectNode enqueue(String taskId, String source, String token, String debugExecutorId) {
    ObjectNode queued = requests.enqueue(taskId, source, token, debugExecutorId);
    queued.remove("spec");
    return queued;
  }

  public ObjectNode status(String id) {
    ObjectNode value = requests.status(id);
    value.remove("spec");
    return value;
  }

  public JsonNode removeIssue(long id, String groupId, String sopId) {
    if (id < 1) throw new IllegalArgumentException("工单池编号无效。");
    java.util.UUID.fromString(groupId);
    if (!sopId.isEmpty()) java.util.UUID.fromString(sopId);
    try {
      return gateway.delete("/jira-pool/" + id + "?groupId=" + groupId + "&sopId=" + sopId);
    } catch (GatewayFailure error) {
      throw switch (error.getStatusCode()) {
        case 404 -> new NotFoundFailure("找不到工单池记录，请刷新后重试。");
        case 409 -> new ConflictFailure("工单已被占用，暂不能删除。");
        default -> new GatewayFailure(502, "无法确认删除结果，请刷新工单池核对。");
      };
    }
  }

  public JsonNode board(String group, Long before, String project, String task, String state) {
    return board(group, before, project, task, state, "");
  }

  public JsonNode board(
      String group, Long before, String project, String task, String state, String sopId) {
    return board(
        group,
        before,
        project,
        task,
        state,
        sopId,
        new JiraPagination(null, 50),
        new JiraPagination(null, 50),
        false);
  }

  public JsonNode board(
      String group,
      Long before,
      String project,
      String task,
      String state,
      String sopId,
      JiraPagination pagination,
      JiraPagination collections,
      boolean autoSelectSop) {
    return board(
        group,
        before,
        project,
        task,
        state,
        sopId,
        pagination,
        collections,
        autoSelectSop,
        null,
        null);
  }

  public JsonNode board(
      String group,
      Long before,
      String project,
      String task,
      String state,
      String sopId,
      JiraPagination pagination,
      JiraPagination collections,
      boolean autoSelectSop,
      LocalDate startDate,
      LocalDate endDate) {
    if (!sopId.isEmpty()) java.util.UUID.fromString(sopId);
    var options = requests.sopOptions(group);
    if (autoSelectSop && !group.isEmpty() && sopId.isEmpty() && options.size() == 1) {
      sopId = options.get(0).path("sopId").asText();
      if (pagination.page() != null) pagination = new JiraPagination(1, pagination.pageSize());
      if (collections != null && collections.page() != null)
        collections = new JiraPagination(1, collections.pageSize());
    }
    String collectionQuery = "";
    if (collections == null) collectionQuery = "&includeCollections=false";
    else if (collections.page() != null)
      collectionQuery =
          "&collectionPage=" + collections.page() + "&collectionPageSize=" + collections.pageSize();
    String filters =
        "&project="
            + encode(project)
            + "&task="
            + encode(task)
            + "&state="
            + encode(state)
            + (sopId.isEmpty() ? "" : "&sopId=" + sopId);
    ObjectNode result =
        (ObjectNode)
            gateway.get(
                "/jira-pool?groupId="
                    + group
                    + (before == null ? "" : "&before=" + before)
                    + filters
                    + pagination.query(before)
                    + collectionQuery
                    + dateQuery(startDate, endDate));
    for (JsonNode item : result.path("items")) {
      if (item.hasNonNull("workflow_id"))
        ((ObjectNode) item).put("monitorUrl", runs.monitorUrl(item.path("workflow_id").asText()));
      for (JsonNode execution : item.path("executions"))
        ((ObjectNode) execution)
            .put("monitorUrl", runs.monitorUrl(execution.path("workflowId").asText()));
    }
    for (JsonNode groupRow : result.path("groupOverview").path("groups")) {
      for (JsonNode run : groupRow.path("runs")) {
        ((ObjectNode) run).put("monitorUrl", runs.monitorUrl(run.path("workflowId").asText()));
      }
    }
    result.put("effectiveSopId", sopId);
    result.set("sops", options);
    result.set("schedules", requests.scheduleOverview(group));
    return result;
  }

  public JsonNode collections(String group, String sopId, String kind, JiraPagination pagination) {
    if (!sopId.isEmpty()) java.util.UUID.fromString(sopId);
    if (!kind.equals("poll") && !kind.equals("dispatch"))
      throw new IllegalArgumentException("记录类型无效。");
    ObjectNode result =
        (ObjectNode)
            gateway.get(
                "/jira-collections?groupId="
                    + encode(group)
                    + "&sopId="
                    + encode(sopId)
                    + "&kind="
                    + kind
                    + pagination.query(null));
    result.set("sops", requests.sopOptions(group));
    return result;
  }

  public JsonNode history(String group, Long before, String sopId, JiraPagination pagination) {
    ObjectNode result = (ObjectNode) workflows.jiraRuns(group, before, sopId, pagination);
    result.set("sops", requests.sopOptions(group));
    return result;
  }

  public JsonNode statistics(
      String group, String project, String category, String developer, Long before, boolean items) {
    return statistics(group, project, category, developer, before, items, "");
  }

  public JsonNode statistics(
      String group,
      String project,
      String category,
      String developer,
      Long before,
      boolean items,
      String sopId) {
    return statistics(
        group,
        project,
        category,
        developer,
        before,
        items,
        sopId,
        new JiraPagination(null, 50),
        false,
        null,
        null);
  }

  public JsonNode statistics(
      String group,
      String project,
      String category,
      String developer,
      Long before,
      boolean items,
      String sopId,
      JiraPagination pagination,
      boolean bySop,
      LocalDate startDate,
      LocalDate endDate) {
    if (!sopId.isEmpty()) java.util.UUID.fromString(sopId);
    ObjectNode result =
        (ObjectNode)
            gateway.get(
                "/jira-statistics"
                    + (items ? "/items" : "")
                    + "?groupId="
                    + encode(group)
                    + "&project="
                    + encode(project)
                    + "&category="
                    + encode(category)
                    + "&developer="
                    + encode(developer)
                    + (sopId.isEmpty() ? "" : "&sopId=" + sopId)
                    + (before == null ? "" : "&before=" + before)
                    + pagination.query(before)
                    + (bySop ? "&bySop=true" : "")
                    + dateQuery(startDate, endDate));
    for (JsonNode item : result.path("items")) {
      if (item.hasNonNull("workflowId"))
        ((ObjectNode) item).put("monitorUrl", runs.monitorUrl(item.path("workflowId").asText()));
    }
    result.set("sops", requests.sopOptions(group));
    return result;
  }

  private static String dateQuery(LocalDate startDate, LocalDate endDate) {
    if ((startDate == null) != (endDate == null)
        || (startDate != null && startDate.isAfter(endDate)))
      throw new IllegalArgumentException("请填写有效的开始和结束日期，开始日期不能晚于结束日期。");
    return (startDate == null ? "" : "&startDate=" + startDate + "&endDate=" + endDate);
  }

  private static String encode(String value) {
    return java.net.URLEncoder.encode(value, java.nio.charset.StandardCharsets.UTF_8);
  }

  // 包括钉钉消息关联在内的外层事务提交后才唤醒。队列满时由定时扫描接手。
  @TransactionalEventListener
  public void onEnqueued(JiraRequestStore.Enqueued event) {
    worker.submit(event.requestId(), () -> advance(event.requestId(), true));
  }

  @Scheduled(fixedDelay = 30_000)
  void tick() {
    worker.submit(
        "dispatch",
        () -> {
          var pending = requests.pending();
          warnedRequests.retainAll(pending);
          for (String id : pending) advance(id);
        });
  }

  @jakarta.annotation.PreDestroy
  void close() {
    worker.close();
  }

  void advance(String id) {
    advance(id, false);
  }

  private void advance(String id, boolean newlyQueued) {
    boolean failed = false;
    try {
      // 一次最多用掉首次容量检查的空位；每领取下一单仍重新核验容量及截止时刻。
      int remaining = advanceOne(id, Integer.MAX_VALUE, newlyQueued);
      while (remaining > 0) remaining = advanceOne(id, remaining, false);
    } catch (RuntimeException error) {
      failed = true;
      if (warnedRequests.add(id))
        LOGGER.warn(
            "Jira 派发尚未完成，requestId={}，异常类型={}；后台将继续重试，连续失败不再重复警告。",
            id,
            error.getClass().getSimpleName());
    } finally {
      if (!failed) warnedRequests.remove(id);
    }
  }

  private int advanceOne(String id, int budget, boolean newlyQueued) {
    try {
      ObjectNode request = requests.status(id);
      // 排队期间定时扫描可能已处理该请求，立即唤醒只负责首次尝试。
      if (newlyQueued && !"pending".equals(request.path("state").asText())) return 0;
      String taskId = request.path("taskDefinitionId").asText();
      if (!request.hasNonNull("workflowId")) requests.validate(id, taskId);
      ObjectNode spec = (ObjectNode) request.path("spec");
      ObjectNode collection =
          spec.deepCopy().put("requestId", id).put("source", request.path("source").asText());
      JsonNode result = gateway.post("/jira-collections", collection);
      String state = result.path("state").asText();
      if (state.equals("failed") || state.equals("cancelled")) {
        requests.state(id, state, result.path("reason").asText());
        return 0;
      }
      if (!state.equals("ready")) {
        requests.state(id, "waiting", "等待工单池准备派发。");
        return 0;
      }
      if (request.path("source").asText().equals("schedule")) requests.collectionReady(id);
      int available = 1;
      if (!request.hasNonNull("reservationId")) {
        if (result.path("pending").asInt() == 0) {
          requests.state(id, "empty", "没有待分配工单。");
          return 0;
        }
        ObjectNode preview =
            spec.deepCopy().put("workflowId", java.util.UUID.randomUUID().toString());
        if (spec.path("jira").has("defaultProfileId")) {
          if (!result.path("projectProfile").isObject()) {
            requests.state(id, "waiting", "等待可领取的工单。");
            return 0;
          }
          WorkflowRunStore.applyIssueProfile(preview, result.path("projectProfile"));
        }
        available = gateway.post("/jira-capacity", preview).path("capacity").asInt();
        if (available <= 0) {
          requests.state(
              id,
              "waiting",
              spec.has("debugExecutorId") ? "工单已采集，等待所选调试执行机及监督机可用。" : "工单已采集，等待空闲机器。");
          return 0;
        }
      }
      String reservation = requests.reservation(id);
      JsonNode reservationResult =
          gateway.post(
              "/jira-reservations",
              spec.objectNode().put("requestId", id).put("reservationId", reservation));
      JsonNode binding = reservationResult.path("reservation");
      if (!binding.isObject()) {
        JsonNode latest = gateway.get("/jira-collections/" + id);
        requests.state(
            id,
            !reservationResult.has("state") && latest.path("pending").asInt() == 0
                ? "empty"
                : "waiting",
            "等待核验、空闲监督机或可领取工单。");
        return 0;
      }
      var prepared = requests.prepare(id, taskId, (ObjectNode) binding);
      if (request.hasNonNull("workflowId")) workflows.submitPrepared(prepared.prepared());
      else
        workflows.submitReservation(prepared, request.path("source").asText(), "已领取 Jira 工单并启动任务。");
      boolean remaining =
          request.path("source").asText().equals("schedule")
              && gateway.get("/jira-collections/" + id).path("pending").asInt() > 0;
      requests.dispatched(id, remaining);
      return remaining && request.hasNonNull("windowEndsAt") ? Math.min(budget, available) - 1 : 0;
    } catch (ConflictFailure error) {
      ObjectNode current = requests.status(id);
      if (current.hasNonNull("workflowId")
          && !runs.runStatus(current.path("workflowId").asText()).equals("submit_failed")) {
        requests.state(id, "dispatching", "运行已创建，正在等待提交确认。");
      } else {
        gateway.delete("/jira-collections/" + id);
        requests.state(
            id,
            "cancelled",
            error instanceof JiraRequestStore.WindowEnded
                ? error.getMessage()
                : "配置已变化或提交失败，旧来源停止派发。");
      }
      return 0;
    }
  }
}
