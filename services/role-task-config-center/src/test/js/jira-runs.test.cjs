const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync('src/main/resources/static/jira-runs.js','utf8');
function context(extra={}) {
  const ctx=vm.createContext({URL,location:{href:'http://localhost/'},history:{replaceState(){}},document:{addEventListener(){}},setInterval(){},esc:v=>String(v).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;'),time:v=>v,groupName:()=>'<测试组>',...extra});
  vm.runInContext(fs.readFileSync('src/main/resources/static/jira-pagination.js','utf8'),ctx);
  vm.runInContext(source,ctx);
  return ctx;
}
test('Jira ledger separates workflow completion from submission and escapes results',()=>{
  const ctx=context();
  ctx.rows=[{workflowId:'run',groupId:'g',name:'<任务>',status:'completed',claimState:'ready',issueKey:'TEST-1',createdAt:'now',resourceState:'released',deliveries:[],monitorUrl:'/monitor'}];
  const html=vm.runInContext('jiraRowsHtml(rows)',ctx);
  assert.match(html,/流程已结束/);
  assert.match(html,/尚无交付回执/);
  assert.match(html,/&lt;任务&gt;/);
  assert.doesNotMatch(html,/已提交（附凭证）/);
  ctx.rows[0].deliveries=[{status:'submitted',reference:'<r123>',summary:'已提交',recordedAt:'now'},{status:'completed',reference:'',summary:'检查完毕',recordedAt:'later'}];
  const submitted=vm.runInContext('jiraRowsHtml(rows)',ctx);
  assert.match(submitted,/已记录提交凭证/);
  assert.doesNotMatch(submitted,/&lt;r123&gt;/);
  assert.match(vm.runInContext('jiraDetailHtml(rows[0])',ctx),/&lt;r123&gt;/);
});
test('运行历史列表和详情按整分钟显示本次运行时长',()=>{
  const ctx=context();
  vm.runInContext("Date.now=()=>Date.parse('2026-11-18T12:05:59Z')",ctx);
  ctx.row={createdAt:'2026-11-18T12:00:00Z',status:'running'};
  for(const [status,finishedAt,expected] of [
    ['running',null,'5 分钟'],
    ['completed','2026-11-18T12:02:30Z','2 分钟'],
    ['failed',null,'未记录']
  ]){
    Object.assign(ctx.row,{status,finishedAt});
    for(const render of ['jiraRowsHtml([row])','jiraDetailHtml(row)']){
      const html=vm.runInContext(render,ctx);
      assert.ok(html.includes('运行时长')&&html.includes(expected));
      assert.doesNotMatch(html,/2026-11-18|开始时间|结束时间/);
    }
  }
});
test('Jira ledger shows no work and interrupted claims separately',()=>{
  const ctx=context();
  ctx.row={status:'completed',outcome:'no_task'};
  assert.equal(vm.runInContext('jiraRunStatus(row)',ctx),'无可领取工单');
  ctx.row={status:'failed',outcome:'blocked'};
  assert.equal(vm.runInContext('jiraRunStatus(row)',ctx),'因阻断结束');
  ctx.row={status:'running',waitingFor:'blocked'};
  assert.equal(vm.runInContext('jiraRunStatus(row)',ctx),'遇阻，等待人工处理');
  assert.match(vm.runInContext('jiraRowsHtml([])',ctx),/暂无 Jira 领取记录/);
});
test('failed refresh is explicit and preserves earlier results in background',async()=>{
  const elements=Object.fromEntries(['#jiraRefresh','#jiraNotice','#jiraRows','#jiraPrevious','#jiraNext'].map(id=>[id,{textContent:'',innerHTML:'old',disabled:false}]));
  const ctx=context({URLSearchParams,state:{page:'jira'},groupState:{selected:''},$:id=>elements[id],api:async()=>{throw Error('offline')}});
  vm.runInContext('jiraLoaded=true',ctx);
  await vm.runInContext('loadJiraRuns({background:true})',ctx);
  assert.match(elements['#jiraNotice'].textContent,/更新失败，当前为上次结果/);
  assert.equal(elements['#jiraRows'].innerHTML,'old');
  assert.equal(elements['#jiraRefresh'].disabled,false);
});

test('machine remarks replace IDs and distinguish missing remarks from pending allocation',()=>{
  const ctx=context();
  ctx.rows=[{supervisorAgentId:'private-supervisor-id',supervisorRemark:'<监督备注>',executorAgentId:'private-executor-id',executorRemark:'  '}];
  const html=vm.runInContext('jiraRowsHtml(rows)',ctx);
  assert.match(html,/监督机：&lt;监督备注&gt;/);
  assert.match(html,/执行机：未填写备注/);
  assert.doesNotMatch(html,/private-supervisor-id|private-executor-id|<监督备注>/);
  ctx.rows=[{}];
  assert.match(vm.runInContext('jiraRowsHtml(rows)',ctx),/监督机：等待分配<\/span><span>执行机：等待分配/);
});

// Small DOM fixture: records element identity and writes, rather than just matching markup.
function listFixture() {
  const elements=Object.fromEntries(['#jiraRefresh','#jiraNotice','#jiraRows','#jiraPrevious','#jiraNext'].map(id=>[id,{textContent:'',disabled:false,writes:[]}]));
  for(const id of ['#jiraRefresh','#jiraPrevious','#jiraNext']) {
    let disabled=false;const node=elements[id];
    Object.defineProperty(node,'disabled',{get:()=>disabled,set:value=>{disabled=value;node.writes.push(value)}});
  }
  let body=null,markup='';const container=elements['#jiraRows'];container.scrollLeft=140;container.replacements=0;
  function rowElement() {
    let html='';const row={dataset:{},children:[],remove(){body.children.splice(body.children.indexOf(row),1)}};
    Object.defineProperty(row,'innerHTML',{get:()=>html,set:value=>{html=value;row.children=[...value.matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g)].map(match=>({innerHTML:match[1]}))}});
    return row;
  }
  Object.defineProperty(container,'innerHTML',{get:()=>markup,set:value=>{
    markup=value;container.replacements++;
    body=value.includes('<tbody>')?{children:[],insertBefore(row,before){const old=this.children.indexOf(row);if(old>=0)this.children.splice(old,1);const index=before?this.children.indexOf(before):this.children.length;this.children.splice(index,0,row)}}:null;
    if(body)for(const match of value.matchAll(/<tr data-jira-run="([^"]*)">([\s\S]*?)<\/tr>/g)){const row=rowElement();row.dataset.jiraRun=match[1];row.innerHTML=match[2];body.children.push(row)}
  }});
  container.querySelector=()=>body;
  const ctx=context({URLSearchParams,state:{page:'jira'},groupState:{selected:'g'},$:id=>elements[id]||null,document:{addEventListener(){},createElement:()=>rowElement()},api:async()=>({items:[],nextCursor:null})});
  const run=code=>vm.runInContext(code,ctx);
  const row={workflowId:'one',groupId:'g',name:'任务',issueKey:'TEST-1',status:'running',claimState:'ready',createdAt:'now',monitorUrl:'/monitor',deliveries:[]};
  return {ctx,run,elements,container,row,body:()=>body};
}
test('background refresh keeps buttons enabled and reuses unchanged rows and action cells',async()=>{
  const h=listFixture();h.ctx.api=async()=>({items:[h.row],nextCursor:5});await h.run('loadJiraRuns()');
  const row=h.body().children[0],actions=row.children[7],replacements=h.container.replacements;
  for(const node of Object.values(h.elements))node.writes.length=0;
  let resolve;h.ctx.api=()=>new Promise(r=>resolve=r);
  const refresh=h.run('loadJiraRuns({background:true})');
  assert.equal(h.elements['#jiraRefresh'].disabled,false);assert.equal(h.elements['#jiraNext'].disabled,false);
  assert.equal(h.elements['#jiraNotice'].textContent,'');
  resolve({items:[h.row],nextCursor:5});await refresh;
  assert.equal(h.body().children[0],row);assert.equal(row.children[7],actions);
  assert.equal(h.container.replacements,replacements);assert.equal(h.container.scrollLeft,140);
  assert.ok(!h.elements['#jiraRefresh'].writes.includes(true));
  h.ctx.api=async()=>({items:[{...h.row,status:'completed'}],nextCursor:5});await h.run('loadJiraRuns({background:true})');
  assert.equal(h.body().children[0],row);assert.equal(row.children[7],actions);assert.match(row.children[4].innerHTML,/流程已结束/);
});
test('background refresh inserts and removes only affected records',async()=>{
  const h=listFixture();h.ctx.api=async()=>({items:[h.row,{...h.row,workflowId:'two'}],nextCursor:null});await h.run('loadJiraRuns()');
  const kept=h.body().children[0];
  h.ctx.api=async()=>({items:[{...h.row,workflowId:'new'},h.row],nextCursor:null});await h.run('loadJiraRuns({background:true})');
  assert.deepEqual(h.body().children.map(row=>row.dataset.jiraRun),['new','one']);assert.equal(h.body().children[1],kept);
});
test('failed navigation retains rows; stale background cannot undo numbered navigation',async()=>{
  const h=listFixture();h.ctx.api=async()=>({items:[h.row],nextCursor:5});await h.run('loadJiraRuns()');
  h.ctx.api=async()=>{throw Error('offline')};await h.run("loadJiraRuns()");
  assert.equal(h.run("jiraPage('history').page"),1);
  assert.equal(h.body().children[0].dataset.jiraRun,'one');assert.equal(h.elements['#jiraNext'].disabled,false);
  let resolve;h.ctx.api=()=>new Promise(r=>resolve=r);const old=h.run('loadJiraRuns({background:true})');
  h.ctx.api=async()=>({items:[{...h.row,workflowId:'next-page'}],nextCursor:null});await h.run("loadJiraRuns()");
  resolve({items:[h.row],nextCursor:5});await old;
assert.equal(h.body().children[0].dataset.jiraRun,'next-page');
});
test('late group responses do not replace visible results and duplicate polls are skipped',async()=>{
  const h=listFixture();let resolve,calls=0;h.ctx.api=()=>{calls++;return new Promise(r=>resolve=r)};
  const pending=h.run('loadJiraRuns({background:true})');await h.run('loadJiraRuns({background:true})');assert.equal(calls,1);
  h.ctx.groupState.selected='other';resolve({items:[h.row],nextCursor:null});await pending;
  assert.equal(h.container.replacements,0);
});
test('open details receive new receipts without closing or resetting scroll',async()=>{
  const h=listFixture();const body={markup:'',scrollTop:150,get innerHTML(){return this.markup},set innerHTML(value){this.markup=value;this.scrollTop=0}},dialog={open:true,scrollTop:0,querySelector:()=>body};
  h.elements['#jiraDetails']=dialog;h.run("jiraDetailId='one'");
  h.ctx.api=async()=>({items:[{...h.row,reason:'<原因>',deliveries:[{status:'submitted',reference:'<hash>',summary:'完成',recordedAt:'now'}]}],nextCursor:null});
  await h.run('loadJiraRuns({background:true})');
  assert.equal(dialog.open,true);assert.equal(dialog.scrollTop,0);assert.equal(body.scrollTop,150);assert.match(body.innerHTML,/&lt;原因&gt;/);assert.match(body.innerHTML,/&lt;hash&gt;/);
});
test('terminal records retain pending-stop warning and full reasons only in details',()=>{
  const h=listFixture();h.ctx.row={...h.row,status:'completed',resourceState:'review',reason:'完整原因'};
  assert.match(h.run('jiraRowHtml(row)'),/等待确认执行已停止/);assert.doesNotMatch(h.run('jiraRowHtml(row)'),/完整原因/);
  assert.match(h.run('jiraDetailHtml(row)'),/完整原因/);
});
test('retry details distinguish explicit non-submission and escape reasons',()=>{
  const ctx=context();
  ctx.row={name:'任务',issueKey:'TEST-1',status:'running',claimState:'ready',createdAt:'now',retryCount:2,executions:[{retryNumber:0},{retryNumber:1,startedAt:'today',reason:'<script>缺少权限</script>'}],deliveries:[{status:'not_submitted',summary:'提交前阻断',recordedAt:'now'}]};
  const html=vm.runInContext('jiraDetailHtml(row)',ctx);
  assert.match(html,/累计执行 2 轮/);
  assert.match(html,/&lt;script&gt;缺少权限/);
  assert.match(html,/要求提交但未提交/);
  assert.doesNotMatch(html,/<script>/);
});

test('center views show one panel while preserving filter input and accessible selection',()=>{
  const elements={'#jiraPool':{},'#poolNotice':{},'#jiraCollections':{},'#jiraHistoryPanel':{},'#poolProject':{value:'TEST'}};
  const buttons=['pool','collections','history'].map(view=>({dataset:{jiraView:view},setAttribute(name,value){this[name]=value}}));
  const ctx=context({$:id=>elements[id],document:{addEventListener(){},querySelectorAll:()=>buttons}});
  for(const view of ['collections','history','pool']){
    vm.runInContext(`showJiraView('${view}')`,ctx);
    assert.equal(elements['#jiraPool'].hidden,view!=='pool');
    assert.equal(elements['#jiraCollections'].hidden,view!=='collections');
    assert.equal(elements['#jiraHistoryPanel'].hidden,view!=='history');
    assert.deepEqual(buttons.map(button=>button['aria-pressed']),buttons.map(button=>String(button.dataset.jiraView===view)));
    assert.equal(elements['#poolProject'].value,'TEST');
  }
});

function poolFixture() {
  const elements=Object.fromEntries(['#jiraPool','#poolNext','#poolProjects','#poolItems','#poolCollections','#poolNotice'].map(id=>[id,{innerHTML:'',textContent:'',querySelector:()=>null}]));
  elements['#jiraHistorySop']={value:''};
  const result={projects:[],schedules:[],items:[],collections:[],nextCursor:null};
  const ctx=context({URLSearchParams,state:{page:'jira'},groupState:{selected:'g'},$:id=>elements[id],api:async()=>result});
  return {ctx,elements,result,run:code=>vm.runInContext(code,ctx)};
}
test('工单池按采集日期筛选待匹配工单，自动刷新保留条件，缺少日期时不发请求',async()=>{
  const h=poolFixture(),requests=[];
  h.run(fs.readFileSync('src/main/resources/static/jira-statistics.js','utf8'));
  h.ctx.api=async url=>{requests.push(new URL(url,'http://localhost').searchParams);return h.result};
  h.run("Object.assign(poolFilters,{state:'unmatched',range:'custom',start:'2026-12-18',end:'2026-12-20'})");
  const html=h.run('jiraCenterHtml()');
  assert.match(html,/value="unmatched">待匹配/);
  assert.match(html,/id="poolStart" value="2026-12-18"/);
  await h.run('loadJiraPool()');
  await h.run('loadJiraPool(undefined,{background:true})');
  assert.equal(requests.length,2);
  for(const params of requests){
    assert.equal(params.get('state'),'unmatched');
    assert.equal(params.get('startDate'),'2026-12-18');
    assert.equal(params.get('endDate'),'2026-12-20');
  }
  await h.run("poolFilters.end='';loadJiraPool()");
  assert.equal(requests.length,2);
  assert.match(h.elements['#poolNotice'].textContent,/开始日期和结束日期/);
});
test('删除仅提交确认时的工单范围，防重复提交并刷新列表和汇总',async()=>{
  const h=poolFixture(),requests=[],messages=[];
  h.result.items=[{id:42,issue_key:'TEST-1',state:'pending',removeScope:{groupId:'g',sopId:'repair'}},
    {id:43,issue_key:'TEST-2',state:'reserved',removeScope:null}];
  await h.run('loadJiraPool()');
  const html=h.elements['#poolItems'].innerHTML;
  assert.match(html,/data-pool-remove="42"/);
  assert.doesNotMatch(html,/data-pool-remove="43"/);
  let finish;
  h.ctx.button={dataset:{poolRemove:'42'}};
  h.ctx.toast=text=>messages.push(text);
  h.ctx.api=async(url,options)=>{
    requests.push([url,options?.method]);
    if(options?.method==='DELETE')return new Promise(resolve=>{finish=resolve});
    return {...h.result,items:[]};
  };
  h.ctx.confirm=()=>false;
  await h.run('removeJiraPoolItem(button)');
  assert.equal(requests.length,0);
  h.ctx.confirm=text=>{assert.match(text,/TEST-1.*\n.*\n.*执行历史/);return true};
  const request=h.run('removeJiraPoolItem(button)');
  assert.equal(h.ctx.button.disabled,true);
  await h.run('removeJiraPoolItem(button)');
  assert.deepEqual(requests,[['/api/jira-pool/42?groupId=g&sopId=repair','DELETE']]);
  finish({removed:true});
  await request;
  assert.equal(requests.length,2);
  assert.match(messages[0],/已从工单池删除 TEST-1/);
  assert.match(h.elements['#poolItems'].innerHTML,/暂无符合条件/);
});
test('删除冲突提示原因并重新读取占用状态',async()=>{
  const h=poolFixture();
  const row={id:8,issue_key:'TEST-8',state:'pending',removeScope:{groupId:'g',sopId:''}};
  h.result.items=[row];
  await h.run('loadJiraPool()');
  h.ctx.confirm=()=>true;
  h.ctx.toast=text=>{h.message=text};
  h.ctx.api=async(url,options)=>{
    if(options?.method==='DELETE')throw new Error('工单已被占用');
    return {...h.result,items:[{...row,state:'reserved',removeScope:null}]};
  };
  await h.run("removeJiraPoolItem({dataset:{poolRemove:'8'}})");
  assert.equal(h.message,'工单已被占用');
  assert.doesNotMatch(h.elements['#poolItems'].innerHTML,/data-pool-remove/);
});

test('pool renders merged sources with Jira issue link and latest collection time',async()=>{
  const h=poolFixture();
  h.result.items=[{issue_key:'TEST-1',title:'<工单>',state:'bound',workflow_id:'run',run_status:'running',
    server_key:'http://log.youkia.com:8084',collected_at:'最近采集时间',started_at:'原执行时间',monitorUrl:'/monitor?workflowId=run',
    executionCount:2,sources:[{name:'<来源一>',groupId:'one'},{name:'来源二',groupId:'two'}],retryCount:1,
    reworks:[{startedAt:'上次时间',reason:'<返工原因>'}]}];
  await h.run('loadJiraPool()');
  const html=h.elements['#poolItems'].innerHTML;
  assert.equal((html.match(/<tr>/g)||[]).length,2);
  assert.match(html,/<th>最近采集<\/th>/);
  assert.match(html,/<th>执行轮数<\/th>/);
  assert.match(html,/<td data-label="执行轮数">2 轮<\/td>/);
  assert.match(html,/最近采集时间/);
  assert.match(html,/原执行时间/);
  assert.match(html,/&lt;来源一&gt;/);
  assert.match(html,/来源二/);
  assert.match(html,/href="http:\/\/log\.youkia\.com:8084\/browse\/TEST-1"/);
  assert.doesNotMatch(html,/href="\/monitor/);
  assert.match(html,/正在执行/);
  assert.doesNotMatch(html,/&lt;返工原因&gt;/);
  assert.doesNotMatch(html,/已由其他来源处理|尚未开始|未创建运行|已等待/);
});
test('pool recollection does not reset waiting duration or claim unstarted work is handled',()=>{
  const now=Date.parse('2026-11-02T08:30:00Z');
  const ctx=context({Date:{now:()=>now,parse:Date.parse}});
  ctx.row={issue_key:'TEST-1',title:'工单',state:'pending',collected_at:'2026-11-02T08:29:00Z',
    queued_at:'2026-11-02T08:00:00Z',sources:[{name:'任务',groupId:'g'}]};
  const waiting=vm.runInContext('jiraPoolRowHtml(row)',ctx);
  assert.match(waiting,/已等待 30 分钟/);
  assert.match(waiting,/2026-11-02T08:29:00Z/);
  assert.match(waiting,/待分配/);
  ctx.row.state='consumed';
  const unselected=vm.runInContext('jiraPoolRowHtml(row)',ctx);
  assert.match(unselected,/本次未派发/);
  assert.match(unselected,/未创建运行/);
  assert.doesNotMatch(unselected,/已由其他来源处理|已等待/);
});
test('pool shows manual wait and stop verification from the current run',()=>{
  const ctx=context();
  ctx.row={issue_key:'TEST-1',title:'工单',state:'bound',workflow_id:'run',run_status:'running',
    waitingFor:'blocked',collected_at:'now',sources:[{name:'任务',groupId:'g'}]};
  assert.match(vm.runInContext('jiraPoolRowHtml(row)',ctx),/遇阻，等待人工处理/);
  ctx.row.run_status='failed';ctx.row.waitingFor=null;ctx.row.outcome='blocked';ctx.row.stop_pending=true;
  const stopped=vm.runInContext('jiraPoolRowHtml(row)',ctx);
  assert.match(stopped,/因阻断结束/);
  assert.match(stopped,/等待确认执行已停止/);
});
test('pool uses a single view action and lists every execution inside the dialog',()=>{
  const ctx=context();
  ctx.row={id:42,issue_key:'TEST-1',state:'bound',title:'工单',retryCount:3,reworkCount:1,sources:[],executions:[
    {workflowId:'first',kind:'first',retryNumber:0,status:'failed',outcome:'blocked',reason:'隐藏原因'},
    {workflowId:'retry1',kind:'rework',retryNumber:1,status:'failed',outcome:'blocked'},
    {workflowId:'retry2',kind:'rework',retryNumber:2,status:'completed'},
    {workflowId:'old',kind:'legacy',retryNumber:3,status:'failed'}]};
  const html=vm.runInContext('jiraPoolRowHtml(row)',ctx);
  assert.equal((html.match(/data-pool-executions=/g)||[]).length,1);
  assert.match(html,/data-pool-executions="42"/);
  assert.match(html,/>查看<\/button>/);
  assert.match(html,/<td data-label="执行轮数">4 轮<\/td>/);
  assert.doesNotMatch(html,/首次执行|第 1 次重试|隐藏原因|共 4 条/);
  const list=vm.runInContext('jiraExecutionListHtml(row)',ctx);
  assert.match(list,/共 4 条/);
  assert.equal((list.match(/<li>/g)||[]).length,4);
  assert.match(list,/首次执行/);
  assert.match(list,/第 1 次重试/);
  assert.match(list,/第 2 次重试/);
  assert.match(list,/第 3 次重试/);
  ctx.row.retryCount=0;
  assert.match(vm.runInContext('jiraPoolRowHtml(row)',ctx),/>查看<\/button>/);
  ctx.row.executions=[];
  assert.doesNotMatch(vm.runInContext('jiraPoolRowHtml(row)',ctx),/data-pool-executions/);
  assert.match(vm.runInContext('jiraPoolRowHtml(row)',ctx),/暂无记录/);
});
test('execution dialog separates trigger reason from current blocking and keeps selection during polling',async()=>{
  const h=poolFixture(),body={markup:'',scrollTop:0,get innerHTML(){return this.markup},set innerHTML(value){this.markup=value;this.scrollTop=0},querySelectorAll:()=>[]},dialog={open:false,scrollTop:0,querySelector:()=>body,showModal(){this.open=true},close(){this.open=false}};
  h.elements['#jiraBlockedReason']=dialog;
  h.result.items=[{id:42,issue_key:'TEST-1',title:'工单',state:'bound',sources:[],executions:[
    {workflowId:'retry1',kind:'rework',retryNumber:1,status:'failed',outcome:'blocked',startedAt:'start',finishedAt:'end',
      reworkReason:'上轮<原因>',reason:'本轮<阻断>',monitorUrl:'/monitor?workflowId=retry1'}]}];
  await h.run('loadJiraPool()');
  h.run("openJiraPoolExecution('42')");
  assert.equal(dialog.open,true);
  assert.match(body.innerHTML,/共 1 条/);
  assert.doesNotMatch(body.innerHTML,/上轮&lt;原因&gt;|触发本轮返工/);
  assert.match(body.innerHTML,/本轮阻断原因<\/dt><dd>本轮&lt;阻断&gt;/);
  assert.match(body.innerHTML,/href="\/monitor\?workflowId=retry1"/);
  body.scrollTop=150;
  h.result.items[0].executions[0].reason='更新后的原因';
  await h.run('loadJiraPool(null,{background:true})');
  assert.equal(dialog.open,true);
  assert.equal(body.scrollTop,150);
  assert.equal(dialog.scrollTop,0);
  assert.match(body.innerHTML,/更新后的原因/);
  h.result.items[0].executions.push({workflowId:'retry2',kind:'rework',retryNumber:2,status:'completed'});
  await h.run('loadJiraPool(null,{background:true})');
  assert.match(body.innerHTML,/共 2 条/);
  assert.match(body.innerHTML,/第 2 次重试/);
  assert.equal(body.scrollTop,150);
  assert.equal(dialog.scrollTop,0);
  h.result.items[0].executions[0].reason='';
  await h.run('loadJiraPool(null,{background:true})');
  assert.match(body.innerHTML,/未记录具体原因，请查看运行过程/);
  await h.run('loadJiraPool()');
  assert.equal(dialog.open,false);
});
test('分组明细展示待分配或执行中的组，每个运行各占一行',()=>{
  const ctx=context();
  ctx.overview={pending:3,groups:[{groupName:'<一组>',pendingSops:[{sopName:'修复',count:2}],runs:[
    {sopName:'运行一',issueKey:'TEST-1',executorRemark:'甲',monitorUrl:'/monitor?workflowId=one'},
    {sopName:'运行二',issueKey:'TEST-2',executorRemark:'乙'}]},
    {groupName:'空闲组',pendingSops:[],runs:[]},
    {groupName:'仅待分配',pendingSops:[{sopName:'检查',count:1}],runs:[]},
    {groupName:'仅执行中',pendingSops:[],runs:[{sopName:'构建',issueKey:'TEST-3'}]}]};
  const html=vm.runInContext('jiraGroupOverviewHtml(overview,true)',ctx);
  assert.match(html,/rowspan="2">&lt;一组&gt;/);
  assert.match(html,/修复 <span[^>]*>2 张/);
  assert.match(html,/<a href="[^"]+one"[^>]*>运行一<\/a><small>TEST-1<\/small><\/td>\s*<td>甲/);
  assert.match(html,/运行二<small>TEST-2<\/small><\/td>\s*<td>乙/);
  assert.match(html,/仅待分配/);
  assert.match(html,/仅执行中/);
  assert.match(html,/活跃分组<\/span><strong>3</);
  assert.doesNotMatch(html,/空闲组|最近采集/);
});
test('只按活跃组分页，刷新后收敛页码，全部空闲时隐藏明细和分页',()=>{
  const ctx=context();
  const idle={groupName:'空闲组',pendingSops:[],runs:[]};
  ctx.overview={pending:11,groups:Array.from({length:11},(_,i)=>[
    idle,{groupName:`活跃组-${i+1}`,pendingSops:[{sopName:'检查',count:1}],runs:[]}
  ]).flat()};
  const render=()=>vm.runInContext('jiraGroupOverviewHtml(overview,true)',ctx);
  vm.runInContext("jiraPage('projects').page=2",ctx);
  let html=render();
  assert.match(html,/活跃组-11</);
  assert.doesNotMatch(html,/空闲组|活跃组-10</);
  assert.equal(vm.runInContext("jiraPage('projects').total",ctx),11);
  ctx.overview.groups.pop();
  ctx.overview.pending=10;
  assert.match(render(),/活跃组-10</);
  assert.equal(vm.runInContext("jiraPage('projects').page",ctx),1);
  ctx.overview={pending:0,groups:[idle]};
  html=render();
  assert.match(html,/活跃分组<\/span><strong>0</);
  assert.doesNotMatch(html,/分组明细|projectPager/);
  assert.equal(vm.runInContext("jiraPage('projects').total",ctx),0);
});
test('pool refresh preserves overview disclosure state and uses only submitted filters',async()=>{
  const h=poolFixture();
  h.elements['#poolProjects'].querySelector=()=>({open:true});
  h.elements['#poolProject']={value:'UNSUBMITTED'};
  h.run("poolFilters={project:'TEST',task:'任务',state:'pending'};jiraView='collections'");
  let request;
  h.ctx.api=async url=>{request=url;return {...h.result,groupOverview:{pending:2,groups:[{groupName:'测试',pendingSops:[{sopName:'检查',count:2}],runs:[]}]},schedules:[{name:'任务',nextAt:'later'}]}};
  await h.run('loadJiraPool()');
  const query=new URLSearchParams(request.split('?')[1]);
  assert.equal(query.get('project'),'TEST');
  assert.equal(query.get('task'),'任务');
  assert.match(h.elements['#poolProjects'].innerHTML,/<details class="jira-project-list" open>/);
  assert.equal(h.run('jiraView'),'collections');
  assert.equal(h.elements['#poolProject'].value,'UNSUBMITTED');
});
test('a submitted pool query supersedes a pending poll without losing its result',async()=>{
  const h=poolFixture();let resolve,calls=0;
  h.ctx.api=()=>{calls++;return new Promise(r=>resolve=r)};
  const pending=h.run('loadJiraPool(null,{background:true})');
  await h.run('loadJiraPool(null,{background:true})');
  assert.equal(calls,1);
  h.ctx.api=async()=>({...h.result,nextCursor:12});
  await h.run('loadJiraPool(null)');
  resolve({...h.result,nextCursor:99});await pending;


});
test('pool load errors replace loading messages and refresh errors retain loaded data',async()=>{
  const h=poolFixture();
  h.ctx.api=async()=>{throw Error('offline')};
  await h.run('loadJiraPool()');
  assert.match(h.elements['#poolNotice'].textContent,/暂时无法读取/);
  assert.match(h.elements['#poolItems'].innerHTML,/工单加载失败/);
  h.ctx.api=async()=>h.result;await h.run('loadJiraPool()');
  const html=h.elements['#poolItems'].innerHTML;
  h.ctx.api=async()=>{throw Error('offline')};await h.run('loadJiraPool()');
  assert.equal(h.elements['#poolItems'].innerHTML,html);
  assert.match(h.elements['#poolNotice'].textContent,/保留上次结果/);
});

test('execution records show only current blocking and machine summary',()=>{
  const ctx=context();
  ctx.row={issue_key:'TEST-1',executions:[{workflowId:'old',kind:'rework',retryNumber:1,status:'completed',reason:'结束说明隐藏',reworkReason:'旧阻断隐藏',monitorUrl:'/process',machines:{supervisorAgentId:'s',supervisorRemark:'监督<甲>',executorAgentId:'e',executorRemark:'执行乙',executorDeleted:true}}]};
  const html=vm.runInContext('jiraExecutionListHtml(row)',ctx);
  assert.match(html,/监督&lt;甲&gt;/);
  assert.match(html,/执行乙（已删除）/);
  assert.match(html,/查看本轮过程/);
  assert.doesNotMatch(html,/本轮结果|交付|步骤总结|机器详情|旧阻断隐藏|结束说明隐藏|本轮阻断原因|<details/);
});
test('pool shows developers and missing values but hides assignee',()=>{
  const ctx=context();ctx.row={issue_key:'TEST-1',sources:[],people:{developers:['<甲>','乙'],assignedBy:'<组长>',assignee:'隐藏的负责人',collectedAt:'隐藏的人员采集时间'}};
  const html=vm.runInContext('jiraPoolRowHtml(row)',ctx);
  assert.match(html,/分配人：&lt;组长&gt;/);assert.match(html,/&lt;甲&gt;、乙/);assert.doesNotMatch(html,/负责人|隐藏的负责人|隐藏的人员采集时间/);
  delete ctx.row.people;
  assert.match(vm.runInContext('jiraPoolRowHtml(row)',ctx),/分配人：未获取/);
});

test('pool timestamps split date and clock consistently',()=>{
  const ctx=context();
  for(const value of ['2026/11/3 17:11:34','2026/11/3 22:28:06']) {
    ctx.value=value;
    assert.equal(vm.runInContext('jiraPoolTimeHtml(value)',ctx),`<span class="jira-pool-time">${value.replace(' ','<br>')}</span>`);
  }
});

test('new delivery states and multiple revision labels render safely',()=>{
  const ctx=context();
  ctx.row={status:'completed',executionResult:{status:'limited_submitted',recorded:true,commits:[{repository:'客户端',revision:'r42'},{repository:'<服务端>',revision:'<r7>'}]}};
  assert.equal(vm.runInContext('jiraRunStatus(row)',ctx),'受限提交');
  assert.equal(vm.runInContext('jiraStatusKind(row)',ctx),'waiting');
  const html=vm.runInContext('jiraCommitHtml(row)',ctx);
  assert.match(html,/客户端 r42/);
  assert.match(html,/&lt;服务端&gt; &lt;r7&gt;/);
  for(const [status,label] of [['fully_submitted','完整提交'],['blocked','阻断结束'],['abnormal','异常']]){
    ctx.row.executionResult.status=status;
    assert.equal(vm.runInContext('jiraRunStatus(row)',ctx),label);
  }
  ctx.row.status='running';ctx.row.executionResult.status=null;
  assert.equal(vm.runInContext('jiraRunStatus(row)',ctx),'正在执行');
});

test('historical review is explicit and unknown results are not submissions',()=>{
  const ctx=context();
  ctx.row={status:'completed',executionResult:{source:'historical_review',status:'unknown',commits:[]}};
  assert.equal(vm.runInContext('jiraRunStatus(row)',ctx),'历史结果未确认');
  assert.match(vm.runInContext('jiraCommitHtml(row)',ctx),/历史核对/);
  assert.doesNotMatch(vm.runInContext('jiraCommitHtml(row)',ctx),/r\d+/);
});

test('manual no submission completion is green and explicitly attributed',()=>{
  const ctx=context();
  ctx.row={status:'completed',executionResult:{source:'manual_review',status:'completed_no_submission',commits:[],note:'待补验 <说明>'}};
  assert.equal(vm.runInContext('jiraRunStatus(row)',ctx),'正常结束（无提交）');
  assert.equal(vm.runInContext('jiraStatusKind(row)',ctx),'success');
  assert.match(vm.runInContext('jiraCommitHtml(row)',ctx),/人工核对/);
  const detail=vm.runInContext('jiraExecutionDetailHtml({},row)',ctx);
  assert.match(detail,/jira-status success/);
  assert.match(detail,/待补验 &lt;说明&gt;/);
});

test('review rework uses orange label and shows its formal reason',()=>{
 const ctx=context();
 ctx.row={status:'completed',executionResult:{status:'rework_required',commits:[],note:'界面回归失败 <返工>'}};
 assert.equal(vm.runInContext('jiraRunStatus(row)',ctx),'审核不通过（待返工）');
 assert.equal(vm.runInContext('jiraStatusKind(row)',ctx),'waiting');
 const html=vm.runInContext('jiraExecutionDetailHtml({},row)',ctx);
 assert.match(html,/结果说明：界面回归失败 &lt;返工&gt;/);
 assert.match(html,/jira-status waiting/);
});

test('pool duration retains the latest execution while queued and never sums rounds',()=>{
  const ctx=context();
  ctx.row={issue_key:'TEST-1',sources:[],state:'pending',executions:[
    {status:'completed',startedAt:'2026-11-05T00:00:00Z',finishedAt:'2026-11-05T01:00:00Z'},
    {status:'completed',startedAt:'2026-11-05T02:00:00Z',finishedAt:'2026-11-06T03:02:59Z'}
  ]};
  assert.equal(vm.runInContext('jiraPoolDuration(row)',ctx),'1502 分钟');
  assert.match(vm.runInContext('jiraPoolRowHtml(row)',ctx),/<td data-label="最近运行耗时">1502 分钟<\/td>/);
});
test('pool duration includes waiting and updates in whole minutes until ended',()=>{
  let now=Date.parse('2026-11-05T02:00:59Z');
  const ctx=context({Date:class extends Date {static now(){return now}}});
  ctx.row={executions:[{status:'running',waitingFor:'blocked',startedAt:'2026-11-05T02:00:00Z'}]};
  assert.equal(vm.runInContext('jiraPoolDuration(row)',ctx),'0 分钟');
  now+=120000;
  assert.equal(vm.runInContext('jiraPoolDuration(row)',ctx),'2 分钟');
  for(const status of ['completed','failed','cancelled']) {
    Object.assign(ctx.row.executions[0],{status,finishedAt:'2026-11-05T02:01:30Z'});
    assert.equal(vm.runInContext('jiraPoolDuration(row)',ctx),'1 分钟');
  }
});
test('pool duration distinguishes no execution from missing or invalid historical times',()=>{
  const ctx=context();
  for(const row of [{},{executions:[]}]) {
    ctx.row=row;assert.equal(vm.runInContext('jiraPoolDuration(row)',ctx),'尚未运行');
  }
  for(const execution of [
    {status:'running'},
    {status:'completed',startedAt:'2026-11-05T02:00:00Z'},
    {status:'running',startedAt:'invalid'},
    {status:'completed',startedAt:'2026-11-05T02:00:00Z',finishedAt:'invalid'},
    {status:'completed',startedAt:'2026-11-05T02:00:00Z',finishedAt:'2026-11-05T01:00:00Z'}
  ]) {
    ctx.row={executions:[execution]};assert.equal(vm.runInContext('jiraPoolDuration(row)',ctx),'未记录');
  }
});


test('pool Jira link works before execution and retains context path while process links stay on monitor',()=>{
  const ctx=context();
  ctx.row={issue_key:'ZJSG-10845',server_key:'https://jira.example.test/jira/',sources:[],state:'pending'};
  assert.match(vm.runInContext('jiraPoolRowHtml(row)',ctx),/href="https:\/\/jira\.example\.test\/jira\/browse\/ZJSG-10845" target="_blank" rel="noopener"/);
  ctx.row.executions=[{retryNumber:0,status:'completed',monitorUrl:'/monitor?workflowId=run'}];
  assert.match(vm.runInContext('jiraExecutionListHtml(row)',ctx),/href="\/monitor\?workflowId=run"/);
  for(const server of [undefined,'javascript:alert(1)']) {
    ctx.row.server_key=server;
    assert.doesNotMatch(vm.runInContext('jiraPoolRowHtml(row)',ctx),/<a href=/);
  }
});

test('pool displays escaped issue type and priority with explicit missing values',()=>{
  const ctx=context();
  ctx.row={issue_key:'TEST-1',sources:[],issueType:'<sub-bug>',priority:'<P4>'};
  assert.match(vm.runInContext('jiraPoolRowHtml(row)',ctx),/&lt;sub-bug&gt; \/ &lt;P4&gt;<\/span>/);
  ctx.row.issueType=null;ctx.row.priority=null;
  assert.match(vm.runInContext('jiraPoolRowHtml(row)',ctx),/未获取 \/ 未获取<\/span>/);
});

test('background refresh replaces missing issue details after backfill',async()=>{
  const h=poolFixture();
  h.result.items=[{issue_key:'TEST-1',sources:[],state:'pending',issueType:null,priority:null}];
  await h.run('loadJiraPool()');
  assert.match(h.elements['#poolItems'].innerHTML,/<th>类型 \/ 优先级<\/th>/);
  Object.assign(h.result.items[0],{issueType:'sub-bug',priority:'P4'});
  await h.run('loadJiraPool(null,{background:true})');
  assert.match(h.elements['#poolItems'].innerHTML,/<img src="jira-sub-bug.png" width="16" height="16" alt="sub-bug" title="sub-bug"> \/ P4<\/span>/);
});

test('flow result wins over business rework and records show SOP-local retries',()=>{
 const ctx=context();
 ctx.row={status:'completed',executionResult:{flowStatus:'passed',status:'rework_required'}};
 assert.equal(vm.runInContext('jiraRunStatus(row)',ctx),'流程通过');
 assert.equal(vm.runInContext('jiraStatusKind(row)',ctx),'success');
 ctx.execution={executionNumber:2,sopName:'验收',sopRetryNumber:0,retryNumber:1};
 assert.equal(vm.runInContext('jiraExecutionLabel(execution)',ctx),'验收 · 首次执行');
 ctx.execution.sopRetryNumber=1;
 assert.equal(vm.runInContext('jiraExecutionLabel(execution)',ctx),'验收 · 第 1 次重试');
});

test('selected SOP hides redundant column but retains cross-SOP occupancy warning',()=>{
 const ctx=context();
 ctx.row={issue_key:'TEST-1',workflow_id:'repair',run_status:'completed',currentSop:{sopName:'修复'},
   executionResult:{flowStatus:'passed'},occupiedByOtherSop:{sopName:'<验收>'},executions:[],sources:[]};
 const scoped=vm.runInContext('jiraPoolRowHtml(row,true)',ctx);
 assert.doesNotMatch(scoped,/jira-sop-cell|最近执行|历史来源/);
 assert.match(scoped,/正在由&lt;验收&gt;处理，暂不可领取/);
 assert.match(vm.runInContext('jiraPoolRowHtml(row)',ctx),/jira-sop-cell/);
});

test('single-SOP group defaults to scoped data and preserves explicit all-SOP selection',async()=>{
 const h=poolFixture(),urls=[];
 h.elements['#poolSop']={value:'',innerHTML:''};
 h.result.sops=[{sopId:'repair',sopName:'修复'}];
 h.result.items=[{issue_key:'TEST-1',sources:[]}];
 h.ctx.api=async url=>{urls.push(url);return {...h.result,effectiveSopId:url.includes('autoSelectSop=true')?'repair':''}};
 await h.run('loadJiraPool()');
 assert.equal(urls.length,1);
 assert.match(urls[0],/autoSelectSop=true/);
 assert.match(urls[0],/includeCollections=false/);
 assert.equal(h.elements['#poolSop'].value,'repair');
 assert.doesNotMatch(h.elements['#poolItems'].innerHTML,/SOP 流程 \/ 来源/);
 h.run("poolFilters.sopId=''");
 await h.run('loadJiraPool(null)');
 assert.equal(urls.length,2);
 assert.match(urls[1],/autoSelectSop=false/);
 assert.match(h.elements['#poolItems'].innerHTML,/SOP 流程 \/ 来源/);
});
test('all groups and multiple SOPs retain the all-SOP default',async()=>{
 for(const allGroups of [true,false]) {
  const h=poolFixture();
  h.result.sops=allGroups?[{sopId:'one'}]:[{sopId:'one'},{sopId:'two'}];
  if(allGroups)h.ctx.groupState.selected='';
  let calls=0;h.ctx.api=async()=>{calls++;return h.result};
  await h.run('loadJiraPool()');
  assert.equal(calls,1);
  assert.equal(h.run('poolFilters.sopId'),'');
 }
});

test('pool summary follows filters inside pool and refresh stays above panels',()=>{
  const html=vm.runInContext('jiraCenterHtml()',context());
  assert.match(html,/data-jira-view="sopStats"[^>]*>SOP 统计/);
  assert.doesNotMatch(html,/领取概览|class="jira-overview"/);
  assert.ok(html.indexOf('id="jiraRefresh"')<html.indexOf('id="jiraPool"'));
  const pool=html.slice(html.indexOf('id="jiraPool"'),html.indexOf('id="jiraCollections"'));
  assert.ok(pool.indexOf('id="poolFilters"')<pool.indexOf('id="poolProjects"'));
  assert.ok(pool.indexOf('id="poolProjects"')<pool.indexOf('id="poolItems"'));
  assert.match(pool,/当前筛选/);assert.doesNotMatch(pool,/poolSchedules|SOP 定时运行/);
});
test('shared refresh loads only the selected view and prevents duplicate clicks',async()=>{
  const button={disabled:false},calls=[];
  const ctx=context({$:()=>button,calls});
  vm.runInContext("loadJiraPool=async()=>calls.push('pool');loadJiraRecords=async()=>calls.push('records');loadJiraRuns=async()=>calls.push('history');loadJiraStatistics=async()=>calls.push('statistics')",ctx);
  for(const [view,expected] of [['pool','pool'],['collections','records'],['history','history'],['statistics','statistics'],['sopStats','statistics'],['developers','statistics']]){
    calls.length=0;
    await vm.runInContext(`jiraView='${view}';refreshJiraView()`,ctx);
    assert.deepEqual(calls,[expected]);assert.equal(button.disabled,false);
  }
  calls.length=0;button.disabled=true;
  await vm.runInContext('refreshJiraView()',ctx);assert.deepEqual(calls,[]);
  button.disabled=false;
  vm.runInContext("loadJiraStatistics=async()=>{throw new Error('failed')}",ctx);
  await assert.rejects(vm.runInContext('refreshJiraView()',ctx),/failed/);
  assert.equal(button.disabled,false);
});


test('SOP options retain configured selection and remove deleted historical selection',()=>{
 const select={value:'removed',innerHTML:''};
 const ctx=context({$:()=>select});
 ctx.options=[{sopId:'current',sopName:'当前名称'}];
 assert.equal(vm.runInContext("updateJiraSopOptions('#poolSop',options)",ctx),true);
 assert.equal(select.value,'');assert.doesNotMatch(select.innerHTML,/removed|历史 SOP/);
 select.value='current';
 assert.equal(vm.runInContext("updateJiraSopOptions('#poolSop',options)",ctx),false);
 assert.equal(select.value,'current');
});

test('deleted SOP pool filter is cleared and fetched again without restoring history option',async()=>{
 const h=poolFixture(),urls=[];
 h.elements['#poolSop']={value:'deleted',innerHTML:''};h.result.sops=[];
 h.ctx.api=async u=>{urls.push(u);return h.result};
 h.run("poolFilters={project:'',task:'',state:'',sopId:'deleted'};poolSopInitialized=true");
 await h.run('loadJiraPool()');
 assert.equal(urls.length,2);assert.match(urls[0],/sopId=deleted/);
 assert.equal(new URL(urls[1],'http://localhost').searchParams.get('sopId'),'');
 assert.equal(h.elements['#poolSop'].value,'');
});

test('polling requests only the active tab and a late pool result cannot change the next tab',async()=>{
 let tick;
 const calls=[];
 const ctx=context({calls,$:()=>({}),state:{page:'jira'},document:{hidden:false},setInterval:fn=>{tick=fn}});
 vm.runInContext("loadJiraPool=async()=>calls.push('pool');loadJiraRecords=async()=>calls.push('records');loadJiraRuns=async()=>calls.push('history');loadJiraStatistics=async()=>calls.push('statistics')",ctx);
 for(const [tab,expected] of [['pool','pool'],['history','history'],['developers','statistics']]){
   vm.runInContext('jiraView='+JSON.stringify(tab),ctx);calls.length=0;tick();assert.deepEqual(calls,[expected]);
 }
 const h=poolFixture();let finish;
 h.ctx.api=()=>new Promise(r=>finish=r);
 const pending=h.run('loadJiraPool()');
 h.run("jiraView='history'");finish(h.result);
 assert.equal(await pending,false);assert.equal(h.run('poolLoaded'),false);
});

test('history restores a deleted SOP filter to the first page using only history requests',async()=>{
  const h=listFixture(),requests=[];
  h.elements['#jiraHistorySop']={value:'deleted',innerHTML:''};
  h.run("jiraView='history';jiraPage('history').page=3");
  h.ctx.api=async url=>{
    requests.push(new URL(url,'http://localhost'));
    return {items:[],sops:[{sopId:'available',sopName:'可选流程'}]};
  };
  assert.equal(await h.run('loadActiveJiraView()'),true);
  assert.deepEqual(requests.map(u=>[u.pathname,u.searchParams.get('sopId'),u.searchParams.get('page')]),[
    ['/api/jira-runs','deleted','3'],['/api/jira-runs','','1']
  ]);
  assert.match(h.elements['#jiraHistorySop'].innerHTML,/可选流程/);
  assert.equal(h.elements['#jiraHistorySop'].value,'');
});

test('账号采集展开显示各 SOP，未出结果显示横线，已完成零单显示零',()=>{
  const h=poolFixture();
  h.ctx.row={requestId:'a',accountPoll:true,accountName:'账号<一>',createdAt:'2026-11-24T01:00:00Z',finishedAt:null,
    state:'collecting',count:0,sopResults:[{sopName:'<计划>',state:'collecting',count:0,reason:'<提示>'}]};
  let html=h.run("recordTableHtml([row],'poll')");
  assert.match(html,/账号&lt;一&gt;/);
  assert.match(html,/aria-expanded="false"/);assert.match(html,/class="jira-record-detail" hidden/);
  assert.match(html,/采集中/);assert.match(html,/&lt;计划&gt;/);assert.match(html,/&lt;提示&gt;/);
  assert.doesNotMatch(html,/<td>0<\/td>/);
  h.run("expandedRecords.add('a');row.state='ready';row.finishedAt='2026-11-24T01:00:04Z'");
  html=h.run("recordTableHtml([row],'poll')");
  assert.match(html,/aria-expanded="true"/);assert.match(html,/<td>4 秒<\/td>/);assert.match(html,/<td>0<\/td>/);
  h.ctx.old={requestId:'old',sopName:'原任务',state:'ready',count:1};
  assert.match(h.run("recordTableHtml([old],'poll')"),/历史任务采集/);
  assert.doesNotMatch(h.run("recordTableHtml([old],'poll')"),/data-record-expand/);
});
test('派发单独请求与分页，迟到的账号结果不能覆盖派发列表',async()=>{
  const h=poolFixture(),urls=[];
  h.elements['#recordNotice']={textContent:''};
  h.run("jiraView='collections';jiraPage('dispatch').page=3");
  let resolve;
  h.ctx.api=url=>{urls.push(url);return new Promise(r=>resolve=r)};
  const pending=h.run('loadActiveJiraView()');
  h.run("recordKind='dispatch'");
  h.ctx.api=async url=>{urls.push(url);return {items:[{source:'schedule',state:'waiting',count:0,sopName:'计划',name:'定时任务'}]}};
  assert.equal(await h.run('loadActiveJiraView()'),true);
  resolve({items:[]});assert.equal(await pending,false);
  assert.match(urls[0],/jira-collections\?kind=poll/);assert.match(urls[1],/kind=dispatch/);assert.match(urls[1],/page=3/);
  const html=h.elements['#poolCollections'].innerHTML;
  assert.match(html,/定时任务/);assert.match(html,/等待采集结果/);assert.doesNotMatch(html,/<td>0<\/td>/);
});

test('挂载资料在全部和按流程筛选时都能查看',()=>{
  const ctx=context();
  ctx.row={issue_key:'TEST-1',sources:[],projectProfileId:'card',projectProfileName:'<客户端>',profileFromSop:true};
  for(const scoped of [false,true]){
    const html=vm.runInContext('jiraPoolRowHtml(row,'+scoped+')',ctx);
    assert.match(html,/挂载资料.*data-pool-profile="card".*&lt;客户端&gt;.*SOP 默认/);
  }
  delete ctx.row.projectProfileId;
  assert.match(vm.runInContext('jiraPoolRowHtml(row)',ctx),/data-label="挂载资料">—/);
});

test('长分类依据只在弹窗显示，保留状态、告警和同一工单的后台更新',async()=>{
  const h=poolFixture(),body={};
  const dialog={open:false,dataset:{},querySelector:()=>body,showModal(){this.open=true},close(){this.open=false}};
  h.elements['#jiraClassification']=dialog;
  const row={id:37,issue_key:'TEST-37',title:'<标题>',state:'pending',sources:[],stop_pending:true,
    targetSopName:'<修复>',projectProfileName:'<国服>',classificationReason:'<原因>'+ '说明'.repeat(200)};
  h.result.items=[row];
  await h.run('loadJiraPool()');
  h.ctx.row=row;
  for(const scoped of [false,true]){
    const html=h.run('jiraPoolRowHtml(row,'+scoped+')');
    assert.match(html,/待分配.*data-pool-classification="37".*分类依据.*等待确认执行已停止/);
    assert.doesNotMatch(html,/原因|说明/);
  }
  h.run("showJiraClassification('37')");
  assert.equal(dialog.open,true);
  assert.match(body.innerHTML,/TEST-37/);
  for(const text of ['标题','修复','国服','原因'])assert.ok(body.innerHTML.includes('&lt;'+text+'&gt;'));
  assert.ok(body.innerHTML.includes('说明'.repeat(200)));
  row.classificationReason='新的分类说明';
  await h.run('loadJiraPool(undefined,{background:true})');
  assert.equal(dialog.open,true);
  assert.match(body.innerHTML,/新的分类说明/);
  await h.run('loadJiraPool()');
  assert.equal(dialog.open,false);
  h.run("showJiraClassification('37')");
  h.result.items=[];
  await h.run('loadJiraPool(undefined,{background:true})');
  assert.equal(dialog.open,false);
  delete row.classificationReason;
  assert.doesNotMatch(h.run('jiraPoolRowHtml(row)'),/data-pool-classification/);
});
