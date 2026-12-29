"""Hardened SQLite online backup, manifest integrity verification & isolated restore service.

Security guarantees:
- Uses SQLite's online backup API (safe under WAL mode).
- Exports ONLY a secret-free config snapshot (never `.env`, never plaintext OAuth tokens).
- Records DPAPI portability warning: encrypted OAuth tokens are bound to the current Windows
  user profile and cannot be decrypted under a different Windows user or machine.
- Restore ALWAYS writes to an isolated directory — never silently overwrites the production DB!
"""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import __version__
from app.config import AppConfig
from app.storage.database import SCHEMA_VERSION, Database


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(1_048_576)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


class BackupRestoreService:
    """Verified online backups, secret-free manifests, integrity checks, and isolated restores."""

    def __init__(self, *, db: Database, config: AppConfig) -> None:
        self.db = db
        self.config = config

    def create_verified_backup(self, dest_dir: Path, *, notes: str = "") -> dict[str, Any]:
        target = dest_dir.resolve()
        if target == self.db.db_path.parent:
            raise ValueError("Backup directory must be separate from the active database directory.")
        target.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        bundle_dir = target / f"autoclipper_backup_{stamp}_{uuid.uuid4().hex[:6]}"
        bundle_dir.mkdir(parents=True, exist_ok=False)

        db_backup = bundle_dir / "autoclipper.sqlite3"
        self.db.backup_to(db_backup)
        db_sha = _sha256_file(db_backup)
        db_size = db_backup.stat().st_size

        # Verify backup DB integrity immediately.
        b_db = Database(db_backup)
        integ = b_db.integrity_check()
        b_status = b_db.status()

        # Export secret-free config summary & media manifest (never `.env` or raw tokens).
        safe_cfg = self.config.model_dump(mode="json")
        (bundle_dir / "config_snapshot_no_secrets.json").write_text(
            json.dumps(safe_cfg, indent=2, ensure_ascii=True), encoding="utf-8"
        )
        with self.db.read_connection() as conn:
            media_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, original_filename, managed_rel_path, file_size_bytes, sha256, duration_sec FROM media_assets;"
                ).fetchall()
            ]
        (bundle_dir / "media_manifest.json").write_text(
            json.dumps({"media_assets": media_rows, "note": "Media bytes are stored externally under data/media/originals/."}, indent=2),
            encoding="utf-8",
        )
        manifest = {
            "app_version": __version__,
            "schema_version": b_status.schema_version,
            "created_at": _utc_now(),
            "db_filename": db_backup.name,
            "db_sha256": db_sha,
            "db_size_bytes": db_size,
            "integrity_ok": integ.ok,
            "fk_violations": integ.foreign_key_violations,
            "includes_plaintext_secrets": False,
            "dpapi_note": "OAuth tokens stored in SQLite remain encrypted with Windows DPAPI and are NOT portable across machines or different Windows user profiles.",
            "notes": notes,
        }
        (bundle_dir / "backup_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        bid = str(uuid.uuid4())
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO backup_audit_log (
                    id, backup_dir, db_sha256, db_size_bytes, schema_version,
                    integrity_ok, fk_violations, includes_plaintext_secrets,
                    status, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?);
                """,
                (
                    bid, str(bundle_dir), db_sha, db_size, b_status.schema_version,
                    1 if integ.ok else 0, integ.foreign_key_violations,
                    "verified" if integ.ok else "failed", notes[:240], manifest["created_at"],
                ),
            )
        return {"id": bid, "bundle_dir": str(bundle_dir), **manifest}

    def verify_backup(self, bundle_dir: Path) -> dict[str, Any]:
        bdir = bundle_dir.resolve()
        manifest_path = bdir / "backup_manifest.json"
        if not manifest_path.is_file():
            return {"ok": False, "error": "backup_manifest.json not found."}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        db_file = bdir / str(manifest.get("db_filename") or "autoclipper.sqlite3")
        if not db_file.is_file():
            return {"ok": False, "error": "Backup SQLite file missing."}
        actual_sha = _sha256_file(db_file)
        sha_ok = actual_sha.lower() == str(manifest.get("db_sha256") or "").lower()
        ver_ok = int(manifest.get("schema_version") or 0) <= SCHEMA_VERSION
        b_db = Database(db_file)
        integ = b_db.integrity_check()
        return {
            "ok": bool(sha_ok and ver_ok and integ.ok),
            "sha256_match": sha_ok,
            "schema_compatible": ver_ok,
            "schema_version": int(manifest.get("schema_version") or 0),
            "app_expected_schema": SCHEMA_VERSION,
            "integrity_ok": integ.ok,
            "fk_violations": integ.foreign_key_violations,
            "includes_plaintext_secrets": bool(manifest.get("includes_plaintext_secrets", False)),
            "dpapi_note": manifest.get("dpapi_note", ""),
        }

    def restore_to_isolated_dir(self, bundle_dir: Path, isolated_target_dir: Path, *, confirmed: bool) -> dict[str, Any]:
        if not confirmed:
            raise ValueError("Explicit confirmation (confirmed=true) is required to perform a restore.")
        check = self.verify_backup(bundle_dir)
        if not check.get("ok"):
            raise ValueError(f"Backup failed verification and cannot be restored: {check}")
        dest = isolated_target_dir.resolve()
        if dest == self.db.db_path.parent or dest == self.db.db_path:
            raise ValueError("Isolated restore refuses to overwrite the live production database directory.")
        dest.mkdir(parents=True, exist_ok=True)
        src_db = bundle_dir.resolve() / "autoclipper.sqlite3"
        out_db = dest / "autoclipper.sqlite3"
        shutil.copy2(src_db, out_db)
        post = Database(out_db).integrity_check()
        return {
            "restored_db_path": str(out_db),
            "post_restore_integrity_ok": post.ok,
            "post_restore_fk_violations": post.foreign_key_violations,
            "production_db_modified": False,
            "operator_steps": [
                "1. Stop CutVera cleanly.",
                "2. Rename current autoclipper.sqlite3 (plus -wal/-shm) as a rollback copy.",
                "3. Copy the verified isolated autoclipper.sqlite3 into data/database/.",
                "4. Restart CutVera and verify Doctor checks.",
                "5. Reconnect YouTube/Instagram OAuth if restoring onto a different Windows profile or machine (DPAPI keys are non-portable).",
            ],
        }

    def list_backups(self, *, limit: int = 30) -> list[dict[str, Any]]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM backup_audit_log ORDER BY created_at DESC LIMIT ?;",
                (min(100, max(1, int(limit))),),
            ).fetchall()
        return [dict(r) for r in rows]

