package com.codexflow.configcenter.dto;

import java.time.Instant;

/** 角色列表行，只查询展示字段。 */
public record RoleSummary(
    String id, String name, boolean enabled, String groupId, Instant updatedAt) {}
