const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');

// Run the actual classic scripts without a browser dependency. This checks state,
// payloads and rendered markup; it intentionally does not claim visual coverage.
function fixture(search='') {
  const nodes=new Map();
  function element(){return {innerHTML:'',value:'',textContent:'',dataset:{},close(){},focus(){},style:{},classList:{add(){},remove(){},toggle(){}},addEventListener(){},querySelector(){return element()},querySelectorAll(){return []},closest(){return element()}}}
  const navButtons=['roles','groups','skills'].map(page=>({...element(),dataset:{page}}));
  const document={querySelector(selector){if(!nodes.has(selector))nodes.set(selector,element());return nodes.get(selector)},querySelectorAll(selector){return selector==='nav button'?navButtons:[]},addEventListener(){},createElement:element};
  const context=vm.createContext({document,window:{addEventListener(){}},location:{search,href:'http://localhost/'+search},history:{replaceState(){}},URL,URLSearchParams,HTMLElement:class {},console,queueMicrotask(){},setInterval(){},setTimeout(){},confirm(){return false},fetch(){throw Error('Unexpected network request')}});
  for(const name of ['groups.js','machines.js','run-catalog.js','task-schedules.js','skills.js','jira-sop-options.js','app.js']) {
    let script=fs.readFileSync(path.join(__dirname,'../../main/resources/static',name),'utf8');
    if(name==='app.js')script=script.slice(0,script.indexOf('const initialPage='))+script.slice(script.indexOf('const effortCatalogs ='));
    vm.runInContext(script,context,{filename:name});
  }
  const run=code=>vm.runInContext(code,context);
  run(`groupState.items=[{id:'a',name:'甲组'},{id:'b',name:'乙组'}];state.roles=[{id:'ra',name:'甲角色',duty:'职责',groupId:'a',enabled:true},{id:'rb',name:'乙角色',duty:'职责',groupId:'b',enabled:true},{id:'old',name:'旧角色',duty:'职责',groupId:null,enabled:true}];state.agents=[{agentId:'ma',groupId:'a',enabled:true,capabilities:['supervisor','executor']},{agentId:'mb',groupId:'b',enabled:true,capabilities:['supervisor','executor']}];`);
  return {run,nodes,context,navButtons};
}

test('new SOP nodes use full access and 3600 seconds and survive reload',()=>{
  const {run}=fixture('?groupId=a');
  run('setDraft(blankSop());addRoleNode("ra",0)');
  assert.equal(run('selectedStep().timeoutSec'),3600);
  assert.equal(run('selectedStep().permissionProfile'),'full_access');
  assert.equal(run('sopPayload().steps[0].writeEnabled'),true);
  assert.equal(run('sopPayload().supervisorTimeoutSec'),7200);
  assert.match(run('nodeInspectorHtml(selectedStep())'),/value="full_access" selected/);
  run('setDraft({...sopPayload(),id:"saved"})');
  assert.equal(run('sopPayload().steps[0].timeoutSec'),3600);
  assert.equal(run('sopPayload().steps[0].permissionProfile'),'full_access');
});

test('adding a node preserves existing and legacy node settings',()=>{
  const {run}=fixture('?groupId=a');
  run('setDraft({...blankSop(),id:"saved",steps:[{roleId:"ra",timeoutSec:90,permissionProfile:"read_only"},{roleId:"ra",writeEnabled:true},{roleId:"ra",writeEnabled:false}]});addRoleNode("ra",3)');
  assert.equal(run('sopPayload().steps[0].timeoutSec'),90);
  assert.equal(run('sopPayload().steps[0].permissionProfile'),'read_only');
  assert.equal(run('sopPayload().steps[1].timeoutSec'),1800);
  assert.equal(run('sopPayload().steps[1].permissionProfile'),'workspace_write');
  assert.equal(run('sopPayload().steps[2].permissionProfile'),'read_only');
  assert.equal(run('sopPayload().steps[3].timeoutSec'),3600);
  assert.equal(run('sopPayload().steps[3].permissionProfile'),'full_access');
});

function jiraFixture(jira=null){
  const h=fixture('?groupId=a');
  h.context.savedJira=jira;
  h.run("setDraft({...blankSop(),id:'saved',dispatchMode:'group',name:'Jira 流程',jira:savedJira,steps:[{roleId:'ra',displayName:'步骤',timeoutSec:60}]})");
  return h;
}

test('new SOPs use project profiles as their only Jira setup entry',()=>{
  const {run}=fixture('?groupId=a');
  run('setDraft(blankSop())');
  const html=run('workflowInspectorHtml()');
  assert.match(html,/data-sop-field="projectProfileId"/);
  assert.match(html,/采集资料（选填）/);
  assert.doesNotMatch(html,/data-sop-field="jiraEnabled"|data-jira-edit|data-sop-field="projectMode"|领取工单执行/);
  const page=fs.readFileSync(path.join(__dirname,'../../main/resources/static/index.html'),'utf8');
  assert.match(page,/data-page="project-profiles"/);
  assert.doesNotMatch(page,/data-page="jira-accounts"|src="jira-accounts\.js/);
});

test('旧资料配置原样保存，更换为其他资料后用于采集',()=>{
  const {run}=jiraFixture();
  for(const mode of ['standard','collector','business']){
    run(`setDraft({...blankSop(),id:'saved',projectProfileId:'project-a',projectMode:'${mode}'})`);
    assert.equal(run('sopPayload().jira'),null);
    run("setDraft({...sopPayload(),id:'saved'})");
    assert.equal(run('sopPayload().projectProfileId'),'project-a');
    assert.equal(run('sopPayload().projectMode'),mode);
    run("state.sop.draft.projectProfileId='project-b'");
    assert.equal(run('sopPayload().projectMode'),'collector');
  }
});

test('Jira status defaults to pending and is editable after reload',()=>{
  const {run}=jiraFixture();
  run("Object.assign(state.sop.draft,{jiraEnabled:true,jiraProject:' 产品研发 A ',jiraConnectionId:'central'})");
  assert.equal(run('validateSop()'),'');
  assert.equal(run('sopPayload().jira.jql'),'project = "产品研发 A" AND status = 10205 AND assignee = currentUser() AND "处理角色" = "Planner" AND issuetype = "sub-bug"');
  assert.equal(run('sopPayload().jira.connectionId'),'central');
  const html=run('workflowInspectorHtml()');
  assert.match(html,/编辑 Jira 领取条件/);
  assert.match(html,/项目：\s*产品研发 A/);
  assert.doesNotMatch(html,/data-sop-field="jiraJql"/);
  run("setDraft({...sopPayload(),id:'saved'})");
  assert.equal(run('state.sop.draft.jiraProject'),'产品研发 A');
  assert.equal(run('state.sop.draft.jiraStatus'),"待办");
  assert.equal(run('isSopDirty()'),false);
  run("state.sop.draft.jiraStatus='Closed';state.sop.draft.jiraJql='project = OTHER AND status = Closed'");
  assert.equal(run('sopPayload().jira.jql'),'project = "产品研发 A" AND status = "Closed" AND assignee = currentUser() AND "处理角色" = "Planner" AND issuetype = "sub-bug"');
  assert.equal(run('isSopDirty()'),true);
  run("setDraft({...sopPayload(),id:'saved'})");
  assert.equal(run('state.sop.draft.jiraStatus'),'Closed');
});

test('Jira names containing quotes and backslashes stay within quoted values',()=>{
  const {run,context}=jiraFixture();
  context.project='研发 "A"\\B';
  context.issueStatus='Closed';
  run('Object.assign(state.sop.draft,{jiraEnabled:true,jiraProject:project,jiraStatus:issueStatus})');
  assert.equal(run('sopPayload().jira.jql'),'project = "研发 \\"A\\"\\\\B" AND status = "Closed" AND assignee = currentUser() AND "处理角色" = "Planner" AND issuetype = "sub-bug"');
  run("setDraft({...sopPayload(),id:'saved'})");
  assert.equal(run('state.sop.draft.jiraProject'),context.project);
  assert.equal(run('state.sop.draft.jiraStatus'),context.issueStatus);
  assert.match(run('workflowInspectorHtml()'),/&quot;A&quot;/);
});

test('legacy simple Jira queries retain the project and status',()=>{
  const query='project = PROJ AND status = "Open"';
  const {run}=jiraFixture({jql:query,account:''});
  assert.equal(run('state.sop.draft.jiraProject'),'PROJ');
  assert.equal(run('sopPayload().jira.jql'),'project = "PROJ" AND status = "Open" AND assignee = currentUser() AND "处理角色" = "Planner"');
  assert.equal(run('isSopDirty()'),false);
});

test('legacy pending query gains the assignee filter and fixed query reloads unchanged',()=>{
  for(const query of ['project = PROJ AND status = 10205','project = PROJ AND status = 10205 AND assignee = currentUser()']){
    const {run}=jiraFixture({jql:query,account:'bot'});
    assert.equal(run('state.sop.draft.jiraProject'),'PROJ');
    assert.equal(run('sopPayload().jira.jql'),'project = "PROJ" AND status = 10205 AND assignee = currentUser() AND "处理角色" = "Planner"');
    run("setDraft({...sopPayload(),id:'saved'})");
    assert.equal(run('isSopDirty()'),false);
    assert.doesNotMatch(run('workflowInspectorHtml()'),/旧查询无法自动转换/);
  }
});

test('complex legacy Jira queries require a project before replacement or can be disabled',()=>{
  const query='project = PROJ AND status in (Open, "In Progress") AND assignee = currentUser() ORDER BY created ASC';
  const {run}=jiraFixture({jql:query,account:'bot'});
  assert.match(run('workflowInspectorHtml()'),/请重新选择领取条件/);
  run("state.sop.draft.name='新名称'");
  assert.match(run('validateSop()'),/请选择 Jira 项目/);
  run("state.sop.draft.jiraProject='NEW'");
  assert.equal(run('validateSop()'),'');
  assert.equal(run('sopPayload().jira.jql'),'project = "NEW" AND status = 10205 AND assignee = currentUser() AND "处理角色" = "Planner" AND issuetype = "sub-bug"');
  run('state.sop.draft.jiraEnabled=false');
  assert.equal(run('sopPayload().jira'),null);
});

test('Jira project is required and rejects controls or oversized generated queries',()=>{
  const {run,context}=jiraFixture();
  run('state.sop.draft.jiraEnabled=true');
  assert.match(run('validateSop()'),/请选择 Jira 项目/);
  context.badStatus='Open\nOR status = Closed';
  run('state.sop.draft.jiraProject=badStatus');
  assert.match(run('validateSop()'),/控制字符/);
  context.longName='"'.repeat(2000);
  run('state.sop.draft.jiraProject=longName');
  assert.match(run('validateSop()'),/过长/);
});

test('Jira status rejects empty and control input and safely quotes query text',()=>{
  const {run,context}=jiraFixture();
  run("Object.assign(state.sop.draft,{jiraEnabled:true,jiraProject:'TEST',jiraStatus:' '})");
  assert.match(run('validateSop()'),/请选择 Jira 状态/);
  context.status='Open\nOR status = Closed';
  run('state.sop.draft.jiraStatus=status');
  assert.match(run('validateSop()'),/控制字符/);
  context.status='进行 "A"\\B';
  run('state.sop.draft.jiraStatus=status');
  assert.equal(run('validateSop()'),'');
  run("setDraft({...sopPayload(),id:'saved'})");
  assert.equal(run('state.sop.draft.jiraStatus'),context.status);
});

test('all, unassigned and concrete filters preserve their distinct meanings',()=>{
  const {run}=fixture('?groupId=a');
  assert.equal(run('state.roles.filter(groupMatches).map(x=>x.id).join()'),'ra');
  run(`groupState.selected='unassigned'`);
  assert.equal(run('state.roles.filter(groupMatches).map(x=>x.id).join()'),'old');
  assert.equal(run('concreteGroup()'),'');
  run(`groupState.selected=''`);
  assert.equal(run('state.roles.filter(groupMatches).length'),3);
});

test('SOP palette, machines and payload stay within the selected group',()=>{
  const {run}=fixture('?groupId=a');
  run(`setDraft({...blankSop(),name:'流程',supervisorAgentId:'ma',steps:[{roleId:'ra',displayName:'步骤',instruction:'执行',agentId:'ma',timeoutSec:60}]})`);
  assert.equal(run('sopPayload().groupId'),'a');
  assert.match(run('rolePaletteHtml()'),/甲角色/);
  assert.doesNotMatch(run('rolePaletteHtml()'),/乙角色|旧角色/);
  assert.equal(run(`suggestedAgents('supervisor').map(x=>x.agentId).join()`),'ma');
  assert.equal(run('validateSop()'),'');
  run(`state.sop.draft.steps[0].roleId='rb'`);
  assert.match(run('validateSop()'),/角色必须属于当前分组/);
  run(`state.sop.draft.steps[0].roleId='ra';state.sop.draft.groupId='b'`);
  assert.match(run('validateSop()'),/角色必须属于当前分组/);
});

test('dirty SOP cancellation retains the draft and previous filter',async()=>{
  const {run,nodes}=fixture('?groupId=a');
  run(`state.page='sops';setDraft({...blankSop(),name:'原流程'});state.sop.draft.name='未保存';`);
  run('renderCatalogActions(1)');
  const actions=nodes.get('#groupActions').innerHTML;
  assert.equal(await run(`selectGroup('b')`),false);
  assert.equal(nodes.get('#groupActions').hidden,false);
  assert.equal(nodes.get('#groupActions').innerHTML,actions);
  assert.equal(run('groupState.selected'),'a');
  assert.equal(run('state.sop.draft.name'),'未保存');
});

test('group names are escaped and historical run labels use the frozen name',()=>{
  const {run}=fixture();
  run(`groupState.items[0].name='<script>alert(1)</script>'`);
  assert.doesNotMatch(run(`groupOptions('a')`),/<script>/);
  assert.match(run(`groupOptions('a')`),/&lt;script&gt;/);
  assert.match(run(`groupMark({groupId:'a',groupName:'运行时名称'})`),/运行时名称/);
  assert.doesNotMatch(run(`groupMark({groupId:'a',groupName:'运行时名称'})`),/alert/);
  assert.match(run(`taskCard({id:'old',name:'旧任务',objective:'目标',enabled:true})`),/disabled title="请先归组"/);
});

test('run list requests include the current group and retain other filters',async()=>{
  const {run,nodes,context}=fixture('?groupId=b');
  let requested='';
  context.fetch=async url=>{requested=url;return{ok:true,text:async()=>JSON.stringify({items:[],total:0,page:0,size:20,statusFresh:true})}};
  run(`state.page='runs';runCatalogFilters.name='日报';runCatalogFilters.type='schedule';`);
  await run('loadRunCatalog()');
  assert.match(requested,/groupId=b/);assert.match(requested,/type=schedule/);assert.match(requested,/name=/);
  assert.match(nodes.get('#runRows').innerHTML,/暂无符合条件/);
});

test('retired unassigned links return to all and no migration entry is rendered',async()=>{
  const {run,nodes}=fixture('?page=roles&groupId=unassigned');
  assert.equal(run('groupState.selected'),'');
  assert.equal(run('groupUrl.searchParams.has("groupId")'),false);
  assert.equal(run('groupUrl.searchParams.get("page")'),'roles');
  run('renderGroupFilter()');
  assert.doesNotMatch(nodes.get('#groupFilter').innerHTML,/待归组|unassigned/);
  await run('renderGroups()');
  assert.doesNotMatch(nodes.get('#content').innerHTML,/待归组|group-unassigned/);
});

function pendingPageReads(context){
  const reads=new Map();
  context.api=path=>{
    if(path==='/api/gateway/ready')return Promise.resolve({ready:true});
    return new Promise(resolve=>reads.set(path,resolve));
  };
  return reads;
}

test('role refresh requests the directory and roles together and counts empty groups',async()=>{
  const {run,nodes,context}=fixture('?groupId=b');
  const reads=pendingPageReads(context);
  const directory={groups:[{id:'a',name:'甲组'},{id:'b',name:'乙组'}]};
  const pending=run('render()');
  assert.deepEqual([...reads.keys()].sort(),['/api/agent-groups','/api/roles/summaries']);
  reads.get('/api/agent-groups')(directory);
  reads.get('/api/roles/summaries')([{id:'r',groupId:'a',name:'甲角色'},{id:'u',groupId:null,name:'旧角色'}]);
  await pending;
  assert.ok(nodes.get('#groupFilter').innerHTML.includes('甲组</span><small>1</small>'));
  assert.ok(nodes.get('#groupFilter').innerHTML.includes('乙组</span><small>0</small>'));
  assert.match(nodes.get('#content').innerHTML,/这个分组还没有角色/);
  const refresh=run('render()');
  reads.get('/api/roles/summaries')([{id:'r',groupId:'b',name:'已改组角色'}]);
  reads.get('/api/agent-groups')(directory);
  await refresh;
  assert.ok(nodes.get('#groupFilter').innerHTML.includes('乙组</span><small>1</small>'));
  assert.match(nodes.get('#content').innerHTML,/已改组角色/);
});

test('SOP editor reads summaries and opens only the selected group detail',async()=>{
  const {run,nodes,context}=fixture('?groupId=b');
  run("state.page='sops'");
  const reads=pendingPageReads(context);
  const pending=run('render()');
  assert.deepEqual([...reads.keys()].sort(),['/api/agent-groups','/api/roles','/api/sops/summaries']);
  reads.get('/api/agent-groups')({groups:[{id:'a',name:'甲组'},{id:'b',name:'乙组'}]});
  reads.get('/api/sops/summaries')([{id:'other',groupId:'a'}, {id:'one',name:'选中流程',groupId:'b',enabled:true,stepCount:2}]);
  reads.get('/api/roles')([]);
  await new Promise(setImmediate);
  assert.ok(reads.has('/api/sops/one'));
  assert.ok(!reads.has('/api/sops/other'));
  reads.get('/api/sops/one')({id:'one',groupId:'b',name:'选中流程',steps:[{displayName:'第一步'},{displayName:'第二步'}]});
  await pending;
  assert.match(nodes.get('#content').innerHTML,/第二步/);
  assert.match(nodes.get('#content').innerHTML,/2 个步骤/);
  assert.match(nodes.get('#groupFilter').innerHTML,/乙组<\/span><small>1<\/small>/);
  run('state.sop.draft.steps=[];discardSopChanges()');
  assert.equal(run('state.sop.draft.steps.length'),2);
});

test('switching to overview ignores late role and group responses',async()=>{
  const {run,nodes,context}=fixture('?groupId=b');
  const reads=pendingPageReads(context);
  const previous=run('render()');
  run('state.page="groups"');
  const overview=run('render()');
  reads.get('/api/groups')({groups:[{id:'b',name:'乙组',roleCount:3}]});
  await overview;
  const expected=nodes.get('#content').innerHTML;
  reads.get('/api/agent-groups')({groups:[]});
  reads.get('/api/roles/summaries')([]);
  await previous;
  assert.match(expected,/分组名称/);
  assert.equal(nodes.get('#content').innerHTML,expected);
  assert.equal(run('groupState.selected'),'b');
  assert.equal(run('groupState.items[0].roleCount'),3);
  assert.equal(run('state.roles.length'),3);
});

test('all schedules and group counts load together; an older refresh cannot replace a selected group',async()=>{
  const {run,nodes,context}=fixture();
  const reads=pendingPageReads(context);
  run("state.page='schedules'");
  const previous=run('render()');
  const counts='/api/groups/schedule-counts',all='/api/task-schedules?groupId=';
  assert.deepEqual([...reads.keys()].sort(),[counts,all]);
  const finishOldGroups=reads.get(counts);
  const changed=run("selectGroup('b')");
  reads.get(counts)({groups:[{id:'b',name:'乙组',scheduleCount:1}]});
  await new Promise(resolve=>setImmediate(resolve));
  reads.get(all+'b')([{id:'r',name:'乙组规则',groupId:'b'}]);
  await changed;
  finishOldGroups({groups:[]});reads.get(all)([]);
  await previous;
  assert.equal(run('groupState.selected'),'b');
  assert.match(nodes.get('#content').innerHTML,/乙组规则/);
  assert.match(nodes.get('#groupFilter').innerHTML,/乙组<\/span><small>1/);
});

test('schedule refresh restores all rules when the URL group has disappeared',async()=>{
  const {run,nodes,context}=fixture('?groupId=b');
  run("state.page='schedules'");
  const calls=[];
  context.api=async path=>{
    calls.push(path);
    if(path==='/api/groups/schedule-counts')return {groups:[]};
    if(path==='/api/task-schedules?groupId=')return [{id:'legacy',name:'历史规则',groupId:null}];
    if(path==='/api/gateway/ready')return {ready:true};
    throw Error('unexpected request');
  };
  await run('render()');
  assert.equal(run('groupState.selected'),'');
  assert.match(nodes.get('#content').innerHTML,/历史规则/);
  assert.ok(!calls.includes('/api/task-schedules?groupId=b'));
});

test('role catalog renders table rows with their group and actions',async()=>{
  const {run,nodes}=fixture('?groupId=a');
  run(`state.roles[0].duty='<script>职责</script>';state.roles[0].enabled=false`);
  await run('render({reload:false})');
  const html=nodes.get('#content').innerHTML;
  assert.match(html,/<table[^>]*aria-label="角色列表"/);
  assert.doesNotMatch(html,/职责/);
  assert.match(html,/<th scope="row"[^>]*>甲角色<\/th>/);
  assert.match(html,/已停用.*甲组/s);
  assert.match(html,/data-group-item="ra"/);
  assert.match(html,/data-action="edit-role" data-id="ra"/);
  assert.match(html,/data-action="delete-role" data-id="ra"/);
  assert.doesNotMatch(html,/乙角色|旧角色|<article|<script>/);
  assert.match(nodes.get('#groupActions').innerHTML,/共 1 个角色/);
  run('state.roles=[]');await run('render({reload:false})');
  assert.match(nodes.get('#content').innerHTML,/这个分组还没有角色/);
  assert.match(nodes.get('#content').innerHTML,/data-role-create/);
  assert.doesNotMatch(nodes.get('#content').innerHTML,/<table/);
});

test('role list pages within the selected group and clamps after deleting the last row',async()=>{
  const {run,nodes}=fixture();
  run(`state.roles=Array.from({length:21},(_,i)=>({id:'r'+i,name:'成员'+i,groupId:i<11?'a':'b'}))`);
  await run('render({reload:false})');
  const html=()=>nodes.get('#content').innerHTML;
  assert.match(html(),/第 1 \/ 3 页/);
  assert.equal((html().match(/data-action="edit-role"/g)||[]).length,10);
  run('renderRoleList(3)');
  assert.match(html(),/成员20</);assert.doesNotMatch(html(),/成员19</);
  assert.match(html(),/disabled>下一页/);
  run('state.roles.pop();renderRoleList()');
  assert.match(html(),/第 2 \/ 2 页/);
  run('groupState.selected="a";renderRoleList()');
  assert.match(html(),/第 1 \/ 2 页/);assert.match(html(),/disabled>上一页/);
  run('renderRoleList(2)');
  assert.match(html(),/成员10</);assert.doesNotMatch(html(),/成员11</);
  assert.match(nodes.get('#groupActions').innerHTML,/共 11 个角色/);
});

test('role edit reads fresh detail once per open and releases loading after failure',async()=>{
  const {run,context}=fixture();
  const waits=[],shown=[],calls=[];
  let resolve,reject;
  context.setSyncWait=visible=>waits.push(visible);
  context.openRole=role=>shown.push(role);
  context.api=path=>{calls.push(path);return new Promise((ok,fail)=>{resolve=ok;reject=fail})};
  const first=run('editRole("ra")');
  await run('editRole("ra")');
  reject(Error('读取失败'));
  await assert.rejects(first,/读取失败/);
  assert.equal(shown.length,0);
  for(const version of [2,3]){
    const edit=run('editRole("ra")');
    resolve({id:'ra',duty:'职责'+version,version});
    await edit;
  }
  assert.deepEqual(calls,Array(3).fill('/api/roles/ra'));
  assert.deepEqual(shown.map(role=>role.duty),['职责2','职责3']);
  assert.deepEqual(waits,[true,false,true,false,true,false]);
});

test('role batch assignment requires selection and clears its count on deselection',()=>{
  const {run,nodes,context}=fixture();
  nodes.set('[data-role-count]',{dataset:{total:'3'}});
  nodes.set('#groupActions [data-assign-group]',{});
  context.document.querySelectorAll=()=>[{},{}];
  run('updateRoleSelection()');
  assert.equal(nodes.get('[data-role-count]').textContent,'已选择 2 个角色');
  assert.equal(nodes.get('#groupActions [data-assign-group]').disabled,false);
  context.document.querySelectorAll=()=>[];
  run('updateRoleSelection()');
  assert.equal(nodes.get('[data-role-count]').textContent,'共 3 个角色');
  assert.equal(nodes.get('#groupActions [data-assign-group]').disabled,true);
});

test('task panel uses the selected group in its empty state',async()=>{
  const {run,nodes}=fixture('?groupId=a');
  run("state.page='tasks';state.tasks=[]");
  await run('render({reload:false})');
  assert.match(nodes.get('#content').innerHTML,/这个分组还没有任务/);
  assert.match(nodes.get('#groupActions').innerHTML,/共 0 个任务/);

});

test('empty SOP panel shows creation guidance but keeps an unsaved draft editable',()=>{
  const {run,nodes}=fixture('?groupId=a');
  run("state.page='sops';state.sops=[];renderSopWorkspace()");
  assert.match(nodes.get('#content').innerHTML,/这个分组还没有工作流/);
  assert.doesNotMatch(nodes.get('#content').innerHTML,/data-sop-save/);
  run("setDraft(blankSop());renderSopWorkspace()");
  assert.match(nodes.get('#content').innerHTML,/data-sop-save/);
  assert.match(nodes.get('#content').innerHTML,/data-flow-canvas/);
  assert.equal(nodes.get('#groupActions').hidden,true);
  assert.match(nodes.get('#sopPicker').innerHTML,/新建工作流（未保存）/);
  assert.doesNotMatch(nodes.get('#content').innerHTML,/sop-list-panel|sopSearch/);
});


test('entering Skill management always opens the library and clears old targets',async()=>{
  const {run,navButtons}=fixture();
  run("state.page='groups';skillView.tab='history';skillView.selected.add('old');render=async()=>{}");
  await navButtons.find(b=>b.dataset.page==='skills').onclick();
  assert.equal(run('state.page'),'skills');assert.equal(run('skillView.tab'),'library');assert.equal(run('skillView.selected.size'),0);
});

test('shared group navigation clears Skill selections while preserving current tab',async()=>{
  const {run}=fixture();
  run("state.page='skills';skillView.tab='machines';skillView.selected.add('old');skillView.checked.add('p');render=async()=>{}");
  await run("selectGroup('b')");
  assert.equal(run('groupState.selected'),'b');assert.equal(run('skillView.tab'),'machines');assert.equal(run('skillView.selected.size'),0);assert.equal(run('skillView.checked.size'),0);
});

test('group catalog and MCP picker expose package counts and scoped links',async()=>{
  const {run,nodes}=fixture();
  run("groupState.items[0].mcpCount=3;state.page='groups'");await run('renderGroups()');
  assert.match(nodes.get('#content').innerHTML,/<th>MCP<\/th>/);
  assert.match(nodes.get('#content').innerHTML,/data-group-jump="mcps" data-id="a">3<\/button>/);
  run("state.page='mcps';renderGroupFilter()");
  assert.match(nodes.get('#groupFilter').innerHTML,/<small>3<\/small>/);
  run('groupState.items=[]');await run('renderGroups()');
  assert.match(nodes.get('#content').innerHTML,/colspan="9"/);
});


test('SOP DingTalk details switch defaults off and survives save/reload and draft changes',()=>{
  const {run}=fixture('?groupId=a');
  run(`setDraft({...blankSop(),name:'通知流程'})`);
  assert.equal(run('sopPayload().dingtalkShowExecutionDetails'),false);
  assert.doesNotMatch(run('workflowInspectorHtml()'),/data-sop-field="dingtalkShowExecutionDetails"[^>]*checked/);
  run(`updateField({type:'checkbox',checked:true},state.sop.draft,'dingtalkShowExecutionDetails')`);
  assert.equal(run('isSopDirty()'),true);
  assert.equal(run('sopPayload().dingtalkShowExecutionDetails'),true);
  run(`setDraft({...sopPayload(),id:'saved'})`);
  assert.equal(run('isSopDirty()'),false);
  assert.match(run('workflowInspectorHtml()'),/data-sop-field="dingtalkShowExecutionDetails"[^>]*checked/);
  run(`state.sops=[{...state.sop.draft}];state.sop.draft.dingtalkShowExecutionDetails=false;discardSopChanges()`);
  assert.equal(run('sopPayload().dingtalkShowExecutionDetails'),true);
  run(`setDraft({...sopPayload(),id:'',name:'副本'})`);
  assert.equal(run('sopPayload().dingtalkShowExecutionDetails'),true);
});

test('top group picker restores current label, escapes names and exposes load errors',()=>{
  const {run,nodes}=fixture('?groupId=b');
  run('renderGroupFilter()');
  assert.match(nodes.get('#groupFilter').innerHTML,/<strong>乙组<\/strong>/);
  assert.doesNotMatch(nodes.get('#groupFilter').innerHTML,/<input|搜索分组/);
  assert.doesNotMatch(nodes.get('#groupFilter').innerHTML,/group-sidebar|data-open-groups/);
  run(`groupState.items[1].name='<img onerror="x">';renderGroupFilter()`);
  assert.doesNotMatch(nodes.get('#groupFilter').innerHTML,/<img/);
  run(`groupState.items=[];groupState.error='分组暂时无法加载';renderGroupFilter()`);
  assert.match(nodes.get('#groupFilter').innerHTML,/分组暂不可用/);
  assert.match(nodes.get('#groupFilter').innerHTML,/data-group-retry/);
  run(`state.page='groups';renderGroupFilter()`);
  assert.equal(nodes.get('#groupFilter').hidden,true);
});

test('machine management renders the shared group choices inside its executor view',async()=>{
  const {run,nodes}=fixture('?groupId=b');
  run("state.page='machines';api=async()=>({agents:[]})");
  await run('render({reload:false})');
  assert.equal(nodes.get('#groupFilter').hidden,true);
  assert.equal(nodes.get('#machineGroupFilter').hidden,false);
  assert.match(nodes.get('#machineGroupFilter').innerHTML,/<strong>乙组<\/strong>/);
  const menu=nodes.get('#machineGroupFilter').innerHTML;
  run("machineView.role='supervisor';updateMachineBoard()");
  assert.equal(nodes.get('#machineGroupFilter').hidden,true);
  assert.equal(nodes.get('#machineGroupFilter').innerHTML,menu);
  run("state.page='roles';renderGroupFilter()");
  assert.equal(nodes.get('#groupFilter').hidden,false);
  assert.match(nodes.get('#groupFilter').innerHTML,/<strong>乙组<\/strong>/);
});


test('bulk controls appear only when catalog items are selected',()=>{
  const {run,nodes,context}=fixture();
  run('renderCatalogActions(3)');
  assert.match(nodes.get('#groupActions').innerHTML,/data-batch-actions hidden/);
  assert.match(nodes.get('#groupActions').innerHTML,/data-clear-group-selection/);
  context.document.querySelectorAll=()=>[{}];
  run('updateRoleSelection()');
  assert.equal(nodes.get('#groupActions [data-batch-actions]').hidden,false);
  context.document.querySelectorAll=()=>[];
  run('updateRoleSelection()');
  assert.equal(nodes.get('#groupActions [data-batch-actions]').hidden,true);
});

test('choosing a group updates the URL without dropping the active page',async()=>{
  const {run,context}=fixture('?page=tasks&groupId=a&runPage=2');
  let saved;
  context.history.replaceState=(state,title,url)=>{saved=url};
  run(`state.page='tasks';render=async()=>{}`);
  await run(`selectGroup('b')`);
  assert.equal(saved.searchParams.get('groupId'),'b');
  assert.equal(saved.searchParams.get('page'),'tasks');
  assert.equal(saved.searchParams.has('runPage'),false);
});

test('SOP picker scopes and escapes options and keeps batch management in a dialog',()=>{
  const {run,nodes}=fixture('?groupId=a');
  run(`state.page='sops';state.sops=[{...blankSop(),id:'s1',name:'<流程>',groupId:'a'},{...blankSop(),id:'s2',name:'乙组流程',groupId:'b'}];setDraft(state.sops[0]);renderSopWorkspace()`);
  assert.match(nodes.get('#sopPicker').innerHTML,/value="s1" selected/);
  assert.match(nodes.get('#sopPicker').innerHTML,/&lt;流程&gt;/);
  assert.doesNotMatch(nodes.get('#sopPicker').innerHTML,/乙组流程|type="search"/);
  assert.match(nodes.get('#content').innerHTML,/<dialog id="sopManageDialog"/);
  assert.match(nodes.get('#content').innerHTML,/data-sop-delete="s1"/);
  assert.doesNotMatch(nodes.get('#content').innerHTML,/sop-list-panel|sopSearch/);
});

test('SOP picker cancellation and loading failure preserve the current draft',async()=>{
  const {run,context}=fixture('?groupId=a');
  run(`state.page='sops';setDraft({...blankSop(),id:'s1',name:'原流程'});state.sop.draft.name='未保存'`);
  assert.equal(await run(`selectSop('s2')`),false);
  assert.equal(run('state.sop.draft.name'),'未保存');
  context.confirm=()=>true;
  context.fetch=async()=>{throw Error('加载失败')};
  await assert.rejects(run(`selectSop('s2')`),/加载失败/);
  assert.equal(run('state.sop.draft.id'),'s1');
  assert.equal(run('state.sop.draft.name'),'未保存');
});

test('late SOP selection cannot replace a new group or an edited draft',async()=>{
  const {run,context}=fixture('?groupId=a');
  run(`state.page='sops';setDraft({...blankSop(),id:'s1',name:'原流程'})`);
  let release;
  context.fetch=()=>new Promise(resolve=>{release=()=>resolve({ok:true,text:async()=>JSON.stringify({id:'s2',name:'新流程',groupId:'a',steps:[]})})});
  const pending=run(`selectSop('s2')`);
  run(`groupState.selected='b'`);release();
  assert.equal(await pending,false);
  assert.equal(run('state.sop.draft.id'),'s1');
  run(`groupState.selected='a'`);
  const pendingEdit=run(`selectSop('s2')`);
  run(`state.sop.draft.name='加载期间修改'`);release();
  assert.equal(await pendingEdit,false);
  assert.equal(run('state.sop.draft.name'),'加载期间修改');
});

test('successful SOP selection replaces the editor and updates the picker',async()=>{
  const {run,nodes,context}=fixture('?groupId=a');
  run(`state.page='sops';state.sops=[{...blankSop(),id:'s1',name:'一号'},{...blankSop(),id:'s2',name:'二号'}];setDraft(state.sops[0])`);
  context.fetch=async()=>({ok:true,text:async()=>JSON.stringify({id:'s2',name:'二号',groupId:'a',enabled:true,steps:[]})});
  assert.equal(await run(`selectSop('s2')`),true);
  assert.equal(run('state.sop.draft.id'),'s2');
  assert.match(nodes.get('#sopPicker').innerHTML,/value="s2" selected/);
});

test('SOP batch controls use the management dialog selection',()=>{
  const {run,nodes,context}=fixture();
  run(`state.page='sops'`);
  nodes.set('[data-role-count]',{dataset:{total:'2'}});
  context.document.querySelectorAll=()=>[{}];
  run('updateRoleSelection()');
  assert.equal(nodes.get('#sopManageDialog [data-batch-actions]').hidden,false);
  assert.equal(nodes.get('#sopManageDialog [data-assign-group]').disabled,false);
  assert.equal(nodes.get('[data-role-count]').textContent,'已选择 1 个工作流');
});

test('rebuilding the SOP editor invalidates an older selection response',async()=>{
  const {run,context}=fixture('?groupId=a');
  run(`state.page='sops';setDraft({...blankSop(),id:'s1',name:'原流程'})`);
  let release;
  context.fetch=()=>new Promise(resolve=>{release=()=>resolve({ok:true,text:async()=>JSON.stringify({id:'s2',name:'旧响应',groupId:'a',steps:[]})})});
  const pending=run(`selectSop('s2')`);
  run('renderSopWorkspace()');release();
  assert.equal(await pending,false);
  assert.equal(run('state.sop.draft.id'),'s1');
});

test('SOP editor converts legacy machine choices into a group request',()=>{
  const {run,context}=fixture('?groupId=a');context.queueMicrotask=()=>{};
  run(`setDraft({id:'old',groupId:'a',name:'旧流程',dispatchMode:'fixed',supervisorAgentId:'ma',steps:[{roleId:'ra',displayName:'步骤',agentId:'ma',workingDirectory:'/old'}]});`);
  assert.equal(run('sopPayload().dispatchMode'),'group');
  assert.equal(run('sopPayload().supervisorAgentId'),undefined);
  assert.equal(run('sopPayload().steps[0].agentId'),undefined);
  assert.equal(run('sopPayload().steps[0].workingDirectory'),undefined);
  assert.match(run('workflowInspectorHtml()'),/点击保存后/);
  assert.doesNotMatch(run('workflowInspectorHtml()'),/data-agent-display/);
  assert.doesNotMatch(run('nodeInspectorHtml(state.sop.draft.steps[0])'),/data-agent-display|data-node-field="workingDirectory"/);
});
test('machine refresh does not mutate an unsaved group SOP',()=>{
  const {run,context}=fixture('?groupId=a');
  run(`setDraft({...blankSop(),name:'未保存草稿',steps:[{roleId:'ra'}]});`);
  const before=run('JSON.stringify(state.sop.draft)');
  context.document.querySelectorAll=()=>[];
  run(`state.agents[0].remark='新备注';updateAgentRuntimeUi()`);
  assert.equal(run('JSON.stringify(state.sop.draft)'),before);
});

test('deleted group selection returns to all groups after reload',async()=>{
  const {run,context}=fixture('?groupId=a&runPage=2');
  let replaced;
  context.history.replaceState=(_state,_title,url)=>{replaced=String(url)};
  context.api=async()=>({groups:[{id:'b',name:'乙组'}]});
  await run('loadGroups()');
  assert.equal(run('groupState.selected'),'');
  assert.equal(run('runCatalogFilters.page'),0);
  assert.equal(new URL(replaced).searchParams.has('groupId'),false);
  assert.equal(new URL(replaced).searchParams.has('runPage'),false);
  assert.doesNotMatch(run('groupOptions()'),/value="a"/);
});

test('Jira processing role filter round-trips and rejects injected clauses',()=>{
  const {run,context}=jiraFixture({jql:'project = ZJSG AND status = 10205 AND assignee = currentUser() AND "处理角色" = "Planner"',account:'bot'});
  assert.equal(run('state.sop.draft.jiraProject'),'ZJSG');
  assert.equal(run('state.sop.draft.jiraStatus'),'待办');
  assert.equal(run('isSopDirty()'),false);
  assert.equal(run('sopPayload().jira.jql'),'project = "ZJSG" AND status = 10205 AND assignee = currentUser() AND "处理角色" = "Planner"');
  for(const suffix of ['"Planner" OR project = OTHER']){
    context.query='project = ZJSG AND status = 10205 AND assignee = currentUser() AND "处理角色" = '+suffix;
    assert.equal(run('jiraFieldsFromQuery(query)'),null);
  }
});

test('Jira roles accept comma-separated values and optional type round-trips',()=>{
 const {run,context}=jiraFixture({jql:'project = TEST AND status = Open AND assignee = currentUser()',account:'bot'});
 run("state.sop.draft.jiraRoles='Planner， Reviewer,Planner';state.sop.draft.jiraIssueType='sub-bug'");
 const query=run('sopPayload().jira.jql');
 assert.match(query,/"处理角色" IN \("Planner", "Reviewer"\) AND issuetype = "sub-bug"$/);
 context.query=query;
 assert.equal(run('jiraFieldsFromQuery(query).roles'),'Planner, Reviewer');
 assert.equal(run('jiraFieldsFromQuery(query).issueType'),'sub-bug');
 run("state.sop.draft.jiraIssueType='6, 7'");
 assert.equal(run('validateSopJira(state.sop.draft)'),'');
 context.query=run('sopPayload().jira.jql');
 assert.match(context.query,/issuetype IN \("6", "7"\)$/);
 run("setDraft({...sopPayload(),id:'saved'})");
 assert.equal(run('state.sop.draft.jiraIssueType'),'6, 7');
 assert.equal(run('isSopDirty()'),false);
 run("state.sop.draft.jiraIssueType=''");
 assert.doesNotMatch(run('sopPayload().jira.jql'),/issuetype/);
 run("state.sop.draft.jiraRoles='， , '");
 assert.match(run('validateSopJira(state.sop.draft)'),/至少一个处理角色/);
 assert.equal(run('blankSop().jiraIssueType'),'sub-bug');
});

test('multiple Jira statuses round-trip with roles and reject empty selections',()=>{
 const {run,context}=jiraFixture();
 run("Object.assign(state.sop.draft,{jiraEnabled:true,jiraProject:'NY',jiraStatus:'1， 4, 1',jiraRoles:'Planner, Reviewer',jiraIssueType:'sub-bug'})");
 context.query=run('sopPayload().jira.jql');
 assert.match(context.query,/status IN \("1", "4"\)/);
 assert.match(context.query,/"处理角色" IN \("Planner", "Reviewer"\)/);
 assert.equal(run('jiraFieldsFromQuery(query).status'),'1, 4');
 run("setDraft({...sopPayload(),id:'saved'})");
 assert.equal(run('state.sop.draft.jiraStatus'),'1, 4');
 assert.equal(run('isSopDirty()'),false);
 run("state.sop.draft.jiraStatus='Open, In Progress'");
 context.query=run('sopPayload().jira.jql');
 assert.equal(run('jiraFieldsFromQuery(query).status'),'Open, In Progress');
 run("state.sop.draft.jiraStatus='， , '");
 assert.match(run('validateSopJira(state.sop.draft)'),/请选择 Jira 状态/);
 run("state.sop.draft.jiraStatus='待办, 10205, 完成'");
 assert.match(run('sopPayload().jira.jql'),/status IN \(10205, "完成"\)/);
});

test('挂载即采集，清空后同一流程可直接执行也可接收工单',()=>{
  const {run}=fixture('?groupId=a');
  run('setDraft({...blankSop(),name:"修复"});addRoleNode("ra",0)');
  assert.equal(run('validateSop()'),'');
  assert.equal(run('sopPayload().projectMode'),undefined);
  assert.match(run('workflowInspectorHtml()'),/data-sop-field="projectProfileId"/);
  run('state.sop.draft.projectProfileId="card"');
  assert.equal(run('sopPayload().projectMode'),'collector');
  assert.equal(run('sopPayload().projectProfileId'),'card');
  run('setDraft({...sopPayload(),id:"saved"})');
  assert.match(run('workflowInspectorHtml()'),/已挂载采集资料/);
  assert.match(run('workflowInspectorHtml()'),/data-sop-field="projectProfileId"/);
  run('state.sop.draft.projectProfileId=""');
  assert.equal(run('validateSop()'),'');
  assert.equal(run('sopPayload().projectMode'),undefined);
  assert.equal(run('sopPayload().projectProfileId'),undefined);
  assert.equal(run('isSopDirty()'),true);
  run('setDraft({...sopPayload(),id:"saved",projectMode:"business",projectProfileId:null})');
  assert.equal(run('sopPayload().projectMode'),'business');
  assert.equal(run('sopPayload().projectProfileId'),null);
});

test('创建统一使用任务定义，分发中心不再提供独立创建入口',async()=>{
  const {run,nodes,context}=fixture('?groupId=a');
  const calls=[];
  context.openTask=(x={})=>calls.push(!!x.fromIssuePool);
  run("state.page='jira'");
  await nodes.get('#create').onclick();
  run("state.page='tasks'");
  await nodes.get('#create').onclick();
  assert.deepEqual(calls,[false]);
});

test('任务跟随所选 SOP，只有旧领取任务限制切换范围',()=>{
  const {run}=fixture('?groupId=a');
  run(`state.sops=[
    {id:'regular',groupId:'a',enabled:true,acceptsIssues:true},
    {id:'collector',groupId:'a',enabled:true,projectMode:'collector',acceptsIssues:false},
    {id:'legacy',groupId:'a',enabled:true,projectMode:'business',acceptsIssues:true},
    {id:'other',groupId:'b',enabled:true,acceptsIssues:true},
    {id:'disabled',groupId:'a',enabled:false,acceptsIssues:true}
  ]`);
  assert.equal(run('taskSopChoices({legacyIssueTask:true},"a").map(s=>s.id).join()'),'regular,legacy');
  assert.equal(run('taskSopChoices({},"a").map(s=>s.id).join()'),'regular,collector,legacy');
  assert.equal(run('taskSourceHint({autoReceive:true})'),'');
  assert.match(run('taskSourceHint({projectMode:"collector"})'),/采集并分配/);
  assert.equal(run('taskSourceHint({})'),'');
  run('setDraft({...blankSop(),id:"s",name:"修复",autoReceive:true})');
  const html=run('workflowInspectorHtml()');
  assert.doesNotMatch(html,/自动接单|根据工单自动挂载|data-release-issue-sop|采集资料（选填）|data-sop-field="projectProfileId"/);
  assert.match(html,/data-sop-field="groupId" required disabled/);
  assert.equal(run('sopPayload().projectProfileId'),undefined);
  assert.equal(run('sopPayload().autoReceive'),undefined);
  assert.equal(run('taskSavePath({id:{value:""},dataset:{fromIssuePool:"false"}})'),'/api/task-definitions');
  assert.equal(run('taskSavePath({id:{value:"id"},dataset:{fromIssuePool:"true"}})'),'/api/task-definitions/id');
  assert.doesNotMatch(run('taskCard({id:"t",groupId:"a",name:"修复",fromIssuePool:true})'),/自动接单|工单任务/);
});
