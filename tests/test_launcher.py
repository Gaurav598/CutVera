"""Tests for launcher scripts and startup duplicate-instance safety."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

from app.launcher import probe_existing_instance, wait_and_open_browser


def test_start_clipper_bat_and_ps1_use_venv_and_no_global_path_mutation() -> None:
    root = Path(__file__).resolve().parent.parent
    bat = (root / "start-clipper.bat").read_text(encoding="utf-8")
    ps1 = (root / "start-clipper.ps1").read_text(encoding="utf-8")

    assert ".venv\\Scripts\\python.exe" in bat
    assert "app.launcher" in bat
    assert "0.0.0.0" not in bat
    assert "obs64" not in bat.lower()
    assert "setx " not in bat.lower()

    assert ".venv\\Scripts\\python.exe" in ps1
    assert "app.launcher" in ps1
    assert "0.0.0.0" not in ps1


def test_probe_existing_instance_reports_free_when_port_available() -> None:
    with patch("app.launcher.check_port_available", return_value=(True, "free")):
        assert probe_existing_instance("127.0.0.1", 8770) == "free"


def test_probe_existing_instance_reports_foreign_when_unreachable() -> None:
    with (
        patch("app.launcher.check_port_available", return_value=(False, "busy")),
        patch("app.launcher.urllib.request.urlopen", side_effect=OSError("refused")),
    ):
        assert probe_existing_instance("127.0.0.1", 8770) == "foreign"


def test_wait_and_open_browser_stops_cleanly_when_cancelled() -> None:
    stop = threading.Event()
    stop.set()
    opened: list[str] = []
    result = wait_and_open_browser("127.0.0.1", 8770, stop, opener=lambda u: (opened.append(u) or True))
    assert result is False
    assert opened == []
