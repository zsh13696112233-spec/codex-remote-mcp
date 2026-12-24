const pendingMachineActions=new Set();
const machineRemarkDrafts=new Map();
const machineView={role:'executor',filter:'all',group:null,selected:null,returnTo:null,version:0,lastSuccess:null,error:'',loaded:false,refreshing:false};
const machineTabs=[['supervisor','监督机'],['executor','执行机']];
function inMachineScope(a,role,groupId){
  return a.capabilities?.includes(role)&&(role==='supervisor'||!groupId||a.groupId===groupId);
}
function machineConnection(a){
  const supervisor=(a.capabilities||[]).includes('supervisor');
  const connection=supervisor?a.connectionStatus:a.testStatus==='passed'?'online':a.testStatus==='failed'?'offline':'unknown';
  const kind=['online','offline'].includes(connection)?connection:'unknown';
  return {kind,label:supervisor?({online:'在线',offline:'离线',unknown:'在线状态未知'}[kind]):({online:'在线',offline:'离线',unknown:'未检测'}[kind])};
}
function machineDisplayState(a){return a.enabled?machineConnection(a):{kind:'disabled',label:'已停用'}}
function machineMatches(a){
  return machineView.filter==='all'||machineDisplayState(a).kind===machineView.filter||machineOccupation(a).kind===machineView.filter;
}
function machineSorted(items){return [...items].sort((a,b)=>a.ip.localeCompare(b.ip,undefined,{numeric:true})||a.port-b.port||a.agentId.localeCompare(b.agentId))}
function leaveMachines(){
  machineView.version++;closeMachineDetails();
  Object.assign(machineView,{role:'executor',filter:'all',group:null,loaded:false,lastSuccess:null,error:''});
  machineRemarkDrafts.clear();
}
async function renderMachines(){
  if(machineView.group!==groupState.selected){machineView.version++;closeMachineDetails();machineView.group=groupState.selected;machineView.loaded=false;machineView.lastSuccess=null;machineView.error=''}
  document.querySelector('.toolbar').classList.add('hidden');
  const content=document.querySelector('#content');content.className='content machine-content';
  if(!document.querySelector('#machineGrid'))renderMachineBoard();
  renderGroupFilter();
  updateMachineBoard();
  await refreshMachineStatuses(true);
}
async function refreshMachineStatuses(force=false){
  if(state.page!=='machines'||(!force&&(document.hidden||machineView.refreshing||pendingMachineActions.size||[...machineRemarkDrafts.values()].some(d=>d.saving))))return;
  const version=++machineView.version,group=groupState.selected;
  machineView.refreshing=true;
  const current=()=>version===machineView.version&&state.page==='machines'&&group===groupState.selected;
  try{
    const result=await api('/api/agents');
    if(!current())return;
    state.agents=result.agents||[];state.agentsAvailable=true;
    machineView.loaded=true;machineView.error='';machineView.lastSuccess=new Date().toISOString();
  }catch(error){
    if(!current())return;
    state.agentsAvailable=false;
    machineView.error=machineView.loaded?'状态更新失败，当前为上次结果。':'机器列表加载失败，请重试。';
  }finally{if(version===machineView.version)machineView.refreshing=false}
  if(current())updateMachineBoard();
}
function renderMachineBoard(){
  document.querySelector('#content').innerHTML=`<div class="machine-board"><div class="machine-group-detail">
    <div class="machine-tabs" role="group" aria-label="机器管理视图">${machineTabs.map(([role,label])=>`<button type="button" data-machine-action="switch-role" data-role="${role}" aria-pressed="${machineView.role===role}" aria-controls="machineGrid">${label}</button>`).join('')}</div>
    <div id="machineGroupFilter" hidden></div>
    <div class="machine-group-heading"><div><h2>机器管理</h2><p id="machineTotal"></p></div><div class="machine-filters"><select id="machineFilter" aria-label="筛选机器状态">${[['all','全部状态'],['online','在线'],['offline','离线'],['unknown','未知'],['disabled','已停用'],['busy','忙碌'],['idle','空闲'],['review','执行状态待核实']].map(([value,label])=>`<option value="${value}" ${machineView.filter===value?'selected':''}>${label}</option>`).join('')}</select><button data-machine-action="refresh">刷新列表</button></div></div>
    <p id="machineRefreshStatus" role="status"></p><div id="machineGrid" class="machine-role-columns"></div>
    <p class="machine-muted">每 10 秒更新列表。后台自动检测已启用机器，连接、占用、检测结果及检测时间一起更新。</p>
  </div></div>`;
  updateMachineBoard();
}
function updateMachineBoard(){
  if(state.page!=='machines')return;
  const grid=document.querySelector('#machineGrid');if(!grid)return;
  const role=machineView.role,groupId=groupState.selected;
  const group=groupState.items.find(g=>g.id===groupId);
  document.querySelector('#machineGroupFilter').hidden=role==='supervisor';
  document.querySelectorAll('.machine-tabs button').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.role===role)));
  const members=machineView.loaded?state.agents.filter(a=>inMachineScope(a,role,groupId)):[];
  const scopeName=role==='supervisor'?'全局主监督机':group?`${group.name} · 执行机`:'项目组执行机';
  document.querySelector('#machineTotal').textContent=scopeName+(machineView.loaded?` · ${members.length} 台机器`:'');
  const note=document.querySelector('#machineRefreshStatus');
  note.textContent=machineView.error||'';
  if(machineView.lastSuccess)note.textContent+=` 最近成功更新 ${time(machineView.lastSuccess)}`;
  note.classList.toggle('machine-error',!!machineView.error);
  if(!machineView.loaded){grid.machineMarkup=null;grid.innerHTML=`<div class="empty">${machineView.error?'请点击“刷新列表”重试。':'正在加载机器…'}</div>`;return}
  const focused=document.activeElement?.closest('[data-machine-action="details"]');
  const focusId=focused?.dataset.id,focusRole=focused?.dataset.role;
  const html=machineRoleColumn(members,role,role==='supervisor'||!!group);
  if(grid.machineMarkup!==html){
    const scrollPositions=new Map([...grid.querySelectorAll('[data-machine-list]')].map(list=>[list.dataset.machineList,list.scrollLeft]));
    grid.innerHTML=html;grid.machineMarkup=html;
    grid.querySelectorAll('[data-machine-list]').forEach(list=>{list.scrollLeft=scrollPositions.get(list.dataset.machineList)||0});
    if(focusId)[...grid.querySelectorAll('[data-machine-action="details"]')].find(b=>b.dataset.id===focusId&&b.dataset.role===focusRole)?.focus({preventScroll:true});
  }
  updateMachineDetails();
}
function machineRoleColumn(all,role,canAdd){
  const title=role==='supervisor'?'主监督机':'执行机',items=machineSorted(all.filter(machineMatches));
  const filtered=machineView.filter!=='all';
  const add=canAdd?`<button data-machine-action="add" data-role="${role}">＋ 添加</button>`:'';
  const emptyHint=canAdd?'点击添加，登记机器。':'选择具体项目组后可添加执行机。';
  return `<section class="machine-role-column ${role}" aria-label="${title}"><div class="machine-column-heading"><h2>${title} <span>${filtered?`${items.length} / ${all.length}`:all.length} 台</span></h2>${add}</div><div class="machine-card-list">${items.length?`<div class="machine-table-scroll" data-machine-list="${role}"><table class="machine-table"><thead><tr><th>机器备注</th><th>地址</th><th>分组</th><th>启停</th><th>连接状态</th><th>忙碌状态</th><th>检测结果</th><th>最近检测</th><th>操作</th></tr></thead><tbody>${items.map(a=>machineCard(a,role)).join('')}</tbody></table></div>`:`<div class="machine-role-empty"><strong>${all.length?'没有符合条件的机器':`暂无${title}`}</strong><p>${all.length?'请调整状态筛选。':emptyHint}</p></div>`}</div></section>`;
}
function machineOccupation(a){
  if(a.occupation?.state==='review')return {kind:'review',label:'执行状态待核实'};
  return a.availability==='busy'?{kind:'busy',label:'忙碌'}:a.availability==='idle'?{kind:'idle',label:'空闲'}:{kind:'unknown',label:'占用状态未知'};
}
function machineCard(a,role){
  const connection=machineConnection(a),occupation=machineOccupation(a);
  return `<tr class="machine-row ${a.enabled?'':'disabled'}"><td><strong>${esc(a.remark||'未填写备注')}</strong>${role==='executor'&&a.debugMode?' <span class="badge">调试模式</span>':''}</td><td>${esc(a.ip)}:${a.port}</td><td>${esc(role==='supervisor'?'全局':groupState.items.find(g=>g.id===a.groupId)?.name||'分组不可用')}</td><td><span class="badge ${a.enabled?'':'off'}">${a.enabled?'启用中':'已停用'}</span></td><td><span class="machine-state ${connection.kind}">${connection.label}</span></td><td><span class="machine-occupation ${occupation.kind}">${occupation.label}</span></td><td><span class="machine-state ${a.testStatus==='passed'?'online':a.testStatus==='failed'?'offline':'unknown'}">${a.testStatus==='passed'?'检测通过':a.testStatus==='failed'?'检测失败':'未检测'}</span></td><td class="machine-tested-at">${esc(time(a.testedAt))}</td><td><button type="button" data-machine-action="details" data-id="${esc(a.agentId)}" data-role="${role}" aria-label="查看${esc(a.remark||a.ip)}详情">详情</button></td></tr>`;
}
function machineDebugModeHtml(a){
  if(!(a.capabilities||[]).includes('executor'))return '';
  return `<div class="machine-debug-setting"><label class="check"><input type="checkbox" data-machine-debug-mode="${esc(a.agentId)}" ${a.debugMode?'checked':''} ${pendingMachineActions.has(a.agentId)?'disabled':''}>调试模式</label><p class="machine-muted">开启后仅供网页手动点名运行，自动分配会跳过此机。</p></div>`;
}
async function saveMachineDebugMode(input){
  const id=input.dataset.machineDebugMode;
  if(pendingMachineActions.has(id))return;
  const value=input.checked;
  pendingMachineActions.add(id);machineView.version++;input.disabled=true;
  try{
    const saved=await api(`/api/agents/${encodeURIComponent(id)}/debug-mode`,{method:'PUT',body:JSON.stringify({debugMode:value})});
    const current=state.agents.find(a=>a.agentId===id);if(current)current.debugMode=saved.debugMode;
  }catch(error){toast(`调试模式保存失败：${error.message}`)}
  finally{input.checked=!!state.agents.find(a=>a.agentId===id)?.debugMode;input.disabled=false;pendingMachineActions.delete(id);machineView.version++;machineView.refreshing=false;updateMachineBoard()}
}
document.addEventListener('change',event=>{if(event.target.matches('[data-machine-debug-mode]'))return saveMachineDebugMode(event.target)});
function machineDetailReadOnly(a){
  const connection=machineConnection(a),occupation=machineOccupation(a),executor=(a.capabilities||[]).includes('executor');
  return `${machineDebugModeHtml(a)}
    <section class="machine-detail-section"><h3>基本信息</h3><dl>
      <dt>地址</dt><dd>${esc(a.ip)}:${a.port}</dd>
      ${executor?`<dt>分组</dt><dd>${esc(groupState.items.find(g=>g.id===a.groupId)?.name||'分组不可用')}</dd>`:''}
      <dt>${executor?'备用工作目录':'工作目录'}</dt><dd>${esc(a.defaultCwd||'尚未配置')}</dd>
      <dt>角色</dt><dd>${a.capabilities.map(c=>c==='supervisor'?'主监督机':'执行机').join(' / ')}</dd>
    </dl></section>
    <section class="machine-detail-section"><h3>运行状态</h3><dl>
      <dt>占用</dt><dd><span class="machine-occupation ${occupation.kind}">${occupation.label}</span></dd>
      <dt>启停</dt><dd><span class="badge ${a.enabled?'':'off'}">${a.enabled?'启用中':'已停用'}</span></dd>
      <dt>连接状态</dt><dd><span class="machine-state ${connection.kind}">${connection.label}</span></dd>
      <dt>检测结果</dt><dd><span class="machine-state ${a.testStatus==='passed'?'online':a.testStatus==='failed'?'offline':'unknown'}">${a.testStatus==='passed'?'检测通过':a.testStatus==='failed'?'检测失败':'未检测'}</span></dd>
      <dt>最近检测</dt><dd>${esc(time(a.testedAt))}</dd>
    </dl></section>
    ${executor?`<section class="machine-detail-section"><h3>Skill 安装设置</h3><dl>
      <dt>下发授权</dt><dd><span class="badge ${a.skillInstallation?.enabled?'':'off'}">${a.skillInstallation?.enabled?'已授权':'未授权'}</span></dd>
      <dt>安装目录</dt><dd>${esc(a.skillInstallation?.root||'尚未配置安装目录')}</dd>
      <dt>目录检测</dt><dd>${esc(a.skillInstallation?.checkMessage||'尚未检测目录')}</dd>
      ${a.skillInstallation?.checkedAt?`<dt>最近检测</dt><dd>${esc(time(a.skillInstallation.checkedAt))}</dd>`:''}
    </dl></section>`:''}`;
}
function machineDetailActions(a){
  const actions=['test','edit',...((a.capabilities||[]).includes('executor')?['skill-check']:[]),...(a.occupation?.state==='review'&&a.occupation.stopConfirmationRequired?['confirm-restarted']:[]),'toggle','delete'];
  return actions.map(action=>`<button data-machine-action="${action}" data-id="${esc(a.agentId)}" ${pendingMachineActions.has(a.agentId)?'disabled':''}>${action==='test'?'检测连接':action==='edit'?'编辑':action==='skill-check'?'检测 Skill 目录':action==='confirm-restarted'?'重启后确认释放':action==='delete'?'删除':a.enabled?'停用':'启用'}</button>`).join('');
}
async function confirmMachineRestart(a){
  if(pendingMachineActions.has(a.agentId)||a.occupation?.state!=='review'||!a.occupation.stopConfirmationRequired)return;
  const body={workflowId:a.occupation.workflowId,acquiredAt:a.occupation.acquiredAt,confirmation:'machine_restarted'};
  if(!confirm(`请确认：你已重启“${a.remark||'这台机器'}”整台机器，旧任务及其子进程均已停止。\n\n仅恢复网络、模型服务或检测连接成功不算重启确认。此操作不会重启机器或重新运行原任务，只确认本机旧执行已停止；同轮其他机器仍须分别核实。释放后已有排队任务可能自动开始。\n\n确定已完成重启并确认释放？`))return;
  pendingMachineActions.add(a.agentId);machineView.version++;updateMachineDetails();
  try{
    const result=await api(`/api/agents/${encodeURIComponent(a.agentId)}/confirm-restarted`,{method:'POST',body:JSON.stringify(body)});
    toast(result.resources?.state==='released'?'旧运行占用已释放，可以重新运行。':'本机已确认停止，同轮其他机器仍待核实。');
    await refreshMachineStatuses(true);
  }catch(error){toast(error.message)}finally{pendingMachineActions.delete(a.agentId);machineView.refreshing=false;updateMachineDetails()}
}
function openMachineDetails(a,trigger){
  machineView.selected=a.agentId;machineView.returnTo={id:a.agentId,role:trigger.dataset.role};
  let dialog=document.querySelector('#machineDetails');
  if(!dialog){
    dialog=document.createElement('dialog');dialog.id='machineDetails';dialog.setAttribute('aria-labelledby','machineDetailsTitle');document.body.append(dialog);
    dialog.addEventListener('close',()=>{machineView.selected=null;const target=machineView.returnTo;machineView.returnTo=null;if(target)[...document.querySelectorAll('[data-machine-action="details"]')].find(b=>b.dataset.id===target.id&&b.dataset.role===target.role)?.focus({preventScroll:true})});
  }
  dialog.innerHTML=`<header><h2 id="machineDetailsTitle">机器详情</h2><button type="button" class="dialog-close" data-machine-action="close-details" aria-label="关闭机器详情" title="关闭" autofocus>×</button></header><div class="machine-detail-body"><label class="machine-detail-remark">备注${machineRemarkHtml(a)}</label><div data-machine-detail-info></div></div><footer class="machine-card-actions"></footer>`;
  updateMachineDetails();dialog.showModal();
}
function closeMachineDetails(){machineView.selected=null;document.querySelector('#machineDetails')?.close()}
function updateMachineDetails(){
  if(!machineView.selected)return;
  const a=state.agents.find(a=>a.agentId===machineView.selected&&inMachineScope(a,machineView.role,groupState.selected));
  if(!a){closeMachineDetails();toast('机器已删除或移出当前分组。');return}
  const dialog=document.querySelector('#machineDetails');if(!dialog)return;
  const info=dialog.querySelector('[data-machine-detail-info]'),actions=dialog.querySelector('.machine-card-actions');
  const html=machineDetailReadOnly(a),buttons=machineDetailActions(a);
  if(info.innerHTML!==html)info.innerHTML=html;
  if(actions.innerHTML!==buttons)actions.innerHTML=buttons;
  const input=dialog.querySelector('[data-machine-remark]');
  if(!machineRemarkDrafts.has(a.agentId)&&document.activeElement!==input)input.value=a.remark||'';
}

function machineRemarkHtml(a){
  const draft=machineRemarkDrafts.get(a.agentId);
  return `<div class="machine-remark" data-machine-remark-row="${esc(a.agentId)}"><input data-machine-remark="${esc(a.agentId)}" aria-label="机器备注" maxlength="200" value="${esc(draft?.value??a.remark??'')}" placeholder="点击添加备注" ${draft?.saving?'disabled':''} aria-invalid="${!!draft?.error}"><small role="status" aria-live="polite">${esc(draft?.saving?'正在保存…':draft?.error||'')}</small></div>`;
}
function paintMachineRemark(id){
  const draft=machineRemarkDrafts.get(id),machine=state.agents.find(a=>a.agentId===id);
  document.querySelectorAll('[data-machine-remark-row]').forEach(row=>{
    if(row.dataset.machineRemarkRow!==id)return;
    const input=row.querySelector('input');
    input.value=draft?.value??machine?.remark??'';input.disabled=!!draft?.saving;
    input.setAttribute('aria-invalid',String(!!draft?.error));
    row.querySelector('small').textContent=draft?.saving?'正在保存…':draft?.error||'';
  });
}
async function saveMachineRemark(input){
  const id=input.dataset.machineRemark,machine=state.agents.find(a=>a.agentId===id);
  if(!machine||machineRemarkDrafts.get(id)?.saving)return;
  const value=input.value.trim();
  if(value===(machine.remark||'')){machineRemarkDrafts.delete(id);paintMachineRemark(id);return}
  const draft={value,error:'',saving:false};machineRemarkDrafts.set(id,draft);
  if([...value].length>100){draft.error='备注最多 100 个字符，尚未保存。';paintMachineRemark(id);return}
  draft.saving=true;machineView.version++;paintMachineRemark(id);
  try{
    const saved=await api(`/api/agents/${encodeURIComponent(id)}/remark`,{method:'PUT',body:JSON.stringify({remark:value})});
    const current=state.agents.find(a=>a.agentId===id);if(current)current.remark=saved.remark;
    machineRemarkDrafts.delete(id);machineView.version++;
  }catch(error){draft.saving=false;draft.error=`保存失败：${error.message}。点击备注后移开焦点可重试。`}
  paintMachineRemark(id);
  updateMachineBoard();
  machineView.refreshing=false;
}
document.addEventListener('input',event=>{
  const input=event.target;
  if(!input.matches('[data-machine-remark]'))return;
  if(machineRemarkDrafts.get(input.dataset.machineRemark)?.saving)return;
  machineRemarkDrafts.set(input.dataset.machineRemark,{value:input.value,error:'',saving:false});
});
document.addEventListener('change',event=>{if(event.target.id==='machineFilter'){machineView.filter=event.target.value;updateMachineBoard()}});
document.addEventListener('focusout',event=>{
  if(event.target.matches('[data-machine-remark]'))return saveMachineRemark(event.target);
});
document.addEventListener('keydown',event=>{
  const input=event.target;if(!input.matches('[data-machine-remark]')||event.isComposing)return;
  if(event.key==='Enter'){event.preventDefault();input.blur()}
  if(event.key==='Escape'){event.preventDefault();machineRemarkDrafts.delete(input.dataset.machineRemark);paintMachineRemark(input.dataset.machineRemark);input.blur()}
});

function machineBody(a){return {ip:a.ip,port:a.port,groupId:a.groupId,capabilities:a.capabilities,enabled:a.enabled}}
function openMachineGroup(group){
  let dialog=document.querySelector('#machineGroupDialog');
  if(!dialog){dialog=document.createElement('dialog');dialog.id='machineGroupDialog';document.body.append(dialog)}
  dialog.innerHTML=`<form><button type="button" class="dialog-close" data-dialog-close aria-label="关闭弹窗" title="关闭">×</button><h2>${group?'重命名分组':'新建分组'}</h2><label>分组名称<input name="groupName" required maxlength="100" value="${esc(group?.name||'')}"></label><p role="alert"></p><footer><button type="button" data-dialog-close>取消</button><button type="submit" class="primary">保存分组</button></footer></form>`;
  dialog.querySelector('form').onsubmit=async event=>{
    event.preventDefault();const form=event.target,button=form.querySelector('[type=submit]');button.disabled=true;
    try{await api(group?`/api/agent-groups/${encodeURIComponent(group.id)}`:'/api/agent-groups',{method:group?'PUT':'POST',body:JSON.stringify({name:form.elements.groupName.value.trim()})});dialog.close();await render()}
    catch(error){form.querySelector('[role=alert]').textContent=error.message}finally{button.disabled=false}
  };dialog.showModal();
}
function openMachine(a,role='executor'){
  const groupId=concreteGroup();
  if(!a&&role==='executor'&&!groupId)return;
  const groups=a?groupState.items:groupState.items.filter(g=>g.id===groupId);
  const title=a?'编辑机器':role==='supervisor'?'添加全局主监督机':'添加项目组执行机';
  let dialog=document.querySelector('#machineDialog');
  if(!dialog){dialog=document.createElement('dialog');dialog.id='machineDialog';document.body.append(dialog)}
  dialog.innerHTML=`<form><button type="button" class="dialog-close" data-dialog-close aria-label="关闭弹窗" title="关闭">×</button><h2>${title}</h2>${!a?'<label>备注<input name="remark" maxlength="200" placeholder="可选，最多 100 个字符"></label>':''}<label>IP 地址<input name="ip" required maxlength="45" value="${esc(a?.ip||'')}"></label><label>执行服务端口<input name="port" type="number" min="1" max="65535" required value="${a?.port||4500}"></label><label><span data-directory-label></span><input name="workingDirectory" required maxlength="1000" value="${esc(a?.defaultCwd||'')}"></label><label data-executor-group>执行机分组<select name="groupId">${groups.map(g=>`<option value="${esc(g.id)}" ${g.id===(a?.groupId||groupId)?'selected':''}>${esc(g.name)}</option>`).join('')}</select></label>${a?`<label>机器职责<select name="machineRole"><option value="supervisor" ${a.capabilities.includes('supervisor')?'selected':''}>主监督</option><option value="executor" ${a.capabilities.includes('executor')?'selected':''}>执行机（按组分配）</option></select></label>`: ''}<fieldset><legend>Skill 安装设置</legend><label class="check"><input type="checkbox" name="skillEnabled" ${a?.skillInstallation?.enabled?'checked':''}>允许向这台执行机下发 Skill</label><label>执行机上的 Skill 安装目录<input name="skillRoot" maxlength="1024" value="${esc(a?.skillInstallation?.root||'')}" placeholder="填写执行服务可识别的绝对目录"></label><p class="machine-muted">保存后持续有效，无需重启。目录须预先存在，安装仍受执行机写权限限制。保存后可在机器详情检测目录。</p></fieldset><p role="alert" class="machine-error"></p><footer><button type="button" data-close-machine>取消</button><button type="submit" class="primary">保存</button></footer></form>`;
  dialog.querySelector('[data-close-machine]').onclick=()=>dialog.close();
  const mcpSettings=a?.mcpInstallation||{};
  const mcpFields=document.createElement('fieldset');
  mcpFields.innerHTML=`<legend>MCP 安装设置（Windows）</legend><label class="check"><input name="mcpEnabled" type="checkbox" ${mcpSettings.enabled?'checked':''}>允许安装 MCP</label><label>安装目录<input name="mcpRoot" value="${esc(mcpSettings.installRoot||mcpSettings.programRoot||'')}" maxlength="1024"></label><p class="machine-muted">平台在此目录内分别创建程序和临时子目录。Python、Node.js 由安装助手查找，无需填写路径；缺少时不自动安装。附带 Skill 使用上方授权目录。</p>`;
  dialog.querySelector('form footer').before(mcpFields);
  const machineForm=dialog.querySelector('form');
  const updateGroupChoice=()=>{
    const executor=(a?machineForm.elements.machineRole.value:role)==='executor';
    machineForm.querySelector('[data-directory-label]').textContent=executor?'备用工作目录':'工作目录';
    machineForm.elements.workingDirectory.placeholder=executor?'资料卡片未指定目录时使用，如 D:\\work':'执行服务账号可访问的绝对目录';
    machineForm.elements.groupId.disabled=!executor;
    machineForm.elements.groupId.required=executor;
    machineForm.querySelector('[data-executor-group]').hidden=!executor;
    machineForm.querySelectorAll('fieldset').forEach(field=>{field.hidden=!executor;field.disabled=!executor});
  };
  if(a)machineForm.elements.machineRole.onchange=updateGroupChoice;
  updateGroupChoice();
  machineForm.onsubmit=async event=>{
    event.preventDefault();const f=event.target,button=f.querySelector('[type=submit]');button.disabled=true;
    const capabilities=[a?f.elements.machineRole.value:role];
    try{
      if(!a&&[...f.elements.remark.value.trim()].length>100)throw new Error('机器备注最多 100 个字符。');
      machineView.version++;
      await api(a?`/api/agents/${encodeURIComponent(a.agentId)}`:'/api/agents',{method:a?'PUT':'POST',body:JSON.stringify({...(!a?{remark:f.elements.remark.value.trim()}:{}),ip:f.elements.ip.value.trim(),port:Number(f.elements.port.value),...(f.elements.workingDirectory.value.trim()?{workingDirectory:f.elements.workingDirectory.value.trim()}:{}),groupId:capabilities.includes('executor')?(a?f.elements.groupId.value:groupId):null,capabilities,enabled:a?.enabled??true,...(!a||!capabilities.includes('executor')||f.elements.mcpEnabled.checked!==!!a.mcpInstallation?.enabled||f.elements.mcpRoot.value.trim()!==(a.mcpInstallation?.installRoot||a.mcpInstallation?.programRoot||'')?{mcpInstallation:{enabled:capabilities.includes('executor')&&f.elements.mcpEnabled.checked,platform:'windows',installRoot:f.elements.mcpRoot.value.trim()}}:{}),skillInstallation:{enabled:capabilities.includes('executor')&&f.elements.skillEnabled.checked,root:f.elements.skillRoot.value.trim()}})});
      dialog.close();await render();toast('已保存。连接信息有变化时请重新检测。');
    }catch(error){f.querySelector('.machine-error').textContent=error.message}finally{button.disabled=false;machineView.refreshing=false}
  };dialog.showModal();
}

document.addEventListener('click',async event=>{
  const button=event.target.closest('[data-machine-action]');if(!button)return;
  const action=button.dataset.machineAction,id=button.dataset.id,a=state.agents.find(x=>x.agentId===id);
  if(action==='switch-role'){
    if(machineView.role!==button.dataset.role){
      closeGroupPicker();closeMachineDetails();machineView.role=button.dataset.role;updateMachineBoard();
    }
    return;
  }
  if(action==='details'){openMachineDetails(a,button);return}
  if(action==='close-details'){closeMachineDetails();return}
  if(action==='confirm-restarted'){await confirmMachineRestart(a);return}
  if(pendingMachineActions.has(id))return;
  if(action==='delete'&&!confirm('确定删除这台机器？删除后将从机器管理和可选列表隐藏，历史记录保留。'))return;
  if(action==='group-select'){await selectGroup(id);return}
  button.disabled=true;
  if(action==='test'||action==='toggle'||action==='skill-check'||action==='delete'){
    pendingMachineActions.add(id);machineView.version++;
    document.querySelectorAll('.machine-card-actions [data-id]').forEach(b=>{if(b.dataset.id===id)b.disabled=true});
  }
  try{
    if(action==='add'||action==='edit'){openMachine(a,button.dataset.role);return}
    if(action==='refresh'){await render();return}
    if(action==='group-add'||action==='group-edit'){
      editGroup(id);return;
    }else if(action==='group-delete'){
      if(!confirm('删除这个空分组？'))return;
      await api(`/api/agent-groups/${encodeURIComponent(id)}`,{method:'DELETE'});
    }else if(action==='test'){
      button.textContent='正在检测…';
      const result=await api(`/api/agents/${encodeURIComponent(id)}/test`,{method:'POST',body:'{}'});toast(result.message);
    }else if(action==='skill-check'){
      button.textContent='正在检测…';
      const result=await api(`/api/skills/machines/${encodeURIComponent(id)}/check`,{method:'POST',body:'{}'});toast(result.message);
    }else if(action==='delete'){
      await api(`/api/agents/${encodeURIComponent(id)}`,{method:'DELETE'});
      machineRemarkDrafts.delete(id);if(machineView.selected===id)closeMachineDetails();toast('机器已删除');
    }else if(action==='toggle'){
      await api(`/api/agents/${encodeURIComponent(id)}`,{method:'PUT',body:JSON.stringify({...machineBody(a),enabled:!a.enabled})});
    }
    await render();
  }catch(error){toast(error.message)}finally{pendingMachineActions.delete(id);machineView.refreshing=false;document.querySelectorAll('.machine-card-actions [data-id]').forEach(b=>{if(b.dataset.id===id)b.disabled=false});button.disabled=false;if(action==='test')button.textContent='检测连接';if(action==='skill-check')button.textContent='检测 Skill 目录'}
});
