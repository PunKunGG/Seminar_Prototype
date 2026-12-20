let browserCamera = null;
let browserCameraGeneration = 0;
let browserCameraDiscovery = null;

function browserCameraOwnsJob(job) {
  return Boolean(browserCamera && job && browserCamera.sessionId === job.sessionId && browserCamera.camId === job.camId);
}

function stopBrowserCamera() {
  browserCameraGeneration += 1;
  const discovery = browserCameraDiscovery;
  browserCameraDiscovery = null;
  discovery?.stream?.getTracks().forEach(track => track.stop());
  const camera = browserCamera;
  browserCamera = null;
  if (!camera) return;
  clearTimeout(camera.timer);
  clearInterval(camera.watchdog);
  camera.abort?.abort();
  camera.stream?.getTracks().forEach(track => track.stop());
  if (camera.video) camera.video.srcObject = null;
  if (camera.operation) endSourceOperation(camera.operation);
}

async function listBrowserCameras() {
  if (browserCamera || browserCameraDiscovery) return;
  const generation = browserCameraGeneration;
  const discovery = { stream: null };
  browserCameraDiscovery = discovery;
  try {
    if (!navigator.mediaDevices?.enumerateDevices) throw new Error("เบราว์เซอร์ไม่รองรับการเลือกกล้อง");
    let devices = await navigator.mediaDevices.enumerateDevices();
    if (generation !== browserCameraGeneration || !appReady) return;
    // Browsers may hide camera IDs and names until a user grants permission.
    if (!devices.some(item => item.kind === "videoinput" && item.deviceId && item.label)) {
      discovery.stream = await navigator.mediaDevices.getUserMedia({ audio: false, video: true });
      if (generation !== browserCameraGeneration || !appReady) return;
      devices = await navigator.mediaDevices.enumerateDevices();
    }
    if (generation !== browserCameraGeneration || !appReady) return;
    const select = document.getElementById("browserCameraSelect");
    const selected = select.value;
    for (const option of [...select.options]) if (option.value.startsWith("device:")) option.remove();
    let count = 0;
    for (const device of devices.filter(item => item.kind === "videoinput" && item.deviceId)) {
      const option = document.createElement("option");
      option.value = `device:${device.deviceId}`;
      option.textContent = device.label || `กล้อง ${++count}`;
      select.append(option);
    }
    if ([...select.options].some(option => option.value === selected)) select.value = selected;
  } catch (error) { if (generation === browserCameraGeneration && appReady) showToast(error.message, "alert"); }
  finally {
    discovery.stream?.getTracks().forEach(track => track.stop());
    if (browserCameraDiscovery === discovery) browserCameraDiscovery = null;
  }
}

async function startBrowserCamera() {
  if (!browserCameraEnabled || !currentLab || sessionCompleted) return;
  if (browserCameraDiscovery) { showToast("กำลังค้นหากล้อง กรุณารอสักครู่", "warning"); return; }
  let operation;
  let camera;
  const current = () => camera && browserCamera === camera && camera.generation === browserCameraGeneration && sourceOperationIsCurrent(operation);
  try {
    operation = beginSourceOperation("starting", { ...analysisSelection(), sourceType: "webcam" });
    camera = { sessionId: currentLab, camId: currentCamera, generation: ++browserCameraGeneration, operation, stream: null, video: null, timer: null, abort: new AbortController() };
    browserCamera = camera;
    await refreshAnalysisJobs();
    if (!current()) return;
    if (analysisJobsUnavailable || [...analysisJobs.values()].some(analysisJobNeedsStop)) throw new Error("มีงานกำลังทำอยู่ หรือยังตรวจสถานะงานไม่สำเร็จ");
    if (!navigator.mediaDevices?.getUserMedia) throw new Error("เบราว์เซอร์ไม่รองรับกล้อง หรือการเชื่อมต่อไม่ปลอดภัย");
    const selected = document.getElementById("browserCameraSelect")?.value || "browser:default";
    const stream = await navigator.mediaDevices.getUserMedia({ audio: false, video: selected.startsWith("device:") ? { deviceId: { exact: selected.slice(7) } } : true });
    if (!current()) { stream.getTracks().forEach(track => track.stop()); return; }
    camera.stream = stream;
    const tracks = stream.getVideoTracks();
    if (!tracks.length || tracks.some(track => track.readyState === "ended")) throw new Error("กล้องหยุดทำงาน");
    camera.videoTrack = tracks[0];
    tracks.forEach(track => track.addEventListener("ended", () => browserCameraFailure(camera, "กล้องหยุดทำงาน")));
    const video = document.createElement("video");
    camera.video = video; video.muted = true; video.playsInline = true; video.srcObject = stream;
    await video.play();
    await new Promise((resolve, reject) => {
      const deadline = Date.now() + 8000;
      const check = () => {
        if (!current()) return reject(new Error("ยกเลิกการเริ่มกล้อง"));
        if (tracks.some(track => track.readyState === "ended")) return reject(new Error("กล้องหยุดทำงาน"));
        if (video.readyState >= 2 && video.videoWidth && video.videoHeight) return resolve();
        if (Date.now() >= deadline) return reject(new Error("ไม่ได้รับภาพจากกล้อง"));
        setTimeout(check, 50);
      };
      check();
    });
    if (!current()) return;
    const path = `/api/sources/${encodeURIComponent(camera.sessionId)}/${camera.camId}`;
    const response = await apiFetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, signal: camera.abort.signal, body: JSON.stringify({ capture_transport: "browser", session_name: operation.name, room_name: operation.roomName || "ไม่ระบุ", course_name: operation.courseName || "ไม่ระบุ", recording_start: operation.recordingStart || null, analysis_interval_seconds: operation.interval }) });
    const data = await readResponsePayload(response);
    if (!current()) return;
    if (tracks.some(track => track.readyState === "ended")) throw new Error("กล้องหยุดทำงาน");
    if (!response.ok || !data.ok || !data.capture_id || data.capture_transport !== "browser") throw new Error(data.error || "เริ่มกล้องไม่สำเร็จ");
    camera.captureId = data.capture_id;
    camera.lastAccepted = performance.now();
    camera.watchdog = setInterval(() => {
      if (browserCamera === camera && performance.now() - camera.lastAccepted >= 10000) browserCameraFailure(camera, "ไม่ได้รับการตอบรับจากกล้อง");
    }, 250);
    camera.sequence = 0;
    camera.period = Math.max(200, 1000 / Math.min(5, Number(data.frame_max_fps) || 5));
    const { capture_id: _captureId, ...publicState } = data;
    const job = registerAnalysisJob({ ...operation, sourceLabel: "กล้องเบราว์เซอร์" }, publicState);
    currentSourceType = "webcam";
    document.getElementById("startWebcamBtn")?.classList.add("hidden");
    document.getElementById("stopWebcamBtn")?.classList.remove("hidden");
    updateCameraFeed(); startLiveFeed(); startChartUpdates(); startAlertPolling(); updateAnalysisCadence(data);
    setConnectionStatus("เชื่อมต่อแล้ว", "text-green-600");
    _updateSourceStatus(camera.sessionId, camera.camId, analysisSourceName(job)); startSourceStatusPolling();
    camera.operation = null; endSourceOperation(operation); operation = null;
    sendBrowserFrame(camera);
  } catch (error) {
    if (!camera || browserCamera === camera) { if (camera) stopBrowserCamera(); showToast(`เชื่อมต่อไม่สำเร็จ: ${error.message}`, "alert"); }
  } finally {
    if (operation) {
      if (camera && browserCamera === camera) stopBrowserCamera();
      endSourceOperation(operation);
    }
  }
}

async function sendBrowserFrame(camera) {
  if (browserCamera !== camera) return;
  if (performance.now() - camera.lastAccepted >= 10000) return browserCameraFailure(camera, "ไม่ได้รับการตอบรับจากกล้อง");
  let delay = camera.period;
  try {
    const video = camera.video;
    if (camera.videoTrack?.readyState === "ended") throw new Error("กล้องหยุดทำงาน");
    if (camera.videoTrack?.muted) {
      camera.timer = setTimeout(() => sendBrowserFrame(camera), camera.period);
      return;
    }
    if (!video.videoWidth || !video.videoHeight || video.readyState < 2) throw new Error("ไม่ได้รับภาพจากกล้อง");
    const frameTime = video.currentTime;
    if (!Number.isFinite(frameTime) || (camera.lastFrameTime !== undefined && frameTime <= camera.lastFrameTime)) {
      camera.timer = setTimeout(() => sendBrowserFrame(camera), camera.period);
      return;
    }
    camera.lastFrameTime = frameTime;
    const scale = Math.min(1, 1280 / video.videoWidth, 1280 / video.videoHeight, Math.sqrt(921600 / (video.videoWidth * video.videoHeight)));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.floor(video.videoWidth * scale)); canvas.height = Math.max(1, Math.floor(video.videoHeight * scale));
    canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", 0.75));
    if (browserCamera !== camera) return;
    if (!blob || blob.size > 2 * 1024 * 1024) throw new Error("ภาพจากกล้องมีขนาดใหญ่เกินไป");
    const response = await apiFetch(`/api/sources/${encodeURIComponent(camera.sessionId)}/${camera.camId}/frames`, { method: "POST", headers: { "Content-Type": "image/jpeg", "X-ClassMood-Capture": camera.captureId, "X-ClassMood-Frame-Sequence": String(++camera.sequence) }, body: blob, signal: camera.abort.signal });
    if (browserCamera !== camera) return;
    if (response.status === 202) camera.lastAccepted = performance.now();
    else if (response.status === 429) delay = Math.max(1000, camera.period);
    else throw new Error("ส่งภาพจากกล้องไม่สำเร็จ");
  } catch (error) {
    if (browserCamera !== camera) return;
    return browserCameraFailure(camera, error.message);
  }
  // Space out requests after their response to avoid a jitter-induced burst.
  camera.timer = setTimeout(() => sendBrowserFrame(camera), delay);
}

function browserCameraFailure(camera, message) {
  if (browserCamera !== camera) return;
  stopBrowserCamera();
  showToast(message, "alert");
  renderAnalysisJobs();
}

document.addEventListener("classmood:locked", stopBrowserCamera);
window.addEventListener("pagehide", stopBrowserCamera);
