package com.codexflow.configcenter.domain;

import com.codexflow.configcenter.client.GatewayClient;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.event.TransactionPhase;
import org.springframework.transaction.event.TransactionalEventListener;

/** 只同步采集 SOP 可选择的接单目标，不读取任务、账号或查询条件。 */
@Service
public class JiraCollectionService {
  private final JdbcTemplate jdbc;
  private final GatewayClient gateway;
  private final DomainJsonMapper json;

  public JiraCollectionService(JdbcTemplate jdbc, GatewayClient gateway, DomainJsonMapper json) {
    this.jdbc = jdbc;
    this.gateway = gateway;
    this.json = json;
  }

  record TargetsChanged() {}

  // 提交后同步新目录，回滚后恢复预先撤下的目标。采集运行提交前也会重新同步。
  @TransactionalEventListener(
      classes = TargetsChanged.class,
      phase = TransactionPhase.AFTER_COMPLETION)
  @Transactional(propagation = Propagation.REQUIRES_NEW)
  public void synchronizeTargets() {
    // 与配置修改共用锁，防止多个配置中心实例乱序覆盖接单目标。
    jdbc.queryForObject(
        "SELECT id FROM codex_group_write_lock WHERE id=1 FOR UPDATE", Integer.class);
    var body = json.newObject();
    var targets = body.putArray("targets");
    var deleted = body.putArray("deleted");
    // 停用也会从可选目标中消失，只有明确软删除的流程才能清理接单关系。
    jdbc.query(
        """
        SELECT id,name,group_id,project_profile_id,deleted FROM codex_sop_sops
        WHERE (enabled=TRUE OR deleted=TRUE) AND dispatch_mode='group'
          AND group_id IS NOT NULL AND jira_jql IS NULL AND (project_mode IS NULL OR project_mode='business')
        """,
        row -> {
          boolean removed = row.getBoolean("deleted");
          var item =
              (removed ? deleted : targets)
                  .addObject()
                  .put("sopId", row.getString("id"))
                  .put("groupId", row.getString("group_id"));
          if (!removed)
            item.put("name", row.getString("name"))
                .put("profileId", row.getString("project_profile_id"));
        });
    gateway.post("/jira-intake-targets", body);
  }
}
