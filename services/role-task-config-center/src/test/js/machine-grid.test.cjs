const test=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
function fixture(){
  const nodes=new Map(),listeners={};
  const element=()=>({innerHTML:'',textContent:'',value:'',classList:{toggle(){}},querySelectorAll:()=>[],close(){this.closed=true}});
  const c=vm.createContext({document:{hidden:false,activeElement:null,addEventListener(name,fn){listeners[name]=fn},querySelectorAll:()=>[],querySelector(s){if(!nodes.has(s))nodes.set(s,element());return nodes.get(s)}},state:{page:'machines',agents:[]},groupState:{selected:'a',items:[{id:'a',name:'甲组'},{id:'b',name:'乙组'}]},esc:v=>String(v??'').replaceAll('<','&lt;').replaceAll('"','&quot;'),time:v=>v||'未检测',toast(){},api:async()=>({agents:[]})});
  vm.runInContext(fs.readFileSync('src/main/resources/static/machines.js','utf8'),c);
  const run=s=>vm.runInContext(s,c);
  run(`function concreteGroup(){return groupState.items.some(g=>g.id===groupState.selected)?groupState.selected:''}
       function closeGroupPicker(){}`);
  const machine={agentId:'one',ip:'192.0.2.1',port:4500,remark:'构建机',enabled:true,groupId:'a',capabilities:['supervisor'],connectionStatus:'online',testStatus:'failed'};
  c.machine=machine;c.state.agents=[machine];
  return {c,run,nodes,machine,listeners};
}
test('machine tabs show only their own roles, add actions and counts',async()=>{
  const h=fixture();
  h.c.state.agents.push(
    {...h.machine,agentId:'executor-a',capabilities:['executor']},
    {...h.machine,agentId:'executor-b',groupId:'b',capabilities:['executor']},
  );
  h.run('machineView.loaded=true;renderMachineBoard()');
  const grid=h.nodes.get('#machineGrid'),total=h.nodes.get('#machineTotal');
  assert.match(h.nodes.get('#content').innerHTML,/>监督机<\/button>.*aria-pressed="true"[^>]*>执行机<\/button><\/div>\s*<div id="machineGroupFilter"/);
  assert.match(grid.innerHTML,/data-id="executor-a"/);
  assert.match(grid.innerHTML,/data-machine-action="add"/);
  assert.doesNotMatch(grid.innerHTML,/data-id="(?:one|executor-b)"|data-role="supervisor"/);
  assert.match(total.textContent,/甲组 · 执行机 · 1 台机器/);
  h.c.groupState.selected='';
  h.run('updateMachineBoard()');
  assert.match(grid.innerHTML,/data-id="executor-a"/);
  assert.match(grid.innerHTML,/data-id="executor-b"/);
  assert.match(grid.innerHTML,/<td>甲组<\/td>.*<td>乙组<\/td>/);
  assert.doesNotMatch(grid.innerHTML,/data-id="one"|data-machine-action="add"/);
  assert.equal(total.textContent,'项目组执行机 · 2 台机器');

  h.run("machineView.selected='executor-a'");
  await h.listeners.click({target:{closest:()=>({dataset:{machineAction:'switch-role',role:'supervisor'}})}});
  assert.equal(h.run('machineView.selected'),null);
  assert.equal(h.nodes.get('#machineGroupFilter').hidden,true);
  assert.match(grid.innerHTML,/data-id="one"/);
  assert.doesNotMatch(grid.innerHTML,/data-id="executor-|data-role="executor"/);
  assert.equal(total.textContent,'全局主监督机 · 1 台机器');

  h.c.groupState.selected='b';
  h.run('updateMachineBoard()');
  assert.match(grid.innerHTML,/data-id="one"/);
  await h.listeners.click({target:{closest:()=>({dataset:{machineAction:'switch-role',role:'executor'}})}});
  assert.equal(h.nodes.get('#machineGroupFilter').hidden,false);
  assert.match(grid.innerHTML,/data-id="executor-b"/);
  assert.doesNotMatch(grid.innerHTML,/data-id="(?:one|executor-a)"/);
});
test('all groups keeps executor details open when the list refreshes',async()=>{
  const h=fixture(),info={innerHTML:''},actions={innerHTML:''},input={value:''};
  h.c.groupState.selected='';
  h.nodes.set('#machineDetails',{querySelector:s=>s==='[data-machine-detail-info]'?info:s==='.machine-card-actions'?actions:input});
  h.c.api=async()=>({agents:[{...h.machine,groupId:'b',capabilities:['executor']}]});
  h.run("machineView.selected='one'");
  await h.run('refreshMachineStatuses()');
  assert.equal(h.run('machineView.selected'),'one');
  assert.match(info.innerHTML,/<dd>乙组<\/dd>/);
});
test('status filtering, disabled precedence and ordering remain stable across state transitions',()=>{
  const h=fixture();h.run(`machineView.filter='online'`);assert.equal(h.run('machineMatches(machine)'),true);
  h.machine.enabled=false;assert.equal(h.run('machineMatches(machine)'),false);
  h.run(`machineView.filter='disabled'`);assert.equal(h.run('machineMatches(machine)'),true);
  assert.match(h.run('machineCard(machine,"executor")'),/machine-row disabled/);
  h.c.other={...h.machine,agentId:'two',ip:'192.0.2.2'};
  for(const status of ['online','offline']){h.machine.connectionStatus=status;assert.equal(h.run('machineSorted([other,machine]).map(a=>a.agentId).join()'),'one,two')}
});
test('poll reads saved state, deduplicates requests and preserves last success on failure',async()=>{
  const h=fixture();let resolve,calls=0;
  h.c.api=url=>{assert.equal(url,'/api/agents');calls++;return new Promise(r=>resolve=r)};
  const p=h.run('refreshMachineStatuses()');await h.run('refreshMachineStatuses()');assert.equal(calls,1);
  resolve({agents:[h.machine]});await p;const success=h.run('machineView.lastSuccess');assert.ok(success);
  h.c.api=async()=>{throw Error('offline')};await h.run('refreshMachineStatuses()');
  assert.equal(h.c.state.agents[0],h.machine);assert.equal(h.run('machineView.lastSuccess'),success);assert.match(h.nodes.get('#machineRefreshStatus').textContent,/当前为上次结果/);
});
test('first failure shows retry instead of machines cached by another page',async()=>{
  const h=fixture();h.c.api=async()=>{throw Error('offline')};await h.run('refreshMachineStatuses()');
  assert.match(h.nodes.get('#machineGrid').innerHTML,/刷新列表/);assert.doesNotMatch(h.nodes.get('#machineGrid').innerHTML,/data-id/);
});
test('late responses after navigation or mutations cannot overwrite state',async()=>{
  for(const change of [`groupState.selected='b'`,`machineView.version++`,`state.page='roles'`]){
    const h=fixture();let resolve;h.c.api=()=>new Promise(r=>resolve=r);
    const p=h.run('refreshMachineStatuses()');h.run(change);resolve({agents:[]});await p;assert.equal(h.c.state.agents.length,1);
  }
});
test('hidden pages, operations and saving remarks suppress polling',async()=>{
  for(const condition of [`document.hidden=true`,`pendingMachineActions.add('one')`,`machineRemarkDrafts.set('one',{saving:true})`,`state.page='roles'`]){
    const h=fixture();let calls=0;h.c.api=async()=>{calls++;return {agents:[]}};h.run(condition);await h.run('refreshMachineStatuses()');assert.equal(calls,0);
  }
});
test('refresh preserves selected details and remark draft when status filter hides tile',async()=>{
  const h=fixture(),input={value:'正在输入'},info={innerHTML:''},actions={innerHTML:''};
  h.nodes.set('#machineDetails',{querySelector:s=>s==='[data-machine-detail-info]'?info:s==='.machine-card-actions'?actions:input});
  h.run(`machineView.role='supervisor';machineView.selected='one';machineView.filter='online';machineRemarkDrafts.set('one',{value:'正在输入',error:'尚未保存'})`);
  h.c.api=async()=>({agents:[{...h.machine,connectionStatus:'offline'}]});await h.run('refreshMachineStatuses()');
  assert.equal(input.value,'正在输入');assert.equal(h.run('machineView.selected'),'one');assert.equal(h.run('machineView.filter'),'online');assert.match(info.innerHTML,/离线/);assert.match(h.nodes.get('#machineGrid').innerHTML,/没有符合条件/);
});
test('removed machine closes details',()=>{
  const h=fixture();h.run(`machineView.selected='missing';updateMachineDetails()`);
  assert.equal(h.run('machineView.selected'),null);assert.equal(h.nodes.get('#machineDetails').closed,true);
});
test('global supervisors remain visible and their details work under an executor group filter',()=>{
  const h=fixture(),info={innerHTML:''},actions={innerHTML:''},input={value:''};
  h.nodes.set('#machineDetails',{querySelector:s=>s==='[data-machine-detail-info]'?info:s==='.machine-card-actions'?actions:input});
  h.c.state.agents=[{...h.machine,groupId:null,capabilities:['supervisor']}];
  h.run("machineView.role='supervisor';machineView.loaded=true;machineView.selected='one';updateMachineBoard()");
  assert.match(h.nodes.get('#machineGrid').innerHTML,/data-id="one"/);
  assert.equal(h.run('machineView.selected'),'one');
  assert.doesNotMatch(info.innerHTML,/全局|<dt>分组<\/dt>/);
});

test('list refresh updates occupation, detection result and timestamp together',async()=>{
  const h=fixture();h.run("machineView.role='supervisor'");
  h.c.api=async()=>({agents:[{...h.machine,availability:'busy',testStatus:'passed',testedAt:'2026-10-30T01:00:00Z'}]});
  await h.run('refreshMachineStatuses()');
  let html=h.nodes.get('#machineGrid').innerHTML;
  assert.match(html,/忙碌/);assert.match(html,/检测通过/);assert.match(html,/2026-10-30T01:00:00Z/);
  h.c.api=async()=>({agents:[{...h.machine,connectionStatus:'offline',availability:'busy',occupation:{state:'review'},testStatus:'failed',testedAt:'2026-10-30T01:00:10Z'}]});
  await h.run('refreshMachineStatuses()');
  html=h.nodes.get('#machineGrid').innerHTML;
  assert.match(html,/执行状态待核实/);assert.match(html,/检测失败/);assert.match(html,/2026-10-30T01:00:10Z/);assert.doesNotMatch(html,/>空闲</);
});
test('occupation filtering is independent of connection and disabled status',()=>{
  const h=fixture();Object.assign(h.machine,{enabled:false,availability:'busy',connectionStatus:'offline'});
  h.run("machineView.filter='busy'");assert.equal(h.run('machineMatches(machine)'),true);
  h.machine.occupation={state:'review'};
  h.run("machineView.filter='review'");assert.equal(h.run('machineMatches(machine)'),true);
  delete h.machine.occupation;delete h.machine.availability;
  assert.match(h.run('machineCard(machine,"supervisor")'),/占用状态未知/);
});

test('status refresh preserves horizontal position in the active list',()=>{
  const h=fixture();h.run("machineView.role='supervisor';machineView.loaded=true;updateMachineBoard()");
  const grid=h.nodes.get('#machineGrid');
  let lists=[{dataset:{machineList:'supervisor'},scrollLeft:120}];
  grid.querySelectorAll=selector=>selector==='[data-machine-list]'?lists:[];
  Object.defineProperty(grid,'innerHTML',{get(){return ''},set(){lists=lists.map(list=>({dataset:list.dataset,scrollLeft:0}))}});
  h.machine.testedAt='2026-10-30T02:00:00Z';h.run('updateMachineBoard()');
  assert.deepEqual(lists.map(list=>list.scrollLeft),[120]);
});

test('restart confirmation is offered only for this machines unresolved workflow execution',()=>{
  const h=fixture();
  h.machine.occupation={state:'review',workflowId:'old',acquiredAt:'time',stopConfirmationRequired:true};
  assert.match(h.run('machineDetailActions(machine)'),/重启后确认释放/);
  for(const occupation of [null,{state:'review'},{state:'review',stopConfirmationRequired:false},{state:'occupied',stopConfirmationRequired:true}]){
    h.machine.occupation=occupation;
    assert.doesNotMatch(h.run('machineDetailActions(machine)'),/重启后确认释放/);
  }
});
test('restart confirmation requires consent and prevents duplicate submission while preserving claim identity',async()=>{
  const h=fixture(),calls=[];let finish;
  h.machine.occupation={state:'review',workflowId:'old',acquiredAt:'time',stopConfirmationRequired:true};
  h.run('updateMachineDetails=()=>{};refreshMachineStatuses=async()=>{}');
  h.c.confirm=()=>false;
  h.c.api=async(...args)=>{calls.push(args);return new Promise(resolve=>finish=resolve)};
  await h.run('confirmMachineRestart(machine)');assert.equal(calls.length,0);
  h.c.confirm=()=>true;
  const pending=h.run('confirmMachineRestart(machine)');
  await h.run('confirmMachineRestart(machine)');assert.equal(calls.length,1);
  assert.equal(calls[0][0],'/api/agents/one/confirm-restarted');
  assert.deepEqual(JSON.parse(calls[0][1].body),{workflowId:'old',acquiredAt:'time',confirmation:'machine_restarted'});
  finish({resources:{state:'released'}});await pending;
  assert.equal(h.run('pendingMachineActions.size'),0);
});
test('restart rejection does not pretend to release the machine and remains retryable',async()=>{
  const h=fixture(),messages=[];
  h.machine.occupation={state:'review',workflowId:'old',acquiredAt:'time',stopConfirmationRequired:true};
  h.run('updateMachineDetails=()=>{}');h.c.confirm=()=>true;h.c.toast=m=>messages.push(m);
  h.c.api=async()=>{throw Error('机器占用已变化')};
  await h.run('confirmMachineRestart(machine)');
  assert.deepEqual(messages,['机器占用已变化']);
  assert.equal(h.machine.occupation.state,'review');assert.equal(h.run('pendingMachineActions.size'),0);
});

test('debug priority is executor-only and saving is deduplicated with failure rollback',async()=>{
  const h=fixture();
  assert.equal(h.run('machineDebugModeHtml(machine)'),'');
  h.machine.capabilities=['executor'];h.machine.debugMode=true;
  assert.match(h.run('machineCard(machine,"executor")'),/调试模式/);
  assert.match(h.run('machineDebugModeHtml(machine)'),/checked/);
  h.c.input={dataset:{machineDebugMode:'one'},checked:false};
  let resolve,calls=0;
  h.c.api=(url,options)=>{calls++;assert.equal(url,'/api/agents/one/debug-mode');assert.deepEqual(JSON.parse(options.body),{debugMode:false});return new Promise(r=>resolve=r)};
  const pending=h.run('saveMachineDebugMode(input)');
  await h.run('saveMachineDebugMode(input)');assert.equal(calls,1);
  resolve({debugMode:false});await pending;assert.equal(h.machine.debugMode,false);
  h.c.api=async()=>{throw Error('offline')};h.c.input.checked=true;
  await h.run('saveMachineDebugMode(input)');assert.equal(h.machine.debugMode,false);assert.equal(h.c.input.checked,false);assert.equal(h.c.input.disabled,false);
  assert.doesNotMatch(h.run('machineDebugModeHtml(machine)'),/checked|disabled/);
  h.c.api=async()=>({agents:[{...h.machine,debugMode:true}]});await h.run('refreshMachineStatuses()');
  assert.equal(h.c.state.agents[0].debugMode,true);
});
