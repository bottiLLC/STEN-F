# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

from __future__ import annotations

import sys
from pathlib import Path
import asyncio
from collections.abc import Awaitable, Callable, Coroutine, MutableMapping
import concurrent.futures
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import re
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
import sniffio
import structlog

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager
    from app.ai_ocr_service import GeminiOCRService
    from app.application_services import (
        FiscalYearService,
        JournalService,
        LedgerService,
        MasterService,
    )
    from app.external_services import LocalFileService, PDFService

T = TypeVar("T")
S = TypeVar("S")

# --- 1. Datum Plane (Configuration & Constants) ---
APP_VERSION: Final[str] = "1.2.3"
MAX_AMOUNT: Final[int] = 999_999_999_999_999

_TRANS_DICT: Final[dict[str, str | None]] = {
    "０": "0",
    "１": "1",
    "２": "2",
    "３": "3",
    "４": "4",
    "５": "5",
    "６": "6",
    "７": "7",
    "８": "8",
    "９": "9",
    "，": "",
    ",": "",
    "　": "",
    " ": "",
}
_TRANS_MAP: Final[MappingProxyType[int, str | None]] = MappingProxyType(
    str.maketrans(_TRANS_DICT)
)


_PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Immutable application settings anchored to filesystem location."""

    PROJECT_ROOT: Path = _PROJECT_ROOT
    DATA_DIR: Path = _PROJECT_ROOT / "data"
    STORAGE_DIR: Path = _PROJECT_ROOT / "data" / "storage"
    BACKUP_DIR: Path = _PROJECT_ROOT / "data" / "backups"
    LOGS_DIR: Path = _PROJECT_ROOT / "data" / "logs"

    DB_NAME: str = "sten_f.db"
    DATABASE_URL: str | None = None

    GEMINI_API_KEY: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "GEMINI_API_KEY", "Gemini_API_KEY", "gemini_api_key"
        ),
    )
    GEMINI_DEFAULT_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_HIGH_PRECISION_MODEL: str = "gemini-helium"

    WINDOWS_FONT_PATH: Path = Path("C:/Windows/Fonts/msgothic.ttc")
    FONT_PATH: Path | None = None
    FONT_NAME: str = "HeiseiMin-W3"

    model_config = SettingsConfigDict(
        env_file=(_PROJECT_ROOT / "data" / ".env", _PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    def model_post_init(self, __context: object) -> None:
        """Resolve dynamic database URLs, ensure data directories, and system fonts upon initialization.

        Args:
            __context: Initialization context provided by Pydantic.
        """
        self.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        self.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        self.LOGS_DIR.mkdir(parents=True, exist_ok=True)

        if not self.DATABASE_URL or "bookkeeping.db" in self.DATABASE_URL:
            db_path = self.DATA_DIR / self.DB_NAME
            self.DATABASE_URL = f"sqlite+aiosqlite:///{db_path}"

        if self.WINDOWS_FONT_PATH.exists():
            self.FONT_PATH = self.WINDOWS_FONT_PATH
            self.FONT_NAME = "MSGothic"
        else:
            self.FONT_PATH = None
            self.FONT_NAME = "HeiseiMin-W3"


settings: Final[Settings] = Settings()


# --- 2. Internal Pure Transformations ---
def normalize_amount(value: object) -> int:
    """Normalize and round monetary values to integer safely.

    Args:
        value: Input monetary representation (int, float, or string).

    Returns:
        Cleaned integer amount, rounded half up, or 0 on conversion failure.
    """
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    if isinstance(value, (int, float)):
        try:
            return int(
                Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
        except InvalidOperation, ValueError:
            return 0

    val_str = str(value).strip().translate(_TRANS_MAP)
    if not val_str:
        return 0
    try:
        return int(Decimal(val_str).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation, ValueError:
        return 0


def parse_strict_amount(value: object, *, allow_negative: bool = False) -> int:
    """Strictly parse an integer monetary amount without silent rounding or coercion.

    Args:
        value: Input monetary representation (int, float, Decimal, or string).
        allow_negative: Whether negative integer values are permitted.

    Returns:
        Exact integer amount (0 for None or blank strings).

    Raises:
        ValueError: If value is bool, non-finite, fractional, negative (when disallowed), or unparseable.
    """
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError("金額に真偽値は指定できません。")
    if isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("金額に非有限値は指定できません。")
        dec = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("金額に非有限値は指定できません。")
        dec = Decimal(str(value))
    else:
        val_str = str(value).strip().translate(_TRANS_MAP)
        if not val_str:
            return 0
        if "e" in val_str or "E" in val_str:
            raise ValueError(f"金額に指数表記は指定できません: {value!r}")
        try:
            dec = Decimal(val_str)
        except InvalidOperation as e:
            raise ValueError(f"不正な金額入力です: {value!r}") from e
        if not dec.is_finite():
            raise ValueError(f"不正な金額入力です: {value!r}")

    if dec != dec.to_integral_value():
        raise ValueError(f"金額に小数は指定できません（整数円のみ）: {value!r}")
    amount = int(dec)
    if not allow_negative and amount < 0:
        raise ValueError(f"金額に負数は指定できません: {amount}")
    if abs(amount) > MAX_AMOUNT:
        raise ValueError(f"金額が許容上限（±{MAX_AMOUNT:,}円）を超えています: {amount}")
    return amount


class WindowsSocketNoiseFilter(logging.Filter):
    """Suppress benign Windows async socket disconnects and event loop pipe noise."""

    _SUPPRESSED_PATTERNS: Final[tuple[str, ...]] = (
        "WinError 10054",
        "event loop self pipe",
        "connection reset by peer",
        "wsaccel",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        """Filter log records matching suppressed noise patterns."""
        msg = record.getMessage().lower()
        if any(p.lower() in msg for p in self._SUPPRESSED_PATTERNS):
            return False
        if record.exc_info and record.exc_info[1]:
            exc_msg = str(record.exc_info[1]).lower()
            if any(p.lower() in exc_msg for p in self._SUPPRESSED_PATTERNS):
                return False
        return True


_SECRET_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED]"),
    (
        re.compile(r"(?i)(authorization\s*:\s*bearer\s+|bearer\s+)[^\s\"',;}]+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)(x-goog-api-key\s*[:=]\s*)[^\s\"',;}]+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)([?&]key=)[^&\s\"']+"),
        r"\1[REDACTED]",
    ),
)


def is_debug_mode_enabled() -> bool:
    """Return True only when STEN_F_DEBUG environment variable is explicitly truthy."""
    return os.getenv("STEN_F_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}


def redact_secrets(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Mask API keys, bearer tokens, and header secrets inside logs or error text."""
    if not text:
        return text
    masked = text
    for pattern, repl in _SECRET_PATTERNS:
        masked = pattern.sub(repl, masked)
    env_key = (settings.GEMINI_API_KEY or "").strip()
    for secret in (*extra_secrets, env_key):
        clean = secret.strip()
        if len(clean) >= 8 and clean in masked:
            masked = masked.replace(clean, "[REDACTED]")
    return masked


def _redact_value(value: Any) -> Any:
    """Recursively redact secrets from structured log event values."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(v) for v in value)
    return value


def _redact_log_event(
    _logger: object, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Structlog processor redacting API keys and auth tokens before emission."""
    return {k: _redact_value(v) for k, v in event_dict.items()}


def _configure_logging(log_dir: Path) -> structlog.stdlib.BoundLogger:
    """Configure structured logging and isolate file execution logs strictly under log_dir."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "app.log"
    std_logger = logging.getLogger("sten_f")
    std_logger.setLevel(logging.INFO)

    noise_filter = WindowsSocketNoiseFilter()

    if not std_logger.handlers:
        rfh = RotatingFileHandler(
            log_file,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        rfh.setFormatter(logging.Formatter("%(message)s"))
        rfh.addFilter(noise_filter)
        std_logger.addHandler(rfh)

        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(logging.Formatter("%(message)s"))
        sh.addFilter(noise_filter)
        std_logger.addHandler(sh)

    for noise_src in ("tornado", "asyncio", "streamlit"):
        sub_logger = logging.getLogger(noise_src)
        sub_logger.addFilter(noise_filter)

    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.add_log_level,
            _redact_log_event,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
    return cast(structlog.stdlib.BoundLogger, structlog.get_logger("sten_f"))


logger: Final[structlog.stdlib.BoundLogger] = _configure_logging(settings.LOGS_DIR)
log: Final[structlog.stdlib.BoundLogger] = logger


# --- 3. Public Orchestration Layer ---


def run_async(coro: Coroutine[Any, Any, T]) -> T:
    """Execute async coroutine within synchronous Streamlit context.

    Args:
        coro: Asynchronous coroutine instance to execute.

    Returns:
        Awaited result of type T.
    """
    try:
        sniffio.current_async_library_cvar.set("asyncio")
    except Exception:
        pass

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    if running_loop is not None and running_loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()

    try:
        loop = asyncio.get_event_loop()
        if not loop.is_closed():
            return loop.run_until_complete(coro)
    except RuntimeError:
        pass

    return asyncio.run(coro)


def run_scoped(
    scope_ctx: AbstractAsyncContextManager[S],
    coro_fn: Callable[[S], Awaitable[T]],
) -> T:
    """Execute coroutine safely bounded by async context manager.

    Args:
        scope_ctx: Asynchronous context manager managing scope lifecycle.
        coro_fn: Callable accepting scope instance and returning awaitable.

    Returns:
        Result produced by coro_fn.
    """

    async def _runner() -> T:
        async with scope_ctx as s:
            return await coro_fn(s)

    return run_async(_runner())


class DI:
    """Service resolver facade delegating to application container."""

    @staticmethod
    def get_journal_service() -> AbstractAsyncContextManager[JournalService]:
        """Resolve journal service scope context.

        Returns:
            Async context manager yielding JournalService.
        """
        from app.application_services import container

        return container.journal_service_scope()

    @staticmethod
    def get_master_service() -> AbstractAsyncContextManager[MasterService]:
        """Resolve master service scope context.

        Returns:
            Async context manager yielding MasterService.
        """
        from app.application_services import container

        return container.master_service_scope()

    @staticmethod
    def get_ledger_service() -> AbstractAsyncContextManager[LedgerService]:
        """Resolve ledger service scope context.

        Returns:
            Async context manager yielding LedgerService.
        """
        from app.application_services import container

        return container.ledger_service_scope()

    @staticmethod
    def get_fiscal_year_service() -> AbstractAsyncContextManager[FiscalYearService]:
        """Resolve fiscal year service scope context.

        Returns:
            Async context manager yielding FiscalYearService.
        """
        from app.application_services import container

        return container.fiscal_year_service_scope()

    @staticmethod
    def get_ocr_service() -> GeminiOCRService:
        """Resolve OCR service instance.

        Returns:
            GeminiOCRService singleton or transient instance.
        """
        from app.application_services import container

        return container.get_ocr_service()

    @staticmethod
    def get_file_service() -> LocalFileService:
        """Resolve local file service instance.

        Returns:
            LocalFileService instance.
        """
        from app.application_services import container

        return container.get_file_service()

    @staticmethod
    def get_pdf_service() -> PDFService:
        """Resolve PDF service instance.

        Returns:
            PDFService instance.
        """
        from app.application_services import container

        return container.get_pdf_service()


def call_master(fn: Callable[[MasterService], Awaitable[T]]) -> T:
    """Execute MasterService coroutine within scoped session.

    Args:
        fn: Async callable taking MasterService.

    Returns:
        Result produced by fn.
    """
    return run_scoped(DI.get_master_service(), fn)


def call_journal(fn: Callable[[JournalService], Awaitable[T]]) -> T:
    """Execute JournalService coroutine within scoped session.

    Args:
        fn: Async callable taking JournalService.

    Returns:
        Result produced by fn.
    """
    return run_scoped(DI.get_journal_service(), fn)


def call_ledger(fn: Callable[[LedgerService], Awaitable[T]]) -> T:
    """Execute LedgerService coroutine within scoped session.

    Args:
        fn: Async callable taking LedgerService.

    Returns:
        Result produced by fn.
    """
    return run_scoped(DI.get_ledger_service(), fn)


def call_fiscal_year(fn: Callable[[FiscalYearService], Awaitable[T]]) -> T:
    """Execute FiscalYearService coroutine within scoped session.

    Args:
        fn: Async callable taking FiscalYearService.

    Returns:
        Result produced by fn.
    """
    return run_scoped(DI.get_fiscal_year_service(), fn)
