package com.codexflow.configcenter.domain;

import java.util.List;
import java.util.Optional;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;

interface DingTalkTargetRepository extends JpaRepository<DingTalkTargetEntity, String> {

  List<DingTalkTargetEntity> findByClientIdAndDeletedFalseOrderByTargetTypeAscDisplayNameAsc(
      String clientId);

  @Query(
      """
      select t from DingTalkTargetEntity t left join fetch t.departments
      where t.clientId = :client and t.deleted = false and (:type is null or t.targetType = :type)
      order by t.targetType, t.displayName, t.id
      """)
  List<DingTalkTargetEntity> listWithDepartments(
      @Param("client") String clientId, @Param("type") String type);

  Optional<DingTalkTargetEntity> findByClientIdAndTargetTypeAndExternalId(
      String clientId, String targetType, String externalId);

  @Query(
      value = "SELECT * FROM codex_sop_dingtalk_targets WHERE id = :id FOR UPDATE",
      nativeQuery = true)
  Optional<DingTalkTargetEntity> findForUpdate(@Param("id") String id);
}
