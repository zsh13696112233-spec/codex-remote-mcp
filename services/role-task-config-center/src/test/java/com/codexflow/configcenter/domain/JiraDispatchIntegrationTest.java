package com.codexflow.configcenter.domain;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.doCallRealMethod;
import static org.mockito.Mockito.doNothing;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.codexflow.configcenter.GroupedFixtureSupport;
import com.codexflow.configcenter.client.GatewayClient.IssueSop;
import com.codexflow.configcenter.client.GatewayFailure;
import com.codexflow.configcenter.dto.JiraDispatchRequest;
import com.codexflow.configcenter.dto.SopSaveRequest;
import com.codexflow.configcenter.dto.SopStepRequest;
import com.codexflow.configcenter.dto.TaskDefinitionSaveRequest;
import com.codexflow.configcenter.dto.TaskScheduleRequest;
import com.codexflow.configcenter.web.ProjectProfileController;
import java.time.Instant;
import java.time.ZoneId;
import java.time.ZonedDateTime;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import org.awaitility.Awaitility;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.transaction.support.TransactionTemplate;
import tools.jackson.databind.node.ObjectNode;

// 历史归属同步每轮只扫描 20 个任务，避免其他测试类的运行记录挤占这一批。
@SpringBootTest(
    properties =
        "spring.datasource.url=jdbc:h2:mem:jira_dispatch;MODE=MySQL;DATABASE_TO_LOWER=TRUE;DB_CLOSE_DELAY=-1")
class JiraDispatchIntegrationTest extends GroupedFixtureSupport {
  // 测试显式触发服务；禁止真实定时任务跨用例访问已重置的网关模拟对象。
  @org.springframework.test.context.bean.override.mockito.MockitoBean(name = "taskScheduler")
  org.springframework.scheduling.TaskScheduler taskScheduler;

  @Autowired JiraRequestStore requests;
  @Autowired JiraCollectionService collections;
  @Autowired ConfigService config;
  @Autowired WorkflowRunStore runs;
  @Autowired TaskLaunchStore launches;
  @Autowired DingTalkTaskBindingDirectory dingTalk;
  @Autowired TaskScheduleStore schedules;
  @Autowired ProjectProfileController profiles;
  @Autowired JdbcTemplate jdbc;
  @Autowired com.codexflow.configcenter.application.WorkflowRunService service;

  @Autowired TransactionTemplate transaction;

  @org.springframework.test.context.bean.override.mockito.MockitoSpyBean
  com.codexflow.configcenter.application.JiraPoolService pool;

  @org.junit.jupiter.api.BeforeEach
  void holdImmediateDispatch() {
    // 其余用例自行推进派发状态。
    doNothing().when(pool).onEnqueued(any());
  }

  @Test
  void webDispatchWakesOnceAfterCommitWithoutScheduledScan() {
    doCallRealMethod().when(pool).onEnqueued(any());
    var sop = unmountedSop();
    String sopId = sop.path("id").asText();
    var task =
        config.createTask(
            grouped(new TaskDefinitionSaveRequest("立即派发 " + sopId, "处理", sopId, null, true)), true);
    String taskId = task.path("id").asText();
    when(groupGateway.post(eq("/jira-collections"), any()))
        .thenReturn(sop.objectNode().put("state", "ready").put("pending", 0));
    transaction.executeWithoutResult(
        tx -> {
          service.runLatest(taskId, null);
          tx.setRollbackOnly();
        });
    verify(pool, never()).onEnqueued(any());
    String id =
        transaction.execute(
            tx -> {
              var queued = service.runLatest(taskId, null);
              var duplicate = service.runLatest(taskId, null);
              assertThat(duplicate.path("requestId")).isEqualTo(queued.path("requestId"));
              verify(pool, never()).onEnqueued(any());
              return queued.path("requestId").asText();
            });
    verify(pool).onEnqueued(new JiraRequestStore.Enqueued(id));
    Awaitility.await()
        .atMost(5, TimeUnit.SECONDS)
        .until(() -> "empty".equals(requests.status(id).path("state").asText()));
    verify(groupGateway).post(eq("/jira-collections"), any());
    assertThat(runs.listRuns(taskId)).isEmpty();
  }

  @ParameterizedTest
  @ValueSource(booleans = {false, true})
  void dispatchWaitingForTaskLeavesRequestAvailableToEnqueue(boolean prepare) throws Exception {
    String taskId = task().path("id").asText();
    var request = requests.enqueue(taskId, "web", null);
    String id = request.path("requestId").asText();
    var binding = request.objectNode().put("issueKey", "TEST-1");
    var dispatch =
        transaction.execute(
            tx -> {
              jdbc.queryForObject(
                  "SELECT id FROM codex_sop_task_definitions WHERE id=? FOR UPDATE",
                  String.class,
                  taskId);
              var worker =
                  CompletableFuture.runAsync(
                      () -> {
                        if (prepare) requests.prepare(id, taskId, binding);
                        else requests.validate(id, taskId);
                      });
              // 等待另一个事务确实被本事务阻塞，再模拟定时入队锁定同一个请求。
              Awaitility.await()
                  .atMost(5, TimeUnit.SECONDS)
                  .pollInSameThread()
                  .until(
                      () ->
                          jdbc.queryForObject(
                                  "SELECT COUNT(*) FROM INFORMATION_SCHEMA.SESSIONS WHERE BLOCKER_ID=SESSION_ID()",
                                  Integer.class)
                              > 0);
              assertThat(
                      jdbc.queryForObject(
                          "SELECT id FROM codex_jira_requests WHERE id=? FOR UPDATE NOWAIT",
                          String.class,
                          id))
                  .isEqualTo(id);
              return worker;
            });
    dispatch.get(5, TimeUnit.SECONDS);
  }

  @Test
  void sopOptionsUseCurrentConfigurationWithoutCollectionOrRunHistory() {
    var task = task();
    String sop = task.path("sopId").asText();
    jdbc.update("UPDATE codex_sop_sops SET name=?,enabled=FALSE WHERE id=?", "最新配置名称", sop);
    assertThat(requests.sopOptions(GROUP).toString()).contains(sop, "最新配置名称");
    assertThat(requests.sopOptions("").toString()).contains(sop);
    assertThat(requests.sopOptions(UUID.randomUUID().toString()).isEmpty()).isTrue();
    jdbc.update("UPDATE codex_sop_sops SET deleted=TRUE WHERE id=?", sop);
    assertThat(requests.sopOptions(GROUP).toString()).doesNotContain(sop);
    assertThat(requests.sopOptions("").toString()).doesNotContain(sop);
  }

  @Test
  void repeatedEmptyRequestsShareImmutableSnapshotAndLegacyRequestsRemainReadable() {
    String taskId = task().path("id").asText();
    var first = requests.enqueue(taskId, "web", null);
    String firstId = first.path("requestId").asText();
    requests.state(firstId, "empty", "没有待分配工单。");
    var second = requests.enqueue(taskId, "web", null);
    String secondId = second.path("requestId").asText();
    assertThat(secondId).isNotEqualTo(firstId);
    assertThat(second.path("spec")).isEqualTo(first.path("spec"));
    assertThat(
            jdbc.queryForList(
                "SELECT DISTINCT spec_snapshot_id FROM codex_jira_requests WHERE task_definition_id=?",
                String.class,
                taskId))
        .hasSize(1)
        .doesNotContainNull();
    assertThat(
            jdbc.queryForList(
                "SELECT spec_json FROM codex_jira_requests WHERE task_definition_id=?",
                String.class,
                taskId))
        .containsOnly("{}");
    requests.validate(secondId, taskId);
    // 已部署版本留下的内联快照仍可读取和校验。
    jdbc.update(
        "UPDATE codex_jira_requests SET spec_snapshot_id=NULL,spec_json=? WHERE id=?",
        second.path("spec").toString(),
        secondId);
    requests.validate(secondId, taskId);
    assertThat(requests.status(secondId).path("spec")).isEqualTo(first.path("spec"));
    requests.state(secondId, "empty", "没有待分配工单。");
    jdbc.update("UPDATE codex_sop_task_definitions SET name=? WHERE id=?", "变更后的任务", taskId);
    var third = requests.enqueue(taskId, "web", null);
    assertThat(third.path("spec")).isNotEqualTo(first.path("spec"));
    assertThat(requests.status(firstId).path("spec")).isEqualTo(first.path("spec"));
    assertThatThrownBy(() -> requests.validate(secondId, taskId))
        .isInstanceOf(ConflictFailure.class);
  }

  @Test
  @org.springframework.transaction.annotation.Transactional
  void pendingDispatchProtectsOriginalSopAfterTaskChanges() {
    String original = unmountedSop().path("id").asText();
    String replacement = unmountedSop().path("id").asText();
    when(groupGateway.issueSops()).thenReturn(Set.of(new IssueSop(GROUP, original)));
    var task =
        config.createTask(grouped(new TaskDefinitionSaveRequest("接单", "处理", original, null, true)));
    String taskId = task.path("id").asText();
    requests.enqueue(taskId, "web", null);
    config.updateTask(
        taskId, grouped(new TaskDefinitionSaveRequest("接单", "处理", replacement, null, true)));
    assertThatThrownBy(() -> config.deleteSop(original)).hasMessageContaining("待派发");
    verify(groupGateway, never()).post(eq("/jira-intake-targets/withdraw"), any());
  }

  @Test
  void targetSyncExcludesLegacyJqlAndCreatesNoLaunch() {
    var task = task();
    var before = jdbc.queryForObject("SELECT COUNT(*) FROM codex_jira_requests", Integer.class);
    var captured =
        new java.util.concurrent.atomic.AtomicReference<tools.jackson.databind.JsonNode>();
    when(groupGateway.post(eq("/jira-intake-targets"), any()))
        .thenAnswer(
            call -> {
              captured.set(call.getArgument(1));
              return task.objectNode();
            });
    var target = unmountedSop().path("id").asText();
    assertThat(captured.get().path("targets").toString()).contains(target);
    when(groupGateway.issueSops()).thenReturn(Set.of(new IssueSop(GROUP, target)));
    captured.set(null);
    transaction.executeWithoutResult(
        status -> {
          config.deleteSop(target);
          assertThat(captured.get()).isNull();
          status.setRollbackOnly();
        });
    assertThat(captured.get().path("targets").toString()).contains(target);
    assertThat(captured.get().path("deleted").toString()).doesNotContain(target);
    assertThat(config.getSop(target).path("autoReceive").asBoolean()).isTrue();
    config.deleteSop(target);
    verify(groupGateway, org.mockito.Mockito.times(2))
        .post(
            "/jira-intake-targets/withdraw",
            task.objectNode()
                .put("groupId", GROUP)
                .put("sopId", target)
                .put("operation", "delete"));
    assertThat(captured.get().path("targets").toString()).doesNotContain(target);
    assertThat(captured.get().path("deleted").valueStream())
        .contains(task.objectNode().put("groupId", GROUP).put("sopId", target));
    assertThat(captured.get().path("targets").isArray()).isTrue();
    assertThat(captured.get().toString()).doesNotContain(task.path("sopId").asText(), "jql");
    assertThat(jdbc.queryForObject("SELECT COUNT(*) FROM codex_jira_requests", Integer.class))
        .isEqualTo(before);
  }

  @Test
  void editTokenUsesDedicatedGatewayRouteAndDisablesCaching() throws Exception {
    String id = UUID.randomUUID().toString();
    var body = tools.jackson.databind.node.JsonNodeFactory.instance.objectNode();
    body.put("groupId", GROUP).put("version", 1);
    var result = body.objectNode().put("token", "fixture-value");
    when(groupGateway.post("/project-profiles/" + id + "/edit-token", body)).thenReturn(result);
    var request = new MockHttpServletRequest();
    request.setRemoteAddr("192.168.1.5");
    var response = profiles.editToken(id, body, request);
    assertThat(response.getHeaders().getCacheControl()).isEqualTo("no-store");
    assertThat(response.getBody()).isEqualTo(result);
    request.setRemoteAddr("203.0.113.5");
    assertThat(profiles.editToken(id, body, request).getStatusCode().value()).isEqualTo(403);
  }

  @Test
  @org.springframework.transaction.annotation.Transactional
  void classifiedSopRoutesExistingTasksWithoutChangingTaskSource() {
    var sop = unmountedSop();
    String id = sop.path("id").asText();
    var body = grouped(new TaskDefinitionSaveRequest("自动接单 " + id, "处理", id, null, true));
    var task = config.createTask(body);
    String taskId = task.path("id").asText();
    assertThat(runs.jiraSchedulingSpec(taskId)).isNull();
    var target = new com.codexflow.configcenter.client.GatewayClient.IssueSop(GROUP, id);
    when(groupGateway.issueSops()).thenReturn(Set.of(target));
    assertThat(config.getSop(id).path("autoReceive").asBoolean()).isTrue();
    assertThat(config.getTask(taskId).path("fromIssuePool").asBoolean()).isTrue();
    assertThat(config.updateTask(taskId, body).path("legacyIssueTask").asBoolean()).isFalse();
    String copy = config.copyTask(taskId).path("id").asText();
    assertThat(config.getTask(copy).path("fromIssuePool").asBoolean()).isTrue();
    assertThat(dingTalk.jiraTaskNamed(body.name())).isEqualTo(taskId);
    assertThatThrownBy(() -> launches.reserveLatest(taskId)).hasMessageContaining("领取");
    assertThat(runs.listRuns(taskId)).isEmpty();
    var queued = service.runLatest(taskId, null);
    var request = requests.status(queued.path("requestId").asText());
    assertThat(request.at("/spec/jira/defaultProfileId").isNull()).isTrue();
    assertThatThrownBy(() -> config.deleteSop(id)).hasMessageContaining("任务定义引用");
    var binding = sop.objectNode().put("issueKey", "GAME-12");
    var card =
        binding
            .putObject("projectProfile")
            .put("mode", "business")
            .put("id", UUID.randomUUID().toString())
            .put("revision", UUID.randomUUID().toString())
            .put("workingDirectory", "D:/game");
    var run = requests.prepare(request.path("requestId").asText(), taskId, binding).prepared();
    assertThat(run.payload().path("projectProfile")).isEqualTo(card);
    assertThat(run.payload().at("/jiraReservation/issueKey").asText()).isEqualTo("GAME-12");
    requests.state(request.path("requestId").asText(), "started", "已提交");
    assertThat(runs.jiraSchedulingSpec(taskId)).isNotNull();
    assertThat(config.getTask(copy).path("fromIssuePool").asBoolean()).isTrue();
    when(groupGateway.issueSops())
        .thenReturn(
            Set.of(
                new com.codexflow.configcenter.client.GatewayClient.IssueSop(
                    UUID.randomUUID().toString(), id)));
    assertThat(runs.jiraSchedulingSpec(taskId)).isNull();
    assertThat(config.getTask(copy).path("fromIssuePool").asBoolean()).isFalse();
    assertThat(runs.prepareRetry(run.workflowId()).payload().path("projectProfile"))
        .isEqualTo(card);
  }

  @Test
  @org.springframework.transaction.annotation.Transactional
  void scheduledAutoReceiveDoesNotStartADirectRunWhenEmpty() {
    String id = unmountedSop().path("id").asText();
    var task =
        config.createTask(
            grouped(new TaskDefinitionSaveRequest("定时接单 " + id, "处理", id, null, true)));
    String taskId = task.path("id").asText();
    String rule =
        (String)
            schedules
                .save(
                    null,
                    new TaskScheduleRequest("定时接单", id, taskId, "interval", null, 5, true, GROUP))
                .get("id");
    try {
      when(groupGateway.issueSops())
          .thenReturn(
              Set.of(new com.codexflow.configcenter.client.GatewayClient.IssueSop(GROUP, id)));
      jdbc.update(
          "UPDATE codex_task_schedules SET next_at=? WHERE id=?",
          Instant.now().minusSeconds(1),
          rule);
      var dispatch =
          schedules.claimDispatches(ZonedDateTime.now(ZoneId.of("Asia/Shanghai")), 100).stream()
              .filter(d -> d.taskId().equals(taskId))
              .findFirst()
              .orElseThrow();
      assertThat(service.enqueueScheduledJira(taskId, dispatch.token())).isTrue();
      assertThat(runs.listRuns(taskId)).isEmpty();
      var requestId =
          jdbc.queryForObject(
              "SELECT id FROM codex_jira_requests WHERE task_definition_id=? AND source='schedule'",
              String.class,
              taskId);
      assertThat(requests.status(requestId).at("/spec/jira/source").asText()).isEqualTo("sop");
      requests.state(requestId, "empty", "无单");
      assertThat(config.getTask(taskId).path("fromIssuePool").asBoolean()).isTrue();
    } finally {
      schedules.delete(rule);
    }
  }

  private ObjectNode unmountedSop() {
    return config.createSop(groupDefinition(true, null));
  }

  private SopSaveRequest groupDefinition(boolean enabled, String profileId) {
    String role =
        jdbc.queryForObject(
            "SELECT id FROM codex_sop_roles ORDER BY created_at LIMIT 1", String.class);
    var step =
        new SopStepRequest(
            "步骤", role, "处理", null, null, null, null, null, null, null, null, Set.of(), Set.of());
    return new SopSaveRequest(
        "修复",
        null,
        null,
        null,
        null,
        enabled,
        "automatic",
        null,
        List.of(step),
        GROUP,
        false,
        null,
        "group",
        null,
        profileId,
        null);
  }

  @Test
  void automaticBindingSurvivesDisableAndBlocksManualAttachmentAndUnsafeDeletion() {
    var sop = unmountedSop();
    String id = sop.path("id").asText();
    when(groupGateway.issueSops()).thenReturn(Set.of(new IssueSop(GROUP, id)));
    assertThat(config.updateSop(id, groupDefinition(false, null)).path("autoReceive").asBoolean())
        .isTrue();
    assertThat(config.updateSop(id, groupDefinition(true, null)).path("autoReceive").asBoolean())
        .isTrue();
    String profile = UUID.randomUUID().toString();
    when(groupGateway.get("/project-profiles/" + profile))
        .thenReturn(sop.objectNode().put("groupId", GROUP));
    var directory = sop.objectNode();
    String otherGroup = UUID.randomUUID().toString();
    var groups = directory.putArray("groups");
    groups.addObject().put("id", GROUP).put("name", "测试组");
    groups.addObject().put("id", otherGroup).put("name", "其他分组");
    when(groupGateway.get("/agent-groups")).thenReturn(directory);
    assertThatThrownBy(() -> config.assignGroups("sops", List.of(id), otherGroup))
        .hasMessageContaining("不能更改所属分组");
    var attached = groupDefinition(true, profile);
    assertThatThrownBy(() -> config.updateSop(id, attached)).hasMessageContaining("不能手动挂载");
    verify(groupGateway, never()).post(eq("/jira-intake-targets/withdraw"), any());
    when(groupGateway.post(eq("/jira-intake-targets/withdraw"), any()))
        .thenThrow(new GatewayFailure(409, "conflict"));
    assertThatThrownBy(() -> config.deleteSop(id)).hasMessageContaining("暂时不能删除");
    assertThat(config.getSop(id).path("autoReceive").asBoolean()).isTrue();
    // 编辑时还未接单，撤下目标前发生了首次分类。
    when(groupGateway.issueSops()).thenReturn(Set.of());
    assertThatThrownBy(() -> config.updateSop(id, attached)).hasMessageContaining("已自动接单");
    assertThat(config.getSop(id).path("acceptsIssues").asBoolean()).isTrue();
  }

  @Test
  void unmountedSopCanRunDirectlyOrFromThePoolWithoutChangingItsDefinition() {
    String profileId = UUID.randomUUID().toString();
    var sop = unmountedSop();
    var step =
        new SopStepRequest(
            "步骤",
            sop.at("/steps/0/roleId").asText(),
            "处理",
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            Set.of(),
            Set.of());
    String id = sop.path("id").asText();
    assertThat(sop.path("acceptsIssues").asBoolean()).isTrue();
    var profile =
        sop.objectNode()
            .put("groupId", GROUP)
            .put("revision", UUID.randomUUID().toString())
            .put("workingDirectory", "D:/collect");
    when(groupGateway.get("/project-profiles/" + profileId)).thenReturn(profile);
    var attached =
        new SopSaveRequest(
            "采集",
            null,
            null,
            null,
            null,
            true,
            "automatic",
            null,
            List.of(step),
            GROUP,
            false,
            null,
            "group",
            null,
            profileId,
            null);
    var collector = config.createSop(attached);
    assertThat(collector.path("projectMode").asText()).isEqualTo("collector");
    assertThat(collector.path("acceptsIssues").asBoolean()).isFalse();
    var collectTask =
        grouped(
            new TaskDefinitionSaveRequest("采集", "采集", collector.path("id").asText(), null, true));
    assertThatThrownBy(() -> config.createTask(collectTask, true))
        .isInstanceOf(ConflictFailure.class);
    var collectRun =
        runs.prepareLatest(config.createTask(collectTask).path("id").asText()).payload();
    assertThat(collectRun.at("/projectProfile/mode").asText()).isEqualTo("collector");
    assertThat(collectRun.has("jira")).isFalse();

    var captured =
        new java.util.concurrent.atomic.AtomicReference<tools.jackson.databind.JsonNode>();
    when(groupGateway.post(eq("/jira-intake-targets"), any()))
        .thenAnswer(
            call -> {
              captured.set(call.getArgument(1));
              return sop.objectNode();
            });
    collections.synchronizeTargets();
    var targets = captured.get().path("targets");
    assertThat(targets.toString()).contains(id).doesNotContain(collector.path("id").asText());
    assertThat(
            targets
                .valueStream()
                .filter(row -> id.equals(row.path("sopId").asText()))
                .findFirst()
                .orElseThrow()
                .path("profileId")
                .isNull())
        .isTrue();

    var direct =
        config.createTask(
            grouped(new TaskDefinitionSaveRequest("直接 " + id, "直接运行", id, null, true)));
    String directId = direct.path("id").asText();
    assertThat(runs.jiraSchedulingSpec(directId)).isNull();
    assertThat(dingTalk.jiraTaskNamed(direct.path("name").asText())).isNull();
    var directRun = launches.reserveLatest(directId).prepared().payload();
    assertThat(directRun.has("jira") || directRun.has("projectProfile")).isFalse();
    assertThat(directRun.path("requireUnassignedSop").asBoolean()).isTrue();

    var definition = grouped(new TaskDefinitionSaveRequest("工单 " + id, "领取", id, null, true));
    var task = config.createTask(definition, true);
    String taskId = task.path("id").asText();
    assertThat(config.updateTask(taskId, definition).path("fromIssuePool").asBoolean()).isTrue();
    assertThat(config.copyTask(taskId).path("fromIssuePool").asBoolean()).isTrue();
    assertThat(dingTalk.jiraTaskNamed(definition.name())).isEqualTo(taskId);
    assertThatThrownBy(() -> config.updateTask(taskId, collectTask))
        .isInstanceOf(ConflictFailure.class);
    assertThatThrownBy(() -> config.updateSop(id, attached))
        .isInstanceOf(ConflictFailure.class)
        .hasMessageContaining("工单任务");
    assertThatThrownBy(() -> launches.reserveLatest(taskId))
        .isInstanceOf(ConflictFailure.class)
        .hasMessageContaining("领取");
    assertThat(runs.listRuns(taskId)).isEmpty();
    var request = requests.enqueue(taskId, "web", null);
    assertThat(request.at("/spec/jira/defaultProfileId").isNull()).isTrue();
    assertThat(request.at("/spec/sopId").asText()).isEqualTo(id);
    var binding = sop.objectNode().put("issueKey", "GAME-12");
    String revision = UUID.randomUUID().toString();
    var card =
        binding
            .putObject("projectProfile")
            .put("mode", "business")
            .put("id", UUID.randomUUID().toString())
            .put("revision", revision)
            .put("workingDirectory", "D:/game");
    var run = requests.prepare(request.path("requestId").asText(), taskId, binding).prepared();
    assertThat(run.payload().path("projectProfile")).isEqualTo(card);
    assertThat(run.payload().at("/jiraReservation/issueKey").asText()).isEqualTo("GAME-12");
    assertThat(runs.prepareRetry(run.workflowId()).payload().path("projectProfile"))
        .isEqualTo(card);
  }

  @ParameterizedTest
  @ValueSource(booleans = {false, true})
  void businessSopFreezesTheReservedProfileWithOrWithoutADefault(boolean useDefault) {
    String role =
        jdbc.queryForObject(
            "SELECT id FROM codex_sop_roles ORDER BY created_at LIMIT 1", String.class);
    var step =
        new SopStepRequest(
            "步骤", role, "处理工单", null, null, null, null, null, null, null, null, Set.of(), Set.of());
    String defaultId = useDefault ? UUID.randomUUID().toString() : null;
    if (useDefault)
      when(groupGateway.get("/project-profiles/" + defaultId))
          .thenReturn(
              tools.jackson.databind.node.JsonNodeFactory.instance
                  .objectNode()
                  .put("groupId", GROUP));
    var sop =
        config.createSop(
            new SopSaveRequest(
                "业务 " + UUID.randomUUID(),
                null,
                null,
                null,
                null,
                true,
                "automatic",
                null,
                List.of(step),
                GROUP,
                false,
                null,
                "group",
                null,
                defaultId,
                "business"));
    String sopId = sop.path("id").asText();
    var original =
        config.createTask(
            grouped(
                new TaskDefinitionSaveRequest(
                    "任务 " + UUID.randomUUID(),
                    "处理一项",
                    sopId,
                    null,
                    true,
                    null,
                    false,
                    null,
                    false)));
    String taskId = original.path("id").asText();
    collections.synchronizeTargets();
    assertThat(service.deferScheduledForResources(taskId, "fixture")).isFalse();
    var request = requests.enqueue(taskId, "web", null);
    assertThat(request.at("/spec/jira/source").asText()).isEqualTo("sop");
    assertThat(request.at("/spec/jira/defaultProfileId").asText(null)).isEqualTo(defaultId);
    assertThat(request.path("spec").has("projectProfile")).isFalse();
    String revision = UUID.randomUUID().toString();
    var binding = original.objectNode().put("issueKey", "TEST-1").put("connectionId", revision);
    var card =
        binding
            .putObject("projectProfile")
            .put("mode", "business")
            .put("id", UUID.randomUUID().toString())
            .put("revision", revision)
            .put("workingDirectory", "D:/other");
    var run = requests.prepare(request.path("requestId").asText(), taskId, binding).prepared();
    assertThat(run.payload().path("projectProfile")).isEqualTo(card);
    assertThat(run.payload().path("jiraReservation").has("projectProfile")).isFalse();
    assertThat(run.payload().at("/jira/connectionId").asText()).isEqualTo(revision);
    assertThat(runs.prepareRetry(run.workflowId()).payload().path("projectProfile"))
        .isEqualTo(card);
    var replacement =
        config.createSop(
            new SopSaveRequest(
                "新流程",
                null,
                null,
                null,
                null,
                true,
                "automatic",
                null,
                List.of(step),
                GROUP,
                false,
                null,
                "group",
                null));
    String copyId = config.copyTask(taskId).path("id").asText();
    var moved =
        config.updateTask(
            copyId,
            grouped(
                new TaskDefinitionSaveRequest(
                    "更换流程", "仍须领取", replacement.path("id").asText(), null, true)));
    assertThat(moved.path("fromIssuePool").asBoolean()).isTrue();
    assertThat(runs.jiraSchedulingSpec(copyId).at("/jira/source").asText()).isEqualTo("sop");
    jdbc.update("UPDATE codex_sop_sops SET project_mode='collector' WHERE id=?", sopId);
    assertThat(runs.jiraSchedulingSpec(taskId)).isNull();
  }

  private ObjectNode task() {
    return task("project = TEST AND status = 待办 AND assignee = currentUser()");
  }

  private ObjectNode task(String query) {
    org.mockito.Mockito.doReturn(
            tools.jackson.databind.node.JsonNodeFactory.instance
                .objectNode()
                .put("id", GROUP)
                .put("groupId", GROUP)
                .put("enabled", true)
                .put("testStatus", "passed")
                .put("executorAlias", "bot"))
        .when(groupGateway)
        .get("/jira-accounts/" + GROUP);
    String role =
        jdbc.queryForObject(
            "SELECT id FROM codex_sop_roles ORDER BY created_at LIMIT 1", String.class);
    var step =
        new SopStepRequest(
            "步骤", role, "处理工单", null, null, null, null, null, null, null, null, Set.of(), Set.of());
    var sop =
        config.createSop(
            new SopSaveRequest(
                "Jira " + UUID.randomUUID(),
                null,
                null,
                null,
                null,
                true,
                "automatic",
                null,
                List.of(step),
                GROUP,
                false,
                null,
                "group",
                new JiraDispatchRequest(query, "bot", GROUP)));
    assertThat(sop.path("jira").path("account").asText()).isEqualTo("bot");
    return config.createTask(
        grouped(
            new TaskDefinitionSaveRequest(
                "Jira task " + UUID.randomUUID(),
                "处理一项",
                sop.path("id").asText(),
                null,
                true,
                null,
                false,
                null,
                false)));
  }

  @Test
  void jiraRunsFreezeConfigurationAndDoNotUseSingleTaskSlot() {
    var task = task();
    String id = task.path("id").asText();
    var first = launches.reserveLatest(id).prepared();
    var second = launches.reserveLatest(id).prepared();
    assertThat(first.workflowId()).isNotEqualTo(second.workflowId());
    assertThat(launches.activeWorkflowId(id)).isEmpty();
    assertThat(launches.activeLaunches())
        .extracting(TaskLaunchStore.ActiveLaunch::workflowId)
        .contains(first.workflowId(), second.workflowId());
    jdbc.update(
        "UPDATE codex_sop_sops SET jira_jql='project = CHANGED',jira_account='other' WHERE id=?",
        task.path("sopId").asText());
    jdbc.update("UPDATE codex_sop_sops SET name='改名后的流程' WHERE id=?", task.path("sopId").asText());
    var frozen = runs.frozenSopContexts(List.of(first.workflowId())).path(first.workflowId());
    assertThat(frozen.path("sopName").asText()).isEqualTo(task.path("sopName").asText());
    assertThat(frozen.path("sopId").asText()).isEqualTo(task.path("sopId").asText());
    var retry = runs.prepareRetry(first.workflowId());
    assertThat(first.payload().path("jiraDeliveryVersion").asInt()).isEqualTo(3);
    assertThat(retry.payload().path("jiraDeliveryVersion").asInt()).isEqualTo(3);
    assertThat(retry.payload().path("jira").path("jql").asText())
        .isEqualTo(
            "project = TEST AND status = 10205 AND assignee = currentUser() AND \"处理角色\" = \"Planner\"");
    assertThat(retry.payload().path("jira").path("connectionId").asText()).isEqualTo(GROUP);
    assertThat(retry.payload().path("jiraRetryOf").asText()).isEqualTo(first.workflowId());
    assertThat(first.payload().has("supervisorAgentId")).isFalse();
    assertThat(first.payload().path("nodes").get(0).has("cwd")).isFalse();
  }

  @Test
  void metadataSyncBeforeSubmissionMustNotMarkSopAsRegistered() {
    var task = task();
    var prepared = launches.reserveLatest(task.path("id").asText()).prepared();
    var legacyPayload = prepared.payload().deepCopy();
    legacyPayload.remove("sopId");
    legacyPayload.remove("sopName");
    jdbc.update(
        "UPDATE codex_sop_task_runs SET submitted_json=? WHERE workflow_id=?",
        legacyPayload.toString(),
        prepared.workflowId());
    var frozen = runs.getPrepared(prepared.workflowId()).payload().deepCopy();
    var snapshot =
        jdbc.queryForObject(
            "SELECT snapshot_json FROM codex_sop_task_runs WHERE workflow_id=?",
            String.class,
            prepared.workflowId());
    when(groupGateway.post(eq("/workflow-task-bindings"), any()))
        .thenAnswer(
            call -> {
              // 网关跳过尚不存在的运行后，提交恰好完成，再写入登记标记。
              runs.recordGatewayStatus(
                  prepared.workflowId(), task.objectNode().put("status", "queued"), "queued");
              var response = task.objectNode().put("registered", true);
              response.putArray("sopRegisteredWorkflowIds");
              return response;
            });
    service.synchronizeRuntimeScopes();
    assertThat(
            jdbc.queryForObject(
                "SELECT runtime_sop_registered FROM codex_sop_task_runs WHERE workflow_id=?",
                Boolean.class,
                prepared.workflowId()))
        .isFalse();
    assertThat(runs.pendingRuntimeScopes(task.path("id").asText())).contains(prepared.workflowId());
    var confirmed = task.objectNode().put("registered", true);
    confirmed.putArray("sopRegisteredWorkflowIds").add(prepared.workflowId());
    when(groupGateway.post(eq("/workflow-task-bindings"), any())).thenReturn(confirmed);
    service.synchronizeRuntimeScopes();
    assertThat(
            jdbc.queryForObject(
                "SELECT runtime_sop_registered FROM codex_sop_task_runs WHERE workflow_id=?",
                Boolean.class,
                prepared.workflowId()))
        .isTrue();
    assertThat(runs.pendingRuntimeScopes(task.path("id").asText()))
        .doesNotContain(prepared.workflowId());
    assertThat(runs.getPrepared(prepared.workflowId()).payload()).isEqualTo(frozen);
    assertThat(
            jdbc.queryForObject(
                "SELECT snapshot_json FROM codex_sop_task_runs WHERE workflow_id=?",
                String.class,
                prepared.workflowId()))
        .isEqualTo(snapshot);
  }

  @Test
  void jiraQueryCannotBypassStatusAndCurrentAssignee() {
    for (String query :
        List.of(
            "project = TEST",
            "project = TEST AND status = 10205",
            "project = TEST AND status IN () AND assignee = currentUser()",
            "project = TEST AND status = 待办 AND assignee = currentUser() OR project = OTHER",
            "project = TEST AND status = 待办 AND assignee = other",
            "project = TEST AND status = 待办 AND assignee = \"currentUser()\"",
            "project = TEST AND status = 待办 AND assignee = currentUser() AND priority = High")) {
      assertThatThrownBy(() -> task(query))
          .isInstanceOf(IllegalArgumentException.class)
          .hasMessageContaining("只能指定项目和状态");
    }
    assertThatThrownBy(() -> task("project = \"   \" AND status = 待办 AND assignee = currentUser()"))
        .isInstanceOf(IllegalArgumentException.class)
        .hasMessageContaining("项目名称");
  }

  @Test
  void customJiraStatusIsPreservedInRunAndRetrySnapshots() {
    for (String status : List.of("Open", "10206", "\"In Progress\"", "\"进行中\"")) {
      String query = "project = TEST AND status = " + status + " AND assignee = currentUser()";
      var task = task(query);
      var run = launches.reserveLatest(task.path("id").asText()).prepared();
      assertThat(run.payload().path("jira").path("jql").asText())
          .isEqualTo(query + " AND \"处理角色\" = \"Planner\"");
      assertThat(runs.prepareRetry(run.workflowId()).payload().path("jira").path("jql").asText())
          .isEqualTo(query + " AND \"处理角色\" = \"Planner\"");
    }
    assertThatThrownBy(() -> task("project = TEST AND status = '   ' AND assignee = currentUser()"))
        .isInstanceOf(IllegalArgumentException.class)
        .hasMessageContaining("Jira 状态");
  }

  @Test
  void multipleJiraStatusesAndRolesArePreservedInFrozenRetries() {
    for (String statuses :
        List.of("IN (\"Open\", \"重新打开\")", "IN (1, 4)", "IN (\"In Progress\", \"Closed\")")) {
      String query =
          "project = TEST AND status "
              + statuses
              + " AND assignee = currentUser() AND \"处理角色\" IN (\"Planner\", \"Reviewer\") AND issuetype = \"sub-bug\"";
      var definition = task(query);
      var run = launches.reserveLatest(definition.path("id").asText()).prepared();
      assertThat(run.payload().path("jira").path("jql").asText()).isEqualTo(query);
      assertThat(runs.prepareRetry(run.workflowId()).payload().path("jira").path("jql").asText())
          .isEqualTo(query);
    }
    for (String statuses :
        List.of("IN ()", "IN (1,)", "IN (1, \" \")", "IN (1,4) OR project = OTHER")) {
      assertThatThrownBy(
              () -> task("project = TEST AND status " + statuses + " AND assignee = currentUser()"))
          .isInstanceOf(IllegalArgumentException.class);
    }
    var definition =
        task("project = TEST AND status IN (待办, 10205, Closed) AND assignee = currentUser()");
    assertThat(
            launches
                .reserveLatest(definition.path("id").asText())
                .prepared()
                .payload()
                .path("jira")
                .path("jql")
                .asText())
        .contains("status IN (10205, Closed)");
  }

  @Test
  void jiraRolesAndOptionalIssueTypeAreFrozenInRuns() {
    String base = "project = TEST AND status = Open AND assignee = currentUser()";
    for (String role : List.of("= \"Reviewer\"", "IN (\"Planner\", \"Reviewer\")")) {
      for (String type :
          List.of(
              "",
              " AND issuetype = \"sub-bug\"",
              " AND issuetype = \"Acceptance-bug\"",
              " AND issuetype IN (\"6\", \"7\")")) {
        String query = base + " AND \"处理角色\" " + role + type;
        var definition = task(query);
        var run = launches.reserveLatest(definition.path("id").asText()).prepared();
        assertThat(run.payload().path("jira").path("jql").asText()).isEqualTo(query);
        assertThat(runs.prepareRetry(run.workflowId()).payload().path("jira").path("jql").asText())
            .isEqualTo(query);
      }
    }
    for (String suffix :
        List.of(
            " AND \"处理角色\" IN ()",
            " AND \"处理角色\" = \" \"",
            " AND \"处理角色\" IN (\"Planner\", \" \")",
            " AND issuetype = \" \"",
            " AND issuetype IN ()",
            " AND issuetype IN (\"6\", \" \")",
            " AND \"处理角色\" = \"Reviewer\" OR project = OTHER",
            " AND issuetype = \"sub-bug\" OR project = OTHER")) {
      assertThatThrownBy(() -> task(base + suffix)).isInstanceOf(IllegalArgumentException.class);
    }
  }

  @Test
  void jiraProjectEscapesArePreservedAndStatusIsCanonicalPending() {
    String project = "\"研发 \\\"A\\\"\\\\B\"";
    var task = task("project = " + project + " AND status = '待办' AND assignee = currentUser()");
    var run = launches.reserveLatest(task.path("id").asText()).prepared();
    assertThat(run.payload().path("jira").path("jql").asText())
        .isEqualTo(
            "project = "
                + project
                + " AND status = 10205 AND assignee = currentUser() AND \"处理角色\" = \"Planner\"");
  }

  @Test
  void jiraPendingStatusIdIsAcceptedAndCanonicalized() {
    for (String status : List.of("10205", "\"10205\"", "'10205'")) {
      var task = task("project = TEST AND status = " + status + " AND assignee = currentUser()");
      var run = launches.reserveLatest(task.path("id").asText()).prepared();
      assertThat(run.payload().path("jira").path("jql").asText())
          .isEqualTo(
              "project = TEST AND status = 10205 AND assignee = currentUser() AND \"处理角色\" = \"Planner\"");
    }
  }

  @Test
  void plannerConditionIsPreservedAndCannotInjectOtherClauses() {
    String query =
        "project = TEST AND status = 10205 AND assignee = currentUser() AND \"处理角色\" = \"Planner\"";
    var task = task(query);
    var run = launches.reserveLatest(task.path("id").asText()).prepared();
    assertThat(run.payload().path("jira").path("jql").asText()).isEqualTo(query);
    for (String suffix :
        List.of("\"Planner\" OR project = OTHER", "\"Planner\" AND priority = High")) {
      assertThatThrownBy(
              () ->
                  task(
                      "project = TEST AND status = 10205 AND assignee = currentUser() AND \"处理角色\" = "
                          + suffix))
          .isInstanceOf(IllegalArgumentException.class);
    }
  }

  @Test
  void resourceWaitCoalescesAndBatchConsumesTriggerOnlyOnce() {
    var task = task();
    String taskId = task.path("id").asText();
    var request =
        new TaskScheduleRequest(
            "批量 Jira", task.path("sopId").asText(), taskId, "interval", null, 5, true, GROUP);
    String id = (String) schedules.save(null, request).get("id");
    try {
      jdbc.update(
          "UPDATE codex_task_schedules SET next_at=? WHERE id=?",
          Instant.now().minusSeconds(1),
          id);
      var first =
          schedules.claimDispatches(ZonedDateTime.now(ZoneId.of("Asia/Shanghai")), 100).stream()
              .filter(d -> d.taskId().equals(taskId))
              .findFirst()
              .orElseThrow();
      var capacity =
          tools.jackson.databind.node.JsonNodeFactory.instance.objectNode().put("capacity", 0);
      when(groupGateway.post(eq("/jira-capacity"), any())).thenReturn(capacity);
      assertThat(service.deferScheduledForResources(taskId, first.token())).isTrue();
      assertThat(
              schedules.list("", GROUP).stream()
                  .filter(row -> id.equals(row.get("id")))
                  .findFirst()
                  .orElseThrow()
                  .get("waitingResources"))
          .isEqualTo(true);
      var second =
          schedules.claimDispatches(ZonedDateTime.now(ZoneId.of("Asia/Shanghai")), 100).stream()
              .filter(d -> d.taskId().equals(taskId))
              .findFirst()
              .orElseThrow();
      assertThat(schedules.claimDispatches(ZonedDateTime.now(ZoneId.of("Asia/Shanghai")), 100))
          .noneMatch(d -> d.taskId().equals(taskId));
      assertThatThrownBy(() -> launches.reserveJiraBatch(taskId, first.token(), 3))
          .isInstanceOf(ConflictFailure.class);
      capacity.put("capacity", 3);
      when(groupGateway.post(eq("/workflows"), any()))
          .thenAnswer(
              call -> {
                ObjectNode payload = call.getArgument(1);
                return tools.jackson.databind.node.JsonNodeFactory.instance
                    .objectNode()
                    .put("workflowId", payload.path("workflowId").asText())
                    .put("status", "queued");
              });
      var queuedRequest = service.runScheduled(taskId, second.token());
      assertThat(queuedRequest.path("requestId").asText()).isNotBlank();
      assertThat(runs.listRuns(taskId)).isEmpty();
      requests.validate(queuedRequest.path("requestId").asText(), taskId);
      jdbc.update(
          "UPDATE codex_task_schedules SET next_at=? WHERE id=?",
          Instant.now().minusSeconds(1),
          id);
      var later =
          schedules.claimDispatches(ZonedDateTime.now(ZoneId.of("Asia/Shanghai")), 100).stream()
              .filter(d -> d.taskId().equals(taskId))
              .findFirst()
              .orElseThrow();
      assertThat(service.runScheduled(taskId, later.token()).path("requestId").asText())
          .isEqualTo(queuedRequest.path("requestId").asText());
      verify(pool)
          .onEnqueued(new JiraRequestStore.Enqueued(queuedRequest.path("requestId").asText()));
      requests.collectionReady(queuedRequest.path("requestId").asText());
      jdbc.update(
          "UPDATE codex_task_schedules SET next_at=? WHERE id=?",
          Instant.now().minusSeconds(1),
          id);
      var afterCollection =
          schedules.claimDispatches(ZonedDateTime.now(ZoneId.of("Asia/Shanghai")), 100).stream()
              .filter(d -> d.taskId().equals(taskId))
              .findFirst()
              .orElseThrow();
      assertThat(service.runScheduled(taskId, afterCollection.token()).path("requestId").asText())
          .isNotEqualTo(queuedRequest.path("requestId").asText());
      assertThat(
              jdbc.queryForList(
                  "SELECT DISTINCT spec_snapshot_id FROM codex_jira_requests WHERE task_definition_id=?",
                  String.class,
                  taskId))
          .hasSize(1)
          .doesNotContainNull();

      assertThatThrownBy(() -> service.runScheduled(taskId, second.token()))
          .isInstanceOf(ConflictFailure.class);
    } finally {
      schedules.delete(id);
    }
  }

  @Test
  void windowReusesPendingBatchAfterCollectionAndExpiresEvenAfterReservation() {
    var task = task();
    String taskId = task.path("id").asText();
    var now = ZonedDateTime.now(ZoneId.of("Asia/Shanghai"));
    var format = java.time.format.DateTimeFormatter.ofPattern("HH:mm");
    var rule =
        new TaskScheduleRequest(
            "时段",
            task.path("sopId").asText(),
            taskId,
            "window",
            null,
            null,
            true,
            GROUP,
            now.minusHours(1).format(format),
            now.plusHours(1).format(format));
    String id = (String) schedules.save(null, rule).get("id");
    try {
      var first =
          schedules.claimDispatches(now.plusSeconds(1), Integer.MAX_VALUE).stream()
              .filter(d -> d.taskId().equals(taskId))
              .findFirst()
              .orElseThrow();
      String request =
          requests.enqueue(taskId, "schedule", first.token()).path("requestId").asText();
      requests.collectionReady(request);
      requests.reservation(request);
      var second =
          schedules.claimDispatches(now.plusSeconds(32), Integer.MAX_VALUE).stream()
              .filter(d -> d.taskId().equals(taskId))
              .findFirst()
              .orElseThrow();
      assertThat(requests.enqueue(taskId, "schedule", second.token()).path("requestId").asText())
          .isEqualTo(request);
      requests.validate(request, taskId);
      jdbc.update(
          "UPDATE codex_jira_requests SET window_ends_at=? WHERE id=?",
          Instant.now().minusSeconds(1),
          request);
      assertThatThrownBy(
              () ->
                  requests.prepare(
                      request,
                      taskId,
                      tools.jackson.databind.node.JsonNodeFactory.instance.objectNode()))
          .isInstanceOf(JiraRequestStore.WindowEnded.class);
      assertThat(runs.listRuns(taskId)).isEmpty();
      var third =
          schedules.claimDispatches(now.plusSeconds(63), Integer.MAX_VALUE).stream()
              .filter(d -> d.taskId().equals(taskId))
              .findFirst()
              .orElseThrow();
      assertThat(requests.enqueue(taskId, "schedule", third.token()).path("requestId").asText())
          .isNotEqualTo(request);
    } finally {
      schedules.delete(id);
    }
  }

  @Test
  void editingScheduleInvalidatesPendingResourceRequest() {
    var task = task();
    String taskId = task.path("id").asText();
    String sopId = task.path("sopId").asText();
    String id =
        (String)
            schedules
                .save(
                    null,
                    new TaskScheduleRequest(
                        "Jira", sopId, taskId, "interval", null, 5, true, GROUP))
                .get("id");
    try {
      jdbc.update(
          "UPDATE codex_task_schedules SET next_at=? WHERE id=?",
          Instant.now().minusSeconds(1),
          id);
      var dispatch =
          schedules.claimDispatches(ZonedDateTime.now(ZoneId.of("Asia/Shanghai")), 100).stream()
              .filter(d -> d.taskId().equals(taskId))
              .findFirst()
              .orElseThrow();
      schedules.deferResources(taskId, dispatch.token());
      schedules.save(
          id, new TaskScheduleRequest("Jira", sopId, taskId, "interval", null, 5, false, GROUP));
      assertThat(schedules.claimDispatches(ZonedDateTime.now(ZoneId.of("Asia/Shanghai")), 100))
          .noneMatch(d -> d.taskId().equals(taskId));
    } finally {
      schedules.delete(id);
    }
  }

  @Test
  void legacyScheduledRequestWaitingForCheckCanPrepareWithoutChangingSnapshot() {
    var task = task();
    String taskId = task.path("id").asText();
    String rule =
        (String)
            schedules
                .save(
                    null,
                    new TaskScheduleRequest(
                        "历史检查",
                        task.path("sopId").asText(),
                        taskId,
                        "interval",
                        null,
                        5,
                        true,
                        GROUP))
                .get("id");
    try {
      jdbc.update(
          "UPDATE codex_task_schedules SET check_enabled=TRUE,check_agent_id='busy-machine',next_at=? WHERE id=?",
          Instant.now().minusSeconds(1),
          rule);
      var dispatch =
          schedules.claimDispatches(ZonedDateTime.now(ZoneId.of("Asia/Shanghai")), 100).stream()
              .filter(d -> d.taskId().equals(taskId))
              .findFirst()
              .orElseThrow();
      String id = requests.enqueue(taskId, "schedule", dispatch.token()).path("requestId").asText();
      jdbc.update(
          "UPDATE codex_jira_requests SET state='waiting',check_state='pending',reason='检查执行机忙。' WHERE id=?",
          id);
      String snapshot =
          jdbc.queryForObject(
              "SELECT schedule_json FROM codex_jira_requests WHERE id=?", String.class, id);
      assertThat(snapshot).doesNotContain("window_");
      requests.validate(id, taskId);
      String reservation = requests.reservation(id);
      var binding =
          tools.jackson.databind.node.JsonNodeFactory.instance
              .objectNode()
              .put("reservationId", reservation)
              .put("issueKey", "TEST-1")
              .put("server", "http://jira.test")
              .put("accountId", "bot");
      var prepared = requests.prepare(id, taskId, binding);
      assertThat(prepared.prepared().payload().path("jiraReservation").path("issueKey").asText())
          .isEqualTo("TEST-1");
      assertThat(
              jdbc.queryForObject(
                  "SELECT schedule_json FROM codex_jira_requests WHERE id=?", String.class, id))
          .isEqualTo(snapshot);
      assertThat(runs.listRuns(taskId)).hasSize(1);
    } finally {
      schedules.delete(rule);
    }
  }

  @Test
  void poolFreezesBindingOnlyAfterCollectionAndReusesPreparedRun() {
    String taskId = task().path("id").asText();
    var directory = tools.jackson.databind.node.JsonNodeFactory.instance.objectNode();
    directory
        .putArray("agents")
        .addObject()
        .put("agentId", "debug-a")
        .put("groupId", GROUP)
        .put("debugMode", true)
        .put("enabled", true)
        .put("testStatus", "passed");
    when(groupGateway.get("/agents")).thenReturn(directory);
    var request = requests.enqueue(taskId, "web", null, "debug-a");
    assertThat(request.path("spec").path("debugExecutorId").asText()).isEqualTo("debug-a");
    assertThatThrownBy(() -> requests.enqueue(taskId, "web", null))
        .isInstanceOf(ConflictFailure.class)
        .hasMessageContaining("debug-a");
    String id = request.path("requestId").asText();
    assertThat(runs.listRuns(taskId)).isEmpty();
    assertThat(requests.enqueue(taskId, "web", null, "debug-a").path("requestId").asText())
        .isEqualTo(id);
    String reservation = requests.reservation(id);
    var binding =
        tools.jackson.databind.node.JsonNodeFactory.instance
            .objectNode()
            .put("reservationId", reservation)
            .put("issueKey", "TEST-1")
            .put("title", "修复订单列表筛选异常")
            .put("server", "http://jira.test")
            .put("accountId", "bot");
    var first = requests.prepare(id, taskId, binding);
    assertThat(first.prepared().payload().path("debugExecutorId").asText()).isEqualTo("debug-a");
    assertThat(requests.prepare(id, taskId, binding).prepared().workflowId())
        .isEqualTo(first.prepared().workflowId());
    assertThat(first.prepared().payload().path("jiraReservation")).isEqualTo(binding);
    var issue = requests.status(id).path("jiraIssue");
    assertThat(issue.path("issueKey").asText()).isEqualTo("TEST-1");
    assertThat(issue.path("title").asText()).isEqualTo("修复订单列表筛选异常");
    assertThat(issue.size()).isEqualTo(2);
    binding.put("title", "后续修改不影响本轮");
    assertThat(
            requests
                .prepare(id, taskId, binding)
                .prepared()
                .payload()
                .path("jiraReservation")
                .path("title")
                .asText())
        .isEqualTo("修复订单列表筛选异常");
    assertThat(runs.listRuns(taskId)).hasSize(1);
    assertThat(runs.prepareRetry(first.prepared().workflowId()).payload().path("jiraReservation"))
        .isEqualTo(first.prepared().payload().path("jiraReservation"));
  }
}
