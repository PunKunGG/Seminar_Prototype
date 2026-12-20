from __future__ import annotations

from dataclasses import dataclass
import os
import re
from urllib.parse import urlsplit


DEFAULT_ALLOWED_ORIGINS = (
    "http://127.0.0.1:5000,http://localhost:5000"
)
DEFAULT_VIDEO_EXTENSIONS = frozenset({
    ".mp4",
    ".avi",
    ".mov",
    ".mkv",
    ".webm",
})
ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
LOCAL_AUTH_ENV = "CLASSMOOD_AUTH_MODE"
LOCAL_MUTATION_LOCK = "auth-mutation.lock"


def load_env_file(path, environ=None):
    """Load the small KEY=VALUE subset used by this project without overrides."""
    environment = os.environ if environ is None else environ
    if not os.path.isfile(path):
        return environment

    with open(path, "r", encoding="utf-8") as env_file:
        for line_number, raw_line in enumerate(env_file, start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()

            name, separator, value = line.partition("=")
            name = name.strip()
            if not separator or not ENV_NAME_PATTERN.fullmatch(name):
                raise ValueError(
                    f"Invalid environment entry at {path}:{line_number}",
                )

            value = value.strip()
            if (
                len(value) >= 2
                and value[0] == value[-1]
                and value[0] in {"'", '"'}
            ):
                value = value[1:-1]
            environment.setdefault(name, value)

    return environment


def env_flag(name, default=False, environ=None):
    environment = os.environ if environ is None else environ
    value = environment.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name, default, environ=None):
    environment = os.environ if environ is None else environ
    value = environment.get(name)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def env_float(name, default, environ=None):
    environment = os.environ if environ is None else environ
    value = environment.get(name)
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def first_existing_path(*paths):
    return next(
        (path for path in paths if path and os.path.exists(path)),
        None,
    )


def _absolute_path(value):
    return os.path.abspath(os.path.expanduser(value))


def _local_runtime_paths(base_dir):
    root = os.path.join(os.path.realpath(base_dir), "local_data")
    for name in ("", "evidence", "video_sources", "classmood.db", "classmood.db-wal", "classmood.db-shm",
                 "classmood.db-journal", "stats.json", "stats.json.tmp", "session_secret", LOCAL_MUTATION_LOCK):
        path = os.path.join(root, name) if name else root
        if (os.path.normcase(os.path.realpath(path)) != os.path.normcase(path) or os.path.islink(path)
                or (os.path.isfile(path) and os.stat(path).st_nlink > 1)):
            raise ValueError("Local auth data must not use linked paths")
    return root


def _supabase_settings(environment):
    url = environment.get("SUPABASE_URL", "").strip().rstrip("/")
    publishable_key = environment.get(
        "SUPABASE_PUBLISHABLE_KEY",
        "",
    ).strip()

    if bool(url) != bool(publishable_key):
        raise ValueError(
            "SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY must be set together",
        )
    if not url:
        if env_flag("CLASSMOOD_REQUIRE_AUTH", False, environment):
            raise ValueError(
                "Supabase Auth is required but its project settings are missing",
            )
        return "", "", False

    parsed_url = urlsplit(url)
    if (
        parsed_url.scheme != "https"
        or not parsed_url.hostname
        or parsed_url.username
        or parsed_url.password
        or parsed_url.query
        or parsed_url.fragment
        or parsed_url.path not in {"", "/"}
    ):
        raise ValueError("SUPABASE_URL must be a project HTTPS origin")
    if not (
        publishable_key.startswith("sb_publishable_")
        or publishable_key.startswith("eyJ")
    ):
        raise ValueError(
            "SUPABASE_PUBLISHABLE_KEY must be a publishable or legacy anon key",
        )

    return url, publishable_key, True


@dataclass(frozen=True)
class AppConfig:
    base_dir: str
    project_root: str
    dashboard_dir: str
    allowed_origins: tuple
    data_dir: str
    stats_file: str
    session_database_file: str
    evidence_dir: str
    video_extensions: frozenset
    video_source_dirs: tuple
    video_upload_dir: str
    allow_remote_source_control: bool
    allow_any_video_path: bool
    max_history: int
    cache_ttl: float
    max_webcam_index: int
    webcam_enabled: bool
    browser_camera_enabled: bool
    max_video_upload_mb: int
    annotated_stream_fps: int
    context_detection_enabled: bool
    context_detection_interval: float
    context_detection_confidence: float
    context_detection_image_size: int
    long_video_threshold_seconds: int
    long_video_sample_interval_seconds: int
    long_video_sample_window_seconds: int
    long_video_sample_fps: float
    evidence_enabled: bool
    evidence_behaviors: frozenset
    max_evidence_per_track: int
    evidence_jpeg_quality: int
    evidence_max_dimension: int
    tracking_db_write_interval: float
    realtime_stats_interval: float
    track_max_missing_seconds: float
    track_position_enabled: bool
    track_position_memory_seconds: float
    track_position_max_distance: float
    supabase_url: str
    supabase_publishable_key: str
    supabase_server_key: str
    archive_enabled: bool
    supabase_auth_enabled: bool
    local_auth_enabled: bool
    session_secret: str
    session_secret_file: str
    session_cookie_secure: bool
    host: str
    port: int
    debug: bool

    @property
    def auth_mode(self):
        if self.local_auth_enabled:
            return "local"
        return "supabase" if self.supabase_auth_enabled else "disabled"

    @property
    def auth_enabled(self):
        return self.local_auth_enabled or self.supabase_auth_enabled


def load_config(base_dir=None, environ=None):
    resolved_base = _absolute_path(
        base_dir or os.path.dirname(os.path.abspath(__file__)),
    )
    project_root = _absolute_path(os.path.join(resolved_base, os.pardir))
    if environ is None:
        environment = dict(os.environ)
    else:
        environment = dict(environ)
    mode = environment.get(LOCAL_AUTH_ENV, "").strip().lower()
    if mode not in {"", "local"}:
        raise ValueError(f"{LOCAL_AUTH_ENV} must be 'local' or unset")
    local_auth = mode == "local"
    if local_auth:
        data_dir = _local_runtime_paths(resolved_base)
        supabase_url = supabase_publishable_key = supabase_server_key = ""
        auth_enabled = archive_enabled = False
    else:
        if environ is None:
            load_env_file(os.path.join(project_root, ".env"), environment)
        if environment.get(LOCAL_AUTH_ENV, "").strip():
            raise ValueError(f"Set {LOCAL_AUTH_ENV} in the shell, not in .env")
        data_dir = os.path.join(resolved_base, "data")
        supabase_url, supabase_publishable_key, auth_enabled = _supabase_settings(environment)
        supabase_server_key = (
            environment.get("SUPABASE_SECRET_KEY") or environment.get("SUPABASE_SERVICE_ROLE_KEY") or ""
        ).strip()
        if supabase_server_key and not auth_enabled:
            raise ValueError("Supabase server key requires Supabase Auth settings")
        archive_enabled = env_flag("CLASSMOOD_ARCHIVE_ENABLED", False, environment)
        if archive_enabled and (not auth_enabled or not supabase_server_key):
            raise ValueError("Cloud archive requires Supabase Auth and a server-only key")

    allowed_origins = tuple(
        origin.strip()
        for origin in environment.get(
            "CLASSMOOD_ALLOWED_ORIGINS",
            DEFAULT_ALLOWED_ORIGINS,
        ).split(",")
        if origin.strip()
    )
    source_dirs = tuple(
        _absolute_path(path.strip())
        for path in environment.get(
            "CLASSMOOD_VIDEO_DIRS",
            os.path.join(resolved_base, "video_sources"),
        ).split(os.pathsep)
        if path.strip()
    )
    if not source_dirs:
        source_dirs = (
            _absolute_path(os.path.join(resolved_base, "video_sources")),
        )
    if local_auth:
        allowed_origins = ()
        source_dirs = (os.path.join(data_dir, "video_sources"),)

    sample_interval = max(
        15,
        env_int(
            "CLASSMOOD_LONG_VIDEO_SAMPLE_INTERVAL_SECONDS",
            30,
            environment,
        ),
    )
    sample_window = min(
        sample_interval,
        max(
            1,
            env_int(
                "CLASSMOOD_LONG_VIDEO_SAMPLE_WINDOW_SECONDS",
                15,
                environment,
            ),
        ),
    )

    return AppConfig(
        base_dir=resolved_base,
        project_root=project_root,
        dashboard_dir=os.path.join(project_root, "dashboard"),
        allowed_origins=allowed_origins,
        data_dir=data_dir,
        stats_file=os.path.join(data_dir, "stats.json"),
        session_database_file=os.path.join(data_dir, "classmood.db") if local_auth else environment.get(
            "CLASSMOOD_DATABASE_PATH",
            os.path.join(data_dir, "classmood.db"),
        ),
        evidence_dir=os.path.join(data_dir, "evidence") if local_auth else _absolute_path(environment.get(
            "CLASSMOOD_EVIDENCE_DIR",
            os.path.join(data_dir, "evidence"),
        )),
        video_extensions=DEFAULT_VIDEO_EXTENSIONS,
        video_source_dirs=source_dirs,
        video_upload_dir=source_dirs[0],
        allow_remote_source_control=not local_auth and env_flag(
            "CLASSMOOD_ALLOW_REMOTE_SOURCE_CONTROL",
            False,
            environment,
        ),
        allow_any_video_path=not local_auth and env_flag(
            "CLASSMOOD_ALLOW_ANY_VIDEO_PATH",
            False,
            environment,
        ),
        max_history=max(
            30,
            env_int("CLASSMOOD_MAX_HISTORY", 1200, environment),
        ),
        cache_ttl=4.0,
        webcam_enabled=not env_flag("CLASSMOOD_VIDEO_ONLY", False, environment),
        browser_camera_enabled=local_auth and env_flag(
            "CLASSMOOD_BROWSER_CAMERA", False, environment,
        ),
        max_webcam_index=env_int(
            "CLASSMOOD_MAX_WEBCAM_INDEX",
            9,
            environment,
        ),
        max_video_upload_mb=max(
            1,
            env_int("CLASSMOOD_MAX_VIDEO_UPLOAD_MB", 512, environment),
        ),
        annotated_stream_fps=min(
            5,
            max(
                1,
                env_int(
                    "CLASSMOOD_ANNOTATED_STREAM_FPS",
                    5,
                    environment,
                ),
            ),
        ),
        context_detection_enabled=env_flag(
            "CLASSMOOD_CONTEXT_DETECTION_ENABLED",
            True,
            environment,
        ),
        context_detection_interval=max(
            0.5,
            env_float(
                "CLASSMOOD_CONTEXT_DETECTION_INTERVAL",
                5.0,
                environment,
            ),
        ),
        context_detection_confidence=min(
            0.8,
            max(
                0.05,
                env_float(
                    "CLASSMOOD_CONTEXT_DETECTION_CONFIDENCE",
                    0.20,
                    environment,
                ),
            ),
        ),
        context_detection_image_size=min(
            1280,
            max(
                640,
                env_int(
                    "CLASSMOOD_CONTEXT_DETECTION_IMAGE_SIZE",
                    960,
                    environment,
                ),
            ),
        ),
        long_video_threshold_seconds=max(
            60,
            env_int(
                "CLASSMOOD_LONG_VIDEO_THRESHOLD_SECONDS",
                30 * 60,
                environment,
            ),
        ),
        long_video_sample_interval_seconds=sample_interval,
        long_video_sample_window_seconds=sample_window,
        long_video_sample_fps=min(
            5.0,
            max(
                0.1,
                env_float(
                    "CLASSMOOD_LONG_VIDEO_SAMPLE_FPS",
                    2.0,
                    environment,
                ),
            ),
        ),
        evidence_enabled=env_flag(
            "CLASSMOOD_EVIDENCE_ENABLED",
            True,
            environment,
        ),
        evidence_behaviors=frozenset(
            value.strip()
            for value in environment.get(
                "CLASSMOOD_EVIDENCE_BEHAVIORS",
                "sleeping,looking_down,phone_use,phone_suspected,hand_raised,standing",
            ).split(",")
            if value.strip()
        ),
        max_evidence_per_track=max(
            1,
            env_int(
                "CLASSMOOD_MAX_EVIDENCE_PER_TRACK",
                50,
                environment,
            ),
        ),
        evidence_jpeg_quality=env_int(
            "CLASSMOOD_EVIDENCE_JPEG_QUALITY",
            86,
            environment,
        ),
        evidence_max_dimension=env_int(
            "CLASSMOOD_EVIDENCE_MAX_DIMENSION",
            900,
            environment,
        ),
        tracking_db_write_interval=max(
            0.5,
            env_float(
                "CLASSMOOD_TRACKING_DB_WRITE_INTERVAL",
                2.0,
                environment,
            ),
        ),
        realtime_stats_interval=max(
            1.0,
            env_float(
                "CLASSMOOD_REALTIME_STATS_INTERVAL",
                30.0,
                environment,
            ),
        ),
        track_max_missing_seconds=max(
            0.5,
            env_float(
                "CLASSMOOD_TRACK_MAX_MISSING_SECONDS",
                4.0,
                environment,
            ),
        ),
        track_position_memory_seconds=max(
            60.0,
            env_float(
                "CLASSMOOD_TRACK_POSITION_MEMORY_SECONDS",
                6 * 60 * 60,
                environment,
            ),
        ),
        track_position_enabled=env_flag(
            "CLASSMOOD_TRACK_POSITION_ENABLED",
            True,
            environment,
        ),
        track_position_max_distance=min(
            2.0,
            max(
                0.1,
                env_float(
                    "CLASSMOOD_TRACK_POSITION_MAX_DISTANCE",
                    0.45,
                    environment,
                ),
            ),
        ),
        supabase_url=supabase_url,
        supabase_publishable_key=supabase_publishable_key,
        supabase_server_key=supabase_server_key,
        archive_enabled=archive_enabled,
        supabase_auth_enabled=auth_enabled,
        local_auth_enabled=local_auth,
        session_secret="" if local_auth else environment.get(
            "CLASSMOOD_SESSION_SECRET",
            "",
        ).strip(),
        session_secret_file=os.path.join(data_dir, "session_secret") if local_auth else _absolute_path(environment.get(
            "CLASSMOOD_SESSION_SECRET_FILE",
            os.path.join(data_dir, "session_secret"),
        )),
        session_cookie_secure=not local_auth and env_flag(
            "CLASSMOOD_SESSION_COOKIE_SECURE",
            False,
            environment,
        ),
        host="127.0.0.1" if local_auth else environment.get("CLASSMOOD_HOST", "127.0.0.1"),
        port=env_int("CLASSMOOD_PORT", 8088 if local_auth else 5000, environment),
        debug=not local_auth and env_flag("CLASSMOOD_DEBUG", False, environment),
    )


CONFIG = load_config()
