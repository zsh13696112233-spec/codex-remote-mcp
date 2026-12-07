let scheduleRows=[];
function scheduleTimeLabel(rule){
  if(rule.mode==="window"){
    const nextDay=rule.windowEnd<rule.windowStart?"次日 ":"";
    return `每天 ${esc(rule.windowStart)} 至 ${nextDay}${esc(rule.windowEnd)} 持续运行`;
  }
  return rule.mode==="daily"?`每天 ${esc(rule.dailyTime)}`:`每隔 ${Number(rule.intervalMinutes)} 分钟`;
}
async function renderSchedules(reload,current){
  $(".toolbar").classList.remove("hidden");
  $("#content").className="content schedule-content";
  $("#content").innerHTML='<div class="empty">正在加载定时任务…</div>';
  try {
    const groupsReady=(reload?loadGroups("/api/groups/schedule-counts",current):Promise.resolve())
      .then(()=>{if(current())renderGroupFilter()});
    const readRows=()=>current()?api("/api/task-schedules?groupId="+encodeURIComponent(groupState.selected)):[];
    // 指定组可能已删除，先按最新目录校正 URL；全部分组可立即读取。
    const [rows]=await Promise.all([groupState.selected?groupsReady.then(readRows):readRows(),groupsReady]);
    if(!current())return;
    scheduleRows=rows;
    const beijing=v=>v?new Date(v).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false}):"—";
    $("#content").innerHTML=rows.length?rows.map(x=>`<article class="card"><div><h3>${esc(x.name)} ${status(x)} ${groupMark(x)}</h3><p>SOP：${esc(x.sopName)} · 任务定义：${esc(x.taskName)}</p><span class="meta">${scheduleTimeLabel(x)} · ${x.mode==="window"?"下次检查":"下次执行"}（北京时间）：${beijing(x.nextScheduleAt)}${x.available?"":" · 关联任务待归组、已停用或删除"}</span><p class="meta">${x.windowPaused?"本时段已暂停，下个时段自动恢复。":x.waitingResources?"等待空闲监督机和执行机，已合并为一次待调度请求。":""}</p></div><div class="actions"><button data-schedule-edit="${esc(x.id)}">编辑</button><button data-schedule-toggle="${esc(x.id)}" ${!x.enabled&&!x.available?"disabled":""}>${x.enabled?"停用":"启用"}</button><button data-schedule-delete="${esc(x.id)}">删除</button></div></article>`).join(""):'<div class="empty">暂无定时任务，点击右上角“新建定时任务”。</div>';
  } catch(e){if(current())$("#content").innerHTML=`<div class="empty">加载失败：${esc(e.message)}，请点击刷新重试。</div>`;}
}
async function openSchedule(x={}){
  const [sops,tasks]=await Promise.all([api("/api/sops"),api("/api/task-definitions")]);
  let dialog=$("#scheduleDialog");
  if(!dialog){dialog=document.createElement("dialog");dialog.id="scheduleDialog";document.body.append(dialog);}
  dialog.innerHTML=`<form id="scheduleForm"><button type="button" class="dialog-close" data-dialog-close aria-label="关闭弹窗" title="关闭">×</button><h2>${x.id?"编辑":"新建"}定时任务</h2><label>定时名称<input name="name" maxlength="160" required></label><label>选择 SOP<select name="sopId" required></select></label><label>选择任务定义<select name="taskDefinitionId" required></select></label><small data-schedule-hint>任务目标与钉钉通知沿用所选任务定义的配置。</small><label>时间规则<select name="mode"><option value="daily">每天定时</option><option value="interval">每隔指定分钟</option><option value="window">每日时段内持续运行</option></select></label><label data-daily>每天执行时间（北京时间）<input name="dailyTime" type="time" step="60"></label><label data-interval>间隔分钟数<input name="intervalMinutes" type="number" min="1" max="1440" step="1" value="40"></label><label data-window-start>开始时间（北京时间）<input name="windowStart" type="time" step="60"></label><label data-window-end>结束时间（北京时间）<input name="windowEnd" type="time" step="60"></label><small data-window-hint>结束早于开始表示跨午夜。普通任务成功后继续，失败或取消后本时段暂停；Jira 按可用机器派单，到点停止创建新运行。</small><label class="check"><input name="enabled" type="checkbox" checked>启用</label><p data-schedule-error role="alert"></p><footer><button type="button" data-dialog-close>取消</button><button class="primary" type="submit">保存</button></footer></form>`;
  const f=dialog.querySelector("form");
  f.elements.name.value=x.name||"";
  f.sopId.innerHTML='<option value="">请选择 SOP</option>'+sops.filter(s=>s.enabled||s.id===x.sopId).map(s=>`<option value="${esc(s.id)}">${esc(s.name)}</option>`).join("");
  f.sopId.value=x.sopId||"";
  const updateTasks=()=>{
    const eligible=tasks.filter(t=>t.sopId===f.sopId.value&&(t.enabled||t.id===x.taskDefinitionId));
    f.taskDefinitionId.innerHTML='<option value="">请选择任务定义</option>'+eligible.map(t=>`<option value="${esc(t.id)}">${esc(t.name)}</option>`).join("");
    f.querySelector("[data-schedule-hint]").textContent=f.sopId.value&&!eligible.length?"该 SOP 下没有可用任务定义，请先在任务定义中创建或启用。":"任务目标与钉钉通知沿用所选任务定义的配置。";
  };
  f.sopId.onchange=updateTasks;updateTasks();f.taskDefinitionId.value=x.taskDefinitionId||"";
  // 已保存规则固定关联任务；更换任务需删除后重新创建。
  if(x.id){f.sopId.disabled=true;f.taskDefinitionId.disabled=true;}
  f.mode.value=x.mode||"daily";f.dailyTime.value=x.dailyTime||"";f.intervalMinutes.value=x.intervalMinutes||40;f.enabled.checked=x.enabled!==false;
  f.windowStart.value=x.windowStart||"";f.windowEnd.value=x.windowEnd||"";
  const updateMode=()=>{
    for(const [field,selector,mode] of [[f.dailyTime,"[data-daily]","daily"],[f.intervalMinutes,"[data-interval]","interval"],[f.windowStart,"[data-window-start]","window"],[f.windowEnd,"[data-window-end]","window"]]){
      const active=f.mode.value===mode;
      f.querySelector(selector).classList.toggle("hidden",!active);
      field.disabled=!active;field.required=active;
    }
    f.querySelector("[data-window-hint]").classList.toggle("hidden",f.mode.value!=="window");
  };
  f.mode.onchange=updateMode;updateMode();
  f.onsubmit=async e=>{e.preventDefault();const button=f.querySelector('[type="submit"]');if(button.disabled)return;button.disabled=true;
    try{await api(x.id?`/api/task-schedules/${encodeURIComponent(x.id)}`:"/api/task-schedules",{method:x.id?"PUT":"POST",body:JSON.stringify({groupId:f.elements.groupId.value,name:f.elements.name.value,sopId:f.sopId.value,taskDefinitionId:f.taskDefinitionId.value,mode:f.mode.value,dailyTime:f.mode.value==="daily"?f.dailyTime.value:null,intervalMinutes:f.mode.value==="interval"?Number(f.intervalMinutes.value):null,windowStart:f.mode.value==="window"?f.windowStart.value:null,windowEnd:f.mode.value==="window"?f.windowEnd.value:null,enabled:f.enabled.checked})});dialog.close();toast("定时任务已保存");await render();}
    catch(error){f.querySelector("[data-schedule-error]").textContent=error.message;}
    finally{button.disabled=false;}
  };bindGroupForm(f,x,id=>{const old=f.sopId.value;f.sopId.innerHTML='<option value="">请选择同组 SOP</option>'+sops.filter(s=>s.groupId===id&&(s.enabled||s.id===x.sopId)).map(s=>`<option value="${esc(s.id)}">${esc(s.name)}</option>`).join("");f.sopId.value=old;updateTasks();f.taskDefinitionId.value=x.taskDefinitionId||"";if(x.id){f.elements.groupId.disabled=true;f.sopId.disabled=true;f.taskDefinitionId.disabled=true;}});dialog.showModal();
}
document.addEventListener("click",async e=>{
  const b=e.target.closest("[data-schedule-edit],[data-schedule-toggle],[data-schedule-delete]");if(!b||b.disabled)return;
  const id=b.dataset.scheduleEdit||b.dataset.scheduleToggle||b.dataset.scheduleDelete,x=scheduleRows.find(row=>row.id===id);if(!x)return;
  b.disabled=true;
  try{if(b.dataset.scheduleEdit)await openSchedule(x);
    else if(b.dataset.scheduleDelete){if(!confirm(`删除定时任务“${x.name}”？已启动的运行不受影响。`))return;await api(`/api/task-schedules/${encodeURIComponent(id)}`,{method:"DELETE"});await render();}
    else{await api(`/api/task-schedules/${encodeURIComponent(id)}`,{method:"PUT",body:JSON.stringify({groupId:x.groupId,name:x.name,sopId:x.sopId,taskDefinitionId:x.taskDefinitionId,mode:x.mode,dailyTime:x.dailyTime,intervalMinutes:x.intervalMinutes,windowStart:x.windowStart,windowEnd:x.windowEnd,enabled:!x.enabled})});await render();}
  }catch(error){toast(error.message);}finally{b.disabled=false;}
});
