package com.codexflow.configcenter.dto;

import java.time.Instant;

/** 工作流选择器和管理列表所需字段。 */
public record SopSummary(
    String id, String name, boolean enabled, String groupId, Instant updatedAt, int stepCount) {}
