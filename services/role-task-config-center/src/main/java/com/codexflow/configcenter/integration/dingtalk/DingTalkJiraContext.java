package com.codexflow.configcenter.integration.dingtalk;

import java.net.URI;
import tools.jackson.databind.JsonNode;

/** 卡片共用的正式 Jira 信息，不从正文提取。 */
final class DingTalkJiraContext {
  private DingTalkJiraContext() {}

  static String line(JsonNode context) {
    return line(context, false);
  }

  static String line(JsonNode context, boolean linkIssue) {
    if (context.path("issueKey").asText().isBlank()) return "";
    String name = label(context.path("developerName").asText()).strip();
    String developer =
        switch (context.path("developerStatus").asText()) {
          case "resolved" -> name.isBlank() ? "姓名未提供" : name;
          case "multiple" -> name.isBlank() ? "多人（未提供姓名）" : name + "（多人）";
          case "empty" -> "未填写";
          case "unavailable" -> "获取失败";
          default -> "未获取";
        };
    String key = context.path("issueKey").asText();
    String issue = linkIssue ? issueLink(key, context.path("issueUrl").asText("")) : label(key);
    return "**Jira：" + issue + " ｜ 开发人：" + developer + "**";
  }

  private static String issueLink(String key, String url) {
    if (!key.matches("[A-Z][A-Z0-9_]*-[0-9]+") || url.isBlank()) return label(key);
    try {
      URI uri = URI.create(url);
      if (("https".equalsIgnoreCase(uri.getScheme()) || "http".equalsIgnoreCase(uri.getScheme()))
          && uri.getHost() != null
          && uri.getRawUserInfo() == null
          && uri.getRawQuery() == null
          && uri.getRawFragment() == null
          && uri.getRawPath().endsWith("/browse/" + key)) {
        return "[" + key + "](" + url.replace("(", "%28").replace(")", "%29") + ")";
      }
    } catch (IllegalArgumentException invalidUrl) {
      // 历史地址不可用时仍展示原工单编号。
      return key;
    }
    return key;
  }

  private static String label(String value) {
    return DingTalkExecutionNotice.safe(value).replaceAll("[\\\\\\[\\]()`<>*_\\r\\n]", " ");
  }
}
