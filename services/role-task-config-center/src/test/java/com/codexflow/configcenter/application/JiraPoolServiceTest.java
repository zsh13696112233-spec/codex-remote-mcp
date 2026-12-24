package com.codexflow.configcenter.application;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

import com.codexflow.configcenter.client.GatewayClient;
import com.codexflow.configcenter.client.GatewayFailure;
import com.codexflow.configcenter.domain.*;
import java.time.LocalDate;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.node.JsonNodeFactory;
import tools.jackson.databind.node.ObjectNode;

class JiraPoolServiceTest {
  private final JiraRequestStore requests = mock(JiraRequestStore.class);
  private final GatewayClient gateway = mock(GatewayClient.class);
  private final WorkflowRunService workflows = mock(WorkflowRunService.class);
  private final WorkflowRunStore runs = mock(WorkflowRunStore.class);
  private final JiraPoolService service = new JiraPoolService(requests, gateway, workflows, runs);

  private ObjectNode node() {
    return JsonNodeFactory.instance.objectNode();
  }

  private ObjectNode setup(int pending) {
    var request = node().put("source", "web").put("taskDefinitionId", "task");
    request.set("spec", node());
    when(requests.status("r")).thenReturn(request);
    when(gateway.post(eq("/jira-collections"), any()))
        .thenReturn(node().put("state", "ready").put("pending", pending));
    return request;
  }

  @Test
  void removeIssueChecksScopeAndReportsOccupiedIssue() {
    var group = java.util.UUID.randomUUID().toString();
    var sop = java.util.UUID.randomUUID().toString();
    assertThrows(IllegalArgumentException.class, () -> service.removeIssue(1, "", sop));
    verifyNoInteractions(gateway);
    service.removeIssue(42, group, sop);
    verify(gateway).delete("/jira-pool/42?groupId=" + group + "&sopId=" + sop);
    when(gateway.delete(anyString())).thenThrow(new GatewayFailure(409, "internal"));
    assertThrows(ConflictFailure.class, () -> service.removeIssue(42, group, ""));
  }

  @Test
  void numberedPagesAreForwardedWithoutChangingFilters() {
    when(gateway.get(anyString()))
        .thenReturn(node().put("total", 61).put("page", 2).put("pageSize", 20));
    when(requests.scheduleOverview("")).thenReturn(JsonNodeFactory.instance.arrayNode());
    var result =
        service.board(
            "",
            null,
            "TEST",
            "任务",
            "pending",
            "",
            new JiraPagination(2, 20),
            new JiraPagination(3, 50),
            false);
    assertEquals(61, result.path("total").asInt());
    verify(gateway)
        .get(
            "/jira-pool?groupId=&project=TEST&task=%E4%BB%BB%E5%8A%A1&state=pending&page=2&pageSize=20&collectionPage=3&collectionPageSize=50");
    service.statistics(
        "", "TEST", "passed", "A&B", null, true, "", new JiraPagination(3, 100), true, null, null);
    verify(gateway)
        .get(
            "/jira-statistics/items?groupId=&project=TEST&category=passed&developer=A%26B&page=3&pageSize=100&bySop=true");
  }

  @Test
  void datesApplyToSummaryAndDetailsAndMustBeOrdered() {
    when(gateway.get(anyString())).thenReturn(node());
    var start = LocalDate.of(2026, 12, 18);
    var end = start.plusDays(2);
    var page = new JiraPagination(null, 50);
    service.statistics("", "", "", "", null, false, "", page, false, start, end);
    service.statistics("", "", "", "", null, true, "", page, true, start, end);
    String query = "?groupId=&project=&category=&developer=";
    String dates = "&startDate=2026-12-18&endDate=2026-12-20";
    verify(gateway).get("/jira-statistics" + query + dates);
    verify(gateway).get("/jira-statistics/items" + query + "&bySop=true" + dates);
    assertThrows(
        IllegalArgumentException.class,
        () -> service.statistics("", "", "", "", null, false, "", page, false, end, start));
    assertThrows(
        IllegalArgumentException.class,
        () -> service.statistics("", "", "", "", null, false, "", page, false, null, end));
    verifyNoMoreInteractions(gateway);
  }

  @Test
  void boardAndStatisticsUseConfiguredOptionsInsteadOfGatewayHistory() {
    var options = JsonNodeFactory.instance.arrayNode();
    options.addObject().put("sopId", "configured").put("sopName", "当前名称");
    when(requests.sopOptions("group")).thenReturn(options);
    when(gateway.get(anyString()))
        .thenAnswer(
            invocation -> {
              var result = node();
              result.putArray("sops").addObject().put("sopId", "deleted-history");
              return result;
            });
    assertEquals(options, service.board("group", null, "", "", "").path("sops"));
    assertEquals(options, service.statistics("group", "", "", "", null, false).path("sops"));
    assertEquals(options, service.statistics("group", "", "", "", null, true).path("sops"));
  }

  @Test
  void firstGroupVisitSelectsSingleConfiguredSopBeforeGatewayQuery() {
    String sop = java.util.UUID.randomUUID().toString();
    var options = JsonNodeFactory.instance.arrayNode();
    options.addObject().put("sopId", sop);
    when(requests.sopOptions("group")).thenReturn(options);
    when(gateway.get(anyString())).thenAnswer(invocation -> node());
    var page = new JiraPagination(3, 20);
    var first = service.board("group", null, "", "", "", "", page, page, true);
    assertEquals(sop, first.path("effectiveSopId").asText());
    verify(gateway)
        .get(
            "/jira-pool?groupId=group&project=&task=&state=&sopId="
                + sop
                + "&page=1&pageSize=20&collectionPage=1&collectionPageSize=20");

    var explicitAll = service.board("group", null, "", "", "", "", page, page, false);
    assertEquals("", explicitAll.path("effectiveSopId").asText());
    verify(gateway)
        .get(
            "/jira-pool?groupId=group&project=&task=&state="
                + "&page=3&pageSize=20&collectionPage=3&collectionPageSize=20");
    var poolOnly = service.board("group", null, "", "", "", "", page, null, true);
    assertEquals(sop, poolOnly.path("effectiveSopId").asText());
    verify(gateway)
        .get(
            "/jira-pool?groupId=group&project=&task=&state=&sopId="
                + sop
                + "&page=1&pageSize=20&includeCollections=false");
    verifyNoMoreInteractions(gateway);
  }

  @Test
  void historyIncludesConfiguredFiltersWithoutReadingThePool() {
    var page = new JiraPagination(1, 10);
    var options = JsonNodeFactory.instance.arrayNode();
    options.addObject().put("sopId", "configured");
    when(requests.sopOptions("group")).thenReturn(options);
    when(workflows.jiraRuns("group", null, "", page)).thenReturn(node());
    assertEquals(options, service.history("group", null, "", page).path("sops"));
    verifyNoInteractions(gateway);
  }

  @Test
  void collectionsForwardViewAndFiltersAndReturnConfiguredSops() {
    var sop = java.util.UUID.randomUUID().toString();
    var options = JsonNodeFactory.instance.arrayNode();
    when(requests.sopOptions("group")).thenReturn(options);
    when(gateway.get(anyString())).thenAnswer(invocation -> node());
    for (String kind : java.util.List.of("poll", "dispatch")) {
      var result = service.collections("group", sop, kind, new JiraPagination(2, 20));
      assertEquals(options, result.path("sops"));
      verify(gateway)
          .get(
              "/jira-collections?groupId=group&sopId="
                  + sop
                  + "&kind="
                  + kind
                  + "&page=2&pageSize=20");
    }
    org.junit.jupiter.api.Assertions.assertThrows(
        IllegalArgumentException.class,
        () -> service.collections("group", sop, "invalid", new JiraPagination(1, 10)));
  }

  @Test
  void invalidPaginationIsRejected() {
    org.junit.jupiter.api.Assertions.assertThrows(
        IllegalArgumentException.class, () -> new JiraPagination(0, 20));
    org.junit.jupiter.api.Assertions.assertThrows(
        IllegalArgumentException.class, () -> new JiraPagination(1, 101));
    org.junit.jupiter.api.Assertions.assertThrows(
        IllegalArgumentException.class, () -> new JiraPagination(1, 20).query(5L));
  }

  @Test
  void statisticsEncodesFiltersAndLinksSelectedResultOnly() {
    var result = node();
    result.putArray("items").addObject().put("workflowId", "final");
    when(gateway.get(
            "/jira-statistics/items?groupId=&project=TEST&category=passed&developer=A%26B&before=7"))
        .thenReturn(result);
    when(runs.monitorUrl("final")).thenReturn("/monitor?workflowId=final");
    var actual = service.statistics("", "TEST", "passed", "A&B", 7L, true);
    assertEquals(
        "/monitor?workflowId=final", actual.path("items").get(0).path("monitorUrl").asText());
    verify(requests).sopOptions("");
    verifyNoInteractions(workflows);
  }

  @Test
  void boardAddsMonitorLinksForEveryHistoricalExecutionEvenWhenQueuedAgain() {
    var result = node();
    var group = result.putObject("groupOverview").putArray("groups").addObject();
    var active = group.putArray("runs").addObject().put("workflowId", "active");
    when(runs.monitorUrl("active")).thenReturn("/monitor?workflowId=active");
    var item = result.putArray("items").addObject();
    item.putNull("workflow_id");
    var executions = item.putArray("executions");
    executions.addObject().put("workflowId", "first").put("reason", "首次阻断");
    executions.addObject().put("workflowId", "retry").put("reworkNumber", 1);
    when(gateway.get("/jira-pool?groupId=&project=&task=&state=")).thenReturn(result);
    when(runs.monitorUrl("first")).thenReturn("/monitor?workflowId=first");
    when(runs.monitorUrl("retry")).thenReturn("/monitor?workflowId=retry");
    when(requests.scheduleOverview("")).thenReturn(JsonNodeFactory.instance.arrayNode());

    var board = service.board("", null, "", "", "");

    assertEquals("/monitor?workflowId=active", active.path("monitorUrl").asText());
    assertEquals(
        "/monitor?workflowId=first",
        board.path("items").get(0).path("executions").get(0).path("monitorUrl").asText());
    assertEquals(
        "/monitor?workflowId=retry",
        board.path("items").get(0).path("executions").get(1).path("monitorUrl").asText());
    assertEquals(
        "首次阻断", board.path("items").get(0).path("executions").get(0).path("reason").asText());
  }

  @Test
  void continuousFailuresWarnOncePerRequestAndWarnAgainAfterRecovery() {
    var logger =
        (ch.qos.logback.classic.Logger) org.slf4j.LoggerFactory.getLogger(JiraPoolService.class);
    var appender =
        new ch.qos.logback.core.read.ListAppender<ch.qos.logback.classic.spi.ILoggingEvent>();
    appender.start();
    logger.addAppender(appender);
    try {
      var request = setup(0);
      var error = new IllegalStateException("private details");
      when(requests.status("r"))
          .thenThrow(error)
          .thenThrow(error)
          .thenReturn(request)
          .thenThrow(error);
      when(requests.status("other")).thenThrow(error);
      service.advance("r");
      service.advance("r");
      assertEquals(1, appender.list.size());
      service.advance("other");
      assertEquals(2, appender.list.size());
      service.advance("r");
      service.advance("r");
      assertEquals(3, appender.list.size());
      verify(requests, times(4)).status("r");
      verify(requests).state("r", "empty", "没有待分配工单。");
      for (var event : appender.list) {
        org.junit.jupiter.api.Assertions.assertFalse(
            event.getFormattedMessage().contains("private details"));
      }
    } finally {
      logger.detachAppender(appender);
      appender.stop();
    }
  }

  @Test
  void wakeupSkipsRequestAlreadyAdvancedByScan() {
    setup(0).put("state", "waiting");
    try {
      service.onEnqueued(new JiraRequestStore.Enqueued("r"));
      service.tick();
      // 同一个执行线程开始扫描时，前面的唤醒已处理完毕。
      verify(requests, timeout(3000)).pending();
      verify(requests).status("r");
      verifyNoInteractions(gateway);
    } finally {
      service.close();
    }
  }

  @Test
  void scanPicksUpRequestWhenWakeupQueueWasFull() {
    var request = setup(0).put("state", "pending");
    var release = new java.util.concurrent.CountDownLatch(1);
    when(requests.status("first"))
        .thenAnswer(
            call -> {
              release.await();
              return request;
            });
    when(requests.status("second")).thenReturn(request);
    when(requests.pending()).thenReturn(java.util.List.of("r"));
    try {
      service.onEnqueued(new JiraRequestStore.Enqueued("first"));
      service.onEnqueued(new JiraRequestStore.Enqueued("second"));
      service.onEnqueued(new JiraRequestStore.Enqueued("r"));
      release.countDown();
      verify(requests, timeout(3000)).state(eq("second"), eq("empty"), anyString());
      verify(requests, never()).status("r");
      service.tick();
      verify(requests, timeout(3000)).state(eq("r"), eq("empty"), anyString());
    } finally {
      release.countDown();
      service.close();
    }
  }

  @Test
  void noIssuesDoesNotCreateRun() {
    setup(0);
    service.advance("r");
    verify(requests).state("r", "empty", "没有待分配工单。");
    verify(requests, never()).prepare(any(), any(), any());
    verifyNoInteractions(workflows);
  }

  @Test
  void waitsForCapacityBeforeReservation() {
    setup(2);
    when(gateway.post(eq("/jira-capacity"), any())).thenReturn(node().put("capacity", 0));
    service.advance("r");
    verify(requests).state(eq("r"), eq("waiting"), anyString());
    verify(requests, never()).reservation(any());
  }

  @Test
  void capacityUsesCandidateProfileWithoutMutatingTheQueuedRequest() {
    var request = setup(1);
    var spec = (ObjectNode) request.path("spec");
    spec.putObject("jira").put("source", "sop").putNull("defaultProfileId");
    var card = node().put("revision", "rev").put("workingDirectory", "D:/client");
    when(gateway.post(eq("/jira-collections"), any()))
        .thenReturn(node().put("state", "ready").put("pending", 1).set("projectProfile", card));
    when(gateway.post(eq("/jira-capacity"), any())).thenReturn(node().put("capacity", 0));
    service.advance("r");
    verify(gateway)
        .post(
            eq("/jira-capacity"),
            argThat(
                value ->
                    card.equals(value.path("projectProfile"))
                        && "rev".equals(value.at("/jira/connectionId").asText())));
    assertEquals(false, spec.has("projectProfile"));
    verify(requests, never()).reservation(any());
  }

  @Test
  void scheduledIssueWithCapacityIsReservedAndSubmittedDirectly() {
    setup(1).put("source", "schedule");
    when(gateway.post(eq("/jira-capacity"), any())).thenReturn(node().put("capacity", 1));
    when(requests.reservation("r")).thenReturn("reservation");
    when(gateway.post(eq("/jira-reservations"), any()))
        .thenReturn(node().set("reservation", node().put("issueKey", "TEST-1")));
    when(gateway.get("/jira-collections/r")).thenReturn(node().put("pending", 0));
    var prepared =
        new TaskLaunchStore.LaunchReservation("task", new PreparedRun("run", node()), false);
    when(requests.prepare(eq("r"), eq("task"), any())).thenReturn(prepared);
    service.advance("r");
    verify(requests).collectionReady("r");
    verify(workflows).submitReservation(eq(prepared), eq("schedule"), anyString());
    verify(requests).dispatched("r", false);
    verify(gateway).post(eq("/jira-collections"), any());
    verify(gateway).post(eq("/jira-capacity"), any());
    verify(gateway).post(eq("/jira-reservations"), any());
    verify(gateway).get("/jira-collections/r");
    verifyNoMoreInteractions(gateway);
  }

  @Test
  void windowFillsThreeSlotsInOneScanAndChecksEachReservation() {
    setup(8).put("source", "schedule").put("windowEndsAt", "2031-01-01T04:00:00Z");
    when(gateway.post(eq("/jira-capacity"), any()))
        .thenReturn(
            node().put("capacity", 3), node().put("capacity", 2), node().put("capacity", 1));
    when(requests.reservation("r")).thenReturn("res1", "res2", "res3");
    when(gateway.post(eq("/jira-reservations"), any()))
        .thenReturn(node().set("reservation", node()));
    when(gateway.get("/jira-collections/r")).thenReturn(node().put("pending", 5));
    when(requests.prepare(eq("r"), eq("task"), any()))
        .thenReturn(
            new TaskLaunchStore.LaunchReservation("task", new PreparedRun("run", node()), false));
    service.advance("r");
    verify(requests, times(3)).validate("r", "task");
    verify(requests, times(3)).dispatched("r", true);
    verify(workflows, times(3)).submitReservation(any(), eq("schedule"), anyString());
  }

  @Test
  void unknownVerificationDoesNotLoseLastReservedIssue() {
    setup(0).put("reservationId", "reservation");
    when(requests.reservation("r")).thenReturn("reservation");
    when(gateway.post(eq("/jira-reservations"), any()))
        .thenReturn(node().putNull("reservation").put("state", "waiting_verification"));
    when(gateway.get("/jira-collections/r")).thenReturn(node().put("pending", 0));
    service.advance("r");
    verify(requests).state(eq("r"), eq("waiting"), anyString());
    verify(requests, never()).prepare(any(), any(), any());
  }

  @Test
  void existingRunWaitingForSubmissionKeepsReservation() {
    var request = setup(0).put("reservationId", "reservation").put("workflowId", "run");
    when(requests.reservation("r")).thenReturn("reservation");
    when(gateway.post(eq("/jira-reservations"), any()))
        .thenReturn(node().set("reservation", node()));
    var prepared =
        new TaskLaunchStore.LaunchReservation("task", new PreparedRun("run", node()), false);
    when(requests.prepare(eq("r"), eq("task"), any())).thenReturn(prepared);
    when(workflows.submitPrepared(any())).thenThrow(new ConflictFailure("等待历史升级登记"));
    when(runs.runStatus("run")).thenReturn("submitting");
    service.advance("r");
    verify(gateway, never()).delete(any());
    verify(requests).state(eq("r"), eq("dispatching"), anyString());
  }
}
