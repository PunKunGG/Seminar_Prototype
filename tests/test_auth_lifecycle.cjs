const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const dashboard = path.join(__dirname, "..", "dashboard");
const authScript = fs.readFileSync(path.join(dashboard, "auth.js"), "utf8");

test("password visibility is opt-in, does not submit, and resets on login attempts", async () => {
  const html = fs.readFileSync(path.join(dashboard, "index.html"), "utf8");
  const inputTag = html.match(/<input\b[^>]*id="authPassword"[^>]*>/)[0];
  const toggleTag = html.match(/<button\b[^>]*id="authPasswordToggle"[^>]*>/)[0];
  assert.match(inputTag, /type="password"/);
  assert.match(inputTag, /autocomplete="current-password"/);
  assert.match(toggleTag, /type="button"/);
  assert.match(toggleTag, /aria-controls="authPassword"/);
  assert.match(toggleTag, /aria-pressed="false"/);

  let initialize;
  let finishInit;
  const initialized = new Promise(resolve => { finishInit = resolve; });
  const handlers = {};
  const attrs = {};
  const input = { type: "password", value: "test-only-password" };
  const toggle = { hidden: true, setAttribute(name, value) { attrs[name] = value; },
    addEventListener(type, callback) { handlers[type] = callback; },
  };
  const elements = { authPassword: input, authPasswordToggle: toggle,
    authLoginForm: { addEventListener(type, callback) { handlers[type] = callback; } },
  };
  let attempts = 0;
  const client = { auth: {
    onAuthStateChange() {},
    getSession: async () => ({ data: { session: null } }),
    async signInWithPassword({ password }) {
      assert.equal(password, "test-only-password");
      assert.equal(input.type, "password");
      attempts += 1;
      return attempts === 1 ? { error: true } : { data: { session: { access_token: "test" } } };
    },
  } };
  vm.runInNewContext(authScript, { Event, console: { warn() {}, error() {} }, document: {
    getElementById: id => elements[id] ?? null,
    addEventListener(type, callback) { if (type === "DOMContentLoaded") initialize = callback; },
    dispatchEvent(event) { if (event.type === "classmood:locked") finishInit(); },
  }, window: { location: { protocol: "http:", origin: "http://localhost" },
    supabase: { createClient: () => client },
  }, fetch: async url => ({ ok: true, headers: { get: () => "application/json" },
    json: async () => url.endsWith("/api/config")
      ? { auth: { enabled: true, supabase_url: "https://example.invalid", publishable_key: "test" } }
      : { ok: true, user: { id: "test" } },
  }) });
  initialize();
  await initialized;

  assert.equal(toggle.hidden, false);
  assert.equal(input.type, "password");
  handlers.click();
  assert.equal(input.type, "text");
  assert.equal(attrs["aria-pressed"], "true");
  assert.equal(input.value, "test-only-password");
  handlers.click();
  assert.equal(input.type, "password");
  assert.equal(attrs["aria-pressed"], "false");
  assert.equal(attempts, 0);

  handlers.click();
  await handlers.submit({ preventDefault() {} });
  assert.equal(attempts, 1);
  assert.equal(input.type, "password");
  assert.equal(attrs["aria-pressed"], "false");
  assert.equal(input.value, "test-only-password");
  handlers.click();
  await handlers.submit({ preventDefault() {} });
  assert.equal(attempts, 2);
  assert.equal(input.type, "password");
  assert.equal(input.value, "");
});

test("account changes lock stale application data before revealing the new account", async () => {
  const events = [];
  let initialize;
  let authChanged;
  let nextApplication;
  const client = { auth: {
    onAuthStateChange(callback) { authChanged = callback; },
    getSession: async () => ({data: {session: {access_token: "one", user: {id: "one"}}}}),
  }};
  const context = vm.createContext({ console, Event, document: {
    getElementById: () => null,
    addEventListener(type, callback) { if (type === "DOMContentLoaded") initialize = callback; },
    dispatchEvent(event) { events.push(event.type); if (event.type === "classmood:ready") nextApplication?.(); },
  }, window: {location: {protocol: "http:", origin: "http://localhost"},
    supabase: {createClient: () => client}, setTimeout(callback) { callback(); }},
  fetch: async (url, options = {}) => ({ok: true, headers: {get: () => "application/json"},
    json: async () => url.endsWith("/api/config")
      ? {auth: {enabled: true, supabase_url: "https://example.invalid", publishable_key: "test"}}
      : {ok: true, user: {id: options.headers.Authorization.slice(7)}},
  }) });
  vm.runInContext(authScript, context);
  const ready = new Promise(resolve => { nextApplication = resolve; });
  initialize();
  await ready;
  assert.deepEqual(events, ["classmood:locked", "classmood:ready"]);
  events.length = 0;
  const sameAccount = new Promise(resolve => { nextApplication = resolve; });
  authChanged("TOKEN_REFRESHED", {access_token: "one", user: {id: "one"}});
  await sameAccount;
  assert.deepEqual(events, ["classmood:ready"]);
  events.length = 0;
  const otherAccount = new Promise(resolve => { nextApplication = resolve; });
  authChanged("SIGNED_IN", {access_token: "two", user: {id: "two"}});
  await otherAccount;
  assert.deepEqual(events, ["classmood:locked", "classmood:ready"]);
});

function authHarness(local = false) {
  const events = [];
  const requests = [];
  const handlers = new Map();
  const status = {};
  const retry = { hidden: true, focus() {} };
  const submit = {};
  let now = 0;
  let session = { access_token: "current-token", user: { id: "owner" } };
  let changed;
  const revokedTokens = [];
  const activity = { authStatus: status, authSubmitBtn: submit,
    authEmail: { value: "teacher" }, authPassword: { value: "password" },
    authLoginForm: { addEventListener(_type, callback) { handlers.set("login", callback); } },
    authSignOutBtn: { addEventListener(_type, callback) { handlers.set("logout", callback); } },
    authLogoutRetryBtn: { ...retry, addEventListener(_type, callback) { handlers.set("retry", callback); } },
  };
  const reply = (code, payload = {}, auth = null) => ({ status: code, ok: code >= 200 && code < 300,
    headers: { get(name) { return name === "X-ClassMood-Auth" ? auth : "application/json"; } },
    json: async () => payload,
  });
  const app = {
    events, requests, status, retry: activity.authLogoutRetryBtn, submit, reply,
    tick: () => new Promise(resolve => setImmediate(resolve)),
    setTime: value => { now = value; },
    emit: (name, payload) => handlers.get(name)(payload),
    change: (name, next) => { session = next; changed(name, next); },
    revokedTokens,
    respond(path) {
      if (local && path === "/api/config") return reply(200, { auth: { enabled: true, mode: "local" } });
      if (local && (path === "/api/auth/me" || path === "/api/auth/login")) return reply(200, { ok: true, user: { id: "owner", username: "teacher" }, login_id: "login-a" });
      if (path === "/api/config") return reply(200, { auth: { enabled: true,
        supabase_url: "https://example.invalid", publishable_key: "test" } });
      if (path === "/api/auth/session") return reply(200, { ok: true, user: session.user, login_id: "login-a" });
      return reply(200, { ok: true });
    },
  };
  const doc = { hidden: false, getElementById: id => activity[id] || null,
    addEventListener(type, callback) { handlers.set(type, callback); },
    dispatchEvent(event) { events.push(event.type); },
  };
  const browser = { location: { protocol: "http:", origin: "http://localhost" },
    performance: { now: () => now }, setTimeout: callback => callback(),
    supabase: { createClient: () => ({ auth: {
      getSession: async () => ({ data: { session } }),
      onAuthStateChange(callback) { changed = callback; },
      admin: { async signOut(token, scope) { assert.equal(scope, "local"); revokedTokens.push(token); } },
    } }) },
  };
  vm.runInNewContext(authScript, { document: doc, window: browser, console, Event,
    fetch: async (url, options) => {
      const path = new URL(url).pathname;
      requests.push([path, options?.method || "GET", options?.headers?.["X-ClassMood-Login"]]);
      return app.respond(path, options);
    },
  });
  app.fetch = (path, options) => browser.classMoodAuthFetch(`http://localhost${path}`, options);
  app.setHidden = hidden => { doc.hidden = hidden; };
  app.start = async () => { app.emit("DOMContentLoaded"); await app.tick(); };
  return app;
}

test("local session locks on missing cookie and logs in and out without token exchange", async () => {
  const app = authHarness(true);
  await app.start();
  assert.equal(app.events.at(-1), "classmood:ready");
  const normal = app.respond;
  app.respond = (path, options) => path === "/api/sources"
    ? app.reply(401, {}, "AUTH_REQUIRED") : normal(path, options);
  await app.fetch("/api/sources");
  assert.equal(app.events.at(-1), "classmood:locked");
  await app.emit("login", { preventDefault() {} });
  assert.equal(app.events.at(-1), "classmood:ready");
  await app.emit("logout");
  assert.equal(app.events.at(-1), "classmood:locked");
  assert.ok(app.requests.some(([path, method, id]) => path === "/api/auth/logout" && method === "POST" && id === "login-a"));
  assert.ok(app.requests.every(([path]) => path !== "/api/auth/session"));
  assert.deepEqual(app.revokedTokens, []);
});

test("foreground and trusted input touch the lease, but polling and token refresh do not", async () => {
  const app = authHarness();
  const touches = () => app.requests.filter(([path]) => path === "/api/auth/activity");
  await app.start();
  assert.deepEqual(touches(), [["/api/auth/activity", "POST", "login-a"]]);

  app.setTime(59000);
  app.emit("pointerdown", { isTrusted: true });
  app.setTime(60000);
  app.emit("keydown", { isTrusted: false });
  await app.fetch("/api/sources");
  app.change("TOKEN_REFRESHED", { access_token: "new-token", user: { id: "owner" } });
  await app.tick();
  assert.equal(touches().length, 1);
  app.emit("wheel", { isTrusted: true });
  await app.tick();
  assert.equal(touches().length, 2);
  app.setHidden(true);
  app.setTime(140000);
  app.emit("visibilitychange");
  app.emit("pointerdown", { isTrusted: true });
  await app.tick();
  assert.equal(touches().length, 2);
  app.setHidden(false);
  app.emit("visibilitychange");
  await app.tick();
  assert.equal(touches().length, 3);
});

test("a timed-out Flask cookie is exchanged and retried without renewing inactivity", async () => {
  const app = authHarness();
  await app.start();
  let requests = 0;
  const respond = app.respond;
  app.respond = (path, options) => path === "/api/sources" && ++requests === 1
    ? app.reply(401, {}, "AUTH_REQUIRED") : respond(path, options);
  assert.equal((await app.fetch("/api/sources")).status, 200);
  assert.equal(requests, 2);
  assert.equal(app.requests.filter(([path]) => path === "/api/auth/session").length, 2);
  assert.equal(app.requests.filter(([path]) => path === "/api/auth/activity").length, 1);
});

test("idle expiry locks the UI, discards a late exchange, and sends no command to stop jobs", async () => {
  const app = authHarness();
  await app.start();
  let completeExchange;
  app.respond = (path) => path === "/api/auth/session"
    ? new Promise(resolve => { completeExchange = resolve; })
    : app.reply(401, {}, "AUTH_IDLE_EXPIRED");
  app.change("TOKEN_REFRESHED", { access_token: "late-token", user: { id: "owner" } });
  await app.tick();
  assert.equal((await app.fetch("/api/sources")).status, 401);
  assert.match(app.status.textContent, /เซสชันหมดอายุเนื่องจากไม่ได้ใช้งาน/);
  completeExchange(app.reply(200, { ok: true, user: { id: "owner" }, login_id: "login-a" }));
  await app.tick();
  assert.deepEqual(app.events, ["classmood:locked", "classmood:ready", "classmood:locked"]);
  assert.ok(app.requests.every(([, method]) => method !== "DELETE"));
});

test("network failure is not idle expiry, and failed logout can be retried without reviving the UI", async () => {
  const app = authHarness();
  await app.start();
  const normal = app.respond;
  app.respond = path => path === "/api/auth/session" || path === "/api/auth/logout" ? app.reply(503) : normal(path);
  app.change("TOKEN_REFRESHED", { access_token: "fresh", user: { id: "owner" } });
  await app.tick();
  assert.equal(app.events.at(-1), "classmood:ready");
  assert.doesNotMatch(app.status.textContent, /ไม่ได้ใช้งาน/);
  await app.emit("logout");
  assert.equal(app.events.at(-1), "classmood:locked");
  assert.match(app.status.textContent, /ยังยืนยันการออกจากระบบไม่ได้/);
  assert.equal(app.retry.hidden, false);
  assert.deepEqual(app.revokedTokens, []);
  app.respond = normal;
  await app.emit("retry");
  assert.equal(app.retry.hidden, true);
  assert.deepEqual(app.revokedTokens, ["current-token"]);
  assert.equal(app.events.at(-1), "classmood:locked");
  assert.ok(app.requests.every(([, method]) => method !== "DELETE"));
});

test("logout targets the old Supabase token when another tab logs in during the request", async () => {
  const app = authHarness();
  await app.start();
  const normal = app.respond;
  let finishLogout;
  app.respond = path => path === "/api/auth/logout"
    ? new Promise(resolve => { finishLogout = resolve; }) : normal(path);
  const logout = app.emit("logout");
  await app.tick();
  app.change("SIGNED_IN", { access_token: "new-tab-token", user: { id: "other" } });
  finishLogout(app.reply(200));
  await logout;
  assert.deepEqual(app.revokedTokens, ["current-token"]);
  assert.equal(app.events.at(-1), "classmood:locked");
});
