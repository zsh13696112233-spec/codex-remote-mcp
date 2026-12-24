package com.codexflow.configcenter.domain;

import java.util.Optional;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/** 任务定义与钉钉通知对象的一对一绑定；任务运行占用统一由 TaskLaunchStore 管理。 */
@Service
public class DingTalkTaskBindingDirectory {

  private final TaskDefinitionRepository tasks;
  private final TaskLaunchStore taskLaunches;
  private final GroupService groups;

  DingTalkTaskBindingDirectory(
      TaskDefinitionRepository tasks, TaskLaunchStore taskLaunches, GroupService groups) {
    this.groups = groups;
    this.tasks = tasks;
    this.taskLaunches = taskLaunches;
  }

  @Transactional
  public StartRoute reserveStart(String clientId, String targetType, String externalId) {
    Optional<TaskDefinitionEntity> candidate =
        tasks.findDingTalkBindingForUpdate(clientId, targetType, externalId);
    if (candidate.isEmpty()) return new StartRoute("unauthorized", null, null, null, null);
    TaskDefinitionEntity task = candidate.get();
    validateStartable(task, clientId);
    String active = taskLaunches.activeWorkflowId(task.id).orElse(null);
    if (active != null) return new StartRoute("busy", task.id, active, view(task), null);
    PreparedRun prepared = taskLaunches.reserveLatest(task.id, "dingtalk").prepared();
    task.dingtalkActiveWorkflowId = prepared.workflowId();
    tasks.saveAndFlush(task);
    return new StartRoute("started", task.id, prepared.workflowId(), view(task), prepared);
  }

  @Transactional(readOnly = true)
  public String jiraTaskNamed(String name) {
    var matches =
        tasks.findNamedCandidates(name.trim()).stream()
            .filter(t -> t.getName().equals(name.trim()))
            .toList();
    if (matches.size() != 1) return null;
    var task = tasks.findById(matches.get(0).getId()).orElseThrow();
    if (task.deleted || !task.enabled || task.sop.deleted || !task.sop.enabled)
      throw new ConflictFailure("任务或 SOP 已停用。");
    return task.consumesIssues() || groups.autoReceives(task.sop) ? task.id : null;
  }

  @Transactional
  public StartRoute reserveNamed(String name) {
    var matches =
        tasks.findNamedCandidates(name.trim()).stream()
            .filter(task -> task.getName().equals(name.trim()))
            .toList();
    if (matches.isEmpty()) throw new NotFoundFailure("找不到任务定义，请发送完整任务名称或工作流编号加问题。");
    if (matches.size() != 1) throw new ConflictFailure("任务定义名称重复，请联系管理员调整名称。");
    TaskDefinitionEntity task = requiredForUpdate(matches.get(0).getId());
    if (!task.name.equals(name.trim())) throw new ConflictFailure("任务名称已变化，请重新发送。");
    if (task.deleted || !task.enabled || task.sop.deleted || !task.sop.enabled) {
      throw new ConflictFailure("任务定义或所选 SOP 已停用或删除。");
    }
    String active = taskLaunches.activeWorkflowId(task.id).orElse(null);
    if (active != null) return new StartRoute("busy", task.id, active, null, null);
    PreparedRun prepared = taskLaunches.reserveLatest(task.id, "dingtalk").prepared();
    task.dingtalkActiveWorkflowId = prepared.workflowId();
    tasks.saveAndFlush(task);
    return new StartRoute("started", task.id, prepared.workflowId(), null, prepared);
  }

  @Transactional(readOnly = true)
  public Optional<ActiveRoute> active(String clientId, String targetType, String externalId) {
    return tasks
        .findDingTalkBinding(clientId, targetType, externalId)
        .filter(task -> task.dingtalkActiveWorkflowId != null)
        .map(task -> new ActiveRoute(task.id, task.dingtalkActiveWorkflowId));
  }

  @Transactional
  public Optional<String> acquireForRestart(String taskId, String workflowId) {
    TaskDefinitionEntity task = requiredForUpdate(taskId);
    Optional<String> busy = taskLaunches.acquireExisting(taskId, workflowId);
    if (busy.isPresent()) return busy;
    task.dingtalkActiveWorkflowId = workflowId;
    return Optional.empty();
  }

  /** 为网页或定时启动占用钉钉通知槽，并返回冻结目标。 */
  @Transactional
  public DingTalkTargetDirectory.TargetView reserveProactive(
      String taskId, String workflowId, String clientId) {
    TaskDefinitionEntity task = requiredForUpdate(taskId);
    validateStartable(task, clientId);
    // 批量运行的通知按 workflowId 绑定，不覆盖用户聊天的单项任务路由。
    if (taskLaunches.isParallelRun(taskId, workflowId)) return view(task);
    if (!workflowId.equals(task.activeWorkflowId)) {
      throw new ConflictFailure("当前任务运行状态已变化，请稍后重试。");
    }
    if (task.dingtalkActiveWorkflowId != null
        && !workflowId.equals(task.dingtalkActiveWorkflowId)) {
      throw new ConflictFailure("当前任务已有钉钉通知运行，请等待完成后再次运行。");
    }
    task.dingtalkActiveWorkflowId = workflowId;
    return view(task);
  }

  /** 校验任务当前绑定的通知对象可用于指定钉钉应用。 */
  @Transactional(readOnly = true)
  public void validateProactive(String taskId, String clientId) {
    TaskDefinitionEntity task =
        tasks.findById(taskId).orElseThrow(() -> new NotFoundFailure("找不到任务定义：" + taskId));
    validateStartable(task, clientId);
  }

  @Transactional
  public boolean reconcile(String taskId, String workflowId, boolean active) {
    if (active) return acquireForRestart(taskId, workflowId).isEmpty();
    taskLaunches.release(workflowId);
    return true;
  }

  @Transactional(readOnly = true)
  public boolean hasActive(String clientId) {
    return tasks.existsActiveDingTalkBinding(clientId);
  }

  /** 清理由网关确认已结束、但本地尚未来得及释放的任务占用。 */
  @Transactional
  public void releaseFinished(String workflowId) {
    taskLaunches.release(workflowId);
  }

  private TaskDefinitionEntity requiredForUpdate(String taskId) {
    return tasks.findForUpdate(taskId).orElseThrow(() -> new NotFoundFailure("找不到任务定义：" + taskId));
  }

  private static void validateStartable(TaskDefinitionEntity task, String clientId) {
    DingTalkTargetEntity target = task.dingtalkTarget;
    if (task.deleted || !task.enabled) throw new ConflictFailure("任务定义已停用或删除。");
    if (!task.sop.enabled || task.sop.deleted) throw new ConflictFailure("所选 SOP 已停用或删除。");
    if (target == null
        || target.deleted
        || !target.enabled
        || !target.available
        || !clientId.equals(target.clientId)) {
      throw new ConflictFailure("任务定义绑定的钉钉通知对象未启用或当前不可用。");
    }
  }

  private static DingTalkTargetDirectory.TargetView view(TaskDefinitionEntity task) {
    return DingTalkTargetDirectory.view(task.dingtalkTarget);
  }

  public record ActiveRoute(String taskDefinitionId, String workflowId) {}

  public record StartRoute(
      String outcome,
      String taskDefinitionId,
      String workflowId,
      DingTalkTargetDirectory.TargetView target,
      PreparedRun prepared) {}
}
