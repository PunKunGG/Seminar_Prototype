(() => {
  "use strict";

  const authApiBase =
    window.location.protocol === "file:"
      ? "http://127.0.0.1:5000"
      : window.location.origin;

  let authClient = null;
  let authEnabled = false;
  let authMode = "disabled";
  const idleMessage = "เซสชันหมดอายุเนื่องจากไม่ได้ใช้งาน กรุณาเข้าสู่ระบบอีกครั้ง";
  const reauthMessage = "กรุณาเข้าสู่ระบบอีกครั้ง";
  let exchange = null;
  let exchangeQueue = Promise.resolve();
  let exchangeVersion = 0;
  let currentToken = "";
  let currentLoginId = "";
  let applicationUserId = null;
  let applicationVersion = 0;
  let viewLocked = false;
  let authBlocked = false;
  let loginPending = false;
  let logoutPending = false;
  let logoutRequest = null;
  let cookieRecovery = null;
  let activityRequest = null;
  let lastActivityAttempt = -Infinity;

  function element(id) {
    return document.getElementById(id);
  }

  function authApiUrl(path) {
    return `${authApiBase}${path}`;
  }

  function setAuthStatus(message, isError = false) {
    const status = element("authStatus");
    if (!status) return;
    status.textContent = message;
    status.className = `mt-4 min-h-5 text-sm ${
      isError ? "text-red-600" : "text-slate-600"
    }`;
  }

  function setSubmitting(isSubmitting) {
    const button = element("authSubmitBtn");
    if (!button) return;
    button.disabled = isSubmitting;
    button.textContent = isSubmitting ? "กำลังเข้าสู่ระบบ..." : "เข้าสู่ระบบ";
  }

  function setPasswordVisible(visible) {
    const input = element("authPassword");
    const toggle = element("authPasswordToggle");
    if (!input || !toggle) return;
    input.type = visible ? "text" : "password";
    toggle.setAttribute("aria-pressed", String(visible));
    toggle.title = visible ? "ซ่อนรหัสผ่าน" : "แสดงรหัสผ่าน";
  }

  function showLogin(message = "กรุณาเข้าสู่ระบบเพื่อใช้งาน") {
    applicationUserId = null;
    applicationVersion += 1;
    lastActivityAttempt = -Infinity;
    setPasswordVisible(false);
    element("authGate")?.classList.remove("hidden");
    element("appHeader")?.classList.add("hidden");
    element("appContent")?.classList.add("hidden");
    const email = element("authUserEmail");
    if (email) email.title = email.textContent = "";
    if (!viewLocked) document.dispatchEvent(new Event("classmood:locked"));
    viewLocked = true;
    setAuthStatus(message);
  }

  function showApplication(user = null) {
    const userId = user?.id || "local";
    const changed = applicationUserId !== userId;
    if (changed) {
      applicationVersion += 1;
      lastActivityAttempt = -Infinity;
      if (!viewLocked) document.dispatchEvent(new Event("classmood:locked"));
    }
    viewLocked = false;
    applicationUserId = userId;
    element("authGate")?.classList.add("hidden");
    element("appHeader")?.classList.remove("hidden");
    element("appContent")?.classList.remove("hidden");
    const email = element("authUserEmail");
    if (email) {
      email.textContent = user?.email || user?.username || (authEnabled ? "ผู้ใช้งาน" : "โหมดภายในเครื่อง");
      email.title = email.textContent;
    }
    document.dispatchEvent(new Event("classmood:ready"));
    if (changed) recordActivity(true);
  }

  async function parseResponse(response) {
    const contentType = response.headers.get("content-type") || "";
    if (!contentType.includes("application/json")) return {};
    return response.json();
  }

  function lockSession(message) {
    authBlocked = true;
    exchangeVersion += 1;
    currentToken = "";
    currentLoginId = "";
    showLogin(message);
  }

  function lockForResponse(code) {
    lockSession(code === "AUTH_IDLE_EXPIRED" ? idleMessage : reauthMessage);
  }

  function applySession(supabaseSession) {
    if (authBlocked) return Promise.resolve(false);
    const token = supabaseSession?.access_token;
    if (!token) {
      exchangeVersion += 1;
      currentToken = "";
      currentLoginId = "";
      showLogin();
      return Promise.resolve(false);
    }
    if (exchange?.token === token && exchange.version === exchangeVersion) return exchange.promise;
    if (applicationUserId && supabaseSession.user?.id && applicationUserId !== supabaseSession.user.id) {
      showLogin("กำลังยืนยันสิทธิ์...");
      currentLoginId = "";
    }
    const version = ++exchangeVersion;
    const promise = exchangeQueue.then(async () => {
      if (version !== exchangeVersion) return false;
      try {
        const response = await fetch(authApiUrl("/api/auth/session"), {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
          credentials: "include",
        });
        const payload = await parseResponse(response);
        if (version !== exchangeVersion) return false;
        if (response.status === 401) {
          lockForResponse(payload.code);
          return false;
        }
        if (!response.ok || !payload.ok) throw new Error("Backend session exchange failed");
        if (currentLoginId && currentLoginId !== payload.login_id) showLogin("กำลังยืนยันสิทธิ์...");
        currentLoginId = payload.login_id || "";
        currentToken = token;
        if (exchange?.version === version) exchange = null;
        showApplication(payload.user || supabaseSession.user);
        return true;
      } catch (error) {
        if (version === exchangeVersion) setAuthStatus("เชื่อมต่อเพื่อยืนยันเซสชันไม่สำเร็จ กรุณาลองใหม่", true);
        return false;
      }
    });
    exchange = { token, version, promise };
    exchangeQueue = promise.finally(() => {
      if (exchange?.version === version) exchange = null;
    });
    return promise;
  }

  function recoverCookie(version) {
    if (cookieRecovery?.version === version) return cookieRecovery.promise;
    const promise = (async () => {
      try {
        const { data, error } = await authClient.auth.getSession();
        if (error || applicationVersion !== version || authBlocked) return false;
        return await applySession(data.session);
      } catch {
        return false;
      }
    })().finally(() => {
      if (cookieRecovery?.version === version) cookieRecovery = null;
    });
    cookieRecovery = { version, promise };
    return promise;
  }

  async function authenticatedFetch(url, options) {
    const version = applicationVersion;
    const loginId = currentLoginId;
    const requestOptions = loginId ? {
      ...options, headers: { ...options?.headers, "X-ClassMood-Login": loginId },
    } : options;
    let response = await fetch(url, requestOptions);
    if (!authEnabled) return response;
    if (version !== applicationVersion) throw new Error("Authentication context changed");
    if (!applicationUserId || response.status !== 401) return response;

    let code = response.headers.get("X-ClassMood-Auth");
    if (authMode === "supabase" && code === "AUTH_REQUIRED" && await recoverCookie(version) && version === applicationVersion) {
      // This code is emitted before the route runs, so it is safe to retry once.
      response = await fetch(url, requestOptions);
      if (version !== applicationVersion) throw new Error("Authentication context changed");
      code = response.status === 401 ? response.headers.get("X-ClassMood-Auth") : null;
    }
    if (version === applicationVersion && (code === "AUTH_IDLE_EXPIRED" || code === "AUTH_REAUTH_REQUIRED" || (authMode === "local" && code === "AUTH_REQUIRED"))) {
      lockForResponse(code);
    }
    return response;
  }

  function recordActivity(force = false) {
    if (!authEnabled || !applicationUserId || document.hidden) return;
    const version = applicationVersion;
    const now = window.performance?.now() ?? Date.now();
    if (activityRequest?.version === version || (!force && now - lastActivityAttempt < 60000)) return;
    lastActivityAttempt = now;
    const request = { version };
    activityRequest = request;
    void authenticatedFetch(authApiUrl("/api/auth/activity"), {
      method: "POST", credentials: "include",
    }).catch(() => {}).finally(() => {
      if (activityRequest === request) activityRequest = null;
    });
  }

  async function handleLogin(event) {
    event.preventDefault();
    if ((!authClient && authMode !== "local") || loginPending || logoutPending || logoutRequest) return;
    loginPending = true;
    exchangeVersion += 1;

    const email = element("authEmail")?.value.trim() || "";
    const passwordInput = element("authPassword");
    const password = passwordInput?.value || "";
    setPasswordVisible(false);
    setSubmitting(true);
    setAuthStatus("กำลังตรวจสอบบัญชี...");

    try {
      if (authMode === "local") {
        const version = exchangeVersion;
        const response = await fetch(authApiUrl("/api/auth/login"), {
          method: "POST", credentials: "include", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ username: email, password }),
        });
        const payload = await parseResponse(response);
        if (version !== exchangeVersion) return;
        if (!response.ok || !payload.ok) {
          const message = response.status === 429 ? "พยายามเข้าสู่ระบบบ่อยเกินไป กรุณาลองใหม่ภายหลัง"
            : payload.code === "INVALID_CREDENTIALS" ? "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง"
            : "ยืนยันการเข้าสู่ระบบไม่สำเร็จ กรุณาลองใหม่";
          setAuthStatus(message, true);
          return;
        }
        if (passwordInput) passwordInput.value = "";
        authBlocked = false;
        currentLoginId = payload.login_id || "";
        showApplication(payload.user);
        return;
      }
      const { data, error } = await authClient.auth.signInWithPassword({
        email,
        password,
      });
      if (error || !data.session) {
        throw new Error("Invalid login");
      }
      if (passwordInput) passwordInput.value = "";
      authBlocked = false;
      await applySession(data.session);
    } catch (error) {
      console.warn("Login failed", error);
      setAuthStatus(authMode === "local" ? "เชื่อมต่อเพื่อเข้าสู่ระบบไม่สำเร็จ กรุณาลองใหม่" : "อีเมลหรือรหัสผ่านไม่ถูกต้อง", true);
    } finally {
      loginPending = false;
      setSubmitting(false);
    }
  }

  function sameSupabaseLogin(session, request) {
    const token = session?.access_token;
    if (!token) return false;
    if (token === request.token) return true;
    try {
      // Match the SDK session for local sign-out only; Flask verifies tokens independently.
      const payload = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
      return Boolean(request.loginId && JSON.parse(atob(payload)).session_id === request.loginId);
    } catch {
      return false;
    }
  }

  async function handleLogout() {
    if (logoutPending || (!authClient && authMode !== "local")) return;
    logoutPending = true;
    logoutRequest ??= { token: currentToken, loginId: currentLoginId };
    const retry = element("authLogoutRetryBtn");
    if (retry) retry.hidden = true;
    lockSession("กำลังออกจากระบบ...");
    const submit = element("authSubmitBtn");
    if (submit) submit.disabled = true;
    try {
      await exchangeQueue;
      const sendLogout = token => fetch(authApiUrl("/api/auth/logout"), {
        method: "POST",
        headers: {
          ...(token && { Authorization: `Bearer ${token}` }),
          ...(logoutRequest.loginId && { "X-ClassMood-Login": logoutRequest.loginId }),
        },
        credentials: "include",
      });
      let response = await sendLogout(logoutRequest.token);
      if (authMode === "local" && response.headers.get("X-ClassMood-Auth") === "AUTH_REQUIRED") {
        logoutRequest = null;
        setAuthStatus("เซสชันในเบราว์เซอร์เปลี่ยนแล้ว กรุณาเข้าสู่ระบบอีกครั้ง");
        return;
      }
      if (authMode === "supabase" && response.status === 401 && logoutRequest.loginId) {
        const { data } = await authClient.auth.getSession();
        const renewedToken = data?.session?.access_token;
        if (renewedToken !== logoutRequest.token && sameSupabaseLogin(data?.session, logoutRequest)) {
          response = await sendLogout(renewedToken);
        }
      }
      if (!response.ok) throw new Error("Backend logout failed");
      const revokedLogin = logoutRequest;
      logoutRequest = null;
      if (authMode === "supabase") {
        try {
          const { data } = await authClient.auth.getSession();
          const token = sameSupabaseLogin(data?.session, revokedLogin)
            ? data.session.access_token : revokedLogin.token;
          if (token && revokedLogin.loginId) {
            // Revoke this JWT's session, never whichever session another tab has since saved.
            await authClient.auth.admin.signOut(token, "local");
          }
        } catch {
          // Flask has already revoked this login session.
        }
      }
      setAuthStatus("ออกจากระบบแล้ว");
    } catch {
      if (retry) {
        retry.hidden = false;
        retry.focus();
      }
      setAuthStatus("ยังยืนยันการออกจากระบบไม่ได้ กรุณาลองออกจากระบบอีกครั้ง", true);
    } finally {
      logoutPending = false;
      if (!logoutRequest) setSubmitting(false);
    }
  }

  async function initializeAuth() {
    element("authLoginForm")?.addEventListener("submit", handleLogin);
    element("authSignOutBtn")?.addEventListener("click", handleLogout);
    element("authLogoutRetryBtn")?.addEventListener("click", handleLogout);
    const passwordToggle = element("authPasswordToggle");
    if (passwordToggle && element("authPassword")) {
      passwordToggle.addEventListener("click", () => {
        setPasswordVisible(element("authPassword").type === "password");
      });
      passwordToggle.hidden = false;
    }

    if (window.location.protocol === "file:") {
      setAuthStatus("กรุณาเปิดเว็บไซต์ผ่าน Flask server", true);
      return;
    }

    try {
      const configResponse = await fetch(authApiUrl("/api/config"), {
        credentials: "include",
        cache: "no-store",
      });
      const config = await parseResponse(configResponse);
      if (!configResponse.ok || !config.auth) {
        throw new Error("Invalid public config");
      }

      if (typeof setWebcamEnabled === "function") setWebcamEnabled(config.sources?.webcam_enabled !== false, config.sources?.browser_camera_enabled === true);

      authEnabled = Boolean(config.auth.enabled);
      authMode = config.auth.mode || (authEnabled ? "supabase" : "disabled");
      if (!authEnabled) {
        showApplication();
        return;
      }
      for (const type of ["pointerdown", "keydown", "wheel"]) {
        document.addEventListener(type, event => { if (event.isTrusted) recordActivity(); }, { passive: true });
      }
      document.addEventListener("visibilitychange", () => recordActivity(true));
      window.addEventListener?.("pageshow", event => { if (event.persisted) recordActivity(true); });

      if (authMode === "local") {
        const input = element("authEmail");
        if (input) input.type = "text";
        const label = element("authEmailLabel");
        if (label) label.textContent = "ชื่อผู้ใช้";
        const version = exchangeVersion;
        const response = await fetch(authApiUrl("/api/auth/me"), { credentials: "include" });
        const payload = await parseResponse(response);
        if (version !== exchangeVersion) return;
        if (response.status === 401) { lockForResponse(payload.code); return; }
        if (!response.ok || !payload.ok) throw new Error("Unable to restore local session");
        currentLoginId = payload.login_id || "";
        showApplication(payload.user);
        return;
      }
      if (authMode !== "supabase") throw new Error("Invalid auth mode");
      if (!window.supabase?.createClient) {
        await new Promise((resolve, reject) => {
          const script = document.createElement("script");
          script.src = "https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2";
          script.onload = resolve;
          script.onerror = reject;
          document.head.appendChild(script);
        });
      }
      if (!window.supabase?.createClient) throw new Error("Supabase client did not load");
      if (!config.auth.supabase_url || !config.auth.publishable_key) {
        throw new Error("Supabase Auth config is incomplete");
      }

      authClient = window.supabase.createClient(
        config.auth.supabase_url,
        config.auth.publishable_key,
        {
          auth: {
            persistSession: true,
            autoRefreshToken: true,
            detectSessionInUrl: true,
          },
        },
      );

      authClient.auth.onAuthStateChange((event, nextSession) => {
        if (event === "INITIAL_SESSION" || loginPending || authBlocked) return;
        window.setTimeout(() => {
          if (!loginPending) void applySession(nextSession);
        }, 0);
      });

      const { data, error } = await authClient.auth.getSession();
      if (error) throw error;
      await applySession(data.session);
    } catch (error) {
      console.error("Unable to initialize authentication", error);
      setAuthStatus("โหลดระบบเข้าสู่ระบบไม่สำเร็จ กรุณาลองใหม่", true);
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    void initializeAuth();
  });
  window.classMoodAuthFetch = authenticatedFetch;
})();
