package com.codexflow.configcenter.integration.dingtalk;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.codexflow.configcenter.domain.ConfigService;
import com.codexflow.configcenter.domain.ConflictFailure;
import com.codexflow.configcenter.domain.DingTalkTargetDirectory;
import com.codexflow.configcenter.domain.TaskLaunchStore;
import com.codexflow.configcenter.dto.DingTalkConfigSaveRequest;
import com.codexflow.configcenter.dto.SopSaveRequest;
import com.codexflow.configcenter.dto.SopStepRequest;
import com.codexflow.configcenter.dto.TaskDefinitionSaveRequest;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.node.ObjectNode;

/** 验证钉钉任务级并发锁、目标路由、消息幂等、事件游标和可靠发送状态。 */
@SpringBootTest
class DingTalkStoreIntegrationTest extends com.codexflow.configcenter.GroupedFixtureSupport {

  // 用例显式推进派发，隔离后台轮询对同一个网关模拟对象的并发调用。
  @org.springframework.test.context.bean.override.mockito.MockitoBean(name = "taskScheduler")
  org.springframework.scheduling.TaskScheduler taskScheduler;

  @org.springframework.test.context.bean.override.mockito.MockitoSpyBean
  com.codexflow.configcenter.application.JiraPoolService pool;

  private String lastTaskName;

  @Autowired com.codexflow.configcenter.domain.JiraRequestStore jiraRequests;

  @Test
  void jiraStartReplyUsesFrozenTitleAndIsNotDuplicated() {
    String client = "jira-title-" + UUID.randomUUID();
    String taskId = createTask(client);
    jdbc.update(
        "UPDATE codex_sop_sops SET dispatch_mode='group',jira_jql='project = TEST AND status = 10205 AND assignee = currentUser() AND \"处理角色\" = \"Planner\"',jira_account='bot' WHERE id=(SELECT sop_id FROM codex_sop_task_definitions WHERE id=?)",
        taskId);
    jdbc.update(
        "UPDATE codex_sop_sops SET jira_connection_id=? WHERE id=(SELECT sop_id FROM codex_sop_task_definitions WHERE id=?)",
        GROUP,
        taskId);
    org.mockito.Mockito.when(groupGateway.get("/jira-accounts/" + GROUP))
        .thenReturn(
            objectMapper
                .createObjectNode()
                .put("groupId", GROUP)
                .put("enabled", true)
                .put("testStatus", "passed")
                .put("executorAlias", "bot"));
    var start = message("jira-title-start-" + client);
    org.mockito.Mockito.doNothing().when(pool).onEnqueued(org.mockito.Mockito.any());
    new TransactionTemplate(transactions)
        .executeWithoutResult(
            tx -> {
              assertThat(store.queueJira(client, start)).isTrue();
              org.mockito.Mockito.verify(pool, org.mockito.Mockito.never())
                  .onEnqueued(org.mockito.Mockito.any());
            });
    String requestId =
        jdbc.queryForObject(
            "SELECT request_id FROM codex_jira_dingtalk_requests WHERE client_id=? AND message_id=?",
            String.class,
            client,
            start.messageId());
    org.mockito.Mockito.verify(pool)
        .onEnqueued(new com.codexflow.configcenter.domain.JiraRequestStore.Enqueued(requestId));
    var binding =
        objectMapper
            .createObjectNode()
            .put("reservationId", jiraRequests.reservation(requestId))
            .put("issueKey", "TEST-1")
            .put("title", "修复订单列表筛选异常")
            .put("server", "http://jira.internal")
            .put("accountId", "private-account");
    binding.putObject("people").put("assignee", "经办甲").putArray("developers").add("开发乙");
    var prepared = jiraRequests.prepare(requestId, taskId, binding).prepared();
    String workflow = prepared.workflowId();
    String sopName = prepared.payload().path("sopName").asText();
    assertThat(sopName).startsWith("钉钉SOP-");
    jdbc.update(
        "UPDATE codex_sop_sops SET name=? WHERE id=?",
        "改名-" + workflow,
        prepared.payload().path("sopId").asText());
    binding.put("title", "另一个标题");
    jiraRequests.dispatched(requestId, false);
    store.finishJiraRequests(client);
    store.finishJiraRequests(client);
    var rows =
        jdbc.queryForList(
            "SELECT payload_json FROM codex_sop_dingtalk_outbox WHERE workflow_id=? AND message_kind='monitor_reply'",
            workflow);
    assertThat(rows).hasSize(1);
    var payload = objectMapper.readTree(rows.get(0).get("payload_json").toString());
    assertThat(payload.path("text").asText())
        .isEqualTo(
            "**Jira：TEST-1 · 已领取并启动**\n\n工单标题：修复订单列表筛选异常\n\n任务："
                + lastTaskName
                + "\n\nSOP："
                + sopName
                + "\n\n开发人：开发乙\n\n经办人：经办甲\n\n工作流编号："
                + workflow)
        .doesNotContain("另一个标题", "jira.internal", "private-account");
    assertThat(payload.path("monitorUrl").asText()).endsWith("workflowId=" + workflow);
    assertThat(store.binding(workflow).orElseThrow().triggerSource()).isEqualTo("dingtalk");
    // 引用旧启动卡片时，客户端可能只给正文，没有平台消息编号。
    for (int i = 0; i < 205; i++)
      store.enqueueReply("jira-history-" + workflow + i, workflow, start, "后续消息" + i);
    jdbc.update("UPDATE codex_sop_dingtalk_outbox SET status='sent' WHERE workflow_id=?", workflow);
    var quote =
        new DingTalkModels.Message(
            "quote-" + workflow,
            start.conversationId(),
            "2",
            start.senderUserId(),
            "现在进展如何",
            true,
            false,
            null,
            null,
            List.of(),
            null,
            payload.path("text").asText());
    assertThat(store.conversation(client, quote))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(workflow);
    store.recordStepFailure(workflow, 1, "步骤执行失败。");
    store.recordProcess(workflow, null, 2, "因阻断结束。", true, true);
    store.recordProcess(workflow, null, 2, "因阻断结束。", true, true);
    var notices =
        jdbc.queryForList(
            "SELECT message_kind,conversation_id,payload_json FROM codex_sop_dingtalk_outbox WHERE workflow_id=? AND message_kind IN ('monitor_card','text') ORDER BY created_at",
            workflow);
    assertThat(notices).hasSize(2);
    assertThat(notices)
        .allSatisfy(
            row -> assertThat(row.get("conversation_id")).isEqualTo(start.conversationId()));
    assertThat(notices.get(0).get("payload_json").toString()).contains("步骤执行失败。");
    assertThat(notices.get(1).get("payload_json").toString()).contains("因阻断结束。");
    assertThat(store.binding(workflow).orElseThrow().status()).isEqualTo("terminal");
  }

  @Test
  void monitorStartKeepsQuotesAndEnqueuesGroupMentionOnlyAfterDelivery() {
    String client = "monitor-" + UUID.randomUUID();
    createTask(client);
    var start =
        new DingTalkModels.Message(
            "start-" + client,
            "monitor-group-" + client,
            "2",
            "asker",
            lastTaskName,
            true,
            false,
            null,
            "群",
            List.of(),
            "https://oapi.dingtalk.com/robot/sendBySession?test",
            null);
    String workflow = store.reserveStart(client, start).workflowId();
    String key = "reply:" + start.messageId();
    store.enqueueStartReply(key, workflow, start, "任务已启动");
    store.enqueueStartReply(key, workflow, start, "任务已启动");
    var outgoing =
        claimDueNow().stream()
            .filter(row -> workflow.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(outgoing.messageKind()).isEqualTo("monitor_reply");
    assertThat(outgoing.replyToMessageId()).isEqualTo(start.messageId());
    assertThat(outgoing.payload().path("text").asText()).startsWith("工作流编号：" + workflow);
    assertThat(outgoing.payload().path("monitorUrl").asText()).endsWith("workflowId=" + workflow);
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id=?",
                Integer.class,
                workflow))
        .isEqualTo(1);
    var quote =
        new DingTalkModels.Message(
            "quote",
            start.conversationId(),
            "2",
            "asker",
            "进度？",
            true,
            false,
            null,
            "群",
            List.of(),
            null,
            "任务通知\n" + outgoing.payload().path("text").asText() + "\n查看监控",
            List.of(),
            true);
    assertThat(store.conversation(client, quote)).isEmpty();
    store.markOutboxSent(outgoing.id(), "monitor-message-" + client);
    store.markOutboxSent(outgoing.id(), "monitor-message-" + client);
    assertThat(store.conversation(client, quote).orElseThrow().workflowId()).isEqualTo(workflow);
    assertThat(
            store
                .conversation(client, quote.withReference("monitor-message-" + client))
                .orElseThrow()
                .workflowId())
        .isEqualTo(workflow);
    var unrelated =
        new DingTalkModels.Message(
            "other",
            "other-group",
            "2",
            "asker",
            "进度？",
            true,
            false,
            null,
            "群",
            List.of(),
            null,
            quote.quotedText(),
            List.of(),
            true);
    assertThat(store.conversation(client, unrelated)).isEmpty();
    var mentions = claimDueNow().stream().filter(row -> workflow.equals(row.workflowId())).toList();
    assertThat(mentions).hasSize(1);
    assertThat(mentions.get(0).messageKind()).isEqualTo("reply");
    assertThat(mentions.get(0).payload().path("text").asText()).isEqualTo("@asker");
    assertThat(mentions.get(0).payload().path("atUserId").asText()).isEqualTo("asker");
    assertThat(mentions.get(0).payload().has("monitorUrl")).isFalse();
  }

  @Test
  void failureMonitorCardRetainsExistingAttentionAndCursorDeduplication() {
    String client = "failure-monitor-" + UUID.randomUUID();
    createTask(client);
    var start =
        new DingTalkModels.Message(
            "start-" + client,
            "failure-group-" + client,
            "2",
            "asker",
            lastTaskName,
            true,
            false,
            null,
            "群",
            List.of(),
            "https://oapi.dingtalk.com/robot/sendBySession?test",
            null);
    String workflow = store.reserveStart(client, start).workflowId();
    store.recordStepFailure(workflow, 1, "第2步「Bug-ReviewAgent」：执行失败，请查看监控页。");
    store.recordStepFailure(workflow, 1, "重复失败");
    var card =
        claimDueNow().stream()
            .filter(row -> workflow.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(card.messageKind()).isEqualTo("monitor_card");
    assertThat(card.payload().path("text").asText()).contains(workflow, "Bug-ReviewAgent");
    assertThat(card.payload().path("monitorUrl").asText()).endsWith("workflowId=" + workflow);
    assertThat(store.binding(workflow).orElseThrow().eventCursor()).isEqualTo(1);
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id=?",
                Integer.class,
                workflow))
        .isEqualTo(2);
    store.markOutboxSent(card.id(), "failed-message");
    var mention =
        claimDueNow().stream()
            .filter(row -> workflow.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(mention.messageKind()).isEqualTo("reply");
    assertThat(mention.payload().path("atUserId").asText()).isEqualTo("asker");
  }

  @Test
  void scheduledMonitorStartUsesFrozenTargetAndSingleChatHasNoExtraMention() {
    String client = "schedule-monitor-" + UUID.randomUUID();
    String task = createTask(client);
    var run = taskLaunches.reserveLatest(task).prepared().workflowId();
    store.reserveProactive(client, task, run, "schedule");
    store.enqueueScheduledStart(run, "工作流编号：" + run + "\n定时任务已启动。");
    store.enqueueScheduledStart(run, "重复");
    var card =
        claimDueNow().stream()
            .filter(row -> run.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(card.messageKind()).isEqualTo("monitor_card");
    assertThat(card.targetExternalId()).isEqualTo("chat-1");
    assertThat(card.replyToMessageId()).isNull();
    assertThat(card.payload().path("text").asText()).contains(run, "定时任务已启动");
    store.markOutboxSent(card.id(), "scheduled-message");
    assertThat(claimDueNow()).noneMatch(row -> run.equals(row.workflowId()));

    var privateMessage =
        new DingTalkModels.Message(
            "private-" + client,
            "private-chat",
            "1",
            "asker",
            "任务",
            false,
            false,
            null,
            null,
            List.of(),
            "https://oapi.dingtalk.com/robot/sendBySession?test",
            null);
    store.enqueueStartReply("private-reply-" + client, run, privateMessage, "任务已启动");
    var reply =
        claimDueNow().stream()
            .filter(row -> run.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(reply.targetType()).isEqualTo("PERSON");
    assertThat(reply.targetExternalId()).isEqualTo("asker");
    store.markOutboxSent(reply.id(), "private-message");
    assertThat(claimDueNow()).noneMatch(row -> run.equals(row.workflowId()));
    store.enqueueStartReply("failed-private-" + client, run, privateMessage, "任务已启动");
    var failed =
        claimDueNow().stream()
            .filter(row -> run.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    store.markOutboxFailed(failed.id(), new IllegalStateException("会话已过期"));
    assertThat(
            jdbc.queryForObject(
                "select status from codex_sop_dingtalk_outbox where id=?",
                String.class,
                failed.id()))
        .isEqualTo("abandoned");
    assertThat(claimDueNow()).noneMatch(row -> run.equals(row.workflowId()));
  }

  @BeforeEach
  void isolateOutboxBatch() {
    // 测试使用共享 H2 上下文，前例遗留发送队列不能占用本例的领取批次。
    jdbc.update(
        "UPDATE codex_sop_dingtalk_outbox SET status='sent' WHERE status IN ('pending','failed','sending')");
  }

  @Test
  void documentSummaryIsAtomicDeduplicatedAndUnknownDeliveryDoesNotRetry() {
    String client = "documents-" + UUID.randomUUID();
    createTask(client);
    String workflow = store.reserveStart(client, message("documents-start")).workflowId();
    var snapshot =
        objectMapper
            .createObjectNode()
            .put("name", "任务")
            .put("status", "completed")
            .put("advanceMode", "automatic");
    snapshot
        .putArray("documents")
        .addObject()
        .put("name", "方案.md")
        .put("id", "doc")
        .put("available", true);
    new TransactionTemplate(transactions)
        .executeWithoutResult(
            transaction -> {
              store.recordDocumentSummary(workflow, 1, "回滚", snapshot, "https://monitor.example");
              transaction.setRollbackOnly();
            });
    assertThat(store.binding(workflow).orElseThrow().eventCursor()).isZero();
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id=?",
                Integer.class,
                workflow))
        .isZero();
    store.recordDocumentSummary(workflow, 1, "完成", snapshot, "https://monitor.example");
    store.recordDocumentSummary(workflow, 1, "重复", snapshot, "https://monitor.example");
    store.recordDocumentSummary(workflow, 2, "另一终态事件", snapshot, "https://monitor.example");
    var ids =
        jdbc.queryForList(
            "select id from codex_sop_dingtalk_outbox where workflow_id=? and message_kind='document_summary_card'",
            String.class,
            workflow);
    assertThat(ids).hasSize(1);
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id=? and message_kind='text'",
                Integer.class,
                workflow))
        .isZero();
    assertThat(store.binding(workflow).orElseThrow().eventCursor()).isEqualTo(2);
    assertThat(store.binding(workflow).orElseThrow().status()).isEqualTo("terminal");
    String id = ids.get(0);
    store.markOutboxFailed(id, new DingTalkDocumentSummaryCard.NotSentFailure(true));
    assertThat(
            jdbc.queryForObject(
                "select status from codex_sop_dingtalk_outbox where id=?", String.class, id))
        .isEqualTo("failed");
    store.markOutboxFailed(id, new IllegalStateException("network unknown"));
    assertThat(
            jdbc.queryForObject(
                "select status from codex_sop_dingtalk_outbox where id=?", String.class, id))
        .isEqualTo("abandoned");
    assertThat(
            jdbc.queryForObject(
                "select last_error from codex_sop_dingtalk_outbox where id=?", String.class, id))
        .contains("结果未确认")
        .doesNotContain("network");
    jdbc.update("update codex_sop_dingtalk_outbox set status='sending' where id=?", id);
    store.initialize(client);
    assertThat(
            jdbc.queryForObject(
                "select status from codex_sop_dingtalk_outbox where id=?", String.class, id))
        .isEqualTo("abandoned");
  }

  @Test
  void newAnswersFreezeQuestionAndMentionInsideCardWithoutSeparateReminder() {
    String client = "inside-" + UUID.randomUUID();
    createTask(client);
    String workflow = store.reserveStart(client, message("inside-start")).workflowId();
    var snapshot = objectMapper.createObjectNode();
    snapshot.putObject("pendingAdvance").put("gateId", "inside-gate").put("state", "held");
    for (int i = 0; i < 3; i++) {
      var question =
          new DingTalkModels.Message(
              "inside-question-" + i,
              "question-group",
              i == 2 ? "1" : "2",
              "asker-" + i,
              "问".repeat(501),
              true,
              false,
              null,
              "群",
              List.of(),
              null,
              null,
              List.of(),
              false,
              "夜雨");
      var inbound = store.registerInbound(client, store.binding(workflow).orElseThrow(), question);
      store.recordInputGate(question.messageId(), "inside-gate");
      if (i == 1) store.saveMessageImages(question.messageId(), List.of("image-id"), false);
      store.completeReply(workflow, inbound.workflowMessageId(), i + 1, "答案", null, snapshot);
      String key = "assistant:" + inbound.workflowMessageId();
      var payload =
          objectMapper.readTree(
              jdbc.queryForObject(
                  "select payload_json from codex_sop_dingtalk_outbox where dedup_key=?",
                  String.class,
                  key));
      assertThat(payload.path("atUserId").asText()).isEqualTo("asker-" + i);
      assertThat(payload.path("atDisplayName").asText()).isEqualTo("夜雨");
      assertThat(payload.path("question").asText())
          .isEqualTo("问".repeat(500) + "\n（问题较长，已截断，请查看原消息）");
      assertThat(payload.path("questionHasImages").asBoolean()).isEqualTo(i == 1);
      assertThat(payload.path("mentionGroup").asBoolean()).isEqualTo(i != 2);
      assertThat(payload.path("cardMention").asBoolean()).isTrue();
      assertThat(payload.has("answerMention")).isFalse();
      String card =
          jdbc.queryForObject(
              "select id from codex_sop_dingtalk_outbox where dedup_key=?", String.class, key);
      store.markOutboxSent(card, "carrier");
      store.markOutboxSent(card, "carrier");
      assertThat(
              jdbc.queryForObject(
                  "select count(*) from codex_sop_dingtalk_outbox where dedup_key=?",
                  Integer.class,
                  key + ":mention"))
          .isZero();
    }
  }

  @Test
  void resultCardUsesAcceptedContextNotLastClickAndKeepsOriginalConversation() {
    String client = "action-" + UUID.randomUUID();
    createTask(client);
    String workflow = store.reserveStart(client, message("action-start")).workflowId();
    String first = store.registerActionContext(workflow, "old-gate", "advance_retry", "first");
    assertThat(store.registerActionContext(workflow, "old-gate", "advance_retry", "first"))
        .isEqualTo(first);
    String second = store.registerActionContext(workflow, "old-gate", "advance_retry", "second");
    assertThat(second).isNotEqualTo(first);
    var snapshot = objectMapper.createObjectNode();
    snapshot
        .putObject("pendingAdvance")
        .put("gateId", "new-gate")
        .put("state", "held")
        .put("kind", "blocked")
        .put("notificationContextId", first);
    store.recordWaitingCard(workflow, 1, snapshot, true);
    store.recordWaitingCard(workflow, 1, snapshot, true);
    var rows =
        jdbc.queryForList(
            "select payload_json from codex_sop_dingtalk_outbox where workflow_id=? and message_kind='waiting_card'",
            String.class,
            workflow);
    assertThat(rows).hasSize(1);
    var payload = objectMapper.readTree(rows.get(0));
    assertThat(payload.path("atUserId").asText()).isEqualTo("first");
    assertThat(payload.path("resultAction").asText()).isEqualTo("advance_retry");
    assertThat(payload.path("cardMention").asBoolean()).isTrue();
    assertThat(
            jdbc.queryForObject(
                "select conversation_id from codex_sop_dingtalk_outbox where workflow_id=? and message_kind='waiting_card'",
                String.class,
                workflow))
        .isEqualTo(store.binding(workflow).orElseThrow().conversationId());
  }

  @Test
  void legacyAnswerMentionSurvivesRecoveryWithoutDuplicates() {
    String client = "answer-mention-" + UUID.randomUUID();
    createTask(client);
    String workflow = store.reserveStart(client, message("mention-start")).workflowId();
    var snapshot = objectMapper.createObjectNode();
    snapshot.putObject("pendingAdvance").put("gateId", "mention-gate").put("state", "held");
    var binding = store.binding(workflow).orElseThrow();
    for (int i = 0; i < 4; i++) {
      String user = "asker-" + i;
      String webhook = i == 3 ? null : "https://oapi.dingtalk.com/robot/sendBySession?test=" + i;
      var question =
          new DingTalkModels.Message(
              "mention-question-" + i,
              "mention-group",
              i == 2 ? "1" : "2",
              user,
              "问题",
              true,
              false,
              null,
              null,
              List.of(),
              webhook,
              null);
      var inbound = store.registerInbound(client, binding, question);
      store.recordInputGate(question.messageId(), "mention-gate");
      store.completeReply(workflow, inbound.workflowMessageId(), i + 1, "回答", null, snapshot);
      String key = "assistant:" + inbound.workflowMessageId();
      String card =
          jdbc.queryForObject(
              "select id from codex_sop_dingtalk_outbox where dedup_key = ?", String.class, key);
      // 升级前已入队的数据仍按原语义补齐独立提醒。
      var legacyPayload =
          (tools.jackson.databind.node.ObjectNode)
              objectMapper.readTree(
                  jdbc.queryForObject(
                      "select payload_json from codex_sop_dingtalk_outbox where id=?",
                      String.class,
                      card));
      legacyPayload.remove("cardMention");
      if (i < 2) legacyPayload.put("answerMention", true).put("sessionWebhook", webhook);
      jdbc.update(
          "update codex_sop_dingtalk_outbox set payload_json=? where id=?",
          legacyPayload.toString(),
          card);
      assertThat(
              jdbc.queryForObject(
                  "select count(*) from codex_sop_dingtalk_outbox where dedup_key = ?",
                  Integer.class,
                  key + ":mention"))
          .isZero();
      store.markOutboxFailed(card, new IllegalStateException("暂时失败"));
      assertThat(
              jdbc.queryForObject(
                  "select count(*) from codex_sop_dingtalk_outbox where dedup_key = ?",
                  Integer.class,
                  key + ":mention"))
          .isZero();
      // 模拟已收到投递回执后重启；补记发送成功时入队，重复恢复不重复入队。
      store.markAdvanceDelivered(card, "carrier-" + i, java.time.Instant.now());
      if (i == 0) {
        new TransactionTemplate(transactions)
            .executeWithoutResult(
                tx -> {
                  store.markOutboxSent(card, "carrier-0");
                  tx.setRollbackOnly();
                });
        assertThat(
                jdbc.queryForObject(
                    "select count(*) from codex_sop_dingtalk_outbox where dedup_key = ?",
                    Integer.class,
                    key + ":mention"))
            .isZero();
        assertThat(
                jdbc.queryForObject(
                    "select status from codex_sop_dingtalk_outbox where id = ?",
                    String.class,
                    card))
            .isEqualTo("failed");
      }
      store.markOutboxSent(card, "carrier-" + i);
      store.markOutboxSent(card, "carrier-" + i);
      var reminders =
          jdbc.queryForList(
              "select payload_json from codex_sop_dingtalk_outbox where dedup_key = ?",
              String.class,
              key + ":mention");
      if (i >= 2) {
        assertThat(reminders).isEmpty();
        continue;
      }
      assertThat(reminders).hasSize(1);
      var payload = objectMapper.readTree(reminders.get(0));
      assertThat(payload.path("text").asText()).isEqualTo("@" + user);
      assertThat(payload.path("atUserId").asText()).isEqualTo(user);
      assertThat(payload.path("sessionWebhook").asText()).isEqualTo(webhook);
      String reminder =
          jdbc.queryForObject(
              "select id from codex_sop_dingtalk_outbox where dedup_key = ?",
              String.class,
              key + ":mention");
      store.markOutboxFailed(reminder, new IllegalStateException("暂时失败"));
      assertThat(
              jdbc.queryForObject(
                  "select status from codex_sop_dingtalk_outbox where id = ?",
                  String.class,
                  reminder))
          .isEqualTo("failed");
      jdbc.update("update codex_sop_dingtalk_outbox set attempt_count = 3 where id = ?", reminder);
      store.markOutboxFailed(reminder, new IllegalStateException("会话已过期"));
      assertThat(
              jdbc.queryForObject(
                  "select status from codex_sop_dingtalk_outbox where id = ?",
                  String.class,
                  reminder))
          .isEqualTo("abandoned");
      assertThat(
              jdbc.queryForObject(
                  "select status from codex_sop_dingtalk_outbox where id = ?", String.class, card))
          .isEqualTo("sent");
    }
    store.refreshWaitingCards(workflow, objectMapper.createObjectNode());
    var updates =
        jdbc.queryForList(
            "select id from codex_sop_dingtalk_outbox where workflow_id = ? and message_kind = 'waiting_card_update'",
            String.class,
            workflow);
    for (String update : updates) store.markOutboxSent(update, null);
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id = ? and message_kind = 'reply'",
                Integer.class,
                workflow))
        .isEqualTo(2);
  }

  @Test
  void quotedProgressSurvivesHistoryLimitAndDuplicateDeliveryWithoutMergingDifferentGates() {
    String client = "quote-history-" + UUID.randomUUID();
    createTask(client);
    String workflow = store.reserveStart(client, message("quote-history-start")).workflowId();
    assertThat(
            jdbc.queryForObject(
                "SELECT trigger_source FROM codex_sop_task_runs WHERE workflow_id = ?",
                String.class,
                workflow))
        .isEqualTo("dingtalk");
    var original =
        new DingTalkModels.Message(
            "source", "quote-history-group", "2", "bob", "问题", true, false, null);
    String notice = "步骤「PA-20260902-145323-验收角色」：已完成";
    store.enqueueReply("quote-history-one", workflow, original, notice);
    store.enqueueReply("quote-history-two", workflow, original, notice);
    for (int i = 0; i < 205; i++)
      store.enqueueReply("quote-history-noise-" + i, workflow, original, "其他进度" + i);
    jdbc.update(
        "update codex_sop_dingtalk_outbox set status = 'sent' where workflow_id = ?", workflow);
    var reply =
        new DingTalkModels.Message(
            "reply",
            "quote-history-group",
            "2",
            "bob",
            "为什么",
            true,
            false,
            "unmatched-native-id",
            null,
            List.of(),
            null,
            "工作流编号：" + workflow + "\r\n" + notice);
    assertThat(store.conversation(client, reply))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(workflow);
    assertThat(store.conversation("another-client", reply)).isEmpty();
    var forged =
        new DingTalkModels.Message(
            "forged",
            "quote-history-group",
            "2",
            "bob",
            "问题",
            true,
            false,
            "unknown",
            null,
            List.of(),
            null,
            "工作流编号：" + workflow + "\n没有发送过的正文");
    assertThat(store.conversation(client, forged)).isEmpty();
    jdbc.update(
        "update codex_sop_dingtalk_outbox set advance_gate_id = 'old-gate', delivered_at = CURRENT_TIMESTAMP where dedup_key = 'quote-history-one'");
    jdbc.update(
        "update codex_sop_dingtalk_outbox set advance_gate_id = 'new-gate', delivered_at = CURRENT_TIMESTAMP where dedup_key = 'quote-history-two'");
    assertThat(store.conversation(client, reply)).isEmpty();
    assertThat(store.quotedAdvance(reply)).isNull();
  }

  @Test
  void waitingCompletionDeduplicatesByGateAndHeldReusesExistingCard() {
    String client = "merge-cards-" + UUID.randomUUID();
    createTask(client);
    String workflow = store.reserveStart(client, message("start-merge-cards")).workflowId();
    var snapshot = objectMapper.createObjectNode();
    var gate =
        snapshot
            .putObject("pendingAdvance")
            .put("gateId", "one")
            .put("state", "held")
            .put("completedNodeId", "first")
            .put("nextNodeId", "second");
    String result = "完整结果".repeat(1000);
    var nodes = snapshot.putArray("nodes");
    nodes.addObject().put("id", "first").put("displayName", "同名角色").put("response", result);
    nodes.addObject().put("id", "second").put("displayName", "同名角色");
    store.recordWaitingCard(workflow, 1, snapshot, true);
    store.recordWaitingCard(workflow, 2, snapshot, true);
    store.recordWaitingCard(workflow, 3, snapshot, false);
    var rows =
        jdbc.queryForList(
            "select payload_json from codex_sop_dingtalk_outbox where workflow_id = ? and message_kind = 'waiting_card'",
            String.class,
            workflow);
    assertThat(rows).hasSize(1);
    var payload = objectMapper.readTree(rows.get(0));
    assertThat(payload.path("text").asText()).contains(result);
    assertThat(payload.path("steps").asText()).contains("第1步「同名角色」", "第2步「同名角色」");
    assertThat(payload.path("retainResult").asBoolean()).isTrue();
    String id =
        jdbc.queryForObject(
            "select id from codex_sop_dingtalk_outbox where workflow_id = ? and message_kind = 'waiting_card'",
            String.class,
            workflow);
    store.markAdvanceDelivered(id, "carrier", java.time.Instant.now());
    store.markOutboxSent(id, "carrier");
    store.recordWaitingCard(workflow, 4, snapshot, false);
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id = ? and message_kind = 'waiting_card'",
                Integer.class,
                workflow))
        .isEqualTo(1);
    gate.put("gateId", "two");
    store.recordWaitingCard(workflow, 5, snapshot, false);
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id = ? and message_kind = 'waiting_card'",
                Integer.class,
                workflow))
        .isEqualTo(2);
    assertThat(store.binding(workflow).orElseThrow().eventCursor()).isEqualTo(5);
  }

  @Test
  void waitingCardsKeepMultipleAnswersAndQueueIndependentInvalidation() {
    String client = "cards-" + UUID.randomUUID();
    createTask(client);
    String workflow = store.reserveStart(client, message("start-cards")).workflowId();
    var snapshot = objectMapper.createObjectNode().put("name", "测试任务");
    snapshot.putObject("pendingAdvance").put("gateId", "gate-one").put("state", "held");
    store.recordWaitingCard(workflow, 1, snapshot, true);
    store.recordWaitingCard(workflow, 1, snapshot, true);
    var binding = store.binding(workflow).orElseThrow();
    for (int i = 0; i < 2; i++) {
      var question =
          new DingTalkModels.Message(
              "question-cards-" + i, "other-cards", "2", "asker", "问题", true, false, null);
      var inbound = store.registerInbound(client, binding, question);
      store.recordInputGate(question.messageId(), "gate-one");
      store.completeReply(workflow, inbound.workflowMessageId(), i + 2, "回答" + i, null, snapshot);
    }
    var ids =
        jdbc.queryForList(
            "select id from codex_sop_dingtalk_outbox where workflow_id = ? and message_kind = 'waiting_card'",
            String.class,
            workflow);
    assertThat(ids).hasSize(3);
    var late =
        new DingTalkModels.Message(
            "late-cards", "other-cards", "2", "asker", "旧问题", true, false, null);
    var lateInbound = store.registerInbound(client, binding, late);
    store.recordInputGate(late.messageId(), "gate-one");
    store.recordInputGate(late.messageId(), "gate-two");
    var nextSnapshot = snapshot.deepCopy();
    ((ObjectNode) nextSnapshot.path("pendingAdvance")).put("gateId", "gate-two");
    store.completeReply(
        workflow, lateInbound.workflowMessageId(), 4, "旧问题的迟到回答", null, nextSnapshot);
    assertThat(
            jdbc.queryForObject(
                "select message_kind from codex_sop_dingtalk_outbox where dedup_key = ?",
                String.class,
                "assistant:" + lateInbound.workflowMessageId()))
        .isEqualTo("reply");
    // 未投递的卡片不创建更新，避免邀请过期后更新不存在的远端实例。
    store.refreshWaitingCards(workflow, objectMapper.createObjectNode());
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id = ? and message_kind = 'waiting_card_update'",
                Integer.class,
                workflow))
        .isZero();
    for (String id : ids) {
      store.markAdvanceDelivered(id, "carrier-" + id, java.time.Instant.now());
      store.markOutboxSent(id, "carrier-" + id);
    }
    String answerId =
        jdbc.queryForObject(
            "select id from codex_sop_dingtalk_outbox where workflow_id = ? and conversation_id = 'other-cards' order by created_at limit 1",
            String.class,
            workflow);
    var quote =
        new DingTalkModels.Message(
            "quote", "other-cards", "2", "asker", "继续", true, false, "wait-" + answerId);
    assertThat(store.quotedAdvance(quote)).isEqualTo("gate-one");
    var nativeQuote =
        new DingTalkModels.Message(
            "native-quote", "other-cards", "2", "asker", "问题", true, false, "carrier-" + answerId);
    assertThat(store.conversation(client, nativeQuote))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(workflow);
    assertThat(store.quotedAdvance(nativeQuote)).isEqualTo("gate-one");
    var twoIds =
        new DingTalkModels.Message(
            "native-two",
            "other-cards",
            "2",
            "asker",
            "问题",
            true,
            false,
            "unknown-top-level",
            null,
            List.of(),
            null,
            "",
            List.of("carrier-" + answerId));
    assertThat(store.conversation(client, twoIds))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(workflow);
    assertThat(store.quotedAdvance(twoIds)).isEqualTo("gate-one");
    String secondAnswerId =
        jdbc.queryForObject(
            "select id from codex_sop_dingtalk_outbox where workflow_id = ? and conversation_id = 'other-cards' and message_kind = 'waiting_card' and id <> ?",
            String.class,
            workflow,
            answerId);
    var conflictingIds =
        new DingTalkModels.Message(
            "native-conflict",
            "other-cards",
            "2",
            "asker",
            "问题",
            true,
            false,
            "carrier-" + answerId,
            null,
            List.of(),
            null,
            "",
            List.of("carrier-" + secondAnswerId));
    assertThatThrownBy(() -> store.conversation(client, conflictingIds))
        .isInstanceOf(IllegalArgumentException.class)
        .hasMessageContaining("引用对应多条任务消息");
    var wrongGroup =
        new DingTalkModels.Message(
            "wrong-quote",
            "unrelated-group",
            "2",
            "asker",
            "问题",
            true,
            false,
            "carrier-" + answerId);
    assertThat(store.conversation(client, wrongGroup)).isEmpty();
    assertThat(store.conversation(client, quote))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(workflow);
    var action =
        new DingTalkModels.CardAction(
            "wait-" + answerId, "other-cards", "asker", "advance_confirm", java.util.Map.of());
    assertThat(store.ownsWaitingCard(action, workflow, "gate-one")).isTrue();
    assertThat(store.ownsWaitingCard(action, workflow, "gate-two")).isFalse();
    var rawQuote =
        objectMapper
            .createObjectNode()
            .put("msgId", "card-question")
            .put("conversationId", "other-cards")
            .put("conversationType", "2")
            .put("senderStaffId", "asker");
    var cardContent =
        rawQuote
            .putObject("text")
            .put("content", "这是为什么")
            .putObject("repliedMsg")
            .put("msgId", "unmatched-platform-id")
            .putObject("content")
            .putArray("cardContent");
    cardContent.addObject().put("value", "任务名称");
    var children = cardContent.addObject().putArray("children");
    children.addObject().put("value", "工作流编号：" + workflow);
    var parser = new OfficialDingTalkTransport(new DingTalkProperties(), objectMapper);
    var cardQuote = parser.toMessage(rawQuote.toString());
    assertThat(store.conversation(client, cardQuote))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(workflow);
    assertThat(store.quotedAdvance(cardQuote)).isNull();
    assertThat(store.conversation("other-client", cardQuote)).isEmpty();
    rawQuote.put("conversationId", "wrong-group");
    assertThat(store.conversation(client, parser.toMessage(rawQuote.toString()))).isEmpty();
    rawQuote.put("conversationId", "other-cards");
    children.addObject().put("value", "工作流编号：00000000-0000-4000-8000-000000000001");
    assertThatThrownBy(() -> store.conversation(client, parser.toMessage(rawQuote.toString())))
        .isInstanceOf(IllegalArgumentException.class)
        .hasMessageContaining("多个工作流编号");
    var withoutConversation =
        new DingTalkModels.CardAction(
            "wait-" + answerId, null, "asker", "advance_confirm", java.util.Map.of());
    assertThat(store.ownsWaitingCard(withoutConversation, workflow, "gate-one")).isTrue();
    assertThat(store.ownsWaitingCard(withoutConversation, workflow, "gate-two")).isFalse();
    assertThat(store.ownsWaitingCard(withoutConversation, "other-workflow", "gate-one")).isFalse();
    assertThat(
            store.ownsWaitingCard(
                new DingTalkModels.CardAction(
                    "wait-" + answerId,
                    "wrong-group",
                    "asker",
                    "advance_confirm",
                    java.util.Map.of()),
                workflow,
                "gate-one"))
        .isFalse();
    assertThat(
            store.ownsWaitingCard(
                new DingTalkModels.CardAction(
                    "wait-" + answerId, null, null, "advance_confirm", java.util.Map.of()),
                workflow,
                "gate-one"))
        .isFalse();
    jdbc.update("update codex_sop_dingtalk_outbox set delivered_at = null where id = ?", answerId);
    assertThat(store.ownsWaitingCard(withoutConversation, workflow, "gate-one")).isFalse();
    store.markAdvanceDelivered(answerId, "carrier-" + answerId, java.time.Instant.now());
    jdbc.update(
        "update codex_sop_dingtalk_outbox set target_type = 'PERSON', target_external_id = 'asker' where id = ?",
        answerId);
    assertThat(store.ownsWaitingCard(withoutConversation, workflow, "gate-one")).isTrue();
    assertThat(
            store.ownsWaitingCard(
                new DingTalkModels.CardAction(
                    "wait-" + answerId, null, "other-user", "advance_confirm", java.util.Map.of()),
                workflow,
                "gate-one"))
        .isFalse();
    jdbc.update(
        "update codex_sop_dingtalk_outbox set target_type = 'GROUP', target_external_id = 'other-cards' where id = ?",
        answerId);
    store.refreshWaitingCards(workflow, objectMapper.createObjectNode());
    store.refreshWaitingCards(workflow, objectMapper.createObjectNode());
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id = ? and message_kind = 'waiting_card_update'",
                Integer.class,
                workflow))
        .isEqualTo(3);
    assertThat(store.binding(workflow).orElseThrow().progressCardInstanceId()).isNull();
    // 关闭更新在投递前可能过时：保存实际展示状态，并允许后续真正关闭时重用更新记录。
    String source = ids.get(0);
    String update =
        jdbc.queryForObject(
            "select id from codex_sop_dingtalk_outbox where dedup_key = ?",
            String.class,
            "waiting-update:" + source + ":closed");
    store.markWaitingCardRefreshed("wait-" + source, "held");
    store.markOutboxSent(update, "wait-" + source);
    store.refreshWaitingCards(workflow, objectMapper.createObjectNode());
    assertThat(
            jdbc.queryForObject(
                "select status from codex_sop_dingtalk_outbox where id = ?", String.class, update))
        .isEqualTo("pending");
  }

  private final java.util.Map<String, String> namesByConversation = new java.util.HashMap<>();

  @Autowired DingTalkStore store;
  @Autowired ConfigService config;
  @Autowired JdbcTemplate jdbc;
  @Autowired ObjectMapper objectMapper;
  @Autowired DingTalkBotAdminService adminService;
  @Autowired DingTalkTargetDirectory targets;
  @Autowired TaskLaunchStore taskLaunches;
  @Autowired PlatformTransactionManager transactions;
  @Autowired jakarta.persistence.EntityManager entityManager;

  @Test
  void advanceQuoteAndDeliveryTimeSurviveRetry() {
    String client = "advance-" + UUID.randomUUID();
    createTask(client);
    var start = message("advance-start");
    String workflow =
        store
            .reserveStart(
                client,
                new DingTalkModels.Message(
                    start.messageId(),
                    start.conversationId(),
                    "2",
                    "user-1",
                    start.content(),
                    true,
                    false,
                    null,
                    "群",
                    java.util.List.of(),
                    "https://oapi.dingtalk.com/robot/sendBySession?session=test"))
            .workflowId();
    store.recordAdvance(workflow, 1, "11111111111111111111111111111111", "第1步完成，请确认继续");
    var item =
        claimDueNow().stream()
            .filter(row -> workflow.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(item.payload().path("gateId").asText())
        .isEqualTo("11111111111111111111111111111111");
    assertThat(item.messageKind()).isEqualTo("reply");
    assertThat(item.payload().path("atUserId").asText()).isEqualTo("user-1");
    assertThat(item.payload().path("sessionWebhook").asText()).endsWith("session=test");
    var sentAt = java.time.Instant.now().truncatedTo(java.time.temporal.ChronoUnit.MICROS);
    store.markAdvanceDelivered(item.id(), "sent-advance", sentAt);
    store.markOutboxFailed(item.id(), new IllegalStateException("回执失败"));
    var callback =
        objectMapper
            .createObjectNode()
            .put("msgId", "reply-before-receipt")
            .put("conversationId", "chat-1");
    callback
        .putObject("text")
        .put("content", "确认继续")
        .putObject("repliedMsg")
        .put("content", item.payload().path("text").asText());
    var quotedBeforeReceipt =
        new OfficialDingTalkTransport(new DingTalkProperties(), objectMapper)
            .toMessage(callback.toString());
    assertThat(store.quotedAdvance(quotedBeforeReceipt))
        .isEqualTo("11111111111111111111111111111111");
    jdbc.update(
        "update codex_sop_dingtalk_outbox set next_attempt_at = ? where id = ?",
        java.time.Instant.now().minusSeconds(5),
        item.id());
    var retry =
        claimDueNow().stream().filter(row -> row.id().equals(item.id())).findFirst().orElseThrow();
    assertThat(java.time.Instant.parse(retry.payload().path("deliveredAt").asText()))
        .isEqualTo(sentAt.truncatedTo(java.time.temporal.ChronoUnit.MICROS));
    store.markOutboxSent(item.id(), "sent-advance");
    var quoted =
        new DingTalkModels.Message(
            "quote-advance", "chat-1", "2", "user", "确认继续", true, false, "sent-advance");
    assertThat(store.quotedAdvance(quoted)).isEqualTo("11111111111111111111111111111111");
    assertThat(item.payload().path("text").asText()).contains("第1次等待确认");
    store.recordAdvance(workflow, 2, "22222222222222222222222222222222", "第1步完成，请确认继续");
    store.recordAdvance(workflow, 2, "22222222222222222222222222222222", "第1步完成，请确认继续");
    assertThat(store.quotedAdvance(quoted)).isEqualTo("11111111111111111111111111111111");
    String nextId =
        jdbc.queryForObject(
            "select id from codex_sop_dingtalk_outbox where workflow_id = ? and advance_gate_id = ?",
            String.class,
            workflow,
            "22222222222222222222222222222222");
    var next =
        claimDueNow().stream().filter(row -> nextId.equals(row.id())).findFirst().orElseThrow();
    assertThat(next.payload().path("text").asText()).contains("第2次等待确认");
    // 会话回复可能没有消息编号，两轮相同业务正文仍必须分别定位。
    store.markAdvanceDelivered(nextId, null, java.time.Instant.now());
    store.markOutboxSent(nextId, null);
    ((tools.jackson.databind.node.ObjectNode) callback.path("text").path("repliedMsg"))
        .put("content", next.payload().path("text").asText());
    var quotedNext =
        new OfficialDingTalkTransport(new DingTalkProperties(), objectMapper)
            .toMessage(callback.toString());
    assertThat(store.quotedAdvance(quotedNext)).isEqualTo("22222222222222222222222222222222");
    assertThat(store.quotedAdvance(quotedBeforeReceipt))
        .isEqualTo("11111111111111111111111111111111");
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id = ?",
                Integer.class,
                workflow))
        .isEqualTo(2);
  }

  @Test
  void heldNoticeIsOneMentionedReplyAndDuplicateEventDoesNotResend() {
    String client = "held-" + UUID.randomUUID();
    createTask(client);
    var start = message("held-start");
    String workflow =
        store
            .reserveStart(
                client,
                new DingTalkModels.Message(
                    start.messageId(),
                    start.conversationId(),
                    "2",
                    "user-1",
                    start.content(),
                    true,
                    false,
                    null,
                    "群",
                    java.util.List.of(),
                    "https://oapi.dingtalk.com/robot/sendBySession?session=test"))
            .workflowId();
    store.recordHeld(workflow, 1, "任务已保持等待，不会自动进入下一步。");
    store.recordHeld(workflow, 1, "重复通知");
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id = ?",
                Integer.class,
                workflow))
        .isEqualTo(1);
    var notice =
        claimDueNow().stream()
            .filter(row -> workflow.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(notice.messageKind()).isEqualTo("reply");
    assertThat(notice.payload().path("atUserId").asText()).isEqualTo("user-1");
    assertThat(notice.payload().path("text").asText())
        .contains("已保持等待")
        .doesNotContain("查看上方消息", "重复通知");
    store.markOutboxSent(notice.id(), "held-sent");
  }

  @Test
  void advanceWithoutSessionUsesTextAndSupervisorQueueKeepsEventTime() {
    String client = "advance-fallback-" + UUID.randomUUID();
    createTask(client);
    String workflow = store.reserveStart(client, message("fallback-start")).workflowId();
    store.recordAdvance(workflow, 1, "11111111111111111111111111111111", "请确认继续");
    var notice =
        claimDueNow().stream()
            .filter(row -> workflow.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(notice.messageKind()).isEqualTo("text");
    store.markOutboxSent(notice.id(), "fallback-sent");
    var event =
        objectMapper
            .createObjectNode()
            .put("source", "supervisor")
            .put("createdAt", "2026-09-09T06:33:10Z");
    store.recordProcess(workflow, null, 2, "执行进度", false, false, event);
    var process =
        claimDueNow().stream()
            .filter(row -> workflow.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(process.payload().path("executionEvent")).isEqualTo(event);
    store.markOutboxSent(process.id(), "process-sent");
    store.recordHeld(workflow, 3, "已保持等待");
    var held =
        claimDueNow().stream()
            .filter(row -> workflow.equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(held.messageKind()).isEqualTo("text");
    store.markOutboxSent(held.id(), "held-fallback-sent");
  }

  @Test
  void acquiringAnExistingRunAlsoProtectsAnUnreconciledDingTalkOwner() {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    String oldId = store.reserveStart(clientId, message("old-start")).workflowId();
    store.reconcileRuntimeStatus(clientId, oldId, "completed");
    String currentId = store.reserveStart(clientId, message("new-start")).workflowId();
    jdbc.update(
        "update codex_sop_task_definitions set active_workflow_id = null where id = ?", taskId);

    assertThat(taskLaunches.acquireExisting(taskId, oldId)).contains(currentId);
    assertThat(taskLaunches.activeWorkflowId(taskId)).contains(currentId);
    assertThat(taskLaunches.activeLaunches())
        .contains(new TaskLaunchStore.ActiveLaunch(taskId, currentId));
    assertThatThrownBy(() -> taskLaunches.reserveLatest(taskId))
        .isInstanceOf(ConflictFailure.class);
  }

  @Test
  void releasingAndReservingInOneTransactionDoesNotReuseStaleJpaState() {
    String taskId = createTask("app-" + UUID.randomUUID());
    String currentId =
        new TransactionTemplate(transactions)
            .execute(
                status -> {
                  String oldId = taskLaunches.reserveLatest(taskId).prepared().workflowId();
                  taskLaunches.release(oldId);
                  String nextId = taskLaunches.reserveLatest(taskId).prepared().workflowId();
                  assertThat(nextId).isNotEqualTo(oldId);
                  return nextId;
                });
    assertThat(taskLaunches.activeWorkflowId(taskId)).contains(currentId);
  }

  @Test
  void concurrentWebAndDingTalkStartsShareOneTaskReservation() throws Exception {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    CountDownLatch start = new CountDownLatch(1);
    ExecutorService executor = Executors.newFixedThreadPool(2);
    try {
      Future<String> web =
          executor.submit(
              () -> {
                start.await();
                try {
                  return taskLaunches.reserveLatest(taskId).prepared().workflowId();
                } catch (ConflictFailure busy) {
                  return null;
                }
              });
      Future<DingTalkModels.StartReservation> bot =
          executor.submit(
              () -> {
                start.await();
                return store.reserveStart(clientId, message("concurrent-start"));
              });
      start.countDown();
      String webId = web.get(10, TimeUnit.SECONDS);
      DingTalkModels.StartReservation botRun = bot.get(10, TimeUnit.SECONDS);
      assertThat(botRun.outcome()).isEqualTo(webId == null ? "started" : "busy");
      String owner = webId == null ? botRun.workflowId() : webId;
      assertThat(taskLaunches.activeWorkflowId(taskId)).contains(owner);
      assertThat(
              jdbc.queryForObject(
                  "select count(*) from codex_sop_task_runs where task_definition_id = ?",
                  Integer.class,
                  taskId))
          .isEqualTo(1);
      if (webId != null) assertThat(store.active(clientId, message("check"))).isEmpty();
    } finally {
      executor.shutdownNow();
    }
  }

  @Test
  void lateTerminalAndActiveReconciliationCannotReplaceANewerRun() {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    String oldId = store.reserveStart(clientId, message("old-start")).workflowId();
    store.reconcileRuntimeStatus(clientId, oldId, "completed");
    String currentId = store.reserveStart(clientId, message("new-start")).workflowId();

    store.reconcileRuntimeStatus(clientId, oldId, "running");
    assertThat(store.binding(oldId).orElseThrow().status()).isEqualTo("terminal");
    store.reconcileRuntimeStatus(clientId, oldId, "completed");
    taskLaunches.release(oldId);

    assertThat(taskLaunches.activeWorkflowId(taskId)).contains(currentId);
    assertThat(store.active(clientId, message("check")))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(currentId);
  }

  @Test
  void rolledBackBotStartLeavesNeitherTaskOccupancyNorNotificationBinding() {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    new TransactionTemplate(transactions)
        .executeWithoutResult(
            status -> {
              assertThat(store.reserveStart(clientId, message("rolled-back")).outcome())
                  .isEqualTo("started");
              status.setRollbackOnly();
            });

    assertThat(taskLaunches.activeWorkflowId(taskId)).isEmpty();
    assertThat(store.active(clientId, message("check"))).isEmpty();
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_task_runs where task_definition_id = ?",
                Integer.class,
                taskId))
        .isZero();
  }

  @Test
  void pageSettingsPersistWithoutReturningTheSecret() {
    String clientId = "cli_" + UUID.randomUUID().toString().replace("-", "");
    DingTalkBotAdminService.ConfigView saved =
        adminService.save(
            new DingTalkConfigSaveRequest(
                false, clientId, "secret-value", "progress.schema", 1500L));

    assertThat(saved.clientId()).isEqualTo(clientId);
    assertThat(saved.cardTemplateId()).isEqualTo("progress.schema");
    assertThat(saved.eventPollIntervalMs()).isEqualTo(1500L);
    assertThat(saved.secretConfigured()).isTrue();
    assertThat(saved.persisted()).isTrue();
    assertThat(objectMapper.valueToTree(saved).has("clientSecret")).isFalse();
    assertThat(
            jdbc.queryForObject(
                "select client_secret from codex_sop_dingtalk_bot_settings where id = 1",
                String.class))
        .isEqualTo("secret-value");

    DingTalkBotAdminService.ConfigView updated =
        adminService.save(new DingTalkConfigSaveRequest(false, clientId, "", "", 2000L));
    assertThat(updated.cardTemplateId()).isEmpty();
    assertThat(updated.eventPollIntervalMs()).isEqualTo(2000L);
    assertThat(
            jdbc.queryForObject(
                "select client_secret from codex_sop_dingtalk_bot_settings where id = 1",
                String.class))
        .isEqualTo("secret-value");
  }

  @Test
  void duplicateTriggerAndConcurrentStartsKeepOneActiveWorkflow() throws Exception {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    store.initialize(clientId);
    CountDownLatch start = new CountDownLatch(1);
    ExecutorService executor = Executors.newFixedThreadPool(2);
    try {
      Future<DingTalkModels.StartReservation> first =
          executor.submit(
              () -> {
                start.await();
                return store.reserveStart(clientId, message("m-1"));
              });
      Future<DingTalkModels.StartReservation> second =
          executor.submit(
              () -> {
                start.await();
                return store.reserveStart(clientId, message("m-2"));
              });
      start.countDown();
      List<DingTalkModels.StartReservation> results = List.of(first.get(), second.get());
      assertThat(results)
          .extracting(DingTalkModels.StartReservation::outcome)
          .containsExactlyInAnyOrder("started", "busy");
      DingTalkModels.StartReservation started =
          results.stream()
              .filter(value -> "started".equals(value.outcome()))
              .findFirst()
              .orElseThrow();
      assertThat(store.active(clientId, message("active-check")))
          .get()
          .extracting(DingTalkModels.Binding::workflowId)
          .isEqualTo(started.workflowId());
      String triggerMessageId =
          jdbc.queryForObject(
              "select trigger_message_id from codex_sop_dingtalk_workflow_bindings where workflow_id = ?",
              String.class,
              started.workflowId());
      assertThat(store.reserveStart(clientId, message(triggerMessageId)).outcome())
          .isEqualTo("duplicate");
    } finally {
      executor.shutdownNow();
    }
  }

  @Test
  void differentTargetsSharingOneSopCanRunAndReleaseIndependently() {
    String clientId = "app-" + UUID.randomUUID();
    String sopId = createSop();
    String firstTarget = createGroupTarget(clientId, "chat-a", "甲群");
    String secondTarget = createGroupTarget(clientId, "chat-b", "乙群");
    createBoundTask(sopId, firstTarget);
    createBoundTask(sopId, secondTarget);
    DingTalkModels.Message firstMessage = message("multi-a", "chat-a");
    DingTalkModels.Message secondMessage = message("multi-b", "chat-b");

    DingTalkModels.StartReservation first = store.reserveStart(clientId, firstMessage);
    DingTalkModels.StartReservation second = store.reserveStart(clientId, secondMessage);

    assertThat(first.outcome()).isEqualTo("started");
    assertThat(second.outcome()).isEqualTo("started");
    assertThat(first.workflowId()).isNotEqualTo(second.workflowId());
    assertThat(store.active(clientId, firstMessage))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(first.workflowId());
    assertThat(store.active(clientId, secondMessage))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(second.workflowId());

    store.recordEvent(clientId, first.workflowId(), 1, null, null, null, null, true);

    assertThat(store.active(clientId, firstMessage)).isEmpty();
    assertThat(store.active(clientId, secondMessage))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(second.workflowId());
  }

  @Test
  void webRunWithoutProactiveNotificationCanQueueUnboundBusyReply() {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    TaskLaunchStore.LaunchReservation web = taskLaunches.reserveLatest(taskId);
    DingTalkModels.Message message = message("busy-after-web");

    DingTalkModels.StartReservation busy = store.reserveStart(clientId, message);

    assertThat(busy.outcome()).isEqualTo("busy");
    assertThat(busy.workflowId()).isEqualTo(web.prepared().workflowId());
    assertThat(store.binding(busy.workflowId())).isEmpty();

    store.enqueueTargetText(
        "busy-after-web",
        null,
        message.conversationId(),
        "GROUP",
        message.conversationId(),
        message.messageId(),
        "当前绑定已有任务运行，任务编号：" + busy.workflowId());

    makePendingMessagesDue();
    DingTalkModels.Outbox outgoing =
        claimDueNow().stream()
            .filter(item -> message.messageId().equals(item.replyToMessageId()))
            .findFirst()
            .orElseThrow();
    assertThat(outgoing.workflowId()).isNull();
    assertThat(outgoing.payload().path("text").asText()).contains(busy.workflowId());
    store.markOutboxSent(outgoing.id(), "busy-after-web-reply");
    taskLaunches.release(web.prepared().workflowId());
  }

  @Test
  void oneTargetCanNotifyMultipleTaskDefinitions() {
    String clientId = "app-" + UUID.randomUUID();
    String sopId = createSop();
    String targetId = createGroupTarget(clientId, "chat-unique", "唯一绑定群");
    createBoundTask(sopId, targetId);

    assertThat(createBoundTask(sopId, targetId)).isNotBlank();
  }

  @Test
  void markdownProgressOutboxPersistsBuiltInMessagePayload() {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    store.initialize(clientId);
    DingTalkModels.StartReservation reservation =
        store.reserveStart(clientId, message("markdown-trigger"));
    store.markSubmitted(reservation.workflowId());

    store.enqueueProgressMarkdown(
        "markdown-progress-" + reservation.workflowId(),
        reservation.workflowId(),
        "任务进度",
        "**状态：** 运行中");

    DingTalkModels.Outbox item =
        claimDueNow().stream()
            .filter(row -> reservation.workflowId().equals(row.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(item.messageKind()).isEqualTo("markdown");
    assertThat(item.replyToMessageId()).isEqualTo("markdown-trigger");
    assertThat(item.payload().path("title").asText()).isEqualTo("任务进度");
    assertThat(item.payload().path("text").asText()).isEqualTo("**状态：** 运行中");
    store.markOutboxSent(item.id(), "markdown-message-1");
  }

  @Test
  void proactiveWebBindingHasNoInboundRootAndUsesTheFrozenTarget() {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    TaskLaunchStore.LaunchReservation launch = taskLaunches.reserveLatest(taskId);

    store.reserveProactive(clientId, taskId, launch.prepared().workflowId(), "web");
    DingTalkModels.Binding binding = store.binding(launch.prepared().workflowId()).orElseThrow();

    assertThat(binding.triggerSource()).isEqualTo("web");
    assertThat(binding.rootMessageId()).isNull();
    assertThat(binding.targetType()).isEqualTo("GROUP");
    assertThat(binding.targetExternalId()).isEqualTo("chat-1");

    store.markSubmitted(binding.workflowId());
    store.enqueueProgressMarkdown(
        "proactive-progress-" + binding.workflowId(), binding.workflowId(), "任务进度", "**状态：** 等待开始");
    DingTalkModels.Outbox outgoing =
        claimDueNow().stream()
            .filter(item -> binding.workflowId().equals(item.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(outgoing.replyToMessageId()).isNull();
    store.markOutboxSent(outgoing.id(), "proactive-message-1");

    store.recordEvent(clientId, binding.workflowId(), 1, null, null, null, null, true);
    assertThat(
            jdbc.queryForObject(
                "select active_workflow_id from codex_sop_task_definitions where id = ?",
                String.class,
                taskId))
        .isNull();
  }

  @Test
  void anyGroupCanStartNamedTask() {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    store.initialize(clientId);
    DingTalkModels.Message wrongGroup =
        new DingTalkModels.Message(
            "wrong-group-trigger", "chat-2", "2", "user-2", lastTaskName, true, false, null);

    assertThat(store.reserveStart(clientId, wrongGroup).outcome()).isEqualTo("started");
    assertThat(store.active(clientId, wrongGroup)).isEmpty();
  }

  @Test
  void inboundUuidEventCursorOutboxAndTerminalReleaseAreDurable() {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    store.initialize(clientId);
    DingTalkModels.StartReservation reservation =
        store.reserveStart(clientId, message("trigger-1"));
    store.markSubmitted(reservation.workflowId());
    DingTalkModels.Binding binding = store.binding(reservation.workflowId()).orElseThrow();

    DingTalkModels.Message question =
        new DingTalkModels.Message(
            "question-1", "chat-1", "2", "user-2", "现在进度如何", false, false, "trigger-1");
    DingTalkModels.Inbound first = store.registerInbound(clientId, binding, question);
    DingTalkModels.Inbound retried = store.registerInbound(clientId, binding, question);
    assertThat(retried.workflowMessageId()).isEqualTo(first.workflowMessageId());
    assertThat(first.workflowMessageId()).matches("[0-9a-f-]{36}");
    store.markInboundFinished(binding.workflowId(), first.workflowMessageId(), false);
    assertThat(store.registerInbound(clientId, binding, question).status()).isEqualTo("completed");
    assertThat(store.binding(binding.workflowId()))
        .get()
        .extracting(DingTalkModels.Binding::waitingAssistant)
        .isEqualTo(false);

    ObjectNode payload = objectMapper.createObjectNode().put("text", "完成回复");
    assertThat(
            store.recordEvent(
                clientId,
                binding.workflowId(),
                10,
                "event-10",
                "text",
                question.messageId(),
                payload,
                false))
        .isTrue();
    assertThat(
            store.recordEvent(
                clientId,
                binding.workflowId(),
                10,
                "event-10",
                "text",
                question.messageId(),
                payload,
                false))
        .isFalse();
    List<DingTalkModels.Outbox> claimed =
        claimDueNow().stream()
            .filter(row -> binding.workflowId().equals(row.workflowId()))
            .toList();
    assertThat(claimed).hasSize(1);
    store.markOutboxSent(claimed.get(0).id(), "bot-message-1");
    DingTalkModels.Message replyToBot =
        new DingTalkModels.Message(
            "question-2", "chat-1", "2", "user-3", "结果呢", false, false, "bot-message-1");
    assertThat(store.conversation(clientId, replyToBot))
        .get()
        .extracting(DingTalkModels.Binding::workflowId)
        .isEqualTo(binding.workflowId());
    assertThat(store.binding(binding.workflowId()))
        .get()
        .extracting(DingTalkModels.Binding::eventCursor)
        .isEqualTo(10L);

    store.recordEvent(clientId, binding.workflowId(), 11, null, null, null, null, true);
    assertThat(store.active(clientId, message("after-terminal"))).isEmpty();
    assertThat(store.binding(binding.workflowId()))
        .get()
        .extracting(DingTalkModels.Binding::status)
        .isEqualTo("terminal");
    assertThat(store.conversation(clientId, question)).isPresent();
  }

  @Test
  void assistantReplyAndItsCardRefreshArePersistedAtomically() {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    store.initialize(clientId);
    DingTalkModels.StartReservation reservation =
        store.reserveStart(clientId, message("assistant-card-trigger"));
    store.markSubmitted(reservation.workflowId());

    ObjectNode text = objectMapper.createObjectNode().put("text", "质量审查正在执行。");
    ObjectNode card = objectMapper.createObjectNode().put("markdown", "**最新助手回复**\n质量审查正在执行。");
    assertThat(
            store.recordAssistantCompleted(
                reservation.workflowId(),
                8,
                "assistant-text-" + reservation.workflowId(),
                "question-1",
                text,
                "质量审查正在执行。",
                "assistant-card-" + reservation.workflowId(),
                card))
        .isTrue();
    assertThat(
            store.recordAssistantCompleted(
                reservation.workflowId(),
                8,
                "assistant-text-" + reservation.workflowId(),
                "question-1",
                text,
                "重复回复",
                "assistant-card-" + reservation.workflowId(),
                card))
        .isFalse();

    assertThat(store.latestAssistantReply(reservation.workflowId())).contains("质量审查正在执行。");
    assertThat(store.binding(reservation.workflowId()))
        .get()
        .extracting(DingTalkModels.Binding::eventCursor)
        .isEqualTo(8L);
    List<DingTalkModels.Outbox> messages =
        drainOutbox().stream()
            .filter(item -> reservation.workflowId().equals(item.workflowId()))
            .toList();
    assertThat(messages)
        .extracting(DingTalkModels.Outbox::messageKind)
        .containsExactlyInAnyOrder("text", "card");
    assertThat(messages.stream().filter(item -> "card".equals(item.messageKind())).findFirst())
        .get()
        .satisfies(
            item ->
                assertThat(item.payload().path("card").path("markdown").asText())
                    .contains("最新助手回复"));
  }

  private String createTask() {
    return createTask(null);
  }

  @Test
  void namedTaskNeedsNoNotificationTarget() {
    String taskId = createTask();
    var result = store.reserveStart("unbound-app", message("unbound-start"));
    assertThat(result.outcome()).isEqualTo("started");
    assertThat(taskLaunches.activeWorkflowId(taskId)).contains(result.workflowId());
  }

  @Test
  void crossGroupReplyDoesNotMoveProactiveNotificationTarget() {
    String clientId = "app-" + UUID.randomUUID();
    String taskId = createTask(clientId);
    String workflowId = taskLaunches.reserveLatest(taskId).prepared().workflowId();
    store.reserveProactive(clientId, taskId, workflowId, "web");
    store.markSubmitted(workflowId);
    var question =
        new DingTalkModels.Message(
            "cross-" + UUID.randomUUID(),
            "another-group",
            "2",
            "bob",
            "为什么",
            true,
            false,
            null,
            "另一个群",
            List.of(),
            "https://oapi.dingtalk.com/robot/sendBySession?session=test");
    store.ensureConversation(clientId, workflowId, taskId, question, "running");
    var incoming = store.registerInbound(clientId, store.route(workflowId, question), question);
    store.completeReply(workflowId, incoming.workflowMessageId(), 10, "回答", "action-1");
    makePendingMessagesDue();
    var outgoing =
        claimDueNow().stream()
            .filter(item -> workflowId.equals(item.workflowId()))
            .findFirst()
            .orElseThrow();
    assertThat(outgoing.targetExternalId()).isEqualTo("another-group");
    assertThat(outgoing.payload().path("atUserId").asText()).isEqualTo("bob");
    assertThat(outgoing.payload().path("text").asText()).contains(workflowId, "回答");
    assertThat(store.binding(workflowId).orElseThrow().targetExternalId()).isEqualTo("chat-1");
    assertThat(store.binding(workflowId).orElseThrow().triggerSource()).isEqualTo("web");
    store.markOutboxSent(outgoing.id(), "real-reply-id");
    var quoted =
        new DingTalkModels.Message(
            "quote", "another-group", "2", "bob", "确认执行", true, false, "real-reply-id");
    assertThat(store.conversation(clientId, quoted).orElseThrow().workflowId())
        .isEqualTo(workflowId);
    // Session replies may return no usable message ID: parsed nested text must match the sent
    // reply.
    var callback = objectMapper.createObjectNode();
    callback.put("msgId", "nested-question").put("conversationId", "another-group");
    var text = callback.putObject("text").put("content", "是谁创建的").put("isReplyMsg", true);
    text.putObject("repliedMsg")
        .put("msgId", "unavailable-reply-id")
        .putObject("content")
        .put("text", outgoing.payload().path("text").asText());
    var parsed =
        new OfficialDingTalkTransport(new DingTalkProperties(), objectMapper)
            .toMessage(callback.toString());
    assertThat(store.conversation(clientId, parsed).orElseThrow().workflowId())
        .isEqualTo(workflowId);
    assertThat(store.conversation("another-client", parsed)).isEmpty();
    callback.put("conversationId", "unrelated-group");
    var unrelated =
        new OfficialDingTalkTransport(new DingTalkProperties(), objectMapper)
            .toMessage(callback.toString());
    assertThat(store.conversation(clientId, unrelated)).isEmpty();
  }

  @Test
  void hiddenExecutionEventsPersistCursorWithoutOutboxAndRemainIdempotentAfterReload() {
    String client = "hidden-details-" + UUID.randomUUID();
    createTask(client);
    String workflow = store.reserveStart(client, message("hidden-start")).workflowId();
    for (long sequence = 1; sequence <= 3; sequence++) {
      assertThat(
              store.recordEvent(
                  client,
                  workflow,
                  sequence,
                  "hidden-execution:" + sequence,
                  null,
                  null,
                  null,
                  false))
          .isTrue();
    }
    // Each store call commits independently; subsequent reads use the persisted binding.
    assertThat(store.binding(workflow).orElseThrow().eventCursor()).isEqualTo(3);
    assertThat(
            store.recordEvent(client, workflow, 3, "hidden-execution:3", null, null, null, false))
        .isFalse();
    store.recordProcess(workflow, null, 2, "迟到的工具消息", false, false);
    assertThat(
            jdbc.queryForObject(
                "select count(*) from codex_sop_dingtalk_outbox where workflow_id=?",
                Integer.class,
                workflow))
        .isZero();
    store.recordProcess(workflow, null, 4, "正式步骤结果", false, false);
    store.recordProcess(workflow, null, 4, "重复结果", false, false);
    assertThat(store.binding(workflow).orElseThrow().eventCursor()).isEqualTo(4);
    var sent = drainOutbox().stream().filter(item -> workflow.equals(item.workflowId())).toList();
    assertThat(sent).hasSize(1);
    assertThat(sent.get(0).payload().path("text").asText()).contains("正式步骤结果");
  }

  private String createTask(String clientId) {
    String targetId = clientId == null ? null : createGroupTarget(clientId, "chat-1", "测试群");
    return createBoundTask(createSop(), targetId);
  }

  @Test
  void processRepliesKeepConversationAndInsertionOrderEvenWithEqualTimestamps() {
    String client = "ordered-" + UUID.randomUUID();
    createTask(client);
    new TransactionTemplate(transactions)
        .executeWithoutResult(
            transaction -> {
              var start =
                  new DingTalkModels.Message(
                      "start-" + client,
                      "launch-group",
                      "2",
                      "alice",
                      lastTaskName,
                      true,
                      false,
                      null,
                      "启动群",
                      List.of(),
                      "https://oapi.dingtalk.com/robot/sendBySession?session=launch");
              String workflow = store.reserveStart(client, start).workflowId();
              var question =
                  new DingTalkModels.Message(
                      "ask-" + client,
                      "question-group",
                      "2",
                      "bob",
                      "检查",
                      true,
                      false,
                      null,
                      "提问群",
                      List.of(),
                      "https://oapi.dingtalk.com/robot/sendBySession?session=question");
              var inbound =
                  store.registerInbound(client, store.route(workflow, question), question);
              store.recordProcess(workflow, null, 1, "步骤开始", false, false);
              store.recordProcess(workflow, inbound.workflowMessageId(), 2, "工具开始", false, false);
              store.recordProcess(workflow, inbound.workflowMessageId(), 3, "思考摘要", false, false);
              store.recordProcess(workflow, inbound.workflowMessageId(), 3, "重复事件", false, false);
              store.completeReply(workflow, inbound.workflowMessageId(), 4, "最终回答", null);
              store.recordProcess(workflow, null, 5, "任务完成", true, true);
              jdbc.update(
                  "update codex_sop_dingtalk_outbox set created_at = '2026-01-01 00:00:00' where workflow_id = ?",
                  workflow);
              var replies =
                  drainOutbox().stream()
                      .filter(item -> workflow.equals(item.workflowId()))
                      .toList();
              assertThat(replies).hasSize(6);
              assertThat(
                      replies.stream().map(item -> item.payload().path("text").asText()).toList())
                  .containsExactly(
                      "工作流编号：" + workflow + "\n步骤开始",
                      "工作流编号：" + workflow + "\n工具开始",
                      "工作流编号：" + workflow + "\n思考摘要",
                      "工作流编号：" + workflow + "\n最终回答",
                      "工作流编号：" + workflow + "\n任务完成",
                      "工作流编号：" + workflow + "\n任务状态已更新，请查看上方消息。");
              assertThat(replies.stream().map(DingTalkModels.Outbox::targetExternalId).toList())
                  .containsExactly(
                      "launch-group",
                      "question-group",
                      "question-group",
                      "question-group",
                      "launch-group",
                      "launch-group");
              assertThat(replies.get(0).messageKind()).isEqualTo("text");
              assertThat(replies.get(4).messageKind()).isEqualTo("text");
              assertThat(replies.get(4).payload().has("sessionWebhook")).isFalse();
              assertThat(replies.get(0).payload().path("atUserId").asText()).isEmpty();
              assertThat(replies.get(3).payload().path("atUserId").asText()).isEqualTo("bob");
              assertThat(replies.get(5).payload().path("atUserId").asText()).isEqualTo("alice");
              replies.forEach(item -> store.markOutboxSent(item.id(), "sent-" + item.id()));
              store.markOutboxFailed(replies.get(5).id(), new IllegalStateException("会话已过期"));
              entityManager.flush();
              assertThat(
                      jdbc.queryForObject(
                          "select status from codex_sop_dingtalk_outbox where id = ?",
                          String.class,
                          replies.get(4).id()))
                  .isEqualTo("sent");
              transaction.setRollbackOnly();
            });
  }

  private List<DingTalkModels.Outbox> drainOutbox() {
    makePendingMessagesDue();
    var delivered = new java.util.ArrayList<DingTalkModels.Outbox>();
    for (int i = 0; i < 200; i++) {
      var batch = store.claimDue(1);
      if (batch.isEmpty()) return delivered;
      batch.forEach(item -> store.markOutboxSent(item.id(), "sent-" + item.id()));
      delivered.addAll(batch);
    }
    throw new AssertionError("发送队列未在测试上限内清空");
  }

  private void makePendingMessagesDue() {
    // 队列顺序测试不依赖 Instant 纳秒与数据库微秒精度的舍入时刻。
    new TransactionTemplate(transactions)
        .executeWithoutResult(
            status -> {
              entityManager.flush();
              jdbc.update(
                  "UPDATE codex_sop_dingtalk_outbox SET next_attempt_at='2000-01-01 00:00:00' WHERE status='pending'");
              entityManager.clear();
            });
  }

  private List<DingTalkModels.Outbox> claimDueNow() {
    makePendingMessagesDue();
    return store.claimDue();
  }

  @Test
  void concurrentClaimsDoNotDuplicateOrOvertakeHeads() throws Exception {
    String group = "claim-race-" + UUID.randomUUID();
    store.enqueueTargetText(group + "1", null, group, "GROUP", group, null, "第一条");
    store.enqueueTargetText(group + "2", null, group, "GROUP", group, null, "第二条");
    var pool = Executors.newFixedThreadPool(2);
    var ready = new CountDownLatch(2);
    var start = new CountDownLatch(1);
    try {
      java.util.concurrent.Callable<List<DingTalkModels.Outbox>> claim =
          () -> {
            ready.countDown();
            if (!start.await(10, TimeUnit.SECONDS)) throw new AssertionError("领取未启动");
            return DingTalkDatabaseRetry.execute("并发测试", () -> store.claimDue(50));
          };
      var first = pool.submit(claim);
      var second = pool.submit(claim);
      assertThat(ready.await(10, TimeUnit.SECONDS)).isTrue();
      start.countDown();
      var claimed = new java.util.ArrayList<>(first.get(20, TimeUnit.SECONDS));
      claimed.addAll(second.get(20, TimeUnit.SECONDS));
      var matching = claimed.stream().filter(item -> group.equals(item.conversationId())).toList();
      assertThat(matching).hasSize(1);
      assertThat(matching.get(0).payload().path("text").asText()).isEqualTo("第一条");
      store.markOutboxSent(matching.get(0).id(), "sent");
      assertThat(
              store.claimDue(50).stream()
                  .filter(item -> group.equals(item.conversationId()))
                  .toList())
          .extracting(item -> item.payload().path("text").asText())
          .containsExactly("第二条");
    } finally {
      start.countDown();
      pool.shutdownNow();
    }
  }

  @Test
  @org.springframework.transaction.annotation.Transactional
  void failedOrSendingHeadBlocksOnlyItsWorkflowAndConversation() {
    String client = "ordered-" + UUID.randomUUID();
    createTask();
    String firstWorkflow = store.reserveStart(client, message("start-" + client)).workflowId();
    createTask();
    String otherWorkflow = store.reserveStart(client, message("other-" + client)).workflowId();
    String group = "group-" + client;
    store.enqueueTargetText(client + "1", firstWorkflow, group, "GROUP", group, null, "开始");
    store.enqueueTargetText(client + "2", firstWorkflow, group, "GROUP", group, null, "完成");
    store.enqueueTargetText(client + "3", otherWorkflow, group, "GROUP", group, null, "其他任务");
    store.enqueueTargetText(
        client + "4", firstWorkflow, group + "2", "GROUP", group + "2", null, "其他群");
    entityManager.flush();
    var batch =
        claimDueNow().stream().filter(item -> item.conversationId().startsWith(group)).toList();
    assertThat(batch)
        .extracting(item -> item.payload().path("text").asText())
        .containsExactly("开始", "其他任务", "其他群");
    assertThat(claimDueNow()).noneMatch(item -> group.equals(item.conversationId()));
    var first = batch.get(0);
    store.markOutboxFailed(first.id(), new IllegalStateException("临时失败"));
    entityManager.flush();
    jdbc.update(
        "update codex_sop_dingtalk_outbox set next_attempt_at = '2099-01-01 00:00:00' where id = ?",
        first.id());
    assertThat(claimDueNow()).noneMatch(item -> group.equals(item.conversationId()));
    jdbc.update(
        "update codex_sop_dingtalk_outbox set next_attempt_at = '2000-01-01 00:00:00' where id = ?",
        first.id());
    entityManager.clear();
    var retried =
        claimDueNow().stream().filter(item -> group.equals(item.conversationId())).toList();
    assertThat(retried).extracting(DingTalkModels.Outbox::id).containsExactly(first.id());
    store.markOutboxSent(first.id(), "sent");
    assertThat(claimDueNow().stream().filter(item -> group.equals(item.conversationId())).toList())
        .extracting(item -> item.payload().path("text").asText())
        .containsExactly("完成");
  }

  @Test
  @org.springframework.transaction.annotation.Transactional
  void unboundChunksRemainOrderedAfterRecoveryAndAbandonedReplyDoesNotBlock() {
    String group = "chunks-" + UUID.randomUUID();
    String body = "甲".repeat(850) + "乙".repeat(850) + "丙".repeat(300);
    store.enqueueTargetText(group, null, group, "GROUP", group, null, body);
    makePendingMessagesDue();
    var first =
        claimDueNow().stream()
            .filter(item -> group.equals(item.conversationId()))
            .findFirst()
            .orElseThrow();
    assertThat(first.payload().path("text").asText()).isEqualTo("甲".repeat(850));
    assertThat(claimDueNow()).noneMatch(item -> group.equals(item.conversationId()));
    store.initialize("app");
    entityManager.flush();
    makePendingMessagesDue();
    var recovered =
        claimDueNow().stream()
            .filter(item -> group.equals(item.conversationId()))
            .findFirst()
            .orElseThrow();
    assertThat(recovered.id()).isEqualTo(first.id());
    store.markOutboxSent(first.id(), "sent");
    var rest = drainOutbox().stream().filter(item -> group.equals(item.conversationId())).toList();
    assertThat(rest)
        .extracting(item -> item.payload().path("text").asText())
        .containsExactly("乙".repeat(850), "丙".repeat(300));

    store.enqueueReply(
        group + "reply",
        null,
        new DingTalkModels.Message(group, group, "2", "user", "问题", true, false, null),
        "会话回复");
    store.enqueueTargetText(group + "next", null, group, "GROUP", group, null, "后续正文");
    var reply =
        claimDueNow().stream()
            .filter(item -> group.equals(item.conversationId()))
            .findFirst()
            .orElseThrow();
    assertThat(reply.messageKind()).isEqualTo("reply");
    store.markOutboxFailed(reply.id(), new IllegalStateException("会话已过期"));
    assertThat(claimDueNow().stream().filter(item -> group.equals(item.conversationId())).toList())
        .extracting(item -> item.payload().path("text").asText())
        .containsExactly("后续正文");
  }

  @Test
  @org.springframework.transaction.annotation.Transactional
  void finishingMessagesKeepsWaitingUntilTheLastAcceptedMessageAndFiltersPolling() {
    String client = "poll-" + UUID.randomUUID();
    createTask();
    String workflow = store.reserveStart(client, message("start-" + client)).workflowId();
    var binding = store.binding(workflow).orElseThrow();
    var first = store.registerInbound(client, binding, message("first-" + client));
    var second = store.registerInbound(client, binding, message("second-" + client));
    store.reconcileRuntimeStatus(client, workflow, "completed");
    assertThat(store.pollable(client))
        .extracting(DingTalkModels.Binding::workflowId)
        .containsExactly(workflow);
    store.markInboundFinished(workflow, first.workflowMessageId(), false);
    assertThat(store.binding(workflow).orElseThrow().waitingAssistant()).isTrue();
    store.markInboundFinished(workflow, second.workflowMessageId(), true);
    assertThat(store.binding(workflow).orElseThrow().waitingAssistant()).isFalse();
    assertThat(store.pollable(client)).isEmpty();
    // 其他工作流的未完成消息不能让已完成工作流继续轮询。
    createTask();
    String other = store.reserveStart(client, message("other-" + client)).workflowId();
    store.registerInbound(client, store.binding(other).orElseThrow(), message("pending-" + client));
    store.markInboundFinished(workflow, first.workflowMessageId(), false);
    assertThat(store.pollable(client))
        .extracting(DingTalkModels.Binding::workflowId)
        .containsExactly(other);
    store.markSubmitted(other);
    assertThat(store.pollable(client))
        .extracting(DingTalkModels.Binding::workflowId)
        .containsExactly(other);
    assertThat(store.pollable(client + "unrelated")).isEmpty();
  }

  private String createSop() {
    String roleId =
        jdbc.queryForObject(
            "select id from codex_sop_roles order by created_at limit 1", String.class);
    SopStepRequest step =
        new SopStepRequest(
            "钉钉步骤", roleId, "完成测试", null, null, "local", null, null, null, null, null, Set.of(),
            Set.of());
    ObjectNode sop =
        config.createSop(
            grouped(
                new SopSaveRequest(
                    "钉钉SOP-" + UUID.randomUUID(),
                    null,
                    "local",
                    null,
                    null,
                    true,
                    "semi_automatic",
                    null,
                    List.of(step))));
    return sop.path("id").asText();
  }

  private String createGroupTarget(String clientId, String conversationId, String name) {
    DingTalkTargetDirectory.TargetView target =
        targets.discoverGroup(clientId, conversationId, name);
    return targets.update(clientId, target.id(), target.displayName(), true).id();
  }

  private String createBoundTask(String sopId, String targetId) {
    lastTaskName = "钉钉任务-" + UUID.randomUUID();
    String conversationId =
        targetId == null
            ? "chat-1"
            : jdbc.queryForObject(
                "select external_id from codex_sop_dingtalk_targets where id = ?",
                String.class,
                targetId);
    namesByConversation.put(conversationId, lastTaskName);
    return config
        .createTask(
            grouped(
                new TaskDefinitionSaveRequest(
                    lastTaskName, "验证钉钉任务启动", sopId, null, true, targetId)))
        .path("id")
        .asText();
  }

  private DingTalkModels.Message message(String messageId) {
    return message(messageId, "chat-1");
  }

  private DingTalkModels.Message message(String messageId, String conversationId) {
    return new DingTalkModels.Message(
        messageId,
        conversationId,
        "2",
        "user-1",
        namesByConversation.getOrDefault(conversationId, lastTaskName),
        true,
        false,
        null);
  }
}
