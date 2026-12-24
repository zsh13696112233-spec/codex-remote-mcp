package com.codexflow.configcenter.domain;

import com.codexflow.configcenter.client.GatewayClient;
import com.codexflow.configcenter.client.GatewayFailure;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.node.JsonNodeFactory;
import tools.jackson.databind.node.ObjectNode;

/** 中央分组目录及配置中心跨实例写入互斥；本地不复制分组目录。 */
@Service
public class GroupService {
  private final GatewayClient gateway;
  private final JdbcTemplate jdbc;
  private final tools.jackson.databind.ObjectMapper mapper;

  public GroupService(
      GatewayClient gateway, JdbcTemplate jdbc, tools.jackson.databind.ObjectMapper mapper) {
    this.gateway = gateway;
    this.jdbc = jdbc;
    this.mapper = mapper;
  }

  public void lock() {
    jdbc.queryForObject(
        "SELECT id FROM codex_group_write_lock WHERE id=1 FOR UPDATE", Integer.class);
  }

  public String require(String id) {
    validateId(id);
    for (JsonNode group : gateway.get("/agent-groups").path("groups")) {
      if (id.equals(group.path("id").asText())) return group.path("name").asText();
    }
    throw new ConflictFailure("所选分组不存在，请刷新分组列表。");
  }

  java.util.function.Predicate<SopEntity> issueSops() {
    java.util.Set<GatewayClient.IssueSop> targets;
    try {
      targets = gateway.issueSops();
    } catch (GatewayFailure failure) {
      throw new GatewayFailure(502, "无法确认流程接单关系，请检查网关后重试。", failure);
    }
    return sop ->
        sop.acceptsIssues()
            && sop.projectMode == null
            && targets.contains(new GatewayClient.IssueSop(sop.groupId, sop.id));
  }

  boolean autoReceives(SopEntity sop) {
    return sop.acceptsIssues() && sop.projectMode == null && issueSops().test(sop);
  }

  // 任务入队后可以改选其他流程，待派发请求仍属于入队时冻结的 SOP。
  boolean hasPendingDispatch(String sopId) {
    return jdbc.query(
        """
        SELECT COALESCE(s.spec_json, r.spec_json) AS spec_json
        FROM codex_jira_requests r LEFT JOIN codex_jira_request_specs s ON s.id=r.spec_snapshot_id
        WHERE r.state IN ('pending','waiting','dispatching')
        """,
        rows -> {
          while (rows.next()) {
            if (sopId.equals(mapper.readTree(rows.getString("spec_json")).path("sopId").asText()))
              return true;
          }
          return false;
        });
  }

  /** 在配置事务提交前撤下采集目标，接单关系仅在删除提交后的目录同步中清理。 */
  void withdrawIntakeTarget(String groupId, String sopId, boolean deleting) {
    validateId(groupId);
    validateId(sopId);
    var body =
        mapper
            .createObjectNode()
            .put("groupId", groupId)
            .put("sopId", sopId)
            .put("operation", deleting ? "delete" : "change");
    try {
      gateway.post("/jira-intake-targets/withdraw", body);
    } catch (GatewayFailure failure) {
      if (failure.getStatusCode() == 409)
        throw new ConflictFailure(
            deleting ? "该流程仍有待处理或待匹配工单、预约或运行占用，暂时不能删除。" : "该流程已自动接单，不能改组或更改接单方式，请刷新流程。");
      throw new GatewayFailure(502, "无法确认采集目标状态，请刷新后重试。", failure);
    }
  }

  public JsonNode requireProfile(String id, String groupId) {
    validateId(id, "请选择有效的项目资料。");
    JsonNode profile = gateway.get("/project-profiles/" + id);
    same(groupId, profile.path("groupId").asText());
    return profile;
  }

  public JsonNode requireJira(String id, String groupId) {
    if (id == null || id.isBlank()) throw new ConflictFailure("旧 Jira 配置未绑定中央账号，请先编辑 SOP 选择账号。");
    validateId(id);
    JsonNode account = gateway.get("/jira-accounts/" + id);
    same(groupId, account.path("groupId").asText());
    if (!account.path("enabled").asBoolean()
        || !"passed".equals(account.path("testStatus").asText()))
      throw new ConflictFailure("请选择本组已启用且检测通过的 Jira 账号。");
    if (account.path("executorAlias").asText().isBlank())
      throw new ConflictFailure("请重新检测 Jira 账号，自动映射执行机 Jira 账号。");
    return account;
  }

  public static void validateId(String id) {
    validateId(id, "请先选择有效分组。");
  }

  private static void validateId(String id, String message) {
    if (id == null
        || !id.matches(
            "[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}"))
      throw new IllegalArgumentException(message);
  }

  public static void validateFilter(String id) {
    if (id != null && !id.isEmpty() && !"unassigned".equals(id)) validateId(id);
  }

  public static boolean matches(String actual, String filter) {
    validateFilter(filter);
    return filter == null
        || filter.isEmpty()
        || ("unassigned".equals(filter) ? actual == null : filter.equals(actual));
  }

  public static void same(String group, String other) {
    if (group == null || !group.equals(other)) throw new ConflictFailure("关联数据必须属于同一分组，请先完成归组。");
  }

  long count(String sql, Object... args) {
    return jdbc.queryForObject(sql, Long.class, args);
  }

  @Transactional(readOnly = true)
  public ObjectNode catalog() {
    ObjectNode result = JsonNodeFactory.instance.objectNode();
    var groups = result.putArray("groups");
    JsonNode machines = gateway.get("/agents").path("agents");
    for (JsonNode group : gateway.get("/agent-groups").path("groups")) {
      ObjectNode row = (ObjectNode) group.deepCopy();
      String id = row.path("id").asText();
      counts(row, id);
      long machineCount = 0;
      for (JsonNode machine : machines)
        if (id.equals(machine.path("groupId").asText())) machineCount++;
      row.put("machineCount", machineCount);
      groups.add(row);
    }
    ObjectNode unassigned = result.putObject("unassigned");
    counts(unassigned, null);
    unassigned.put("machineCount", 0);
    return result;
  }

  public ObjectNode scheduleGroups() {
    var directory = gateway.get("/agent-groups").path("groups");
    Map<String, Long> counts = new HashMap<>();
    jdbc.query(
        """
        SELECT t.group_id, COUNT(*) AS rule_count
        FROM codex_task_schedules s JOIN codex_sop_task_definitions t ON t.id=s.task_definition_id
        WHERE t.deleted=FALSE AND t.group_id IS NOT NULL GROUP BY t.group_id
        """,
        rs -> {
          counts.put(rs.getString("group_id"), rs.getLong("rule_count"));
        });
    ObjectNode result = JsonNodeFactory.instance.objectNode();
    var rows = result.putArray("groups");
    for (JsonNode group : directory) {
      String id = group.path("id").asText();
      rows.addObject()
          .put("id", id)
          .put("name", group.path("name").asText())
          .put("scheduleCount", counts.getOrDefault(id, 0L).longValue());
    }
    return result;
  }

  private void counts(ObjectNode row, String id) {
    String predicate = id == null ? " IS NULL" : " = ?";
    Object[] args = id == null ? new Object[0] : new Object[] {id};
    String[] tables = {"roles", "sops", "task_definitions"};
    String[] names = {"roleCount", "sopCount", "taskCount"};
    for (int i = 0; i < tables.length; i++)
      row.put(
          names[i],
          count(
              "SELECT COUNT(*) FROM codex_sop_"
                  + tables[i]
                  + " WHERE deleted=FALSE AND group_id"
                  + predicate,
              args));
    row.put(
        "scheduleCount",
        count(
            "SELECT COUNT(*) FROM codex_task_schedules s JOIN codex_sop_task_definitions t ON t.id=s.task_definition_id WHERE t.deleted=FALSE AND t.group_id"
                + predicate,
            args));
  }

  @Transactional
  public JsonNode save(String id, JsonNode body) {
    lock();
    if (id != null) validateId(id);
    return id == null
        ? gateway.post("/agent-groups", body)
        : gateway.put("/agent-groups/" + id, body);
  }

  @Transactional
  public JsonNode delete(String id) {
    validateId(id);
    lock();
    for (String table : List.of("roles", "sops", "task_definitions")) {
      if (count(
              "SELECT COUNT(*) FROM codex_sop_" + table + " WHERE deleted=FALSE AND group_id=?", id)
          > 0) throw new ConflictFailure("分组仍有有效配置，请先删除或移出后再删除分组。");
    }
    if (count(
            "SELECT COUNT(*) FROM codex_sop_task_runs WHERE group_id=? AND status IN ('submitting','queued','running','cancelling')",
            id)
        > 0) throw new ConflictFailure("分组仍有未结束运行，请结束后再删除。");
    return gateway.delete("/agent-groups/" + id);
  }

  void requireDebugExecutor(String groupId, String id) {
    for (JsonNode machine : gateway.get("/agents").path("agents")) {
      if (id.equals(machine.path("agentId").asText())
          && groupId.equals(machine.path("groupId").asText())
          && machine.path("debugMode").asBoolean()
          && machine.path("enabled").asBoolean()
          && "passed".equals(machine.path("testStatus").asText())) return;
    }
    throw new ConflictFailure("请选择本组已启用、检测通过的调试执行机。");
  }

  public void validateMachines(String groupId, String supervisor, List<String> executors) {
    ObjectNode body =
        JsonNodeFactory.instance
            .objectNode()
            .put("groupId", groupId)
            .put("supervisorId", supervisor);
    var array = body.putArray("executorIds");
    executors.forEach(array::add);
    gateway.post("/agents/validate", body);
  }

  public JsonNode modelCatalog(String agentId) {
    try {
      String id =
          org.springframework.web.util.UriUtils.encodePathSegment(
              agentId, java.nio.charset.StandardCharsets.UTF_8);
      return gateway.get("/agents/" + id + "/models");
    } catch (com.codexflow.configcenter.client.GatewayFailure error) {
      throw new com.codexflow.configcenter.client.GatewayFailure(503, "无法读取执行机支持的思考强度，请检查连接后重试。");
    }
  }

  public void validateEffort(String agentId, String model, String effort) {
    for (JsonNode entry : modelCatalog(agentId).path("models")) {
      if (!model.equals(entry.path("model").asText())) continue;
      for (JsonNode option : entry.path("supportedReasoningEfforts")) {
        if (effort.equals(option.asText())) return;
      }
    }
    throw new IllegalArgumentException("所选步骤模型不支持该思考强度，请刷新选项后重新选择。");
  }

  public void checkMachineMove(String id, JsonNode body) {
    boolean executor = false;
    for (JsonNode capability : body.path("capabilities"))
      if ("executor".equals(capability.asText())) executor = true;
    if (executor || !body.path("groupId").asText("").isBlank())
      require(body.path("groupId").asText());
    if (id == null) return;
    for (JsonNode machine : gateway.get("/agents").path("agents")) {
      if (!id.equals(machine.path("agentId").asText())
          || Objects.equals(body.path("groupId").asText(), machine.path("groupId").asText()))
        continue;
      checkMachineReferences(id, "改组");
    }
  }

  public void checkMachineDelete(String id) {
    checkMachineReferences(id, "删除");
  }

  private void checkMachineReferences(String id, String action) {
    if (count(
            "SELECT COUNT(*) FROM codex_sop_sops s WHERE s.deleted=FALSE AND (s.supervisor_agent_id=? OR EXISTS (SELECT 1 FROM codex_sop_steps n WHERE n.sop_id=s.id AND n.agent_id=?))",
            id,
            id)
        > 0) throw new ConflictFailure("机器已被有效 SOP 引用，请先调整 SOP 后再" + action + "。");
    // 活动历史可能来自已删除或已更换机器的配置；只读取提交快照中的机器编号。
    for (String payload :
        jdbc.queryForList(
            "SELECT submitted_json FROM codex_sop_task_runs WHERE status IN ('submitting','queued','running','cancelling')",
            String.class)) {
      JsonNode spec = mapper.readTree(payload);
      boolean referenced = id.equals(spec.path("supervisorAgentId").asText());
      for (JsonNode node : spec.path("nodes"))
        referenced |=
            id.equals(node.path("executor").path("agentId").asText())
                || id.equals(node.path("agentId").asText());
      if (referenced) throw new ConflictFailure("机器仍有关联任务运行，请结束运行后再" + action + "。");
    }
  }
}
