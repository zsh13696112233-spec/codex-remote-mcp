const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync("src/main/resources/static/app.js", "utf8");
function fixture() {
  const listeners = {};
  const submit = {disabled:false};
  const form = {
    dataset:{}, elements:{executor:{value:""}}, querySelector:()=>submit,
    addEventListener:(event, handler)=>listeners[event]=handler,
  };
  const dialog = {showModal(){this.open=true}, close(){this.open=false}, addEventListener(){}};
  const elements = {"#runTaskDialog":dialog, "#runTaskTitle":{}, "#runTaskForm":form};
  const machine = {agentId:"debug-a", groupId:"group", capabilities:["executor"],
    debugMode:true, enabled:true, testStatus:"passed", ip:"127.0.0.1", port:1234};
  const requests = [];
  const context = vm.createContext({$:key=>elements[key], esc:String, URLSearchParams,
    toast(){}, window:{open(){}}, api:async(path)=>{
      requests.push(path);
      if(path==="/api/agents")return {agents:[machine, {...machine,agentId:"normal",debugMode:false},
        {...machine,agentId:"outside",groupId:"other"}, {...machine,agentId:"failed",testStatus:"failed"}]};
      return {monitorUrl:"/monitor"};
    }});
  vm.runInContext(source.slice(source.indexOf("async function openRunTask"),source.indexOf("function taskCard")),context);
  return {form,dialog,requests,context,submit:()=>listeners.submit({currentTarget:form,preventDefault(){}})};
}
test("manual run lists only same-group debug executors and posts the choice for this run",async()=>{
  const h=fixture();
  await h.context.openRunTask({id:"task",name:"任务",groupId:"group"});
  const options=h.form.elements.executor.innerHTML;
  assert.match(options,/自动分配普通执行机/);
  assert.match(options,/debug-a/);
  assert.doesNotMatch(options,/normal|outside|failed/);
  h.form.elements.executor.value="debug-a";
  await h.submit();
  assert.equal(h.requests.at(-1),"/api/task-definitions/task/runs?debugExecutorId=debug-a");
  assert.equal(h.dialog.open,false);
});
test("default run omits the selection and a failed submission releases the form for retry",async()=>{
  const h=fixture();
  await h.context.openRunTask({id:"task",name:"任务",groupId:"group"});
  const api=h.context.api;
  h.context.api=async()=>{throw Error("已有待处理请求")};
  await h.submit();
  assert.equal(h.form.querySelector().disabled,false);
  assert.equal(h.dialog.open,true);
  h.context.api=api;
  await h.submit();
  assert.equal(h.requests.at(-1),"/api/task-definitions/task/runs");
});
