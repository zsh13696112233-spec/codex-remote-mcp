const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function fixture() {
  const calls = [];
  const alert = {}, submit = {}, cancel = {};
  const form = {
    elements:{name:{value:'资料'}, workingDirectory:{value:''}, fields:{value:''}},
    querySelector:q => ({'[role=alert]':alert,'[type=submit]':submit,'[type=button]':cancel})[q]
  };
  const preview = {textContent:''}, status = {textContent:''};
  const dialog = {querySelector:q=>q==='pre'?preview:q==='p'?status:form, setAttribute(){}, showModal(){}, close(){this.open=false;this.onclose();}, remove(){}};
  const ctx = vm.createContext({
    document:{createElement:()=>dialog,body:{append(){}}}, esc:s=>s, concreteGroup:()=>'group',
    confirm:()=>false, api:async (url, options)=>calls.push({url, body:JSON.parse(options.body)})
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname,'../../main/resources/static/project-profiles.js'),'utf8'),ctx);
  const render = ctx.renderProjectProfiles;
  ctx.renderProjectProfiles = async ()=>{};
  const save = () => form.onsubmit({preventDefault(){}});
  return {ctx,dialog,preview,status,fields:form.elements.fields,alert,submit,calls,save,render};
}

test('项目资料列表中每张卡片都能编辑对应的资料',async ()=>{
  const {ctx,render}=fixture();
  const profiles=['first','second'].map(id=>({id,name:id,version:1}));
  const buttons=[];
  const content={querySelectorAll(){
    for (const [,id] of this.innerHTML.matchAll(/data-edit-profile="([^"]+)"/g)) {
      buttons.push({dataset:{editProfile:id}});
    }
    return buttons;
  }};
  ctx.$=()=>content;
  ctx.state={page:'project-profiles'};
  ctx.api=async()=>({profiles});
  const edited=[];
  ctx.openProfileEditor=(_,profile)=>edited.push(profile.id);
  await render();
  buttons.forEach(button=>button.onclick());
  assert.deepEqual(edited,['first','second']);
  assert.doesNotMatch(content.innerHTML,/data-dialog-close/);
});

test('profile cards show only credential names and display missing directory and credentials clearly',()=>{
  const {ctx}=fixture();
  ctx.esc=s=>String(s).replaceAll('<','&lt;').replaceAll('"','&quot;');
  const profile={id:'id',name:'资料 <A>',version:2,credentialKeys:['jira','git'],
    workingDirectory:'D:\\Game',username:'private-user',fields:{note:'private-note'},token:'private-token'};
  const card=ctx.projectProfileCard(profile);
  assert.match(card,/资料 &lt;A>/);
  assert.match(card,/>Jira<.*>git</);
  assert.match(card,/D:\\Game/);
  assert.match(card,/版本 2/);
  assert.match(card,/data-edit-profile="id"/);
  assert.doesNotMatch(card,/private-|<A>/);
  const empty=ctx.projectProfileCard({...profile,credentialKeys:[],workingDirectory:''});
  assert.match(empty,/未配置/);
  assert.match(empty,/执行机备用工作目录/);
});

test('one JSON editor sends credentials separately from fields and clears input after saving',async ()=>{
  const {ctx,dialog,fields,calls,save}=fixture();
  ctx.editProjectProfile();
  assert.doesNotMatch(dialog.innerHTML,/name="(username|token|clearToken)"/);
  const credentials={jira:{username:'reader',token:'fixture'},git:{password:'fixture2'}};
  fields.value=JSON.stringify({branch:'main',credentials});
  await Promise.all([save(),save()]);
  assert.deepEqual(calls,[{url:'/api/project-profiles',body:{
    groupId:'group',name:'资料',workingDirectory:'',fields:{branch:'main'},credentials
  }}]);
  assert.equal(fields.value,'');
});

test('editing fetches only the Jira token into the textarea and confirms deletion',async ()=>{
  const {ctx,dialog,fields,calls,save,submit}=fixture();
  const profile={id:'id',groupId:'group',version:3,fields:{branch:'main'},
    username:'reader',hasToken:true,credentialKeys:['jira','git']};
  const button={isConnected:true};
  ctx.state={page:'project-profiles'};
  const post=ctx.api;
  let loads=0;
  ctx.api=async (url, options)=>{
    loads++;
    assert.equal(url,'/api/project-profiles/id/edit-token');
    assert.equal(options.method,'POST');
    assert.equal(options.cache,'no-store');
    assert.deepEqual(JSON.parse(options.body),{groupId:'group',version:3});
    return {token:'fixture-secret'};
  };
  await Promise.all([ctx.openProfileEditor(button,profile),ctx.openProfileEditor(button,profile)]);
  assert.equal(loads,1);
  assert.doesNotMatch(dialog.innerHTML+JSON.stringify(profile),/fixture-secret/);
  const data=JSON.parse(fields.value);
  assert.deepEqual(data,{branch:'main',credentials:{jira:{username:'reader',token:'fixture-secret'},git:null}});
  ctx.api=post;
  data.credentials.jira.token='';
  fields.value=JSON.stringify(data);
  await save();
  assert.equal(calls.length,0);
  fields.value='{"branch":"next"}';
  await save();
  assert.equal(calls.length,0);
  assert.equal(submit.disabled,false);
  ctx.confirm=message=>message.includes('jira、git');
  await save();
  assert.equal(calls[0].url,'/api/project-profiles/id');
  assert.equal(calls[0].body.version,3);
  assert.deepEqual(calls[0].body.credentials,{});
  assert.equal(fields.value,'');
});

test('a failed or stale token read never opens an empty credential editor',async ()=>{
  const {ctx,dialog}=fixture();
  const profile={id:'id',groupId:'group',hasToken:true,version:3};
  const button={isConnected:true};
  ctx.state={page:'project-profiles'};
  const errors=[];
  ctx.toast=message=>errors.push(message);
  ctx.api=async()=>{throw new Error('请刷新');};
  await ctx.openProfileEditor(button,profile);
  assert.deepEqual(errors,['请刷新']);
  assert.equal(button.disabled,false);
  ctx.api=async()=>{button.isConnected=false;return {token:'fixture-secret'};};
  await ctx.openProfileEditor(button,profile);
  assert.equal(dialog.innerHTML,undefined);
  ctx.api=async()=>{throw new Error('unexpected');};
  await ctx.openProfileEditor({isConnected:true},{...profile,hasToken:false});
  assert.match(dialog.innerHTML,/编辑项目资料/);
});

test('invalid JSON never echoes values and leaves the editor available',async ()=>{
  const {ctx,fields,alert,calls,save,submit}=fixture();
  ctx.editProjectProfile();
  for (const text of ['{"token": private}', '[]', '{"credentials":null}', '{"credentials":[]}']) {
    fields.value=text;
    await save();
    assert.match(alert.textContent,/JSON/);
    assert.doesNotMatch(alert.textContent,/private/);
    assert.equal(submit.disabled,false);
  }
  assert.equal(calls.length,0);
});

test('分发中心按当前分组和版本读取完整 Jira 资料，关闭后清空预览',async()=>{
  const {ctx,dialog,preview}=fixture();
  const urls=[];
  const profile={id:'card',groupId:'group',name:'服务端',workingDirectory:'D:/game',version:3,
    fields:{版本:'测试版',子项:[0,false]},credentialKeys:['jira','git'],hasToken:true,username:'reader'};
  const token='fixture-</pre><script>';
  ctx.api=async (url,options)=>{
    urls.push(url);
    if(url==='/api/project-profiles/card')return profile;
    assert.equal(options.method,'POST');
    assert.equal(options.cache,'no-store');
    assert.deepEqual(JSON.parse(options.body),{groupId:'group',version:3});
    return {token};
  };
  dialog.open=true;
  await ctx.viewProjectProfile('card');
  assert.deepEqual(urls,['/api/project-profiles/card','/api/project-profiles/card/edit-token']);
  assert.match(dialog.innerHTML,/服务端/);
  assert.match(dialog.innerHTML,/当前版本/);
  assert.match(dialog.innerHTML,/自定义资料（JSON）/);
  assert.doesNotMatch(dialog.innerHTML+JSON.stringify(profile),/fixture-|<script>|data-edit-profile/);
  assert.deepEqual(JSON.parse(preview.textContent),{...profile.fields,credentials:{jira:{username:'reader',token},git:null}});
  dialog.close();
  assert.equal(preview.textContent,'');
});

test('未配置 Jira Token 时只读普通资料，空对象显示为 {}',async()=>{
  const {ctx,dialog,preview}=fixture();
  const profile={id:'card',name:'项目',version:3,fields:{},credentialKeys:[],hasToken:false};
  const urls=[];
  ctx.api=async url=>{urls.push(url);return profile};
  dialog.open=true;
  await ctx.viewProjectProfile('card');
  assert.equal(preview.textContent,'{}');
  profile.fields={配置:{开关:false,列表:[0,'</pre><script>']}};
  await ctx.viewProjectProfile('card');
  assert.deepEqual(urls,['/api/project-profiles/card','/api/project-profiles/card']);
  assert.equal(preview.textContent,JSON.stringify(profile.fields,null,2));
  assert.doesNotMatch(dialog.innerHTML,/<script>|完整 Jira Token/);
});

test('版本变化提示读取失败，弹窗关闭后不读取或展示迟到的凭据',async()=>{
  const {ctx,dialog,preview,status}=fixture();
  const profile={id:'card',groupId:'group',version:1,hasToken:true,credentialKeys:['jira']};
  dialog.open=true;
  ctx.api=async(url,options)=>{
    if(!options)return profile;
    throw Error('版本变化，请刷新');
  };
  await ctx.viewProjectProfile('card');
  assert.match(status.textContent,/版本变化/);
  assert.equal(preview.textContent,'');
  let reads=0;
  ctx.api=async(url,options)=>{
    if(!options)return profile;
    reads++;
    dialog.close();
    return {token:'fixture-late'};
  };
  await ctx.viewProjectProfile('card');
  assert.equal(preview.textContent,'');
  await ctx.viewProjectProfile('card');
  assert.equal(reads,1);
  assert.doesNotMatch(dialog.innerHTML,/fixture-late|自定义资料（JSON）/);
});

test('采集资料列表刷新保留原选择，失效或加载失败时不自动切换用途',async()=>{
  const {ctx}=fixture();
  const draft={groupId:'g',projectProfileId:'old'};
  const select={isConnected:true};
  ctx.state={sop:{draft}};
  ctx.api=async()=>({profiles:[{id:'new',name:'新资料'}]});
  await ctx.loadProfileChoices(select,draft);
  assert.match(select.innerHTML,/原资料不可用/);
  assert.equal(select.value,'old');
  const previous=select.innerHTML;
  ctx.api=async()=>{throw Error('无法加载')};
  const errors=[];
  ctx.toast=message=>errors.push(message);
  await ctx.loadProfileChoices(select,draft);
  assert.deepEqual(errors,['无法加载']);
  assert.equal(select.innerHTML,previous);
  assert.equal(draft.projectProfileId,'old');
  ctx.state.sop.draft={groupId:'other'};
  ctx.api=async()=>({profiles:[]});
  await ctx.loadProfileChoices(select,draft);
  assert.equal(select.innerHTML,previous);
});
