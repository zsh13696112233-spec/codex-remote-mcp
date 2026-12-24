const jiraStatsParams = new URL(location.href).searchParams;
let jiraStatsSop = jiraStatsParams.get('jiraSop') || '';
let jiraStatsProject = jiraStatsParams.get('jiraProject') || '';
let jiraStatsVersion = 0;
const jiraDateOptions = [['','全部'],['1','最近1日'],['3','最近3日'],['7','最近7日'],['custom','自定义']];
let jiraStatsRange = jiraStatsParams.get('jiraRange') || '';
let jiraStatsStart = jiraStatsParams.get('jiraStart') || '';
let jiraStatsEnd = jiraStatsParams.get('jiraEnd') || '';
if (!jiraDateOptions.some(([value]) => value === jiraStatsRange)) jiraStatsRange = '';

function jiraStatsDates(now = Date.now()) {
  return jiraRangeDates(jiraStatsRange, jiraStatsStart, jiraStatsEnd, now);
}
function jiraRangeDates(range, start, end, now = Date.now()) {
  if (!range) return {};
  if (range === 'custom') return {startDate:start, endDate:end};
  // 按北京时间取自然日，跨午夜自动刷新时重新计算快捷范围。
  const today = now + 8 * 3600000;
  const day = timestamp => new Date(timestamp).toISOString().slice(0, 10);
  return {startDate:day(today - (Number(range) - 1) * 86400000), endDate:day(today)};
}

function jiraDateFields(id, customId, label, range, start, end) {
  return `<fieldset id="${id}Dates" data-range="${esc(range)}">
    <legend>${label}（北京时间）</legend>
    <div class="jira-date-options">${jiraDateOptions.map(([value,label]) =>
      `<button type="button" data-range="${value}" aria-pressed="${range===value}">${label}</button>`).join('')}</div>
    <div id="${customId}">
      <input type="date" aria-label="开始日期" id="${id}Start" value="${esc(start)}" required>
      <span>至</span>
      <input type="date" aria-label="结束日期" id="${id}End" value="${esc(end)}" required>
    </div>
  </fieldset>`;
}

function jiraStatisticsHtml(){return `<section id="jiraStatistics" class="jira-view-panel" hidden><form id="jiraStatsFilter" class="run-filters"><label>SOP 流程<select id="jiraStatsSop"><option value="">全部 SOP</option>${jiraStatsSop?`<option value="${esc(jiraStatsSop)}" selected>所选 SOP</option>`:''}</select></label><label>项目编号<input id="jiraStatsProject" type="search" maxlength="160" value="${esc(jiraStatsProject)}"></label>
  ${jiraDateFields('jiraStats','jiraCustomDates','结束日期',jiraStatsRange,jiraStatsStart,jiraStatsEnd)}
  <div class="actions"><button type="submit" class="primary">查询</button><button type="button" id="jiraStatsReset">重置</button></div>
</form><p class="jira-stats-updated" id="jiraStatsNotice" role="status"></p><div id="jiraStatsBody"></div><dialog id="jiraStatsDetails" class="wide" aria-labelledby="jiraStatsDetailsTitle"><button type="button" class="dialog-close" data-dialog-close aria-label="关闭统计工单明细" title="关闭">×</button><h2 id="jiraStatsDetailsTitle">统计工单明细</h2><div id="jiraStatsItems"></div><footer><div id="statsDetailPager" class="jira-pagination"></div><button type="button" data-dialog-close>关闭</button></footer></dialog></section>`}
function statsPercent(n,total){return total?(100*n/total).toFixed(1)+'%':'—'}
function statsCount(n,category,group='',developer='',sopId){return `<button type="button" ${sopId===undefined?'':`data-stat-sop="${esc(sopId)}" `}data-stat-category="${esc(category)}" data-stat-group="${esc(group)}" data-stat-developer="${esc(developer)}">${n||0}</button>`}
function sopStatsTable(result, group) {
 const rows = new Map(result.sopResults.map(row => [row.sopId, {...row}]));
 for (const option of result.sops) {
   if (jiraStatsSop && jiraStatsSop !== option.sopId) continue;
   const row = rows.get(option.sopId) || {sopId:option.sopId, total:0, passed:0, blocked:0};
   row.sopName = option.sopName;
   rows.set(option.sopId, row);
 }
 const sorted = [...rows.values()].sort((a,b) => b.passed-a.passed || b.total-a.total ||
   (a.sopName||'').localeCompare(b.sopName||'') || (a.sopId||'').localeCompare(b.sopId||''));
 const body = jiraPageSlice('sopStats',sorted).map(row => {
   const count = (n, category) => statsCount(n,category,group,'',row.sopId||'');
   return `<tr><td>${esc(row.sopName||'历史 SOP 未记录')}</td><td>${count(row.total,'')}</td>
     <td>${count(row.passed,'passed')}</td><td>${count(row.blocked,'blocked')}</td><td>${count(row.external_condition_limited,'external_condition_limited')}</td>
     <td>${statsPercent(row.passed,row.passed+row.blocked)}</td></tr>`;
 }).join('');
 return `<h3>SOP 统计</h3><div class="jira-table-scroll"><table class="jira-table">
   <thead><tr><th>SOP 流程</th><th>已结束工单数</th><th>流程通过工单数</th><th>阻断工单数</th><th>外部条件受限</th><th>流程通过率</th></tr></thead>
   <tbody>${body||'<tr><td colspan="6">暂无 SOP 统计记录</td></tr>'}</tbody></table></div>`;
}
function issueStatsTable(result,group,view){
 const s=result.summary;
 const rows=[...result.groups];for(const g of groupState.items)if((!group||group===g.id)&&!rows.some(r=>r.groupId===g.id))rows.push({groupId:g.id,total:0,full:0,limited:0,noSubmission:0,passed:0,blocked:0,other:0,categories:{}});
 rows.sort((a,b)=>b.total-a.total||groupName(a.groupId).localeCompare(groupName(b.groupId)));
 return view==='developers'?`<h3>开发人统计</h3><div class="jira-table-scroll"><table class="jira-table"><thead><tr><th>开发人</th><th>Jira 总数</th><th>完整提交</th><th>受限提交</th><th>通过无提交</th><th>流程通过总数</th><th>阻断</th><th>外部条件受限</th><th>流程通过率</th></tr></thead><tbody>${jiraPageSlice('developers',result.developers.sort((a,b)=>b.passed-a.passed||a.developer.localeCompare(b.developer))).map(r=>`<tr><td>${esc(r.developer)}</td><td>${statsCount(r.total,'',group,r.developer)}</td><td>${statsCount(r.full,'fully_submitted',group,r.developer)}</td><td>${statsCount(r.limited,'limited_submitted',group,r.developer)}</td><td>${statsCount(r.noSubmission,'completed_no_submission',group,r.developer)}</td><td>${statsCount(r.passed,'passed',group,r.developer)}</td><td>${statsCount(r.blocked,'blocked',group,r.developer)}</td><td>${statsCount(r.external_condition_limited,'external_condition_limited',group,r.developer)}</td><td>${statsPercent(r.passed,r.passed+r.blocked)}</td></tr>`).join('')||'<tr><td colspan="9">暂无工单</td></tr>'}</tbody></table></div>`:`<div class="jira-stats-metrics"><div class="jira-stat-card"><span>Jira 总数</span><strong>${statsCount(s.total,'',group)}</strong></div><div class="jira-stat-card is-passed"><span>流程通过总数</span><strong>${statsCount(s.passed,'passed',group)}</strong></div><div class="jira-stat-card is-rate"><span>流程通过率</span><strong>${statsPercent(s.passed,s.passed+s.blocked)}</strong></div><div class="jira-stat-card is-blocked"><span>阻断工单</span><strong>${statsCount(s.blocked,'blocked',group)}</strong></div><div class="jira-stat-card"><span>外部条件受限</span><strong>${statsCount(s.external_condition_limited,'external_condition_limited',group)}</strong></div></div><h3>分组统计</h3><div class="jira-table-scroll"><table class="jira-table jira-stats-group-table"><thead><tr><th>分组</th><th>总数</th><th>完整提交</th><th>受限提交</th><th>通过无提交</th><th>阻断</th><th>外部条件受限</th><th>其他</th><th>流程通过率</th></tr></thead><tbody>${jiraPageSlice('groups',rows).map(r=>`<tr><td>${esc(groupName(r.groupId))}</td>${[['total',''],['full','fully_submitted'],['limited','limited_submitted'],['noSubmission','completed_no_submission'],['blocked','blocked'],['external_condition_limited','external_condition_limited'],['other','other']].map(([k,c])=>`<td>${statsCount(r[k],c,r.groupId)}${k!=='total'?`<span class="jira-stat-percent">${statsPercent(r[k]||0,r.total)}</span>`:''}</td>`).join('')}<td>${statsPercent(r.passed,r.passed+r.blocked)}</td></tr>`).join('')}</tbody></table></div>`;
}
let jiraStatsBusy=false;
async function loadJiraStatistics({background=false}={}){
 if(background&&jiraStatsBusy)return;
 const panel=$('#jiraStatistics');if(!panel||!['statistics','sopStats','developers'].includes(jiraView)||state.page!=='jira')return;
 jiraStatsBusy=true;
 const version=++jiraStatsVersion,group=groupState.selected,view=jiraView;
 const current=()=>version===jiraStatsVersion&&panel===$('#jiraStatistics')&&jiraView===view&&group===groupState.selected&&state.page==='jira';
 try{
 const dates = view === 'developers' ? {} : jiraStatsDates();
 if (dates.startDate === '' || dates.endDate === '') {
   $('#jiraStatsNotice').textContent = '请选择开始日期和结束日期后查询。';
   return false;
 }
 const filters = {groupId:group, project:jiraStatsProject, sopId:jiraStatsSop, ...dates, ...(view==='sopStats'?{bySop:true}:{})};
 const result=await api('/api/jira-statistics?'+new URLSearchParams(filters));if(!current())return false;
 if(typeof updateJiraSopOptions==='function')updateJiraSopOptions('#jiraStatsSop',result.sops||[]);
 if(jiraStatsSop&&!(result.sops||[]).some(s=>s.sopId===jiraStatsSop)){jiraStatsSop='';resetJiraPage('groups');resetJiraPage('sopStats');resetJiraPage('developers');saveJiraStatsUrl();return await loadJiraStatistics();}
 const listKey=view==='statistics'?'groups':view;
 const table=view==='sopStats'?sopStatsTable(result,group):issueStatsTable(result,group,view);
 $('#jiraStatsBody').innerHTML=table+'<div id="statsPager" class="jira-pagination"></div>';
 // 明细沿用当前表格成功加载时的条件，避免刷新失败或跨日时查到另一批数据。
 $('#jiraStatsBody').onclick = e => {
   const button = e.target.closest('[data-stat-category]');
   if (!button) return;
   const {statGroup, statSop, statCategory, statDeveloper} = button.dataset;
   return showJiraStatItems({...filters, groupId:statGroup, sopId:statSop ?? filters.sopId, category:statCategory, developer:statDeveloper});
 };
 mountJiraPager(listKey,'#statsPager',jiraPage(listKey),loadJiraStatistics);
 const period = dates.startDate ? `结束日期：${dates.startDate} 至 ${dates.endDate}（北京时间），只统计区间内已结束的工单。` : '';
 $('#jiraStatsNotice').textContent=period+(view==='sopStats'?'同一工单在各 SOP 内分别统计，取该流程最近一次已结束的执行结果。':'')+'流程通过率＝通过÷（通过＋阻断）。更新时间：'+time(result.generatedAt)+(result.sopMetadataPending?'；部分历史 SOP 未记录或待补齐，按 SOP 统计可能不完整。':'');
 }catch(e){if(current())$('#jiraStatsNotice').textContent='统计更新失败，已保留上次数据，请刷新重试。';return false}
 finally{if(version===jiraStatsVersion)jiraStatsBusy=false}
}
function jiraStatDetailRow(item, labels, groupLabel, formatTime) {
 const category = labels[item.status];
 const outcome = ({passed:'流程通过', blocked:'流程阻断', cancelled:'人工取消', no_task:'无待处理任务'})[item.flowStatus]
   || category || '历史结果未确认';
 const tone = item.flowStatus === 'passed' || ['completed_no_submission','fully_submitted','limited_submitted'].includes(item.status)
   ? 'success' : ['blocked','rework_required','external_condition_limited'].includes(item.status) ? 'waiting' : item.status === 'abnormal' ? 'failed' : '';
 const sop = item.sopName || '历史 SOP 未记录';
 const groups = item.groupIds.map(groupName).join('、');
 return `<tr>
   <td><strong>${esc(item.issueKey)}</strong><p class="jira-stat-issue-title">${esc(item.title)}</p>
     <div class="jira-stat-issue-meta"><span>${groupLabel} · ${esc(groups || '—')}</span><span>开发人 · ${esc(item.developer || '—')}</span></div></td>
   <td><span class="jira-status ${tone}">${esc(outcome)}</span>
     ${item.reprocessing ? `<span class="jira-status running">${item.finishedAt ? '重新处理中' : '处理中'}</span>` : ''}
     <small>${esc(sop)}${category && category !== outcome ? ' · ' + esc(category) : ''}</small>
     ${item.reason ? `<p class="jira-stat-reason">${esc(item.reason)}</p>` : ''}</td>
   <td><div class="jira-stat-time">${item.finishedAt ? esc(formatTime(item.finishedAt)) : '—'}</div>
     ${item.monitorUrl ? `<a class="jira-execution-process" href="${esc(item.monitorUrl)}" target="_blank" rel="noopener">查看本轮过程 <span aria-hidden="true">↗</span></a>` : ''}</td>
 </tr>`;
}
let jiraStatsDetailVersion=0;
async function showJiraStatItems(filters,refresh=false){
 if(!refresh)resetJiraPage('statDetails');
 const dialog=$('#jiraStatsDetails'),version=++jiraStatsDetailVersion;
 if(!dialog.open)dialog.onclose=()=>{jiraStatsDetailVersion++};
 if(!dialog.open)dialog.showModal();
 try{const result=await api('/api/jira-statistics/items?'+new URLSearchParams({...filters,...jiraPageParams('statDetails')}));if(version!==jiraStatsDetailVersion||!dialog.open||dialog!==$('#jiraStatsDetails'))return;
 const labels={external_condition_limited:'外部条件受限',submission_unknown:'流程通过（提交未确认）',no_task:'无待处理任务',rework_required:'审核不通过（待返工）',completed_no_submission:'通过无提交',fully_submitted:'完整提交',limited_submitted:'受限提交',blocked:'阻断',abnormal:'异常',cancelled:'取消',unknown:'历史结果未确认',pending:'尚无最终结果'};
 const formatTime = filters.startDate
   ? value => new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})
   : time;
 $('#jiraStatsItems').innerHTML=`<div class="jira-stats-detail-toolbar"><label>结果分类<select id="jiraStatsCategory">${[['','全部'],['passed','通过'],['other','其他'],...Object.entries(labels).filter(([key])=>!['rework_required','abnormal','submission_unknown'].includes(key))].map(([k,v])=>`<option value="${k}" ${filters.category===k?'selected':''}>${v}</option>`).join('')}</select></label><span class="jira-stats-detail-updated">查询时间：${esc(time(result.generatedAt))}</span><button type="button" id="jiraStatsDetailRefresh">刷新</button></div><div class="jira-table-scroll"><table class="jira-table jira-stats-detail-table"><thead><tr><th>工单信息</th><th>最后结果</th><th>结束时间${filters.startDate?'（北京时间）':''}</th></tr></thead>
   <tbody>${result.items.map(item=>jiraStatDetailRow(item, labels, filters.bySop?'执行分组':'来源分组',formatTime)).join('')||'<tr><td class="jira-stat-empty" colspan="3">暂无工单</td></tr>'}</tbody></table></div>`;
 $('#jiraStatsCategory').onchange=e=>showJiraStatItems({...filters,category:e.target.value});
 $('#jiraStatsDetailRefresh').onclick=()=>showJiraStatItems(filters,true);
 mountJiraPager('statDetails','#statsDetailPager',result,()=>showJiraStatItems(filters,true));return true;
 }catch(e){if(version===jiraStatsDetailVersion&&dialog.open)$('#jiraStatsItems').textContent='明细加载失败，请关闭后重试。';return false}
}
function bindJiraStatistics() {
  const form = $('#jiraStatsFilter'), dates = $('#jiraStatsDates');
  const start = $('#jiraStatsStart'), end = $('#jiraStatsEnd');
  function selectRange(range) {
    dates.dataset.range = range;
    for (const button of dates.querySelectorAll('button')) {
      button.setAttribute('aria-pressed', String(button.dataset.range === range));
    }
    $('#jiraCustomDates').hidden = start.disabled = end.disabled = range !== 'custom';
  }
  selectRange(jiraStatsRange);
  dates.onclick = e => {
    const button = e.target.closest('button[data-range]');
    if (!button) return;
    selectRange(button.dataset.range);
    if (button.dataset.range === 'custom') start.focus();
    else form.requestSubmit();
  };
  start.oninput = end.oninput = () => end.setCustomValidity('');
  form.onsubmit = e => {
    e.preventDefault();
    if (jiraView !== 'developers') {
      const range = dates.dataset.range;
      if (range === 'custom' && start.value > end.value) {
        end.setCustomValidity('结束日期不能早于开始日期。');
        end.reportValidity();
        return;
      }
      jiraStatsRange = range;
      jiraStatsStart = range === 'custom' ? start.value : '';
      jiraStatsEnd = range === 'custom' ? end.value : '';
    }
    $('#jiraStatsDetails')?.close();
    const project = $('#jiraStatsProject').value.trim(), sop = $('#jiraStatsSop').value;
    const sharedChanged = project !== jiraStatsProject || sop !== jiraStatsSop;
    jiraStatsProject = project;
    jiraStatsSop = sop;
    if (sharedChanged || jiraView !== 'developers') {
      resetJiraPage('groups');
      resetJiraPage('sopStats');
    }
    if (sharedChanged || jiraView === 'developers') resetJiraPage('developers');
    saveJiraStatsUrl();
    saveJiraPages();
    return loadJiraStatistics();
  };
  $('#jiraStatsReset').onclick = () => {
    $('#jiraStatsSop').value = $('#jiraStatsProject').value = '';
    if (jiraView !== 'developers') {
      selectRange('');
      start.value = end.value = '';
      end.setCustomValidity('');
    }
    form.requestSubmit();
  };
}
function saveJiraStatsUrl() {
  const u = new URL(location.href);
  u.searchParams.set('jiraView', jiraView);
  const params = {jiraProject:jiraStatsProject, jiraSop:jiraStatsSop, jiraRange:jiraStatsRange,
                  jiraStart:jiraStatsStart, jiraEnd:jiraStatsEnd};
  for (const [key,value] of Object.entries(params)) {
    if (value) u.searchParams.set(key,value);
    else u.searchParams.delete(key);
  }
  history.replaceState(null,'',u);
}
