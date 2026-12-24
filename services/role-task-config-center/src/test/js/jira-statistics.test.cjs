const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const code=fs.readFileSync('src/main/resources/static/jira-statistics.js','utf8');
function fixture(href='http://localhost/?page=jira'){
 const nodes=Object.fromEntries(['#jiraStatistics','#jiraStatsBody','#jiraStatsNotice'].map(k=>[k,{innerHTML:'',textContent:''}]));
 const ctx=vm.createContext({URL,URLSearchParams,location:{href},history:{replaceState(_,title,url){ctx.location.href=url.href}},setInterval(){},state:{page:'jira'},jiraView:'statistics',groupState:{selected:'',items:[]},$:k=>nodes[k],groupName:id=>id,time:v=>v,esc:v=>String(v).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;')});
 vm.runInContext(fs.readFileSync('src/main/resources/static/jira-pagination.js','utf8'),ctx);vm.runInContext(code,ctx);return {ctx,nodes,run:s=>vm.runInContext(s,ctx)};
}
const result={summary:{total:2,full:1,limited:1,noSubmission:0,passed:2,blocked:0,other:0},groups:[],developers:[{developer:'<甲>',total:3,full:1,limited:1,noSubmission:0,passed:2,blocked:1}],generatedAt:'now'};
test('passes, empty denominator and escaped developer names',async()=>{
 const h=fixture();h.ctx.jiraView='developers';h.ctx.api=async()=>result;await h.run('loadJiraStatistics()');
 assert.match(h.nodes['#jiraStatsBody'].innerHTML,/&lt;甲>/);assert.equal(h.run('statsPercent(0,0)'),'—');
});
test('late group response cannot overwrite new scope',async()=>{
 const h=fixture();let resolve;h.ctx.api=()=>new Promise(r=>resolve=r);const pending=h.run('loadJiraStatistics()');h.ctx.groupState.selected='next';resolve(result);await pending;assert.equal(h.nodes['#jiraStatsBody'].innerHTML,'');
});
test('refresh failure retains previous results',async()=>{
 const h=fixture();h.ctx.api=async()=>result;await h.run('loadJiraStatistics()');const before=h.nodes['#jiraStatsBody'].innerHTML;
 h.ctx.api=async()=>{throw Error('offline')};await h.run('loadJiraStatistics()');assert.equal(h.nodes['#jiraStatsBody'].innerHTML,before);assert.match(h.nodes['#jiraStatsNotice'].textContent,/保留/);
});
test('hidden statistics do not request data',async()=>{const h=fixture();h.ctx.jiraView='pool';h.ctx.api=async()=>assert.fail('unexpected request');await h.run('loadJiraStatistics()')});

test('developer total includes non-passing issues and opens unfiltered details',async()=>{
 const h=fixture();h.ctx.jiraView='developers';h.ctx.api=async()=>result;await h.run('loadJiraStatistics()');
 const html=h.nodes['#jiraStatsBody'].innerHTML;
 assert.match(html,/<th>开发人<\/th><th>Jira 总数<\/th>/);
 assert.match(html,/data-stat-category="" data-stat-group="" data-stat-developer="&lt;甲>">3<\/button>/);
});

test('blocked-only developers remain visible with a filtered detail button',async()=>{
 const h=fixture();h.ctx.jiraView='developers';h.ctx.api=async()=>({...result,developers:[{developer:'乙',total:2,full:0,limited:0,noSubmission:0,passed:0,blocked:2}]});
 await h.run('loadJiraStatistics()');
 const html=h.nodes['#jiraStatsBody'].innerHTML;
 assert.match(html,/<th>流程通过总数<\/th><th>阻断<\/th>/);
 assert.match(html,/data-stat-category="blocked" data-stat-group="" data-stat-developer="乙">2<\/button>/);
});

test('manual completion detail is green and remains a separate category',async()=>{
 const h=fixture();
 h.nodes['#jiraStatsDetails']={open:true};
 for(const k of ['#jiraStatsItems','#jiraStatsCategory','#jiraStatsDetailRefresh','#jiraStatsMore'])h.nodes[k]={innerHTML:''};
 h.ctx.api=async()=>({items:[{issueKey:'TEST-1',title:'已有修复',groupIds:[],developer:'甲',status:'completed_no_submission',finishedAt:'today'}],nextCursor:null,generatedAt:'now'});
 await h.run("showJiraStatItems({category:'completed_no_submission'})");
 assert.match(h.nodes['#jiraStatsItems'].innerHTML,/jira-status success">通过无提交/);
 assert.match(h.nodes['#jiraStatsItems'].innerHTML,/value="completed_no_submission" selected/);
});

test('manual completion contributes to total and developer passes with its own column',async()=>{
 const h=fixture();
 const counts={total:4,full:1,limited:1,noSubmission:1,passed:3,blocked:0,other:1};
 h.ctx.api=async()=>({summary:counts,groups:[{groupId:'group',...counts}],developers:[{developer:'甲',...counts}],generatedAt:'now'});
 await h.run('loadJiraStatistics()');
 const html=h.nodes['#jiraStatsBody'].innerHTML;
 assert.match(html,/100.0%/);
 assert.match(html,/data-stat-category="passed" data-stat-group="" data-stat-developer="">3<\/button>/);
 h.ctx.jiraView='developers';await h.run('loadJiraStatistics()');
 assert.match(h.nodes['#jiraStatsBody'].innerHTML,/data-stat-category="passed" data-stat-group="" data-stat-developer="甲">3<\/button>/);
 assert.match(html,/data-stat-category="completed_no_submission" data-stat-group="group" data-stat-developer="">1<\/button>/);
 assert.match(h.nodes['#jiraStatsBody'].innerHTML,/data-stat-category="completed_no_submission" data-stat-group="" data-stat-developer="甲">1<\/button>/);
});

test('unconfirmed submissions count as passes without a summary column or detail filter',async()=>{
 const h=fixture();
 const counts={total:1,submissionUnknown:1,passed:1,blocked:0};
 h.ctx.api=async()=>({summary:counts,groups:[{groupId:'group',...counts}],developers:[{developer:'甲',...counts}],generatedAt:'now'});
 for(const view of ['statistics','developers']){
  h.ctx.jiraView=view;
  await h.run('loadJiraStatistics()');
  const html=h.nodes['#jiraStatsBody'].innerHTML;
  assert.doesNotMatch(html,/提交未确认|data-stat-category="submission_unknown"/);
  const [header,row]=html.match(/<tr>.*?<\/tr>/g);
  const columns=9;
  assert.equal((header.match(/<th>/g)||[]).length,columns);
  assert.equal((row.match(/<td>/g)||[]).length,columns);
  assert.match(html,/data-stat-category="passed"[^>]*>1<\/button>/);
 }

 h.nodes['#jiraStatsDetails']={open:true};
 for(const k of ['#jiraStatsItems','#jiraStatsCategory','#jiraStatsDetailRefresh'])h.nodes[k]={innerHTML:''};
 h.ctx.api=async()=>({items:[{issueKey:'TEST-1',title:'待核实',groupIds:[],developer:'甲',status:'submission_unknown',flowStatus:'passed'}],generatedAt:'now'});
 await h.run("showJiraStatItems({category:'passed'})");
 assert.doesNotMatch(h.nodes['#jiraStatsItems'].innerHTML,/<option value="submission_unknown"/);
 assert.match(h.nodes['#jiraStatsItems'].innerHTML,/<small>历史 SOP 未记录 · 流程通过（提交未确认）<\/small>/);
});

test('legacy rework remains readable without a business-verdict filter',async()=>{
 const h=fixture();
 h.nodes['#jiraStatsDetails']={open:true};
 for(const k of ['#jiraStatsItems','#jiraStatsCategory','#jiraStatsDetailRefresh','#jiraStatsMore'])h.nodes[k]={innerHTML:''};
 h.ctx.api=async()=>({items:[{issueKey:'TEST-1',title:'回归失败',groupIds:[],developer:'甲',status:'rework_required',finishedAt:'today'}],nextCursor:null,generatedAt:'now'});
 await h.run("showJiraStatItems({category:'rework_required'})");
 assert.match(h.nodes['#jiraStatsItems'].innerHTML,/jira-status waiting">审核不通过（待返工）/);
 assert.doesNotMatch(h.nodes['#jiraStatsItems'].innerHTML,/value="rework_required"/);
});

test('flow pass rate excludes pending and cancellation and sends SOP filter',async()=>{
 const h=fixture();let url;
 h.run("jiraStatsSop='selected-sop'");
 h.ctx.api=async u=>{url=u;return {sops:[{sopId:'selected-sop',sopName:'当前流程'}],summary:{total:10,passed:2,blocked:1},groups:[],developers:[],generatedAt:'now'}};
 await h.run('loadJiraStatistics()');
 assert.match(url,/sopId=selected-sop/);
 assert.match(h.nodes['#jiraStatsBody'].innerHTML,/66.7%/);
 assert.doesNotMatch(h.nodes['#jiraStatsBody'].innerHTML,/NaN/);
});

test('developer tab has independent pages and the results tab retains full summary',async()=>{
 const h=fixture();
 h.ctx.api=async()=>({...result,developers:Array.from({length:45},(_,i)=>({developer:'开发人'+String(i).padStart(2,'0'),total:1,passed:1}))});
 await h.run('loadJiraStatistics()');assert.doesNotMatch(h.nodes['#jiraStatsBody'].innerHTML,/<h3>开发人统计/);
 h.ctx.jiraView='developers';h.run("jiraPage('developers').page=2");await h.run('loadJiraStatistics()');
 const html=h.nodes['#jiraStatsBody'].innerHTML;
 assert.match(html,/开发人10/);assert.doesNotMatch(html,/开发人00|开发人20|jira-stats-metrics/);
 assert.equal(h.run("jiraPage('developers').total"),45);
 h.ctx.jiraView='statistics';await h.run('loadJiraStatistics()');
 assert.match(h.nodes['#jiraStatsBody'].innerHTML,/jira-stats-metrics/);
 assert.equal(h.run("jiraPage('developers').page"),2);
});

test('deleted SOP restored from URL returns to all SOPs and reloads statistics',async()=>{
 const h=fixture(),urls=[];h.run("jiraStatsSop='deleted'");
 h.ctx.api=async u=>{urls.push(u);return {...result,sops:[]}};
 await h.run('loadJiraStatistics()');
 assert.equal(urls.length,2);assert.match(urls[0],/sopId=deleted/);
 assert.equal(new URL(urls[1],'http://localhost').searchParams.get('sopId'),'');
 assert.equal(h.run('jiraStatsSop'),'');
});

test('SOP tab lists independent results, configured zero rows and scoped drilldowns',async()=>{
 const h=fixture(),requests=[];h.ctx.jiraView='sopStats';
 h.ctx.api=async url=>{
   requests.push(url);
   return {generatedAt:'now',sops:[{sopId:'repair',sopName:'<修复>'},{sopId:'empty',sopName:'零记录流程'}],
     sopResults:[{sopId:'repair',sopName:'旧名称',total:1,passed:1,blocked:0},
       {sopId:'acceptance',sopName:'历史验收',total:1,passed:0,blocked:1},
       {sopId:null,sopName:null,total:1,passed:1,blocked:0}]};
 };
 await h.run('loadJiraStatistics()');
 assert.match(requests[0],/bySop=true/);
 const html=h.nodes['#jiraStatsBody'].innerHTML;
 for(const label of ['&lt;修复>','历史验收','历史 SOP 未记录','零记录流程'])assert.ok(html.includes(label));
 assert.match(html,/data-stat-sop="repair" data-stat-category="passed"[^>]*>1</);
 assert.match(html,/data-stat-sop="acceptance" data-stat-category="blocked"[^>]*>1</);
 assert.match(html,/data-stat-sop="empty" data-stat-category=""[^>]*>0</);
 assert.equal(h.run("jiraPage('sopStats').total"),4);
 h.run('showJiraStatItems=filters=>globalThis.clicked=filters');
 for(const sop of ['acceptance','']){
   h.nodes['#jiraStatsBody'].onclick({target:{closest:()=>({dataset:{statSop:sop,statCategory:'blocked',statGroup:'team',statDeveloper:''}})}});
   assert.equal(h.ctx.clicked.sopId,sop);assert.equal(h.ctx.clicked.bySop,true);assert.equal(h.ctx.clicked.groupId,'team');
 }
});

test('external conditions have a separate developer count and are excluded from the rate',async()=>{
 const h=fixture();
 h.ctx.jiraView='developers';
 h.ctx.api=async()=>({...result,developers:[{developer:'甲',total:10,passed:7,blocked:1,external_condition_limited:2}]});
 await h.run('loadJiraStatistics()');
 const html=h.nodes['#jiraStatsBody'].innerHTML;
 assert.match(html,/data-stat-category="external_condition_limited" data-stat-group="" data-stat-developer="甲">2</);
 assert.match(html,/>87.5%<\/td>/);
});

test('date shortcuts roll over at Beijing midnight and preserve the selected number of days',()=>{
 for (const [range,start] of [['1','2027-01-01'],['3','2026-12-30'],['7','2026-12-26']]) {
   const h=fixture('http://localhost/?jiraRange='+range);
   assert.equal(h.run("jiraStatsDates(Date.parse('2026-12-31T15:59:59Z')).endDate"),'2026-12-31');
   const dates=h.run("jiraStatsDates(Date.parse('2026-12-31T16:00:00Z'))");
   assert.equal(dates.startDate,start);
   assert.equal(dates.endDate,'2027-01-01');
 }
});

test('custom dates survive reload, apply to summary and paged details, and skip developers',async()=>{
 const h=fixture('http://localhost/?jiraRange=custom&jiraStart=2026-12-18&jiraEnd=2026-12-20&jiraProject=TEST');
 const requests=[];
 h.ctx.api=async url=>{
   requests.push(new URL(url,'http://localhost').searchParams);
   return {...result,sops:[],sopResults:[],items:[{issueKey:'TEST-1',groupIds:[],finishedAt:'2026-12-17T16:00:00Z'}]};
 };
 h.nodes['#jiraStatsDetails']={open:true};
 for(const k of ['#jiraStatsItems','#jiraStatsCategory','#jiraStatsDetailRefresh'])h.nodes[k]={};
 for(const view of ['statistics','sopStats','developers']){
   h.ctx.jiraView=view;
   await h.run('loadJiraStatistics({background:true})');
   const dataset={statCategory:'passed',statGroup:'team',statDeveloper:''};
   if(view==='sopStats')dataset.statSop='repair';
   await h.nodes['#jiraStatsBody'].onclick({target:{closest:()=>({dataset})}});
   if(view!=='developers')assert.match(h.nodes['#jiraStatsItems'].innerHTML,/2026\/12\/18/);
   h.run("jiraPage('statDetails').page=2");
   await h.nodes['#jiraStatsDetailRefresh'].onclick();
   assert.equal(requests.at(-1).get('page'),'2');
   assert.equal(requests.length,3);
   for(const params of requests.splice(0)){
     assert.equal(params.get('startDate'),view==='developers'?null:'2026-12-18');
     assert.equal(params.get('endDate'),view==='developers'?null:'2026-12-20');
     assert.equal(params.get('project'),'TEST');
     assert.equal(params.has('bySop'),view==='sopStats');
   }
 }
});

test('date controls validate before committing, reset paging, and leave drafts alone on refresh',async()=>{
 const {ctx,nodes,run}=fixture();
 const requests=[];
 ctx.api=async url=>{requests.push(url);return result};
 const form=nodes['#jiraStatsFilter']={requestSubmit(){return this.onsubmit({preventDefault(){}})}};
 const dates=nodes['#jiraStatsDates']={dataset:{},querySelectorAll:()=>[]};
 const start=nodes['#jiraStatsStart']={focus(){}};
 const end=nodes['#jiraStatsEnd']={setCustomValidity(message){this.message=message},reportValidity(){}};
 for(const key of ['#jiraStatsReset','#jiraCustomDates','#jiraStatsProject','#jiraStatsSop'])nodes[key]={value:''};
 const choose=range=>dates.onclick({target:{closest:()=>({dataset:{range}})}});
 run("bindJiraStatistics();jiraPage('sopStats').page=3;jiraPage('developers').page=2");
 choose('3');
 assert.equal(new URL(ctx.location.href).searchParams.get('jiraRange'),'3');
 assert.equal(run("jiraPage('sopStats').page"),1);
 assert.equal(run("jiraPage('developers').page"),2);
 choose('custom');
 start.value='2026-12-20';end.value='2026-12-18';
 form.requestSubmit();
 assert.match(end.message,/结束日期/);
 assert.equal(requests.length,1);
 start.value='2026-12-18';start.oninput();
 await form.requestSubmit();
 assert.equal(new URL(ctx.location.href).searchParams.get('jiraStart'),'2026-12-18');
 end.value='2026-12-21';
 await run('loadJiraStatistics({background:true})');
 assert.match(requests.at(-1),/endDate=2026-12-18/);
 assert.equal(end.value,'2026-12-21');
 nodes['#jiraStatsReset'].onclick();
 assert.doesNotMatch(ctx.location.href,/jiraRange|jiraStart|jiraEnd/);
 assert.doesNotMatch(requests.at(-1),/startDate|endDate/);
 assert.equal(start.disabled,true);
});
