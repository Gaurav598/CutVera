"""Replaceable visual & multimodal model adapter (local loopback Ollama only; zero cloud fallback)."""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from app.logging_setup import redact_text
from app.services.resources import OperationCancelledError, ResourceManager
from app.services.runtime import probe_memory, probe_nvidia_gpu
from app.vision.schemas import TextReasoningOutput, VisualAnalysisOutput

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class ExperimentalModelBlockedError(PermissionError):
    """Raised when a NEEDS_REVIEW / experimental model is invoked without explicit opt-in."""


@dataclass(frozen=True)
class ModelCapabilityInfo:
    model_name: str
    digest: str
    size_bytes: int
    family: str
    parameter_size: str
    quantization: str
    context_length: int | None
    embedding_length: int | None
    capabilities: tuple[str, ...]
    parent_model: str
    local_license_present: bool


@dataclass(frozen=True)
class VisionInferenceResult:
    ok: bool
    model_name: str
    model_digest: str
    ollama_version: str
    parsed_output: VisualAnalysisOutput | None
    raw_response: str
    parse_valid: bool
    schema_valid: bool
    inference_duration_sec: float
    load_duration_sec: float
    prompt_eval_count: int | None
    eval_count: int | None
    peak_vram_mb: float | None
    peak_ram_used_mb: float | None
    error_code: str | None = None
    error_message: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TextInferenceResult:
    ok: bool
    model_name: str
    model_digest: str
    ollama_version: str
    parsed_output: TextReasoningOutput | None
    raw_response: str
    parse_valid: bool
    schema_valid: bool
    inference_duration_sec: float
    load_duration_sec: float
    prompt_eval_count: int | None
    eval_count: int | None
    peak_vram_mb: float | None
    peak_ram_used_mb: float | None
    error_code: str | None = None
    error_message: str | None = None


def extract_json_object(raw_text: str) -> str:
    """Recover a single JSON object cleanly if wrapped in markdown fences or <think> tags."""
    cleaned = _THINK_RE.sub("", str(raw_text or "")).strip()
    m = _FENCE_RE.search(cleaned)
    if m:
        cleaned = m.group(1).strip()
    if cleaned.startswith("{") and cleaned.endswith("}"):
        return cleaned
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


def _sample_resources_mb() -> tuple[float | None, float | None]:
    gpu = probe_nvidia_gpu()
    ram = probe_memory()
    vram_used = float(gpu.memory_used_mib) if gpu.available else None
    ram_used = (
        round((ram.total_gb - ram.available_gb) * 1024.0, 1)
        if (ram is not None and ram.total_gb > 0.0)
        else None
    )
    return vram_used, ram_used


class VisualModelAdapter(ABC):
    """Provider-neutral contract for local visual/multimodal inference backends."""

    @abstractmethod
    def discover_models(self) -> list[ModelCapabilityInfo]: ...

    @abstractmethod
    def inspect_capabilities(self, model_name: str) -> ModelCapabilityInfo | None: ...

    @abstractmethod
    def health_check(self) -> dict[str, Any]: ...

    @abstractmethod
    def get_loaded_models(self) -> list[dict[str, Any]]: ...

    @abstractmethod
    def unload_model(self, model_name: str) -> bool: ...

    @abstractmethod
    def analyze_frames(
        self,
        *,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        image_paths: Sequence[Path],
        generation_config: dict[str, Any],
        timeout_sec: float,
        cancel_event: threading.Event | None = None,
    ) -> VisionInferenceResult: ...

    @abstractmethod
    def generate_text(
        self,
        *,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        generation_config: dict[str, Any],
        timeout_sec: float,
        cancel_event: threading.Event | None = None,
    ) -> TextInferenceResult: ...

    @abstractmethod
    def embed_texts(self, *, model_name: str, texts: Sequence[str], timeout_sec: float = 30.0) -> tuple[list[list[float]], str]: ...


class OllamaVisionAdapter(VisualModelAdapter):
    """Strict loopback-only Ollama multimodal adapter with ComputeLease & keep_alive=0 unloading."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        resources: ResourceManager | None = None,
        default_keep_alive: str = "0",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.resources = resources
        self.default_keep_alive = default_keep_alive

    def _get_json(self, path: str, *, timeout_sec: float = 4.0) -> dict[str, Any]:
        with urllib.request.urlopen(f"{self.base_url}{path}", timeout=timeout_sec) as resp:
            return json.loads(resp.read(2 * 1024 * 1024).decode("utf-8"))

    def _post_json(self, path: str, payload: dict[str, Any], *, timeout_sec: float) -> dict[str, Any]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return json.loads(resp.read(8 * 1024 * 1024).decode("utf-8"))

    def get_version(self) -> str:
        try:
            return str(self._get_json("/api/version", timeout_sec=2.0).get("version") or "")
        except Exception:
            return ""

    def discover_models(self) -> list[ModelCapabilityInfo]:
        try:
            tags = self._get_json("/api/tags", timeout_sec=4.0).get("models") or []
        except Exception:
            return []
        items: list[ModelCapabilityInfo] = []
        for m in tags:
            name = str(m.get("name") or "")
            if not name:
                continue
            det = m.get("details") or {}
            caps = tuple(str(c) for c in (m.get("capabilities") or []))
            items.append(
                ModelCapabilityInfo(
                    model_name=name,
                    digest=str(m.get("digest") or "")[:16],
                    size_bytes=int(m.get("size") or 0),
                    family=str(det.get("family") or ""),
                    parameter_size=str(det.get("parameter_size") or ""),
                    quantization=str(det.get("quantization_level") or ""),
                    context_length=int(det["context_length"]) if det.get("context_length") else None,
                    embedding_length=int(det["embedding_length"]) if det.get("embedding_length") else None,
                    capabilities=caps,
                    parent_model=str(det.get("parent_model") or ""),
                    local_license_present=False,
                )
            )
        return items

    def inspect_capabilities(self, model_name: str) -> ModelCapabilityInfo | None:
        base = next((m for m in self.discover_models() if m.model_name == model_name), None)
        if base is None:
            return None
        try:
            show = self._post_json("/api/show", {"name": model_name}, timeout_sec=4.0)
            caps = tuple(str(c) for c in (show.get("capabilities") or base.capabilities))
            has_lic = bool(str(show.get("license") or "").strip())
            det = show.get("details") or {}
            return ModelCapabilityInfo(
                model_name=base.model_name,
                digest=base.digest,
                size_bytes=base.size_bytes,
                family=str(det.get("family") or base.family),
                parameter_size=str(det.get("parameter_size") or base.parameter_size),
                quantization=str(det.get("quantization_level") or base.quantization),
                context_length=base.context_length,
                embedding_length=base.embedding_length,
                capabilities=caps,
                parent_model=str(det.get("parent_model") or base.parent_model),
                local_license_present=has_lic,
            )
        except Exception:
            return base

    def get_loaded_models(self) -> list[dict[str, Any]]:
        try:
            return list(self._get_json("/api/ps", timeout_sec=2.0).get("models") or [])
        except Exception:
            return []

    def health_check(self) -> dict[str, Any]:
        version = self.get_version()
        reachable = bool(version)
        models = self.discover_models() if reachable else []
        loaded = self.get_loaded_models() if reachable else []
        vram_used, ram_used = _sample_resources_mb()
        return {
            "reachable": reachable,
            "base_url": self.base_url,
            "ollama_version": version,
            "installed_count": len(models),
            "vision_models": [m.model_name for m in models if "vision" in m.capabilities],
            "embedding_models": [m.model_name for m in models if "embedding" in m.capabilities],
            "loaded_models": [
                {"name": str(m.get("name") or ""), "size_vram": int(m.get("size_vram") or 0)}
                for m in loaded
            ],
            "vram_used_mb": vram_used,
            "ram_used_mb": ram_used,
        }

    def unload_model(self, model_name: str) -> bool:
        try:
            self._post_json(
                "/api/generate",
                {"model": model_name, "prompt": "", "stream": False, "keep_alive": 0},
                timeout_sec=10.0,
            )
        except Exception:
            return False
        # Wait briefly and verify /api/ps no longer lists the model.
        for _ in range(10):
            loaded = [str(m.get("name") or "") for m in self.get_loaded_models()]
            if model_name not in loaded:
                return True
            time.sleep(0.25)
        return False

    def _keep_alive_value(self, *, keep_briefly: bool = False) -> int | str:
        if keep_briefly:
            return "15s"
        return 0 if str(self.default_keep_alive).strip() == "0" else self.default_keep_alive

    def _sample_model_vram_mb(self, model_name: str) -> tuple[float | None, float | None]:
        vram_used, ram_used = _sample_resources_mb()
        for m in self.get_loaded_models():
            if str(m.get("name") or "") == model_name and m.get("size_vram"):
                vram_used = max(vram_used or 0.0, round(float(m["size_vram"]) / (1024 * 1024), 1))
        return vram_used, ram_used

    def _call_chat_with_fallback(
        self,
        *,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        images_b64: list[str] | None,
        generation_config: dict[str, Any],
        timeout_sec: float,
        json_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        user_msg: dict[str, Any] = {"role": "user", "content": user_prompt}
        if images_b64:
            user_msg["images"] = images_b64
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                user_msg,
            ],
            "stream": False,
            "format": json_schema if json_schema is not None else "json",
            "think": bool(generation_config.get("think", False)),
            # Hold briefly (15s) so /api/ps reports exact size_vram; caller immediately unloads via keep_alive=0!
            "keep_alive": self._keep_alive_value(keep_briefly=True),
            "options": {
                "temperature": float(generation_config.get("temperature", 0.1)),
                "num_ctx": int(generation_config.get("num_ctx", 8192)),
                "num_predict": int(generation_config.get("num_predict", 1536)),
            },
        }
        try:
            return self._post_json("/api/chat", payload, timeout_sec=timeout_sec)
        except urllib.error.HTTPError as exc:
            body_preview = ""
            try:
                body_preview = exc.read().decode("utf-8", errors="ignore")[:240]
            except Exception:
                pass
            if exc.code == 400 and ("think" in payload or isinstance(payload.get("format"), dict)):
                payload.pop("think", None)
                payload["format"] = "json"
                try:
                    return self._post_json("/api/chat", payload, timeout_sec=timeout_sec)
                except urllib.error.HTTPError as exc2:
                    retry_body = ""
                    try:
                        retry_body = exc2.read().decode("utf-8", errors="ignore")[:240]
                    except Exception:
                        pass
                    raise RuntimeError(f"HTTP {exc2.code} (retry): {retry_body} | initial {exc.code}: {body_preview}") from exc2
            raise RuntimeError(f"HTTP {exc.code}: {body_preview}") from exc

    def analyze_frames(
        self,
        *,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        image_paths: Sequence[Path],
        generation_config: dict[str, Any],
        timeout_sec: float,
        cancel_event: threading.Event | None = None,
    ) -> VisionInferenceResult:
        t0 = time.monotonic()
        version = self.get_version()
        cap = self.inspect_capabilities(model_name)
        digest = cap.digest if cap else ""
        if cap is None:
            return VisionInferenceResult(
                ok=False, model_name=model_name, model_digest="", ollama_version=version,
                parsed_output=None, raw_response="", parse_valid=False, schema_valid=False,
                inference_duration_sec=0.0, load_duration_sec=0.0, prompt_eval_count=None,
                eval_count=None, peak_vram_mb=None, peak_ram_used_mb=None,
                error_code="model_not_found", error_message=f"Model '{model_name}' is not installed in Ollama.",
            )
        if "vision" not in cap.capabilities:
            return VisionInferenceResult(
                ok=False, model_name=model_name, model_digest=digest, ollama_version=version,
                parsed_output=None, raw_response="", parse_valid=False, schema_valid=False,
                inference_duration_sec=0.0, load_duration_sec=0.0, prompt_eval_count=None,
                eval_count=None, peak_vram_mb=None, peak_ram_used_mb=None,
                error_code="model_lacks_vision", error_message=f"Model '{model_name}' does not advertise vision capability.",
            )
        if cancel_event is not None and cancel_event.is_set():
            raise OperationCancelledError("Visual inference cancelled before start.")

        images_b64 = [base64.b64encode(p.read_bytes()).decode("ascii") for p in image_paths]

        def _invoke() -> dict[str, Any]:
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("Visual inference cancelled.")
            return self._call_chat_with_fallback(
                model_name=model_name,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                images_b64=images_b64,
                generation_config=generation_config,
                timeout_sec=timeout_sec,
                json_schema=VisualAnalysisOutput.model_json_schema(),
            )

        try:
            if self.resources is not None:
                with self.resources.acquire("heavy_compute", timeout_sec=min(timeout_sec, 30.0), cancel_event=cancel_event):
                    resp = _invoke()
            else:
                resp = _invoke()
        except OperationCancelledError:
            raise
        except (TimeoutError, urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
            err_code = "timeout" if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower() else "ollama_error"
            return VisionInferenceResult(
                ok=False, model_name=model_name, model_digest=digest, ollama_version=version,
                parsed_output=None, raw_response="", parse_valid=False, schema_valid=False,
                inference_duration_sec=round(time.monotonic() - t0, 3), load_duration_sec=0.0,
                prompt_eval_count=None, eval_count=None, peak_vram_mb=None, peak_ram_used_mb=None,
                error_code=err_code, error_message=redact_text(f"{type(exc).__name__}: {exc}")[:300],
            )

        vram_used, ram_used = self._sample_model_vram_mb(model_name)
        if generation_config.get("unload_after", True):
            self.unload_model(model_name)
        msg = resp.get("message") or {}
        raw_content = str(msg.get("content") or "")
        if not raw_content.strip() and msg.get("thinking"):
            raw_content = str(msg.get("thinking"))
        safe_raw = redact_text(raw_content)[:8000]
        load_sec = round(float(resp.get("load_duration") or 0) / 1e9, 3)
        total_sec = round(float(resp.get("total_duration") or 0) / 1e9, 3) or round(time.monotonic() - t0, 3)
        p_tok = int(resp["prompt_eval_count"]) if resp.get("prompt_eval_count") is not None else None
        e_tok = int(resp["eval_count"]) if resp.get("eval_count") is not None else None

        recovered = extract_json_object(raw_content)
        try:
            obj = json.loads(recovered)
        except Exception as exc:
            return VisionInferenceResult(
                ok=False, model_name=model_name, model_digest=digest, ollama_version=version,
                parsed_output=None, raw_response=safe_raw, parse_valid=False, schema_valid=False,
                inference_duration_sec=total_sec, load_duration_sec=load_sec,
                prompt_eval_count=p_tok, eval_count=e_tok, peak_vram_mb=vram_used, peak_ram_used_mb=ram_used,
                error_code="invalid_json", error_message=f"{type(exc).__name__}: {exc}"[:240],
            )
        try:
            parsed = VisualAnalysisOutput.model_validate(obj)
        except Exception as exc:
            return VisionInferenceResult(
                ok=False, model_name=model_name, model_digest=digest, ollama_version=version,
                parsed_output=None, raw_response=safe_raw, parse_valid=True, schema_valid=False,
                inference_duration_sec=total_sec, load_duration_sec=load_sec,
                prompt_eval_count=p_tok, eval_count=e_tok, peak_vram_mb=vram_used, peak_ram_used_mb=ram_used,
                error_code="schema_validation_failed", error_message=str(exc)[:300],
            )
        return VisionInferenceResult(
            ok=True, model_name=model_name, model_digest=digest, ollama_version=version,
            parsed_output=parsed, raw_response=safe_raw, parse_valid=True, schema_valid=True,
            inference_duration_sec=total_sec, load_duration_sec=load_sec,
            prompt_eval_count=p_tok, eval_count=e_tok, peak_vram_mb=vram_used, peak_ram_used_mb=ram_used,
        )

    def generate_text(
        self,
        *,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        generation_config: dict[str, Any],
        timeout_sec: float,
        cancel_event: threading.Event | None = None,
    ) -> TextInferenceResult:
        t0 = time.monotonic()
        version = self.get_version()
        cap = self.inspect_capabilities(model_name)
        digest = cap.digest if cap else ""
        if cap is None:
            return TextInferenceResult(
                ok=False, model_name=model_name, model_digest="", ollama_version=version,
                parsed_output=None, raw_response="", parse_valid=False, schema_valid=False,
                inference_duration_sec=0.0, load_duration_sec=0.0, prompt_eval_count=None,
                eval_count=None, peak_vram_mb=None, peak_ram_used_mb=None,
                error_code="model_not_found", error_message=f"Model '{model_name}' is not installed in Ollama.",
            )

        def _invoke() -> dict[str, Any]:
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("Text inference cancelled.")
            return self._call_chat_with_fallback(
                model_name=model_name,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                images_b64=None,
                generation_config=generation_config,
                timeout_sec=timeout_sec,
                json_schema=TextReasoningOutput.model_json_schema(),
            )

        try:
            if self.resources is not None:
                with self.resources.acquire("heavy_compute", timeout_sec=min(timeout_sec, 30.0), cancel_event=cancel_event):
                    resp = _invoke()
            else:
                resp = _invoke()
        except OperationCancelledError:
            raise
        except Exception as exc:
            err_code = "timeout" if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower() else "ollama_error"
            return TextInferenceResult(
                ok=False, model_name=model_name, model_digest=digest, ollama_version=version,
                parsed_output=None, raw_response="", parse_valid=False, schema_valid=False,
                inference_duration_sec=round(time.monotonic() - t0, 3), load_duration_sec=0.0,
                prompt_eval_count=None, eval_count=None, peak_vram_mb=None, peak_ram_used_mb=None,
                error_code=err_code, error_message=redact_text(f"{type(exc).__name__}: {exc}")[:300],
            )

        vram_used, ram_used = self._sample_model_vram_mb(model_name)
        if generation_config.get("unload_after", True):
            self.unload_model(model_name)
        msg = resp.get("message") or {}
        raw_content = str(msg.get("content") or msg.get("thinking") or "")
        safe_raw = redact_text(raw_content)[:8000]
        load_sec = round(float(resp.get("load_duration") or 0) / 1e9, 3)
        total_sec = round(float(resp.get("total_duration") or 0) / 1e9, 3) or round(time.monotonic() - t0, 3)
        p_tok = int(resp["prompt_eval_count"]) if resp.get("prompt_eval_count") is not None else None
        e_tok = int(resp["eval_count"]) if resp.get("eval_count") is not None else None

        recovered = extract_json_object(raw_content)
        try:
            obj = json.loads(recovered)
        except Exception as exc:
            return TextInferenceResult(
                ok=False, model_name=model_name, model_digest=digest, ollama_version=version,
                parsed_output=None, raw_response=safe_raw, parse_valid=False, schema_valid=False,
                inference_duration_sec=total_sec, load_duration_sec=load_sec,
                prompt_eval_count=p_tok, eval_count=e_tok, peak_vram_mb=vram_used, peak_ram_used_mb=ram_used,
                error_code="invalid_json", error_message=f"{type(exc).__name__}: {exc}"[:240],
            )
        try:
            parsed = TextReasoningOutput.model_validate(obj)
        except Exception as exc:
            return TextInferenceResult(
                ok=False, model_name=model_name, model_digest=digest, ollama_version=version,
                parsed_output=None, raw_response=safe_raw, parse_valid=True, schema_valid=False,
                inference_duration_sec=total_sec, load_duration_sec=load_sec,
                prompt_eval_count=p_tok, eval_count=e_tok, peak_vram_mb=vram_used, peak_ram_used_mb=ram_used,
                error_code="schema_validation_failed", error_message=str(exc)[:300],
            )
        return TextInferenceResult(
            ok=True, model_name=model_name, model_digest=digest, ollama_version=version,
            parsed_output=parsed, raw_response=safe_raw, parse_valid=True, schema_valid=True,
            inference_duration_sec=total_sec, load_duration_sec=load_sec,
            prompt_eval_count=p_tok, eval_count=e_tok, peak_vram_mb=vram_used, peak_ram_used_mb=ram_used,
        )

    def embed_texts(
        self,
        *,
        model_name: str,
        texts: Sequence[str],
        timeout_sec: float = 30.0,
    ) -> tuple[list[list[float]], str]:
        cap = self.inspect_capabilities(model_name)
        digest = cap.digest if cap else ""
        if cap is None:
            raise RuntimeError(f"Embedding model '{model_name}' not installed in Ollama.")
        resp = self._post_json(
            "/api/embed",
            {"model": model_name, "input": list(texts), "keep_alive": self._keep_alive_value()},
            timeout_sec=timeout_sec,
        )
        # Explicitly guarantee embedding model unloads when keep_alive=0.
        if self._keep_alive_value() == 0:
            try:
                self._post_json("/api/embed", {"model": model_name, "input": [], "keep_alive": 0}, timeout_sec=10.0)
            except Exception:
                pass
        vecs = resp.get("embeddings") or []
        return [[float(v) for v in row] for row in vecs], digest
