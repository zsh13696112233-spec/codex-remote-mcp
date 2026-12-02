package com.codexflow.configcenter.integration.dingtalk;

import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

import com.codexflow.configcenter.domain.DingTalkTaskBindingDirectory;
import com.codexflow.configcenter.domain.PreparedRun;
import java.util.Optional;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.ObjectMapper;

class DingTalkProactiveNotificationServiceTest {
  @Test
  void onlyScheduledStartUsesMonitorButton() {
    var json = new ObjectMapper();
    var store = mock(DingTalkStore.class);
    var service =
        new DingTalkProactiveNotificationService(
            mock(DingTalkSettingsStore.class), mock(DingTalkTaskBindingDirectory.class), store);
    var run = new PreparedRun("run", json.createObjectNode().put("name", "任务"));
    for (String source : new String[] {"schedule", "web"}) {
      when(store.binding("run"))
          .thenReturn(
              Optional.of(
                  new DingTalkModels.Binding(
                      "run", "group", "GROUP", "group", "群", null, source, "active", 0, null,
                      false)));
      service.submitted(run, "已启动。");
    }
    verify(store).enqueueScheduledStart("run", "工作流编号：run\n任务：已启动。");
    verify(store).enqueueText("proactive-start:run", "run", "group", null, "工作流编号：run\n任务：已启动。");
  }

  @Test
  void scheduledAndWebNotificationsIncludeFrozenJiraTitle() {
    var json = new ObjectMapper();
    var store = mock(DingTalkStore.class);
    var service =
        new DingTalkProactiveNotificationService(
            mock(DingTalkSettingsStore.class), mock(DingTalkTaskBindingDirectory.class), store);
    var run =
        new PreparedRun(
            "run", json.createObjectNode().put("name", "调度测试").put("sopName", "需求 *初审*"));
    var issue =
        json.createObjectNode()
            .put("issueKey", "TEST-1")
            .put("title", "修复 *筛选* 异常")
            .put("server", "http://jira.internal")
            .put("accountId", "private-account");
    issue.putObject("people").put("assignee", "经办甲").putArray("developers").add("开发乙");
    run.payload().set("jiraReservation", issue);
    for (String source : new String[] {"schedule", "web"}) {
      when(store.binding("run"))
          .thenReturn(
              Optional.of(
                  new DingTalkModels.Binding(
                      "run", "group", "GROUP", "group", "群", null, source, "active", 0, null,
                      false)));
      service.submitted(run, "已领取 Jira 工单并启动任务。");
    }
    String text =
        "工作流编号：run\n调度测试：已领取 Jira 工单并启动任务。\nJira：TEST-1\n工单标题：修复 *筛选* 异常\n开发人：开发乙\n负责人：经办甲";
    verify(store)
        .enqueueScheduledStart(
            "run",
            "**Jira：TEST-1 · 已领取并启动**\n工单标题：修复 \\*筛选\\* 异常\n任务：调度测试\nSOP：需求 \\*初审\\*\n开发人：开发乙\n经办人：经办甲\n工作流编号：run");
    verify(store).enqueueText("proactive-start:run", "run", "group", null, text);
  }
}
