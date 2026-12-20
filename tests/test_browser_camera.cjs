const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function fixture() {
  const events = {};
  const calls = [];
  const timers = [];
  let stopped = 0;
  const canvases = [];
  const context = vm.createContext({
    document: { addEventListener: (name, fn) => { events[name] = fn; }, createElement: () => {
      const canvas = { getContext: () => ({ drawImage() {} }), toBlob: fn => fn({ size: 123 }) };
      canvases.push(canvas); return canvas;
    } },
    window: { addEventListener: (name, fn) => { events[name] = fn; } },
    navigator: {}, AbortController, performance: { now: () => 1000 },
    setTimeout: (fn, delay) => { timers.push({ fn, delay }); return timers.length; },
    clearTimeout() {}, clearInterval() {},
    apiFetch: async (url, options) => { calls.push({ url, options }); return { status: 202 }; },
    analysisJobs: new Map(), _srcKey: (session, cam) => `${session}/${cam}`,
    analysisJobNeedsStop: () => false, showToast() {}, renderAnalysisJobs() {},
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../dashboard/browser-camera.js"), "utf8"), context);
  context.camera = { sessionId: "round", camId: 1, captureId: "opaque", sequence: 0, period: 200,
    lastAccepted: 1000, video: { videoWidth: 1920, videoHeight: 1080, readyState: 2, currentTime: 1 },
    stream: { getTracks: () => [{ stop: () => stopped++ }] }, abort: new AbortController() };
  vm.runInContext("browserCamera = camera", context);
  return { context, events, calls, timers, canvases, stopped: () => stopped, run: code => vm.runInContext(code, context) };
}

test("sends one bounded JPEG with the capture token and increasing sequence", async () => {
  const f = fixture();
  await f.run("sendBrowserFrame(camera)");
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].url, "/api/sources/round/1/frames");
  assert.equal(f.calls[0].options.headers["X-ClassMood-Capture"], "opaque");
  assert.equal(f.calls[0].options.headers["X-ClassMood-Frame-Sequence"], "1");
  assert.equal(f.calls[0].options.headers["Content-Type"], "image/jpeg");
  assert.equal(f.timers[0].delay, 200);
  assert.equal(f.canvases[0].width, 1280);
  assert.equal(f.canvases[0].height, 720);
});

test("auth lock and pagehide stop tracks and invalidate the controller", () => {
  for (const event of ["classmood:locked", "pagehide"]) {
    const f = fixture();
    f.events[event]();
    assert.equal(f.stopped(), 1);
    assert.equal(f.run("browserCamera"), null);
    assert.equal(f.context.camera.abort.signal.aborted, true);
  }
});

test("does not send another frame while the first request is pending", async () => {
  const f = fixture();
  let release;
  f.context.apiFetch = () => new Promise(resolve => { release = resolve; });
  const pending = f.run("sendBrowserFrame(camera)");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.timers.length, 0);
  release({ status: 202 });
  await pending;
  assert.equal(f.timers.length, 1);
});

test("a frozen video is not resent or credited as accepted", async () => {
  const f = fixture();
  await f.run("sendBrowserFrame(camera)");
  f.context.camera.lastAccepted = 500;
  await f.run("sendBrowserFrame(camera)");
  assert.equal(f.calls.length, 1);
  assert.equal(f.context.camera.lastAccepted, 500);
  f.context.camera.video.currentTime = 1.25;
  await f.run("sendBrowserFrame(camera)");
  assert.equal(f.calls.length, 2);
});

test("429 backs off without crediting a frame or stopping the server job", async () => {
  const f = fixture();
  f.context.apiFetch = async () => ({ status: 429 });
  f.context.camera.lastAccepted = 500;
  await f.run("sendBrowserFrame(camera)");
  assert.equal(f.context.camera.lastAccepted, 500);
  assert.equal(f.timers[0].delay, 1000);
  assert.equal(f.stopped(), 0);
});

test("late frame failure after lock cannot stop another account's job", async () => {
  const f = fixture();
  let release;
  let stops = 0;
  f.context.stopAnalysisJob = () => { stops++; };
  f.context.apiFetch = () => new Promise(resolve => { release = resolve; });
  const pending = f.run("sendBrowserFrame(camera)");
  await new Promise(resolve => setImmediate(resolve));
  f.events["classmood:locked"]();
  release({ status: 403 });
  await pending;
  assert.equal(stops, 0);
  assert.equal(f.stopped(), 1);
});

test("a permission result arriving after lock closes its tracks without starting a source", async () => {
  const f = fixture();
  let grant;
  let stopped = 0;
  f.context.navigator.mediaDevices = { getUserMedia: () => new Promise(resolve => { grant = resolve; }) };
  f.context.refreshAnalysisJobs = async () => {};
  f.context.analysisSelection = () => ({ sessionId: "round", camId: 1 });
  f.context.beginSourceOperation = () => ({});
  f.context.endSourceOperation = () => {};
  f.context.sourceOperationIsCurrent = () => true;
  f.context.document.getElementById = () => ({ value: "browser:default" });
  vm.runInContext("browserCameraEnabled=true;currentLab='round';currentCamera=1;sessionCompleted=false;analysisJobsUnavailable=false", f.context);
  const pending = f.run("startBrowserCamera()");
  await new Promise(resolve => setImmediate(resolve));
  f.events["classmood:locked"]();
  grant({ getTracks: () => [{ stop: () => stopped++ }] });
  await pending;
  assert.equal(stopped, 1);
  assert.equal(f.calls.length, 0);
});

async function startingFixture() {
  const f = fixture();
  let ended;
  let stopped = 0;
  let reply;
  const track = { readyState: "live", stop() { stopped++; }, addEventListener(name, fn) { if (name === "ended") ended = fn; } };
  const stream = { getTracks: () => [track], getVideoTracks: () => [track] };
  f.context.navigator.mediaDevices = { getUserMedia: async () => stream };
  f.context.document.createElement = () => ({ readyState: 2, videoWidth: 640, videoHeight: 480, play: async () => {} });
  f.context.document.getElementById = () => ({ value: "browser:default" });
  f.context.refreshAnalysisJobs = async () => {};
  f.context.analysisSelection = () => ({ sessionId: "round", camId: 1 });
  f.context.beginSourceOperation = () => ({});
  f.context.endSourceOperation = () => {};
  f.context.sourceOperationIsCurrent = () => true;
  f.context.apiFetch = () => new Promise(resolve => { reply = resolve; });
  f.context.readResponsePayload = async response => response.data;
  vm.runInContext("browserCameraEnabled=true;currentLab='round';currentCamera=1;sessionCompleted=false;analysisJobsUnavailable=false", f.context);
  const pending = f.run("startBrowserCamera()");
  await new Promise(resolve => setImmediate(resolve));
  return { ...f, pending, track, end: () => { track.readyState = "ended"; ended(); }, reply: response => reply(response), stopped: () => stopped };
}

test("track ending before start response closes it and never registers a job", async () => {
  const f = await startingFixture();
  let registered = 0;
  f.context.registerAnalysisJob = () => { registered++; };
  f.end();
  f.reply({ ok: true, data: { ok: true, capture_id: "old", capture_transport: "browser" } });
  await f.pending;
  assert.equal(f.stopped(), 1);
  assert.equal(registered, 0);
  assert.equal(f.run("browserCamera"), null);
});

test("failed source POST releases all camera tracks", async () => {
  const f = await startingFixture();
  f.reply({ ok: false, data: { error: "failed" } });
  await f.pending;
  assert.equal(f.stopped(), 1);
  assert.equal(f.run("browserCamera"), null);
});
