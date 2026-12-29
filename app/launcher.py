"""Safe foreground launcher helper used by start-clipper.bat and start-clipper.ps1.

Avoids duplicate instances, verifies config and startup doctor checks, waits until
/api/health responds before opening the browser, and shuts down cleanly on Ctrl+C.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Callable

from app.config import DEFAULT_APP_ROOT, ConfigError, load_config
from app.diagnostics.doctor import format_doctor_report, run_doctor
from app.logging_setup import configure_logging
from app.services.runtime import check_port_available


def _health_url(host: str, port: int) -> str:
    formatted_host = f"[{host}]" if ":" in host else host
    return f"http://{formatted_host}:{port}/api/health"


def _root_url(host: str, port: int) -> str:
    formatted_host = f"[{host}]" if ":" in host else host
    return f"http://{formatted_host}:{port}/"


def probe_existing_instance(host: str, port: int, *, timeout_sec: float = 1.5) -> str:
    """Return 'cutvera' if already running, 'foreign' if occupied by another app, or 'free'."""
    port_free, _ = check_port_available(host, port)
    if port_free:
        return "free"
    url = _health_url(host, port)
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read(8192).decode("utf-8"))
                if isinstance(payload, dict) and payload.get("app") == "cutvera":
                    return "cutvera"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        pass
    return "foreign"


def wait_and_open_browser(
    host: str,
    port: int,
    stop_event: threading.Event,
    *,
    max_wait_sec: float = 15.0,
    opener: Callable[[str], bool] = webbrowser.open,
) -> bool:
    """Poll /api/health until ready, then open the loopback URL once."""
    deadline = time.monotonic() + max_wait_sec
    health_url = _health_url(host, port)
    while not stop_event.is_set() and time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read(8192).decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("app") == "cutvera":
                        return bool(opener(_root_url(host, port)))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
            pass
        stop_event.wait(0.25)
    return False


def launch_foreground(config_path: str | Path | None = None, *, no_browser: bool = False) -> int:
    """Run startup checks and start the single foreground loopback backend process."""
    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        print(f"[CutVera] Configuration error: {exc}", file=sys.stderr)
        return 2

    base_dir = Path(config_path).resolve().parent if config_path else DEFAULT_APP_ROOT
    configure_logging(cfg, base_dir, console=True)

    state = probe_existing_instance(cfg.server.host, cfg.server.port)
    if state == "cutvera":
        url = _root_url(cfg.server.host, cfg.server.port)
        print(f"[CutVera] Already running at {url} (skipping duplicate launch).")
        if cfg.server.open_browser_on_launch and not no_browser:
            webbrowser.open(url)
        return 0
    if state == "foreign":
        print(
            f"[CutVera] ERROR: Loopback port {cfg.server.host}:{cfg.server.port} is already "
            "in use by another application.\n"
            "Close that application or update [server].port in config.toml.",
            file=sys.stderr,
        )
        return 1

    print("[CutVera] Running startup diagnostics...")
    report = run_doctor(cfg, base_dir=base_dir, server_self_listening=False, run_encode_probes=True)
    print(format_doctor_report(report))
    if report.exit_code != 0:
        print(
            "\n[CutVera] Startup stopped because one or more required checks FAILED.\n"
            "Fix the items marked [FAILED] above and run start-clipper.bat again.",
            file=sys.stderr,
        )
        return report.exit_code

    stop_event = threading.Event()
    if cfg.server.open_browser_on_launch and not no_browser:
        browser_thread = threading.Thread(
            target=wait_and_open_browser,
            args=(cfg.server.host, cfg.server.port, stop_event),
            daemon=True,
            name="cutvera-browser-wait",
        )
        browser_thread.start()

    url = _root_url(cfg.server.host, cfg.server.port)
    print(f"\n[CutVera] Starting local API at {url} (loopback only). Press Ctrl+C to stop.\n")

    import uvicorn

    from app.api.main import create_app

    app = create_app(cfg, base_dir=base_dir, setup_logging=False)
    try:
        uvicorn.run(
            app,
            host=cfg.server.host,
            port=cfg.server.port,
            workers=1,
            access_log=False,
            log_level=cfg.logging.level.lower(),
        )
    except KeyboardInterrupt:
        print("\n[CutVera] Shutting down cleanly...")
    finally:
        stop_event.set()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(argv) if argv is not None else sys.argv[1:]
    no_browser = "--no-browser" in args
    config_path: str | None = None
    if "--config" in args:
        idx = args.index("--config")
        if idx + 1 >= len(args):
            print("[CutVera] ERROR: --config requires a file path.", file=sys.stderr)
            return 2
        config_path = args[idx + 1]
    return launch_foreground(config_path=config_path, no_browser=no_browser)


if __name__ == "__main__":
    raise SystemExit(main())
