const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync('src/main/resources/static/app.js','utf8');
function fixture(){
  const nodes=new Map();
  const $=selector=>{
    if(!nodes.has(selector))nodes.set(selector,{
      value:'',listeners:{},validity:'',open:false,
      addEventListener(type,handler){this.listeners[type]=handler},
      setCustomValidity(message){this.validity=message},
      reportValidity(){this.reported=true},focus(){},
      showModal(){this.open=true},close(){this.open=false},
    });
    return nodes.get(selector);
  };
  const form=$('#roleForm');
  Object.assign(form,{reset(){},duty:$('#roleDutyText'),dataset:{},elements:{groupId:{value:'group'}},name:{value:'角色'},enabled:{checked:true},id:{value:'role'},version:{value:'2'},querySelector:()=>$('submit')});
  const requests=[];
  const context=vm.createContext({$,bindGroupForm(){},toast(){},render(){},api:async(path,options)=>requests.push(JSON.parse(options.body))});
  vm.runInContext(source.slice(source.indexOf('function openRole('),source.indexOf('function taskRequirements')),context);
  vm.runInContext(source.split('\n').find(line=>line.startsWith('$("#roleForm").addEventListener("submit"')),context);
  const open=()=>context.openRole({id:'role',version:2,name:'角色',duty:'原职责',enabled:true});
  open();
  return {$,form,requests,context,open,save:()=>form.listeners.submit({preventDefault(){},currentTarget:form})};
}
test('edit shows the duty directly and saves the complete multiline value',async()=>{
  const h=fixture();
  assert.equal(h.$('#roleDialog').open,true);
  assert.equal(h.form.duty.value,'原职责');
  h.form.duty.value='未保存';h.$('#roleDialog').close();h.open();
  assert.equal(h.form.duty.value,'原职责');
  const longText='职责\n'.repeat(10000);
  h.form.duty.value=longText;
  await h.save();
  assert.equal(h.requests[0].duty,longText);
  assert.equal(h.requests[0].version,2);
});
test('blank duty is rejected inline and validity resets on input and reopening',async()=>{
  const h=fixture();h.form.duty.value='  \n';await h.save();
  assert.equal(h.requests.length,0);assert.equal(h.form.duty.reported,true);
  assert.equal(h.form.duty.validity,'请填写角色职责');
  h.form.duty.listeners.input({target:h.form.duty});assert.equal(h.form.duty.validity,'');
  await h.save();h.open();assert.equal(h.form.duty.validity,'');
});
test('save failure retains text and releases the submit lock for retry',async()=>{
  const h=fixture();h.form.duty.value='新的职责';
  h.context.api=async()=>{throw Error('保存失败')};await h.save();
  assert.equal(h.form.duty.value,'新的职责');assert.equal(h.form.dataset.saving,undefined);assert.equal(h.$('submit').disabled,false);
  h.context.api=async(path,options)=>h.requests.push(JSON.parse(options.body));await h.save();
  assert.equal(h.requests[0].duty,'新的职责');assert.equal(h.requests[0].version,2);
});
