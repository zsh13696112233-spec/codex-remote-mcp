package com.codexflow.configcenter.integration.dingtalk;

import static org.assertj.core.api.Assertions.assertThat;

import org.junit.jupiter.api.Test;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.node.ObjectNode;

class DingTalkExecutionNoticeTest {

  @Test
  void jiraStartShowsOnlyAvailableIssueFields() {
    var issue = json.createObjectNode().put("title", "没有编号的标题");
    assertThat(startCard(issue)).isEqualTo("工作流编号：run\n已领取 Jira 工单并启动任务。");
    issue.put("issueKey", "TEST-1").remove("title");
    assertThat(startCard(issue)).startsWith("**Jira：TEST-1 · 已领取并启动**\n任务：").doesNotContain("工单标题");
    issue.put("title", " \n\t ");
    assertThat(startCard(issue)).startsWith("**Jira：TEST-1 · 已领取并启动**\n任务：").doesNotContain("工单标题");
  }

  @Test
  void jiraStartEscapesMarkdownAndHidesCredentialsAndInternalLinks() {
    var issue =
        json.createObjectNode()
            .put("issueKey", "TEST-1")
            .put("title", "修复 *筛选*\n[入口](http://jira.internal/a) <标签> token=secret-value");
    assertThat(startCard(issue))
        .contains("修复 \\*筛选\\* \\[入口\\]", "&lt;标签&gt;", "已隐藏")
        .doesNotContain("secret-value", "jira.internal", "<标签>");
  }

  @Test
  void jiraStartClipsLongTitlesWithoutSplittingUnicode() {
    var issue = json.createObjectNode().put("issueKey", "TEST-1").put("title", "😀".repeat(201));
    assertThat(startCard(issue)).contains("\n工单标题：" + "😀".repeat(200) + "…（标题已截断）\n");
  }

  @Test
  void startPeopleUsesNamesEscapesAndShowsMissing() {
    var issue = json.createObjectNode().put("issueKey", "TEST-1");
    var people = issue.putObject("people").put("assignee", "");
    people.putArray("developers").add("<甲>").add("乙");
    assertThat(startCard(issue)).contains("开发人：&lt;甲&gt;、乙", "经办人：未获取");
    people.putArray("developers");
    assertThat(DingTalkExecutionNotice.jiraStartText(issue)).contains("开发人：未获取");
  }

  private final ObjectMapper json = new ObjectMapper();

  private String startCard(ObjectNode issue) {
    return DingTalkExecutionNotice.jiraStartCard(
        "run", json.createObjectNode().put("name", "任务").put("sopName", "SOP"), issue);
  }

  private ObjectNode event(String method, String type) {
    var event = json.createObjectNode().put("type", "appserver." + method).put("source", "worker");
    event
        .putObject("payload")
        .putObject("message")
        .putObject("params")
        .putObject("item")
        .put("type", type);
    return event;
  }

  private ObjectNode item(ObjectNode event) {
    return (ObjectNode) event.path("payload").path("message").path("params").path("item");
  }

  @Test
  void hidesOnlySupervisorPollingToolsAcrossTheirLifecycle() {
    for (String type : new String[] {"mcpToolCall", "dynamicToolCall"}) {
      for (String method : new String[] {"item/started", "item/completed"}) {
        for (String tool :
            new String[] {"wait_node", "node_status", "workflow_status", "dispatch_node"}) {
          var event = event(method, type).put("source", "supervisor");
          item(event).put("tool", tool);
          assertThat(DingTalkExecutionNotice.execution(event)).isEmpty();
          for (String source : new String[] {"worker", "assistant"}) {
            event.put("source", source);
            assertThat(DingTalkExecutionNotice.execution(event)).contains("工具调用：");
          }
        }
      }
    }
  }

  @Test
  void hidesSupervisorProgressButRetainsActionsAndWorkerDetails() {
    var event = event("item/completed", "agentMessage").put("source", "supervisor");
    item(event).put("phase", "commentary").put("text", "策划已完成，开始开发");
    assertThat(DingTalkExecutionNotice.execution(event)).isEmpty();
    for (String tool : new String[] {"cancel_node"}) {
      event = event("item/started", "mcpToolCall").put("source", "supervisor");
      item(event).put("tool", tool);
      assertThat(DingTalkExecutionNotice.execution(event)).startsWith("正在");
    }
    event = event("item/completed", "fileChange").put("nodeId", "a");
    var snapshot = json.createObjectNode();
    snapshot.putArray("nodes").addObject().put("id", "a").put("displayName", "开发");
    assertThat(
            DingTalkExecutionNotice.stepLabel(event, snapshot)
                + "\n"
                + DingTalkExecutionNotice.execution(event))
        .isEqualTo("第1步「开发」\n工具调用：修改文件 · 已完成");
  }

  @Test
  void supervisorActionsUseStepNamesWithoutJsonAndKeepWorkerDetails() {
    var snapshot = json.createObjectNode();
    snapshot.putArray("nodes").addObject().put("id", "node-a").put("displayName", "策划");
    var event = event("item/started", "mcpToolCall").put("source", "supervisor");
    item(event).put("tool", "dispatch_node");
    item(event).putObject("arguments").put("node_id", "node-a").put("workflow_id", "workflow-a");
    item(event).putObject("result").put("internal", "raw-result");
    assertThat(DingTalkExecutionNotice.execution(event, snapshot)).isEmpty();
    event.put("type", "appserver.item/completed");
    assertThat(DingTalkExecutionNotice.execution(event, snapshot)).isEmpty();
    item(event).put("tool", "cancel_node");
    assertThat(DingTalkExecutionNotice.execution(event, snapshot)).isEqualTo("已提交步骤「策划」的停止请求");
    item(event).put("status", "failed");
    assertThat(DingTalkExecutionNotice.execution(event, snapshot))
        .isEqualTo("停止步骤「策划」未成功，请查看任务进度。");
    item(event).put("status", "completed");
    ((ObjectNode) item(event).path("result")).put("isError", true);
    assertThat(DingTalkExecutionNotice.execution(event, snapshot)).contains("未成功");
    event.put("source", "worker");
    assertThat(DingTalkExecutionNotice.execution(event, snapshot))
        .contains("node-a", "workflow-a", "raw-result");
  }

  @Test
  void waitingHidesSupervisorOnlyAndDelayedMessagesStayHiddenAfterRelease() {
    var snapshot = json.createObjectNode().put("advanceMode", "semi_automatic");
    var nodes = snapshot.putArray("nodes");
    // 故意按相反顺序排列，流转关系只取 dependsOn。
    var next = nodes.addObject().put("id", "b").put("startedAt", "2026-09-09T06:35:00Z");
    next.putArray("dependsOn").add("a");
    nodes
        .addObject()
        .put("id", "a")
        .put("status", "completed")
        .put("finishedAt", "2026-09-09T06:33:00Z");
    var event =
        event("item/completed", "agentMessage")
            .put("source", "supervisor")
            .put("createdAt", "2026-09-09T14:33:10+08:00");
    item(event).put("phase", "commentary").put("text", "开始开发");
    assertThat(DingTalkExecutionNotice.execution(event, snapshot)).isEmpty();
    event.put("createdAt", "2026-09-09T06:35:00Z");
    assertThat(DingTalkExecutionNotice.execution(event, snapshot)).isEmpty();
    for (String state : new String[] {"countdown", "held"}) {
      snapshot.putObject("pendingAdvance").put("gateId", "gate").put("state", state);
      assertThat(DingTalkExecutionNotice.execution(event, snapshot)).isEmpty();
      event.put("source", "worker");
      assertThat(DingTalkExecutionNotice.execution(event, snapshot)).contains("开始开发");
      event.put("source", "assistant");
      assertThat(DingTalkExecutionNotice.suppressWhileWaiting(event, snapshot)).isFalse();
      event.put("source", "supervisor");
    }
    snapshot.remove("pendingAdvance");
    snapshot.put("advanceMode", "automatic");
    event.put("createdAt", "2026-09-09T06:33:10Z");
    assertThat(DingTalkExecutionNotice.execution(event, snapshot)).isEmpty();
  }

  @Test
  void stepLabelUsesWorkflowNodeContract() {
    var event = event("item/started", "webSearch").put("nodeId", "a");
    var snapshot = json.createObjectNode();
    snapshot.putArray("nodes").addObject().put("id", "a").put("displayName", "资料核对");
    assertThat(DingTalkExecutionNotice.stepLabel(event, snapshot)).isEqualTo("第1步「资料核对」");
  }

  @Test
  void reportsOriginalCommandAndCompletedOutput() {
    var event = event("item/started", "commandExecution");
    item(event).put("command", "secret-command").put("aggregatedOutput", "secret-output");
    item(event).put("cwd", "C:\\work\\project");
    assertThat(DingTalkExecutionNotice.execution(event))
        .contains("工具调用：执行命令 · 开始执行", "secret-command", "C:\\work\\project")
        .doesNotContain("secret-output");
    event.put("type", "appserver.item/completed");
    item(event).put("exitCode", 1);
    assertThat(DingTalkExecutionNotice.execution(event))
        .contains("工具调用：执行命令 · 未成功", "secret-output", "退出码：1");
  }

  @Test
  void showsFileOperationsAndCompletedDiff() {
    var event = event("item/started", "fileChange");
    var change = item(event).putArray("changes").addObject();
    change
        .put("path", "C:\\work\\main.js")
        .put("diff", "--- a/main.js\n+++ b/main.js\n-old\n+new\n+next");
    change.putObject("kind").put("type", "update");
    assertThat(DingTalkExecutionNotice.execution(event))
        .contains("C:\\work\\main.js", "操作：修改")
        .doesNotContain("修改片段");
    event.put("type", "appserver.item/completed");
    assertThat(DingTalkExecutionNotice.execution(event))
        .contains("新增 2 行，删除 1 行", "-old\n+new\n+next");
  }

  @Test
  void showsToolArgumentsAndResultsWithoutMaskingButExcludesImageTransport() {
    var event = event("item/completed", "mcpToolCall");
    item(event).put("tool", "example_tool").put("durationMs", 32);
    item(event)
        .putObject("arguments")
        .put("token", "example-secret")
        .put("url", "http://internal.example/api")
        .put("downloadCode", "image-code");
    var content = item(event).putObject("result").putArray("content");
    content.addObject().put("type", "text").put("text", "完成");
    content.addObject().put("type", "image").put("data", "binary-image");
    assertThat(DingTalkExecutionNotice.execution(event))
        .contains("example-secret", "http://internal.example/api", "完成", "耗时（毫秒）：32")
        .doesNotContain("image-code", "binary-image");
  }

  @Test
  void boundsDetailsAndMarksPreviouslyTruncatedEvents() {
    var event = event("item/completed", "commandExecution");
    item(event).put("aggregatedOutput", "x".repeat(5000));
    ((ObjectNode) event.path("payload")).put("truncated", true);
    assertThat(DingTalkExecutionNotice.execution(event))
        .contains("[内容已截断]", "[原始事件详情已截断]")
        .hasSizeLessThan(4100);
  }

  @Test
  void detailsAreClassifiedByEventStructureInsteadOfMessageText() {
    for (String type :
        java.util.List.of(
            "reasoning",
            "commandExecution",
            "fileChange",
            "webSearch",
            "imageView",
            "imageGeneration",
            "mcpToolCall",
            "dynamicToolCall",
            "collabToolCall",
            "collabAgentToolCall")) {
      for (String method : java.util.List.of("item/started", "item/completed")) {
        assertThat(DingTalkExecutionNotice.isExecutionDetail(event(method, type))).isTrue();
      }
    }
    var progress = event("item/completed", "agentMessage");
    item(progress).put("text", "思考摘要：工具调用：这是正式进度");
    assertThat(DingTalkExecutionNotice.isExecutionDetail(progress)).isTrue();
    assertThat(
            DingTalkExecutionNotice.isExecutionDetail(
                json.createObjectNode().put("type", "chat.assistant.progress")))
        .isTrue();
    assertThat(
            DingTalkExecutionNotice.isExecutionDetail(
                json.createObjectNode().put("type", "chat.assistant.completed")))
        .isFalse();
    assertThat(DingTalkExecutionNotice.isExecutionDetail(event("node.completed", "reasoning")))
        .isFalse();
  }

  @Test
  void onlyPublishesCompletedReadableSummary() {
    var event = event("item/started", "reasoning");
    item(event).putArray("summary").add("先检查输入").addObject().put("text", "再核对结果");
    item(event).putArray("content").add("private raw reasoning");
    assertThat(DingTalkExecutionNotice.execution(event)).isEmpty();
    event.put("type", "appserver.item/completed");
    assertThat(DingTalkExecutionNotice.execution(event)).isEqualTo("思考摘要：\n先检查输入\n\n再核对结果");
    item(event).remove("summary");
    assertThat(DingTalkExecutionNotice.execution(event)).isEmpty();
  }

  @Test
  void ignoresRawDeltasAndAssistantStructuredAnswer() {
    var event = event("item/reasoning/textDelta", "reasoning");
    assertThat(DingTalkExecutionNotice.execution(event)).isEmpty();
    event = event("item/completed", "agentMessage");
    item(event).put("phase", "commentary").put("text", "{\"kind\":\"stop\"}");
    event.put("source", "assistant");
    assertThat(DingTalkExecutionNotice.execution(event)).isEmpty();
  }

  @Test
  void preservesPublicDeliverablesWhileRemovingInternalAndCredentialUrls() {
    String result =
        "报告：[下载](https://files.example.com/reports/report.pdf?version=2#download)\n"
            + "来源 https://www.example.org/docs/start\n"
            + "内部 http://127.0.0.1:8080/workflows/id http://10.0.0.2/data https://gateway.local/a\n"
            + "密钥 https://api.example.com/data?access_token=secret https://user:pass@example.org/data";
    assertThat(DingTalkExecutionNotice.safe(result))
        .contains(
            "[下载](https://files.example.com/reports/report.pdf?version=2#download)",
            "https://www.example.org/docs/start")
        .doesNotContain("127.0.0.1", "10.0.0.2", "gateway.local", "access_token", "user:pass");
  }

  @Test
  void preservesUnixAndWindowsPathsInCardBody() {
    String text = "方案在 C:/work/项目/方案.md 和 /home/user/project/方案.md";
    var payload =
        new ObjectMapper()
            .createObjectNode()
            .put("gateId", "old")
            .put("text", DingTalkExecutionNotice.safe(text));
    var card =
        DingTalkWaitingCard.render("workflow", payload, new ObjectMapper().createObjectNode());
    assertThat(card.get("markdown").toString()).contains(text).doesNotContain("[路径已隐藏]");
  }

  @Test
  void preservesStepNamesInBlockedNotice() {
    String text = "第2步「Task-CoderAgent」遇到阻碍：第1步「Task-PlanAgent」尚未完成";
    assertThat(DingTalkExecutionNotice.safe(text)).isEqualTo(text);
    var snapshot = new ObjectMapper().createObjectNode();
    snapshot.putArray("nodes").addObject().put("id", "plan").put("displayName", "Task-PlanAgent");
    var event = new ObjectMapper().createObjectNode().put("nodeId", "plan");
    assertThat(DingTalkExecutionNotice.stepLabel(event, snapshot)).isEqualTo("第1步「Task-PlanAgent」");
  }

  @Test
  void hidesStandaloneKeysIncludingChineseAndPunctuationBoundaries() {
    assertThat(DingTalkExecutionNotice.safe("sk-test123 密钥sk-test456，`SK-test789`"))
        .isEqualTo("[凭据已隐藏] 密钥[凭据已隐藏]，`[凭据已隐藏]`");
    assertThat(DingTalkExecutionNotice.safe("Bearer sample-token token=sample-secret"))
        .isEqualTo("[凭据已隐藏] token=[已隐藏]");
  }

  @Test
  void preservesFilePathsWhileRemovingInternalLinksAndCredentials() {
    String text =
        "正在读取 C:\\private\\input.png https://internal.example/x token=secret sk-abc123 thread_123";
    assertThat(DingTalkExecutionNotice.safe(text))
        .contains("C:\\private\\input.png")
        .doesNotContain("internal.example", "secret", "sk-abc123", "thread_123");
  }
}
