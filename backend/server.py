from collections import deque
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import math
import os
import re
import socket
import sys
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from functools import wraps
from urllib.parse import quote

import cv2
from flask import Flask, g, jsonify, send_file, send_from_directory, Response, request, session
from flask_cors import CORS
from werkzeug.utils import secure_filename

from app_config import CONFIG
from auth_service import (
    AuthServiceUnavailable,
    AuthVerificationError,
    SupabaseAuthService,
    load_or_create_session_secret,
)
from behavior_analyzer import (
    PERSON_DETECTION_CONFIDENCE,
    POSE_IMAGE_SIZE,
    KP_CONF_THRESHOLD,
    analyze_frame,
    detect_context_objects,
    get_behavior_measurement_criteria,
    get_behavior_label_en,
    get_behavior_label_th,
)
from evidence_store import EvidenceStore
from local_auth import authenticate_local, local_mutation_guard
from person_tracking import (
    BEHAVIOR_KEYS,
    DEFAULT_TRANSITION_SECONDS,
    SessionTracker,
)
from session_database import LOGIN_IDLE_SECONDS, SessionDatabase, validate_session_id, deletion_key
from report_qualification import REPORT_POLICY, minimum_behavior_seconds, qualify_tracking
from supabase_archive import ArchiveError, SupabaseArchive
from video_sampling import (
    aggregate_analyses,
    build_report_periods,
    format_video_time,
    iter_sample_windows,
    iter_sequential_decode_steps,
    summarize_report_history,
)
from video_source_policy import VideoSourcePolicy
from video_evidence import bind_video_source, open_bound_video
from browser_camera import InvalidFrame, MAX_FRAME_BYTES, decode_frame

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

if CONFIG.local_auth_enabled:
    session_database = SessionDatabase(CONFIG.session_database_file)
    session_database.initialize_local_accounts()
    if not session_database.has_local_account():
        raise SystemExit("No local account. Run: python backend/manage_local_account.py create")

app = Flask(__name__, static_folder=CONFIG.dashboard_dir)
if CONFIG.auth_enabled:
    app.config.update(
        SECRET_KEY=load_or_create_session_secret(
            CONFIG.session_secret,
            CONFIG.session_secret_file,
        ),
        SESSION_COOKIE_NAME="classmood_local_session" if CONFIG.local_auth_enabled else "classmood_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict" if CONFIG.local_auth_enabled else "Lax",
        SESSION_COOKIE_SECURE=CONFIG.session_cookie_secure,
        # Keep a short expired-cookie grace so Flask can explain why a login expired.
        PERMANENT_SESSION_LIFETIME=(timedelta(seconds=LOGIN_IDLE_SECONDS, days=1)
                                    if CONFIG.local_auth_enabled else timedelta(minutes=55)),
        SESSION_REFRESH_EACH_REQUEST=False,
    )

if not CONFIG.local_auth_enabled:
    CORS(
        app,
        resources={r"/api/*": {"origins": CONFIG.allowed_origins}},
        supports_credentials=True,
    )
supabase_auth = (
    SupabaseAuthService(
        CONFIG.supabase_url,
        CONFIG.supabase_publishable_key,
    )
    if CONFIG.supabase_auth_enabled
    else None
)

PUBLIC_API_PATHS = frozenset({
    "/api/config",
    "/api/auth/login",
    "/api/auth/session",
    "/api/auth/logout",
})


def _owns_local_session(session_id):
    if session_database.deletion_record(session_id):
        return False
    if not CONFIG.auth_enabled:
        return True
    stored = session_database.get_session(session_id)
    return bool(
        stored and stored.get("owner_id") ==
        (session.get("auth_user") or {}).get("id")
    )


def _no_store(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


def _auth_denied(code="AUTH_REQUIRED"):
    response = _no_store(jsonify({"error": "Authentication required", "code": code}))
    response.headers["X-ClassMood-Auth"] = code
    return response, 401


def _login_denied(state):
    return _auth_denied("AUTH_IDLE_EXPIRED" if state == "expired" else "AUTH_REAUTH_REQUIRED")


def _login_cookie_identity():
    user = session.get("auth_user")
    login_id = session.get("login_session_id")
    if isinstance(login_id, str) and isinstance(user, dict) and isinstance(user.get("id"), str):
        return login_id, user["id"]
    return None


def _auth_clock():
    return int(time.time())


def _auth_origin_allowed(*, required=False):
    origin = request.headers.get("Origin")
    return (origin is None and not required) or origin == request.host_url.rstrip("/")


def _local_request_allowed():
    host = re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::([1-9][0-9]{0,4}))?", request.host, re.IGNORECASE)
    return bool(host and int(host[1] or 80) == CONFIG.port and _is_loopback_request())


def _recheck_local_login():
    if CONFIG.local_auth_enabled:
        state, _ = session_database.login_session_status(*g.login_identity, _auth_clock())
        if state != "active":
            return _login_denied(state)
    return None


def _serialize_local_changes(view):
    @wraps(view)
    def guarded_view(*args, **kwargs):
        if not CONFIG.local_auth_enabled:
            return view(*args, **kwargs)
        with ExitStack() as guard:
            try:
                guard.enter_context(local_mutation_guard(CONFIG.data_dir))
            except TimeoutError:
                return _no_store(jsonify({"error": "Local write in progress; retry shortly"})), 503
            if getattr(g, "login_identity", None) and (blocked := _recheck_local_login()):
                return blocked
            return view(*args, **kwargs)
    return guarded_view


def _bearer_token():
    scheme, separator, token = request.headers.get("Authorization", "").partition(" ")
    return token if separator and scheme.lower() == "bearer" else None


@app.before_request
def require_authenticated_api_session():
    if CONFIG.local_auth_enabled:
        if not _local_request_allowed():
            return _no_store(jsonify({"error": "Local mode is limited to localhost"})), 403
        if request.path.startswith("/api/"):
            requires_origin = request.method not in {"GET", "HEAD", "OPTIONS"}
            if (request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}
                    or not _auth_origin_allowed(required=requires_origin)):
                return _no_store(jsonify({"error": "Origin not allowed"})), 403
    if (
        request.method == "OPTIONS"
        or not request.path.startswith("/api/")
        or request.path in PUBLIC_API_PATHS
    ):
        return None
    if not CONFIG.auth_enabled:
        if not _is_loopback_request():
            return _no_store(jsonify({"error": "Local mode is limited to localhost"})), 403
    else:
        if request.path == "/api/auth/activity" and not _auth_origin_allowed(required=True):
            return _no_store(jsonify({"error": "Origin not allowed"})), 403
        identity = _login_cookie_identity()
        expected_login = request.headers.get("X-ClassMood-Login")
        if identity is None or (expected_login and identity[0] != expected_login):
            return _auth_denied()
        state, deadline = session_database.login_session_status(*identity, _auth_clock())
        if state != "active":
            return _login_denied(state)
        g.login_identity = identity
        g.login_deadline = deadline

    view_args = request.view_args or {}
    analysis_id = view_args.get("lab_id") or view_args.get("session_id")
    if analysis_id:
        try:
            validate_session_id(analysis_id)
        except ValueError:
            return _no_store(jsonify({"error": "Invalid analysis session ID"})), 400
        if session_database.deletion_record(analysis_id) and request.endpoint != "delete_analysis_session":
            return _no_store(jsonify({"error": "Analysis session not found"})), 404
        stored = session_database.get_session(analysis_id)
        if CONFIG.auth_enabled and stored and stored.get("owner_id") != session["auth_user"]["id"]:
            return _no_store(jsonify({"error": "Analysis session not found"})), 404
        if CONFIG.local_auth_enabled and stored is None and request.endpoint not in {"set_source", "delete_analysis_session"}:
            return _no_store(jsonify({"error": "Analysis session not found"})), 404
    return None


@app.get("/api/config")
def public_config():
    return _no_store(jsonify({
        "auth": {
            "enabled": CONFIG.auth_enabled,
            "mode": CONFIG.auth_mode,
            **({"supabase_url": CONFIG.supabase_url, "publishable_key": CONFIG.supabase_publishable_key}
               if not CONFIG.local_auth_enabled else {}),
        },
        "sources": {"webcam_enabled": CONFIG.webcam_enabled,
                    "browser_camera_enabled": CONFIG.browser_camera_enabled},
        "storage": {
            "archive_enabled": CONFIG.archive_enabled,
            "analysis_storage": "local_and_cloud" if CONFIG.archive_enabled else "local",
            "automatic_deletion": False,
        },
    }))


def _issue_login(auth_user, login_id):
    session.clear()
    session.permanent = True
    session["auth_user"] = auth_user
    session["login_session_id"] = login_id
    return _no_store(jsonify({"ok": True, "user": auth_user, "login_id": login_id}))


@app.post("/api/auth/login")
@_serialize_local_changes
def login_with_local_password():
    if not CONFIG.local_auth_enabled:
        return _no_store(jsonify({"error": "Local password login unavailable"})), 404
    if not request.is_json:
        return _no_store(jsonify({"error": "JSON login body required"})), 400
    body = request.stream.read(4097)
    if len(body) > 4096:
        return _no_store(jsonify({"error": "Login body too large"})), 413
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return _no_store(jsonify({"error": "Invalid login body"})), 400
    user, login_id, retry_after = authenticate_local(
        session_database, payload.get("username"), payload.get("password"), _auth_clock,
    )
    if retry_after:
        response = _no_store(jsonify({"error": "Too many login attempts", "code": "LOGIN_RATE_LIMITED"}))
        response.headers["Retry-After"] = retry_after
        return response, 429
    if not user:
        return _no_store(jsonify({"error": "Invalid username or password", "code": "INVALID_CREDENTIALS"})), 401
    if old_login := _login_cookie_identity():
        session_database.revoke_login_session(*old_login, _auth_clock())
    return _issue_login(user, login_id)


@app.post("/api/auth/session")
def create_auth_session():
    if CONFIG.local_auth_enabled:
        return _no_store(jsonify({"error": "Supabase login unavailable"})), 404
    if not CONFIG.supabase_auth_enabled or supabase_auth is None:
        return _no_store(jsonify({
            "ok": True,
            "auth_enabled": False,
        }))

    if not _auth_origin_allowed():
        return _no_store(jsonify({"error": "Origin not allowed"})), 403
    access_token = _bearer_token()
    if not access_token:
        return _auth_denied("AUTH_REAUTH_REQUIRED")

    try:
        auth_user, login_id, password_at = supabase_auth.verify_login_session(access_token)
    except AuthVerificationError:
        return _auth_denied("AUTH_REAUTH_REQUIRED")
    except AuthServiceUnavailable:
        return _no_store(jsonify({"error": "Authentication service unavailable"})), 503

    now = _auth_clock()
    identity = (login_id, auth_user["id"])
    state, _ = session_database.login_session_status(*identity, now)
    if state == "missing" and password_at is not None and 0 <= now - password_at <= 300:
        state, _ = session_database.update_login_session(*identity, now, allow_create=True)
    if state != "active":
        return _login_denied(state)

    return _issue_login(auth_user, login_id)


@app.post("/api/auth/activity")
def record_auth_activity():
    if not CONFIG.auth_enabled:
        return _no_store(jsonify({"ok": True, "auth_enabled": False}))
    state, deadline = session_database.update_login_session(*g.login_identity, _auth_clock(), activity=True)
    if state != "active":
        return _login_denied(state)
    if CONFIG.local_auth_enabled and deadline > g.login_deadline:
        session.modified = True
    return _no_store(jsonify({"ok": True, "idle_expires_at": deadline}))


@app.get("/api/auth/me")
def current_auth_user():
    return _no_store(jsonify({
        "ok": True,
        "user": session.get("auth_user"),
        **({"login_id": session["login_session_id"]} if CONFIG.local_auth_enabled else {}),
    }))


@app.post("/api/auth/logout")
@_serialize_local_changes
def clear_auth_session():
    if CONFIG.local_auth_enabled:
        identity = _login_cookie_identity()
        expected_id = request.headers.get("X-ClassMood-Login")
        if identity and expected_id and identity[0] != expected_id:
            return _auth_denied("AUTH_REQUIRED")
        if identity:
            session_database.revoke_login_session(*identity, _auth_clock())
        session.clear()
        return _no_store(jsonify({"ok": True}))
    if CONFIG.supabase_auth_enabled:
        if not _auth_origin_allowed():
            return _no_store(jsonify({"error": "Origin not allowed"})), 403
        cookie_identity = _login_cookie_identity()
        expected_id = request.headers.get("X-ClassMood-Login")
        identity = None
        if cookie_identity and (not expected_id or cookie_identity[0] == expected_id):
            identity = cookie_identity
        elif token := _bearer_token():
            try:
                user, login_id, _ = supabase_auth.verify_login_session(token)
                if expected_id and login_id != expected_id:
                    return _auth_denied("AUTH_REAUTH_REQUIRED")
                identity = (login_id, user["id"])
            except AuthVerificationError:
                return _auth_denied("AUTH_REAUTH_REQUIRED")
            except AuthServiceUnavailable:
                return _no_store(jsonify({"error": "Authentication service unavailable"})), 503
        elif expected_id:
            return _auth_denied("AUTH_REAUTH_REQUIRED")
        if identity:
            session_database.revoke_login_session(*identity, _auth_clock())
        if cookie_identity is None or cookie_identity == identity:
            session.clear()
    return _no_store(jsonify({"ok": True}))

# 📊 เก็บสถิติย้อนหลัง
stats_history = {}  # {lab_id: deque of stats}
activity_log = {}   # {lab_id: deque of activities}
session_names = {}  # {lab_id: display name from frontend}
state_lock = threading.RLock()
source_start_lock = threading.Lock()
stopping_workers = {}

# 🔄 Inference cache — ป้องกัน double inference (behavior-frame + behavior ต่อ tick เดียวกัน)
analysis_cache = {}   # { (lab_id, cam_id): {"result": dict, "ts": float} }
analysis_locks = {}   # { (lab_id, cam_id): Lock }

# 🔔 Alerts — รายการแจ้งเตือนสำหรับ frontend
alerts_list = []
_alert_id_ctr = [0]  # ใช้ list เพื่อให้ nested function แก้ไขได้

# Runtime services and in-memory state
app.config["MAX_CONTENT_LENGTH"] = (
    CONFIG.max_video_upload_mb * 1024 * 1024
)
if not CONFIG.local_auth_enabled:
    session_database = SessionDatabase(CONFIG.session_database_file)
supabase_archive = (
    SupabaseArchive(CONFIG.supabase_url, CONFIG.supabase_server_key)
    if CONFIG.archive_enabled else None
)
archive_states = {}
evidence_store = EvidenceStore(
    CONFIG.evidence_dir,
    jpeg_quality=CONFIG.evidence_jpeg_quality,
    max_dimension=CONFIG.evidence_max_dimension,
)
video_source_policy = VideoSourcePolicy(
    max_webcam_index=CONFIG.max_webcam_index,
    video_extensions=CONFIG.video_extensions,
    source_directories=CONFIG.video_source_dirs,
    upload_directory=CONFIG.video_upload_dir,
    filename_sanitizer=secure_filename,
)
session_trackers = {}
tracking_last_persisted = {}
stats_last_recorded = {}
evidence_saved_keys = {}
evidence_event_counts = {}
EVIDENCE_BEHAVIORS = {
    value
    for value in CONFIG.evidence_behaviors
    if value in BEHAVIOR_KEYS
}


@app.errorhandler(413)
def upload_too_large(_error):
    return jsonify({
        "error": (
            "Video file is larger than "
            f"{CONFIG.max_video_upload_mb} MB"
        ),
    }), 413


def _is_loopback_request():
    remote_addr = request.remote_addr or ""
    try:
        addr = ipaddress.ip_address(remote_addr)
        if addr.is_loopback:
            return True
        ipv4_mapped = getattr(addr, "ipv4_mapped", None)
        return bool(ipv4_mapped and ipv4_mapped.is_loopback)
    except ValueError:
        return remote_addr == "localhost"


def _require_local_source_access():
    if CONFIG.allow_remote_source_control:
        return None
    if _is_loopback_request():
        return None
    return jsonify({"error": "Source management is limited to localhost"}), 403


def _normalize_video_source(source):
    return video_source_policy.normalize(
        source,
        allow_any_path=CONFIG.allow_any_video_path,
    )


def _build_upload_path(filename):
    return video_source_policy.build_upload_path(filename)


def _get_image_path(lab_id, cam_id):
    """หา path รูปภาพ รองรับ .png/.PNG"""
    for ext in (".png", ".PNG"):
        p = os.path.join(
            CONFIG.base_dir,
            "test_images",
            f"{lab_id}_{cam_id}{ext}",
        )
        if os.path.exists(p):
            return p
    return None


def _get_cached(lab_id, cam_id):
    key = (lab_id, cam_id)
    with state_lock:
        entry = analysis_cache.get(key)
        source_is_attached = key in frame_buffers
        if entry and (
            source_is_attached
            or (time.time() - entry["ts"]) < CONFIG.cache_ttl
        ):
            return entry["result"]
    return None


def _set_cached(lab_id, cam_id, result):
    with state_lock:
        if session_database.deletion_record(lab_id):
            return
        analysis_cache[(lab_id, cam_id)] = {"result": result, "ts": time.time()}


def _get_analysis_lock(lab_id, cam_id):
    key = (lab_id, cam_id)
    with state_lock:
        if key not in analysis_locks:
            analysis_locks[key] = threading.Lock()
        return analysis_locks[key]


# ─── Video Source Manager ─────────────────────────────────────────────────────
# video_sources: { (lab_id, cam_id): source }  source = int (webcam) หรือ str (path วิดีโอ)
video_sources: dict = {}
# frame_buffers: { (lab_id, cam_id): {"frame": ndarray|None, "lock": Lock, "running": bool, "thread": Thread|None} }
frame_buffers: dict = {}
# source_states: { (lab_id, cam_id): status for frontend polling }
source_states: dict = {}
BROWSER_CAMERA_TIMEOUT = 10.0
BROWSER_CAMERA_FPS = 5
browser_frame_ingress = threading.Lock()


def _source_type(source):
    return "video" if isinstance(source, str) else "webcam"


def _now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _set_source_state(key, **updates):
    with state_lock:
        state = source_states.setdefault(key, {})
        state.update(updates)
        return dict(state)


def _probe_source(cap, source, analysis_interval_seconds=30):
    metadata = {
        "processing_mode": "realtime",
        "duration_seconds": None,
        "fps": None,
        "frame_count": None,
    }
    if not isinstance(source, str):
        return metadata

    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    duration = frame_count / fps if fps > 0 and frame_count > 0 else 0
    if not math.isfinite(duration) or duration <= 0:
        duration = None

    metadata.update({
        "duration_seconds": round(duration, 3) if duration is not None else None,
        "fps": round(fps, 3) if fps > 0 else None,
        "frame_count": frame_count if frame_count > 0 else None,
    })
    if (
        duration is not None
        and duration >= CONFIG.long_video_threshold_seconds
    ):
        metadata.update({
            "processing_mode": "sampled",
            "sample_interval_seconds": analysis_interval_seconds,
            "sample_window_seconds": (
                min(CONFIG.long_video_sample_window_seconds, analysis_interval_seconds)
            ),
            "sample_fps": CONFIG.long_video_sample_fps,
            "total_windows": int(math.ceil(
                duration / analysis_interval_seconds,
            )),
        })
    return metadata


def _capture_is_current(key, buf):
    return buf.get("running", False) and frame_buffers.get(key) is buf


def _store_buffer_frame(
    buf,
    frame,
    annotated_frame=None,
    position_seconds=None,
):
    with buf["lock"]:
        buf["frame"] = frame
        if annotated_frame is not None:
            buf["annotated_frame"] = annotated_frame
        if position_seconds is not None:
            buf["position_seconds"] = max(0.0, float(position_seconds))
        buf["frame_token"] += 1


def _empty_analysis():
    return {
        "total_people": 0,
        "behaviors": [],
        "summary": {key: 0 for key in BEHAVIOR_KEYS},
        "attention_rate": 0,
        "annotated_frame": None,
        "track_summaries": [],
    }


def _context_objects_for_frame(buf, frame, marker=None, *, include_refresh=False):
    if not CONFIG.context_detection_enabled or frame is None:
        return ([], False) if include_refresh else []

    current_marker = (
        time.monotonic() if marker is None else max(0.0, float(marker))
    )
    if buf is not None:
        with buf["lock"]:
            previous_marker = buf.get("context_marker")
            cached_objects = list(buf.get("context_objects") or [])
        if (
            previous_marker is not None
            and current_marker >= previous_marker
            and current_marker - previous_marker
            < CONFIG.context_detection_interval
        ):
            return (cached_objects, False) if include_refresh else cached_objects

    objects = detect_context_objects(
        frame,
        confidence=CONFIG.context_detection_confidence,
        image_size=CONFIG.context_detection_image_size,
    )
    if buf is not None:
        with buf["lock"]:
            buf["context_objects"] = list(objects)
            buf["context_marker"] = current_marker
    return (objects, True) if include_refresh else objects


def _analyze_frame_with_context(buf, frame, marker=None):
    context_objects, refreshed = _context_objects_for_frame(
        buf,
        frame,
        marker,
        include_refresh=True,
    )
    analysis = analyze_frame(
        frame,
        context_objects=context_objects,
        refine_phone_detection=refreshed,
        phone_detection_confidence=CONFIG.context_detection_confidence,
    )
    refined_objects = analysis.pop("_context_objects", None)
    if refreshed and refined_objects is not None and buf is not None:
        with buf["lock"]:
            buf["context_objects"] = list(refined_objects)
    return analysis


def _new_session_tracker(metadata):
    report_options = {
        "persistent_positions": (metadata.get("report_policy") or {}).get("version") in (2, 3),
        "record_observed_segments": (metadata.get("report_policy") or {}).get("version") in (2, 3),
    }
    if metadata.get("processing_mode") == "sampled":
        sample_fps = max(0.1, float(metadata.get("sample_fps") or 2.0))
        sample_interval = max(
            10.0,
            float(metadata.get("sample_interval_seconds") or 60),
        )
        return SessionTracker(
            **report_options,
            max_missing_seconds=sample_interval + 15,
            observation_step_seconds=1.0 / sample_fps,
            max_observation_gap_seconds=(1.0 / sample_fps) * 1.75,
            require_contiguous_transitions=True,
            position_matching=CONFIG.track_position_enabled,
            position_memory_seconds=CONFIG.track_position_memory_seconds,
            max_position_distance=CONFIG.track_position_max_distance,
        )
    return SessionTracker(
        **report_options,
        max_missing_seconds=max(
            1.0,
            CONFIG.track_max_missing_seconds,
        ),
        observation_step_seconds=1.0 / CONFIG.annotated_stream_fps,
        max_observation_gap_seconds=max(
            1.0,
            3.0 / CONFIG.annotated_stream_fps,
        ),
        require_contiguous_transitions=metadata.get("capture_transport") == "browser",
        position_matching=CONFIG.track_position_enabled,
        position_memory_seconds=CONFIG.track_position_memory_seconds,
        max_position_distance=CONFIG.track_position_max_distance,
    )


def _analysis_methodology():
    return {
        "pose_model": "YOLOv8 Pose (17 keypoints)",
        "pose_image_size": POSE_IMAGE_SIZE,
        "person_detection_confidence": PERSON_DETECTION_CONFIDENCE,
        "keypoint_confidence": KP_CONF_THRESHOLD,
        "context_model": "YOLOv8 COCO object detection",
        "context_detection_interval_seconds": (
            CONFIG.context_detection_interval
        ),
        "context_detection_confidence": (
            CONFIG.context_detection_confidence
        ),
        "realtime_summary_interval_seconds": CONFIG.realtime_stats_interval,
        "attention_formula": (
            "(เวลาที่จัดเป็นตั้งใจเรียน + เวลาที่ยกมือ) / "
            "เวลาที่วิเคราะห์บุคคลทั้งหมด x 100"
        ),
        "long_video_sampling": {
            "threshold_seconds": CONFIG.long_video_threshold_seconds,
            "interval_seconds": CONFIG.long_video_sample_interval_seconds,
            "window_seconds": CONFIG.long_video_sample_window_seconds,
            "sample_fps": CONFIG.long_video_sample_fps,
        },
        "criteria": get_behavior_measurement_criteria(
            DEFAULT_TRANSITION_SECONDS,
        ),
        "limitations": [
            "ไม่ใช้การตรวจใบหน้า การระบุตัวบุคคล เสียง หรือเนื้อหาบนหน้าจอ",
            "ไม่ตรวจสถานะลืมตาหรือหลับตา การหลับอนุมานจากศีรษะและลำตัวเท่านั้น",
            "ค่า confidence เป็นสัดส่วนคะแนนจากกฎ ไม่ใช่ความน่าจะเป็นที่ผ่านการสอบเทียบ",
            "มุมกล้อง แสง ความละเอียด การบังกัน และตำแหน่งโต๊ะมีผลต่อผลลัพธ์",
        ],
    }


def _get_session_tracker(lab_id, cam_id):
    with state_lock:
        return session_trackers.get((lab_id, cam_id))


def _session_tracker_items(session_id):
    with state_lock:
        return [
            (cam_id, tracker)
            for (lab_id, cam_id), tracker in session_trackers.items()
            if lab_id == session_id and tracker is not None
        ]


def _draw_track_labels(frame, detections):
    if frame is None:
        return frame
    for detection in detections:
        bbox = detection.get("bbox")
        track_id = detection.get("track_id")
        if not bbox or track_id is None:
            continue
        x1, y1, _, _ = map(int, bbox)
        label = (
            f"ID {track_id} | "
            f"{get_behavior_label_en(detection.get('behavior', 'unknown'))}"
        )
        (text_width, text_height), _ = cv2.getTextSize(
            label,
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            1,
        )
        label_y = max(text_height + 4, y1 - 6)
        cv2.rectangle(
            frame,
            (x1, label_y - text_height - 5),
            (x1 + text_width + 6, label_y + 3),
            (35, 35, 35),
            cv2.FILLED,
        )
        cv2.putText(
            frame,
            label,
            (x1 + 3, label_y),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (255, 255, 255),
            1,
        )
    return frame


def _draw_count_frame(frame, detections):
    if frame is None:
        return frame
    result = frame.copy()
    for detection in detections:
        bbox = detection.get("bbox")
        if not bbox:
            continue
        x1, y1, x2, y2 = map(int, bbox)
        cv2.rectangle(result, (x1, y1), (x2, y2), (37, 99, 235), 2)
        track_id = detection.get("track_id")
        label = f"ID {track_id}" if track_id is not None else "Person"
        cv2.putText(
            result,
            label,
            (x1, max(18, y1 - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (37, 99, 235),
            2,
        )

    height, width = result.shape[:2]
    cv2.rectangle(
        result,
        (0, height - 32),
        (width, height),
        (30, 30, 30),
        cv2.FILLED,
    )
    cv2.putText(
        result,
        f"People detected: {len(detections)}",
        (8, height - 10),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.6,
        (220, 220, 220),
        1,
    )
    return result


def _persist_tracking(lab_id, cam_id, force=False, full=False):
    key = (lab_id, cam_id)
    tracker = _get_session_tracker(lab_id, cam_id)
    if tracker is None:
        return

    now = time.monotonic()
    with state_lock:
        last_write = tracking_last_persisted.get(key, 0)
        if (
            not force
            and now - last_write < CONFIG.tracking_db_write_interval
        ):
            return
        tracking_last_persisted[key] = now

    try:
        session_database.sync_tracking(
            lab_id,
            tracker.persistence_snapshot(recent_only=not full),
        )
    except Exception as error:
        print(f"Tracking database write failed for {lab_id}/{cam_id}: {error}")


def _evidence_url(session_id, filename):
    return (
        f"/api/evidence/{quote(str(session_id), safe='')}/"
        f"{quote(str(filename), safe='')}"
    )


def _with_evidence_urls(session_id, report):
    for collection_name in ("evidence", "representative_evidence"):
        for item in report.get(collection_name, []):
            item["url"] = _evidence_url(
                session_id,
                item.get("filename", ""),
            )
            if item.get("thumbnail_filename"):
                item["thumbnail_url"] = _evidence_url(session_id, item["thumbnail_filename"])
    return report


def _capture_evidence(lab_id, cam_id, frame, detections, timestamp):
    if not CONFIG.evidence_enabled or frame is None:
        return

    source_key = (lab_id, cam_id)
    with state_lock:
        saved_keys = evidence_saved_keys.setdefault(source_key, set())
        event_counts = evidence_event_counts.setdefault(source_key, {})

    pending = []
    for detection in detections:
        track_id = detection.get("track_id")
        event_index = detection.get("event_index")
        behavior = detection.get("behavior", "unknown")
        if track_id is None:
            continue

        candidates = []
        if detection.get("is_new_track"):
            candidates.append(("reference", "reference", None, detection.get("bbox"), False))
        if detection.get("portrait_bbox"):
            candidates.append(("portrait", "reference", None, detection["portrait_bbox"], True))
        if (
            detection.get("event_started")
            and behavior in EVIDENCE_BEHAVIORS
            and event_counts.get(track_id, 0)
            < CONFIG.max_evidence_per_track
        ):
            candidates.append((
                f"event:{event_index}",
                "event",
                event_index,
                detection.get("bbox"),
                False,
            ))

        for evidence_key, kind, evidence_event_index, crop_bbox, portrait in candidates:
            unique_key = (int(track_id), evidence_key)
            if unique_key in saved_keys:
                continue
            try:
                result = evidence_store.save_crop(
                    session_id=lab_id,
                    track_id=track_id,
                    kind="portrait" if portrait else kind,
                    event_index=evidence_event_index,
                    behavior=behavior,
                    captured_seconds=timestamp,
                    frame=frame,
                    bbox=crop_bbox,
                    square_size=320 if portrait else None,
                )
            except Exception as error:
                print(
                    f"Evidence image write failed for "
                    f"{lab_id}/ID {track_id}: {error}",
                )
                continue
            if result is None:
                continue
            pending.append({
                "track_id": int(track_id),
                "evidence_key": evidence_key,
                "event_index": evidence_event_index,
                "kind": kind,
                "behavior": behavior,
                "captured_seconds": timestamp,
                **result,
            })

    if not pending:
        return

    _persist_tracking(lab_id, cam_id, force=True)
    for item in pending:
        try:
            session_database.add_evidence(lab_id, **item)
        except Exception as error:
            path = evidence_store.resolve_file(lab_id, item["filename"])
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
            print(
                f"Evidence database write failed for "
                f"{lab_id}/ID {item['track_id']}: {error}",
            )
            continue

        unique_key = (item["track_id"], item["evidence_key"])
        with state_lock:
            evidence_saved_keys.setdefault(source_key, set()).add(unique_key)
            if item["kind"] == "event":
                counts = evidence_event_counts.setdefault(source_key, {})
                counts[item["track_id"]] = counts.get(item["track_id"], 0) + 1


def _finalize_tracking(lab_id, cam_id, timestamp=None, status="completed"):
    key = (lab_id, cam_id)
    tracker = _get_session_tracker(lab_id, cam_id)
    if tracker is None:
        return False
    try:
        source_state = source_states.get(key, {})
        if source_state.get("processing_mode") != "sampled":
            analysis = _get_cached(lab_id, cam_id)
            if analysis and analysis.get("summary") is not None:
                source = video_sources.get(key)
                observed = (
                    timestamp if isinstance(source, str) or source_state.get("capture_transport") == "browser"
                    else max(0, time.monotonic() - source_state.get(
                        "started_monotonic", time.monotonic(),
                    ))
                )
                with state_lock:
                    history = stats_history.get(lab_id, [])
                    last = history[-1].get("observation_seconds", -1) if history else -1
                if observed is not None and observed - last >= 1:
                    record_stats(
                        lab_id, analysis,
                        video_position_seconds=observed if isinstance(source, str) else None,
                        observation_seconds=observed,
                    )
        snapshot = tracker.finalize(timestamp)
        session_database.sync_tracking(lab_id, snapshot)
        source = video_sources.get(key)
        source_state = source_states.get(key, {})
        video_duration = (
            source_state.get("duration_seconds") or timestamp
            if status == "completed" else timestamp
        )
        if source_state.get("capture_transport") == "browser" and not save_stats():
            raise OSError("Unable to save camera statistics")
        session_database.finish_session(
            lab_id,
            duration_seconds=video_duration if isinstance(source, str) else None,
            status=status,
        )
        if status == "completed":
            _schedule_archive(lab_id)
        return True
    except Exception as error:
        print(f"Tracking finalization failed for {lab_id}/{cam_id}: {error}")
        return False
    finally:
        with state_lock:
            tracking_last_persisted.pop(key, None)


def _schedule_archive(session_id):
    if supabase_archive is None:
        return
    metadata = session_database.get_session(session_id)
    if not metadata or not metadata.get("owner_id"):
        return
    with state_lock:
        if archive_states.get(session_id) in {"syncing", "synced"}:
            return
        archive_states[session_id] = "syncing"

    def archive():
        try:
            supabase_archive.archive_report(
                metadata["owner_id"],
                _build_export_data(session_id),
                evidence_store,
                session_database.archive_rows(session_id),
            )
        except Exception as error:
            with state_lock:
                archive_states[session_id] = "failed"
            print(f"Archive failed for {session_id}: {error}")
        else:
            with state_lock:
                archive_states[session_id] = "synced"

    threading.Thread(target=archive, daemon=True).start()


def _apply_tracking(
    lab_id,
    cam_id,
    analysis,
    timestamp=None,
    original_frame=None,
):
    tracker = _get_session_tracker(lab_id, cam_id)
    if tracker is None:
        return analysis

    tracking = tracker.update(analysis.get("behaviors", []), timestamp)
    detections = tracking["detections"]
    summary = {key: 0 for key in BEHAVIOR_KEYS}
    for detection in detections:
        behavior = detection.get("behavior", "unknown")
        summary[behavior if behavior in summary else "unknown"] += 1

    total_people = len(detections)
    attentive_people = summary["attentive"] + summary["hand_raised"]
    analysis["behaviors"] = detections
    analysis["track_summaries"] = tracking["active_tracks"]
    analysis["tracking_timestamp_seconds"] = tracking["timestamp_seconds"]
    analysis["summary"] = summary
    analysis["total_people"] = total_people
    analysis["attention_rate"] = round(
        (attentive_people / total_people) * 100,
        1,
    ) if total_people else 0
    analysis["annotated_frame"] = _draw_track_labels(
        analysis.get("annotated_frame"),
        detections,
    )
    _capture_evidence(
        lab_id,
        cam_id,
        original_frame,
        detections,
        tracking["timestamp_seconds"],
    )
    _persist_tracking(lab_id, cam_id)
    return analysis


def _maybe_record_realtime_stats(lab_id, cam_id, analysis, observation_time=None):
    key = (lab_id, cam_id)
    with state_lock:
        source_state = source_states.get(key, {})
        if source_state.get("processing_mode") == "sampled":
            return
        now = time.monotonic()
        started_monotonic = source_state.get("started_monotonic", now)
        if observation_time is not None:
            now = started_monotonic + observation_time
        interval = source_state.get(
            "analysis_interval_seconds", CONFIG.realtime_stats_interval,
        )
        if now - stats_last_recorded.get(key, 0) < interval:
            return
        stats_last_recorded[key] = now
        is_video = source_state.get("source_type") == "video"
    position = _source_observation_time(lab_id, cam_id) if is_video else None
    record_stats(
        lab_id,
        analysis,
        video_position_seconds=position,
        observation_seconds=(
            position if is_video else (observation_time if observation_time is not None else max(0, now - started_monotonic))
        ),
    )


def _capture_sampled_video(key, buf, cap, metadata):
    lab_id, cam_id = key
    source_fps = float(metadata.get("fps") or cap.get(cv2.CAP_PROP_FPS) or 30)
    if not math.isfinite(source_fps) or source_fps <= 0:
        source_fps = 30
    windows = list(iter_sample_windows(
        metadata["duration_seconds"],
        metadata["sample_interval_seconds"],
        metadata["sample_window_seconds"],
        metadata["sample_fps"],
    ))
    total_samples = sum(len(sample_times) for _, sample_times in windows)
    processed_samples = 0

    for window_index, (window_start, sample_times) in enumerate(windows, start=1):
        if not _capture_is_current(key, buf):
            return

        window_analyses = []
        latest_analysis = None
        seek_ok = cap.set(cv2.CAP_PROP_POS_MSEC, window_start * 1000)
        if not seek_ok and window_start > 0:
            print(f"⚠️ ข้ามช่วงวิดีโอที่ seek ไม่สำเร็จ: {format_video_time(window_start)}")
            continue

        for sample_time, frames_to_grab in iter_sequential_decode_steps(
            sample_times,
            source_fps,
        ):
            if not _capture_is_current(key, buf):
                return

            grab_ok = True
            for _ in range(frames_to_grab):
                if not cap.grab():
                    grab_ok = False
                    break
            if not grab_ok:
                break

            ok, frame = cap.read()
            if not ok or frame is None:
                break

            analysis = _apply_tracking(
                lab_id,
                cam_id,
                _analyze_frame_with_context(buf, frame, sample_time),
                sample_time,
                frame,
            )
            if not _capture_is_current(key, buf):
                return

            latest_analysis = analysis
            window_analyses.append({
                "total_people": analysis["total_people"],
                "summary": analysis["summary"],
                "annotated_frame": None,
            })
            processed_samples += 1
            _store_buffer_frame(
                buf,
                frame,
                analysis.get("annotated_frame"),
                sample_time,
            )
            _set_cached(lab_id, cam_id, analysis)
            _set_source_state(
                key,
                position_seconds=round(sample_time, 1),
                progress_percent=round(
                    (processed_samples / total_samples) * 100,
                    1,
                ) if total_samples else 100,
                processed_samples=processed_samples,
                total_samples=total_samples,
            )

        aggregate = aggregate_analyses(window_analyses)
        if aggregate is not None:
            aggregate["behaviors"] = (
                latest_analysis.get("behaviors", [])
                if latest_analysis
                else []
            )
            aggregate["track_summaries"] = (
                latest_analysis.get("track_summaries", [])
                if latest_analysis
                else []
            )
            aggregate["annotated_frame"] = _get_buffer_frame(
                lab_id,
                cam_id,
                "annotated_frame",
            )
            _set_cached(lab_id, cam_id, aggregate)
            record_stats(
                lab_id,
                aggregate,
                time_label=format_video_time(window_start),
                video_position_seconds=round(window_start, 1),
                observation_seconds=round(window_start, 1),
            )

        _set_source_state(
            key,
            processed_windows=window_index,
            total_windows=len(windows),
        )

    if not _capture_is_current(key, buf):
        return

    buf["running"] = False
    buf["ended"] = True
    _finalize_tracking(
        lab_id,
        cam_id,
        metadata["duration_seconds"],
    )
    _set_source_state(
        key,
        active=False,
        ended=True,
        error=None,
        progress_percent=100,
        position_seconds=metadata["duration_seconds"],
        ended_at=_now_str(),
    )


def _capture_loop(key, metadata):
    """Background thread อ่าน frame ต่อเนื่องจาก VideoCapture"""
    buf = frame_buffers[key]
    src = video_sources.get(key)
    cap = cv2.VideoCapture(src)
    is_file = isinstance(src, str)
    if not cap.isOpened():
        print(f"⚠️  VideoCapture เปิดไม่ได้: {src}")
        buf["running"] = False
        _set_source_state(
            key,
            active=False,
            ended=False,
            error=f"Unable to open source: {src}",
            ended_at=_now_str(),
        )
        return
    print(f"🎥 เปิด {'วิดีโอ' if is_file else 'เว็บแคม'} {key} → {src}")
    if metadata.get("processing_mode") == "sampled":
        try:
            _capture_sampled_video(key, buf, cap, metadata)
        except Exception as e:
            if frame_buffers.get(key) is buf:
                buf["running"] = False
                _set_source_state(
                    key,
                    active=False,
                    ended=False,
                    error=f"Long video analysis failed: {e}",
                    ended_at=_now_str(),
                )
            print(f"⚠️ วิเคราะห์คลิปยาวไม่สำเร็จ {key}: {e}")
        finally:
            cap.release()
        print(f"🛑 ปิดวิดีโอ {key}")
        return

    while buf["running"]:
        ok, frame = cap.read()
        if not ok:
            if is_file:
                buf["running"] = False
                buf["ended"] = True
                break
            else:
                time.sleep(0.05)
                continue
        if ok and frame is not None:
            position_seconds = (
                (cap.get(cv2.CAP_PROP_POS_MSEC) or 0) / 1000
                if is_file
                else None
            )
            _store_buffer_frame(
                buf,
                frame,
                position_seconds=position_seconds,
            )
        time.sleep(0.033)  # ~30 FPS max
    cap.release()
    analysis_thread = buf.get("analysis_thread")
    if (
        analysis_thread
        and analysis_thread is not threading.current_thread()
        and analysis_thread.is_alive()
    ):
        analysis_thread.join(timeout=10.0)
    if is_file and buf.get("ended"):
        _finalize_tracking(
            key[0],
            key[1],
            buf.get("position_seconds"),
        )
        _set_source_state(
            key,
            active=False,
            ended=True,
            error=None,
            ended_at=_now_str(),
        )
    print(f"🛑 ปิด {'วิดีโอ' if is_file else 'เว็บแคม'} {key}")


def _realtime_analysis_loop(key):
    lab_id, cam_id = key
    buf = frame_buffers.get(key)
    if not buf:
        return

    interval = 1.0 / max(1, CONFIG.annotated_stream_fps)
    browser_camera = buf.get("browser_camera") is not None
    last_token = -1
    while _capture_is_current(key, buf):
        started = time.monotonic()
        with buf["lock"]:
            frame_token = buf["frame_token"]
            frame = buf["frame"].copy() if buf["frame"] is not None else None
            position_seconds = float(buf.get("position_seconds") or 0)

        if frame is None or frame_token == last_token:
            time.sleep(min(0.05, interval))
            continue

        try:
            has_frame_time = browser_camera or isinstance(video_sources.get(key), str)
            frame_time = position_seconds if has_frame_time else None
            analyzed_frame = _analyze_frame_with_context(buf, frame, frame_time)
            if browser_camera and not _capture_is_current(key, buf):
                return
            analysis = _apply_tracking(
                lab_id,
                cam_id,
                analyzed_frame,
                frame_time,
                frame,
            )
            if browser_camera:
                buf["last_analyzed_position"] = position_seconds
            count_frame = _draw_count_frame(
                frame,
                analysis.get("behaviors", []),
            )
            with buf["lock"]:
                if frame_buffers.get(key) is not buf:
                    return
                buf["annotated_frame"] = analysis.get("annotated_frame")
                buf["count_frame"] = count_frame
                buf["analysis_token"] = frame_token
            _set_cached(lab_id, cam_id, analysis)
            if browser_camera:
                _maybe_record_realtime_stats(lab_id, cam_id, analysis, position_seconds)
            else:
                _maybe_record_realtime_stats(lab_id, cam_id, analysis)
            last_token = frame_token
        except Exception as error:
            print(f"⚠️ realtime analysis failed {key}: {error}")

        remaining = interval - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)


def _start_capture(lab_id, cam_id, source, metadata=None, *, browser_camera=None):
    """เริ่ม background thread สำหรับ (lab_id, cam_id)"""
    key = (lab_id, cam_id)
    _stop_capture(lab_id, cam_id)  # หยุด thread เก่าก่อน
    metadata = dict(metadata or {})
    video_sources[key] = source
    buf = {
        "frame": None,
        "annotated_frame": None,
        "count_frame": None,
        "frame_token": 0,
        "analysis_token": -1,
        "context_objects": [],
        "context_marker": None,
        "position_seconds": 0.0,
        "lock": threading.Lock(),
        "running": True,
        "thread": None,
        "analysis_thread": None,
        "ended": False,
    }
    if browser_camera is not None:
        buf.update(browser_camera=browser_camera, last_analyzed_position=0.0)
    frame_buffers[key] = buf
    with state_lock:
        session_trackers[key] = _new_session_tracker(metadata)
        tracking_last_persisted.pop(key, None)
        stats_last_recorded.pop(key, None)
        evidence_saved_keys[key] = set()
        evidence_event_counts[key] = {}
    state = _set_source_state(
        key,
        source=source,
        source_type=_source_type(source),
        active=True,
        ended=False,
        error=None,
        started_at=_now_str(),
        started_monotonic=time.monotonic(),
        ended_at=None,
        progress_percent=0 if metadata.get("processing_mode") == "sampled" else None,
        position_seconds=0 if metadata.get("processing_mode") == "sampled" else None,
        processed_windows=0 if metadata.get("processing_mode") == "sampled" else None,
        **metadata,
    )
    if metadata.get("processing_mode") != "sampled":
        analysis_thread = threading.Thread(
            target=_realtime_analysis_loop,
            args=(key,),
            daemon=True,
        )
        buf["analysis_thread"] = analysis_thread
        analysis_thread.start()
    if browser_camera is None:
        t = threading.Thread(target=_capture_loop, args=(key, metadata), daemon=True)
        buf["thread"] = t
        t.start()
    else:
        threading.Thread(target=_browser_camera_watchdog, args=(key, buf), daemon=True).start()
    return state


def _stop_capture(lab_id, cam_id):
    """หยุด background thread ของ (lab_id, cam_id)"""
    key = (lab_id, cam_id)
    if frame_buffers.get(key, {}).get("browser_camera") is not None:
        return _stop_browser_camera(key, frame_buffers[key], "stopped")
    if key in frame_buffers:
        frame_buffers[key]["running"] = False
        t = frame_buffers[key].get("thread")
        if t and t.is_alive():
            t.join(timeout=2.0)
        analysis_thread = frame_buffers[key].get("analysis_thread")
        if analysis_thread and analysis_thread.is_alive():
            analysis_thread.join(timeout=10.0)
        with state_lock:
            survivors = [worker for worker in (t, analysis_thread) if worker and worker.is_alive()]
            if survivors:
                stopping_workers[key] = survivors
        _finalize_tracking(
            lab_id,
            cam_id,
            frame_buffers[key].get("position_seconds")
            if isinstance(video_sources.get(key), str) else None,
            status=(
                "completed"
                if not isinstance(video_sources.get(key), str)
                or frame_buffers[key].get("ended")
                else "cancelled"
            ),
        )
        del frame_buffers[key]
    video_sources.pop(key, None)
    with state_lock:
        source_states.pop(key, None)
        analysis_cache.pop(key, None)
        # Keep the lock for the round: a waiter may still be about to acquire it.
        session_trackers.pop(key, None)
        tracking_last_persisted.pop(key, None)
        stats_last_recorded.pop(key, None)
        evidence_saved_keys.pop(key, None)
        evidence_event_counts.pop(key, None)
    return True


def _stop_browser_camera(key, buf, reason):
    """Caller holds source_start_lock; keep failed cleanup retryable."""
    if frame_buffers.get(key) is not buf:
        return True
    with buf["lock"]:
        buf["running"] = False
        reason = buf.setdefault("stop_reason", reason)
    ingress_socket = buf["browser_camera"].get("ingress_socket")
    if ingress_socket is not None:
        try:
            ingress_socket.shutdown(socket.SHUT_RD)
        except OSError:
            pass
    _set_source_state(key, active=False, ended=False, stop_reason=reason)
    worker = buf.get("analysis_thread")
    if worker and worker.is_alive():
        worker.join(timeout=10.0)
        if worker.is_alive():
            _set_source_state(key, error="Camera analysis is still stopping; retry saving")
            return False
    status = "completed" if reason == "stopped" else "cancelled"
    if not _finalize_tracking(*key, buf["last_analyzed_position"], status=status):
        _set_source_state(key, error="Unable to save camera round; retry saving")
        return False
    with state_lock:
        frame_buffers.pop(key, None)
        video_sources.pop(key, None)
        analysis_cache.pop(key, None)
        session_trackers.pop(key, None)
        tracking_last_persisted.pop(key, None)
        stats_last_recorded.pop(key, None)
        evidence_saved_keys.pop(key, None)
        evidence_event_counts.pop(key, None)
        _set_source_state(key, active=False, ended=True, error=None, ended_at=_now_str(),
                          terminal_status=status, stop_reason=reason)
    return True


def _browser_camera_watchdog(key, buf):
    while frame_buffers.get(key) is buf:
        time.sleep(0.25)
        camera = buf["browser_camera"]
        with source_start_lock:
            if frame_buffers.get(key) is not buf:
                return
            if not buf["running"]:
                worker = buf.get("analysis_thread")
                if worker and worker.is_alive():
                    continue
                # Retry once after inference finishes; leave storage errors for
                # the explicit stop-and-save action.
                if source_states.get(key, {}).get("error") == "Camera analysis is still stopping; retry saving":
                    _stop_browser_camera(key, buf, buf.get("stop_reason", "disconnected"))
                return
            expired = time.monotonic() - camera["last_received"] >= BROWSER_CAMERA_TIMEOUT
            try:
                login_state, _ = session_database.login_session_status(*camera["login"], _auth_clock())
            except Exception:
                # Do not keep a camera running if its login cannot be checked.
                login_state = "unavailable"
            if expired or login_state != "active":
                if _stop_browser_camera(key, buf, "disconnected" if expired else "login_ended"):
                    return


def _get_buffer_frame(lab_id, cam_id, field="frame"):
    buf = frame_buffers.get((lab_id, cam_id))
    if buf:
        with buf["lock"]:
            f = buf.get(field)
        if f is not None:
            return f.copy()
    return None


def get_live_frame(lab_id, cam_id):
    """คืน frame ล่าสุดจาก buffer หรือ None ถ้าไม่มี live source"""
    return _get_buffer_frame(lab_id, cam_id, "frame")


def _source_observation_time(lab_id, cam_id):
    key = (lab_id, cam_id)
    source = video_sources.get(key)
    if not isinstance(source, str):
        return None
    buf = frame_buffers.get(key)
    if not buf:
        return None
    with buf["lock"]:
        return float(buf.get("position_seconds") or 0)


def _read_frame(lab_id, cam_id):
    """
    อ่าน frame สำหรับ API: live buffer → static image
    คืน (frame, error_tuple_or_None)
    """
    frame = get_live_frame(lab_id, cam_id)
    if frame is not None:
        return frame, None
    # fallback สู่รูปนิ่ง
    image_path = _get_image_path(lab_id, cam_id)
    if not image_path:
        return None, (jsonify({"error": "Image not found"}), 404)
    frame = cv2.imread(image_path)
    if frame is None:
        return None, (jsonify({"error": "Unable to read image"}), 400)
    return frame, None


@contextmanager
def _analysis_lease(lab_id, cam_id):
    # Reserve the inference lock before deletion can snapshot the runtime.
    lock = None
    with source_start_lock:
        if not session_database.deletion_record(lab_id):
            lock = _get_analysis_lock(lab_id, cam_id)
            reserved = lock.acquire(blocking=False)
    if lock is None:
        yield False
        return
    if not reserved:
        lock.acquire()
    try:
        yield not bool(session_database.deletion_record(lab_id))
    finally:
        lock.release()


def _get_or_analyze(lab_id, cam_id, frame=None):
    if session_database.deletion_record(lab_id):
        return None, False, (jsonify({"error": "Analysis session not found"}), 404)
    analysis = _get_cached(lab_id, cam_id)
    if analysis is not None:
        return analysis, False, None

    with state_lock:
        source_state = source_states.get((lab_id, cam_id), {})
    if source_state.get("processing_mode") == "sampled" or source_state.get("capture_transport") == "browser":
        return _empty_analysis(), False, None

    active_buffer = frame_buffers.get((lab_id, cam_id))
    if active_buffer and active_buffer.get("analysis_thread") is not None:
        return _empty_analysis(), False, None

    with _analysis_lease(lab_id, cam_id) as available:
        if not available:
            return None, False, (jsonify({"error": "Analysis session not found"}), 404)
        analysis = _get_cached(lab_id, cam_id)
        if analysis is not None:
            return analysis, False, None

        if frame is None:
            frame, err = _read_frame(lab_id, cam_id)
            if err:
                return None, False, err

        analysis = _apply_tracking(
            lab_id,
            cam_id,
            _analyze_frame_with_context(
                active_buffer,
                frame,
                _source_observation_time(lab_id, cam_id),
            ),
            _source_observation_time(lab_id, cam_id),
            frame,
        )
        _set_cached(lab_id, cam_id, analysis)
        _maybe_record_realtime_stats(lab_id, cam_id, analysis)
        return analysis, True, None


def _sampled_stream_frame(lab_id, cam_id, frame, mode):
    key = (lab_id, cam_id)
    buf = frame_buffers.get(key)
    if not buf:
        return frame

    if mode == "behavior":
        annotated_frame = _get_buffer_frame(lab_id, cam_id, "annotated_frame")
        return annotated_frame if annotated_frame is not None else frame

    analysis = _get_cached(lab_id, cam_id) or _empty_analysis()
    return _draw_count_frame(frame, analysis.get("behaviors", []))


def _push_alert_unlocked(lab_id, alert_type, message):
    if session_database.deletion_record(lab_id):
        return
    _alert_id_ctr[0] += 1
    alerts_list.append({
        "id":      _alert_id_ctr[0],
        "time":    datetime.now().strftime("%H:%M:%S"),
        "lab_id":  lab_id,
        "type":    alert_type,
        "message": message,
    })
    if len(alerts_list) > 50:
        alerts_list.pop(0)


def _set_session_name(lab_id, name):
    clean_name = str(name or "").strip()
    if clean_name:
        session_names[lab_id] = clean_name[:80]
    else:
        session_names.setdefault(lab_id, lab_id)


def _session_label(lab_id):
    return session_names.get(lab_id) or lab_id


def push_alert(lab_id, alert_type, message):
    with state_lock:
        _push_alert_unlocked(lab_id, alert_type, message)


def save_stats():
    """บันทึก stats_history และ activity_log ลง disk"""
    os.makedirs(CONFIG.data_dir, exist_ok=True)
    try:
        with state_lock:
            deleted = session_database.deletion_keys()
            payload = {
                "stats_history": {k: list(v) for k, v in stats_history.items() if deletion_key(k) not in deleted},
                "activity_log":  {k: list(v) for k, v in activity_log.items() if deletion_key(k) not in deleted},
                "session_names": {k: v for k, v in session_names.items() if deletion_key(k) not in deleted},
            }
            temporary = CONFIG.stats_file + ".tmp"
            with open(temporary, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(temporary, CONFIG.stats_file)
        return True
    except Exception as e:
        print(f"⚠️ บันทึกข้อมูลล้มเหลว: {e}")
        return False


def load_stats():
    """โหลดข้อมูลเดิมจาก disk เมื่อ server เริ่ม"""
    if not os.path.exists(CONFIG.stats_file):
        return
    try:
        with open(CONFIG.stats_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        deleted = session_database.deletion_keys()
        data = {key: {session_id: value for session_id, value in values.items() if deletion_key(session_id) not in deleted}
                for key, values in data.items() if isinstance(values, dict)}
        with state_lock:
            for lab_id, items in data.get("stats_history", {}).items():
                stats_history[lab_id] = deque(
                    items,
                    maxlen=CONFIG.max_history,
                )
            for lab_id, items in data.get("activity_log", {}).items():
                activity_log[lab_id] = deque(items, maxlen=20)
            session_names.update(data.get("session_names", {}))
            for lab_id in stats_history:
                activity_log.setdefault(lab_id, deque(maxlen=20))
                session_names.setdefault(lab_id, lab_id)
        print(f"📂 โหลดข้อมูลเดิม: {list(data.get('stats_history', {}).keys())}")
    except Exception as e:
        print(f"⚠️ โหลดข้อมูลเดิมล้มเหลว: {e}")


# ✅ API 1: ส่งเฟรมภาพพร้อมกรอบตรวจจับ
@app.route("/api/frame/<lab_id>/<int:cam_id>")
def get_lab_frame(lab_id, cam_id):
    frame = _get_buffer_frame(lab_id, cam_id, "count_frame")
    if frame is None:
        frame, err = _read_frame(lab_id, cam_id)
    else:
        err = None
    if err:
        return err

    _, buffer = cv2.imencode(".jpg", frame)
    return Response(buffer.tobytes(), mimetype="image/jpeg")


# ✅ API 2: ส่งข้อมูลการตรวจจับ (จำนวนคน, ความมั่นใจเฉลี่ย)
@app.route("/api/data/<lab_id>/<int:cam_id>")
def get_lab_data(lab_id, cam_id):
    with state_lock:
        source_state = source_states.get((lab_id, cam_id), {})
    analysis, _, err = _get_or_analyze(lab_id, cam_id)
    if err:
        return err
    behaviors = analysis.get("behaviors", [])
    confidences = [
        float(item.get("detection_confidence") or 0)
        for item in behaviors
    ]
    people_count = int(analysis.get("total_people") or 0)

    return jsonify({
        "lab_id": lab_id,
        "camera_id": cam_id,
        "num_people": people_count,
        "avg_confidence": round(
            sum(confidences) / len(confidences),
            2,
        ) if confidences else 0,
        "detected_objects": people_count,
        "processing_mode": source_state.get("processing_mode", "realtime"),
    })


# ✅ API 3: วิเคราะห์พฤติกรรมนักศึกษา (Pose Estimation)
@app.route("/api/behavior/<lab_id>/<int:cam_id>")
def get_behavior_analysis(lab_id, cam_id):
    analysis, created, err = _get_or_analyze(lab_id, cam_id)
    if err:
        return err
    if created:
        print(f"🧠 [{lab_id}/{cam_id}] {analysis['summary']} | Attention: {analysis['attention_rate']}%")

    return jsonify({
        "lab_id": lab_id,
        "camera_id": cam_id,
        "total_people": analysis["total_people"],
        "attention_rate": analysis["attention_rate"],
        "summary": analysis["summary"],
        "tracks": analysis.get("track_summaries", []),
        "behaviors": [
            {
                "behavior": b["behavior"],
                "behavior_th": get_behavior_label_th(b["behavior"]),
                "raw_behavior": b.get("raw_behavior", b["behavior"]),
                "confidence": b["confidence"],
                "track_id": b.get("track_id"),
                "bbox": b.get("bbox"),
                "track_attention_rate": b.get("track_attention_rate", 0),
            } for b in analysis.get("behaviors", [])
        ]
    })


@app.route("/api/sessions/<session_id>/tracks")
def get_session_tracks(session_id):
    try:
        period_seconds = int(request.args.get("period_seconds", 3600))
    except ValueError:
        period_seconds = 3600
    for cam_id, _tracker in _session_tracker_items(session_id):
        _persist_tracking(session_id, cam_id, force=True)
    return jsonify(
        _with_evidence_urls(
            session_id,
            session_database.tracking_report(
                session_id,
                period_seconds=period_seconds,
            ),
        ),
    )


@app.get("/api/sessions")
def list_analysis_sessions():
    owner_id = (
        (session.get("auth_user") or {}).get("id")
        if CONFIG.auth_enabled else None
    )
    local = session_database.list_sessions(owner_id)
    qualified_rates = (
        session_database.qualified_attention_rates(owner_id)
        if any(item.get("report_policy") for item in local) else {}
    )
    with state_lock:
        histories = {item["id"]: list(stats_history.get(item["id"], [])) for item in local}
    combined = {}
    for item in local:
        summary = summarize_report_history(histories[item["id"]])
        if item.get("report_policy"):
            summary["avg_attention_rate"] = qualified_rates.get(item["id"])
        has_records = summary["total_records"] > 0
        combined[item["id"]] = {
            **item,
            "storage": "local",
            "report_total_people": summary["report_total_people"] if has_records else None,
            "avg_attention_rate": summary["avg_attention_rate"] if has_records or item.get("report_policy") else None,
        }
    archive_error = None
    if supabase_archive is not None and owner_id:
        try:
            remote = supabase_archive.list_sessions(owner_id)
            for item in remote:
                if item["id"] not in combined:
                    combined[item["id"]] = {
                        **item,
                        "recording_ended_at": item.get("ended_at"),
                        "storage": "supabase",
                    }
                else:
                    combined[item["id"]].update({
                        "storage": "supabase",
                        "report_total_people": item.get("report_total_people"),
                        "avg_attention_rate": item.get("avg_attention_rate"),
                    })
            remote_ids = {item["id"] for item in remote}
            for item in local:
                if item["status"] == "completed" and item["id"] not in remote_ids:
                    _schedule_archive(item["id"])
        except ArchiveError:
            archive_error = "Supabase archive is unavailable"
    for item in combined.values():
        reason = _session_delete_block_reason(item["id"])
        item.update({"can_delete": reason is None, "delete_block_reason": reason})
    return _no_store(jsonify({
        "sessions": sorted(
            combined.values(),
            key=lambda item: item.get("recording_started_at") or "",
            reverse=True,
        ),
        "archive_enabled": supabase_archive is not None,
        "archive_error": archive_error,
    }))


def _session_delete_block_reason(session_id):
    if CONFIG.archive_enabled or supabase_archive is not None:
        return "cloud_archive"
    with state_lock:
        for key, workers in list(stopping_workers.items()):
            alive = [worker for worker in workers if worker.is_alive()]
            if alive:
                stopping_workers[key] = alive
                if key[0] == session_id:
                    return "running"
            else:
                stopping_workers.pop(key, None)
        for key, buf in frame_buffers.items():
            if key[0] != session_id:
                continue
            if (buf.get("running") and not buf.get("ended")) or any(
                    worker and worker.is_alive() for worker in (buf.get("thread"), buf.get("analysis_thread"))):
                return "running"
        for key in video_sources:
            if key[0] == session_id:
                status = source_states.get(key, {})
                if not status.get("ended") or status.get("error"):
                    return "running"
        if any(key[0] == session_id and lock.locked() for key, lock in analysis_locks.items()):
            return "running"
    return None


def _discard_deleted_session_state(session_id):
    for mapping in (video_sources, source_states, frame_buffers, analysis_cache, analysis_locks,
                    session_trackers, tracking_last_persisted, stats_last_recorded,
                    evidence_saved_keys, evidence_event_counts, stopping_workers):
        for key in list(mapping):
            if key[0] == session_id:
                mapping.pop(key, None)
    for mapping in (stats_history, activity_log, session_names, archive_states):
        mapping.pop(session_id, None)
    alerts_list[:] = [alert for alert in alerts_list if alert["lab_id"] != session_id]


@app.delete("/api/sessions/<session_id>")
@_serialize_local_changes
def delete_analysis_session(session_id):
    owner_id = (session.get("auth_user") or {}).get("id") if CONFIG.auth_enabled else None
    with source_start_lock, ExitStack() as acquired:
        if blocked := _recheck_local_login():
            return blocked
        stored = session_database.get_session(session_id)
        previous = session_database.deletion_record(session_id)
        if (previous and previous["owner_key"] != deletion_key(owner_id)) or (
                not previous and (stored is None or stored.get("owner_id") != owner_id)):
            return _no_store(jsonify({"error": "Analysis session not found"})), 404
        reason = _session_delete_block_reason(session_id)
        if reason:
            return _no_store(jsonify({"error": "Stop analysis before deleting" if reason == "running"
                                     else "Deletion is available only with cloud archive disabled", "reason": reason})), 409
        with state_lock:
            locks = [lock for key, lock in analysis_locks.items() if key[0] == session_id]
        for lock in locks:
            if not lock.acquire(blocking=False):
                return _no_store(jsonify({"error": "Analysis is still running", "reason": "running"})), 409
            acquired.callback(lock.release)
        stage = "journal"
        try:
            session_database.begin_session_deletion(session_id, owner_id)
            stage = "evidence"
            evidence_store.clear_session(session_id)
            stage = "statistics"
            with state_lock:
                _discard_deleted_session_state(session_id)
                if not save_stats():
                    raise OSError("Unable to save analysis history")
            stage = "database"
            session_database.complete_session_deletion(session_id, owner_id)
        except LookupError:
            return _no_store(jsonify({"error": "Analysis session not found"})), 404
        except Exception as error:
            app.logger.error("Session deletion failed at %s (%s)", stage, type(error).__name__)
            return _no_store(jsonify({"error": "Deletion could not finish. Retry deleting this round.",
                                     "reason": "cleanup_pending"})), 500
    return _no_store(jsonify({"ok": True, "session_id": session_id}))


@app.route("/api/evidence/<session_id>/<path:filename>")
def get_evidence_image(session_id, filename):
    if not CONFIG.auth_enabled:
        blocked = _require_local_source_access()
        if blocked:
            return blocked

    path = evidence_store.resolve_file(session_id, filename)
    if CONFIG.auth_enabled and not _owns_local_session(session_id):
        path = None
    if path is not None and os.path.isfile(path):
        return _no_store(send_from_directory(
            evidence_store.session_directory(session_id),
            filename,
            mimetype="image/jpeg",
            conditional=True,
            max_age=0,
        ))
    owner_id = (session.get("auth_user") or {}).get("id")
    if supabase_archive is not None and owner_id:
        try:
            image_data = supabase_archive.get_evidence(
                owner_id, session_id, filename,
            )
        except ArchiveError:
            return jsonify({"error": "Archive is unavailable"}), 503
        if image_data is not None:
            return _no_store(Response(image_data, mimetype="image/jpeg"))
    return jsonify({"error": "Evidence image not found"}), 404


# ✅ API 4: ส่งภาพพร้อม behavior annotation
@app.route("/api/behavior-frame/<lab_id>/<int:cam_id>")
def get_behavior_frame(lab_id, cam_id):
    frame, err = _read_frame(lab_id, cam_id)
    if err:
        return err

    analysis, _, err = _get_or_analyze(lab_id, cam_id, frame)
    if err:
        return err

    annotated_frame = analysis.get("annotated_frame")
    if annotated_frame is None:
        annotated_frame = frame
    _, buffer = cv2.imencode(".jpg", annotated_frame)
    return Response(buffer.tobytes(), mimetype="image/jpeg")


# ✅ API 5: ดึงข้อมูลสถิติย้อนหลังสำหรับกราฟ
@app.route("/api/stats/<lab_id>")
def get_stats_history(lab_id):
    with state_lock:
        history = list(stats_history.get(lab_id, []))

    if not history:
        return jsonify({
            "lab_id": lab_id,
            "session_name": _session_label(lab_id),
            "history": [],
            "labels": []
        })

    labels = [item["time"] for item in history]
    attention_rates = [item["attention_rate"] for item in history]
    people_counts = [item["total_people"] for item in history]
    
    # สถิติพฤติกรรมล่าสุด
    latest = history[-1] if history else None
    
    return jsonify({
        "lab_id": lab_id,
        "session_name": _session_label(lab_id),
        "labels": labels,
        "attention_rates": attention_rates,
        "people_counts": people_counts,
        "latest_summary": latest["summary"] if latest else None
    })


# ✅ API 6: ดึง Activity Log
@app.route("/api/activities/<lab_id>")
def get_activities(lab_id):
    with state_lock:
        activities = list(activity_log.get(lab_id, []))

    if not activities:
        return jsonify({
            "lab_id": lab_id,
            "session_name": _session_label(lab_id),
            "activities": [],
        })
    
    return jsonify({
        "lab_id": lab_id,
        "session_name": _session_label(lab_id),
        "activities": activities
    })


# 📝 ฟังก์ชันบันทึกสถิติ (เรียกครั้งเดียวต่อ cache miss)
def record_stats(
    lab_id, analysis, time_label=None, video_position_seconds=None,
    observation_seconds=None,
):
    now = datetime.now()
    time_str = time_label or now.strftime("%H:%M:%S")

    summary      = analysis["summary"]
    sleeping     = summary.get("sleeping", 0)
    phone_use    = summary.get("phone_use", 0)

    with state_lock:
        if session_database.deletion_record(lab_id):
            return
        session_label = _session_label(lab_id)
        if lab_id not in stats_history:
            stats_history[lab_id] = deque(maxlen=CONFIG.max_history)
        if lab_id not in activity_log:
            activity_log[lab_id] = deque(maxlen=20)

        history_item = {
            "time": time_str,
            "attention_rate": analysis["attention_rate"],
            "total_people": analysis["total_people"],
            "max_people": analysis.get(
                "max_people",
                analysis["total_people"],
            ),
            "summary": analysis["summary"],
            "peak_summary": analysis.get(
                "peak_summary",
                analysis["summary"],
            ),
        }
        if video_position_seconds is not None:
            history_item.update({
                "video_position_seconds": video_position_seconds,
                "sampled_frames": analysis.get("sampled_frames", 0),
            })
        if observation_seconds is not None:
            history_item["observation_seconds"] = round(
                max(0, float(observation_seconds)), 3,
            )
        stats_history[lab_id].append(history_item)

        # • แจ้งเตือนนักศึกษาหลับ
        if sleeping > 0:
            msg = f"รอบวิเคราะห์ {session_label}: ตรวจพบท่าเข้าข่ายหลับ {sleeping} คน"
            activity_log[lab_id].appendleft({"time": time_str, "type": "warning", "message": msg})
            _push_alert_unlocked(lab_id, "warning", msg)

        # • แจ้งเตือนความตั้งใจต่ำ
        if analysis["attention_rate"] < 50 and analysis["total_people"] > 0:
            msg = f"รอบวิเคราะห์ {session_label}: ความตั้งใจต่ำ ({analysis['attention_rate']}%)"
            activity_log[lab_id].appendleft({"time": time_str, "type": "alert", "message": msg})
            _push_alert_unlocked(lab_id, "alert", msg)

        # • แจ้งเตือนเมื่อ object detector ยืนยันโทรศัพท์
        if phone_use > 0:
            msg = f"รอบวิเคราะห์ {session_label}: ตรวจพบการใช้โทรศัพท์ {phone_use} คน"
            _push_alert_unlocked(lab_id, "info", msg)

    # • บันทึกลง disk
    save_stats()


# ✅ API 7: ส่งออกข้อมูลรายงานแบบครบถ้วน
def _build_export_data(lab_id):
    with state_lock:
        history = list(stats_history.get(lab_id, []))
        activities = list(activity_log.get(lab_id, []))

    report_summary = summarize_report_history(history)
    for cam_id, _tracker in _session_tracker_items(lab_id):
        _persist_tracking(lab_id, cam_id, force=True)
    tracking_report = _with_evidence_urls(
        lab_id,
        session_database.tracking_report(
            lab_id,
            period_seconds=300,
        ),
    )
    periods = build_report_periods(
        history,
        period_seconds=300,
        recording_start=(tracking_report.get("session") or {}).get(
            "recording_started_at"
        ),
    )
    methodology = _analysis_methodology()
    session_interval = (tracking_report.get("session") or {}).get(
        "analysis_interval_seconds"
    )
    if session_interval:
        methodology["realtime_summary_interval_seconds"] = session_interval
        methodology["long_video_sampling"]["interval_seconds"] = session_interval

    result = {
        "lab_id": lab_id,
        "session_name": (
            (tracking_report.get("session") or {}).get("name")
            or _session_label(lab_id)
        ),
        "export_time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "summary": report_summary,
        "period_seconds": 300 if periods else None,
        "periods": periods,
        "tracking": tracking_report,
        "analysis_methodology": methodology,
        "history": history,
        "activities": activities
    }
    policy = (tracking_report.get("session") or {}).get("report_policy")
    if policy:
        qualified = qualify_tracking(tracking_report, policy)
        result["report_policy"] = policy
        result["qualified_analysis"] = qualified
        result["raw_summary"] = dict(report_summary)
        report_summary["avg_attention_rate"] = qualified["summary"]["attention_rate"]
        report_summary["report_attention_rate"] = qualified["summary"]["attention_rate"]
        methodology["attention_formula"] = "(เวลาตั้งใจเรียน + เวลายกมือที่ผ่านเกณฑ์) / เวลาพฤติกรรมทั้งหมดที่ผ่านเกณฑ์ x 100"
        for criterion in methodology["criteria"]:
            criterion["report_minimum_seconds"] = minimum_behavior_seconds(policy, criterion["behavior"])
        methodology["limitations"].extend([
            f"เกณฑ์รายงาน: ท่าเข้าข่ายหลับอย่างน้อย {minimum_behavior_seconds(policy, 'sleeping'):g} วินาทีที่ตรวจจริง พฤติกรรมอื่นตามเกณฑ์รายพฤติกรรม ไม่ถือว่าช่วงที่ตัดออกเป็นตั้งใจเรียน",
            "คลิปแบบสุ่มช่วงสะสมเฉพาะเวลาที่ตรวจจริง ไม่ยืนยันพฤติกรรมต่อเนื่องระหว่างช่วงที่ไม่ได้ตรวจ",
            "Position ID ใช้ตำแหน่งภายในรอบ ไม่ยืนยันตัวบุคคลเมื่อสลับที่นั่ง และต้องใช้กล้องมุมคงที่",
        ])
    return result


def _video_evidence_status(session_id, *, archived=False, source_type=None):
    stored = session_database.get_session(session_id)
    if stored is None:
        reason = "webcam" if source_type == "webcam" else ("cloud_only" if archived else "unbound")
        return {"available": False, "reason": reason}
    if stored and stored.get("source_type") == "webcam":
        return {"available": False, "reason": "webcam"}
    handle, reason = open_bound_video(
        session_database.video_source_binding(session_id), CONFIG.video_source_dirs,
        allow_any_path=CONFIG.allow_any_video_path,
    )
    if handle is None:
        return {"available": False, "reason": reason}
    handle.close()
    return {"available": True, "url": f"/api/sessions/{quote(session_id, safe='')}/video"}


def _with_video_evidence(session_id, report, *, archived=False):
    metadata = (report.get("tracking") or {}).get("session") or {}
    return {**report, "video_evidence": _video_evidence_status(
        session_id, archived=archived, source_type=metadata.get("source_type") or report.get("source_type"),
    )}


@app.get("/api/sessions/<session_id>/video")
def get_session_video(session_id):
    if not CONFIG.auth_enabled:
        blocked = _require_local_source_access()
        if blocked:
            return blocked
    if session_database.get_session(session_id) is None or not _owns_local_session(session_id):
        return _no_store(jsonify({"error": "Analysis session not found"})), 404
    binding = session_database.video_source_binding(session_id)
    handle, reason = open_bound_video(binding, CONFIG.video_source_dirs, allow_any_path=CONFIG.allow_any_video_path)
    if handle is None:
        return _no_store(jsonify({"error": "Video evidence unavailable", "reason": reason})), 404
    try:
        response = send_file(handle, download_name=os.path.basename(binding["path"]), conditional=False)
        response.content_length = os.fstat(handle.fileno()).st_size
        response.headers["Accept-Ranges"] = "bytes"
        response.make_conditional(request.environ, accept_ranges=True, complete_length=response.content_length)
        _guard_media_response(response)
        response.call_on_close(handle.close)
        return _no_store(response)
    except Exception:
        handle.close()
        raise


@app.route("/api/export/<lab_id>")
def export_lab_data(lab_id):
    local = session_database.get_session(lab_id)
    owner_id = (session.get("auth_user") or {}).get("id")
    if (
        supabase_archive is not None and owner_id
        and (local is None or local.get("status") == "completed")
    ):
        try:
            archived = supabase_archive.get_report(owner_id, lab_id)
        except ArchiveError:
            if local is None:
                return jsonify({"error": "Archive is unavailable"}), 503
            archived = None
        if archived:
            return _no_store(jsonify(_with_video_evidence(lab_id, archived, archived=True)))
    if local is not None:
        return _no_store(jsonify(_with_video_evidence(lab_id, _build_export_data(lab_id))))
    return jsonify({"error": "Analysis session not found"}), 404


# ✅ API 8: ดึง Alerts ใหม่ (since_id)
@app.route("/api/alerts")
def get_alerts():
    try:
        since_id = int(request.args.get("since_id", 0))
    except ValueError:
        since_id = 0
    with state_lock:
        candidates = [a for a in alerts_list if a["id"] > since_id]
        latest_id = _alert_id_ctr[0]
    new_alerts = [
        item for item in candidates if _owns_local_session(item["lab_id"])
    ]
    return jsonify({"alerts": new_alerts, "latest_id": latest_id})


# ✅ API 9: สรุปทุกห้องสำหรับ Overview
@app.route("/api/overview")
def get_overview():
    with state_lock:
        history_by_lab = {lab_id: list(items) for lab_id, items in stats_history.items()}

    all_labs = sorted(
        lab_id for lab_id in history_by_lab if _owns_local_session(lab_id)
    )
    result = {}
    for lab_id in all_labs:
        history = history_by_lab.get(lab_id, [])
        latest  = history[-1] if history else None
        result[lab_id] = {
            "total_people":   latest["total_people"]   if latest else 0,
            "attention_rate": latest["attention_rate"] if latest else 0,
            "summary":        latest["summary"]        if latest else None,
            "has_data":       latest is not None,
            "last_updated":   latest["time"]           if latest else "--:--",
        }
    return jsonify({"labs": result})


# ─── MJPEG Streaming ─────────────────────────────────────────────────────────
def _gen_mjpeg(lab_id, cam_id):
    """Generator สำหรับ MJPEG stream (~25 FPS)"""
    idle = 0
    while True:
        # หยุด stream ถ้า source ถูกลบไปแล้ว
        buf_state = frame_buffers.get((lab_id, cam_id))
        if not buf_state:
            break
        frame = get_live_frame(lab_id, cam_id)
        if frame is None:
            time.sleep(0.05)
            idle += 1
            if idle > 100:  # รอ frame นานเกิน 5 วินาที — หยุด
                print(f"⏱️ MJPEG stream หมดเวลารอ frame: {lab_id}/{cam_id}")
                break
            continue
        idle = 0
        _, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buf.tobytes() + b"\r\n")
        if buf_state.get("ended"):
            break
        time.sleep(1 / 25)


def _gen_annotated_mjpeg(lab_id, cam_id, mode):
    """Generator สำหรับ MJPEG stream ที่วาด annotation แล้ว"""
    idle = 0
    delay = 1 / CONFIG.annotated_stream_fps
    mode = "behavior" if mode == "behavior" else "count"

    while True:
        buf_state = frame_buffers.get((lab_id, cam_id))
        if not buf_state:
            break

        frame = get_live_frame(lab_id, cam_id)
        if frame is None:
            time.sleep(0.05)
            with state_lock:
                source_state = source_states.get((lab_id, cam_id), {})
            waiting_for_sample = (
                source_state.get("processing_mode") == "sampled"
                and source_state.get("active", False)
            )
            idle = 0 if waiting_for_sample else idle + 1
            if idle > 100:
                print(f"⏱️ annotated stream หมดเวลารอ frame: {lab_id}/{cam_id}")
                break
            continue

        idle = 0
        try:
            with state_lock:
                source_state = source_states.get((lab_id, cam_id), {})
            if source_state.get("processing_mode") == "sampled":
                annotated_frame = _sampled_stream_frame(lab_id, cam_id, frame, mode)
            else:
                annotated_frame = _get_buffer_frame(
                    lab_id,
                    cam_id,
                    "annotated_frame" if mode == "behavior" else "count_frame",
                )
                if annotated_frame is None:
                    annotated_frame = frame
        except Exception as e:
            print(f"⚠️ annotated stream อ่านผลวิเคราะห์ไม่สำเร็จ: {e}")
            annotated_frame = frame

        _, buf = cv2.imencode(".jpg", annotated_frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buf.tobytes() + b"\r\n")

        if buf_state.get("ended"):
            break
        time.sleep(delay)


class _LoginBoundMedia:
    def __init__(self, content, identity):
        self.content = content
        self.identity = identity

    def __iter__(self):
        check_after = 0
        try:
            for chunk in self.content:
                now = time.monotonic()
                if now >= check_after:
                    wall_time = _auth_clock()
                    state, deadline = session_database.login_session_status(*self.identity, wall_time)
                    if state != "active":
                        break
                    check_after = now + min(5, deadline - wall_time)
                yield chunk
        finally:
            self.close()

    def close(self):
        content, self.content = self.content, ()
        close = getattr(content, "close", None)
        if close is not None:
            close()


def _guard_media_response(response):
    if identity := getattr(g, "login_identity", None):
        response.response = _LoginBoundMedia(response.response, identity)
    return response


@app.route("/api/stream/<lab_id>/<int:cam_id>")
def stream_camera(lab_id, cam_id):
    """MJPEG streaming endpoint — browser แสดงผลแบบ live"""
    response = Response(
        _gen_mjpeg(lab_id, cam_id),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )
    return _no_store(_guard_media_response(response))


@app.route("/api/annotated-stream/<lab_id>/<int:cam_id>")
def stream_annotated_camera(lab_id, cam_id):
    """MJPEG stream ที่วาดกรอบตรวจจับหรือ pose annotation"""
    mode = request.args.get("mode", "behavior").strip().lower()
    response = Response(
        _gen_annotated_mjpeg(lab_id, cam_id, mode),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )
    return _no_store(_guard_media_response(response))


# ─── Source Management APIs ───────────────────────────────────────────────────
@app.route("/api/videos", methods=["POST"])
@_serialize_local_changes
def upload_video():
    """อัปโหลดวิดีโอเข้าโฟลเดอร์ที่ระบบอนุญาต แล้วส่ง path กลับไปตั้งเป็น source"""
    blocked = _require_local_source_access()
    if blocked:
        return blocked

    video_file = request.files.get("video")
    if not video_file or not video_file.filename:
        return jsonify({"error": "Missing video file"}), 400

    upload_id = uuid.uuid4().hex
    target_path, path_error = _build_upload_path(f"{upload_id}_{os.path.basename(video_file.filename)}")
    if path_error:
        return jsonify({"error": path_error}), 400

    if blocked := _recheck_local_login():
        return blocked
    os.makedirs(CONFIG.video_upload_dir, exist_ok=True)
    created = False
    try:
        with open(target_path, "xb") as output:
            created = True
            video_file.save(output)
        if blocked := _recheck_local_login():
            os.remove(target_path)
            return blocked
        session_database.register_video_upload(
            upload_id, _video_upload_owner(), bind_video_source(target_path),
        )
    except Exception as e:
        if created:
            os.remove(target_path)
        return jsonify({"error": f"Unable to save video: {e}"}), 500

    return jsonify({
        "ok": True,
        "filename": os.path.basename(target_path),
        "source": target_path,
        "upload_id": upload_id,
        "max_upload_mb": CONFIG.max_video_upload_mb,
    })


def _video_upload_owner():
    return session["auth_user"]["id"] if CONFIG.auth_enabled else "__local__"


def _authorized_video_source(source, upload_id=None):
    upload = session_database.video_upload(upload_id=upload_id) if upload_id is not None else session_database.video_upload(path=source)
    if upload is None:
        if CONFIG.auth_enabled or upload_id is not None:
            return None, "Video upload is not available"
        return bind_video_source(source), None
    if upload["owner_id"] != _video_upload_owner():
        return None, "Video upload is not available"
    binding = upload["binding"]
    if os.path.normcase(binding["path"]) != os.path.normcase(os.path.realpath(source)):
        return None, "Video upload is not available"
    handle, reason = open_bound_video(binding, CONFIG.video_source_dirs, allow_any_path=CONFIG.allow_any_video_path)
    if handle is None:
        return None, "Video upload is not available"
    handle.close()
    return binding, None


@app.route("/api/sources", methods=["GET"])
def get_sources():
    """แสดงรายการ video sources ที่กำหนดไว้"""
    blocked = _require_local_source_access()
    if blocked:
        return blocked

    with state_lock:
        sources = {
            f"{lid}/{cid}": dict(source_states.get((lid, cid), {"source": src}))
            for (lid, cid), src in list(video_sources.items())
        }
        sources.update({
            f"{lid}/{cid}": dict(state)
            for (lid, cid), state in source_states.items()
            if state.get("capture_transport") == "browser" and state.get("ended")
        })
        for (lid, cid), buf in list(frame_buffers.items()):
            if buf.get("browser_camera") is not None and f"{lid}/{cid}" in sources:
                sources[f"{lid}/{cid}"]["waiting_for_frame"] = (
                    buf["frame_token"] == 0 or
                    time.monotonic() - buf["browser_camera"]["last_received"] > 2.0
                )
    result = {
        key: value for key, value in sources.items()
        if _owns_local_session(key.rsplit("/", 1)[0])
    }
    return jsonify(result)


@app.route("/api/sources/<lab_id>/<int:cam_id>/status", methods=["GET"])
def get_source_status(lab_id, cam_id):
    """คืนสถานะแหล่งภาพ เพื่อให้ frontend รู้ว่าคลิปวิดีโอจบแล้วหรือยัง"""
    key = (lab_id, cam_id)
    with state_lock:
        state = source_states.get(key)
        has_buffer = key in frame_buffers

    if not state:
        return jsonify({
            "ok": True,
            "lab_id": lab_id,
            "cam_id": cam_id,
            "active": False,
            "ended": False,
            "source_type": None,
        })

    payload = dict(state)
    payload.update({
        "ok": True,
        "lab_id": lab_id,
        "cam_id": cam_id,
        "has_buffer": has_buffer,
    })
    return jsonify(payload)


@app.route("/api/sources/<lab_id>/<int:cam_id>", methods=["POST"])
@_serialize_local_changes
def set_source(lab_id, cam_id):
    """ตั้ง video source: {\"source\": 0} สำหรับ webcam หรือ {\"source\": \"path/video.mp4\"}"""
    blocked = _require_local_source_access()
    if blocked:
        return blocked
    try:
        validate_session_id(lab_id)
    except ValueError:
        return jsonify({"error": "Invalid analysis session ID"}), 400

    with source_start_lock:
        if blocked := _recheck_local_login():
            return blocked
        return _set_source_for_owner(lab_id, cam_id)


def _set_source_for_owner(lab_id, cam_id):
    if session_database.deletion_record(lab_id):
        return jsonify({"error": "Analysis session not found"}), 404

    body = request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "Invalid source settings"}), 400
    browser_camera = body.get("capture_transport") == "browser"
    source = body.get("source")
    if source is None and not browser_camera:
        return jsonify({"error": "Missing 'source' field"}), 400
    upload_id = body.get("upload_id")
    if upload_id is not None and (not isinstance(upload_id, str) or len(upload_id) != 32
                                  or any(char not in "0123456789abcdef" for char in upload_id)):
        return jsonify({"error": "Video upload is not available"}), 404
    try:
        analysis_interval = int(body.get("analysis_interval_seconds", 30))
    except (TypeError, ValueError):
        return jsonify({"error": "Analysis interval must be 15-300 seconds"}), 400
    if not 15 <= analysis_interval <= 300:
        return jsonify({"error": "Analysis interval must be 15-300 seconds"}), 400
    existing = session_database.get_session(lab_id)
    if existing and existing.get("owner_id") != (
        (session.get("auth_user") or {}).get("id")
        if CONFIG.auth_enabled else None
    ):
        return jsonify({"error": "Analysis session is not available"}), 404
    if existing and existing.get("status") in {"completed", "cancelled"}:
        return jsonify({"error": "Create a new analysis round"}), 409
    if browser_camera and existing:
        return jsonify({"error": "Create a new analysis round"}), 409
    if (lab_id, cam_id) in video_sources:
        return jsonify({"error": "Stop this source before starting another"}), 409
    if browser_camera:
        return _start_browser_source(lab_id, cam_id, body, analysis_interval)
    if any(buf.get("browser_camera") is not None for buf in frame_buffers.values()):
        return jsonify({"error": "Stop the browser camera before starting another source"}), 409
    if supabase_archive is not None and CONFIG.supabase_auth_enabled:
        try:
            remote_owner = supabase_archive.get_owner(lab_id)
        except ArchiveError:
            remote_owner = None
        if remote_owner is not None:
            return jsonify({"error": "Create a new analysis round"}), 409
    source, source_error = _normalize_video_source(source)
    if source_error:
        return jsonify({"error": source_error}), 400
    if not CONFIG.webcam_enabled and isinstance(source, int):
        return jsonify({"error": "Webcam is disabled in this profile", "code": "WEBCAM_DISABLED"}), 400
    if isinstance(source, str):
        try:
            recording_start = datetime.fromisoformat(body["recording_start"])
            if recording_start.tzinfo is None:
                raise ValueError("Timezone is required")
        except (KeyError, TypeError, ValueError):
            return jsonify({
                "error": "Video recording date and time with timezone is required",
            }), 400
        binding, source_error = _authorized_video_source(source, upload_id)
        if source_error:
            return jsonify({"error": source_error}), 404
    else:
        if upload_id is not None:
            return jsonify({"error": "Video upload is not available"}), 404
        binding = None

    # ตรวจสอบก่อนว่าเปิดได้จริง — คืน error ทันทีถ้าไม่ได้
    test_cap = cv2.VideoCapture(source)
    if not test_cap.isOpened():
        test_cap.release()
        label = f"webcam {source}" if isinstance(source, int) else source
        return jsonify({"error": f"ไม่สามารถเปิดได้: {label}"}), 400
    metadata = _probe_source(test_cap, source, analysis_interval)
    metadata["analysis_interval_seconds"] = analysis_interval
    metadata["report_policy"] = dict(REPORT_POLICY)
    test_cap.release()

    if blocked := _recheck_local_login():
        return blocked
    _set_session_name(lab_id, body.get("session_name"))
    _stop_capture(lab_id, cam_id)
    try:
        session_database.upsert_session(
            lab_id,
            name=_session_label(lab_id),
            room_name=body.get("room_name"),
            course_name=body.get("course_name"),
            source_type=_source_type(source),
            owner_id=(session.get("auth_user") or {}).get("id"),
            analysis_interval_seconds=analysis_interval,
            source_label=(
                os.path.basename(source)
                if isinstance(source, str)
                else f"Webcam {source}"
            ),
            recording_started_at=(
                recording_start.isoformat() if isinstance(source, str) else None
            ),
            reset_tracking=True,
            report_policy=REPORT_POLICY,
            video_source_binding=binding,
        )
        evidence_store.clear_session(lab_id)
    except Exception as error:
        return jsonify({
            "error": f"Unable to create analysis session: {error}",
        }), 500

    source_state = _start_capture(lab_id, cam_id, source, metadata)
    payload = {
        "ok": True,
        "lab_id": lab_id,
        "cam_id": cam_id,
        "session_name": _session_label(lab_id),
        "source": source,
        "source_type": _source_type(source),
    }
    payload.update({
        key: source_state.get(key)
        for key in (
            "processing_mode",
            "duration_seconds",
            "sample_interval_seconds",
            "sample_window_seconds",
            "sample_fps",
            "total_windows",
        )
        if source_state.get(key) is not None
    })
    return jsonify(payload)


def _start_browser_source(lab_id, cam_id, body, analysis_interval):
    if not CONFIG.local_auth_enabled or not CONFIG.browser_camera_enabled:
        return _no_store(jsonify({"error": "Browser camera is disabled", "code": "BROWSER_CAMERA_DISABLED"})), 400
    if body.get("source") is not None or body.get("upload_id") is not None:
        return _no_store(jsonify({"error": "Browser camera cannot use a file or device index"})), 400
    if any(buf.get("running") or buf.get("browser_camera") is not None
           for buf in frame_buffers.values()):
        return _no_store(jsonify({"error": "Stop the active source before opening a browser camera"})), 409
    if blocked := _recheck_local_login():
        return blocked
    _set_session_name(lab_id, body.get("session_name"))
    try:
        session_database.upsert_session(
            lab_id, name=_session_label(lab_id), room_name=body.get("room_name"),
            course_name=body.get("course_name"), source_type="webcam",
            owner_id=g.login_identity[1], analysis_interval_seconds=analysis_interval,
            source_label="Browser camera", recording_started_at=None,
            reset_tracking=True, report_policy=REPORT_POLICY, video_source_binding=None,
        )
        evidence_store.clear_session(lab_id)
    except Exception:
        app.logger.exception("Unable to create browser camera round")
        return _no_store(jsonify({"error": "Unable to create analysis session"})), 500
    camera = {
        "capture_id": uuid.uuid4().hex, "login": g.login_identity,
        "last_received": time.monotonic(), "last_attempt": None, "sequence": 0,
        "ingress_socket": None,
    }
    _start_capture(lab_id, cam_id, -1, {
        "processing_mode": "realtime", "capture_transport": "browser",
        "analysis_interval_seconds": analysis_interval, "report_policy": dict(REPORT_POLICY),
    }, browser_camera=camera)
    return _no_store(jsonify({
        "ok": True, "lab_id": lab_id, "cam_id": cam_id,
        "session_name": _session_label(lab_id), "source_type": "webcam",
        "capture_transport": "browser", "capture_id": camera["capture_id"],
        "frame_max_fps": BROWSER_CAMERA_FPS, "processing_mode": "realtime",
    }))


@app.post("/api/sources/<lab_id>/<int:cam_id>/frames")
def receive_browser_frame(lab_id, cam_id):
    def reject(message, code):
        return _no_store(jsonify({"error": message})), code

    if not CONFIG.local_auth_enabled or not CONFIG.browser_camera_enabled:
        return reject("Browser camera is disabled", 403)
    if request.mimetype != "image/jpeg" or request.content_length is None:
        return reject("Expected a JPEG with content length", 400)
    if not 0 < request.content_length <= MAX_FRAME_BYTES:
        return reject("Camera frame size exceeds limit", 413)
    sequence = request.headers.get("X-ClassMood-Frame-Sequence", "")
    if not re.fullmatch(r"[1-9][0-9]{0,15}", sequence):
        return reject("Invalid frame sequence", 400)
    sequence = int(sequence)
    key = (lab_id, cam_id)
    with source_start_lock:
        buf = frame_buffers.get(key)
        camera = buf.get("browser_camera") if buf else None
        if camera is None or not _capture_is_current(key, buf):
            return reject("Camera round is not running", 409)
        if camera["login"] != g.login_identity or camera["capture_id"] != request.headers.get("X-ClassMood-Capture"):
            return reject("Camera producer does not match", 403)
        if sequence <= camera["sequence"]:
            return reject("Frame sequence is stale", 409)
        now = time.monotonic()
        if now - camera["last_received"] >= BROWSER_CAMERA_TIMEOUT:
            return reject("Camera round timed out", 409)
        if camera["last_attempt"] is not None and now - camera["last_attempt"] < 0.195:
            return reject("Camera frame rate exceeded", 429)
        if not browser_frame_ingress.acquire(blocking=False):
            return reject("Another camera frame is pending", 429)
        camera["last_attempt"] = now
        ingress_socket = request.environ.get("werkzeug.socket")
        camera["ingress_socket"] = ingress_socket if isinstance(ingress_socket, socket.socket) else None
    previous_timeout = None
    try:
        try:
            if camera["ingress_socket"] is not None:
                previous_timeout = camera["ingress_socket"].gettimeout()
                camera["ingress_socket"].settimeout(2.0)
            data = request.stream.read(MAX_FRAME_BYTES + 1)
            if len(data) > MAX_FRAME_BYTES:
                return reject("Camera frame size exceeds limit", 413)
            frame = decode_frame(data)
            received = time.monotonic()
        except (InvalidFrame, cv2.error, OSError):
            return reject("Invalid JPEG camera frame", 400)
        with source_start_lock:
            if blocked := _recheck_local_login():
                return blocked
            if not _capture_is_current(key, buf) or session_database.deletion_record(lab_id):
                return reject("Camera round is not running", 409)
            if received - camera["last_received"] >= BROWSER_CAMERA_TIMEOUT:
                return reject("Camera round timed out", 409)
            camera["sequence"] = sequence
            camera["last_received"] = received
            started = source_states[key]["started_monotonic"]
            _store_buffer_frame(buf, frame, position_seconds=received - started)
        return _no_store(jsonify({"ok": True})), 202
    finally:
        with source_start_lock:
            if camera["ingress_socket"] is not None:
                try:
                    camera["ingress_socket"].settimeout(previous_timeout)
                except OSError:
                    pass
                camera["ingress_socket"] = None
            browser_frame_ingress.release()


@app.route("/api/sources/<lab_id>/<int:cam_id>", methods=["DELETE"])
@_serialize_local_changes
def delete_source(lab_id, cam_id):
    """ลบ video source ของรอบวิเคราะห์"""
    blocked = _require_local_source_access()
    if blocked:
        return blocked

    with source_start_lock:
        if blocked := _recheck_local_login():
            return blocked
        stored = session_database.get_session(lab_id)
        if stored is None or not _owns_local_session(lab_id):
            return _no_store(jsonify({"error": "Analysis session not found"})), 404
        if not _stop_capture(lab_id, cam_id):
            return _no_store(jsonify({"error": "Unable to finish camera round; retry saving"})), 503
    return jsonify({"ok": True})


# ✅ โหลดข้อมูลเดิมเมื่อ server เริ่ม
load_stats()


# ✅ หน้าเว็บหลัก
@app.route("/")
def serve_dashboard():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/<path:path>")
def static_files(path):
    return send_from_directory(app.static_folder, path)


if __name__ == "__main__":
    app.run(
        host=CONFIG.host,
        port=CONFIG.port,
        debug=CONFIG.debug,
        threaded=True,
    )
