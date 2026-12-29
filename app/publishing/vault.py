"""OS-backed token encryption vault (Windows DPAPI) and single-use PKCE OAuth state store.

- Uses official Windows CryptProtectData / CryptUnprotectData (`crypt32.dll`) via stdlib ctypes.
- Zero custom cryptographic algorithms. Zero plaintext fallback on disk.
- OAuth state tokens are 256-bit CSPRNG, single-use, TTL-bounded, and paired with PKCE S256.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import hashlib
import os
import secrets
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.publishing.schemas import PublishingProviderError


class TokenVault(ABC):
    scheme: str

    @abstractmethod
    def encrypt(self, plaintext: str) -> str:
        """Return base64-encoded ciphertext."""

    @abstractmethod
    def decrypt(self, ciphertext_b64: str) -> str:
        """Return decrypted plaintext."""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


class DpapiTokenVault(TokenVault):
    """Windows current-user DPAPI encryption (AES-256 / HMAC managed by Windows OS)."""

    scheme = "win32_dpapi_v1"

    def __init__(self, *, entropy: bytes = b"AutoClipper.YouTubeOAuth.v1") -> None:
        if os.name != "nt":
            raise PublishingProviderError(
                "vault_unavailable",
                "Windows DPAPI token vault is unavailable on this OS. Refusing insecure plaintext token storage.",
                recommended_action="Run CutVera on Windows 11 or provide a supported OS keyring adapter.",
            )
        self._entropy = entropy
        self._crypt32 = ctypes.windll.crypt32
        self._kernel32 = ctypes.windll.kernel32

    def _make_blob(self, data: bytes) -> tuple[_DATA_BLOB, ctypes.Array[ctypes.c_char]]:
        buf = ctypes.create_string_buffer(data, len(data))
        return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def encrypt(self, plaintext: str) -> str:
        raw = str(plaintext).encode("utf-8")
        in_blob, _in_buf = self._make_blob(raw)
        ent_blob, _ent_buf = self._make_blob(self._entropy)
        out_blob = _DATA_BLOB()
        CRYPTPROTECT_UI_FORBIDDEN = 0x1
        ok = self._crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "CutVera OAuth Secret",
            ctypes.byref(ent_blob),
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise PublishingProviderError(
                "token_encrypt_failed",
                "Windows DPAPI failed to encrypt credential.",
                recommended_action="Verify Windows user profile health and retry connecting the channel.",
            )
        try:
            encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return base64.b64encode(encrypted).decode("ascii")
        finally:
            self._kernel32.LocalFree(out_blob.pbData)

    def decrypt(self, ciphertext_b64: str) -> str:
        try:
            encrypted = base64.b64decode(ciphertext_b64.encode("ascii"))
        except Exception as exc:
            raise PublishingProviderError(
                "token_decrypt_failed",
                "Stored credential ciphertext is malformed.",
                reauth_required=True,
                recommended_action="Reconnect your YouTube channel.",
            ) from exc
        in_blob, _in_buf = self._make_blob(encrypted)
        ent_blob, _ent_buf = self._make_blob(self._entropy)
        out_blob = _DATA_BLOB()
        CRYPTPROTECT_UI_FORBIDDEN = 0x1
        ok = self._crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob),
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise PublishingProviderError(
                "token_decrypt_failed",
                "Windows DPAPI could not decrypt stored credential (user account changed or corrupted).",
                reauth_required=True,
                recommended_action="Disconnect and reconnect the YouTube channel under your current Windows account.",
            )
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8")
        finally:
            self._kernel32.LocalFree(out_blob.pbData)


class MemoryTestTokenVault(TokenVault):
    """Explicit unit-test-only in-memory vault (never persists plaintext outside test process)."""

    scheme = "test_memory_only"

    def encrypt(self, plaintext: str) -> str:
        return base64.b64encode(b"ENC::" + plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext_b64: str) -> str:
        raw = base64.b64decode(ciphertext_b64.encode("ascii"))
        if not raw.startswith(b"ENC::"):
            raise PublishingProviderError("token_decrypt_failed", "Invalid test ciphertext.", reauth_required=True)
        return raw[5:].decode("utf-8")


@dataclass(frozen=True)
class PendingOAuthState:
    state: str
    code_verifier: str
    code_challenge: str
    redirect_uri: str
    client_id: str | None
    connection_label: str
    scopes: tuple[str, ...]
    expires_at: float


class OAuthStateStore:
    """Thread-safe single-use CSRF state + PKCE S256 verifier store with strict expiry."""

    def __init__(self, *, ttl_sec: float = 600.0) -> None:
        self.ttl_sec = max(60.0, float(ttl_sec))
        self._lock = threading.Lock()
        self._items: dict[str, PendingOAuthState] = {}

    def _purge_expired(self, now: float) -> None:
        expired = [k for k, v in self._items.items() if v.expires_at <= now]
        for k in expired:
            del self._items[k]

    def create(
        self,
        *,
        redirect_uri: str,
        client_id: str | None,
        connection_label: str,
        scopes: tuple[str, ...],
    ) -> PendingOAuthState:
        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        now = time.monotonic()
        rec = PendingOAuthState(
            state=state,
            code_verifier=code_verifier,
            code_challenge=code_challenge,
            redirect_uri=redirect_uri,
            client_id=client_id,
            connection_label=connection_label.strip(),
            scopes=scopes,
            expires_at=now + self.ttl_sec,
        )
        with self._lock:
            self._purge_expired(now)
            if len(self._items) >= 32:
                oldest = min(self._items.values(), key=lambda x: x.expires_at)
                del self._items[oldest.state]
            self._items[state] = rec
        return rec

    def consume(self, state: str) -> PendingOAuthState | None:
        if not state or len(state) < 16:
            return None
        now = time.monotonic()
        with self._lock:
            self._purge_expired(now)
            for k in list(self._items.keys()):
                if secrets.compare_digest(k, state):
                    return self._items.pop(k)
        return None
