from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
from typing import Final
import uuid
import zipfile

_ROOT: Final[Path] = Path(__file__).resolve().parent
_CONFIG_FILE: Final[Path] = _ROOT / "data" / "backup_config.json"
_DEFAULT_BACKUP_DIR: Final[Path] = _ROOT / "data" / "backups"
_SQLITE_BACKUP_TIMEOUT_SEC: Final[float] = 10.0


def get_backup_dir() -> Path:
    """Retrieve resolved destination directory path for data backups.

    Returns:
        Resolved Path object pointing to the configured or default backup directory.
    """
    if _CONFIG_FILE.exists():
        try:
            with open(_CONFIG_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                custom_path = data.get("backup_dir")
                if isinstance(custom_path, str) and custom_path.strip():
                    return Path(custom_path.strip()).resolve()
        except OSError, json.JSONDecodeError, TypeError, ValueError:
            pass

    env_dir = os.getenv("BACKUP_DIR")
    if env_dir:
        return Path(env_dir).resolve()

    return _DEFAULT_BACKUP_DIR.resolve()


def set_backup_dir(target_dir: str) -> dict[str, str | bool]:
    """Configure and persist destination directory path for data backups.

    Args:
        target_dir: Filesystem path string for the target backup directory.

    Returns:
        Dictionary containing success flag and user-facing status message.
    """
    if not target_dir or not target_dir.strip():
        return {
            "success": False,
            "message": "保存先パスが空です。有効なフォルダパスを指定してください。",
        }
    path = Path(target_dir).resolve()
    data_dir = (_ROOT / "data").resolve()
    if path == data_dir or data_dir.is_relative_to(path):
        return {
            "success": False,
            "message": "バックアップ先にデータディレクトリまたはその親フォルダは指定できません。",
        }
    try:
        path.mkdir(parents=True, exist_ok=True)
        _CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump({"backup_dir": str(path)}, f, indent=2)
        return {"success": True, "message": f"バックアップ先を設定しました: {path!s}"}
    except OSError as e:
        return {
            "success": False,
            "message": f"保存先パスが無効、または書き込み権限がありません: {e!s}",
        }


def run_backup(
    app_name: str = "app", source_dir: str | None = None
) -> dict[str, str | bool]:
    """Execute atomic data backup with testzip integrity verification.

    Args:
        app_name: Application prefix used for output archive naming.
        source_dir: Target directory to back up. Defaults to project-anchored data directory.

    Returns:
        Dictionary containing success status, archive metadata, and feedback message.
    """
    now = datetime.now(UTC).astimezone()
    ts_display = now.strftime("%Y-%m-%d %H:%M:%S")
    source_path = (
        Path(source_dir).resolve() if source_dir else (_ROOT / "data").resolve()
    )

    # 1. Interlock: Source presence
    try:
        if (
            not source_path.exists()
            or not source_path.is_dir()
            or not any(source_path.iterdir())
        ):
            return {
                "success": False,
                "message": f"バックアップ対象が存在しないか空欄です: {source_path}",
                "timestamp": ts_display,
            }
    except OSError as e:
        return {
            "success": False,
            "message": f"バックアップ対象の読み取りに失敗しました: {e!s}",
            "timestamp": ts_display,
        }

    # 2. Interlock: Destination resolution
    backup_dir = get_backup_dir()
    resolved_backup_dir = backup_dir.resolve()
    if source_path.is_relative_to(resolved_backup_dir):
        return {
            "success": False,
            "message": f"バックアップ先にデータディレクトリまたはその親フォルダは指定できません: {resolved_backup_dir}",
            "timestamp": ts_display,
        }
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return {
            "success": False,
            "message": f"保存先フォルダの作成に失敗しました: {e!s}",
            "timestamp": ts_display,
        }

    timestamp_str = now.strftime("%Y%m%d_%H%M%S")
    zip_filename = f"{app_name}_backup_{timestamp_str}.zip"
    final_destination = backup_dir / zip_filename
    if final_destination.exists():
        zip_filename = f"{app_name}_backup_{timestamp_str}_{uuid.uuid4().hex[:6]}.zip"
        final_destination = backup_dir / zip_filename

    # 3. Atomic processing in temp directory
    resolved_config_file = _CONFIG_FILE.resolve()
    archived_count = 0

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_zip = Path(tmp_dir) / zip_filename
        snap_root = Path(tmp_dir) / "_sqlite_snap"

        try:
            all_files = [p for p in source_path.rglob("*") if p.is_file()]
        except OSError as e:
            return {
                "success": False,
                "message": f"バックアップ対象ファイルの列挙に失敗しました: {e!s}",
                "timestamp": ts_display,
            }

        db_sidecars = {
            Path(f"{p.resolve()}{ext}")
            for p in all_files
            if p.suffix.lower() in (".db", ".sqlite3")
            for ext in ("-wal", "-shm")
        }

        try:
            with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zipf:
                for file_path in all_files:
                    # Exclude backup config file, .env, backup destination folder, and SQLite WAL/SHM sidecars
                    resolved_file = file_path.resolve()
                    if file_path.name == ".env":
                        continue
                    if resolved_file == resolved_config_file:
                        continue
                    if resolved_file.is_relative_to(resolved_backup_dir):
                        continue
                    if resolved_file in db_sidecars:
                        continue

                    rel_path = file_path.relative_to(source_path)
                    if file_path.suffix.lower() in (".db", ".sqlite3"):
                        snap_path = snap_root / rel_path
                        snap_path.parent.mkdir(parents=True, exist_ok=True)
                        timeout_sec = float(_SQLITE_BACKUP_TIMEOUT_SEC)
                        deadline = time.monotonic() + timeout_sec

                        def _check_deadline(
                            _status: int, _remaining: int, _total: int
                        ) -> None:
                            if time.monotonic() > deadline:
                                raise sqlite3.OperationalError(
                                    f"backup timeout after {timeout_sec:.1f}s"
                                )

                        try:
                            with (
                                closing(
                                    sqlite3.connect(str(file_path), timeout=timeout_sec)
                                ) as src_conn,
                                closing(sqlite3.connect(str(snap_path))) as dst_conn,
                            ):
                                src_conn.execute(
                                    "SELECT count(*) FROM sqlite_master"
                                ).fetchone()

                                def _interrupt_safely() -> None:
                                    try:
                                        src_conn.interrupt()
                                    except sqlite3.Error:
                                        pass

                                timer = threading.Timer(timeout_sec, _interrupt_safely)
                                timer.daemon = True
                                timer.start()
                                try:
                                    src_conn.backup(
                                        dst_conn,
                                        pages=100,
                                        progress=_check_deadline,
                                        sleep=0.05,
                                    )
                                finally:
                                    timer.cancel()
                            zipf.write(snap_path, rel_path)
                            archived_count += 1
                            continue
                        except sqlite3.DatabaseError as e:
                            return {
                                "success": False,
                                "message": f"SQLiteホットバックアップに失敗しました ({rel_path}): {e!s}",
                                "timestamp": ts_display,
                            }

                    zipf.write(file_path, rel_path)
                    archived_count += 1
        except OSError as e:
            return {
                "success": False,
                "message": f"バックアップアーカイブの作成に失敗しました: {e!s}",
                "timestamp": ts_display,
            }

        if archived_count == 0:
            return {
                "success": False,
                "message": "バックアップ対象ファイルが0件のため中止しました。",
                "timestamp": ts_display,
            }

        # 4. Integrity check (testzip)
        with zipfile.ZipFile(tmp_zip, "r") as zipf:
            corrupt = zipf.testzip()
            if corrupt is not None:
                return {
                    "success": False,
                    "message": f"整合性チェック失敗（破損検知）: {corrupt}",
                    "timestamp": ts_display,
                }

        # 5. Atomic placement in destination directory (copy to .tmp then os.replace)
        file_size = tmp_zip.stat().st_size
        dest_tmp = backup_dir / f".{final_destination.name}.tmp"
        try:
            shutil.copy2(str(tmp_zip), str(dest_tmp))
            os.replace(str(dest_tmp), str(final_destination))
        except OSError as e:
            try:
                if dest_tmp.exists():
                    dest_tmp.unlink()
            except OSError:
                pass
            return {
                "success": False,
                "message": f"バックアップファイルの確定移動に失敗しました: {e!s}",
                "timestamp": ts_display,
            }

    size_str = (
        f"{file_size / (1024 * 1024):.2f} MB"
        if file_size >= 1024 * 1024
        else f"{file_size / 1024:.2f} KB"
    )

    return {
        "success": True,
        "filename": zip_filename,
        "size": size_str,
        "destination": str(final_destination),
        "timestamp": ts_display,
        "message": f"バックアップ完了: {zip_filename} ({size_str})",
    }
