const state={page:"roles",roles:[],sops:[],tasks:[],agents:[],dingtalk:null,dingtalkTargets:[],dingtalkDirectory:{departments:[],people:[]},dingtalkTargetType:"GROUP",dingtalkDepartmentId:"__all__",dingtalkCollapsedDepartments:new Set(),dingtalkPersonSearch:"",gatewayOnline:false,agentsAvailable:false,agentRefreshInFlight:false,lastRuntimeRefreshAt:null,sop:{draft:null,baseline:"",selectedNodeId:null,tab:"workflow",drag:null}};
const $=s=>document.querySelector(s);
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const uid=()=>`node-${Date.now().toString(36)}-${Math.random().toString(36).slice(2,8)}`;
const DEFAULT_EXPECTED_OUTPUT="完成本步骤，并返回清晰、完整且可验证的结果。";
const MODELS=["gpt-6.1-sol","gpt-6-astra","gpt-6.2-sol","gpt-6.2-astra","gpt-6.3-astra"];
function modelOptionsHtml(value) {
  const previous=value&&!MODELS.includes(value)?`<option value="${esc(value)}" selected disabled>${esc(value)}（已停用，请重新选择）</option>`:'';
  return previous+MODELS.map(m=>`<option value="${m}" ${value===m?'selected':''}>${m}</option>`).join('');
}
const PERMISSION_LABELS={read_only:"只读",workspace_write:"工作区写入",auto_review:"自动审核",full_access:"完全访问"};

function blockedGroupOptions(selected,targets=state.dingtalkTargets) {
  return '<option value="">未启用</option>'+targets.filter(t=>t.targetType==="GROUP"&&((t.enabled&&t.available)||t.id===selected)).map(t=>`<option value="${esc(t.id)}">${esc(t.displayName)}${!t.enabled||!t.available?'（已不可用）':''}</option>`).join("");
}

async function api(path,options={}){
  const r=await fetch(path,{headers:{"Content-Type":"application/json"},...options});
  const text=await r.text();let body={};
  try{body=text?JSON.parse(text):{}}catch{body={error:text}}
  if(!r.ok)throw new Error(body.error||`请求失败（${r.status}）`);
  return body;
}
function toast(s){const e=$("#toast");e.textContent=s;e.style.display="block";setTimeout(()=>e.style.display="none",3200)}
function time(v){return v?new Date(v).toLocaleString("zh-CN",{hour12:false}):"—"}
function status(x){return `<span class="badge ${x.enabled?"":"off"}">${x.enabled?"启用中":"已停用"}</span>`}
let syncWaitFocus=null;
function setSyncWait(visible,title="正在同步公司人员",message="正在从钉钉通讯录拉取人员和部门，请勿关闭或刷新页面。"){
  const wait=$("#syncWait");
  if(visible){
    wait.classList.toggle("spinner-only",!title&&!message);
    wait.ariaLabel=title||"正在加载页面";
    wait.querySelector("strong").textContent=title;wait.querySelector("p").textContent=message;
    syncWaitFocus=document.activeElement instanceof HTMLElement?document.activeElement:null;
    document.querySelectorAll("aside,main").forEach(element=>element.inert=true);
    wait.hidden=false;wait.focus();return;
  }
  wait.hidden=true;
  document.querySelectorAll("aside,main").forEach(element=>element.inert=false);
  if(syncWaitFocus&&document.body.contains(syncWaitFocus))syncWaitFocus.focus();
  syncWaitFocus=null;
}

function showGatewayStatus(online){
  state.gatewayOnline=online;$("#gateway").className=`gateway ${online?"online":"offline"}`;$("#gateway").textContent=online?"● Python 网关正常":"● Python 网关不可用";
}
async function loadGatewayReady(){
  try{const value=await api("/api/gateway/ready");showGatewayStatus(value.ready===true)}catch{showGatewayStatus(false)}
}
async function loadAgents({preserveOnFailure=false}={}){
  try{
    const a=await api("/api/agents");state.agents=a.agents||[];state.agentsAvailable=true;
  }catch{
    state.agentsAvailable=false;if(!preserveOnFailure)state.agents=[];
  }
}
async function loadRuntime({preserveOnFailure=false}={}){
  await loadAgents({preserveOnFailure});
  state.lastRuntimeRefreshAt=new Date().toISOString();
}
async function loadBase(page=state.page){
  if(page==="tasks")state.tasks=await api("/api/task-definitions");
}
function roleTable(roles){
  return `<div class="group-table-wrap"><table class="group-table role-table" aria-label="角色列表">
    <thead><tr><th scope="col" aria-label="选择"></th><th scope="col">角色名称</th><th scope="col">状态</th><th scope="col">分组</th><th scope="col">更新时间</th><th scope="col"><span class="group-operation-label">操作</span></th></tr></thead>
    <tbody>${roles.map(role=>`<tr>
      <td>${groupCheckbox(role)}</td>
      <th scope="row" class="role-table-name">${esc(role.name)}</th>
      <td>${status(role)}</td>
      <td>${groupMark(role)}</td>
      <td class="meta">${time(role.updatedAt)}</td>
      <td><div class="actions"><button type="button" data-action="edit-role" data-id="${esc(role.id)}">编辑</button><button type="button" data-action="delete-role" data-id="${esc(role.id)}">删除</button></div></td>
    </tr>`).join('')}</tbody></table></div>`;
}
const ROLE_PAGE_SIZE=10;
let rolePage=1,rolePageGroup=null;
function renderRoleList(page=rolePage){
  const roles=state.roles.filter(groupMatches);
  const pages=Math.max(1,Math.ceil(roles.length/ROLE_PAGE_SIZE));
  rolePage=groupState.selected===rolePageGroup?Math.max(1,Math.min(page,pages)):1;
  rolePageGroup=groupState.selected;
  const content=$("#content");
  content.className="content role-list";
  if(roles.length){
    const start=(rolePage-1)*ROLE_PAGE_SIZE;
    content.innerHTML=roleTable(roles.slice(start,start+ROLE_PAGE_SIZE))+
      `<div class="run-pagination" role="group" aria-label="角色列表分页"><span aria-live="polite">第 ${rolePage} / ${pages} 页</span><div class="actions"><button type="button" data-role-page="${rolePage-1}" ${rolePage===1?"disabled":""}>上一页</button><button type="button" data-role-page="${rolePage+1}" ${rolePage===pages?"disabled":""}>下一页</button></div></div>`;
  }else content.innerHTML=roleEmptyState();
  renderCatalogActions(roles.length);
}
async function openRunTask(task){
  const {agents}=await api("/api/agents");
  const form=$("#runTaskForm");
  const machines=agents.filter(machine=>machine.groupId===task.groupId && machine.debugMode &&
    machine.enabled && machine.testStatus==="passed" && machine.capabilities.includes("executor"));
  const defaultLabel=task.dispatchMode==="fixed"?"使用 SOP 配置的固定执行机":"自动分配普通执行机";
  form.elements.executor.innerHTML=`<option value="">${defaultLabel}</option>`+machines.map(machine=>
    `<option value="${esc(machine.agentId)}">调试 · ${esc(machine.remark||machine.agentId)}（${esc(machine.ip)}:${esc(machine.port)}）</option>`).join("");
  form.dataset.taskId=task.id;
  $("#runTaskTitle").textContent="运行任务 · "+task.name;
  $("#runTaskDialog").showModal();
}
$("#runTaskDialog").addEventListener("cancel",event=>{
  if($("#runTaskForm").querySelector('[type="submit"]').disabled)event.preventDefault();
});
$("#runTaskForm").addEventListener("submit",async event=>{
  const form=event.currentTarget;
  event.preventDefault();
  const submit=form.querySelector('[type="submit"]');
  if(submit.disabled)return;
  submit.disabled=true;
  form.elements.executor.disabled=true;
  const id=form.dataset.taskId, executor=form.elements.executor.value;
  try{
    const query=executor?"?"+new URLSearchParams({debugExecutorId:executor}):"";
    const run=await api(`/api/task-definitions/${id}/runs${query}`,{method:"POST"});
    $("#runTaskDialog").close();
    if(run.requestId){
      sessionStorage.setItem("jira-start:"+id,run.requestId);
      toast("正在查找 Jira 工单，可在分发中心查看进度");
      watchJiraStart(id,run.requestId);
    }else{
      toast("任务已提交");
      window.open(run.monitorUrl,"_blank","noopener");
    }
  }catch(error){toast(error.message)}finally{submit.disabled=false;form.elements.executor.disabled=false}
});
function taskCard(x){const binding=x.dingtalkTarget?`${targetTypeLabel(x.dingtalkTarget.targetType)} ${x.dingtalkTarget.displayName}`:"未设置钉钉通知";return `<article class="card role-card task-card"><div class="role-card-selection">${groupCheckbox(x)}</div><div class="role-card-heading"><h3 title="${esc(x.name)}">${esc(x.name)}</h3>${status(x)}</div><div class="role-card-group">${groupMark(x)}${x.activeWorkflowId?'<span class="badge task-running">运行中</span>':''}</div><p class="role-card-duty">${esc(x.objective||"暂未填写任务目标")}</p><div class="task-card-context"><span title="${esc(x.sopName||'')}"><b>SOP</b>${esc(x.sopName||"未选择工作流")}</span><span title="${esc(binding)}"><b>通知</b>${esc(binding)}</span></div><div class="role-card-footer"><span class="meta">更新于 ${time(x.updatedAt)}</span><div class="actions"><button class="primary" ${!x.groupId?'disabled title="请先归组"':''} data-action="run-task" data-id="${esc(x.id)}">运行</button><button data-action="runs" data-id="${esc(x.id)}" data-name="${esc(x.name)}">记录</button><button data-action="edit-task" data-id="${esc(x.id)}">编辑</button><button data-action="copy-task" data-id="${esc(x.id)}">复制</button><button class="role-delete" data-action="delete-task" data-id="${esc(x.id)}">删除</button></div></div></article>`}

function connectionStatus(value){
  const map={connected:["已连接","online"],failed:["连接失败","offline"],disconnected:["未连接","offline"],disabled:["未启用","off"]};
  const item=map[value]||["未知","off"];
  return `<span class="connection-status ${item[1]}"><i></i>${item[0]}</span>`;
}
function renderDingTalkConfig(){
  const x=state.dingtalk||{enabled:false,clientId:"",secretConfigured:false,cardTemplateId:"",eventPollIntervalMs:1000,connectionStatus:"disabled"};
  const bindings=state.tasks.filter(t=>t.dingtalkTarget);
  $("#content").className="content";
  $("#content").innerHTML=`<section class="settings-panel">
    <div class="settings-heading"><div><h2>钉钉机器人配置</h2><p>通过官方 Stream SDK 接收群聊和卡片回调，无需开放公网地址。</p></div>${connectionStatus(x.connectionStatus)}</div>
    <form id="dingtalkForm">
      <label class="check"><input name="enabled" type="checkbox" ${x.enabled?"checked":""}> 启用钉钉机器人 Stream 长连接</label>
      <div class="grid"><label>Client ID<input name="clientId" maxlength="128" required value="${esc(x.clientId)}" placeholder="dingxxxxxxxxxxxxxxxx"></label>
      <label>Client Secret<input name="clientSecret" type="password" maxlength="512" placeholder="${x.secretConfigured?"已保存；留空表示不修改":"请输入 Client Secret"}"></label></div>
      <input type="hidden" name="cardTemplateId" value="${esc(x.cardTemplateId)}">
      <label>事件轮询间隔（毫秒）<input name="eventPollIntervalMs" type="number" min="250" max="60000" required value="${Number(x.eventPollIntervalMs)||1000}"></label>
      <div class="target-list">${bindings.length?bindings.map(t=>`<article class="target-card"><div class="target-main"><strong>${esc(t.name)}</strong><p>${targetTypeLabel(t.dingtalkTarget.targetType)}：${esc(t.dingtalkTarget.displayName)}</p></div><span class="badge ${t.dingtalkActiveWorkflowId?"":"off"}">${t.dingtalkActiveWorkflowId?"运行中":"已配置通知"}</span></article>`).join(""):'<div class="empty">尚未配置主动通知。仍可通过机器人发送任务定义名称启动。</div>'}</div>
      <div id="dingtalkTestResult" class="test-result"></div>
      <footer><button type="button" data-dingtalk-test>测试连接</button><button class="primary" type="submit">保存配置</button></footer>
    </form>
  </section><section class="settings-panel" id="blockedConfigPanel">正在加载结束通知配置…</section>`;
  loadBlockedConfig();
}
function dingtalkPayload(){
  const f=$("#dingtalkForm");
  return {enabled:f.enabled.checked,clientId:f.clientId.value.trim(),clientSecret:f.clientSecret.value.trim(),cardTemplateId:f.cardTemplateId.value.trim(),eventPollIntervalMs:Number(f.eventPollIntervalMs.value)};
}

function targetTypeLabel(value){return value==="PERSON"?"人员":"群聊"}
function fetchTargetTab(type){
  return api(type==="PERSON"?"/api/dingtalk/targets/directory":"/api/dingtalk/targets/groups");
}
function displayTargetTab(type,data,resetDepartments){
  state.dingtalkTargetType=type;
  state.dingtalkTargets=type==="PERSON"?data.people:data;
  if(type==="PERSON"){
    state.dingtalkDirectory=data;
    if(resetDepartments)state.dingtalkCollapsedDepartments=new Set(data.departments.map(d=>d.externalId));
  }
  renderDingTalkTargets();
}
async function reloadTargetTab(type,resetDepartments=false){
  const version=++pageRenderVersion;
  const data=await fetchTargetTab(type);
  if(version===pageRenderVersion&&state.page==="dingtalk-targets"){
    displayTargetTab(type,data,resetDepartments);
  }
}
function renderDingTalkTargets(){
  const configured=!!state.dingtalk?.clientId,items=state.dingtalkTargets.filter(x=>x.targetType===state.dingtalkTargetType);
  const list=state.dingtalkTargetType==="PERSON"?directoryView(configured,items):`<div class="target-list">${!configured?'<div class="empty">请先在“钉钉机器人”页面保存 Client ID 和 Client Secret。</div>':items.length?items.map(targetCard).join(""):'<div class="empty">暂无群聊，请先在目标群中 @ 机器人。</div>'}</div>`;
  $("#content").className="content target-content";
  $("#content").innerHTML=`<section class="target-panel">
    <div class="settings-heading"><div><h2>钉钉通知对象</h2><p>一个群或人员可接收多个任务的通知；通知配置不限制机器人使用权限。</p></div>${configured?'<span class="connection-status online"><i></i>应用已配置</span>':'<span class="connection-status off"><i></i>请先配置机器人</span>'}</div>
    <div class="target-toolbar"><div class="target-tabs"><button class="${state.dingtalkTargetType==="GROUP"?"active":""}" data-target-type="GROUP">群聊</button><button class="${state.dingtalkTargetType==="PERSON"?"active":""}" data-target-type="PERSON">人员</button></div>${state.dingtalkTargetType==="GROUP"?`<button data-target-refresh ${configured?"":"disabled"}>刷新群聊</button>`:`<button data-target-sync ${configured?"":"disabled"}>同步公司人员</button>`}</div>
    <p class="hint">${state.dingtalkTargetType==="GROUP"?'在群里首次 @ 机器人后，点击“刷新群聊”；管理员确认名称并启用后才可供任务定义选择。':'点击“同步公司人员”从钉钉通讯录拉取。人员“启用”控制普通通知对象选择；结束通知按姓名唯一匹配通讯录中的可用人员，不要求启用。'}</p>
    ${list}
  </section>`;
}
function directoryView(configured,people){
  if(!configured)return '<div class="empty">请先在“钉钉机器人”页面保存 Client ID 和 Client Secret。</div>';
  const departments=state.dingtalkDirectory.departments||[],ids=new Set(departments.map(x=>x.externalId));
  if(state.dingtalkDepartmentId!=="__all__"&&!ids.has(state.dingtalkDepartmentId))state.dingtalkDepartmentId="__all__";
  const selected=state.dingtalkDepartmentId,visible=filteredDirectoryPeople(people);
  return `<div class="directory-layout"><aside class="department-tree"><button class="department-node root ${selected==="__all__"?"active":""}" data-department-id="__all__"><span>全部人员</span><b>${people.length}</b></button>${departmentTree(departments,people,selected)}</aside><div class="department-people"><div class="department-heading"><strong>${selectedDepartmentName(departments,selected)}</strong><input class="person-search" data-person-search type="search" maxlength="100" placeholder="搜索人员姓名" value="${esc(state.dingtalkPersonSearch)}"><span data-person-count>${visible.length} 人</span></div><div class="target-list">${directoryPeopleHtml(visible)}</div></div></div>`;
}
function filteredDirectoryPeople(people){const selected=state.dingtalkDepartmentId,keyword=state.dingtalkPersonSearch.trim().toLocaleLowerCase("zh-CN"),departmentPeople=selected==="__all__"?people:people.filter(x=>(x.departmentIds||[]).includes(selected));return keyword?departmentPeople.filter(x=>String(x.displayName??"").toLocaleLowerCase("zh-CN").includes(keyword)):departmentPeople}
function directoryPeopleHtml(people){return people.length?people.map(targetCard).join(""):`<div class="empty">${state.dingtalkPersonSearch.trim()?"未找到匹配人员。":"该部门暂无直属人员。"}</div>`}
function refreshDirectoryPeople(){const people=state.dingtalkTargets.filter(x=>x.targetType==="PERSON"),visible=filteredDirectoryPeople(people),list=document.querySelector(".department-people .target-list"),count=document.querySelector("[data-person-count]");if(list)list.innerHTML=directoryPeopleHtml(visible);if(count)count.textContent=`${visible.length} 人`}
function departmentTree(departments,people,selected){
  const ids=new Set(departments.map(x=>x.externalId)),children=new Map(),visited=new Set();
  departments.forEach(x=>{const parent=x.parentExternalId&&ids.has(x.parentExternalId)?x.parentExternalId:"__root__";if(!children.has(parent))children.set(parent,[]);children.get(parent).push(x)});
  children.forEach(items=>items.sort((a,b)=>a.displayName.localeCompare(b.displayName,"zh-CN")));
  const branch=(parent,depth)=>((children.get(parent)||[]).map(x=>{if(visited.has(x.externalId))return "";visited.add(x.externalId);const count=people.filter(p=>(p.departmentIds||[]).includes(x.externalId)).length,hasChildren=(children.get(x.externalId)||[]).length>0,collapsed=state.dingtalkCollapsedDepartments.has(x.externalId);return `<div class="department-branch"><div class="department-row" style="--depth:${depth}">${hasChildren?`<button class="department-toggle" data-department-toggle="${esc(x.externalId)}" aria-label="${collapsed?"展开":"收起"}${esc(x.displayName)}">${collapsed?"▶":"▼"}</button>`:'<span class="department-toggle-spacer"></span>'}<button class="department-node ${selected===x.externalId?"active":""}" data-department-id="${esc(x.externalId)}"><span>${esc(x.displayName)}</span><b>${count}</b></button></div>${hasChildren&&!collapsed?branch(x.externalId,depth+1):""}</div>`}).join(""));
  return branch("__root__",0);
}
function selectedDepartmentName(departments,id){return id==="__all__"?"全部人员":departments.find(x=>x.externalId===id)?.displayName||"部门人员"}
function targetCard(x){
  const unavailable=!x.available;
  const names=state.tasks.filter(t=>t.dingtalkTargetId===x.id).map(t=>t.name).join("、");
  const owner=names?{name:names}:null;
  const name=x.targetType==="PERSON"?`<strong>${esc(x.displayName)}</strong>`:`<input data-target-name maxlength="160" value="${esc(x.displayName)}">`;
  const save=x.targetType==="PERSON"?"":'<button class="primary" data-target-save>保存</button>';
  const remove=x.targetType==="PERSON"?"":'<button data-target-delete>删除</button>';
  return `<article class="target-card" data-target-id="${x.id}"><div class="target-main"><div class="target-name"><span class="target-kind">${targetTypeLabel(x.targetType)}</span>${name}</div><p>${x.departmentDisplay?`部门：${esc(x.departmentDisplay)}`:`钉钉标识：${esc(x.externalId)}`}</p><small>最近同步：${time(x.lastSyncedAt)}${unavailable?' · 当前已不在通讯录中':''}${owner?` · 已配置通知任务：${esc(owner.name)}`:""}</small></div><label class="check"><input data-target-enabled type="checkbox" ${x.enabled?"checked":""} ${unavailable?"disabled":""}> 启用</label><div class="actions"><button data-target-test>测试</button>${save}${remove}</div></article>`;
}

function supervisorAgents(){
  return state.agents.filter(a=>Array.isArray(a.capabilities)?a.capabilities.includes("supervisor"):a.agentId==="local");
}
function runtimeAgentCard(agent){
  const view=supervisorRuntimeView(agent.agentId);
  return `<article class="runtime-agent-card ${view.state}">
    <div class="runtime-agent-heading"><div><span class="runtime-dot ${view.state}"></span><strong>${esc(agent.agentId)}</strong></div><span class="runtime-state ${view.state}">${esc(view.label)}</span></div>
    <p>${esc(view.detail)}</p>
    <dl><div><dt>默认模型</dt><dd>${esc(agent.defaultModel||"跟随执行机设置")}</dd></div><div><dt>并发容量</dt><dd>${Number(agent.supervisorCapacity)||1}</dd></div><div><dt>最近探测</dt><dd>${time(agent.checkedAt)}</dd></div><div><dt>最近在线</dt><dd>${time(agent.lastOnlineAt)}</dd></div></dl>
  </article>`;
}
function renderRuntimeStatus(){
  const agents=supervisorAgents(),counts={online:0,busy:0,offline:0,unknown:0};
  agents.forEach(agent=>{const value=supervisorRuntimeView(agent.agentId).state;counts[value==="online"?"online":value==="busy"?"busy":value==="offline"?"offline":"unknown"]++});
  const gatewayState=state.gatewayOnline?"online":"offline";
  const emptyMessage=!state.gatewayOnline?"Python 网关不可用，恢复连接后会自动显示主监督状态。":!state.agentsAvailable?"主监督列表暂时无法读取，将在 10 秒后自动重试。":"尚未登记具备主监督能力的执行机。";
  $("#content").className="content runtime-content";
  $("#content").innerHTML=`<section class="runtime-dashboard">
    <div class="runtime-overview">
      <div class="runtime-overview-head"><div><h2>运行总览</h2><p>页面可独立查看，不需要新建或打开 SOP。在线状态每 10 秒自动刷新，连续两次探测失败才显示离线。</p></div><button data-runtime-refresh ${state.agentRefreshInFlight?"disabled":""}>立即刷新</button></div>
      <div class="runtime-gateway ${gatewayState}"><span class="runtime-dot ${gatewayState}"></span><div><strong>Python 网关</strong><small>${state.gatewayOnline?"连接正常":"当前不可用"}</small></div><b>${state.gatewayOnline?"正常":"不可用"}</b></div>
      <div class="runtime-summary"><div><span class="runtime-dot online"></span><strong>${counts.online}</strong><small>在线空闲</small></div><div><span class="runtime-dot busy"></span><strong>${counts.busy}</strong><small>在线忙碌</small></div><div><span class="runtime-dot offline"></span><strong>${counts.offline}</strong><small>离线</small></div><div><span class="runtime-dot unknown"></span><strong>${counts.unknown}</strong><small>未知或停用</small></div></div>
      <p class="runtime-refreshed">最近刷新：${time(state.lastRuntimeRefreshAt)}</p>
    </div>
    <div class="runtime-supervisors"><div class="runtime-section-head"><div><h2>主监督执行机</h2><p>共 ${agents.length} 台已登记主监督；本页只展示状态，不提供运行控制。</p></div></div>${agents.length?`<div class="runtime-agent-grid">${agents.map(runtimeAgentCard).join("")}</div>`:`<div class="runtime-empty">${emptyMessage}</div>`}</div>
  </section>`;
}

async function loadSopEditor(current,refreshDraft){
  const draft=state.sop.draft,fingerprint=draftFingerprint();
  sopJiraEditor=null;
  const [summaries,roles]=await Promise.all([
    api("/api/sops/summaries"),api("/api/roles"),loadGroups("/api/agent-groups",current)
  ]);
  if(!current())return;
  const visible=summaries.filter(groupMatches);
  const selected=visible.find(s=>s.id===draft?.id);
  const replace=refreshDraft||!draft||(draft.id&&!selected);
  let detail=null;
  if(replace && (selected||visible[0])){
    detail=await api(`/api/sops/${encodeURIComponent((selected||visible[0]).id)}`);
    if(!current())return;
  }
  state.sops=summaries;state.roles=roles;
  const counts=new Map();
  for(const s of summaries)counts.set(s.groupId,(counts.get(s.groupId)||0)+1);
  for(const g of groupState.items)g.sopCount=counts.get(g.id)||0;
  if(replace && state.sop.draft===draft && draftFingerprint()===fingerprint){
    if(detail)setDraft(detail);
    else state.sop.draft=null;
  }
}

let pageRenderVersion=0;
async function render({reload=true,refreshDraft=false}={}){
  if(reload)void loadGatewayReady();
  if(state.page!=="machines"&&typeof leaveMachines==="function")leaveMachines();
  const version=++pageRenderVersion,page=state.page;
  const current=()=>version===pageRenderVersion&&state.page===page;
  if(page==="schedules"){
    $("#sopPicker").hidden=true;
    await renderSchedules(reload,current);return;
  }
  if(reload&&page==="roles"){
    const [roles]=await Promise.all([api("/api/roles/summaries"),loadGroups("/api/agent-groups",current)]);
    if(!current())return;
    state.roles=roles;
    const counts=new Map();
    for(const role of roles)counts.set(role.groupId,(counts.get(role.groupId)||0)+1);
    for(const group of groupState.items)group.roleCount=counts.get(group.id)||0;
  }else if(reload&&page==="sops"){
    await loadSopEditor(current,refreshDraft);
  }else if(reload&&page!=="dingtalk"&&page!=="dingtalk-targets")await loadGroups(page==="jira"?"/api/agent-groups":"/api/groups",current);
  if(!current())return;
  $("#sopPicker").hidden=page!=="sops";
  if(state.page==="machines"){await renderMachines();return}
  renderGroupFilter();
  if(state.page==="groups"){await renderGroups();return}
  if(state.page==="project-profiles"){await renderProjectProfiles();return}
  if(state.page==="jira"){await renderJiraRuns();return}
  if(state.page==="runs"){await renderRunCatalog();return}
  if(state.page==="skills"){await renderSkills();return}
  if(state.page==="mcps"){await renderMcps();return}
  if(page==="dingtalk"||page==="dingtalk-targets"){
    $(".toolbar").classList.add("hidden");
    const type=state.dingtalkTargetType;
    const reads=[api("/api/dingtalk/config"),api("/api/task-definitions")];
    if(page==="dingtalk-targets")reads.push(fetchTargetTab(type));
    const [config,tasks,data]=await Promise.all(reads);
    if(!current())return;
    state.dingtalk=config;state.tasks=tasks;
    if(page==="dingtalk")renderDingTalkConfig();
    else {
      if(type==="GROUP")state.dingtalkDirectory=null;
      displayTargetTab(type,data,true);
    }
    return;
  }
  if(reload&&page==="runtime")await loadRuntime();
  if(reload&&page==="tasks")await loadBase(page);
  if(!current())return;
  if(state.page==="runtime"){
    $(".toolbar").classList.add("hidden");
    renderRuntimeStatus();return;
  }
  if(state.page==="sops"){
    $(".toolbar").classList.add("hidden");
    renderSopWorkspace();return;
  }
  $(".toolbar").classList.remove("hidden");
  if(page==="roles"){renderRoleList();return}
  const data=state.tasks.filter(groupMatches);
  const content=$("#content");
  content.className="content role-grid task-grid";
  content.innerHTML=data.length?data.map(taskCard).join(""):roleEmptyState();
  renderCatalogActions(data.length);
}
function catalogLabel(){return state.page==='roles'?'角色':state.page==='tasks'?'任务':'工作流'}
function renderCatalogActions(total){
  $("#groupActions").hidden=false;
  $("#groupActions").innerHTML=`<span data-role-count data-total="${total}" role="status">共 ${total} 个${catalogLabel()}</span><span data-batch-actions hidden><button data-assign-group disabled>归组 / 改组</button><button data-clear-group-selection>取消选择</button></span>`;
}
function roleEmptyState(){
  const label=catalogLabel(),title=concreteGroup()?`这个分组还没有${label}`:`创建你的第一个${label}`;
  const detail=state.page==='roles'?"定义角色的职责，让每个工作步骤都有明确的分工。":state.page==='tasks'?"选择工作流并填写任务目标，保存后即可重复运行。":"将角色组织为串行步骤，建立可复用的工作流程。";
  return `<div class="empty role-empty"><div class="role-empty-icon" aria-hidden="true"><svg viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="9" y="5" width="30" height="38" rx="5"/><circle cx="24" cy="18" r="5"/><path d="M16 32c0-7 16-7 16 0M18 37h12"/></svg></div><h2>${title}</h2><p>${detail}</p><button data-role-create class="primary">＋ 新建${state.page==='sops'?' SOP':label}</button></div>`;
}
function updateRoleSelection(){
  if(!['roles','tasks','sops'].includes(state.page))return;
  const count=document.querySelectorAll('#content [data-group-item]:checked').length;
  const summary=$("[data-role-count]");
  if(summary)summary.textContent=count?`已选择 ${count} 个${catalogLabel()}`:`共 ${summary.dataset.total} 个${catalogLabel()}`;
  const scope=state.page==='sops'?'#sopManageDialog':'#groupActions';
  const assign=$(`${scope} [data-assign-group]`);
  if(assign)assign.disabled=count===0;
  const batch=$(`${scope} [data-batch-actions]`);if(batch)batch.hidden=count===0;
}
document.addEventListener("click",e=>{
  if(!e.target.closest('[data-clear-group-selection]'))return;
  document.querySelectorAll('#content [data-group-item]:checked').forEach(input=>{input.checked=false});
  updateRoleSelection();
});
$("#content").addEventListener("change",e=>{if(e.target.matches('[data-group-item]'))updateRoleSelection()});
function openRole(x={enabled:true}){const f=$("#roleForm");f.reset();f.id.value=x.id||"";f.version.value=x.version??0;f.name.value=x.name||"";f.duty.value=x.duty||"";f.duty.setCustomValidity("");f.enabled.checked=x.enabled!==false;bindGroupForm(f,x);$("#roleDialog").showModal()}
let roleEditorLoading=false;
async function editRole(id){
  if(roleEditorLoading)return;
  roleEditorLoading=true;
  setSyncWait(true,"","");
  let role;
  try{role=await api(`/api/roles/${encodeURIComponent(id)}`)}
  finally{roleEditorLoading=false;setSyncWait(false)}
  openRole(role);
}
$("#roleDutyText").addEventListener("input",e=>e.target.setCustomValidity(""));
function taskRequirements(x={}){return[x.objective||"",x.additionalNotes?`补充要求：\n${x.additionalNotes}`:""].filter(Boolean).join("\n\n")}
function syncTaskDingTalkTargetFields(f=$("#taskForm"),selectedId=""){const type=f.querySelector('[name="dingtalkTargetType"]:checked')?.value||"NONE",field=f.querySelector("[data-task-target-select]"),select=f.dingtalkTargetId;if(type==="NONE"){field.classList.add("hidden");select.required=false;select.innerHTML='<option value="">不配置主动通知</option>';return}const typeLabel=type==="PERSON"?"人员":"群聊",used=new Set(state.tasks.filter(t=>t.id!==f.id.value&&t.dingtalkTargetId).map(t=>t.dingtalkTargetId)),targets=state.dingtalkTargets.filter(t=>t.targetType===type&&((t.enabled&&t.available&&true)||t.id===selectedId));field.querySelector("[data-task-target-label]").textContent=`选择${typeLabel}`;field.classList.remove("hidden");select.required=true;select.innerHTML=`<option value="">${targets.length?`请选择${typeLabel}`:`暂无可选${typeLabel}`}</option>${targets.map(t=>`<option value="${t.id}" ${t.id===selectedId?"selected":""}>${esc(t.displayName)}${!t.enabled||!t.available?"（已不可用）":""}</option>`).join("")}`;select.value=selectedId||""}
let taskEditorLoading=false;
async function openTask(x={enabled:true}){
  if(taskEditorLoading)return;
  taskEditorLoading=true;
  setSyncWait(true,"正在打开任务编辑","正在加载工作流和通知对象，请稍候。");
  try{
    [state.sops,state.dingtalkTargets]=await Promise.all([api("/api/sops"),api("/api/dingtalk/targets")]);
  }catch(error){toast(error.message);return}
  finally{taskEditorLoading=false;setSyncWait(false)}
  showTaskForm(x);
}
function showTaskForm(x){
  const f=$("#taskForm");f.reset();
  f.querySelector("h2").textContent="任务定义";
  f.sopId.onchange=()=>{
    const sop=state.sops.find(s=>s.id===f.sopId.value);
    const hint=f.querySelector("[data-task-source]");
    hint.textContent=taskSourceHint(sop);
    hint.hidden=!hint.textContent;
  };
  f.id.value=x.id||"";f.name.value=x.name||"";f.objective.value=taskRequirements(x);f.additionalNotes.value="";const selectedTarget=x.dingtalkTarget||state.dingtalkTargets.find(t=>t.id===x.dingtalkTargetId),selectedType=selectedTarget?.targetType||"NONE",typeInput=f.querySelector(`[name="dingtalkTargetType"][value="${selectedType}"]`);if(typeInput)typeInput.checked=true;syncTaskDingTalkTargetFields(f,x.dingtalkTargetId||"");f.blockedNotificationGroupId.innerHTML=blockedGroupOptions(x.blockedNotificationGroupId);f.blockedNotificationGroupId.value=x.blockedNotificationGroupId||"";f.notifyDingTalk.checked=x.notifyDingTalk===true;f.enabled.checked=x.enabled!==false;
  bindGroupForm(f,x,id=>{
    const choices=taskSopChoices(x,id);
    const label=x.legacyIssueTask&&id&&!choices.length?"本组暂无可用的 SOP":"请选择同组 SOP";
    f.sopId.innerHTML=`<option value="">${label}</option>`+choices.map(s=>`<option value="${esc(s.id)}">${esc(s.name)}${s.projectMode==="collector"?"（采集）":""}</option>`).join("");
    f.sopId.value=choices.some(s=>s.id===x.sopId)?x.sopId:"";
    f.sopId.onchange();
  });
  $("#taskDialog").showModal();
}
function taskSourceHint(sop){
  if(!sop)return "请选择同组 SOP。";
  if(sop.projectMode==="collector")return "使用手动挂载的资料采集并分配工单。";
  if(sop.jira)return "按原有 Jira 领取条件执行。";
  if(sop.projectMode==="standard")return "使用原有项目资料直接执行。";
  return "";
}
function taskSopChoices(task,groupId){
  return state.sops.filter(s=>s.groupId===groupId&&(s.enabled||s.id===task.sopId)
    &&(!task.legacyIssueTask||s.acceptsIssues));
}
function taskSavePath(form){
  if(form.id.value)return "/api/task-definitions/"+form.id.value;
  return "/api/task-definitions";
}

function blankSop(){return{jiraEnabled:false,jiraJql:"",jiraProject:"",jiraStatus:"待办",jiraRoles:"Planner",jiraIssueType:"sub-bug",jiraConnectionId:"",jiraAccount:"",groupId:concreteGroup(),id:"",name:"",description:"",dispatchMode:"group",supervisorAgentId:"",supervisorTimeoutSec:7200,advanceMode:"automatic",dingtalkShowExecutionDetails:false,defaultStepModel:"gpt-6.1-sol",defaultStepReasoningEffort:null,enabled:true,steps:[]}}
function jiraFieldsFromQuery(query){
  const atom=String.raw`"(?:\\["\\]|[^"\\])*"|'(?:\\['\\]|[^'\\])*'|[\p{L}\p{N}_-]+`;
  const selection=String.raw`=\s*(?:${atom})|IN\s*\(\s*(?:${atom})(?:\s*,\s*(?:${atom}))*\s*\)`;
  const pattern=String.raw`^\s*project\s*=\s*(${atom})(?:\s+AND\s+status\s*(${selection}))?(?:\s+AND\s+assignee\s*=\s*currentUser\(\s*\))?(?:\s+AND\s+"处理角色"\s*(=\s*(?:${atom})|IN\s*\(\s*(?:${atom})(?:\s*,\s*(?:${atom}))*\s*\)))?(?:\s+AND\s+issuetype\s*(${selection}))?\s*$`;
  const match=new RegExp(pattern,'iu').exec(query||'');
  if(!match)return null;
  const decode=value=>/^['"]/.test(value)?value.slice(1,-1).replace(/\\(["'\\])/g,'$1'):value;
  const statusValues=match[2]?match[2].replace(/^(?:=\s*|IN\s*\(\s*)/i,''):null;
  const status=statusValues?[...statusValues.matchAll(new RegExp(atom,'gu'))].map(m=>decode(m[0])).map(v=>v==='10205'?'待办':v).join(', '):'待办';
  const roleValues=match[3]?match[3].replace(/^(?:=\s*|IN\s*\(\s*)/i,'').replace(/\)\s*$/,''):null;
  const roles=roleValues?[...roleValues.matchAll(new RegExp(atom,'gu'))].map(m=>decode(m[0])).join(', '):'Planner';
  return {project:decode(match[1]),status:status==="10205"?"待办":status,roles,issueType:match[4]?[...match[4].replace(/^(?:=\s*|IN\s*\(\s*)/i,'').matchAll(new RegExp(atom,'gu'))].map(m=>decode(m[0])).join(', '):''};
}
function jiraRoleValues(value){return [...new Set((value??'Planner').split(/[,，]/).map(v=>v.trim()).filter(Boolean))]}
function sopJiraQuery(d){
  const project=(d.jiraProject||"").trim();
  const quote=value=>'"'+value.replace(/\\/g,'\\\\').replace(/"/g,'\\"')+'"';
  const statuses=[...new Set((d.jiraStatus||'').split(/[,，]/).map(v=>v.trim()).filter(Boolean).map(v=>v==='待办'||v==='10205'?'10205':quote(v)))];
  const status=statuses.length===1?'= '+statuses[0]:'IN ('+statuses.join(', ')+')';
  const roles=jiraRoleValues(d.jiraRoles),issueTypes=jiraRoleValues(d.jiraIssueType||'');
  return 'project = '+quote(project)+' AND status '+status+' AND assignee = currentUser() AND "处理角色" '+(roles.length===1?'= '+quote(roles[0]):'IN ('+roles.map(quote).join(', ')+')')+(issueTypes.length?' AND issuetype '+(issueTypes.length===1?'= '+quote(issueTypes[0]):'IN ('+issueTypes.map(quote).join(', ')+')'):'');
}
function validateSopJira(d){
  if(!d.jiraEnabled)return "";
  const project=(d.jiraProject||"").trim();
  if(/[\u0000-\u001f]/.test(d.jiraProject||""))return "Jira 项目名称不能包含换行或控制字符。";
  if(!project)return "请选择 Jira 项目。";
  if(/[\u0000-\u001f]/.test(d.jiraStatus||""))return "Jira 状态不能包含换行或控制字符。";
  if(!(d.jiraStatus||'').split(/[,，]/).some(v=>v.trim()))return "请选择 Jira 状态。";
  if(/[\u0000-\u001f]/.test((d.jiraRoles||'')+(d.jiraIssueType||'')))return "处理角色和工单类型不能包含换行或控制字符。";
  if(!jiraRoleValues(d.jiraRoles).length)return "请选择至少一个处理角色。";
  if(sopJiraQuery(d).length>4000)return "Jira 项目名称或状态过长，请缩短后重试。";
  return "";
}
function normalizeStep(s){const permissionProfile=s.permissionProfile||(s.writeEnabled===true?"workspace_write":"read_only");return{...s,_clientId:s._clientId||uid(),displayName:s.displayName||"",instruction:s.instruction||"",expectedOutput:s.expectedOutput||DEFAULT_EXPECTED_OUTPUT,executorType:s.executorType||"local",agentId:s.agentId||"",workingDirectory:s.workingDirectory||"",permissionProfile,writeEnabled:permissionProfile!=="read_only",modelOverride:s.modelOverride||null,reasoningEffortOverride:s.reasoningEffortOverride||null,timeoutSec:s.timeoutSec||1800,skills:[...(s.skills||[])],mcps:[...(s.mcps||[])]}}
function setDraft(sop){
  const jiraFields=jiraFieldsFromQuery(sop.jira?.jql);
  const copy={...blankSop(),...sop,jiraEnabled:!!sop.jira,jiraJql:sop.jira?.jql||"",jiraProject:jiraFields?.project||"",jiraStatus:jiraFields?.status||"待办",jiraRoles:jiraFields?.roles??"Planner",jiraIssueType:jiraFields?.issueType??"sub-bug",jiraAccount:sop.jira?.account||"",jiraConnectionId:sop.jira?.connectionId||"",dispatchMode:"group",legacyFixed:!!sop.id&&sop.dispatchMode!=="group",supervisorAgentId:"",steps:(sop.steps||[]).map(s=>normalizeStep({...s,agentId:"",workingDirectory:""}))};
  state.sop.original=sop.id?sop:null;state.sop.draft=copy;state.sop.selectedNodeId=copy.steps[0]?._clientId||null;state.sop.tab="workflow";state.sop.baseline=draftFingerprint(copy);
}
function sopProfileMode(d){
  const saved=state.sop.original;
  if(saved&&saved.id===d.id&&(saved.projectProfileId||"")===(d.projectProfileId||"")&&["standard","business"].includes(saved.projectMode))return saved.projectMode;
  return d.projectProfileId?"collector":null;
}
function sopPayload(d=state.sop.draft){
  const mode=sopProfileMode(d);
  return{...(mode?{projectProfileId:d.projectProfileId||null,projectMode:mode}:{}),jira:d.jiraEnabled&&!mode?{jql:sopJiraQuery(d),connectionId:d.jiraConnectionId||""}:null,groupId:d.groupId,name:d.name.trim(),description:(d.description||"").trim(),dispatchMode:"group",supervisorTimeoutSec:Number(d.supervisorTimeoutSec),advanceMode:d.advanceMode||"automatic",dingtalkShowExecutionDetails:d.dingtalkShowExecutionDetails===true,defaultStepModel:d.defaultStepModel,defaultStepReasoningEffort:d.defaultStepReasoningEffort||null,enabled:d.enabled!==false,steps:d.steps.map(s=>({id:s.id||undefined,displayName:(s.displayName||"").trim(),roleId:s.roleId,instruction:(s.instruction||"").trim(),expectedOutput:(s.expectedOutput||DEFAULT_EXPECTED_OUTPUT).trim(),permissionProfile:s.permissionProfile||"read_only",writeEnabled:(s.permissionProfile||"read_only")!=="read_only",modelOverride:s.modelOverride||null,reasoningEffortOverride:s.reasoningEffortOverride||null,timeoutSec:Number(s.timeoutSec),skills:[...(s.skills||[])],mcps:[...(s.mcps||[])]}))}}
function draftFingerprint(d=state.sop.draft){return d?JSON.stringify(sopPayload(d)):""}
function isSopDirty(){return !!state.sop.draft&&draftFingerprint()!==state.sop.baseline}
function confirmDiscard(){return !isSopDirty()||confirm("当前工作流有未保存的修改，确定放弃吗？")}
function discardSopChanges(){
  const saved=state.sop.original;
  if(saved)setDraft(saved);else{state.sop.draft=null;state.sop.baseline="";state.sop.selectedNodeId=null;state.sop.tab="workflow"}
}
function selectedStep(){return state.sop.draft?.steps.find(s=>s._clientId===state.sop.selectedNodeId)||null}
function roleById(id){return state.roles.find(r=>r.id===id)}
function syncDirtyUi(){
  const dirty=isSopDirty(),label=document.querySelector(".canvas-toolbar small"),reset=document.querySelector("[data-sop-reset]");
  if(label)label.textContent=dirty?"有未保存修改":"所有修改已保存";
  if(reset)reset.disabled=!dirty;
}

function renderSopWorkspace(){
  queueMicrotask(()=>loadSopJiraOptions());
  queueMicrotask(()=>{if(typeof loadProfileChoices==="function")loadProfileChoices(document.querySelector('[data-sop-field="projectProfileId"]'),state.sop.draft)});
  sopSelectionVersion++;
  $("#content").className="content sop-content";
  renderSopPicker();
  $("#groupActions").hidden=true;
  $("#groupActions").innerHTML='';
  if(!state.sop.draft&&!visibleSops().length){$("#content").innerHTML=roleEmptyState();return}
  $("#content").innerHTML=`<div class="sop-workspace">
    <section class="sop-canvas-panel">
      <div class="canvas-toolbar"><div><strong>${esc(state.sop.draft?.name||"未命名工作流")}</strong><small>${isSopDirty()?"有未保存修改":"所有修改已保存"}</small></div><div class="canvas-actions"><button data-sop-reset ${!isSopDirty()?"disabled":""}>撤销修改</button><button class="primary" data-sop-save>保存工作流</button></div></div>
      <div class="role-palette"><div class="palette-label"><strong>角色库</strong><small>拖入下方画布添加步骤</small></div><div class="role-palette-list">${rolePaletteHtml()}</div></div>
      <div class="flow-canvas" data-flow-canvas>${flowHtml()}</div>
    </section>
    <aside class="sop-inspector-panel">${inspectorHtml()}</aside>
  </div><dialog id="sopManageDialog" class="wide" aria-labelledby="sopManageTitle"><div class="sop-manage-body"><button type="button" class="dialog-close" data-dialog-close aria-label="关闭弹窗" title="关闭">×</button><h2 id="sopManageTitle">管理工作流</h2><div class="group-actions"><span data-role-count data-total="${visibleSops().length}" role="status">共 ${visibleSops().length} 个工作流</span><span data-batch-actions hidden><button data-assign-group>归组 / 改组</button><button data-clear-group-selection>取消选择</button></span></div><div class="sop-manage-list">${sopListHtml()}</div><footer><button data-dialog-close>关闭</button></footer></div></dialog>`;
}
function renderSopPicker(){
  const draft=state.sop.draft,items=visibleSops();
  $('#sopPicker').hidden=false;
  $('#sopPicker').innerHTML=`<label class="sop-picker-label"><span>工作流</span><select aria-label="选择工作流" data-sop-picker ${!items.length?'disabled':''}>${!draft?.id?`<option value="">${draft?'新建工作流（未保存）':'暂无工作流'}</option>`:''}${items.map(s=>`<option value="${esc(s.id)}" ${s.id===draft?.id?'selected':''}>${esc(s.name)}${s.enabled?'':'（已停用）'}</option>`).join('')}</select></label><button data-sop-manage ${!items.length?'disabled':''}>管理工作流</button>`;
}
$('#sopPicker').addEventListener('change',async e=>{
  if(!e.target.matches('[data-sop-picker]')||!e.target.value)return;
  const picker=e.target;picker.disabled=true;
  try{await selectSop(picker.value)}catch(error){toast(error.message)}
  finally{picker.value=state.sop.draft?.id||'';picker.disabled=false}
});
$('#sopPicker').addEventListener('click',e=>{
  if(e.target.closest('[data-sop-manage]'))$('#sopManageDialog')?.showModal();
});
function sopListHtml(){
  if(!visibleSops().length)return `<div class="sop-list-empty"><b>还没有工作流</b><span>点击上方“＋”开始创建</span></div>`;
  return visibleSops().map(s=>`<article class="sop-list-item ${state.sop.draft?.id===s.id?"active":""}"><div>${groupCheckbox(s)}<strong>${esc(s.name)}</strong>${status(s)}</div><div>${groupMark(s)}</div><small>${s.stepCount} 个步骤 · ${time(s.updatedAt)}</small><button data-sop-delete="${esc(s.id)}" title="删除工作流">删除</button></article>`).join("");
}
function rolePaletteHtml(){
  const enabled=state.roles.filter(r=>r.enabled&&r.groupId&&r.groupId===state.sop.draft?.groupId);
  if(!enabled.length)return `<span class="palette-empty">没有可用角色，请先在角色管理中启用角色</span>`;
  return enabled.map(r=>`<div class="role-chip" draggable="true" data-drag-role="${r.id}" title="${esc(r.duty)}"><i>${esc(r.name.slice(0,1))}</i><span>${esc(r.name)}</span><b>＋</b></div>`).join("");
}
function dropZone(index){return `<div class="flow-drop-zone" data-drop-index="${index}"><span>放到这里</span></div>`}
function flowHtml(){
  const d=state.sop.draft;
  if(!d)return `<div class="canvas-empty"><b>选择或新建一个工作流</b><span>工作流节点会显示在这里</span></div>`;
  if(!d.steps.length)return `<div class="canvas-empty canvas-drop-empty" data-drop-index="0"><div class="drop-icon">↳</div><b>拖动角色到这里</b><span>角色将按照从上到下的顺序严格串行执行</span></div>`;
  return `<div class="flow-list">${d.steps.map((s,i)=>`${dropZone(i)}${nodeHtml(s,i)}`).join("")}${dropZone(d.steps.length)}</div>`;
}
function nodeHtml(s,index){
  const role=roleById(s.roleId)||{name:s.roleName||"未知角色",duty:s.roleDuty||"角色已不存在",enabled:false};
  return `<article class="flow-node ${state.sop.selectedNodeId===s._clientId?"selected":""}" draggable="true" data-node-id="${s._clientId}">
    <div class="node-order"><span>${index+1}</span><i></i></div>
    <div class="node-body"><div class="node-top"><div class="node-role"><i>${esc(role.name.slice(0,1))}</i><div><strong>${esc(s.displayName||role.name)}</strong><small>${esc(role.name)}${role.enabled===false?" · 已停用":""}</small></div></div><div class="node-buttons"><button data-node-shift="-1" data-node-shift-id="${s._clientId}" title="上移节点" ${index===0?"disabled":""}>↑</button><button data-node-shift="1" data-node-shift-id="${s._clientId}" title="下移节点" ${index===state.sop.draft.steps.length-1?"disabled":""}>↓</button><button data-node-remove="${s._clientId}" title="移除节点">×</button><span class="node-drag" title="按住拖动排序">⠿</span></div></div>
    <p>${esc(s.instruction||roleById(s.roleId)?.duty||"暂无角色提示词")}</p><div class="node-meta"><span>${esc(s.modelOverride||`继承 ${state.sop.draft.defaultStepModel}`)}</span><span>按组自动分配</span><span>${s.timeoutSec||1800} 秒</span></div></div>
  </article>`;
}
function inspectorHtml(){
  queueMicrotask(refreshEffortControls);
  const hasNode=!!selectedStep();
  return `<div class="inspector-tabs"><button class="${state.sop.tab==="workflow"?"active":""}" data-inspector-tab="workflow">流程设置</button><button class="${state.sop.tab==="node"?"active":""}" data-inspector-tab="node" ${hasNode?"":"disabled"}>节点设置</button></div><div class="inspector-body">${state.sop.tab==="node"&&hasNode?nodeInspectorHtml(selectedStep()):workflowInspectorHtml()}</div>`;
}
function sopProfileHint(d){
  const mode=sopProfileMode(d);
  if(mode==="standard")return "旧配置保留普通执行和原资料。更换资料后将改为采集。";
  if(mode==="business")return "旧配置保留工单领取规则，优先使用工单资料。若需改为采集，请先解除工单任务引用。";
  if(mode==="collector")return "已挂载采集资料。运行时查询并分类工单，该流程不接收工单。";
  if(d.jiraEnabled)return "当前使用旧 Jira 领取条件。挂载资料将替换旧条件，改为采集。";
  return "手动挂载资料后用于采集。未挂载时直接执行，收到采集流程分配的工单后转为自动接单。";
}
function workflowInspectorHtml(){
  const d=state.sop.draft;if(!d)return `<div class="inspector-empty">请先选择工作流</div>`;
  return `<div class="inspector-heading"><strong>工作流配置</strong><small>设置工作流的基础运行参数</small></div>
    <label>所属分组 *<select data-sop-field="groupId" required ${d.autoReceive?"disabled":""}>${groupOptions(d.groupId)}</select></label>
    <label>工作流名称 *<input data-sop-field="name" maxlength="100" value="${esc(d.name)}" placeholder="例如：需求开发与质量验收"></label>
    <label>步骤默认模型<select data-sop-field="defaultStepModel">${modelOptionsHtml(d.defaultStepModel)}</select></label>
    <div data-effort-control="workflow">${effortControlHtml()}</div>
    <label>步骤流转方式<select data-sop-field="advanceMode"><option value="automatic" ${d.advanceMode==="automatic"?"selected":""}>全自动（完成后立即继续）</option><option value="semi_automatic" ${d.advanceMode==="semi_automatic"?"selected":""}>半自动（等待确认，遇阻先讨论）</option></select></label>
    <p class="meta">启动时自动选择空闲监督机和本组执行机；本次全部步骤在同一台执行机、同一工作目录执行。</p>${d.legacyFixed?'<p class="meta">此 SOP 仍保存着旧机器设置，点击保存后，新运行改用分组调度。历史运行快照保持原样。</p>':''}
    ${d.autoReceive?"":`
    <label>采集资料（选填）<select data-sop-field="projectProfileId" ${d.groupId?"":"disabled"}><option value="">未挂载资料</option>${d.projectProfileId?`<option selected value="${esc(d.projectProfileId)}">当前资料</option>`:''}</select></label>
    <p class="meta">${sopProfileHint(d)}</p>`}
    ${d.jiraEnabled?`<label class="check"><input data-sop-field="jiraEnabled" type="checkbox" checked>使用已保存的旧 Jira 领取条件</label>`:''}
    ${d.jiraEnabled?sopJiraOptionsHtml(d):''}
    <label>主监督最长时间（秒）<input data-sop-field="supervisorTimeoutSec" type="number" min="10" max="43200" value="${d.supervisorTimeoutSec}"><small>最多 43200 秒（12 小时），保存后用于新运行。</small></label>
    <label class="check"><input data-sop-field="dingtalkShowExecutionDetails" type="checkbox" ${d.dingtalkShowExecutionDetails?"checked":""}> 钉钉显示思考过程和工具调用</label>
    <p class="meta">关闭后仍发送进度说明、步骤结果和确认通知。修改仅对新运行生效。</p>
    <label class="check"><input data-sop-field="enabled" type="checkbox" ${d.enabled?"checked":""}> 启用该工作流</label>`;
}
function suggestedAgents(capability){
  const supervisor=state.agents.find(a=>a.agentId===state.sop.draft?.supervisorAgentId);
  return state.agents.filter(a=>a.groupId===(state.sop.draft?.groupId||concreteGroup())&&a.enabled!==false&&a.capabilities?.includes(capability)&&(capability!=="executor"||a.groupId===supervisor?.groupId));
}
function supervisorRuntimeView(agentId){
  if(!state.gatewayOnline)return{state:"unknown",label:"状态未知",detail:"Python 网关不可用"};
  if(!state.agentsAvailable)return{state:"unknown",label:"状态未知",detail:"主监督状态暂时无法读取"};
  const agent=state.agents.find(a=>a.agentId===agentId);
  if(!agent)return{state:"unregistered",label:"未登记",detail:"该 ID 不在当前执行机列表中"};
  if(agent.enabled===false)return{state:"disabled",label:"已停用",detail:"该主监督已在网关配置中停用"};
  const checked=agent.checkedAt?`最近检查 ${new Date(agent.checkedAt).toLocaleTimeString("zh-CN",{hour12:false})}`:"正在等待首次检查";
  if(agent.connectionStatus==="online"&&agent.availability==="busy")return{state:"busy",label:"在线忙碌",detail:checked};
  if(agent.connectionStatus==="online")return{state:"online",label:"在线空闲",detail:checked};
  if(agent.connectionStatus==="offline")return{state:"offline",label:"离线",detail:checked};
  return{state:"unknown",label:"状态未知",detail:checked};
}
function supervisorSelectionStatusHtml(agentId){
  const view=supervisorRuntimeView(agentId||"");
  return `<small class="agent-selection-status ${view.state}" data-supervisor-selection-status><i></i><span>${esc(view.label)}</span><b>${esc(view.detail)}</b></small>`;
}
function agentChoiceButtons(capability,scope){
  const agents=suggestedAgents(capability);
  return agents.length?agents.map(a=>{
    const remark=a.remark?.trim(),address=agentDisplayLabel({...a,remark:''});
    if(capability!=="supervisor")return `<button type="button" class="agent-choice" data-agent-choice="${scope}" data-agent-id="${esc(a.agentId)}" title="${esc(agentDisplayLabel(a))}${a.defaultModel?` · ${esc(a.defaultModel)}`:''}"><span class="agent-choice-main"><span>${esc(remark||address)}</span></span>${a.defaultModel?`<small class="agent-choice-model">${esc(a.defaultModel)}</small>`:""}${remark?`<span class="agent-choice-address">${esc(address)}</span>`:''}</button>`;
    const view=supervisorRuntimeView(a.agentId);
    return `<button type="button" class="agent-choice agent-supervisor-choice" data-agent-choice="${scope}" data-agent-id="${esc(a.agentId)}" title="${esc(agentDisplayLabel(a))} · ${esc(view.detail)}"><span class="agent-choice-main"><i class="agent-status-dot ${view.state}"></i><span>${esc(remark||address)}</span></span><small class="agent-runtime-status ${view.state}">${esc(view.label)}</small>${remark?`<span class="agent-choice-address">${esc(address)}</span>`:''}</button>`;
  }).join(""):'<span class="agent-picker-empty">暂无可用建议</span>';
}
function agentDisplayLabel(agent){
  const host=agent.ip||agent.name||agent.agentId;
  const address=agent.port?`${host.includes(':')?`[${host}]`:host}:${agent.port}`:host;
  return agent.remark?.trim()?`${agent.remark.trim()}（${address}）`:address;
}
function agentSelectionLabel(agentId){
  if(!agentId)return "";
  const agent=state.agents.find(a=>a.agentId===agentId);
  if(!agent)return `${agentId}（${state.agentsAvailable?'不可用':'状态未知'}）`;
  return agentDisplayLabel(agent)+(agent.enabled===false?'（已停用）':'');
}
function updateAgentRuntimeUi(){
  document.querySelectorAll('[data-agent-display]').forEach(input=>{
    const scope=input.dataset.agentDisplay;
    const id=scope==='supervisor'?state.sop.draft?.supervisorAgentId:selectedStep()?.agentId;
    input.value=agentSelectionLabel(id);input.title=input.value;
    input.closest('.agent-picker').querySelector('.agent-picker-menu').innerHTML=agentChoiceButtons(scope==='supervisor'?'supervisor':'executor',scope);
  });
  const selected=document.querySelector("[data-supervisor-selection-status]");
  if(selected){const view=supervisorRuntimeView(state.sop.draft?.supervisorAgentId||"");selected.className=`agent-selection-status ${view.state}`;selected.innerHTML=`<i></i><span>${esc(view.label)}</span><b>${esc(view.detail)}</b>`}
}
async function refreshAgentRuntimeStatuses(){
  if(document.hidden)return;
  void loadGatewayReady();
  if(state.page==="machines"){await refreshMachineStatuses();return}
  if(state.page!=="runtime"||state.agentRefreshInFlight)return;
  state.agentRefreshInFlight=true;
  try{await loadRuntime({preserveOnFailure:true})}finally{state.agentRefreshInFlight=false}
  if(state.page==="runtime")renderRuntimeStatus();
}
function agentPermissionProfiles(agentId){
  const agent=state.agents.find(a=>a.agentId===agentId);if(!agent)return["read_only"];
  if(Array.isArray(agent.permissionProfiles)&&agent.permissionProfiles.length)return agent.permissionProfiles;
  return agent.allowWrite?["read_only","workspace_write"]:["read_only"];
}
function permissionOptions(step){
  const allowed=state.sop.draft?.dispatchMode==="group"?Object.keys(PERMISSION_LABELS):agentPermissionProfiles(step.agentId);
  return allowed.map(value=>`<option value="${value}" ${step.permissionProfile===value?"selected":""}>${PERMISSION_LABELS[value]||value}</option>`).join("");
}
function nodeInspectorHtml(s){
  const role=roleById(s.roleId)||{name:s.roleName||"未知角色",duty:s.roleDuty||"",enabled:false};
  return `<div class="inspector-heading"><strong>节点配置</strong><small>步骤由上到下严格串行执行</small></div>
    <div class="selected-role"><i>${esc(role.name.slice(0,1))}</i><div><strong>${esc(role.name)}</strong><small>${esc(role.duty||"暂无职责说明")}</small></div>${role.enabled===false?'<b>已停用</b>':""}</div>
    <label>显示名称 *<input data-node-field="displayName" value="${esc(s.displayName)}"></label>
    <div class="instruction-field"><span class="field-title">步骤执行要求 <em class="instruction-source ${s.instruction.trim()?"custom":"inherited"}">${s.instruction.trim()?"自定义":"继承角色"}</em></span><button type="button" data-instruction-edit aria-haspopup="dialog" aria-controls="instructionDialog">编辑</button></div>
    <p class="meta">沿用本次运行分配的执行机与工作目录。备用工作目录在机器管理中配置。</p>
    <label>模型<select data-node-field="modelOverride"><option value="">继承工作流默认模型</option>${modelOptionsHtml(s.modelOverride)}</select></label>
    <div data-effort-control="node">${effortControlHtml(s)}</div>
    <div class="inspector-grid"><label>超时（秒）<input data-node-field="timeoutSec" type="number" min="10" max="7200" value="${s.timeoutSec}"></label></div>
    <label>权限档位<select data-node-field="permissionProfile">${permissionOptions(s)}</select></label>
    <details class="inspector-advanced"><summary>高级设置</summary>
      <label>Skill 标签<input data-node-field="skills" value="${esc(s.skills.join(", "))}" placeholder="多个标签用逗号分隔"></label>
      <label>MCP 标签<input data-node-field="mcps" value="${esc(s.mcps.join(", "))}" placeholder="多个标签用逗号分隔"></label>
    </details>`;
}

function addRoleNode(roleId,index){
  const role=roleById(roleId);if(!role||!role.enabled)return;
  const node=normalizeStep({roleId:role.id,roleName:role.name,roleDuty:role.duty,displayName:role.name,instruction:"",timeoutSec:3600,permissionProfile:"full_access"});
  state.sop.draft.steps.splice(index,0,node);state.sop.selectedNodeId=node._clientId;state.sop.tab="node";renderSopWorkspace();
}
function moveNode(nodeId,index){
  const steps=state.sop.draft.steps,from=steps.findIndex(s=>s._clientId===nodeId);if(from<0)return;
  const [node]=steps.splice(from,1);if(from<index)index--;steps.splice(Math.max(0,Math.min(index,steps.length)),0,node);state.sop.selectedNodeId=nodeId;renderSopWorkspace();
}
function shiftNode(nodeId,delta){
  const steps=state.sop.draft.steps,from=steps.findIndex(s=>s._clientId===nodeId),to=from+delta;
  if(from<0||to<0||to>=steps.length)return;
  [steps[from],steps[to]]=[steps[to],steps[from]];state.sop.selectedNodeId=nodeId;state.sop.tab="node";renderSopWorkspace();
}
function updateField(target,obj,field){
  if(target.type==="checkbox")obj[field]=target.checked;
  else if(target.type==="number")obj[field]=Number(target.value);
  else if(field==="skills"||field==="mcps")obj[field]=target.value.split(",").map(v=>v.trim()).filter(Boolean);
  else if(["modelOverride","reasoningEffortOverride","defaultStepReasoningEffort"].includes(field))obj[field]=target.value||null;
  else obj[field]=target.value;
}
function validateSop(){
  const d=state.sop.draft;if(!d)return"请先选择或新建工作流。";if(!d.groupId||!groupState.items.some(g=>g.id===d.groupId))return"请先选择有效分组。";if(!d.name.trim())return"请输入工作流名称。";
  if(d.steps.some(step=>roleById(step.roleId)?.groupId!==d.groupId))return"步骤角色必须属于当前分组。";
  if(!d.steps.length)return"请至少拖入一个角色节点。";
  const jiraError=validateSopJira(d);if(jiraError)return jiraError;
  if(d.supervisorTimeoutSec<10||d.supervisorTimeoutSec>43200)return"主监督最长时间必须在 10 到 43200 秒（12 小时）之间。";
  for(let i=0;i<d.steps.length;i++){
    const s=d.steps[i];if(!s.displayName.trim())return`请填写第 ${i+1} 个节点的显示名称。`;
    if(s.timeoutSec<10||s.timeoutSec>7200)return`第 ${i+1} 个节点的超时必须在 10 到 7200 秒之间。`;
  }
  return"";
}
async function saveSop(){
  const message=validateSop();if(message){toast(message);return}
  if(state.sop.saving)return;state.sop.saving=true;
  const saveButton=document.querySelector("[data-sop-save]");if(saveButton)saveButton.textContent="正在保存…";
  document.querySelectorAll("body>aside,main").forEach(el=>el.inert=true);
  try{
  const d=state.sop.draft,saved=await api(d.id?`/api/sops/${d.id}`:"/api/sops",{method:d.id?"PUT":"POST",body:JSON.stringify(sopPayload())});
  setDraft(saved);await render();toast("SOP 工作流已保存");
  }finally{state.sop.saving=false;document.querySelectorAll("body>aside,main").forEach(el=>el.inert=false);if(saveButton)saveButton.textContent="保存工作流";}
}
let sopSelectionVersion=0;
async function selectSop(id){
  if(state.sop.draft?.id===id)return false;if(!confirmDiscard())return false;
  const version=++sopSelectionVersion,pageVersion=pageRenderVersion,group=groupState.selected,before=draftFingerprint();
  const saved=await api(`/api/sops/${encodeURIComponent(id)}`);
  if(version!==sopSelectionVersion||state.page!=='sops'||pageVersion!==pageRenderVersion||group!==groupState.selected)return false;
  if(before!==draftFingerprint()){toast('工作流已有新修改，请重新选择。');return false}
  setDraft(saved);renderSopWorkspace();return true;
}
function startNewSop(){if(!concreteGroup())return chooseGroup(()=>startNewSop());if(!confirmDiscard())return;setDraft(blankSop());renderSopWorkspace();setTimeout(()=>document.querySelector('[data-sop-field="name"]')?.focus(),0)}

$("#roleForm").addEventListener("submit",async e=>{e.preventDefault();const f=e.currentTarget;if(f.dataset.saving)return;if(!f.duty.value.trim()){f.duty.setCustomValidity("请填写角色职责");f.duty.reportValidity();return}f.dataset.saving="true";const submit=f.querySelector("button.primary");submit.disabled=true;const b={groupId:f.elements.groupId.value,name:f.name.value,duty:f.duty.value,enabled:f.enabled.checked};try{if(f.id.value){b.version=Number(f.version.value);await api(`/api/roles/${f.id.value}`,{method:"PUT",body:JSON.stringify(b)})}else await api("/api/roles",{method:"POST",body:JSON.stringify(b)});$("#roleDialog").close();toast("角色已保存");render()}catch(x){toast(x.message)}finally{delete f.dataset.saving;submit.disabled=false}});
$("#taskForm").addEventListener("submit",async e=>{e.preventDefault();const f=e.currentTarget;if(f.dataset.saving)return;f.dataset.saving="true";const submit=f.querySelector("button.primary");submit.disabled=true;const b={groupId:f.elements.groupId.value,name:f.name.value,objective:f.objective.value,sopId:f.sopId.value,additionalNotes:f.additionalNotes.value,enabled:f.enabled.checked,dingtalkTargetId:f.dingtalkTargetId.value||null,notifyDingTalk:f.notifyDingTalk.checked,blockedNotificationGroupId:f.blockedNotificationGroupId.value};try{await api(taskSavePath(f),{method:f.id.value?"PUT":"POST",body:JSON.stringify(b)});$("#taskDialog").close();toast("任务定义已保存");render()}catch(x){toast(x.message)}finally{delete f.dataset.saving;submit.disabled=false}});
document.addEventListener("click",e=>{const button=e.target.closest("[data-dialog-close]");if(button){const dialog=button.closest("dialog");if(dialog&&dialog.dispatchEvent(new Event("cancel",{cancelable:true})))dialog.close()}});
$("#taskForm").addEventListener("change",e=>{if(e.target.name==="dingtalkTargetType")syncTaskDingTalkTargetFields(e.currentTarget)});

$("#content").addEventListener("click",async e=>{
  let botTestButton=null;
  try{
    const pageButton=e.target.closest('[data-role-page]');
    if(pageButton){renderRoleList(Number(pageButton.dataset.rolePage));return}
    if(e.target.closest('[data-role-create]')){if(state.page==='sops')startNewSop();else if(state.page==='tasks')openTask();else openRole();return}
    const runtimeRefresh=e.target.closest("[data-runtime-refresh]");
    if(runtimeRefresh){runtimeRefresh.disabled=true;await refreshAgentRuntimeStatuses();return}
    const pickerToggle=e.target.closest("[data-agent-menu-toggle]");
    if(pickerToggle){
      const menu=pickerToggle.closest(".agent-picker").querySelector(".agent-picker-menu"),opening=menu.hidden;
      document.querySelectorAll(".agent-picker-menu").forEach(item=>item.hidden=true);
      document.querySelectorAll("[data-agent-menu-toggle]").forEach(item=>item.setAttribute("aria-expanded","false"));
      menu.hidden=!opening;pickerToggle.setAttribute("aria-expanded",String(opening));return;
    }
    const agentChoice=e.target.closest("[data-agent-choice]");
    if(agentChoice){
      if(agentChoice.dataset.agentChoice==="supervisor"&&state.sop.draft){state.sop.draft.supervisorAgentId=agentChoice.dataset.agentId;renderSopWorkspace();return}
      const step=selectedStep();if(agentChoice.dataset.agentChoice==="executor"&&step){step.agentId=agentChoice.dataset.agentId;if(!agentPermissionProfiles(step.agentId).includes(step.permissionProfile)){step.permissionProfile="read_only";step.writeEnabled=false}renderSopWorkspace();return}
    }
    if(!e.target.closest(".agent-picker")){document.querySelectorAll(".agent-picker-menu").forEach(item=>item.hidden=true);document.querySelectorAll("[data-agent-menu-toggle]").forEach(item=>item.setAttribute("aria-expanded","false"))}
    const dingtalkTest=e.target.closest("[data-dingtalk-test]");
    if(dingtalkTest){botTestButton=dingtalkTest;dingtalkTest.disabled=true;const result=await api("/api/dingtalk/config/test",{method:"POST",body:JSON.stringify(dingtalkPayload())});const output=$("#dingtalkTestResult");output.className=`test-result ${result.success?"success":"error"}`;output.textContent=result.message;dingtalkTest.disabled=false;return}
    const targetType=e.target.closest("[data-target-type]");if(targetType){
      if(targetType.dataset.targetType===state.dingtalkTargetType)return;
      setSyncWait(true,"","");
      try{await reloadTargetTab(targetType.dataset.targetType,!state.dingtalkDirectory)}finally{setSyncWait(false)}
      return;
    }
    const departmentToggle=e.target.closest("[data-department-toggle]");if(departmentToggle){const id=departmentToggle.dataset.departmentToggle;if(state.dingtalkCollapsedDepartments.has(id))state.dingtalkCollapsedDepartments.delete(id);else state.dingtalkCollapsedDepartments.add(id);renderDingTalkTargets();return}
    const department=e.target.closest("[data-department-id]");if(department){state.dingtalkDepartmentId=department.dataset.departmentId;renderDingTalkTargets();return}
    const targetRefresh=e.target.closest("[data-target-refresh]");if(targetRefresh){targetRefresh.disabled=true;try{await reloadTargetTab("GROUP");toast("群聊列表已刷新")}finally{if(document.body.contains(targetRefresh))targetRefresh.disabled=false}return}
    const sync=e.target.closest("[data-target-sync]");if(sync){sync.disabled=true;setSyncWait(true);try{const result=await api("/api/dingtalk/targets/sync-people",{method:"POST"});await reloadTargetTab("PERSON",true);toast(`同步完成：新增 ${result.created}，更新 ${result.updated}，失效 ${result.unavailable}`)}finally{if(document.body.contains(sync))sync.disabled=false;setSyncWait(false)}return}
    const targetAction=e.target.closest("[data-target-save],[data-target-test],[data-target-delete]");
    if(targetAction){const card=targetAction.closest("[data-target-id]"),id=card.dataset.targetId,target=state.dingtalkTargets.find(x=>x.id===id);if(targetAction.matches("[data-target-save]")){const nameInput=card.querySelector("[data-target-name]");await api(`/api/dingtalk/targets/${id}`,{method:"PUT",body:JSON.stringify({displayName:nameInput?nameInput.value.trim():target?.displayName||"",enabled:card.querySelector("[data-target-enabled]").checked})});toast("通知对象已保存")}else if(targetAction.matches("[data-target-test]")){await api(`/api/dingtalk/targets/${id}/test`,{method:"POST"});toast("测试消息已发送")}else{if(!confirm("确定删除这个通知对象？"))return;await api(`/api/dingtalk/targets/${id}`,{method:"DELETE"});toast("通知对象已删除")}if(card.isConnected)await reloadTargetTab(state.dingtalkTargetType);return}
    const action=e.target.closest("button[data-action]");
    if(action){
      const id=action.dataset.id,a=action.dataset.action;
      if(a==="edit-role")return await editRole(id);
      if(a==="edit-task")openTask(await api(`/api/task-definitions/${id}`));
      if(a.startsWith("delete-")&&confirm("确定删除？")){const path=a==="delete-role"?`roles/${id}`:`task-definitions/${id}`;await api(`/api/${path}`,{method:"DELETE"});toast("已删除");await render()}
      if(a==="copy-task"){await api(`/api/task-definitions/${id}/copy`,{method:"POST"});toast("已创建副本");await render()}
      if(a==="run-task"){
        action.disabled=true;
        try{await openRunTask(state.tasks.find(task=>task.id===id))}finally{action.disabled=false}
      }
      if(a==="runs")showRuns(id,action.dataset.name);return;
    }
    const del=e.target.closest("[data-sop-delete]");
    if(del){e.stopPropagation();const id=del.dataset.sopDelete;if(del.disabled||!confirm("确定删除这个 SOP 工作流？"))return;del.disabled=true;try{await api(`/api/sops/${id}`,{method:"DELETE"});if(state.sop.draft?.id===id){state.sop.draft=null;state.sop.baseline=""}await render();toast("SOP 已删除")}finally{del.disabled=false}return}
    if(e.target.matches("[data-group-item]"))return;
    if(e.target.closest("[data-sop-new]")){startNewSop();return}
    if(e.target.closest("[data-sop-save]")){await saveSop();return}
    if(e.target.closest("[data-sop-reset]")){if(!confirm("确定撤销当前所有未保存修改？"))return;const id=state.sop.draft.id;if(id)setDraft(await api(`/api/sops/${id}`));else setDraft(blankSop());renderSopWorkspace();return}
    const tab=e.target.closest("[data-inspector-tab]");if(tab&&!tab.disabled){state.sop.tab=tab.dataset.inspectorTab;renderSopWorkspace();return}
    const shift=e.target.closest("[data-node-shift]");
    if(shift){shiftNode(shift.dataset.nodeShiftId,Number(shift.dataset.nodeShift));return}
    const remove=e.target.closest("[data-node-remove]");
    if(remove){const id=remove.dataset.nodeRemove;state.sop.draft.steps=state.sop.draft.steps.filter(s=>s._clientId!==id);if(state.sop.selectedNodeId===id){state.sop.selectedNodeId=state.sop.draft.steps[0]?._clientId||null;state.sop.tab=state.sop.selectedNodeId?"node":"workflow"}renderSopWorkspace();return}
    const node=e.target.closest("[data-node-id]");if(node){state.sop.selectedNodeId=node.dataset.nodeId;state.sop.tab="node";renderSopWorkspace()}
  }catch(x){if(botTestButton)botTestButton.disabled=false;toast(x.message)}
});
$("#content").addEventListener("submit",async e=>{
  if(e.target.id!=="dingtalkForm")return;e.preventDefault();
  const submit=e.target.querySelector('button[type="submit"]');submit.disabled=true;
  try{
    state.dingtalk=await api("/api/dingtalk/config",{method:"PUT",body:JSON.stringify(dingtalkPayload())});toast(state.dingtalk.message||"钉钉配置已保存");renderDingTalkConfig();
  }catch(x){toast(x.message);submit.disabled=false}
});
$("#content").addEventListener("input",e=>{
  if(e.target.matches("[data-person-search]")){state.dingtalkPersonSearch=e.target.value;refreshDirectoryPeople();return}
  if(e.target.dataset.jiraSelect||e.target.dataset.jiraChoice)return;
  const sopField=e.target.dataset.sopField;
  if(sopField&&state.sop.draft){updateField(e.target,state.sop.draft,sopField);const title=document.querySelector(".canvas-toolbar strong");if(sopField==="name"&&title)title.textContent=e.target.value||"未命名工作流";if(sopField==="supervisorAgentId")updateAgentRuntimeUi();syncDirtyUi();return}
  const nodeField=e.target.dataset.nodeField,step=selectedStep();
  if(nodeField&&step){updateField(e.target,step,nodeField);const card=document.querySelector(`[data-node-id="${step._clientId}"]`);if(card&&nodeField==="displayName")card.querySelector(".node-role strong").textContent=e.target.value||roleById(step.roleId)?.name||"未命名节点";if(card&&nodeField==="instruction")card.querySelector(".node-body>p").textContent=e.target.value||"尚未填写执行说明";syncDirtyUi()}
});
$("#content").addEventListener("change",async e=>{
  if(handleSopJiraChange(e))return;
  if(e.target.matches("[data-target-enabled]")){const card=e.target.closest("[data-target-id]"),target=state.dingtalkTargets.find(x=>x.id===card?.dataset.targetId);if(target?.targetType==="PERSON"){const previous=target.enabled;e.target.disabled=true;try{const saved=await api(`/api/dingtalk/targets/${target.id}`,{method:"PUT",body:JSON.stringify({displayName:target.displayName,enabled:e.target.checked})});Object.assign(target,saved);toast("人员启用状态已自动保存")}catch(x){e.target.checked=previous;toast(x.message)}finally{e.target.disabled=!target.available}return}}
  if(e.target.dataset.sopField||e.target.dataset.nodeField)queueMicrotask(refreshEffortControls);
  const sf=e.target.dataset.sopField;if(sf&&state.sop.draft){updateField(e.target,state.sop.draft,sf);if(sf==="projectProfileId"||sf==="groupId"){
    const d=state.sop.draft;
    if(sf==="groupId")d.projectProfileId=null;
    if(d.projectProfileId)d.jiraEnabled=false;
    renderSopWorkspace();return
  }if(sf==="jiraEnabled"){
    sopJiraEditor=null;renderSopWorkspace();
    return
  }if(sf==="advanceMode"||sf==="defaultStepModel"){renderSopWorkspace();return}syncDirtyUi();return}
  const nf=e.target.dataset.nodeField,step=selectedStep();if(nf&&step){updateField(e.target,step,nf);if(nf==="modelOverride"){renderSopWorkspace();return}if(nf==="permissionProfile")step.writeEnabled=step.permissionProfile!=="read_only";if(nf==="agentId"&&!agentPermissionProfiles(step.agentId).includes(step.permissionProfile)){step.permissionProfile="read_only";step.writeEnabled=false;renderSopWorkspace();return}syncDirtyUi()}
});
$("#content").addEventListener("dragstart",e=>{
  const role=e.target.closest("[data-drag-role]"),node=e.target.closest("[data-node-id]");
  if(role)state.sop.drag={type:"role",id:role.dataset.dragRole};else if(node){state.sop.drag={type:"node",id:node.dataset.nodeId};node.classList.add("dragging")}else return;
  e.dataTransfer.effectAllowed="move";e.dataTransfer.setData("text/plain",state.sop.drag.id);
});
function dropTargetAt(element,clientY){
  const zone=element?.closest?.("[data-drop-index]");
  if(zone)return{element:zone,index:Number(zone.dataset.dropIndex),side:"zone"};
  const node=element?.closest?.("[data-node-id]");if(!node)return null;
  const index=state.sop.draft.steps.findIndex(s=>s._clientId===node.dataset.nodeId);
  if(index<0)return null;
  const rect=node.getBoundingClientRect(),after=clientY>=rect.top+rect.height/2;
  return{element:node,index:index+(after?1:0),side:after?"after":"before"};
}
function dropTarget(e){return dropTargetAt(e.target,e.clientY)}
function showDropTarget(target){
  document.querySelectorAll(".drag-over,.drop-before,.drop-after").forEach(x=>x.classList.remove("drag-over","drop-before","drop-after"));
  if(target)target.element.classList.add(target.side==="zone"?"drag-over":target.side==="after"?"drop-after":"drop-before");
}
$("#content").addEventListener("dragover",e=>{
  const target=dropTarget(e);if(!target||!state.sop.drag)return;e.preventDefault();
  showDropTarget(target);
  e.dataTransfer.dropEffect="move";
});
$("#content").addEventListener("drop",e=>{
  const target=dropTarget(e);if(!target||!state.sop.drag)return;e.preventDefault();
  const drag=state.sop.drag;state.sop.drag=null;
  drag.type==="role"?addRoleNode(drag.id,target.index):moveNode(drag.id,target.index);
});
$("#content").addEventListener("dragend",()=>{state.sop.drag=null;document.querySelectorAll(".dragging,.drag-over,.drop-before,.drop-after").forEach(x=>x.classList.remove("dragging","drag-over","drop-before","drop-after"))});

let pointerDrag=null;
$("#content").addEventListener("pointerdown",e=>{
  if(e.button!==0)return;
  const handle=e.target.closest(".node-drag"),role=e.target.closest("[data-drag-role]");
  if(!handle&&!role)return;
  e.preventDefault();
  const node=handle?.closest("[data-node-id]");
  pointerDrag={type:role?"role":"node",id:role?role.dataset.dragRole:node.dataset.nodeId,pointerId:e.pointerId,source:handle||role};
  pointerDrag.source.setPointerCapture?.(e.pointerId);node?.classList.add("dragging");
});
$("#content").addEventListener("pointermove",e=>{
  if(!pointerDrag||pointerDrag.pointerId!==e.pointerId)return;
  const element=document.elementFromPoint(e.clientX,e.clientY);
  showDropTarget(dropTargetAt(element,e.clientY));
});
$("#content").addEventListener("pointerup",e=>{
  if(!pointerDrag||pointerDrag.pointerId!==e.pointerId)return;
  const drag=pointerDrag,target=dropTargetAt(document.elementFromPoint(e.clientX,e.clientY),e.clientY);pointerDrag=null;
  document.querySelectorAll(".dragging,.drag-over,.drop-before,.drop-after").forEach(x=>x.classList.remove("dragging","drag-over","drop-before","drop-after"));
  if(!target)return;
  drag.type==="role"?addRoleNode(drag.id,target.index):moveNode(drag.id,target.index);
});
$("#content").addEventListener("pointercancel",()=>{pointerDrag=null;document.querySelectorAll(".dragging,.drag-over,.drop-before,.drop-after").forEach(x=>x.classList.remove("dragging","drag-over","drop-before","drop-after"))});

const runHistory = {id: null, name: "", page: 0, status: "", request: 0};
async function showRuns(id, name, page = 0, status = "") {
  const request = ++runHistory.request;
  Object.assign(runHistory, {id, name, page, status});
  $("#runHistoryStatus").value = status;
  $("#runsTitle").textContent = `${name} · 运行记录`;
  $("#runList").innerHTML = '<div class="empty">正在加载…</div>';
  if (!$("#runsDialog").open) $("#runsDialog").showModal();
  try {
    const result = await api(`/api/task-definitions/${encodeURIComponent(id)}/run-history?status=${encodeURIComponent(status)}&page=${page}&size=20`);
    const list = result.items;
    const totalPages = Math.max(1, Math.ceil(result.total / result.size));
    if (request !== runHistory.request) return;
    page = result.page;
    runHistory.page = page;
    const labels = {submitting:"正在提交",queued:"等待开始",running:"正在进行",cancelling:"正在停止",completed:"已完成",failed:"未完成",cancelled:"已停止",submit_failed:"提交失败"};
    $("#runList").innerHTML = (list.length ? list.map(r => `<div class="run"><div class="run-history-heading"><b>${esc(r.workflowId)}</b> <span class="badge" data-status="${esc(r.status)}">${esc((r.termination ? (["completed","failed","cancelled"].includes(r.status) ? (r.termination.reasonCategory === "external_condition_limited" ? "外部条件受限" : r.termination.outcome === "blocked" ? "因阻断结束" : "无待处理任务，已结束") : "正在结束") : labels[r.status]) || "状态未知")}</span></div><p class="meta">启动时间：${time(r.submittedAt)}${r.sourceWorkflowId ? ` · 重试自 ${esc(r.sourceWorkflowId)}` : ""}</p><div class="actions"><a class="run-monitor" href="${esc(r.monitorUrl)}" target="_blank" rel="noopener">查看监控 ↗</a><button type="button" data-allocation="${esc(r.workflowId)}">机器分配</button><button type="button" data-blocked-status="${esc(r.workflowId)}">结束通知详情</button><button ${!r.groupId?'disabled title="旧运行请使用最新配置重新运行"':''} data-retry="${esc(r.workflowId)}">按原快照重试</button>${["queued","running","submitting"].includes(r.status) ? `<button data-cancel="${esc(r.workflowId)}" title="当前步骤执行中不支持取消，请在步骤结束后操作">取消</button>` : ""}</div></div>`).join("") : `<div class="empty">${status ? '暂无符合该状态的运行记录' : '暂无运行记录'}</div>`)
      + `<div class="run-history-pagination"><span>共 ${result.total} 条 · 第 ${page + 1} / ${totalPages} 页</span><div class="actions"><button type="button" data-history-page="${page - 1}" ${page === 0 ? "disabled" : ""}>上一页</button><label>跳至 <input id="runHistoryPage" required type="number" min="1" max="${Math.min(totalPages,100001)}" value="${page + 1}" aria-label="跳转页码"> 页</label><button type="button" data-history-jump>跳转</button><button type="button" data-history-page="${page + 1}" ${page + 1 >= totalPages ? "disabled" : ""}>下一页</button></div></div>`;
  } catch (error) {
    if (request === runHistory.request) $("#runList").innerHTML = `<div class="empty">${esc(error.message)} <button data-history-page="${page}">重新加载</button></div>`;
  }
}
$("#runList").onclick = async event => {
  const button = event.target.closest("button");
  if (!button || button.disabled) return;
  button.disabled = true;
  try {
    if (button.dataset.historyPage != null) await showRuns(runHistory.id, runHistory.name, Number(button.dataset.historyPage), runHistory.status);
    if (button.hasAttribute("data-history-jump")) {
      const input = $("#runHistoryPage");
      if (!input.reportValidity()) return;
      await showRuns(runHistory.id, runHistory.name, Number(input.value) - 1, runHistory.status);
    }
    if (button.dataset.retry) {
      const result = await api(`/api/task-runs/${encodeURIComponent(button.dataset.retry)}/retry`, {method:"POST"});
      window.open(result.monitorUrl, "_blank", "noopener");
      toast("已按原快照重试");
      await showRuns(runHistory.id, runHistory.name, 0, runHistory.status);
    }
    if (button.dataset.cancel) {
      await api(`/api/task-runs/${encodeURIComponent(button.dataset.cancel)}/cancel`, {method:"POST"});
      toast("已请求取消");
      await showRuns(runHistory.id, runHistory.name, runHistory.page, runHistory.status);
    }
  } catch (error) { toast(error.message); }
  finally { button.disabled = false; }
};

$("#runHistoryStatus").onchange = event => showRuns(runHistory.id, runHistory.name, 0, event.target.value);
$("#runHistoryRefresh").onclick = () => showRuns(runHistory.id, runHistory.name, runHistory.page, runHistory.status);
$("#runsDialog").addEventListener("close", () => { runHistory.request++; });
$("#runList").addEventListener("keydown", event => {
  if (event.key === "Enter" && event.target.id === "runHistoryPage") {
    event.preventDefault();
    $("[data-history-jump]").click();
  }
});

let navigationPending=false;
async function navigateToPage(b,retry=false){
  if(navigationPending||(!retry&&b.dataset.page===state.page))return;
  if(state.page==="sops"){const dirty=isSopDirty();if(!confirmDiscard())return;if(dirty)discardSopChanges()}
  navigationPending=true;
  setSyncWait(true,"","");
  try{
  if(state.page==='skills'||b.dataset.page==='skills'){resetSkillSelection();skillView.tab='library'}
  if(state.page==='mcps'){document.querySelector('#mcpDialog')?.close();mcpView.version++}
  document.querySelector("nav .active").classList.remove("active");b.classList.add("active");state.page=b.dataset.page;
  if(state.page==="schedules"){const url=new URL(location.href);url.searchParams.set("page","schedules");history.replaceState(null,"",url)}
  {const url=new URL(location.href);url.searchParams.set("page",state.page);history.replaceState(null,"",url)}
  const map={"project-profiles":["项目资料","＋ 新增资料"],jira:["Jira 分发中心",""],mcps:["MCP 管理",""],skills:["Skill 管理",""],groups:["总览","＋ 新建分组"],schedules:["定时任务管理","＋ 新建定时任务"],runs:["任务运行",""],machines:["机器管理",""],roles:["角色管理","＋ 新建角色"],sops:["SOP 工作流","＋ 新建 SOP"],tasks:["任务定义","＋ 新建任务"],runtime:["运行状态",""],dingtalk:["钉钉机器人",""],"dingtalk-targets":["钉钉通知对象",""]};
  [$("#title").textContent,$("#create").textContent]=map[state.page];
  $("#create").classList.toggle("hidden",["jira","runs","machines","skills","mcps","runtime","dingtalk","dingtalk-targets"].includes(state.page));
  await render();
  }catch(error){
    const content=$("#content");content.className="content";
    content.innerHTML='<div class="empty" role="alert">页面加载失败，请重试。<p><button type="button" data-navigation-retry>重新加载</button></p></div>';
    content.querySelector('[data-navigation-retry]').onclick=()=>navigateToPage(b,true);
    toast(error.message);
  }finally{setSyncWait(false);navigationPending=false}
}
document.querySelectorAll("nav button").forEach(b=>b.onclick=()=>navigateToPage(b));
$("#create").onclick=()=>state.page==="project-profiles"?editProjectProfile():state.page==="groups"?editGroup():state.page==="roles"?openRole():state.page==="sops"?startNewSop():state.page==="tasks"?openTask():state.page==="schedules"?openSchedule().catch(e=>toast(e.message)):null;
$("#refresh").onclick=async()=>{if(state.page==="sops"&&!confirmDiscard())return;try{if(state.page==="sops"){effortCatalogs.clear();await render({refreshDraft:true})}else await render()}catch(e){toast(e.message)}};
window.addEventListener("beforeunload",e=>{if(isSopDirty()){e.preventDefault();e.returnValue=""}});
setInterval(refreshAgentRuntimeStatuses,10000);
document.addEventListener("visibilitychange",()=>{if(!document.hidden)refreshAgentRuntimeStatuses()});
const initialPage=new URLSearchParams(location.search).get("page");
const initialButton=[...document.querySelectorAll("nav [data-page]")].find(b=>b.dataset.page===(initialPage==="jira-accounts"?"project-profiles":initialPage));
if(initialButton&&initialPage!=="roles")initialButton.click();else render().catch(e=>toast(e.message));


// 模型能力只保存在页面内，保存和执行时仍由服务端重新校验。
const effortCatalogs = new Map();
const EFFORT_LABELS = {none:"无",minimal:"最低",low:"轻度",medium:"标准",high:"高",xhigh:"很高",max:"极高",ultra:"最高"};
function effortOptionsFor(step) {
  const model=step.modelOverride||state.sop.draft.defaultStepModel;
  return effortCatalogs.get(step.agentId)?.models?.find(x=>x.model===model)?.supportedReasoningEfforts||[];
}
function effortControlHtml(step=null) {
  const d=state.sop.draft;if(!d)return '';
  const steps=step?[step]:d.steps;
  const value=(step?step.reasoningEffortOverride:d.defaultStepReasoningEffort)||'';
  if(d.dispatchMode==='group'){
    const model=step?.modelOverride||d.defaultStepModel;
    const hint=model==='gpt-6.3-astra'?'建议使用执行服务默认值或“无”。若流程设置了其他思考强度，可在使用 gpt-6.3-astra 的步骤单独选择“无”，避免因强度不匹配而排队。':'分配时核对模型和思考强度，只有满足全部步骤要求的执行机才会接收任务。';
    return `<label>${step?'思考强度':'步骤默认思考强度'}<select ${step?'data-node-field="reasoningEffortOverride"':'data-sop-field="defaultStepReasoningEffort"'}><option value="">${step?'继承流程设置':'使用执行服务默认值'}</option>${Object.keys(EFFORT_LABELS).map(x=>`<option value="${x}" ${x===value?'selected':''}>${EFFORT_LABELS[x]}</option>`).join('')}</select><small>${hint}</small></label>`;
  }
  const values=new Set(steps.flatMap(effortOptionsFor));
  const missing=steps.some(x=>!x.agentId), loading=steps.some(x=>x.agentId&&(!effortCatalogs.has(x.agentId)||effortCatalogs.get(x.agentId).loading));
  const errors=steps.some(x=>effortCatalogs.get(x.agentId)?.error);
  const options=Object.keys(EFFORT_LABELS).filter(x=>values.has(x));
  let help=!steps.length?'添加步骤后可选择具体强度。':missing?'请先选择步骤执行机。':loading?'正在读取支持的思考强度…':errors?'思考强度加载失败，请刷新页面重试。':'';
  if(steps.length&&!missing&&!loading&&!errors) {
    const unavailable=steps.some(s=>!effortCatalogs.get(s.agentId)?.models?.some(m=>m.model===(s.modelOverride||d.defaultStepModel)));
    if(unavailable)help='执行机未提供所选模型的能力信息，请检查执行服务版本及模型目录，更新后点击页面“刷新”。';
    else if(!options.length)help='所选模型未提供可选思考强度，可使用执行服务默认值。';
  }
  const effective=step?(value||d.defaultStepReasoningEffort):null;
  if(step&&effective&&!help&&!values.has(effective))help='当前模型不支持所选或继承的强度，请重新选择。';
  return `<label>${step?'思考强度':'步骤默认思考强度'}<select ${step?'data-node-field="reasoningEffortOverride"':'data-sop-field="defaultStepReasoningEffort"'}><option value="">${step?'继承流程设置':'使用执行服务默认值'}</option>${value&&!values.has(value)?`<option value="${esc(value)}" selected>${esc(EFFORT_LABELS[value]||value)}（待验证）</option>`:''}${options.map(x=>`<option value="${x}" ${x===value?'selected':''}>${EFFORT_LABELS[x]}</option>`).join('')}</select>${help?`<small>${help}</small>`:''}</label>`;
}
async function refreshEffortControls() {
  if(state.page!=='sops'||!state.sop.draft||state.sop.draft.dispatchMode==='group')return;
  const steps=state.sop.tab==='node'&&selectedStep()?[selectedStep()]:state.sop.draft.steps;
  const requests=[];
  for(const id of new Set(steps.map(s=>s.agentId).filter(Boolean))) {
    const old=effortCatalogs.get(id);
    if(old)continue;
    const record={loading:true};effortCatalogs.set(id,record);
    requests.push(api(`/api/agents/${encodeURIComponent(id)}/models`).then(result=>{
      record.models=Array.isArray(result.models)?result.models:[];
    }).catch(()=>{record.error=true}).finally(()=>{record.loading=false}));
  }
  const paint=()=>{
    if(state.page!=='sops')return;
    const workflow=document.querySelector('[data-effort-control="workflow"]');
    if(workflow)workflow.innerHTML=effortControlHtml();
    const node=document.querySelector('[data-effort-control="node"]');
    if(node&&selectedStep())node.innerHTML=effortControlHtml(selectedStep());
  };
  paint();await Promise.all(requests);paint();
}
let instructionEdit = null;
function updateInstructionSource() {
  if(!instructionEdit)return;
  const step=instructionEdit.draft.steps.find(x=>x._clientId===instructionEdit.nodeId);
  if(!step)return;
  const dialog=document.querySelector('#instructionDialog');
  const value=dialog.querySelector('textarea').value.trim();
  const custom=!!value&&value!==(roleById(step.roleId)?.duty||'').trim();
  const label=dialog.querySelector('[data-instruction-source]');
  label.textContent=custom?'自定义':'继承角色';
  label.className=`instruction-source ${custom?'custom':'inherited'}`;
  dialog.querySelector('[data-instruction-reset]').hidden=!custom;
}
document.querySelector('#instructionText').addEventListener('input',updateInstructionSource);
document.querySelector('[data-instruction-reset]').addEventListener('click',()=>{
  if(!instructionEdit)return;
  const step=instructionEdit.draft.steps.find(x=>x._clientId===instructionEdit.nodeId);
  if(!step)return;
  document.querySelector('#instructionText').value=roleById(step.roleId)?.duty||'';
  updateInstructionSource();
});
function openInstructionEditor() {
  const step=selectedStep();if(!step)return;
  const dialog=document.querySelector('#instructionDialog');
  instructionEdit={draft:state.sop.draft,nodeId:step._clientId};
  dialog.querySelector('[data-instruction-step]').textContent=step.displayName||'当前步骤';
  dialog.querySelector('textarea').value=step.instruction||roleById(step.roleId)?.duty||'';
  updateInstructionSource();
  dialog.showModal();dialog.querySelector('textarea').focus();
}
document.addEventListener('click',e=>{
  if(e.target.closest('[data-instruction-edit]'))openInstructionEditor();
});
document.querySelector('#instructionForm').addEventListener('submit',e=>{
  e.preventDefault();
  const value=e.currentTarget.querySelector('textarea').value;
  const step=state.sop.draft===instructionEdit?.draft?state.sop.draft.steps.find(x=>x._clientId===instructionEdit.nodeId):null;
  if(!step){toast('当前步骤已变化，请重新打开编辑。');return}
  step.instruction=value.trim()===(roleById(step.roleId)?.duty||"").trim()?"":value.trim();
  document.querySelector('#instructionDialog').close();
  renderSopWorkspace();syncDirtyUi();
  document.querySelector('[data-instruction-edit]')?.focus();
});
document.querySelector('#instructionDialog').addEventListener('close',()=>{
  instructionEdit=null;
  document.querySelector('[data-instruction-edit]')?.focus();
});
