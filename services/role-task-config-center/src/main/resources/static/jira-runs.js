let jiraRequest = 0;
let jiraBusy = false;
let jiraLoaded = false;
let jiraItems = [];
let jiraDetailId = null;

function jiraCommitHtml(row) {
  return (row.executionResult?.source==='historical_review'?'<small>历史核对</small>':row.executionResult?.source==='manual_review'?'<small>人工核对</small>':'') + (row.executionResult?.commits||[]).map(c=>`<small>${esc(c.repository)} ${esc(c.revision)}</small>`).join('');
}
function jiraRunStatus(row) {
  const flowLabels={external_condition_limited:'外部条件受限',passed:'流程通过',blocked:'流程阻断',cancelled:'人工取消',no_task:'无待处理任务',unknown:'结果未确认'};
  if(flowLabels[row.executionResult?.flowStatus])return flowLabels[row.executionResult.flowStatus];
  if (row.reasonCategory === 'external_condition_limited') return row.waitingFor ? '外部条件受限，等待人工处理' : '外部条件受限';
  const resultLabels={rework_required:'审核不通过（待返工）',completed_no_submission:'正常结束（无提交）',fully_submitted:'完整提交',limited_submitted:'受限提交',blocked:'阻断结束',abnormal:'异常',unknown:'历史结果未确认'};
  if(resultLabels[row.executionResult?.status])return resultLabels[row.executionResult.status];
  if (row.outcome === 'no_task') return '无可领取工单';
  if (row.outcome === 'blocked') return '因阻断结束';
  if (row.status === 'running' && row.waitingFor) return {blocked:'遇阻，等待人工处理',finish:'等待确认结束',advance:'等待确认下一步',legacy:'等待进入下一步'}[row.waitingFor] || '等待确认';
  return {queued:'等待机器',running:'正在执行',cancelling:'正在停止',completed:'流程已结束',failed:'执行中断或失败',cancelled:'已取消'}[row.status] || '状态未知';
}

const jiraDeliveryLabels = {completed_no_submission:'明确无需新增提交',rework_required:'审核不通过，已交返工',not_submitted:'要求提交但未提交',submitted:'已提交（附凭证）',completed:'本步完成，未提交',blocked:'业务阻断',unknown:'交付结果待核实',not_applicable:'本步无交付操作'};
function jiraDeliverySummary(deliveries) {
  if (!deliveries?.length) return '尚无交付回执';
  return deliveries.some(d=>d.status==='submitted')?'已记录提交凭证':jiraDeliveryLabels[deliveries.at(-1).status]||'结果待核实';
}
function jiraClaimStatus(row) {
  return {waiting_claim:'等待领取',claimed:'已领取，正在下发',ready:'已下发',no_task:'无可领取工单'}[row.claimState]||'领取状态未知';
}
function jiraStatusKind(row) {
  const flow=row.executionResult?.flowStatus;
  if(row.reasonCategory==='external_condition_limited')return 'waiting';
  if(flow)return {external_condition_limited:'waiting',passed:'success',blocked:'failed',cancelled:'muted',no_task:'muted',unknown:'muted'}[flow]||'muted';
  if(row.executionResult?.status==='completed_no_submission')return 'success';
  if(['limited_submitted','rework_required'].includes(row.executionResult?.status))return 'waiting';
  if(['blocked','abnormal'].includes(row.executionResult?.status))return 'failed';
  if(row.outcome==='blocked'||row.status==='failed')return 'failed';
  if(row.waitingFor||row.status==='queued'||row.status==='cancelling')return 'waiting';
  if(row.outcome==='no_task'||row.status==='cancelled')return 'muted';
  return row.status==='completed'?'success':row.status==='running'?'running':'muted';
}
function jiraStopPending(row) {
  return ['occupied','review'].includes(row.resourceState)&&['completed','failed','cancelled'].includes(row.status);
}
function jiraRunMinutes(startedAt,finishedAt,status) {
  const ended=['completed','failed','cancelled'].includes(status);
  if(!startedAt||(ended&&!finishedAt))return '未记录';
  const start=Date.parse(startedAt);
  const end=finishedAt?Date.parse(finishedAt):Date.now();
  if(!Number.isFinite(start)||!Number.isFinite(end)||end<start)return '未记录';
  return `${Math.floor((end-start)/60000)} 分钟`;
}
function jiraRowHtml(row) {
  return `<td><strong>${esc(row.sopName||'历史 SOP 未记录')}</strong><small>${esc(row.name||'历史任务')}</small><small>${esc(groupName(row.groupId))}</small></td>
    <td><strong>${esc(row.issueKey||'尚未领取')}</strong><small>累计执行 ${Number(row.executionCount??row.executions?.length??0)} 轮</small></td>
    <td><span class="jira-status ${row.claimState==='ready'?'success':'muted'}">${esc(jiraClaimStatus(row))}</span></td>
    <td><span>监督机：${esc(row.supervisorAgentId?(row.supervisorRemark?.trim()||'未填写备注'):'等待分配')}</span><span>执行机：${esc(row.executorAgentId?(row.executorRemark?.trim()||'未填写备注'):'等待分配')}</span></td>
    <td><span class="jira-status ${jiraStatusKind(row)}">${esc(jiraRunStatus(row))}</span>${jiraCommitHtml(row)}${jiraStopPending(row)?'<small class="jira-warning">等待确认执行已停止</small>':''}${row.reason?'<small>原因见详情</small>':''}</td>
    <td><span>${esc(jiraDeliverySummary(row.deliveries))}</span>${row.deliveries?.length?`<small>${row.deliveries.length} 条回执 · 详情可查看</small>`:''}</td>
    <td class="jira-times">${jiraRunMinutes(row.createdAt,row.finishedAt,row.status)}</td>
    <td><div class="jira-row-actions"><a href="${esc(row.monitorUrl)}" target="_blank" rel="noopener">查看过程</a><button type="button" data-allocation="${esc(row.workflowId)}">机器分配</button><button type="button" data-jira-details="${esc(row.workflowId)}">详情</button></div></td>`;
}
function jiraRowsHtml(rows) {
  if(!rows.length)return '<div class="empty">暂无 Jira 领取记录。请先在 SOP 中启用监督机统一领取，再手动运行或由定时任务触发。</div>';
  return `<table class="jira-table"><thead><tr><th>任务 / 分组</th><th>Jira 工单</th><th>下发状态</th><th>监督机 / 执行机</th><th>运行状态</th><th>交付结果</th><th>运行时长</th><th>操作</th></tr></thead><tbody>${rows.map(row=>`<tr data-jira-run="${esc(row.workflowId)}">${jiraRowHtml(row)}</tr>`).join('')}</tbody></table>`;
}
function updateJiraRows(rows) {
  const container=$('#jiraRows'),body=container.querySelector('tbody');
  if(!body||!rows.length){
    const html=jiraRowsHtml(rows);
    if(container.jiraMarkup!==html){container.innerHTML=html;container.jiraMarkup=html}
    return;
  }
  container.jiraMarkup=null;
  const existing=new Map([...body.children].map(tr=>[tr.dataset.jiraRun,tr]));
  rows.forEach((row,index)=>{
    let tr=existing.get(row.workflowId);
    const fresh=document.createElement('tr');fresh.dataset.jiraRun=row.workflowId;fresh.innerHTML=jiraRowHtml(row);
    if(tr){
      [...fresh.children].forEach((cell,i)=>{if(tr.children[i].innerHTML!==cell.innerHTML)tr.children[i].innerHTML=cell.innerHTML});
      existing.delete(row.workflowId);
    }else tr=fresh;
    if(body.children[index]!==tr)body.insertBefore(tr,body.children[index]||null);
  });
  existing.forEach(tr=>tr.remove());
}
function jiraDetailHtml(row) {
  return `<p class="meta">${esc(row.name||'历史任务')} · ${esc(row.issueKey||'尚未领取')}</p><dl><dt>下发状态</dt><dd><span class="jira-status ${row.claimState==='ready'?'success':'muted'}">${esc(jiraClaimStatus(row))}</span></dd><dt>运行状态</dt><dd><span class="jira-status ${jiraStatusKind(row)}">${esc(jiraRunStatus(row))}</span>${jiraStopPending(row)?' · 等待确认执行已停止':''}</dd><dt>领取时间</dt><dd>${row.claimedAt?esc(time(row.claimedAt)):'尚未领取'}</dd><dt>运行时长</dt><dd>${jiraRunMinutes(row.createdAt,row.finishedAt,row.status)}</dd><dt>原因说明</dt><dd>${esc(row.reason||'暂无')}</dd></dl><h3>累计执行 ${Number(row.executionCount??row.executions?.length??0)} 轮</h3><p class="meta">总轮数包含各 SOP 的实际执行；同 SOP 再次执行才计重试。启动失败且未执行步骤不计，同一运行内重跑步骤不重复计数。</p>${jiraPageSlice('historyExecutions',row.executions||[]).map(r=>`<article class="jira-receipt"><strong>${esc(jiraExecutionLabel(r))} · ${jiraRunMinutes(r.startedAt,r.finishedAt,r.status)}</strong><p>${esc(r.reason)}</p></article>`).join('')}<div id="historyExecutionPager" class="jira-pagination"></div><h3>交付回执</h3>${jiraCommitHtml(row)}${row.executionResult?.note?`<p>${esc(row.executionResult.note)}</p>`:''}${row.executionResult?.recorded===false?'<p class="meta">提交类型未记录</p>':''}${row.deliveries?.length?jiraPageSlice('receipts',row.deliveries).map(d=>`<article class="jira-receipt"><strong>${esc(jiraDeliveryLabels[d.status]||'结果待核实')}</strong><small>${esc(time(d.recordedAt))}</small><p>${esc(d.summary||'')}</p>${d.reference?`<p>凭证：${esc(d.reference)}</p>`:''}</article>`).join(''):'<p class="meta">尚无交付回执</p>'}<div id="receiptPager" class="jira-pagination"></div>`;
}
function updateJiraDetails() {
  const dialog=$('#jiraDetails'),row=jiraItems.find(item=>item.workflowId===jiraDetailId);
  if(!dialog?.open||!row)return;
  const body=dialog.querySelector('[data-jira-detail-body]'),html=jiraDetailHtml(row);
  if(body.jiraMarkup!==html){const top=body.scrollTop;body.innerHTML=html;body.jiraMarkup=html;body.scrollTop=top}
  mountJiraPager('historyExecutions','#historyExecutionPager',jiraPage('historyExecutions'),()=>{updateJiraDetails();return true});
  mountJiraPager('receipts','#receiptPager',jiraPage('receipts'),()=>{updateJiraDetails();return true});
}
function openJiraDetails(id) {
  if(!jiraItems.some(row=>row.workflowId===id))return;
  let dialog=$('#jiraDetails');
  if(!dialog){
    dialog=document.createElement('dialog');dialog.id='jiraDetails';dialog.setAttribute('aria-labelledby','jiraDetailsTitle');
    dialog.innerHTML='<header><button type="button" class="dialog-close" data-dialog-close aria-label="关闭详情">×</button><h2 id="jiraDetailsTitle">任务下发详情</h2></header><div data-jira-detail-body></div><footer><button type="button" data-dialog-close>关闭</button></footer>';
    dialog.addEventListener('close',()=>{jiraDetailId=null});document.body.append(dialog);
  }
  resetJiraPage('historyExecutions');resetJiraPage('receipts');jiraDetailId=id;dialog.showModal();updateJiraDetails();dialog.querySelector('[data-jira-detail-body]').scrollTop=0;
}
let jiraView = typeof location !== 'undefined' && ['pool','statistics','sopStats','developers','collections','history'].includes(new URL(location.href).searchParams.get('jiraView')) ? new URL(location.href).searchParams.get('jiraView') : 'pool';
let poolFilters = {project:'',task:'',state:'',sopId:'',range:'',start:'',end:''};
let poolSopInitialized = false;
function jiraCenterHtml() {
  return `<section class="jira-workspace">
    <div class="jira-workspace-header">
    <div class="jira-view-tabs" aria-label="领取记录分类">
      <button type="button" data-jira-view="pool" aria-pressed="true" aria-controls="jiraPool">工单池</button>
      <button type="button" data-jira-view="statistics" aria-pressed="false" aria-controls="jiraStatistics">工程统计</button>
      <button type="button" data-jira-view="sopStats" aria-pressed="false" aria-controls="jiraStatistics">SOP 统计</button>
      <button type="button" data-jira-view="developers" aria-pressed="false" aria-controls="jiraStatistics">开发人统计</button>
      <button type="button" data-jira-view="collections" aria-pressed="false" aria-controls="jiraCollections">采集记录</button>
      <button type="button" data-jira-view="history" aria-pressed="false" aria-controls="jiraHistoryPanel">运行历史</button>
    </div>
    <div class="jira-refresh-actions"><span>每 10 秒自动更新</span><button id="jiraRefresh" type="button">刷新</button></div>
    </div>
    ${typeof jiraStatisticsHtml === 'function' ? jiraStatisticsHtml() : ''}
    <section id="jiraPool" class="jira-view-panel" aria-label="工单池">
      <form id="poolFilters" class="run-filters jira-pool-filters">
        <label>项目 / 工单编号<input id="poolProject" type="search" maxlength="160" placeholder="如 DEMO、DEMO-123 或 123"></label>
        <label>SOP 流程<select id="poolSop"><option value="">全部 SOP</option></select></label><label>任务名称 / 工单标题<input id="poolTask" type="search" maxlength="160" placeholder="输入名称或标题关键词"></label>
        <label>工单状态<select id="poolState"><option value="">全部状态</option><option value="unmatched">待匹配</option><option value="pending">待分配</option><option value="reserved">启动中</option><option value="running">执行中</option><option value="completed">已完成</option><option value="failed">失败</option><option value="invalid">已不符合条件</option></select></label>
        ${typeof jiraDateFields==='function'?jiraDateFields('pool','poolCustomDates','最近采集日期',poolFilters.range,poolFilters.start,poolFilters.end):''}
        <div class="actions"><button id="poolFilter" class="primary" type="submit">查询</button><button id="poolReset" type="button">重置</button></div>
      </form>
      <section class="jira-pool-summary" aria-label="当前筛选工单摘要">
        <span class="jira-summary-label">当前筛选</span>
        <div id="poolProjects" class="jira-metrics"><div><span>活跃分组</span><strong>—</strong></div><div><span>待分配工单</span><strong>—</strong></div><div><span>执行中</span><strong>—</strong></div></div>
      </section>
      <div id="poolItems" class="jira-table-scroll"><div class="empty">正在加载工单…</div></div>
      <div id="poolPager" class="jira-pagination"></div>
    </section>
    <section id="jiraCollections" class="jira-view-panel" aria-label="采集记录" hidden>
      <div class="jira-record-tools">
        <div class="jira-view-tabs" aria-label="记录类型"><button type="button" data-record-kind="poll" aria-pressed="true">采集记录</button><button type="button" data-record-kind="dispatch" aria-pressed="false">派发记录</button></div>
        <label class="jira-history-filter"><select id="jiraRecordSop" aria-label="筛选记录的 SOP"><option value="">全部 SOP</option></select></label>
      </div>
      <p id="recordNotice" role="status" aria-live="polite"></p>
      <div id="poolCollections" class="jira-table-scroll"></div>
      <div id="collectionPager" class="jira-pagination"></div><div id="dispatchPager" class="jira-pagination" hidden></div>
    </section>
    <section id="jiraHistoryPanel" class="jira-view-panel" aria-label="运行历史" hidden>
      <div class="jira-section-heading"><h3>运行历史</h3><span>领取 · 机器分配 · 交付结果</span></div>
      <p class="jira-section-note">流程完成不代表已提交，提交凭证和返工理由可在详情中查看。</p>
      <label class="jira-history-filter"><select id="jiraHistorySop" aria-label="SOP 流程"><option value="">全部 SOP</option></select></label><p id="jiraNotice" role="status">正在加载…</p><div id="jiraRows" class="jira-table-scroll"></div>
      <footer id="historyPager" class="jira-pagination"></footer>
    </section>
    <dialog id="jiraClassification" aria-labelledby="jiraClassificationTitle">
      <button type="button" class="dialog-close" data-dialog-close aria-label="关闭分类依据">×</button>
      <h2 id="jiraClassificationTitle">分类依据</h2>
      <div data-classification-body></div>
    </dialog>
    <dialog id="jiraBlockedReason" aria-labelledby="jiraBlockedReasonTitle">
      <button type="button" class="dialog-close" data-dialog-close aria-label="关闭执行记录">×</button>
      <h2 id="jiraBlockedReasonTitle">执行记录</h2><div data-execution-body></div>
      <footer><div id="executionPager" class="jira-pagination"></div><button type="button" data-dialog-close>关闭</button></footer>
    </dialog>
    <p id="poolNotice" class="jira-pool-notice" role="status" aria-live="polite"></p>
  </section>`;
}
function showJiraView(view) {
  jiraView=view;
  const panels={pool:'jiraPool',collections:'jiraCollections',history:'jiraHistoryPanel'};
  const stats=['statistics','sopStats','developers'].includes(view);
  if(typeof loadJiraStatistics === 'function'){
    $('#jiraStatistics').hidden=!stats;
    const dates=$('#jiraStatsDates');
    dates.hidden=dates.disabled=view==='developers';
    $('#jiraStatsDetails')?.close();
    saveJiraStatsUrl();
    if(stats)$('#jiraStatsBody').innerHTML='';
  }
  for(const [name,id] of Object.entries(panels))$('#'+id).hidden=name!==view;
  document.querySelectorAll('[data-jira-view]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.jiraView===view)));
  $('#poolNotice').hidden=view!=='pool';
  if(view!=='history')$('#jiraDetails')?.close();
  if(view!=='pool'){
    $('#jiraBlockedReason')?.close();
    $('#jiraClassification')?.close();
  }
}
function loadActiveJiraView(background=false) {
  if(['statistics','sopStats','developers'].includes(jiraView))return loadJiraStatistics({background});
  if(jiraView==='history')return loadJiraRuns({background});
  if(jiraView==='collections')return loadJiraRecords(background);
  return loadJiraPool(undefined,{background});
}
async function refreshJiraView() {
  const button=$('#jiraRefresh');
  if(button.disabled)return;
  button.disabled=true;
  const pending=Symbol();
  button.refreshPending=pending;
  try {await loadActiveJiraView()}
  finally {if(button.refreshPending===pending){button.refreshPending=null;button.disabled=false}}
}
let jiraPageGroup;
function saveJiraListFilters() {
  const u=new URL(location.href);
  for(const [key,value] of Object.entries(poolFilters)) {if(value)u.searchParams.set('jiraPool_'+key,value);else u.searchParams.delete('jiraPool_'+key)}
  if(poolSopInitialized)u.searchParams.set('jiraPoolInitialized','1');else u.searchParams.delete('jiraPoolInitialized');
  const sop=$('#jiraHistorySop').value;
  if(sop)u.searchParams.set('jiraHistorySop',sop);else u.searchParams.delete('jiraHistorySop');
  history.replaceState(null,'',u);saveJiraPages();
}
async function renderJiraRuns() {
  const changed=jiraPageGroup!==undefined&&jiraPageGroup!==groupState.selected;
  if(changed)for(const key of ['pool','collections','dispatch','history','groups','sopStats','developers','projects','executions','historyExecutions','receipts','statDetails'])resetJiraPage(key);
  jiraPageGroup=groupState.selected;
  $('#jiraDetails')?.close();jiraDetailId=null;
  jiraItems=[];jiraLoaded=false;
  poolLoaded=false;poolSopInitialized=false;poolFilters={project:'',task:'',state:'',sopId:'',range:'',start:'',end:''};
  const saved=new URL(location.href).searchParams;
  if(!changed)for(const key of Object.keys(poolFilters))poolFilters[key]=saved.get('jiraPool_'+key)||'';
  if(!jiraDateOptions.some(([value])=>value===poolFilters.range))poolFilters.range='';
  poolSopInitialized=!changed&&saved.has('jiraPoolInitialized');
  $('#content').className='content run-catalog jira-catalog';
  $('.toolbar').classList.add('hidden');
  $('#content').innerHTML=jiraCenterHtml();
  $('#poolProject').value=poolFilters.project;$('#poolTask').value=poolFilters.task;$('#poolState').value=poolFilters.state;
  if(poolFilters.sopId){updateJiraSopOptions('#poolSop',[{sopId:poolFilters.sopId,sopName:'所选 SOP'}]);$('#poolSop').value=poolFilters.sopId}
  if(!changed&&saved.get('jiraHistorySop')){updateJiraSopOptions('#jiraHistorySop',[{sopId:saved.get('jiraHistorySop'),sopName:'所选 SOP'}]);$('#jiraHistorySop').value=saved.get('jiraHistorySop')}
  if(changed)saveJiraListFilters();
  document.querySelectorAll('[data-jira-view]').forEach(button=>button.onclick=()=>{
    if(jiraView===button.dataset.jiraView)return;
    showJiraView(button.dataset.jiraView);
    $('#jiraRefresh').disabled=false;
    $('#jiraRefresh').refreshPending=null;
    return loadActiveJiraView();
  });
  if(typeof bindJiraStatistics === 'function')bindJiraStatistics();
  showJiraView(jiraView);
  bindJiraRecords(saved,changed);
  $('#jiraRefresh').onclick=refreshJiraView;
  $('#jiraHistorySop').onchange=()=>{resetJiraPage('history');$('#jiraDetails')?.close();jiraDetailId=null;saveJiraListFilters();loadJiraRuns()};
  const poolDates = $('#poolDates'), start = $('#poolStart'), end = $('#poolEnd');
  function selectPoolRange(range) {
    poolDates.dataset.range = range;
    for (const button of poolDates.querySelectorAll('button'))
      button.setAttribute('aria-pressed', String(button.dataset.range === range));
    $('#poolCustomDates').hidden = start.disabled = end.disabled = range !== 'custom';
    end.setCustomValidity('');
  }
  selectPoolRange(poolFilters.range);
  poolDates.onclick = event => {
    const button = event.target.closest('button[data-range]');
    if (!button) return;
    selectPoolRange(button.dataset.range);
    if (button.dataset.range === 'custom') start.focus();
    else $('#poolFilters').requestSubmit();
  };
  start.oninput = end.oninput = () => end.setCustomValidity('');
  $('#poolFilters').onsubmit = event => {
    event.preventDefault();
    const range = poolDates.dataset.range;
    if (range === 'custom' && start.value > end.value) {
      end.setCustomValidity('结束日期不能早于开始日期。');
      end.reportValidity();
      return;
    }
    poolSopInitialized = true;
    poolFilters = {project:$('#poolProject').value.trim(),task:$('#poolTask').value.trim(),
      state:$('#poolState').value,sopId:$('#poolSop').value,range,
      start:range==='custom'?start.value:'',end:range==='custom'?end.value:''};
    loadJiraPool(null);
  };
  $('#poolSop').onchange=()=>{poolSopInitialized=true;poolFilters={...poolFilters,sopId:$('#poolSop').value};loadJiraPool(null)};
  $('#poolReset').onclick=()=>{poolSopInitialized=true;$('#poolFilters').reset();start.value=end.value='';selectPoolRange('');poolFilters={project:'',task:'',state:'',sopId:'',range:'',start:'',end:''};loadJiraPool(null)};
  $('#poolItems').onclick=event=>{
    const remove=event.target.closest('[data-pool-remove]');
    if(remove)return removeJiraPoolItem(remove);
    const classification=event.target.closest('[data-pool-classification]');
    if(classification)return showJiraClassification(classification.dataset.poolClassification);
    const profile=event.target.closest('[data-pool-profile]');
    if(profile)return viewProjectProfile(profile.dataset.poolProfile);
    const button=event.target.closest('[data-pool-executions]');
    if(button)openJiraPoolExecution(button.dataset.poolExecutions);
  };
  $('#jiraRows').onclick=event=>{const button=event.target.closest('[data-jira-details]');if(button)openJiraDetails(button.dataset.jiraDetails)};
  await loadActiveJiraView();
}
let recordKind='poll', recordSop='', recordRequest=0, recordBusy=false, recordLoaded=false;
const expandedRecords=new Set();

function saveRecordFilter() {
  const url=new URL(location.href);
  if(recordKind==='dispatch')url.searchParams.set('jiraRecordKind','dispatch');
  else url.searchParams.delete('jiraRecordKind');
  if(recordSop)url.searchParams.set('jiraRecordSop',recordSop);else url.searchParams.delete('jiraRecordSop');
  history.replaceState(null,'',url);saveJiraPages();
}
function resetRecordTable(){
  recordRequest++;recordBusy=false;recordLoaded=false;expandedRecords.clear();
  const table=$('#poolCollections');table.innerHTML='<div class="empty">正在加载记录…</div>';table.jiraMarkup=null;
  $('#recordNotice').textContent='';
  for(const [kind,id] of [['poll','#collectionPager'],['dispatch','#dispatchPager']]){
    const page=jiraPage(kind==='poll'?'collections':'dispatch');
    page.generation=(page.generation||0)+1;
    const pager=$(id);pager.hidden=kind!==recordKind;pager.innerHTML='';pager.jiraMarkup=null;
  }
  document.querySelectorAll('[data-record-kind]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.recordKind===recordKind)));
}
function bindJiraRecords(saved,groupChanged){
  recordKind=saved.get('jiraRecordKind')==='dispatch'?'dispatch':'poll';
  recordSop=groupChanged?'':saved.get('jiraRecordSop')||'';
  if(recordSop){
    updateJiraSopOptions('#jiraRecordSop',[{sopId:recordSop,sopName:'所选 SOP'}]);
    $('#jiraRecordSop').value=recordSop;
  }
  resetRecordTable();
  if(groupChanged)saveRecordFilter();
  document.querySelectorAll('[data-record-kind]').forEach(button=>button.onclick=()=>{
    if(recordKind===button.dataset.recordKind)return;
    recordKind=button.dataset.recordKind;resetRecordTable();saveRecordFilter();loadJiraRecords();
  });
  $('#jiraRecordSop').onchange=()=>{
    recordSop=$('#jiraRecordSop').value;resetJiraPage('collections');resetJiraPage('dispatch');
    resetRecordTable();saveRecordFilter();loadJiraRecords();
  };
  $('#poolCollections').onclick=e=>{
    const button=e.target.closest('tr[data-account-record]')?.querySelector('[data-record-expand]');
    if(!button)return;
    const id=button.dataset.recordExpand,open=!expandedRecords.has(id);
    if(open)expandedRecords.add(id);else expandedRecords.delete(id);
    button.setAttribute('aria-expanded',String(open));document.getElementById(button.getAttribute('aria-controls')).hidden=!open;
    $('#poolCollections').jiraMarkup=null;
  };
}
const pollStates={waiting:'等待开始',collecting:'采集中',ready:'采集完成',failed:'采集失败',cancelled:'已取消'};
const dispatchStates={waiting:'等待采集结果',collecting:'等待采集结果',ready:'采集结果就绪',failed:'采集失败',cancelled:'已撤销'};
function recordState(r,labels){
  return `<span class="jira-status ${r.state==='ready'?'success':r.state==='failed'?'failed':r.state==='cancelled'?'muted':'waiting'}">${esc(labels[r.state]||'状态未知')}</span>`;
}
function recordCount(r){return r.state==='ready'?Number(r.count):'—'}
function recordElapsed(r){
  if(!r.finishedAt)return '—';
  const elapsed=Date.parse(r.finishedAt)-Date.parse(r.createdAt);
  if(!Number.isFinite(elapsed)||elapsed<0)return '—';
  if(elapsed<1000)return '不足 1 秒';
  const seconds=Math.floor(elapsed/1000);
  return seconds<60?seconds+' 秒':Math.floor(seconds/60)+' 分 '+seconds%60+' 秒';
}
function pollRecordRows(r){
  const detailId='jira-record-'+r.requestId, open=expandedRecords.has(r.requestId);
  const name=r.source==='intake'?'SOP 采集':r.accountPoll?(r.accountName||'账号采集'):'历史任务采集';
  const title=r.accountPoll?`<button class="jira-record-expand" type="button" data-record-expand="${esc(r.requestId)}" aria-expanded="${open}" aria-controls="${esc(detailId)}">${esc(name)}</button>`:`${name}<small>${esc(r.sopName||r.name)}</small>`;
  const row=`<tr${r.accountPoll?' data-account-record':''}><td>${title}</td><td>${esc(time(r.createdAt))}</td><td>${recordElapsed(r)}</td><td>${recordState(r,pollStates)}${r.reason?(r.accountPoll?'<small>查看详情</small>':'<small>'+esc(r.reason)+'</small>'):''}</td><td>${recordCount(r)}</td></tr>`;
  if(!r.accountPoll)return row;
  const details=(r.sopResults||[]).map(s=>`<tr><td>${esc(s.sopName)}</td><td>${recordState(s,pollStates)}</td><td>${recordCount(s)}</td><td>${esc(s.reason||'—')}</td></tr>`).join('');
  return row+`<tr id="${esc(detailId)}" class="jira-record-detail" ${open?'':'hidden'}><td colspan="5"><table class="jira-table"><thead><tr><th>SOP</th><th>结果</th><th>工单数</th><th>说明</th></tr></thead><tbody>${details}</tbody></table></td></tr>`;
}
function recordTableHtml(items,kind){
  const dispatch=kind==='dispatch';
  if(!items.length)return `<div class="empty">暂无${dispatch?'派发':'采集'}记录</div>`;
  const headings=dispatch?['SOP / 任务','触发来源','触发时间','采集结果','候选工单数']:['采集来源','发起时间','耗时','结果','工单数'];
  const sources={schedule:'定时',web:'手动',dingtalk:'钉钉'};
  const rows=dispatch?items.map(r=>`<tr><td>${esc(r.sopName||'历史 SOP 未记录')}<small>${esc(r.name)}</small></td><td>${esc(sources[r.source]||'历史来源')}</td><td>${esc(time(r.createdAt))}</td><td>${recordState(r,dispatchStates)}<small>${esc(r.reason||'')}</small></td><td>${recordCount(r)}</td></tr>`):items.map(pollRecordRows);
  return `<table class="jira-table jira-collection-table"><thead><tr>${headings.map(h=>'<th>'+h+'</th>').join('')}</tr></thead><tbody>${rows.join('')}</tbody></table>`;
}
async function loadJiraRecords(background=false){
  if(background&&recordBusy)return;
  const table=$('#poolCollections'),kind=recordKind,group=groupState.selected,request=++recordRequest;
  const key=kind==='poll'?'collections':'dispatch',pager=kind==='poll'?'#collectionPager':'#dispatchPager';
  const current=()=>request===recordRequest&&jiraView==='collections'&&state.page==='jira'&&group===groupState.selected&&table===$('#poolCollections');
  recordBusy=true;
  try{
    const params=new URLSearchParams({kind,groupId:group,sopId:recordSop,...jiraPageParams(key)});
    const result=await api('/api/jira-collections?'+params);
    if(!current())return false;
    if(updateJiraSopOptions('#jiraRecordSop',result.sops||[])){
      recordSop='';resetJiraPage('collections');resetJiraPage('dispatch');resetRecordTable();saveRecordFilter();
      return await loadJiraRecords();
    }
    const visible=new Set(result.items.map(r=>r.requestId));
    for(const id of expandedRecords)if(!visible.has(id))expandedRecords.delete(id);
    const html=recordTableHtml(result.items,kind);
    if(table.jiraMarkup!==html){
      const focusId=document.activeElement?.dataset?.recordExpand;
      table.innerHTML=html;table.jiraMarkup=html;
      if(focusId)Array.from(table.querySelectorAll('[data-record-expand]')).find(b=>b.dataset.recordExpand===focusId)?.focus({preventScroll:true});
    }
    mountJiraPager(key,pager,result,()=>loadJiraRecords());
    $('#recordNotice').textContent='';recordLoaded=true;return true;
  }catch(error){
    if(current()){
      $('#recordNotice').textContent=recordLoaded?'更新失败，保留上次结果，请稍后重试。':'读取记录失败，请刷新重试。';
      if(!recordLoaded)table.innerHTML='';
    }
    return false;
  }finally{if(request===recordRequest)recordBusy=false}
}

async function loadJiraRuns({background=false}={}) {
  if(background&&jiraBusy)return;
  const request=++jiraRequest,group=groupState.selected,panel=$('#jiraHistoryPanel'),view=jiraView;
  const current=()=>request===jiraRequest&&state.page==='jira'&&group===groupState.selected&&jiraView===view&&panel===$('#jiraHistoryPanel');
  jiraBusy=true;
  if(!background){
    $('#jiraNotice').textContent='正在读取最新任务下发情况…';
  }
  try {
    const params=new URLSearchParams({groupId:group,sopId:$('#jiraHistorySop')?.value||''});
    for(const [key,value] of Object.entries(jiraPageParams('history')))params.set(key,value);
    const result=await api('/api/jira-runs?'+params);
    if(!current())return false;
    if(updateJiraSopOptions('#jiraHistorySop',result.sops||[])){
      resetJiraPage('history');saveJiraListFilters();return await loadJiraRuns();
    }
    if(!background){$('#jiraDetails')?.close();jiraDetailId=null}
    jiraItems=result.items;
    updateJiraRows(result.items);updateJiraDetails();jiraLoaded=true;
    mountJiraPager('history','#historyPager',result,()=>loadJiraRuns());
    $('#jiraNotice').textContent='';return true;
  }catch(error){
    if(current()){
      $('#jiraNotice').textContent=jiraLoaded?'更新失败，当前为上次结果。请稍后刷新重试。':'Jira 台账暂时无法读取，请刷新重试。';
      if(!jiraLoaded)$('#jiraRows').innerHTML='<div class="empty">领取记录加载失败</div>';
    }
    return false;
  }finally{
    if(request===jiraRequest)jiraBusy=false;
  }
}
setInterval(()=>{if(typeof state!=='undefined'&&state.page==='jira'&&!document.hidden&&$('#jiraRefresh'))loadActiveJiraView(true)},10000);

let poolLoading=false;
let poolLoaded=false;
let poolRequest=0;
let poolItems=[];
const removingPoolItems=new Set();
async function removeJiraPoolItem(button) {
  const id=button.dataset.poolRemove;
  const row=poolItems.find(item=>String(item.id)===id);
  if(!row?.removeScope||removingPoolItems.has(id))return;
  const {groupId,sopId}=row.removeScope;
  const scope=groupName(groupId)+' · '+(sopId?'当前 SOP':'全部 SOP');
  if(!confirm(`确定从「${scope}」的工单池删除 ${row.issue_key}？\n\n不会删除 Jira 原单、采集记录或执行历史。后续重新采集到时可再次入池。`))return;
  removingPoolItems.add(id);
  button.disabled=true;
  try {
    const result=await api('/api/jira-pool/'+id+'?'+new URLSearchParams({groupId,sopId}),{method:'DELETE'});
    toast(result.removed?`已从工单池删除 ${row.issue_key}`:'工单已不在当前范围内');
  } catch(error) {
    toast(error.message);
  } finally {
    removingPoolItems.delete(id);
    button.disabled=false;
  }
  if(state.page==='jira'&&jiraView==='pool')await loadJiraPool();
}
let poolExecutionItemId=null;
function jiraExecutionLabel(execution) {
  if(execution.sopRetryNumber===null)return `第 ${execution.executionNumber} 轮 · 历史 SOP 未记录`;
  const retry=execution.sopRetryNumber??execution.retryNumber;
  return `${execution.sopName||''}${execution.sopName?' · ':''}${retry===0?'首次执行':`第 ${retry} 次重试`}`;
}
function jiraExecutionDetailHtml(row,execution) {
  const commits=jiraCommitHtml(execution);
  const limited=execution.reasonCategory==='external_condition_limited';
  return `<div class="jira-execution-heading"><h3>${esc(jiraExecutionLabel(execution))}</h3><span class="jira-status ${jiraStatusKind(execution)}">${esc(jiraRunStatus(execution))}</span></div>
    ${execution.executionResult?.note?`<p class="jira-execution-review">${execution.executionResult.source==='manual_review'?'人工核对：':'结果说明：'}${esc(execution.executionResult.note)}</p>`:''}
    ${execution.stopPending?'<p class="jira-execution-warning">等待确认执行已停止</p>':''}
    <div class="jira-execution-times"><div><span>开始时间</span><strong>${execution.startedAt?esc(time(execution.startedAt)):'未记录'}</strong></div><div><span>结束时间</span><strong>${execution.finishedAt?esc(time(execution.finishedAt)):'尚未结束'}</strong></div></div><dl class="jira-execution-reasons">
    ${(limited||execution.executionResult?.flowStatus==='blocked'||execution.outcome==='blocked')?`<div class="jira-reason-block blocked"><dt>${limited?'本轮受限原因':'本轮阻断原因'}</dt><dd>${esc(execution.reason||'未记录具体原因，请查看运行过程。')}</dd></div>`:''}
    </dl><div class="jira-execution-machines"><div><span>监督机</span><strong>${esc(execution.machines?.supervisorAgentId?(execution.machines.supervisorRemark||'未填写备注'):'未记录分配')}${execution.machines?.supervisorDeleted?'（已删除）':''}</strong></div><div><span>执行机</span><strong>${esc(execution.machines?.executorAgentId?(execution.machines.executorRemark||'未填写备注'):'未记录分配')}${execution.machines?.executorDeleted?'（已删除）':''}</strong></div></div>${commits?`<div class="jira-execution-commits"><span>提交记录</span><div>${commits}</div></div>`:''}${execution.monitorUrl?`<a class="jira-execution-process" href="${esc(execution.monitorUrl)}" target="_blank" rel="noopener">查看本轮过程 <span aria-hidden="true">↗</span></a>`:''}`;
}
function jiraExecutionListHtml(row) {
  const executions=[...(row.executions||[])].reverse();
  return `<div class="jira-execution-summary"><span class="jira-execution-issue">${esc(row.issue_key)}</span><span>共 ${executions.length} 条</span></div>${executions.length?`<ol class="jira-execution-records">${jiraPageSlice('executions',executions).map(execution=>`<li>${jiraExecutionDetailHtml(row,execution)}</li>`).join('')}</ol>`:'<p class="jira-execution-empty">暂无记录</p>'}`;
}
function updateJiraPoolExecution() {
  const dialog=$('#jiraBlockedReason');
  if(!dialog?.open)return;
  const row=poolItems.find(item=>String(item.id)===poolExecutionItemId);
  if(!row)return;
  const body=dialog.querySelector('[data-execution-body]'),html=jiraExecutionListHtml(row);
  if(body.jiraMarkup!==html){
    const top=body.scrollTop;
    body.innerHTML=html;body.jiraMarkup=html;
    body.scrollTop=top;
  }
  mountJiraPager('executions','#executionPager',jiraPage('executions'),()=>{updateJiraPoolExecution();return true});
}
function openJiraPoolExecution(id) {
  if(!poolItems.some(row=>String(row.id)===id&&row.executions?.length))return;
  resetJiraPage('executions');poolExecutionItemId=id;$('#jiraBlockedReason').querySelector('[data-execution-body]').jiraMarkup=null;$('#jiraBlockedReason').querySelector('[data-execution-body]').innerHTML='';$('#jiraBlockedReason').showModal();updateJiraPoolExecution();
}
function showJiraClassification(id) {
  const dialog=$('#jiraClassification');
  const row=poolItems.find(item=>String(item.id)===id);
  if(!row?.classificationReason){
    if(dialog.open)dialog.close();
    return;
  }
  const body=dialog.querySelector('[data-classification-body]');
  const html=`<strong class="jira-execution-issue">${esc(row.issue_key)}</strong>
    <p>${esc(row.title||'')}</p>
    <dl><dt>目标 SOP</dt><dd>${esc(row.targetSopName||'未匹配')}</dd>
      <dt>挂载资料</dt><dd>${esc(row.projectProfileName||'未挂载')}</dd></dl>
    <p class="jira-classification-reason">${esc(row.classificationReason)}</p>`;
  if(body.jiraMarkup!==html){
    body.innerHTML=html;
    body.jiraMarkup=html;
  }
  dialog.dataset.itemId=id;
  if(!dialog.open)dialog.showModal();
}
function jiraPoolTimeHtml(value) {
  return `<span class="jira-pool-time">${esc(time(value)).replace(/\s+/, '<br>')}</span>`;
}
function jiraPoolDuration(row) {
  const execution=row.executions?.[row.executions.length-1];
  if(!execution)return '尚未运行';
  return jiraRunMinutes(execution.startedAt,execution.finishedAt,execution.status);
}
function jiraPoolCommitsHtml(row) {
  const commits=row.executionResult?.commits||[];
  return commits.length?`<div class="jira-pool-commits">${commits.map(c=>`<span><span class="jira-repository">${esc(c.repository)}</span><code>${esc(c.revision)}</code></span>`).join('')}</div>`:'<span class="jira-execution-empty">—</span>';
}
function jiraPoolRowHtml(row, scoped = false) {
  const run={status:row.run_status,outcome:row.outcome,reasonCategory:row.reasonCategory,waitingFor:row.waitingFor,executionResult:row.executionResult};
  const labels={unmatched:'待匹配',invalid:'已不符合条件',pending:'待分配',reserved:'启动中',bound:'已创建运行',consumed:'本次未派发',cancelled:'来源已失效'};
  const waiting=!row.run_status&&['pending','reserved'].includes(row.state);
  const collectedAt=row.collected_at||row.created_at;
  const sources=row.sources||[{name:row.name,groupId:row.group_id}];
  const issueUrl=/^https?:\/\//i.test(row.server_key||'')?`${row.server_key.replace(/\/+$/, '')}/browse/${encodeURIComponent(row.issue_key)}`:null;
  return `<tr><td data-label="项目 / 工单"><div class="jira-issue-heading">${issueUrl?`<a href="${esc(issueUrl)}" target="_blank" rel="noopener">${esc(row.issue_key)}</a>`:esc(row.issue_key)}<small title="最近成功采集的 Jira 状态">Jira：${esc(row.jiraStatus?.name||'未获取')}</small></div><small class="jira-issue-title" title="${esc(row.title||'')}">${esc(row.title||'')}</small></td>
    <td data-label="类型 / 优先级"><span class="jira-type-priority">${row.issueType==='sub-bug'?'<img src="jira-sub-bug.png" width="16" height="16" alt="sub-bug" title="sub-bug">':esc(row.issueType||'未获取')} / ${esc(row.priority||'未获取')}</span></td>
    <td data-label="开发人 / 分配人">${esc(row.people?.developers?.join('、')||'未获取')}<small>分配人：${esc(row.people?.assignedBy||'未获取')}</small></td>
    ${scoped?'':`<td data-label="SOP 流程 / 来源" class="jira-sop-cell">${row.workflow_id?`<div class="jira-sop-line"><strong title="${esc(row.currentSop?.sopName||'历史 SOP 未记录')}">${esc(row.currentSop?.sopName||'历史 SOP 未记录')}</strong><span class="jira-sop-caption">${row.run_status&&(!['completed','failed','cancelled'].includes(row.run_status)||row.stop_pending)?'当前执行':'最近执行'}</span></div>`:''}${(row.currentSources||[]).filter(s=>!(row.workflow_id&&(!['completed','failed','cancelled'].includes(row.run_status)||row.stop_pending)&&s.sopId&&s.sopId===row.currentSop?.sopId)).map(s=>`<div class="jira-sop-source"><div class="jira-sop-line"><strong title="${esc(s.sopName||'SOP 未记录')}">${esc(s.sopName||'SOP 未记录')}</strong><span class="jira-sop-caption">待处理</span></div><small>${esc(s.name)}${s.collectionState==='failed'?' · 更新失败，保留上次采集':''}</small></div>`).join('')||(!row.workflow_id?`<span class="jira-sop-caption">${esc(row.targetSopName||'暂无有效待处理流程')}</span>`:'')}<details class="jira-sop-history"><summary>历史来源</summary>${sources.map(s=>`<div class="jira-sop-source"><strong title="${esc(s.sopName||'历史 SOP 未记录')}">${esc(s.sopName||'历史 SOP 未记录')}</strong><small>${esc(s.name)} · ${esc(groupName(s.groupId))}</small></div>`).join('')}</details></td>`}
    <td data-label="挂载资料">${row.projectProfileId?`<button type="button" class="jira-profile-link" data-pool-profile="${esc(row.projectProfileId)}">${esc(row.projectProfileName||'查看资料')}</button>${row.profileFromSop?'<small>SOP 默认</small>':''}`:'—'}</td>
    <td data-label="最近采集">${jiraPoolTimeHtml(collectedAt)}${waiting?`<small>已等待 ${Math.max(0,Math.floor((Date.now()-Date.parse(row.queued_at||collectedAt))/60000))} 分钟</small>`:''}</td>
    <td data-label="流程状态"><span class="jira-status ${row.run_status?jiraStatusKind(run):waiting?'waiting':'muted'}">${esc(row.run_status?jiraRunStatus(run):labels[row.state]||'等待处理')}</span>${row.classificationReason?`<div class="jira-classification-action"><button type="button" class="jira-profile-link" data-pool-classification="${esc(row.id)}" aria-haspopup="dialog" aria-label="查看 ${esc(row.issue_key)} 的分类依据">分类依据</button></div>`:''}${row.stop_pending?'<small class="jira-warning">等待确认执行已停止</small>':''}${row.occupiedByOtherSop?`<small class="jira-warning">正在由${esc(row.occupiedByOtherSop.sopName||'其他流程')}处理，暂不可领取</small>`:''}</td>
    <td data-label="提交编号">${jiraPoolCommitsHtml(row)}</td>
    <td data-label="执行开始">${row.started_at?jiraPoolTimeHtml(row.started_at):row.workflow_id?'尚未开始':'未创建运行'}</td>
    <td data-label="最近运行耗时">${jiraPoolDuration(row)}</td>
    <td data-label="执行轮数">${Number(row.executionCount??row.executions?.length??0)} 轮</td>
    <td data-label="执行记录" class="jira-executions-cell">${row.executions?.length?`<button class="jira-executions-view" type="button" data-pool-executions="${esc(row.id)}" aria-label="查看 ${esc(row.issue_key)} 的执行记录">查看</button>`:'<span class="jira-execution-empty">暂无记录</span>'}</td>
    <td data-label="操作">${row.removeScope?`<button type="button" class="jira-executions-view jira-pool-delete" data-pool-remove="${esc(row.id)}" aria-label="从工单池删除 ${esc(row.issue_key)}"${removingPoolItems.has(String(row.id))?' disabled':''}>删除</button>`:'—'}</td></tr>`;
}
function jiraGroupRowsHtml(group) {
  const pending = group.pendingSops.map(sop =>
    `<div class="jira-group-pending">${esc(sop.sopName || 'SOP 未记录')} <span class="jira-status waiting">${Number(sop.count)} 张</span></div>`
  ).join('') || '—';
  const count = group.runs.length;
  const span = Math.max(count, 1);
  const shared = `<th scope="rowgroup" rowspan="${span}">${esc(group.groupName || '分组未记录')}</th>
    <td rowspan="${span}">${pending}</td><td rowspan="${span}">${count ? `<span class="jira-status running">${count}</span>` : '0'}</td>`;
  const rows = group.runs.map((run, index) => {
    const sop = esc(run.sopName || 'SOP 未记录');
    const link = run.monitorUrl ? `<a href="${esc(run.monitorUrl)}" target="_blank" rel="noopener">${sop}</a>` : sop;
    return `<tr>${index === 0 ? shared : ''}<td>${link}<small>${esc(run.issueKey)}</small></td>
      <td>${esc(run.executorRemark || run.executorId || '未记录分配')}</td></tr>`;
  });
  return `<tbody>${rows.join('') || `<tr>${shared}<td>—</td><td>—</td></tr>`}</tbody>`;
}
function jiraGroupOverviewHtml(overview, open) {
  if (!overview) return '<span class="jira-summary-label">分组汇总暂不可用</span>';
  const groups = overview.groups.filter(group => group.pendingSops.length || group.runs.length);
  const pageGroups = jiraPageSlice('projects', groups);
  const running = groups.reduce((total, group) => total + group.runs.length, 0);
  return `<div><span>活跃分组</span><strong>${groups.length}</strong></div>
    <div><span>待分配工单</span><strong>${Number(overview.pending)}</strong></div>
    <div><span>执行中</span><strong>${running}</strong></div>
    ${groups.length ? `<details class="jira-project-list"${open ? ' open' : ''}><summary>分组明细</summary>
      <div class="jira-table-scroll"><table class="jira-group-overview"><thead><tr>
      <th>所在组</th><th>待分配 SOP（工单数）</th><th>执行中</th><th>当前执行的 SOP</th><th>执行机</th>
      </tr></thead>${pageGroups.map(jiraGroupRowsHtml).join('')}</table></div>
      <div id="projectPager" class="jira-pagination"></div></details>` : ''}`;
}
async function loadJiraPool(before=undefined,{background=false}={}) {
  if(before===null){resetJiraPage("pool");resetJiraPage("projects");saveJiraListFilters()}
  if(state.page!=='jira'||(background&&poolLoading))return;
  const panel=$('#jiraPool');
  if(!panel)return;
  const request=++poolRequest,group=groupState.selected,view=jiraView;
  const current=()=>request===poolRequest&&jiraView===view&&state.page==='jira'&&group===groupState.selected&&panel===$('#jiraPool');
  poolLoading=true;
  try {
    const {range,start,end,...filters}=poolFilters;
    if(range==='custom'&&(!start||!end)){
      $('#poolNotice').textContent='请选择开始日期和结束日期后查询。';
      return false;
    }
    const dates=range?jiraRangeDates(range,start,end):{};
    const result=await api('/api/jira-pool?'+new URLSearchParams({groupId:group,...filters,...dates,autoSelectSop:!poolSopInitialized,...jiraPageParams('pool'),includeCollections:false}));
    if(!current())return false;
    if(poolFilters.sopId&&!(result.sops||[]).some(s=>s.sopId===poolFilters.sopId)) {
      poolFilters={...poolFilters,sopId:''};poolSopInitialized=true;
      updateJiraSopOptions('#poolSop',result.sops||[]);
      return await loadJiraPool(null);
    }
    if(!poolSopInitialized) {
      poolSopInitialized=true;
      if(result.effectiveSopId && !poolFilters.sopId){
        poolFilters={...poolFilters,sopId:result.effectiveSopId};
        updateJiraSopOptions('#poolSop',result.sops);
        $('#poolSop').value=poolFilters.sopId;
        resetJiraPage('pool');saveJiraListFilters();
      }
    }
    const classification=$('#jiraClassification');
    if(!background){
      $('#jiraBlockedReason')?.close();
      classification?.close();
    }
    poolItems=result.items;
    if(classification?.open)showJiraClassification(classification.dataset.itemId);
    updateJiraSopOptions('#poolSop',result.sops||[]);
    const projectsOpen=$('#poolProjects').querySelector('details')?.open;
    $('#poolProjects').innerHTML=jiraGroupOverviewHtml(result.groupOverview,projectsOpen);
    $('#poolItems').innerHTML=result.items.length?`<table class="jira-table jira-pool-table${poolFilters.sopId?' jira-pool-scoped':''}"><thead><tr><th>项目 / 工单</th><th>类型 / 优先级</th><th>开发人 / 分配人</th>${poolFilters.sopId?'':'<th>SOP 流程 / 来源</th>'}<th>挂载资料</th><th>最近采集</th><th>流程状态</th><th>提交编号</th><th>执行开始</th><th title="最近一轮实际执行的耗时，包含开始后的等待时间，不含开始前排队；按整分钟显示">最近运行耗时</th><th>执行轮数</th><th>执行记录</th><th>操作</th></tr></thead><tbody>${result.items.map(row=>jiraPoolRowHtml(row,Boolean(poolFilters.sopId))).join('')}</tbody></table>`:'<div class="empty jira-empty"><strong>暂无符合条件的工单</strong><span>可调整筛选条件，或运行采集 SOP 更新工单池。</span></div>';
    updateJiraPoolExecution();
    mountJiraPager('pool','#poolPager',result,()=>loadJiraPool());
    mountJiraPager('projects','#projectPager',jiraPage('projects'),()=>loadJiraPool());
    poolLoaded=true;$('#poolNotice').textContent='';return true;
  }catch(error){
    if(current()){
      $('#poolNotice').textContent=poolLoaded?'更新失败，保留上次结果，请稍后重试。':'领取信息暂时无法读取，请稍后刷新重试。';
      if(!poolLoaded){
        $('#poolItems').innerHTML='<div class="empty">工单加载失败</div>';
      }
    }
    return false;
  }finally{if(request===poolRequest)poolLoading=false}
}

const jiraStartWatching=new Set();
async function watchJiraStart(taskId,requestId) {
  if(jiraStartWatching.has(requestId))return;
  jiraStartWatching.add(requestId);
  try {
    const result=await api('/api/jira-requests/'+encodeURIComponent(requestId));
    if(['started','empty','failed','cancelled'].includes(result.state)) {
      sessionStorage.removeItem('jira-start:'+taskId);
      toast(result.state==='started'?'Jira 任务已启动，请在分发中心查看':result.reason||'本次未启动任务');
    }else setTimeout(()=>watchJiraStart(taskId,requestId),5000);
  }catch(error){setTimeout(()=>watchJiraStart(taskId,requestId),10000)}
  finally{jiraStartWatching.delete(requestId)}
}
for(let i=0;typeof sessionStorage!=='undefined'&&i<sessionStorage.length;i++){
  const key=sessionStorage.key(i);
  if(key.startsWith('jira-start:'))watchJiraStart(key.slice(11),sessionStorage.getItem(key));
}

function updateJiraSopOptions(selector,sops) {
  const select=$(selector);if(!select)return;
  const selected=select.value||'';
  const options=[...sops];
  const valid=!selected||options.some(s=>s.sopId===selected);
  const html='<option value="">全部 SOP</option>'+options.map(s=>`<option value="${esc(s.sopId)}">${esc(s.sopName)}</option>`).join('');
  if(select.innerHTML!==html){select.innerHTML=html;select.value=valid?selected:''}
  return !valid;
}
