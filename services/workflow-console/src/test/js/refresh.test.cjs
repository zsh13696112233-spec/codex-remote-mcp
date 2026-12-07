const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function app() {
  const elements = new Map();
  const element = () => ({value: '', children: [], style: {}, dataset: {},
    append(...children) { children.forEach(child => child.parentNode = this); this.children.push(...children); },
    replaceChildren(...children) { this.children = []; this.append(...children); },
    get lastElementChild() { return this.children.at(-1); },
    remove() { this.parentNode.children = this.parentNode.children.filter(child => child !== this); }});
  const timers = new Map();
  let nextTimer = 0;
  const context = vm.createContext({URLSearchParams, location: {search: '?workflowId=test'},
    document: {querySelector(selector) {
      if (!elements.has(selector)) elements.set(selector, element());
      return elements.get(selector);
    }, querySelectorAll: () => [], createElement: element},
    setTimeout(fn) { const id = ++nextTimer; timers.set(id, fn); return id; },
    clearTimeout(id) { timers.delete(id); }, setInterval() { return 100; }, clearInterval() {}});
  const source = fs.readFileSync(path.join(__dirname, '../../main/resources/static/app.js'), 'utf8');
  vm.runInContext(source.slice(0, source.indexOf('\n$("#lookupForm").onsubmit')), context);
  vm.runInContext('toast = () => {};', context);
  return {context, elements, timers, run: code => vm.runInContext(code, context)};
}

test('404 clears loading UI and stops all automatic refresh attempts until explicit reload', async () => {
  const {context, elements, timers, run} = app();
  let requests = 0;
  context.fetch = async () => { requests++; return {ok: false, status: 404, text: async () => '{"error":"internal error"}'}; };
  await run('refresh()');
  assert.equal(requests, 1);
  assert.equal(timers.size, 0);
  assert.equal(elements.get('#name').textContent, '任务信息无法加载');
  assert.equal(elements.get('#steps').children.length, 1);
  assert.match(elements.get('#refreshReason').textContent, /找不到该任务.*已停止自动查询/);
  assert.equal(elements.get('.live-badge').hidden, true);
  assert.equal(elements.get('#chatInput').disabled, true);
  await run('refresh()'); // visibility/focus callbacks also use refresh
  await run('setExecutionDetails(true)');
  assert.equal(requests, 1);
  context.fetch = async () => {
    requests++;
    return {ok: true, text: async () => JSON.stringify({status: 'running', nodes: [], revision: '1'})};
  };
  await run('events = async () => {}; start();');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests, 2);
  assert.equal(elements.get('#refreshNotice').hidden, true);
  assert.equal(elements.get('.live-badge').hidden, false);
  assert.equal(elements.get('#chatInput').disabled, false);
  assert.equal(timers.size, 1);
});

test('transient failures keep automatic retry and recover without erasing loaded records', async () => {
  const {context, elements, timers, run} = app();
  run('state.snapshot = {name:"已有任务", status:"running", nodes:[]}; state.messages = [];');
  const steps = elements.get('#steps');
  for (const status of [502, 408, 429]) {
    context.fetch = async () => ({ok: false, status, text: async () => '{}'});
    await run('refresh()');
    assert.equal(run('state.refreshRetrying'), true);
    assert.equal(run('state.snapshot.name'), '已有任务');
    assert.equal(elements.get('#steps'), steps);
    assert.equal(timers.size, 1);
  }
  context.fetch = async () => { throw new TypeError('network unavailable'); };
  await run('refresh()');
  assert.equal(run('state.refreshRetrying'), true);
  assert.equal(timers.size, 1);
});

test('步骤 IP 随进行中步骤显示，步骤结束后移除', () => {
  const {elements, run} = app();
  run("placeRow = (parent, row, index) => parent.children[index] = row; state.snapshot = {status:'running'}");
  const step = {id:'a', status:'running', agentId:'worker', executorIp:'2001:db8::4', resultRevision:1};
  const labels = () => {
    const details = elements.get('#steps').children[0].children[1].children[1];
    return details.children.map(item => item.children.map(el => el.textContent).join(' ')).join('|');
  };
  run(`renderSteps([${JSON.stringify(step)}])`);
  assert.match(labels(), /执行机 worker\|执行机 IP 2001:db8::4/);
  step.status='completed';
  run(`renderSteps([${JSON.stringify(step)}])`);
  assert.doesNotMatch(labels(), /执行机 IP|2001:db8/);
});

test('Codex failure is visible for supervisor and step failures without overriding business reasons', () => {
  const {elements, run} = app();
  run('renderDuration = renderSteps = renderAdvanceCountdown = renderComposer = () => {};');
  run('render({status: "failed", error: "Codex 上游模型服务过载", nodes: [{status:"skipped"}]})');
  assert.equal(elements.get('#current').textContent, 'Codex 上游模型服务过载');
  run('render({status: "failed", nodes: [{status:"failed", error:"Codex 上游模型服务过载"}]})');
  assert.equal(elements.get('#current').textContent, 'Codex 上游模型服务过载');
  run('render({status: "failed", termination:{outcome:"blocked"}, response:"缺少业务数据", nodes:[]})');
  assert.equal(elements.get('#current').textContent, '缺少业务数据');
});

test('Codex lifecycle failures show the same message on event replay', () => {
  const {run} = app();
  run('renderMessages = () => {};');
  for (const type of ['node.failed', 'workflow.failed']) {
    run(`consume({type:${JSON.stringify(type)},sequence:${type === 'node.failed' ? 1 : 2},payload:{error:"Codex 上游模型服务过载"}})`);
  }
  assert.equal(run('state.messages.length'), 2);
  assert.equal(run('state.messages.every(message => message.text.includes("Codex 上游模型服务过载"))'), true);
});
