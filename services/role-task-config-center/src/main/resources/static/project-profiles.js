function projectProfileCard(profile, readOnly = false) {
  const keys = profile.credentialKeys || [];
  const credentials = keys.map(key =>
    `<span class="profile-credential">${esc(key === 'jira' ? 'Jira' : key)}</span>`).join('');
  return `<article class="card role-card project-profile-card">
    <div class="role-card-heading">
      <span class="profile-folder" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round">
          <path d="M3 7V5a2 2 0 0 1 2-2h5l3 3h6a2 2 0 0 1 2 2v2M3 7v11a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-8H3"/>
        </svg>
      </span>
      <h3 title="${esc(profile.name)}">${esc(profile.name)}</h3>
    </div>
    <dl class="task-card-context profile-details">
      <dt>账号凭据</dt>
      <dd class="profile-credentials">${credentials || '<span class="profile-default">未配置</span>'}</dd>
      <dt>工程目录</dt>
      <dd>${profile.workingDirectory ? esc(profile.workingDirectory) : '<span class="profile-default">执行机备用工作目录</span>'}</dd>
    </dl>
    ${readOnly ? `<section class="profile-json">
      <h4>自定义资料（JSON）</h4>
      <pre tabindex="0" aria-label="自定义资料 JSON"></pre>
      ${profile.hasToken ? '<small>此处包含完整 Jira Token，请勿分享截图。</small>' : ''}
    </section>` : ''}
    <div class="role-card-footer">
      <span class="meta">版本 ${esc(profile.version)}</span>
      ${readOnly?'<button type="button" data-dialog-close>关闭</button>':`<div class="actions"><button type="button" data-edit-profile="${esc(profile.id)}">编辑资料</button></div>`}
    </div>
  </article>`;
}

async function viewProjectProfile(id) {
  const dialog = document.createElement('dialog');
  dialog.setAttribute('aria-label','挂载资料（当前版本）');
  const heading = '<h2>挂载资料（当前版本）</h2>';
  dialog.innerHTML = heading+'<p role="status">正在读取挂载资料…</p><button type="button" data-dialog-close>关闭</button>';
  document.body.append(dialog);
  dialog.onclose = () => {
    const preview = dialog.querySelector('pre');
    if (preview) preview.textContent = '';
    dialog.remove();
  };
  dialog.showModal();
  try {
    const profile = await api('/api/project-profiles/'+encodeURIComponent(id));
    if (!dialog.open) return;
    const token = profile.hasToken ? await readProfileToken(profile) : '';
    if (!dialog.open) return;
    const json = profileEditorJson(profile, token);
    dialog.innerHTML = heading+projectProfileCard(profile, true);
    dialog.querySelector('pre').textContent = json || '{}';
  } catch (error) {
    if (dialog.open) dialog.querySelector('p').textContent = '无法读取挂载资料。'+error.message;
  }
}

async function renderProjectProfiles() {
  const group = concreteGroup();
  const content = $('#content');
  content.className = 'content role-grid project-profile-grid';
  if (!group) {
    content.innerHTML = '<div class="empty">请选择分组查看项目资料。</div>';
    return;
  }
  content.innerHTML = '<div class="empty">正在读取项目资料…</div>';
  let profiles;
  try {
    ({profiles} = await api('/api/project-profiles?groupId='+encodeURIComponent(group)));
  } catch (error) {
    if (state.page==='project-profiles' && group===concreteGroup()) {
      content.innerHTML = `<div class="empty">读取项目资料失败，请刷新重试。${esc(error.message)}</div>`;
    }
    return;
  }
  if (state.page!=='project-profiles' || group!==concreteGroup()) return;
  content.innerHTML = profiles.map(profile => projectProfileCard(profile)).join('') || '<div class="empty">本组还没有项目资料。</div>';
  content.querySelectorAll('[data-edit-profile]').forEach(button => {
    button.onclick = () => openProfileEditor(button, profiles.find(p=>p.id===button.dataset.editProfile));
  });
}

async function openProfileEditor(button, profile) {
  if (button.disabled) return;
  if (!profile.hasToken) return editProjectProfile(profile);
  button.disabled = true;
  button.textContent = '正在读取…';
  const current = () => button.isConnected && state.page==='project-profiles' && concreteGroup()===profile.groupId;
  try {
    const token = await readProfileToken(profile);
    if (current()) editProjectProfile(profile, token);
  } catch (error) {
    if (current()) toast(error.message);
  } finally {
    button.disabled = false;
    button.textContent = '编辑资料';
  }
}

async function readProfileToken(profile) {
  const {token} = await api('/api/project-profiles/'+encodeURIComponent(profile.id)+'/edit-token', {
    method:'POST', cache:'no-store', body:JSON.stringify({groupId:profile.groupId, version:profile.version})
  });
  if (typeof token !== 'string' || !token) throw new Error('读取 Jira Token 失败，请刷新后重试。');
  return token;
}

function profileEditorJson(profile, token) {
  const data = {...profile?.fields};
  const keys = profile?.credentialKeys || [];
  if (keys.length) {
    data.credentials = Object.fromEntries(keys.map(key => [key, null]));
    if (keys.includes('jira')) {
      data.credentials.jira = {username:profile.username, token};
    }
  }
  return Object.keys(data).length ? JSON.stringify(data, null, 2) : '';
}

function parseProfileJson(text) {
  let data;
  try {
    data = JSON.parse(text.trim() || '{}');
  } catch {
    throw new Error('自定义资料 JSON 格式有误，请检查引号、逗号和括号。');
  }
  if (!data || Array.isArray(data) || typeof data !== 'object') {
    throw new Error('自定义资料必须是 JSON 对象。');
  }
  // 分开提交，让尚未升级的网关拒绝请求，避免凭据被当作步骤可见资料保存。
  const {credentials = {}, ...fields} = data;
  if (!credentials || Array.isArray(credentials) || typeof credentials !== 'object') {
    throw new Error('credentials 必须是 JSON 对象。');
  }
  return {fields, credentials};
}

function editProjectProfile(profile, token = '') {
  const group = profile?.groupId || concreteGroup();
  if (!group) return chooseGroup(()=>editProjectProfile());
  const dialog = document.createElement('dialog');
  dialog.innerHTML = `<form><h2>${profile?'编辑':'新增'}项目资料</h2>
    <label>资料名称<input name="name" required maxlength="100" value="${esc(profile?.name || '')}"></label>
    <label>执行机工作目录（选填）<input name="workingDirectory" placeholder="留空使用执行机备用工作目录" value="${esc(profile?.workingDirectory || '')}"></label>
    <label>自定义资料（JSON 对象，选填）<textarea name="fields" rows="11" spellcheck="false" autocomplete="off" autocapitalize="off"
      placeholder='{
  "项目编码": "GAME",
  "credentials": {
    "jira": {
      "username": "登录账号",
      "token": "填写 Token"
    }
  }
}'></textarea></label>
    <p role="alert"></p><footer><button type="button">取消</button><button class="primary" type="submit">保存</button></footer></form>`;
  document.body.append(dialog);
  const form = dialog.querySelector('form');
  form.elements.fields.value = profileEditorJson(profile, token);
  form.querySelector('[type=button]').onclick=()=>dialog.close();
  dialog.onclose=()=>{form.elements.fields.value='';dialog.remove();};
  form.onsubmit=async event=>{
    event.preventDefault();
    const button=form.querySelector('[type=submit]');
    if(button.disabled)return;
    button.disabled=true;
    form.querySelector('[role=alert]').textContent='';
    try {
      const {fields, credentials} = parseProfileJson(form.elements.fields.value);
      const removed = (profile?.credentialKeys || []).filter(key => !Object.hasOwn(credentials, key));
      if (profile?.hasToken && credentials.jira && [undefined,''].includes(credentials.jira.token)) {
        removed.push('Jira Token');
      }
      if (removed.length && !confirm('保存后将移除以下凭据，确定继续吗？\n'+removed.join('、'))) return;
      const body={name:form.elements.name.value, workingDirectory:form.elements.workingDirectory.value,
        fields, credentials, groupId:group, version:profile?.version};
      await api('/api/project-profiles'+(profile?'/'+profile.id:''),{method:profile?'PUT':'POST',body:JSON.stringify(body)});
      dialog.close();
      await renderProjectProfiles();
    } catch (error) { form.querySelector('[role=alert]').textContent=error.message; }
    finally { button.disabled=false; }
  };
  dialog.showModal();
}

async function loadProfileChoices(select, draft) {
  if (!select || !draft?.groupId) return;
  try {
    const {profiles}=await api('/api/project-profiles?groupId='+encodeURIComponent(draft.groupId));
    if (!select.isConnected || draft!==state.sop.draft) return;
    const missing=draft.projectProfileId&&!profiles.some(p=>p.id===draft.projectProfileId);
    select.innerHTML='<option value="">未挂载资料</option>'+(missing?`<option disabled value="${esc(draft.projectProfileId)}">原资料不可用，请重新选择</option>`:'')+profiles.map(p=>`<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
    select.value=draft.projectProfileId||'';
  } catch (error) { if(select.isConnected) toast(error.message); }
}
