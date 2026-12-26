# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

"""Regression tests for STEN-F Bug Fix Batch 1 (BUG-01 to BUG-10)."""

from __future__ import annotations

from contextlib import closing
from datetime import date
import io
from pathlib import Path
import sqlite3
import time
from unittest.mock import AsyncMock, patch
import zipfile

import httpx
from PIL import Image
from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
import streamlit as st
from streamlit.runtime.scriptrunner_utils.exceptions import StopException

from app.ai_ocr_service.client import GeminiOCRService, _is_retryable_ocr_error
from app.application_services import Container
from app.core_foundation import Settings, parse_strict_amount, settings
from app.domain_contracts import (
    Account,
    AccountType,
    Counterparty,
    SystemSettings,
    Transaction,
    TransactionLine,
)
from app.storage_repository import database as db_mod
from app.storage_repository.database import _ColumnMigration, init_db
from app.ui.journal_entry_section import _submit_voucher_transaction
from app.ui.master_catalog_sections import _execute_commit_plan
from app.ui.master_helpers import CommitPlan
import backup_manager


# ---------------------------------------------------------------------------
# BUG-01: init_db backfill vs immutability trigger
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug01_init_db_backfills_null_timestamps_with_existing_trigger(
    tmp_path: Path,
) -> None:
    """Verify init_db safely backfills NULL occurred_at/recorded_at and restores trigger."""
    db_file = tmp_path / "bug01_backfill.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    try:
        await init_db(target_engine=eng)
        async with eng.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO transactions (date, description, is_deleted) "
                    "VALUES ('2026-01-15', 'legacy_null', 0)"
                )
            )

        await init_db(target_engine=eng)

        async with eng.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT occurred_at, recorded_at FROM transactions "
                        "WHERE description = 'legacy_null'"
                    )
                )
            ).one()
            assert row[0] == "2026-01-15"
            assert row[1] is not None

        async with eng.begin() as conn:
            with pytest.raises(IntegrityError, match="prohibited by Rule 1"):
                await conn.execute(
                    text("UPDATE transactions SET description = 'tampered'")
                )
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_bug01_init_db_preserves_trigger_on_backfill_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify trigger stays intact if a migration backfill fails inside init_db."""
    db_file = tmp_path / "bug01_rollback.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    try:
        await init_db(target_engine=eng)
        bad_mig = _ColumnMigration(
            table="transactions",
            column="__test_fail_col",
            ddl="ALTER TABLE transactions ADD COLUMN __test_fail_col TEXT",
            backfill_sql="UPDATE transactions SET nonexistent_col = 1",
        )
        monkeypatch.setattr(
            db_mod, "_COLUMN_MIGRATIONS", (*db_mod._COLUMN_MIGRATIONS, bad_mig)
        )

        with pytest.raises(Exception):
            await init_db(target_engine=eng)

        async with eng.connect() as conn:
            trigs = {
                r[0]
                for r in (
                    await conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='trigger'")
                    )
                ).all()
            }
            assert {
                "trg_transactions_no_update",
                "trg_transactions_no_delete",
                "trg_transaction_lines_no_update",
                "trg_transaction_lines_no_delete",
            }.issubset(trigs)

            await conn.execute(
                text(
                    "INSERT INTO transactions (date, occurred_at, recorded_at, description, is_deleted) "
                    "VALUES ('2026-01-01', '2026-01-01', '2026-01-01 00:00:00', 'keep', 0)"
                )
            )
            await conn.commit()

        async with eng.begin() as conn:
            with pytest.raises(IntegrityError, match="prohibited by Rule 1"):
                await conn.execute(
                    text("UPDATE transactions SET description = 'tampered'")
                )
    finally:
        await eng.dispose()


# ---------------------------------------------------------------------------
# BUG-02: SQLite hot backup hang under EXCLUSIVE lock
# ---------------------------------------------------------------------------


def test_bug02_run_backup_fails_fast_on_exclusive_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify run_backup aborts cleanly within timeout instead of hanging on EXCLUSIVE lock."""
    data_dir = tmp_path / "data"
    backup_dir = tmp_path / "backups"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "sten_f.db"

    with closing(sqlite3.connect(str(db_file))) as init_conn:
        init_conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT)")
        init_conn.commit()

    monkeypatch.setattr(backup_manager, "_CONFIG_FILE", data_dir / "backup_config.json")
    monkeypatch.setattr(backup_manager, "get_backup_dir", lambda: backup_dir)
    monkeypatch.setattr(backup_manager, "_SQLITE_BACKUP_TIMEOUT_SEC", 0.5)

    lock_conn = sqlite3.connect(str(db_file), isolation_level=None)
    try:
        lock_conn.execute("BEGIN EXCLUSIVE")
        lock_conn.execute("INSERT INTO t (val) VALUES ('locked_row')")
        started = time.monotonic()
        res = backup_manager.run_backup(app_name="locktest", source_dir=str(data_dir))
        elapsed = time.monotonic() - started
    finally:
        lock_conn.execute("ROLLBACK")
        lock_conn.close()

    assert elapsed < 3.0
    assert res["success"] is False
    assert "ホットバックアップに失敗" in str(res["message"])


# ---------------------------------------------------------------------------
# BUG-03: CLOSED fiscal year account immutability
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug03_closed_fy_account_code_name_type_immutable_description_allowed(
    container: Container,
) -> None:
    """Verify code/name/type of accounts used in CLOSED FY cannot be mutated, description can."""
    today_year = date.today().year
    async with container.master_service_scope() as ms:
        acc_cash = next(a for a in await ms.get_accounts() if a.code == "1110")
        acc_exp = await ms.save_account(
            Account(
                code="6170", name="消耗品費", type=AccountType.SGA, description="旧"
            )
        )
        await ms.save_account(
            Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
        )
        fy1 = (await ms.get_fiscal_years())[0]
        assert fy1.id is not None and acc_cash.id is not None and acc_exp.id is not None

    async with container.journal_service_scope() as js:
        await js.add_journal_entry(
            Transaction(
                occurred_at=date(today_year, 5, 1),
                description="消耗品購入",
                lines=[
                    TransactionLine(account_id=acc_exp.id, debit=1200, credit=0),
                    TransactionLine(account_id=acc_cash.id, debit=0, credit=1200),
                ],
            )
        )

    async with container.fiscal_year_service_scope() as fys:
        await fys.close_fiscal_year(fy1.id, next_fy_name=f"FY{today_year + 1}")

    async with container.master_service_scope() as ms:
        with pytest.raises(ValueError, match="締め済み"):
            await ms.save_account(
                Account(
                    id=acc_exp.id,
                    code="6170",
                    name="会議費",
                    type=AccountType.SGA,
                )
            )
        with pytest.raises(ValueError, match="締め済み"):
            await ms.save_account(
                Account(
                    id=acc_exp.id,
                    code="6175",
                    name="消耗品費",
                    type=AccountType.SGA,
                )
            )
        with pytest.raises(ValueError, match="締め済み|仕訳で使用"):
            await ms.save_account(
                Account(
                    id=acc_exp.id,
                    code="6170",
                    name="消耗品費",
                    type=AccountType.COST_OF_SALES,
                )
            )
        updated = await ms.save_account(
            Account(
                id=acc_exp.id,
                code="6170",
                name="消耗品費",
                type=AccountType.SGA,
                description="新メモ",
            )
        )
        assert updated.description == "新メモ"

    async with container.ledger_service_scope() as ls:
        rpt = await ls.generate_financial_report(fy1.id)
        sga_rows = [r for r in rpt.sga.rows if r.balance != 0]
        assert len(sga_rows) == 1
        assert sga_rows[0].account_code == "6170"
        assert sga_rows[0].account_name == "消耗品費"


# ---------------------------------------------------------------------------
# BUG-04: backup_config.json malformed JSON types / whitespace
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_json",
    ["null", "[]", '"abc"', '{"backup_dir": 123}', '{"backup_dir": "   "}'],
)
def test_bug04_get_backup_dir_handles_malformed_json_types_and_whitespace(
    raw_json: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify get_backup_dir falls back safely for non-dict, non-string, or blank backup_dir."""
    cfg = tmp_path / "backup_config.json"
    cfg.write_text(raw_json, encoding="utf-8")
    default_dir = tmp_path / "backups"
    monkeypatch.setattr(backup_manager, "_CONFIG_FILE", cfg)
    monkeypatch.setattr(backup_manager, "_DEFAULT_BACKUP_DIR", default_dir)
    monkeypatch.delenv("BACKUP_DIR", raising=False)

    assert backup_manager.get_backup_dir() == default_dir.resolve()


# ---------------------------------------------------------------------------
# BUG-05: MasterService batch swap, delete+re-add, and rollback on DB error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug05_account_batch_swap_and_delete_readd(
    container: Container,
) -> None:
    """Verify save_accounts_batch supports code/name swaps and delete+re-add atomically."""
    async with container.master_service_scope() as ms:
        a1 = await ms.save_account(
            Account(code="9901", name="科目A", type=AccountType.SGA)
        )
        a2 = await ms.save_account(
            Account(code="9902", name="科目B", type=AccountType.SGA)
        )
        assert a1.id is not None and a2.id is not None

        # Swap both code and name in one batch
        await ms.save_accounts_batch(
            [
                Account(id=a1.id, code="9902", name="科目B", type=AccountType.SGA),
                Account(id=a2.id, code="9901", name="科目A", type=AccountType.SGA),
            ]
        )
        after_swap = {
            a.id: (a.code, a.name)
            for a in await ms.get_accounts()
            if a.id in (a1.id, a2.id)
        }
        assert after_swap[a1.id] == ("9902", "科目B")
        assert after_swap[a2.id] == ("9901", "科目A")

        # Delete 9901 (a2) and re-add 9901 in the same batch
        await ms.save_accounts_batch(
            [Account(code="9901", name="新規科目", type=AccountType.SGA)],
            delete_ids=[a2.id],
        )
        after_readd = [a for a in await ms.get_accounts() if a.code == "9901"]
        assert len(after_readd) == 1
        assert after_readd[0].name == "新規科目"


@pytest.mark.asyncio
async def test_bug05_counterparty_batch_swap_name_and_invoice(
    container: Container,
) -> None:
    """Verify save_counterparties_batch supports swapping name and invoice_number atomically."""
    async with container.master_service_scope() as ms:
        c1 = await ms.save_counterparty(
            Counterparty(name="取引先A", invoice_number="T1111111111111")
        )
        c2 = await ms.save_counterparty(
            Counterparty(name="取引先B", invoice_number="T2222222222222")
        )
        assert c1.id is not None and c2.id is not None

        await ms.save_counterparties_batch(
            [
                Counterparty(id=c1.id, name="取引先B", invoice_number="T2222222222222"),
                Counterparty(id=c2.id, name="取引先A", invoice_number="T1111111111111"),
            ]
        )
        after = {
            c.id: (c.name, c.invoice_number)
            for c in await ms.get_counterparties()
            if c.id in (c1.id, c2.id)
        }
        assert after[c1.id] == ("取引先B", "T2222222222222")
        assert after[c2.id] == ("取引先A", "T1111111111111")


@pytest.mark.asyncio
async def test_bug03_bug05_batch_blocks_closed_fy_and_3120_and_allows_name_swap(
    container: Container,
) -> None:
    """Verify save_accounts_batch enforces CLOSED-FY lock & 3120 guard, and supports name-only swap."""
    today_year = date.today().year
    async with container.master_service_scope() as ms:
        acc_cash = next(a for a in await ms.get_accounts() if a.code == "1110")
        acc_exp = await ms.save_account(
            Account(code="6170", name="消耗品費", type=AccountType.SGA)
        )
        acc_re = await ms.save_account(
            Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
        )
        a_x = await ms.save_account(
            Account(code="9911", name="名称X", type=AccountType.SGA)
        )
        a_y = await ms.save_account(
            Account(code="9912", name="名称Y", type=AccountType.SGA)
        )
        fy1 = (await ms.get_fiscal_years())[0]
        assert (
            fy1.id is not None
            and acc_cash.id is not None
            and acc_exp.id is not None
            and acc_re.id is not None
            and a_x.id is not None
            and a_y.id is not None
        )

    async with container.journal_service_scope() as js:
        await js.add_journal_entry(
            Transaction(
                occurred_at=date(today_year, 5, 1),
                description="消耗品",
                lines=[
                    TransactionLine(account_id=acc_exp.id, debit=500, credit=0),
                    TransactionLine(account_id=acc_cash.id, debit=0, credit=500),
                ],
            )
        )

    async with container.fiscal_year_service_scope() as fys:
        await fys.close_fiscal_year(fy1.id, next_fy_name=f"FY{today_year + 1}")

    async with container.master_service_scope() as ms:
        # CLOSED-FY account rename/code/type rejected in batch
        with pytest.raises(ValueError, match="締め済み"):
            await ms.save_accounts_batch(
                [
                    Account(
                        id=acc_exp.id,
                        code="6170",
                        name="別名",
                        type=AccountType.SGA,
                    )
                ]
            )
        # 3120 code change & type change rejected in batch
        with pytest.raises(ValueError, match="締め済み|繰越利益剰余金"):
            await ms.save_accounts_batch(
                [
                    Account(
                        id=acc_re.id,
                        code="3199",
                        name="繰越利益剰余金",
                        type=AccountType.EQUITY,
                    )
                ]
            )
        with pytest.raises(ValueError, match="締め済み|繰越利益剰余金"):
            await ms.save_accounts_batch(
                [
                    Account(
                        id=acc_re.id,
                        code="3120",
                        name="繰越利益剰余金",
                        type=AccountType.CURRENT_LIABILITY,
                    )
                ]
            )
        # Unused accounts name-only swap succeeds atomically
        await ms.save_accounts_batch(
            [
                Account(id=a_x.id, code="9911", name="名称Y", type=AccountType.SGA),
                Account(id=a_y.id, code="9912", name="名称X", type=AccountType.SGA),
            ]
        )
        swapped = {
            a.id: a.name for a in await ms.get_accounts() if a.id in (a_x.id, a_y.id)
        }
        assert swapped == {a_x.id: "名称Y", a_y.id: "名称X"}


def test_bug05_execute_commit_plan_rolls_back_on_db_error(
    clean_db: None,
) -> None:
    """Verify _execute_commit_plan stops on error and rolls back earlier rows in the batch."""
    plan = CommitPlan(
        to_save=[
            Account(code="9801", name="一時科目1", type=AccountType.SGA),
            Account(code="9802", name="一時科目2", type=AccountType.SGA),
            Account(code="9803", name="一時科目3", type=AccountType.SGA),
        ],
        to_delete=[],
        errors=[],
    )
    call_count = 0

    async def failing_save(ms: object, item: Account) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))
        assert hasattr(ms, "save_account")
        await ms.save_account(item, auto_commit=False)

    with patch.object(st, "error") as mock_error:
        ok = _execute_commit_plan(
            plan,
            failing_save,
            lambda _ms, _pk: AsyncMock(),
            "勘定科目",
        )

    assert ok is False
    assert call_count == 2
    mock_error.assert_called_once()
    assert "PendingRollback" not in str(mock_error.call_args[0][0])

    from app.core_foundation import call_master

    persisted_codes = {a.code for a in call_master(lambda ms: ms.get_accounts())}
    assert "9801" not in persisted_codes
    assert "9802" not in persisted_codes
    assert "9803" not in persisted_codes


# ---------------------------------------------------------------------------
# BUG-06: .env precedence & backup excludes .env
# ---------------------------------------------------------------------------


def test_bug06_root_env_overrides_data_env_and_backup_excludes_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify root .env overrides data/.env and run_backup excludes .env."""
    env_files = Settings.model_config.get("env_file")
    assert isinstance(env_files, tuple)
    assert len(env_files) == 2
    assert Path(env_files[0]).parent.name == "data"
    assert Path(env_files[1]).name == ".env"
    assert Path(env_files[1]).parent.name != "data"

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    data_env = tmp_path / "data" / ".env"
    root_env = tmp_path / ".env"
    data_env.parent.mkdir(parents=True, exist_ok=True)
    data_env.write_text("GEMINI_API_KEY=OLD_MIRRORED_KEY\n", encoding="utf-8")
    root_env.write_text("GEMINI_API_KEY=NEW_ROTATED_KEY\n", encoding="utf-8")

    class _TestSettings(BaseSettings):
        GEMINI_API_KEY: str | None = None
        model_config = SettingsConfigDict(
            env_file=(data_env, root_env),
            env_file_encoding="utf-8",
            extra="ignore",
        )

    assert _TestSettings().GEMINI_API_KEY == "NEW_ROTATED_KEY"

    # Backup excludes .env
    src = tmp_path / "src_data"
    src.mkdir()
    (src / ".env").write_text("GEMINI_API_KEY=secret\n", encoding="utf-8")
    with closing(sqlite3.connect(str(src / "sten_f.db"))) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.commit()
    dest = tmp_path / "backups"
    monkeypatch.setattr(backup_manager, "_CONFIG_FILE", src / "backup_config.json")
    monkeypatch.setattr(backup_manager, "get_backup_dir", lambda: dest)

    res = backup_manager.run_backup(app_name="envtest", source_dir=str(src))
    assert res["success"] is True
    with zipfile.ZipFile(str(res["destination"]), "r") as zf:
        assert ".env" not in zf.namelist()


# ---------------------------------------------------------------------------
# BUG-07: journal_tx_submitting resets on BaseException (StopException)
# ---------------------------------------------------------------------------


def test_bug07_journal_tx_submitting_resets_on_base_exception() -> None:
    """Verify journal_tx_submitting resets to False even when StopException interrupts submit."""
    st.session_state["journal_tx_submitting"] = True
    lines = [
        TransactionLine(account_id=1, debit=1000, credit=0),
        TransactionLine(account_id=2, debit=0, credit=1000),
    ]
    with patch(
        "app.ui.journal_entry_section.call_journal",
        side_effect=StopException(),
    ):
        with pytest.raises(StopException):
            _submit_voucher_transaction(
                0,
                0,
                date(2026, 5, 1),
                "テスト",
                "",
                "",
                lines,
                None,
                None,
            )

    assert st.session_state["journal_tx_submitting"] is False


# ---------------------------------------------------------------------------
# BUG-08: 64-bit integer overflow & scientific notation rejection
# ---------------------------------------------------------------------------


def test_bug08_rejects_overflow_and_scientific_notation_amounts() -> None:
    """Verify parse_strict_amount and TransactionLine enforce MAX_AMOUNT and reject scientific notation."""
    from app.core_foundation import MAX_AMOUNT

    assert parse_strict_amount(MAX_AMOUNT) == MAX_AMOUNT
    assert parse_strict_amount(-MAX_AMOUNT, allow_negative=True) == -MAX_AMOUNT

    for bad in ("1e20", "1E5", 10**19, MAX_AMOUNT + 1):
        with pytest.raises(ValueError):
            parse_strict_amount(bad)

    with pytest.raises(ValueError):
        parse_strict_amount(-(MAX_AMOUNT + 1), allow_negative=True)

    with pytest.raises(ValidationError):
        TransactionLine(account_id=1, debit=MAX_AMOUNT + 1, credit=0)


# ---------------------------------------------------------------------------
# BUG-09: httpx transient errors are retryable in GeminiOCRService
# ---------------------------------------------------------------------------


def test_bug09_httpx_transient_exceptions_are_retryable() -> None:
    """Verify httpx timeout/network/protocol errors are retried, while 400 HTTPStatusError is not."""
    req = httpx.Request("POST", "https://example.com")
    resp_400 = httpx.Response(400, request=req)
    assert _is_retryable_ocr_error(httpx.ReadTimeout("rt", request=req)) is True
    assert _is_retryable_ocr_error(httpx.ConnectTimeout("ct", request=req)) is True
    assert _is_retryable_ocr_error(httpx.ConnectError("ce", request=req)) is True
    assert (
        _is_retryable_ocr_error(httpx.RemoteProtocolError("rpe", request=req)) is True
    )
    assert (
        _is_retryable_ocr_error(
            httpx.HTTPStatusError("bad", request=req, response=resp_400)
        )
        is False
    )


# ---------------------------------------------------------------------------
# BUG-10: whitespace-only ai_api_key normalization & .env fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug10_whitespace_api_key_normalizes_and_falls_back_to_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify whitespace-only ai_api_key becomes None and OCR falls back to settings.GEMINI_API_KEY."""
    assert SystemSettings(ai_api_key="   ").ai_api_key is None

    buf = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    svc = GeminiOCRService()
    fake_ms = AsyncMock()
    fake_ms.get_system_settings.return_value = SystemSettings.model_construct(
        id=1, ai_api_key="   ", backup_path=None
    )

    class _FakeScope:
        async def __aenter__(self) -> object:
            return fake_ms

        async def __aexit__(self, *args: object) -> None:
            return None

    captured_keys: list[str | None] = []

    class _FakeClient:
        def __init__(self, api_key: str | None = None, **kwargs: object) -> None:
            captured_keys.append(api_key)

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "env-valid-key")
    from app.application_services.container import container as app_container

    with (
        patch.object(app_container, "master_service_scope", return_value=_FakeScope()),
        patch("app.ai_ocr_service.client.genai.Client", _FakeClient),
        patch.object(
            svc,
            "_call_gemini_api",
            AsyncMock(return_value='{"date":"2026-01-01","total_amount":100}'),
        ),
        patch(
            "app.ai_ocr_service.client._load_vendor_master_records",
            AsyncMock(return_value=[]),
        ),
    ):
        await svc.extract_receipt_data(png_bytes, "png")

    assert captured_keys == ["env-valid-key"]

    # Both DB and env whitespace-only -> ValueError without creating client
    captured_keys.clear()
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "   ")
    with (
        patch.object(app_container, "master_service_scope", return_value=_FakeScope()),
        patch("app.ai_ocr_service.client.genai.Client", _FakeClient),
    ):
        with pytest.raises(ValueError, match="APIキー"):
            await svc.extract_receipt_data(png_bytes, "png")
    assert captured_keys == []
