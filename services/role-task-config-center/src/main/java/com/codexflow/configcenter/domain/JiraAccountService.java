package com.codexflow.configcenter.domain;

import com.codexflow.configcenter.client.GatewayClient;
import com.codexflow.configcenter.client.GatewayFailure;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.ObjectMapper;

/** 中央账号代理；配置写锁协调 SOP 引用、启动意图和账号删除。 */
@Service
public class JiraAccountService {
  private final GatewayClient gateway;
  private final GroupService groups;
  private final JdbcTemplate jdbc;
  private final ObjectMapper mapper;

  public JiraAccountService(
      GatewayClient gateway, GroupService groups, JdbcTemplate jdbc, ObjectMapper mapper) {
    this.gateway = gateway;
    this.groups = groups;
    this.jdbc = jdbc;
    this.mapper = mapper;
  }

  public JsonNode list(String groupId) {
    if (groupId != null && !groupId.isEmpty()) GroupService.validateId(groupId);
    return gateway.get(
        "/jira-accounts" + (groupId == null || groupId.isEmpty() ? "" : "?groupId=" + groupId));
  }

  @Transactional
  public JsonNode save(String id, JsonNode body) {
    groups.lock();
    groups.require(body.path("groupId").asText());
    if (id == null) return gateway.post("/jira-accounts", body);
    GroupService.validateId(id);
    return gateway.put("/jira-accounts/" + id, body);
  }

  public JsonNode test(String id, JsonNode body) {
    GroupService.validateId(id);
    return gateway.post("/jira-accounts/" + id + "/test", body);
  }

  public JsonNode revealToken(String id, JsonNode body) {
    GroupService.validateId(id);
    JsonNode result;
    try {
      result = gateway.revealJiraToken(id, body);
    } catch (GatewayFailure error) {
      switch (error.getStatusCode()) {
        case 409 -> throw new ConflictFailure("账号已变化，请刷新后重试。");
        case 404 -> throw new NotFoundFailure("找不到 Jira 账号或查看接口，请刷新并检查网关版本。");
        case 400 -> throw new IllegalArgumentException("无法查看，请检查账号是否已配置 Token。");
        case 403 -> throw new GatewayFailure(502, "仅支持配置中心通过本机回环地址连接网关查看 Token。");
        default -> throw new GatewayFailure(502, "暂时无法查看 Token，请稍后重试。");
      }
    }
    JsonNode token = result.path("token");
    if (!token.isString() || token.asText().isBlank()) throw new GatewayFailure(502, "未获取到 Token。");
    return mapper.createObjectNode().put("token", token.asText());
  }

  public JsonNode options(String id, String project, String issueType, boolean refresh) {
    GroupService.validateId(id);
    return gateway.get(
        "/jira-accounts/"
            + id
            + "/options?project="
            + java.net.URLEncoder.encode(project, java.nio.charset.StandardCharsets.UTF_8)
            + "&issueType="
            + java.net.URLEncoder.encode(issueType, java.nio.charset.StandardCharsets.UTF_8)
            + "&refresh="
            + refresh);
  }

  @Transactional
  public JsonNode delete(String id, long version) {
    GroupService.validateId(id);
    groups.lock();
    if (jdbc.queryForObject(
            "SELECT COUNT(*) FROM codex_sop_sops WHERE deleted=FALSE AND jira_connection_id=?",
            Long.class,
            id)
        > 0) throw new ConflictFailure("账号已被有效 SOP 引用，请先调整 SOP。");
    for (String payload :
        jdbc.queryForList(
            "SELECT COALESCE(s.spec_json,r.spec_json) FROM codex_jira_requests r LEFT JOIN codex_jira_request_specs s ON s.id=r.spec_snapshot_id WHERE r.state IN ('pending','waiting','dispatching')",
            String.class)) checkReference(id, payload);
    for (String payload :
        jdbc.queryForList(
            "SELECT submitted_json FROM codex_sop_task_runs WHERE status IN ('submitting','queued','running','cancelling')",
            String.class)) checkReference(id, payload);
    return gateway.delete("/jira-accounts/" + id + "?version=" + version);
  }

  private void checkReference(String id, String payload) {
    if (id.equals(mapper.readTree(payload).path("jira").path("connectionId").asText()))
      throw new ConflictFailure("账号仍被待派发来源或未完成运行引用。");
  }
}
