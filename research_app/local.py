"""Start the local-only Streamlit server and open the system default browser."""
import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
LOOPBACK = "127.0.0.1"
REQUIRED_MODULES = ("streamlit", "requests", "filelock", "bs4", "pymupdf", "openpyxl", "cryptography")
if sys.platform == "win32":
    REQUIRED_MODULES += ("win32crypt",)
BUNDLED_PYTHON = ROOT / "runtime" / "python" / "python.exe"


def local_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((LOOPBACK, 0))
        return listener.getsockname()[1]


def wait_until_ready(process, url, timeout=45):
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Streamlit exited during startup (code {process.returncode}).")
        try:
            with opener.open(url + "/_stcore/health", timeout=1) as response:
                if response.status == 200 and response.read().strip() == b"ok":
                    return
        except (URLError, TimeoutError):
            pass
        time.sleep(0.2)
    raise RuntimeError(f"Streamlit did not become ready at {url}.")


def main():
    missing = [name for name in REQUIRED_MODULES if importlib.util.find_spec(name) is None]
    if missing:
        print("Missing local dependencies: " + ", ".join(missing), file=sys.stderr)
        if Path(sys.executable).resolve() == BUNDLED_PYTHON:
            print("Extract the complete Jinxuan project, including the runtime folder.", file=sys.stderr)
        else:
            print(f'Install dependencies with: "{sys.executable}" -m pip install -r "{ROOT / "requirements-app.txt"}"',
                  file=sys.stderr)
        return 1

    port = local_port()
    url = f"http://{LOOPBACK}:{port}"
    command = [
        sys.executable, "-s", "-B", "-X", "utf8", "-m", "streamlit", "run", str(ROOT / "streamlit_app.py"),
        f"--server.address={LOOPBACK}", f"--server.port={port}",
        "--server.headless=true", "--browser.gatherUsageStats=false",
    ]
    env = os.environ | {"RESEARCH_LOCAL_DEV": "1"}
    try:
        process = subprocess.Popen(command, cwd=ROOT, env=env)
    except OSError as exc:
        print(f"Could not start Streamlit: {exc}", file=sys.stderr)
        return 1

    try:
        wait_until_ready(process, url)
        print(f"Jinxuan is running at {url}. Press Ctrl+C here to stop.", flush=True)
        try:
            opened = webbrowser.open(url)
        except (OSError, webbrowser.Error):
            opened = False
        if not opened:
            print(f"Open this address in your browser: {url}", flush=True)
        return process.wait()
    except KeyboardInterrupt:
        return 0
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
