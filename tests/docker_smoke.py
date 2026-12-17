"""Compose smoke test, run inside the app container against disposable data.

Provision a temporary local account in a project-specific Compose volume first.
Set SMOKE_USERNAME and SMOKE_PASSWORD in the shell for the disposable account.
Pipe this file into the container because tests are not included in the image:

    Get-Content -Raw tests/docker_smoke.py | docker compose --env-file docker/compose.env -p classmood-docker-smoke exec -T -e SMOKE_USERNAME -e SMOKE_PASSWORD app python - create
    # Recreate the app container with the same volume, then:
    Get-Content -Raw tests/docker_smoke.py | docker compose --env-file docker/compose.env -p classmood-docker-smoke exec -T -e SMOKE_USERNAME -e SMOKE_PASSWORD app python - verify --session-id <printed-id>

CLASSMOOD_PORT is the external host port used in Host and Origin. The HTTP
connection defaults to the container relay at 127.0.0.1:8080; use
--connect-port 18080 to exercise Flask directly. No Docker commands are run.
"""

import argparse
import os
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np
import requests


class SmokeFailure(Exception):
    pass


def require(condition, message):
    if not condition:
        raise SmokeFailure(message)


class Client:
    def __init__(self, connect_port, host_port):
        self.base = f"http://127.0.0.1:{connect_port}"
        self.host = f"127.0.0.1:{host_port}"
        self.session = requests.Session()
        self.session.trust_env = False

    def request(self, method, path, expected=200, headers=None, **kwargs):
        request_headers = {"Host": self.host, "Origin": f"http://{self.host}"}
        request_headers.update(headers or {})
        try:
            response = self.session.request(
                method, self.base + path, headers=request_headers,
                timeout=15, allow_redirects=False, **kwargs,
            )
        except requests.RequestException as exc:
            raise SmokeFailure(f"{method} {path}: connection failed ({type(exc).__name__})") from None
        require(response.status_code == expected,
                f"{method} {path}: expected HTTP {expected}, got {response.status_code}")
        return response

    def json(self, method, path, expected=200, **kwargs):
        response = self.request(method, path, expected, **kwargs)
        try:
            result = response.json()
        except ValueError:
            raise SmokeFailure(f"{method} {path}: invalid JSON") from None
        require(isinstance(result, dict), f"{method} {path}: expected JSON object")
        return result


def check_config(client):
    config = client.json("GET", "/api/config")
    auth = config.get("auth", {})
    storage = config.get("storage", {})
    require(auth.get("enabled") is True and auth.get("mode") == "local", "local authentication is not enabled")
    require(not any("supabase" in str(key).lower() or key == "publishable_key" for key in auth),
            "public config exposes Supabase configuration")
    require(storage.get("archive_enabled") is False and storage.get("analysis_storage") == "local",
            "storage is not local-only")
    print("PASS local config")


def login(client):
    username = os.environ.get("SMOKE_USERNAME")
    password = os.environ.get("SMOKE_PASSWORD")
    require(bool(username and password), "SMOKE_USERNAME and SMOKE_PASSWORD are required")
    result = client.json("POST", "/api/auth/login", json={"username": username, "password": password})
    require(result.get("ok") is True, "login did not succeed")
    print("PASS local login")


def history(client):
    result = client.json("GET", "/api/sessions")
    require(isinstance(result.get("sessions"), list), "invalid history response")
    require(result.get("archive_enabled") is False, "history unexpectedly uses archive")
    return result["sessions"]


def check_report(client, session_id):
    matches = [item for item in history(client) if item.get("id") == session_id]
    require(len(matches) == 1 and matches[0].get("status") == "completed", "completed round missing from history")
    report = client.json("GET", f"/api/export/{session_id}")
    require(report.get("lab_id") == session_id and isinstance(report.get("summary"), dict), "invalid report")
    require(report.get("video_evidence", {}).get("available") is True, "report video unavailable")
    response = client.request("GET", f"/api/sessions/{session_id}/video", expected=206,
                              headers={"Range": "bytes=0-15"})
    require(response.headers.get("Content-Range", "").startswith("bytes 0-15/") and len(response.content) == 16,
            "invalid video range response")
    print("PASS completed history, report and video range")


def create(client, timeout):
    require(history(client) == [], "temporary account history must be empty")
    print("PASS empty history")
    client.request("GET", "/api/config", expected=403, headers={"Host": "example.invalid"})
    client.request("GET", "/api/config", expected=403, headers={"Origin": "http://example.invalid"})
    session_id = "smoke-" + uuid.uuid4().hex
    webcam = client.json("POST", f"/api/sources/{session_id}/0", expected=400, json={"source": 0})
    require(webcam.get("code") == "WEBCAM_DISABLED", "webcam rejection did not return WEBCAM_DISABLED")
    print("PASS foreign host, origin and webcam rejection")

    with tempfile.TemporaryDirectory(prefix="classmood-smoke-") as directory:
        path = Path(directory) / "synthetic.mp4"
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10.0, (64, 64))
        require(writer.isOpened(), "OpenCV could not create synthetic MP4")
        try:
            for frame_number in range(10):
                frame = np.zeros((64, 64, 3), dtype=np.uint8)
                frame[:, :, 1] = frame_number * 20
                writer.write(frame)
        finally:
            writer.release()
        require(path.is_file() and path.stat().st_size > 16, "synthetic MP4 is empty")
        with path.open("rb") as video:
            upload = client.json("POST", "/api/videos", files={"video": ("synthetic.mp4", video, "video/mp4")})
    require(upload.get("ok") is True and upload.get("source") and upload.get("upload_id"), "invalid upload response")
    result = client.json("POST", f"/api/sources/{session_id}/0", json={
        "source": upload["source"], "upload_id": upload["upload_id"],
        "recording_start": datetime.now(timezone.utc).isoformat(),
        "session_name": "Docker smoke", "analysis_interval_seconds": 30,
    })
    require(result.get("ok") is True, "round did not start")
    print(f"Round created: {session_id}", flush=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = client.json("GET", f"/api/sources/{session_id}/0/status")
        require(not status.get("error"), "video processing reported an error")
        if status.get("ended") is True:
            break
        time.sleep(1)
    else:
        raise SmokeFailure("timed out waiting for round completion")
    check_report(client, session_id)
    print(f"PASS create; verify after recreation with --session-id {session_id}")


def port(value):
    try:
        result = int(value)
        if 1 <= result <= 65535:
            return result
    except (TypeError, ValueError):
        pass
    raise argparse.ArgumentTypeError("port must be an integer from 1 to 65535")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("phase", choices=("create", "verify"))
    parser.add_argument("--session-id", help="round ID printed by create, required for verify")
    parser.add_argument("--connect-port", type=port, default=8080, help="container loopback port (default: 8080 relay)")
    parser.add_argument("--host-port", type=port, default=os.environ.get("CLASSMOOD_PORT", "8080"),
                        help="external port for Host/Origin (default: CLASSMOOD_PORT or 8080)")
    parser.add_argument("--timeout", type=int, default=180, help="processing timeout in seconds")
    args = parser.parse_args()
    if args.phase == "verify" and (not args.session_id or not args.session_id.startswith("smoke-")
                                    or len(args.session_id) != 38
                                    or any(c not in "0123456789abcdef" for c in args.session_id[6:])):
        parser.error("verify requires the smoke session ID printed by create")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    client = Client(args.connect_port, args.host_port)
    check_config(client)
    login(client)
    if args.phase == "create":
        create(client, args.timeout)
    else:
        check_report(client, args.session_id)
        print("PASS verify after recreation")


if __name__ == "__main__":
    try:
        main()
    except SmokeFailure as error:
        print(f"FAIL: {error}", file=sys.stderr)
        sys.exit(1)
