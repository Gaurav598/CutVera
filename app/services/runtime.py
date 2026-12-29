"""Lightweight runtime probes (RAM, disk, port, GPU/VRAM, optional Ollama)."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from app.services.ffmpeg import run_argv


@dataclass(frozen=True)
class MemoryInfo:
    total_gb: float
    available_gb: float


@dataclass(frozen=True)
class DiskInfo:
    total_gb: float
    free_gb: float
    target: str


@dataclass(frozen=True)
class GpuInfo:
    available: bool
    name: str = ""
    driver_version: str = ""
    memory_total_mib: int = 0
    memory_free_mib: int = 0
    memory_used_mib: int = 0
    temperature_c: int | None = None
    error: str = ""


@dataclass(frozen=True)
class OllamaInfo:
    reachable: bool
    model_count: int = 0
    models: tuple[str, ...] = field(default_factory=tuple)
    error: str = ""


def probe_memory() -> MemoryInfo | None:
    """Read host physical RAM via Win32 GlobalMemoryStatusEx (no third-party packages)."""
    if os.name != "nt":
        return None

    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    gib = 1024**3
    return MemoryInfo(
        total_gb=round(status.ullTotalPhys / gib, 2),
        available_gb=round(status.ullAvailPhys / gib, 2),
    )


def probe_disk(path: Path) -> DiskInfo | None:
    """Measure disk free/total space (GiB) on the existing ancestor of `path`."""
    probe_target = path.resolve()
    while not probe_target.exists() and probe_target.parent != probe_target:
        probe_target = probe_target.parent
    try:
        usage = shutil.disk_usage(str(probe_target))
    except OSError:
        return None
    gib = 1024**3
    return DiskInfo(
        total_gb=round(usage.total / gib, 2),
        free_gb=round(usage.free / gib, 2),
        target=probe_target.drive or str(probe_target),
    )


def check_directory_rw(directory: Path) -> tuple[bool, str]:
    """Verify directory can be created, written, read, and cleaned up."""
    probe_file = directory / ".cutvera_rw_probe.tmp"
    token = b"cutvera-rw-check"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe_file.write_bytes(token)
        content = probe_file.read_bytes()
        probe_file.unlink(missing_ok=True)
        if content != token:
            return False, "Probe read-back mismatch."
        return True, "Read/write verified."
    except OSError as exc:
        try:
            probe_file.unlink(missing_ok=True)
        except OSError:
            pass
        return False, f"{type(exc).__name__}: {exc}"


def check_port_available(host: str, port: int) -> tuple[bool, str]:
    """Check whether binding `host:port` succeeds on loopback."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        try:
            sock.bind((host, port))
            return True, f"{host}:{port} is available."
        except OSError as exc:
            return False, f"{host}:{port} is unavailable ({exc.strerror or type(exc).__name__})."


def probe_nvidia_gpu(*, timeout_sec: int = 5) -> GpuInfo:
    """Query GPU name, driver, VRAM and temp via nvidia-smi (argv-only)."""
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return GpuInfo(available=False, error="nvidia-smi not found on PATH.")
    res = run_argv(
        [
            nvidia_smi,
            "--query-gpu=name,driver_version,memory.total,memory.free,memory.used,temperature.gpu",
            "--format=csv,noheader,nounits",
        ],
        timeout_sec=timeout_sec,
    )
    if not res.ok or not res.stdout.strip():
        return GpuInfo(available=False, error=res.error or "nvidia-smi returned no GPU data.")
    first_line = res.stdout.strip().splitlines()[0]
    parts = [p.strip() for p in first_line.split(",")]
    if len(parts) < 5:
        return GpuInfo(available=False, error="Unexpected nvidia-smi CSV output.")
    try:
        total_mib = int(float(parts[2]))
        free_mib = int(float(parts[3]))
        used_mib = int(float(parts[4]))
        temp_c = int(float(parts[5])) if len(parts) >= 6 and parts[5] not in {"", "[N/A]"} else None
    except ValueError:
        return GpuInfo(available=False, error="Could not parse numeric GPU telemetry.")
    return GpuInfo(
        available=True,
        name=parts[0],
        driver_version=parts[1],
        memory_total_mib=total_mib,
        memory_free_mib=free_mib,
        memory_used_mib=used_mib,
        temperature_c=temp_c,
    )


def probe_ollama(base_url: str, *, timeout_sec: float = 2.0) -> OllamaInfo:
    """Read-only optional check against local Ollama tags endpoint (loads zero models)."""
    url = f"{base_url.rstrip('/')}/api/tags"
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            if resp.status != 200:
                return OllamaInfo(reachable=False, error=f"HTTP {resp.status}")
            raw = resp.read(256 * 1024)
        payload = json.loads(raw.decode("utf-8"))
        items = payload.get("models", [])
        names = tuple(
            str(item.get("name", "")).strip()
            for item in items
            if isinstance(item, dict) and item.get("name")
        )
        return OllamaInfo(reachable=True, model_count=len(names), models=names[:20])
    except urllib.error.URLError as exc:
        return OllamaInfo(reachable=False, error=f"Unreachable ({type(exc.reason).__name__}).")
    except (TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
        return OllamaInfo(reachable=False, error=f"{type(exc).__name__}")
