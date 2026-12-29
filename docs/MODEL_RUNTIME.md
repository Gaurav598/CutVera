# Model Registry & Windows CUDA 12 / cuDNN 9 Runtime (`app/transcription/models.py`)

**Phase:** 3  
**Policy:** Immutable revisions, SHA-256 verification, zero remote Python code execution, isolated process-scoped DLL loading, zero PyTorch.

---

## 1. Pinned Runtime Dependencies

Direct runtime pins ([`requirements.txt`](../requirements.txt), full transitive snapshot in [`requirements-lock.txt`](../requirements-lock.txt)):

| Package | Version | License | Purpose |
| --- | --- | --- | --- |
| `faster-whisper` | `1.2.1` | MIT | CTranslate2 Whisper wrapper with `word_timestamps=True` |
| `ctranslate2` | `4.9.5` | MIT | Fast CPU/CUDA INT8/FP16 inference engine |
| `onnxruntime` | `1.32.0` | MIT | CPU-only ONNX Runtime for Silero VAD v5 |
| `av` | `19.1.0` | BSD-3-Clause | PyAV dependency of `faster-whisper` |
| `numpy` | `2.5.5` | BSD-3-Clause | Audio sample window arrays |
| `nvidia-cublas-cu12` | `12.9.2.10` | NVIDIA CUDA EULA | CUDA 12 cuBLAS DLL (`cublas64_12.dll`) |
| `nvidia-cuda-nvrtc-cu12` | `12.9.86` | NVIDIA CUDA EULA | Transitive dep of `nvidia-cublas-cu12` |
| `nvidia-cudnn-cu12` | `9.29.0.40` | NVIDIA cuDNN SLA | cuDNN 9 DLL (`cudnn64_9.dll`; PyPI wheel SHA-256 `69e3b98a4307d9981cdb9503e252a9c7d1d760ded838b5728db98b714ba97088`) |

Verified absent from `.venv`: `torch=False`, `torchaudio=False`, `torchvision=False`, `transformers=False`, `whisper=False`.

---

## 2. Process-Scoped Windows CUDA DLL Registration

- `pip` places `cublas64_12.dll`, `cudnn64_9.dll`, and NVRTC DLLs inside `.venv\Lib\site-packages\nvidia\{cublas,cudnn}\bin\`.
- CutVera **never** modifies the global Windows `PATH` or system Python (`C:\Users\Beast\AppData\Local\Programs\Python\Python312\`, which remains clean with `pip==25.0.1` only).
- `register_process_cuda_dlls()` resolves `Path(sys.prefix) / "Lib" / "site-packages" / "nvidia" / <pkg> / "bin"`, calls `os.add_dll_directory()`, retains the returned handles for the lifetime of the Python process, and prepends those directories only to the current process's `os.environ["PATH"]`.
- `probe_cuda_runtime()` checks `ctypes.WinDLL("cublas64_12.dll")`, `ctypes.WinDLL("cudnn64_9.dll")`, and `ctranslate2.get_cuda_device_count()` (`CUDA devices=1, cuBLAS 12 OK, cuDNN 9 OK` verified on RTX 4060 Laptop GPU, driver `621.14`).
- Real CUDA inference is verified independently in benchmarking and `pytest -m live_model` — never assumed from `nvidia-smi` alone.

### Fallback Guarantee
If DLL loading fails, no CUDA device is detected, or GPU load/inference raises at runtime under `device = "auto"`, `WhisperTranscriptionService` logs a warning and falls back **once** to CPU `int8` (`cpu_threads=4`).

---

## 3. Pinned Whisper Model Registry

Models live inside `data/models/whisper/<name>/<revision[:12]>/` (excluded from Git via root `.gitignore`).

| Model Name | Hugging Face Repo | Immutable Revision (40-char SHA) | License | Total Approx Size | `model.bin` SHA-256 |
| --- | --- | --- | --- | ---: | --- |
| `large-v3-turbo` *(default)* | `mobiuslabsgmbh/faster-whisper-large-v3-turbo` | `0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf` | MIT | `1,621,665,983` B (~1.51 GiB) | `e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da` |
| `medium` *(comparison)* | `Systran/faster-whisper-medium` | `08e178d48790749d25932bbc082711ddcfdfbc4f` | MIT | `1,530,571,735` B (~1.43 GiB) | `9b45e1009dcc4ab601eff815b61d80e60ce3fd8c74c1a14f4a282258286b51ae` |

### Download Safety (`download_model`)
1. Runs `DiskSpaceGuard.ensure_writable(required_bytes=spec.approx_size_bytes)` before opening any network request.
2. Skips already-verified artifacts (prevents duplicate downloads).
3. Downloads into `<filename>.part` with HTTP `Range` resume support for interrupted transfers.
4. Verifies exact file byte length and SHA-256 checksum before atomically renaming `.part` → final filename (`os.replace`); deletes corrupted `.part` on hash mismatch.
5. Writes `autoclipper_model_manifest.json` recording repo, immutable revision, license, sizes, and SHA-256s.
6. Runtime loading always passes `local_files_only=True` — zero hidden network downloads during jobs, zero remote Python code execution.

---

## 4. Resumable Wheel Note (Slow/Flaky Windows Links)

During Phase 3 setup, `pip` aborted on `nvidia-cudnn-cu12-9.29.0.40` (`698,319,054` B) due to a mid-stream connection drop. Downloading the official PyPI wheel with resumable `curl.exe -fL -C -`, verifying its exact byte size and PyPI SHA-256 (`69e3b98a4307d9981cdb9503e252a9c7d1d760ded838b5728db98b714ba97088`), installing with `pip install --no-deps`, and deleting the temporary wheel resolved it cleanly without touching global Python or unverified mirrors.
