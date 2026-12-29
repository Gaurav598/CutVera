"""Pinned Whisper model registry, safe downloader, and process-scoped Windows CUDA DLL loader."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.services.resources import DiskSpaceGuard, OperationCancelledError

# Keep handles alive for the lifetime of the process on Windows.
_DLL_DIR_HANDLES: list[Any] = []
_CUDA_DLL_LOCK = threading.Lock()
_CUDA_DLL_REGISTERED = False


@dataclass(frozen=True)
class ModelArtifact:
    filename: str
    expected_size: int
    expected_sha256: str | None = None


@dataclass(frozen=True)
class ModelSpec:
    name: str
    repo_id: str
    revision: str
    license: str
    approx_size_bytes: int
    artifacts: tuple[ModelArtifact, ...]
    description: str


MODEL_REGISTRY: dict[str, ModelSpec] = {
    "large-v3-turbo": ModelSpec(
        name="large-v3-turbo",
        repo_id="mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        revision="0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        license="MIT",
        approx_size_bytes=1_621_665_983,
        artifacts=(
            ModelArtifact("config.json", 2263),
            ModelArtifact("preprocessor_config.json", 340),
            ModelArtifact("tokenizer.json", 2_710_337),
            ModelArtifact("vocabulary.json", 1_068_114),
            ModelArtifact(
                "model.bin",
                1_617_884_929,
                expected_sha256="e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da",
            ),
        ),
        description="Recommended primary multilingual model (fast Whisper Large v3 Turbo, CTranslate2).",
    ),
    "medium": ModelSpec(
        name="medium",
        repo_id="Systran/faster-whisper-medium",
        revision="08e178d48790749d25932bbc082711ddcfdfbc4f",
        license="MIT",
        approx_size_bytes=1_530_571_735,
        artifacts=(
            ModelArtifact("config.json", 2257),
            ModelArtifact("tokenizer.json", 2_203_239),
            ModelArtifact("vocabulary.txt", 459_861),
            ModelArtifact(
                "model.bin",
                1_527_906_378,
                expected_sha256="9b45e1009dcc4ab601eff815b61d80e60ce3fd8c74c1a14f4a282258286b51ae",
            ),
        ),
        description="Comparison baseline multilingual model (Whisper Medium, CTranslate2).",
    ),
}


class ModelError(RuntimeError):
    """Raised when model lookup, verification, or download fails."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ModelStatus:
    name: str
    repo_id: str
    revision: str
    license: str
    installed: bool
    local_dir: str
    total_size_bytes: int
    approx_size_bytes: int
    missing_artifacts: tuple[str, ...]
    manifest_present: bool


@dataclass(frozen=True)
class CudaRuntimeStatus:
    cuda_device_count: int
    dll_dirs_added: tuple[str, ...]
    cublas_found: bool
    cudnn_found: bool
    available: bool
    detail: str


def get_model_spec(name: str) -> ModelSpec:
    cleaned = (name or "").strip().lower()
    if cleaned not in MODEL_REGISTRY:
        valid = ", ".join(sorted(MODEL_REGISTRY))
        raise ModelError("unknown_model", f"Unknown model '{name}'. Valid models: {valid}.")
    return MODEL_REGISTRY[cleaned]


def model_local_dir(models_root: Path, spec: ModelSpec) -> Path:
    """Return immutable revision-scoped directory for a pinned Whisper model."""
    return (models_root.resolve() / spec.name / spec.revision[:12]).resolve()


def _verify_file_sha256(path: Path, expected: str) -> bool:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1_048_576)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower() == expected.lower()


def inspect_model_status(models_root: Path, name: str) -> ModelStatus:
    spec = get_model_spec(name)
    target = model_local_dir(models_root, spec)
    missing: list[str] = []
    total_bytes = 0
    for art in spec.artifacts:
        fp = target / art.filename
        if not fp.is_file() or fp.stat().st_size != art.expected_size:
            missing.append(art.filename)
        else:
            total_bytes += fp.stat().st_size
    manifest = target / "autoclipper_model_manifest.json"
    installed = len(missing) == 0
    return ModelStatus(
        name=spec.name,
        repo_id=spec.repo_id,
        revision=spec.revision,
        license=spec.license,
        installed=installed,
        local_dir=str(target),
        total_size_bytes=total_bytes,
        approx_size_bytes=spec.approx_size_bytes,
        missing_artifacts=tuple(missing),
        manifest_present=manifest.is_file(),
    )


def list_models_status(models_root: Path) -> list[ModelStatus]:
    return [inspect_model_status(models_root, name) for name in sorted(MODEL_REGISTRY)]


def download_model(
    models_root: Path,
    name: str,
    *,
    disk_guard: DiskSpaceGuard | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout_sec: int = 120,
) -> ModelStatus:
    """Safely download pinned immutable HuggingFace artifacts with SHA-256 verification.

    - Checks disk space before downloading.
    - Writes to `.part` files and resumes partial bytes safely.
    - Skips already-verified files to prevent duplicate downloads.
    - Never executes remote code.
    """
    spec = get_model_spec(name)
    status = inspect_model_status(models_root, spec.name)
    if status.installed:
        return status

    if disk_guard is not None:
        disk_guard.ensure_writable(required_bytes=spec.approx_size_bytes)

    target = model_local_dir(models_root, spec)
    target.mkdir(parents=True, exist_ok=True)

    for art in spec.artifacts:
        dest = target / art.filename
        if dest.is_file() and dest.stat().st_size == art.expected_size:
            continue

        part = target / f"{art.filename}.part"
        url = f"https://huggingface.co/{spec.repo_id}/resolve/{spec.revision}/{art.filename}"
        existing_part = part.stat().st_size if part.is_file() else 0
        if existing_part > art.expected_size:
            part.unlink(missing_ok=True)
            existing_part = 0

        from app import __version__

        headers = {"User-Agent": f"CutVera/{__version__}"}
        if existing_part > 0:
            headers["Range"] = f"bytes={existing_part}-"

        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                code = getattr(resp, "status", 200)
                mode = "ab" if (existing_part > 0 and code == 206) else "wb"
                downloaded = existing_part if mode == "ab" else 0
                with part.open(mode) as fh:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise OperationCancelledError("Model download cancelled.")
                        chunk = resp.read(1_048_576)
                        if not chunk:
                            break
                        fh.write(chunk)
                        downloaded += len(chunk)
                        if on_progress is not None:
                            on_progress(art.filename, downloaded, art.expected_size)
        except OperationCancelledError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ModelError(
                "download_failed",
                f"Failed downloading {art.filename} ({type(exc).__name__}); partial file retained for resume.",
            ) from exc

        actual_size = part.stat().st_size
        if actual_size != art.expected_size:
            raise ModelError(
                "size_mismatch",
                f"Artifact {art.filename} size mismatch: got {actual_size}, expected {art.expected_size}.",
            )
        if art.expected_sha256 and not _verify_file_sha256(part, art.expected_sha256):
            part.unlink(missing_ok=True)
            raise ModelError(
                "checksum_mismatch",
                f"Artifact {art.filename} SHA-256 checksum verification failed.",
            )
        os.replace(part, dest)

    manifest = {
        "name": spec.name,
        "repo_id": spec.repo_id,
        "revision": spec.revision,
        "license": spec.license,
        "artifacts": [
            {
                "filename": a.filename,
                "size_bytes": a.expected_size,
                "sha256": a.expected_sha256,
            }
            for a in spec.artifacts
        ],
    }
    manifest_path = target / "autoclipper_model_manifest.json"
    manifest_tmp = target / "autoclipper_model_manifest.json.part"
    manifest_tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    os.replace(manifest_tmp, manifest_path)
    return inspect_model_status(models_root, spec.name)


def register_process_cuda_dlls() -> tuple[str, ...]:
    """Register venv-local NVIDIA cuBLAS/cuDNN DLL dirs strictly for this Python process.

    Never modifies the global Windows PATH.
    """
    global _CUDA_DLL_REGISTERED
    if os.name != "nt":
        return ()
    with _CUDA_DLL_LOCK:
        if _CUDA_DLL_REGISTERED:
            return tuple(getattr(h, "path", "") for h in _DLL_DIR_HANDLES if h is not None)
        py_root = Path(sys.prefix).resolve()
        site_packages = py_root / "Lib" / "site-packages"
        candidates = [
            site_packages / "nvidia" / "cublas" / "bin",
            site_packages / "nvidia" / "cudnn" / "bin",
            site_packages / "nvidia" / "cuda_runtime" / "bin",
        ]
        added: list[str] = []
        path_parts = os.environ.get("PATH", "").split(os.pathsep)
        for d in candidates:
            if d.is_dir():
                ds = str(d)
                try:
                    _DLL_DIR_HANDLES.append(os.add_dll_directory(ds))
                except OSError:
                    continue
                if ds not in path_parts:
                    path_parts.insert(0, ds)
                added.append(ds)
        if added:
            os.environ["PATH"] = os.pathsep.join(path_parts)
        _CUDA_DLL_REGISTERED = True
        return tuple(added)


def probe_cuda_runtime() -> CudaRuntimeStatus:
    """Check process-local CUDA 12 / cuDNN 9 DLL availability and CTranslate2 GPU count."""
    import ctypes

    dll_dirs = register_process_cuda_dlls()
    cublas_ok = False
    cudnn_ok = False
    detail_parts: list[str] = []

    if os.name == "nt":
        try:
            ctypes.WinDLL("cublas64_12.dll")
            cublas_ok = True
        except OSError as exc:
            detail_parts.append(f"cublas64_12.dll load failed: {exc}")
        try:
            ctypes.WinDLL("cudnn64_9.dll")
            cudnn_ok = True
        except OSError as exc:
            detail_parts.append(f"cudnn64_9.dll load failed: {exc}")
    else:
        cublas_ok = True
        cudnn_ok = True

    cuda_count = 0
    try:
        import ctranslate2

        cuda_count = int(ctranslate2.get_cuda_device_count())
    except Exception as exc:
        detail_parts.append(f"ctranslate2 probe failed: {type(exc).__name__}: {exc}")

    available = cublas_ok and cudnn_ok and cuda_count > 0
    if available:
        detail = f"CUDA devices={cuda_count}, cuBLAS 12 OK, cuDNN 9 OK."
    else:
        detail = "; ".join(detail_parts) or f"CUDA devices={cuda_count}"
    return CudaRuntimeStatus(
        cuda_device_count=cuda_count,
        dll_dirs_added=dll_dirs,
        cublas_found=cublas_ok,
        cudnn_found=cudnn_ok,
        available=available,
        detail=detail,
    )
