"""Run the Linux-container ingress without broadening Flask's loopback trust."""

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from urllib.request import ProxyHandler, Request, build_opener


BACKEND = Path(__file__).resolve().parent
FLASK_PORT = 18080
RELAY_PORT = 8080
MODEL_NAMES = ("yolov8s-pose.pt", "yolov8n.pt")


def check_models():
    for name in MODEL_NAMES:
        path = BACKEND / name
        if not path.is_file() or path.stat().st_size == 0:
            raise SystemExit(f"Missing or empty model: backend/{name}. Prepare both model files before starting Docker.")


def healthcheck():
    port = os.environ.get("CLASSMOOD_PORT", "8088")
    host = "127.0.0.1" if port == "80" else f"127.0.0.1:{port}"
    request = Request(f"http://127.0.0.1:{RELAY_PORT}/api/config", headers={"Host": host})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=2) as response:
            config = json.load(response)
        sources = config["sources"]
        return 0 if (config["auth"]["mode"] == "local"
                     and sources["webcam_enabled"] is False
                     and sources["browser_camera_enabled"] is True) else 1
    except (OSError, ValueError, KeyError, TypeError):
        return 1


def serve_flask():
    from app_config import CONFIG

    if not CONFIG.local_auth_enabled or CONFIG.webcam_enabled or not CONFIG.browser_camera_enabled:
        raise SystemExit("Docker requires local authentication and browser-only camera access.")
    check_models()
    from server import app

    app.run(host="127.0.0.1", port=FLASK_PORT, debug=False, use_reloader=False, threaded=True)


def signal_group(worker, signum):
    try:
        os.killpg(worker.pid, signum)
    except ProcessLookupError:
        pass


def supervise():
    check_models()
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    children = []
    try:
        children.append(subprocess.Popen([sys.executable, str(__file__), "--flask"], start_new_session=True))
        children.append(subprocess.Popen([
            "socat", f"TCP4-LISTEN:{RELAY_PORT},bind=0.0.0.0,reuseaddr,fork",
            f"TCP4:127.0.0.1:{FLASK_PORT}",
        ], start_new_session=True))
        while not stopping:
            for child in children:
                if (status := child.poll()) is not None:
                    return status or 1
            time.sleep(0.2)
        return 0
    finally:
        for child in children:
            signal_group(child, signal.SIGTERM)
        for child in children:
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                signal_group(child, signal.SIGKILL)
                child.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--flask", action="store_true")
    modes.add_argument("--healthcheck", action="store_true")
    args = parser.parse_args()
    if args.healthcheck:
        sys.exit(healthcheck())
    if args.flask:
        serve_flask()
    else:
        sys.exit(supervise())
