const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

function setup() {
  const listeners = {}, elements = {};
  function element(id) {
    return elements[id] ||= { disabled: false, textContent: '', isConnected: true, handlers: {},
      addEventListener(type, fn) { this.handlers[type] = fn; },
      focus() { this.focused = true; }, classList: { add() {}, toggle() {} },
      close() { if (!this.open) return; this.open = false; this.handlers.close?.(); },
      showModal() { this.open = true; }, replaceChildren() {} };
  }
  const context = vm.createContext({ console, document: {
    addEventListener(type, fn) { listeners[type] = fn; }, getElementById: element,
    querySelectorAll() { return []; },
  }, window: { addEventListener() {}, scrollTo() {}, location: { hash: '#history' }, history: { replaceState() {} } } });
  vm.runInContext(`let analysisJobsEpoch=1, analysisJobs=new Map(), activeSources=new Set(), currentLab='', currentSessionName='', currentRoomName='', currentCourseName='', currentRecordingStart='', currentSourceType=null, sessionCompleted=false, latestExportData=null;
    function analysisJobNeedsStop(job){return job.status==='running'} function suspendAnalysisView(){} function renderAnalysisJobs(){} function setTextIfPresent(id,text){document.getElementById(id).textContent=text} function closeNewSessionForm(){} `, context);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../dashboard/session-history.js'), 'utf8'), context);
  vm.runInContext('renderSessionHistory=()=>{}; appReady=true', context);
  listeners.DOMContentLoaded();
  return { context, elements, listeners, run: code => vm.runInContext(code, context) };
}

test('confirmation defaults to keep, cancellation and busy state prevent requests', async () => {
  const { context, elements: e, run } = setup();
  let resolve, calls = 0;
  context.apiFetch = () => { calls++; return new Promise(r => { resolve = r; }); };
  context.opener = { isConnected: true, focus() { this.focused = true; } };
  run("openSessionDelete({id:'one',name:'Round',can_delete:true}, opener)");
  assert.equal(e.sessionDeleteKeep.focused, true);
  e.sessionDeleteKeep.handlers.click();
  assert.equal(context.opener.focused, true);
  assert.equal(calls, 0);
  run("openSessionDelete({id:'one',can_delete:true}, opener)");
  const pending = e.sessionDeleteConfirm.handlers.click();
  e.sessionDeleteConfirm.handlers.click();
  let prevented = false;
  e.sessionDeleteDialog.handlers.cancel({ preventDefault() { prevented = true; } });
  e.sessionDeleteKeep.handlers.click();
  assert.equal(prevented, true);
  assert.equal(e.sessionDeleteDialog.open, true);
  assert.equal(calls, 1);
  resolve({ ok: false, status: 500 });
  await pending;
  assert.match(e.sessionDeleteError.textContent, /ลบข้อมูลยังไม่ครบ/);
  assert.equal(e.sessionDeleteConfirm.disabled, false);
});

test('success invalidates history, removes all matching jobs and focuses the history title', async () => {
  const { context, elements, run } = setup();
  context.apiFetch = async (url, options) => { assert.equal(url, '/api/sessions/a%2Fb'); assert.equal(options.method, 'DELETE'); return { ok: true }; };
  context.opener = { isConnected: true, focus() {} };
  run(`sessionHistoryState.sessions=[{id:'a/b'},{id:'other'}]; currentLab='a/b'; reportSessionId='other'; latestExportData={lab_id:'other'};
    analysisJobs.set('a',{sessionId:'a/b',status:'completed'}); analysisJobs.set('stale',{sessionId:'a/b',status:'running'}); analysisJobs.set('b',{sessionId:'other',status:'running'}); activeSources.add('a'); activeSources.add('stale'); activeSources.add('b'); openSessionDelete({id:'a/b',can_delete:true},opener)`);
  const before = run('historyRequestVersion');
  await run('confirmSessionDelete()');
  assert.equal(run('historyRequestVersion'), before + 1);
  assert.equal(run('sessionHistoryState.sessions.length'), 1);
  assert.equal(run('currentLab'), '');
  assert.equal(run('analysisJobs.has("a")'), false);
  assert.equal(run('analysisJobs.has("stale")'), false);
  assert.equal(run('activeSources.has("stale")'), false);
  assert.equal(run('analysisJobs.has("b")'), true);
  assert.equal(run('activeSources.has("b")'), true);
  assert.equal(run('latestExportData.lab_id'), 'other');
  assert.equal(run('deletedAnalysisSessions.has("a/b")'), true);
  assert.equal(elements.historyTitle.focused, true);
});

test('account lock clears deleted session IDs', () => {
  const { listeners, run } = setup();
  run(`deletedAnalysisSessions.add('one'); clearAnalysisJobs=()=>{}; showSessionHistory=()=>{}`);
  listeners['classmood:locked']();
  assert.equal(run('deletedAnalysisSessions.size'), 0);
});

test('stale delete response cannot modify another account', async () => {
  const { context, run } = setup();
  let resolve;
  context.apiFetch = () => new Promise(r => { resolve = r; });
  context.opener = { isConnected: true, focus() {} };
  run("sessionHistoryState.sessions=[{id:'one'}]; openSessionDelete({id:'one',can_delete:true},opener)");
  const pending = run('confirmSessionDelete()');
  run("analysisJobsEpoch++; appReady=false; sessionDeleteRequest=null; appReady=true; sessionHistoryState.sessions=[{id:'one',name:'new account'}]");
  resolve({ ok: true });
  await pending;
  assert.equal(run('sessionHistoryState.sessions[0].name'), 'new account');
});

test('an older history response cannot resurrect a deleted row', async () => {
  const { context, run } = setup();
  let resolveHistory;
  context.apiFetch = (url) => url === '/api/sessions'
    ? new Promise(resolve => { resolveHistory = resolve; })
    : Promise.resolve({ ok: true });
  context.opener = { isConnected: true, focus() {} };
  run("sessionHistoryState.sessions=[{id:'one'}]; openSessionDelete({id:'one',can_delete:true},opener)");
  const history = run('loadSessionHistory()');
  await run('confirmSessionDelete()');
  resolveHistory({ ok: true, json: async () => ({ sessions: [{ id: 'one' }] }) });
  await history;
  assert.equal(run('sessionHistoryState.sessions.length'), 0);
});

test('blocked actions are rejected and errors remain retryable', async () => {
  const { context, elements: e, run } = setup();
  context.opener = { isConnected: true, focus() {} };
  run("openSessionDelete({id:'one',can_delete:false,delete_block_reason:'cloud_archive'},opener)");
  assert.equal(e.sessionDeleteDialog.open, undefined);
  assert.match(run("deleteBlockReason({can_delete:false,delete_block_reason:'cloud_archive'})"), /คลาวด์/);
  assert.match(run("deleteBlockReason({can_delete:false,delete_block_reason:'running'})"), /วิเคราะห์/);
  run("openSessionDelete({id:'old-server'},opener)");
  assert.equal(e.sessionDeleteDialog.open, undefined);
  assert.match(run("deleteBlockReason({id:'old-server'})"), /รีโหลดเซิร์ฟเวอร์/);
  let calls = 0;
  context.apiFetch = async () => (++calls === 1 ? { ok: false, status: 409 } : { ok: true });
  run("sessionHistoryState.sessions=[{id:'one',deletion_pending:true}]; openSessionDelete({id:'one',can_delete:true},opener)");
  await run('confirmSessionDelete()');
  assert.match(e.sessionDeleteError.textContent, /ไม่สามารถลบ/);
  assert.equal(e.sessionDeleteDialog.open, true);
  await run('confirmSessionDelete()');
  assert.equal(calls, 2);
  assert.equal(run('sessionHistoryState.sessions.length'), 0);
});
