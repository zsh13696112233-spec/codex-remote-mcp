package com.codexflow.configcenter.domain;

import com.codexflow.configcenter.dto.RoleSaveRequest;
import com.codexflow.configcenter.dto.RoleSummary;
import com.codexflow.configcenter.dto.SopSaveRequest;
import com.codexflow.configcenter.dto.SopStepRequest;
import com.codexflow.configcenter.dto.SopSummary;
import com.codexflow.configcenter.dto.TaskDefinitionSaveRequest;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.regex.Pattern;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.ApplicationEventPublisher;
import org.springframework.dao.OptimisticLockingFailureException;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import tools.jackson.databind.node.ObjectNode;

/** 管理角色、SOP 和可重复运行任务定义的领域服务。 */
@Service
public class ConfigService {

  private static final Set<String> SUPPORTED_MODELS =
      Set.of("gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.3-astra");
  private static final Set<String> EXECUTOR_TYPES = Set.of("local", "remote");
  private static final Set<String> ADVANCE_MODES = Set.of("automatic", "semi_automatic");
  private static final String JIRA_VALUE_PATTERN =
      "\"(?:\\\\[\"\\\\]|[^\"\\\\])+\"|'(?:\\\\['\\\\]|[^'\\\\])+'|[\\p{L}\\p{N}_-]+";
  private static final Pattern JIRA_VALUE = Pattern.compile(JIRA_VALUE_PATTERN);
  private static final String JIRA_SELECTION_PATTERN =
      "(?:=\\s*(?:"
          + JIRA_VALUE_PATTERN
          + ")|IN\\s*\\(\\s*(?:"
          + JIRA_VALUE_PATTERN
          + ")(?:\\s*,\\s*(?:"
          + JIRA_VALUE_PATTERN
          + "))*\\s*\\))";
  private static final Pattern JIRA_CLAIM_QUERY =
      Pattern.compile(
          "project\\s*=\\s*("
              + JIRA_VALUE_PATTERN
              + ")\\s+AND\\s+status\\s*("
              + JIRA_SELECTION_PATTERN
              + ")\\s+AND\\s+assignee\\s*=\\s*currentUser\\(\\s*\\)"
              + "(?:\\s+AND\\s+\"处理角色\"\\s*("
              + JIRA_SELECTION_PATTERN
              + "))?"
              + "(?:\\s+AND\\s+issuetype\\s*("
              + JIRA_SELECTION_PATTERN
              + "))?",
          Pattern.CASE_INSENSITIVE);
  private static final Set<String> PERMISSION_PROFILES =
      Set.of("read_only", "workspace_write", "auto_review", "full_access");

  private static final String DEFAULT_EXPECTED_OUTPUT = "完成本步骤，并返回清晰、完整且可验证的结果。";

  private final RoleRepository roles;
  private final GroupService groups;
  private final SopRepository sops;
  private final SopStepRepository steps;
  private final TaskDefinitionRepository tasks;
  private final DomainJsonMapper json;
  private final DingTalkTargetDirectory dingtalkTargets;
  private final String defaultModel;
  private final TaskScheduleStore schedules;
  private final ApplicationEventPublisher events;

  /** 注入配置数据访问组件、JSON 映射器和默认模型配置。 */
  ConfigService(
      RoleRepository roles,
      GroupService groups,
      SopRepository sops,
      SopStepRepository steps,
      TaskDefinitionRepository tasks,
      DomainJsonMapper json,
      DingTalkTargetDirectory dingtalkTargets,
      TaskScheduleStore schedules,
      ApplicationEventPublisher events,
      @Value("${codex.default-step-model:gpt-6.1-sol}") String defaultModel) {
    this.roles = roles;
    this.groups = groups;
    this.sops = sops;
    this.steps = steps;
    this.tasks = tasks;
    this.json = json;
    this.dingtalkTargets = dingtalkTargets;
    this.defaultModel = defaultModel;
    this.schedules = schedules;
    this.events = events;
  }

  /** 按可选关键字查询角色列表。 */
  @Transactional(readOnly = true)
  public List<ObjectNode> listRoles(String query) {
    return listRoles(query, "");
  }

  @Transactional(readOnly = true)
  public List<ObjectNode> listRoles(String query, String groupId) {
    GroupService.validateFilter(groupId);
    List<RoleEntity> values;
    if ("unassigned".equals(groupId))
      values =
          roles.findByDeletedFalseAndGroupIdIsNullAndNameContainingIgnoreCaseOrderByCreatedAtDesc(
              normalize(query));
    else if (groupId != null && !groupId.isEmpty())
      values =
          roles.findByDeletedFalseAndGroupIdAndNameContainingIgnoreCaseOrderByCreatedAtDesc(
              groupId, normalize(query));
    else
      values =
          roles.findByDeletedFalseAndNameContainingIgnoreCaseOrderByCreatedAtDesc(normalize(query));
    return values.stream().map(json::role).toList();
  }

  @Transactional(readOnly = true)
  public List<RoleSummary> listRoleSummaries() {
    return roles.findByDeletedFalseOrderByCreatedAtDesc();
  }

  @Transactional(readOnly = true)
  public ObjectNode getRole(String id) {
    return json.role(findRole(id));
  }

  /** 创建角色并返回稳定的 API JSON。 */
  @Transactional
  public ObjectNode createRole(RoleSaveRequest body) {
    groups.lock();
    RoleEntity role = new RoleEntity();
    role.id = newId();
    applyRole(role, body, false);
    return json.role(roles.save(role));
  }

  /** 按乐观锁版本更新角色，避免并发编辑相互覆盖。 */
  @Transactional
  public ObjectNode updateRole(String id, RoleSaveRequest body) {
    groups.lock();
    RoleEntity role = findRole(id);
    if (body.version() == null) {
      throw new IllegalArgumentException("version 必须提供。");
    }
    long expectedVersion = body.version();
    if (role.version != expectedVersion) {
      throw new ConflictFailure("角色已被其他操作修改，请刷新后重试。");
    }
    applyRole(role, body, true);
    try {
      return json.role(roles.saveAndFlush(role));
    } catch (OptimisticLockingFailureException error) {
      throw new ConflictFailure("角色已被其他操作修改，请刷新后重试。");
    }
  }

  /** 软删除未被有效 SOP 步骤引用的角色，同时保留历史 SOP 步骤的外键关系。 */
  @Transactional
  public void deleteRole(String id) {
    groups.lock();
    RoleEntity role = findRole(id);
    if (steps.existsByRoleIdAndSopDeletedFalse(id)) {
      throw new ConflictFailure("角色已被 SOP 引用，只能停用。");
    }
    role.deleted = true;
    role.enabled = false;
    roles.save(role);
  }

  /** 按可选关键字查询 SOP 列表。 */
  @Transactional(readOnly = true)
  public List<ObjectNode> listSops(String query) {
    return listSops(query, "");
  }

  @Transactional(readOnly = true)
  public List<ObjectNode> listSops(String query, String groupId) {
    GroupService.validateFilter(groupId);
    List<SopEntity> values;
    if ("unassigned".equals(groupId))
      values =
          sops.findByDeletedFalseAndGroupIdIsNullAndNameContainingIgnoreCaseOrderByCreatedAtDesc(
              normalize(query));
    else if (groupId != null && !groupId.isEmpty())
      values =
          sops.findByDeletedFalseAndGroupIdAndNameContainingIgnoreCaseOrderByCreatedAtDesc(
              groupId, normalize(query));
    else
      values =
          sops.findByDeletedFalseAndNameContainingIgnoreCaseOrderByCreatedAtDesc(normalize(query));
    var targets = groups.issueSops();
    return values.stream().map(sop -> json.sop(sop).put("autoReceive", targets.test(sop))).toList();
  }

  @Transactional(readOnly = true)
  public List<SopSummary> listSopSummaries() {
    return sops.summaries();
  }

  /** 根据 ID 获取包含完整步骤的 SOP。 */
  @Transactional(readOnly = true)
  public ObjectNode getSop(String id) {
    var sop = findSop(id);
    return json.sop(sop).put("autoReceive", groups.autoReceives(sop));
  }

  /** 创建 SOP 及其全部串行步骤。 */
  @Transactional
  public ObjectNode createSop(SopSaveRequest body) {
    groups.lock();
    SopEntity sop = new SopEntity();
    sop.id = newId();
    applySop(sop, body);
    sop = sops.save(sop);
    events.publishEvent(new JiraCollectionService.TargetsChanged());
    return json.sop(sop).put("autoReceive", false);
  }

  /** 使用请求中的完整步骤集合替换现有 SOP 内容。 */
  @Transactional
  public ObjectNode updateSop(String id, SopSaveRequest body) {
    groups.lock();
    SopEntity sop = findSop(id);
    boolean wasBusiness = "business".equals(sop.projectMode);
    boolean autoReceive = groups.autoReceives(sop);
    boolean wasTarget = sop.acceptsIssues() && sop.projectMode == null;
    String previousGroup = sop.groupId;
    applySop(sop, body);
    if (autoReceive && (!sop.acceptsIssues() || sop.projectMode != null))
      throw new ConflictFailure("自动接单流程使用工单分配的资料，不能手动挂载资料或更改接单方式。");
    if (!sop.acceptsIssues() && tasks.existsBySopIdAndFromIssuePoolTrueAndDeletedFalse(id))
      throw new ConflictFailure("该工作流已关联工单任务，请先更换这些任务的工作流。");
    if (wasBusiness
        && !"business".equals(sop.projectMode)
        && tasks.existsBySopIdAndDeletedFalse(id))
      throw new ConflictFailure("该工作流仍有关联的旧领取任务，不能直接改变其执行方式。");
    events.publishEvent(new JiraCollectionService.TargetsChanged());
    if (wasTarget
        && previousGroup != null
        && (!previousGroup.equals(sop.groupId) || !sop.acceptsIssues() || sop.projectMode != null))
      groups.withdrawIntakeTarget(previousGroup, id, false);
    sop = sops.save(sop);
    return json.sop(sop).put("autoReceive", autoReceive);
  }

  /** 软删除未被有效任务定义引用的 SOP，同时保留历史任务的外键关系。 */
  @Transactional
  public void deleteSop(String id) {
    groups.lock();
    SopEntity sop = findSop(id);
    if (tasks.existsBySopIdAndDeletedFalse(id)) {
      throw new ConflictFailure("SOP 已被任务定义引用，只能停用。");
    }
    events.publishEvent(new JiraCollectionService.TargetsChanged());
    if (sop.groupId != null && sop.acceptsIssues()) {
      if (groups.hasPendingDispatch(id)) throw new ConflictFailure("该流程还有待派发请求，请等待派发结束。");
      groups.withdrawIntakeTarget(sop.groupId, id, true);
    }
    sop.deleted = true;
    sop.enabled = false;
    sops.save(sop);
  }

  /** 查询未软删除且名称匹配的任务定义。 */
  @Transactional(readOnly = true)
  public List<ObjectNode> listTasks(String query) {
    return listTasks(query, "");
  }

  @Transactional(readOnly = true)
  public List<ObjectNode> listTasks(String query, String groupId) {
    GroupService.validateFilter(groupId);
    List<TaskDefinitionEntity> values;
    if ("unassigned".equals(groupId))
      values =
          tasks.findByDeletedFalseAndGroupIdIsNullAndNameContainingIgnoreCaseOrderByCreatedAtDesc(
              normalize(query));
    else if (groupId != null && !groupId.isEmpty())
      values =
          tasks.findByDeletedFalseAndGroupIdAndNameContainingIgnoreCaseOrderByCreatedAtDesc(
              groupId, normalize(query));
    else
      values =
          tasks.findByDeletedFalseAndNameContainingIgnoreCaseOrderByCreatedAtDesc(normalize(query));
    var targets = groups.issueSops();
    return values.stream().map(task -> json.task(task, targets.test(task.sop))).toList();
  }

  private ObjectNode taskView(TaskDefinitionEntity task) {
    return json.task(task, groups.autoReceives(task.sop));
  }

  /** 根据 ID 获取任务定义，历史场景允许读取已软删除记录。 */
  @Transactional(readOnly = true)
  public ObjectNode getTask(String id) {
    return taskView(findTask(id, true));
  }

  /** 创建可重复运行的任务定义。 */
  @Transactional
  public ObjectNode createTask(TaskDefinitionSaveRequest body) {
    return createTask(body, false);
  }

  @Transactional
  public ObjectNode createTask(TaskDefinitionSaveRequest body, boolean fromIssuePool) {
    groups.lock();
    TaskDefinitionEntity task = new TaskDefinitionEntity();
    task.id = newId();
    task.fromIssuePool = fromIssuePool;
    applyTask(task, body);
    return taskView(tasks.save(task));
  }

  /** 更新未软删除的任务定义。 */
  @Transactional
  public ObjectNode updateTask(String id, TaskDefinitionSaveRequest body) {
    groups.lock();
    TaskDefinitionEntity task = findTaskForUpdate(id);
    // 旧任务的领取来源保存在 SOP 上，更换 SOP 前先保留该来源。
    task.fromIssuePool = task.usesIssuePool();
    applyTask(task, body);
    return taskView(tasks.save(task));
  }

  /** 复制任务定义并将副本默认设为停用。 */
  @Transactional
  public ObjectNode copyTask(String id) {
    groups.lock();
    TaskDefinitionEntity source = findTask(id, true);
    TaskDefinitionEntity copy = new TaskDefinitionEntity();
    copy.id = newId();
    groups.require(source.groupId);
    GroupService.same(source.groupId, source.sop.groupId);
    copy.groupId = source.groupId;
    copy.name = source.name + "（副本）";
    copy.objective = source.objective;
    copy.sop = source.sop;
    copy.fromIssuePool = source.usesIssuePool();
    copy.additionalNotes = source.additionalNotes;
    copy.scheduleMode = source.scheduleMode;
    copy.scheduleTime = source.scheduleTime;
    copy.scheduleIntervalMinutes = source.scheduleIntervalMinutes;
    copy.scheduleEnabled = false;
    copy.notifyDingTalk = false;
    copy.blockedNotificationGroupId = source.blockedNotificationGroupId;
    copy.enabled = false;
    return taskView(tasks.save(copy));
  }

  /** 通过设置删除标记和停用标记软删除任务定义。 */
  @Transactional
  public void deleteTask(String id) {
    groups.lock();
    TaskDefinitionEntity task = findTaskForUpdate(id);
    if (task.activeWorkflowId != null || task.dingtalkActiveWorkflowId != null) {
      throw new ConflictFailure("当前任务仍在运行，不能删除任务定义。");
    }
    schedules.disableTask(task.id);
    task.deleted = true;
    task.enabled = false;
    task.scheduleEnabled = false;
    task.nextIntervalAt = null;
    task.dingtalkTarget = null;
    tasks.save(task);
  }

  /** 将角色请求字段应用到实体，并执行名称唯一性检查。 */
  private void applyRole(RoleEntity role, RoleSaveRequest body, boolean updating) {
    String name = body.name().trim();
    requireUniqueRoleName(role.id, body.groupId(), name);
    assignRole(role, body.groupId());
    role.name = name;
    role.duty = body.duty().trim();
    role.enabled = body.enabled() == null ? !updating || role.enabled : body.enabled();
  }

  /** 空值保留执行服务默认或步骤继承语义。 */
  private static String normalizeEffort(String value) {
    if (value == null || value.isBlank()) return null;
    if (!java.util.Set.of("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
        .contains(value)) throw new IllegalArgumentException("思考强度无效。");
    return value;
  }

  /** 将 SOP 请求字段和完整步骤列表应用到聚合根。 */
  private void applySop(SopEntity sop, SopSaveRequest body) {
    assignSop(sop, body.groupId(), false);
    String mode = normalizeNullable(body.dispatchMode());
    if (mode == null)
      mode = normalizeNullable(body.supervisorAgentId()) == null ? "group" : "fixed";
    if (!java.util.Set.of("fixed", "group").contains(mode))
      throw new IllegalArgumentException("调度方式无效。");
    sop.dispatchMode = mode;
    sop.projectProfileId = normalizeNullable(body.projectProfileId());
    sop.projectMode = body.projectMode();
    if (sop.projectProfileId != null && sop.projectMode == null) sop.projectMode = "collector";
    if (sop.projectMode != null) {
      if (!"group".equals(mode)
          || body.jira() != null
          || !java.util.Set.of("standard", "collector", "business").contains(sop.projectMode))
        throw new ConflictFailure("采集资料仅支持分组调度，不能同时设置旧 Jira 领取条件。");
      if (sop.projectProfileId != null) groups.requireProfile(sop.projectProfileId, body.groupId());
      else if ("collector".equals(sop.projectMode)) throw new ConflictFailure("采集并分类需要挂载项目资料。");
      else if ("standard".equals(sop.projectMode)) sop.projectMode = null;
    }
    if (body.jira() != null && !"group".equals(mode))
      throw new IllegalArgumentException("监督机统一领取 Jira 仅支持按组调度。");
    sop.jiraConnectionId = body.jira() == null ? null : body.jira().connectionId();
    if (body.jira() != null) groups.requireJira(sop.jiraConnectionId, body.groupId());
    sop.jiraJql = body.jira() == null ? null : normalizeNullable(body.jira().jql());
    sop.jiraAccount =
        body.jira() == null || body.jira().account() == null ? "" : body.jira().account().trim();
    if (body.jira() != null
        && (sop.jiraJql == null
            || sop.jiraJql.chars().anyMatch(c -> c < 32)
            || sop.jiraAccount.chars().anyMatch(c -> c < 32)))
      throw new IllegalArgumentException("请填写有效的 Jira 查询条件和账号别名。");
    if (sop.jiraJql != null) {
      var query = JIRA_CLAIM_QUERY.matcher(sop.jiraJql);
      if (!query.matches())
        throw new IllegalArgumentException(
            "Jira 领取条件只能指定项目和状态（多个值用 IN），负责人固定为当前 Jira 登录账号，可指定处理角色（多个值用 IN）和工单类型。");
      String project = query.group(1);
      if ((project.startsWith("\"") || project.startsWith("'"))
          && project.substring(1, project.length() - 1).isBlank())
        throw new IllegalArgumentException("请填写 Jira 项目名称。");
      String statusClause = query.group(2).replaceFirst("(?i)^(?:=\\s*|IN\\s*\\(\\s*)", "");
      var statusValues = new java.util.LinkedHashSet<String>();
      var statusMatches = JIRA_VALUE.matcher(statusClause);
      while (statusMatches.find()) {
        String value = statusMatches.group();
        String decoded =
            value.startsWith("\"") || value.startsWith("'")
                ? value.substring(1, value.length() - 1)
                : value;
        if (decoded.isBlank()) throw new IllegalArgumentException("请填写 Jira 状态。");
        statusValues.add(decoded.equals("待办") || decoded.equals("10205") ? "10205" : value);
      }
      String status =
          statusValues.size() == 1
              ? "= " + statusValues.iterator().next()
              : "IN (" + String.join(", ", statusValues) + ")";
      String roles = query.group(3);
      if (roles != null) {
        var values = JIRA_VALUE.matcher(roles);
        while (values.find()) {
          String value = values.group();
          if ((value.startsWith("\"") || value.startsWith("'"))
              && value.substring(1, value.length() - 1).isBlank())
            throw new IllegalArgumentException("处理角色不能为空。");
        }
      }
      String issueType = query.group(4);
      if (issueType != null) {
        var values = JIRA_VALUE.matcher(issueType);
        while (values.find()) {
          String value = values.group();
          if ((value.startsWith("\"") || value.startsWith("'"))
              && value.substring(1, value.length() - 1).isBlank())
            throw new IllegalArgumentException("工单类型不能为空；不限制类型时请省略该条件。");
        }
      }
      sop.jiraJql =
          "project = "
              + project
              + " AND status "
              + status
              + " AND assignee = currentUser() AND \"处理角色\" "
              + (roles == null ? "= \"Planner\"" : roles)
              + (issueType == null ? "" : " AND issuetype " + issueType);
    }
    if ("fixed".equals(mode)) {
      if (normalizeNullable(body.supervisorAgentId()) == null
          || body.steps().stream().anyMatch(step -> normalizeNullable(step.agentId()) == null))
        throw new IllegalArgumentException("固定机器配置必须指定监督机和各步骤执行机。");
      groups.validateMachines(
          body.groupId(),
          body.supervisorAgentId(),
          body.steps().stream().map(SopStepRequest::agentId).toList());
    } else if (normalizeNullable(body.supervisorAgentId()) != null
        || body.steps().stream()
            .anyMatch(
                step ->
                    normalizeNullable(step.agentId()) != null
                        || normalizeNullable(step.workingDirectory()) != null)) {
      throw new IllegalArgumentException("按组调度由平台分配机器和工作目录，请清除固定机器设置。");
    }
    sop.name = body.name().trim();
    sop.description = normalizeNullable(body.description());
    sop.supervisorAgentId = "group".equals(mode) ? "" : body.supervisorAgentId().trim();
    sop.failurePolicy = "stop";
    sop.supervisorTimeoutSec =
        integerInRange(body.supervisorTimeoutSec(), "supervisorTimeoutSec", 7200, 10, 43200);
    sop.advanceMode = normalizeNullable(body.advanceMode());
    if (sop.advanceMode == null) sop.advanceMode = "automatic";
    if (!ADVANCE_MODES.contains(sop.advanceMode)) {
      throw new IllegalArgumentException("advanceMode 只能是 automatic 或 semi_automatic。");
    }
    if (body.dingtalkShowExecutionDetails() != null) {
      sop.dingtalkShowExecutionDetails = body.dingtalkShowExecutionDetails();
    }
    sop.defaultStepModel = normalizeNullable(body.defaultStepModel());
    if (sop.defaultStepModel == null) sop.defaultStepModel = defaultModel;
    validateModel(sop.defaultStepModel);
    sop.defaultStepReasoningEffort = normalizeEffort(body.defaultStepReasoningEffort());
    for (SopStepRequest step : body.steps()) {
      String effort = normalizeEffort(step.reasoningEffortOverride());
      if (effort == null) effort = sop.defaultStepReasoningEffort;
      if (effort != null && "fixed".equals(mode))
        groups.validateEffort(
            step.agentId(),
            normalizeNullable(step.modelOverride()) == null
                ? sop.defaultStepModel
                : normalizeNullable(step.modelOverride()),
            effort);
    }
    if (body.enabled() != null) sop.enabled = body.enabled();
    sop.steps.clear();
    int position = 0;
    for (SopStepRequest rawStep : body.steps()) {
      sop.steps.add(createStep(sop, rawStep, position++));
    }
  }

  /** 根据步骤请求创建一个已关联所属 SOP 和角色的步骤实体。 */
  private SopStepEntity createStep(SopEntity sop, SopStepRequest body, int position) {
    SopStepEntity step = new SopStepEntity();
    step.id = newId();
    step.sop = sop;
    step.positionNo = position;
    step.displayName = body.displayName().trim();
    step.role = findRole(body.roleId().trim());
    GroupService.same(sop.groupId, step.role.groupId);
    step.instruction = body.instruction() == null ? "" : body.instruction().trim();
    if (step.instruction.equals(step.role.duty.trim())) step.instruction = "";
    step.expectedOutput = normalizeNullable(body.expectedOutput());
    if (step.expectedOutput == null) step.expectedOutput = DEFAULT_EXPECTED_OUTPUT;
    step.executorType = normalizeNullable(body.executorType());
    if (step.executorType == null) step.executorType = "local";
    if (!EXECUTOR_TYPES.contains(step.executorType)) {
      throw new IllegalArgumentException("执行位置只能是 local 或 remote。");
    }
    step.agentId = "group".equals(sop.dispatchMode) ? "" : body.agentId().trim();
    step.workingDirectory =
        "group".equals(sop.dispatchMode) ? null : normalizeNullable(body.workingDirectory());
    step.permissionProfile = normalizeNullable(body.permissionProfile());
    if (step.permissionProfile == null) {
      step.permissionProfile =
          Boolean.TRUE.equals(body.writeEnabled()) ? "workspace_write" : "read_only";
    }
    if (!PERMISSION_PROFILES.contains(step.permissionProfile)) {
      throw new IllegalArgumentException(
          "permissionProfile 只能是 read_only、workspace_write、auto_review 或 full_access。");
    }
    step.writeEnabled = !"read_only".equals(step.permissionProfile);
    if (body.writeEnabled() != null && body.writeEnabled() != step.writeEnabled) {
      throw new IllegalArgumentException("permissionProfile 与 writeEnabled 字段矛盾。");
    }
    step.reasoningEffortOverride = normalizeEffort(body.reasoningEffortOverride());
    step.modelOverride = normalizeNullable(body.modelOverride());
    if (step.modelOverride != null) validateModel(step.modelOverride);
    step.timeoutSec = integerInRange(body.timeoutSec(), "timeoutSec", 1800, 10, 7200);
    addTags(step.skills, body.skills());
    addTags(step.mcps, body.mcps());
    return step;
  }

  /** 将任务定义请求字段应用到实体，并解析其关联 SOP。 */
  private void applyTask(TaskDefinitionEntity task, TaskDefinitionSaveRequest body) {
    if (Boolean.TRUE.equals(body.scheduleEnabled()))
      throw new IllegalArgumentException("定时配置已移至定时任务管理，请从新入口创建。");
    assignTask(task, body.groupId(), false);
    task.name = body.name().trim();
    task.objective = body.objective().trim();
    task.sop = findSop(body.sopId().trim());
    GroupService.same(task.groupId, task.sop.groupId);
    if (task.fromIssuePool && !task.sop.acceptsIssues())
      throw new ConflictFailure("工单任务请选择同组未挂载采集资料的分组工作流。");
    task.additionalNotes = normalizeNullable(body.additionalNotes());
    if (body.enabled() != null) task.enabled = body.enabled();
    String targetId = normalizeNullable(body.dingtalkTargetId());
    String currentTargetId = task.dingtalkTarget == null ? null : task.dingtalkTarget.id;
    if (!java.util.Objects.equals(currentTargetId, targetId)) {
      if (task.activeWorkflowId != null || task.dingtalkActiveWorkflowId != null) {
        throw new ConflictFailure("当前钉钉任务仍在运行，不能解除或更换通知对象。");
      }
      task.dingtalkTarget =
          targetId == null ? null : dingtalkTargets.requiredSelectable(targetId, task.id);
    }
    if (body.blockedNotificationGroupId() != null) {
      String blockedGroup = normalizeNullable(body.blockedNotificationGroupId());
      if (blockedGroup != null) {
        var group = dingtalkTargets.requiredSelectable(blockedGroup, task.id);
        if (!"GROUP".equals(group.targetType)) throw new IllegalArgumentException("阻断通知只能选择群聊。");
      }
      task.blockedNotificationGroupId = blockedGroup;
    }
    task.scheduleEnabled = false;
    task.nextIntervalAt = null;
    if (body.notifyDingTalk() != null) task.notifyDingTalk = body.notifyDingTalk();
    if (task.notifyDingTalk) {
      if (task.dingtalkTarget == null) {
        throw new IllegalArgumentException("启用钉钉通知时必须选择钉钉通知对象。");
      }
      task.dingtalkTarget = dingtalkTargets.requiredSelectable(task.dingtalkTarget.id, task.id);
    }
  }

  @Transactional
  public void assignGroups(String kind, List<String> ids, String groupId) {
    if (kind == null || !java.util.Set.of("roles", "sops", "tasks").contains(kind))
      throw new IllegalArgumentException("不支持的归组数据类型。");
    groups.lock();
    groups.require(groupId);
    if (ids == null
        || ids.isEmpty()
        || ids.size() > 200
        || ids.stream().anyMatch(id -> id == null || id.isBlank() || id.length() > 36))
      throw new IllegalArgumentException("请选择 1 至 200 条数据。");
    if ("sops".equals(kind)) events.publishEvent(new JiraCollectionService.TargetsChanged());
    for (String id : ids.stream().distinct().sorted().toList()) {
      switch (kind) {
        case "roles" -> {
          RoleEntity r = findRole(id);
          requireUniqueRoleName(r.id, groupId, r.name);
          assignRole(r, groupId);
          roles.save(r);
        }
        case "sops" -> {
          SopEntity s = findSop(id);
          assignSop(s, groupId, true);
          sops.save(s);
        }
        case "tasks" -> {
          TaskDefinitionEntity t = findTaskForUpdate(id);
          assignTask(t, groupId, true);
          tasks.save(t);
        }
        default -> throw new IllegalArgumentException("不支持的归组数据类型。");
      }
    }
  }

  private void requireUniqueRoleName(String roleId, String groupId, String name) {
    if (roles.existsByDeletedFalseAndGroupIdAndNameIgnoreCaseAndIdNot(groupId, name, roleId)) {
      throw new ConflictFailure("当前分组内角色名称已存在。");
    }
  }

  private void assignRole(RoleEntity r, String id) {
    groups.require(id);
    if (r.groupId != null && !r.groupId.equals(id) && steps.existsByRoleIdAndSopDeletedFalse(r.id))
      throw new ConflictFailure("角色已被有效 SOP 引用，请先解除引用后再改组。");
    if (r.groupId == null
        && groups.count(
                "SELECT COUNT(*) FROM codex_sop_steps n JOIN codex_sop_sops s ON s.id=n.sop_id WHERE n.role_id=? AND s.deleted=FALSE AND s.group_id IS NOT NULL AND s.group_id<>?",
                r.id,
                id)
            > 0) throw new ConflictFailure("角色存在其他分组的 SOP 引用。");
    r.groupId = id;
  }

  private void assignSop(SopEntity s, String id, boolean validateExisting) {
    if (s.groupId != null && !s.groupId.equals(id) && groups.autoReceives(s))
      throw new ConflictFailure("自动接单流程不能更改所属分组。");
    if (validateExisting && s.projectProfileId != null)
      groups.requireProfile(s.projectProfileId, id);
    if (validateExisting && s.jiraConnectionId != null) groups.requireJira(s.jiraConnectionId, id);
    groups.require(id);
    if (s.groupId != null && !s.groupId.equals(id) && tasks.existsBySopIdAndDeletedFalse(s.id))
      throw new ConflictFailure("SOP 已被有效任务引用，请先解除引用后再改组。");
    if (validateExisting) {
      for (SopStepEntity step : s.steps) GroupService.same(id, step.role.groupId);
      if (s.groupId != null && !s.groupId.equals(id) && s.acceptsIssues() && s.projectMode == null)
        groups.withdrawIntakeTarget(s.groupId, s.id, false);
      if ("fixed".equals(s.dispatchMode))
        groups.validateMachines(
            id, s.supervisorAgentId, s.steps.stream().map(n -> n.agentId).toList());
    }
    s.groupId = id;
  }

  private void assignTask(TaskDefinitionEntity t, String id, boolean validateExisting) {
    groups.require(id);
    boolean changed = !java.util.Objects.equals(t.groupId, id);
    if (changed && (t.activeWorkflowId != null || t.dingtalkActiveWorkflowId != null))
      throw new ConflictFailure("任务仍在运行，暂时不能归组或改组。");
    if (t.groupId != null
        && changed
        && groups.count(
                "SELECT COUNT(*) FROM codex_task_schedules WHERE task_definition_id=?", t.id)
            > 0) throw new ConflictFailure("任务存在定时规则，请先删除规则后再改组。");
    if (validateExisting) GroupService.same(id, t.sop.groupId);
    if (t.groupId == null && changed) schedules.resetAfterGrouping(t.id);
    t.groupId = id;
  }

  /** 根据 ID 查询角色，不存在时抛出领域未找到异常。 */
  private RoleEntity findRole(String id) {
    RoleEntity role = roles.findById(id).orElseThrow(() -> new NotFoundFailure("找不到角色：" + id));
    if (role.deleted) {
      throw new NotFoundFailure("找不到角色：" + id);
    }
    return role;
  }

  /** 根据 ID 查询 SOP，不存在时抛出领域未找到异常。 */
  private SopEntity findSop(String id) {
    SopEntity sop = sops.findById(id).orElseThrow(() -> new NotFoundFailure("找不到 SOP：" + id));
    if (sop.deleted) {
      throw new NotFoundFailure("找不到 SOP：" + id);
    }
    return sop;
  }

  /** 根据 ID 查询任务定义，并按调用场景决定是否接受软删除记录。 */
  private TaskDefinitionEntity findTask(String id, boolean includeDeleted) {
    TaskDefinitionEntity task =
        tasks.findById(id).orElseThrow(() -> new NotFoundFailure("找不到任务定义：" + id));
    if (task.deleted && !includeDeleted) {
      throw new NotFoundFailure("找不到任务定义：" + id);
    }
    return task;
  }

  /** 锁定未删除任务定义，避免配置保存覆盖并发写入的运行槽或定时领取日期。 */
  private TaskDefinitionEntity findTaskForUpdate(String id) {
    TaskDefinitionEntity task =
        tasks.findForUpdate(id).orElseThrow(() -> new NotFoundFailure("找不到任务定义：" + id));
    if (task.deleted) throw new NotFoundFailure("找不到任务定义：" + id);
    return task;
  }

  /** 生成不带大括号的随机 UUID 字符串。 */
  private static String newId() {
    return UUID.randomUUID().toString();
  }

  /** 将可空查询文本转换为去除首尾空白的字符串。 */
  private static String normalize(String value) {
    return value == null ? "" : value.trim();
  }

  /** 将可空文本去除首尾空白，并把空字符串转换为 {@code null}。 */
  private static String normalizeNullable(String value) {
    if (value == null) return null;
    String normalized = value.trim();
    return normalized.isEmpty() ? null : normalized;
  }

  /** 返回请求整数或默认值，并校验其是否位于允许区间。 */
  private static int integerInRange(
      Integer requestedValue, String field, int defaultValue, int min, int max) {
    int value = requestedValue == null ? defaultValue : requestedValue;
    if (value < min || value > max) {
      throw new IllegalArgumentException(field + " 必须在 " + min + " 到 " + max + " 之间。");
    }
    return value;
  }

  /** 校验模型标识是否在系统支持列表中。 */
  private static void validateModel(String model) {
    if (!SUPPORTED_MODELS.contains(model)) {
      throw new IllegalArgumentException("不支持的模型：" + model);
    }
  }

  /** 将非空标签清理后加入目标集合，自动去除重复值。 */
  private static void addTags(Set<String> target, Set<String> values) {
    if (values == null) return;
    values.forEach(
        value -> {
          String tag = value == null ? "" : value.trim();
          if (!tag.isEmpty()) target.add(tag);
        });
  }
}
