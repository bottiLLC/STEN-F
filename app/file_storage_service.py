# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

"""Local filesystem evidence storage service conforming to statutory naming standards."""

from __future__ import annotations

from datetime import date
import hashlib
from pathlib import Path, PureWindowsPath
import uuid

import aiofiles

from app.core_foundation import settings


_ALLOWED_EXTENSIONS: set[str] = {"pdf", "png", "jpg", "jpeg", "webp"}
_MAX_CORP_NAME_LEN: int = 50


def _sanitize_file_name(text: str) -> str:
    """Sanitize filename to alphanumeric and safe delimiter characters.

    Args:
        text: Raw filename or description string.

    Returns:
        Cleaned filename string.
    """
    return "".join(c for c in text if c.isalnum() or c in " _-").strip()


class LocalFileService:
    """Service persisting local evidence documents with statutory naming standards."""

    def __init__(self, base_dir: Path | None = None) -> None:
        """Initialize and verify local storage directory.

        Args:
            base_dir: Optional base directory path anchoring storage directory.
                      Defaults to settings.STORAGE_DIR (data/storage).
        """
        if base_dir is not None:
            self.storage_dir = (
                base_dir if base_dir.name == "storage" else base_dir / "storage"
            )
        else:
            self.storage_dir = settings.STORAGE_DIR
        self.storage_dir.mkdir(parents=True, exist_ok=True)

    def resolve_evidence_path(self, path_str: str) -> Path | None:
        """Resolve evidence file path safely handling environment migrations.

        Args:
            path_str: Stored filesystem path or filename.

        Returns:
            Existing Path object within storage_dir, or None if not found or outside storage_dir.
        """
        if not path_str or not path_str.strip():
            return None
        storage_root = self.storage_dir.resolve()
        candidate = Path(path_str)
        try:
            resolved = candidate.resolve()
            if resolved.is_relative_to(storage_root) and resolved.is_file():
                return resolved
        except OSError:
            pass

        fallback_name = PureWindowsPath(path_str).name
        if fallback_name not in ("", ".", ".."):
            try:
                fallback = (self.storage_dir / fallback_name).resolve()
                if fallback.is_relative_to(storage_root) and fallback.is_file():
                    return fallback
            except OSError:
                pass

        return None

    async def save_evidence_for_transaction(
        self,
        file_bytes: bytes,
        transaction_id: int | None = None,
        date_obj: date | None = None,
        amount: int = 0,
        corp_name: str = "Unknown",
        extension: str = ".pdf",
    ) -> str:
        """Persist evidence file bound to transaction id or content hash under legal standard naming.

        Args:
            file_bytes: Raw binary file payload.
            transaction_id: Optional associated transaction ID. If None, content hash is used.
            date_obj: Transaction date.
            amount: Transaction absolute amount.
            corp_name: Vendor or counterparty name.
            extension: File extension suffix (defaults to .pdf).

        Returns:
            Saved filesystem path string.
        """
        raw_ext = (extension or "").strip().lstrip(".").lower()
        clean_ext = raw_ext or "pdf"
        if clean_ext not in _ALLOWED_EXTENSIONS:
            raise ValueError(f"許可されていないファイル拡張子です: {extension}")
        ext = f".{clean_ext}"

        clean_name = corp_name
        for prefix in ("株式会社", "合同会社", "有限会社"):
            clean_name = clean_name.replace(prefix, "")
        safe_corp = (_sanitize_file_name(clean_name) or "Unknown")[:_MAX_CORP_NAME_LEN]
        suffix_id = (
            str(transaction_id)
            if transaction_id is not None
            else f"{hashlib.sha256(file_bytes).hexdigest()[:8]}_{uuid.uuid4().hex[:8]}"
        )
        target_date = date_obj if date_obj is not None else date.today()
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        save_path = (
            self.storage_dir
            / f"{target_date.strftime('%Y%m%d')}_{amount}_{safe_corp}_{suffix_id}{ext}"
        )
        storage_root = self.storage_dir.resolve()
        if not save_path.resolve().is_relative_to(storage_root):
            raise ValueError("証憑保存先パスがストレージディレクトリ外です。")
        async with aiofiles.open(save_path, "wb") as f:
            await f.write(file_bytes)
        return str(save_path)
