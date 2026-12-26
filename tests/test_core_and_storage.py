# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application_services import Container
from app.core_foundation import (
    call_fiscal_year,
    normalize_amount,
    settings,
)
from app.domain_contracts import (
    Abstract,
    Account,
    AccountType,
    Corporation,
    Counterparty,
    FiscalYear,
    Transaction,
    TransactionLine,
)
from app.external_services import LocalFileService
from app.storage_repository import (
    Base,
    SQLAlchemyLedgerRepository,
    SQLAlchemyMasterRepository,
    init_db,
    migrate_legacy_data_to_data_dir,
)


# --- 1. Core Foundation & Utility Tests ---
@pytest.mark.parametrize(
    ("input_val", "expected"),
    [
        (None, 0),
        ("", 0),
        ("   ", 0),
        (1000, 1000),
        (-500, -500),
        (1234.56, 1235),
        (1234.4, 1234),
        ("１２，３４５円", 0),
        ("１２，３４５", 12345),
        (" 1,000,000 ", 1000000),
        ("　５００　", 500),
        ("invalid_string", 0),
        ("¥1000", 0),
        ("1,234.5", 1235),
        (float("nan"), 0),
        (float("inf"), 0),
        (float("-inf"), 0),
        (True, 0),
        (False, 0),
    ],
)
def test_normalize_amount_with_various_inputs_returns_expected_integer(
    input_val: object, expected: int
) -> None:
    """Verify amount cleansing, Zenkaku conversion, and rounding invariants."""
    # Arrange & Act
    actual = normalize_amount(input_val)

    # Assert
    assert actual == expected
    assert isinstance(actual, int)


# --- 2. Storage & Backup External Services Tests ---
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("corp_input", "expected_suffix"),
    [
        ("株式会社テスト商事", "テスト商事"),
        ("合同会社サンプル", "サンプル"),
        ("有限会社オメガ", "オメガ"),
        ("単独商店", "単独商店"),
    ],
)
async def test_local_file_service_save_evidence_for_transaction_strips_corporate_prefixes(
    tmp_path: Path, corp_input: str, expected_suffix: str
) -> None:
    """Verify corporate prefixes are properly stripped from transaction evidence filename."""
    # Arrange
    service = LocalFileService(base_dir=tmp_path)
    raw_data = b"%PDF-1.4 sample content"
    tx_id = 42

    # Act
    saved_tx_path_str = await service.save_evidence_for_transaction(
        file_bytes=raw_data,
        transaction_id=tx_id,
        date_obj=date(2026, 4, 1),
        amount=25000,
        corp_name=corp_input,
    )
    saved_tx_path = Path(saved_tx_path_str)

    # Assert
    assert saved_tx_path.is_file()
    assert saved_tx_path.read_bytes() == raw_data
    assert f"20260401_25000_{expected_suffix}_{tx_id}.pdf" in saved_tx_path.name


def test_local_file_service_default_path_and_resolve_evidence_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify LocalFileService defaults to settings.STORAGE_DIR and resolves relative paths."""
    # Arrange
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    sample_file = storage_dir / "2026_test.pdf"
    sample_file.write_bytes(b"pdf-content")
    monkeypatch.setattr(settings, "STORAGE_DIR", storage_dir)

    # Act & Assert 1: Default initialization
    svc = LocalFileService()
    assert svc.storage_dir == storage_dir

    # Act & Assert 2: Exact path resolution
    resolved_exact = svc.resolve_evidence_path(str(sample_file))
    assert resolved_exact == sample_file

    # Act & Assert 3: Relocated / basename fallback resolution
    relocated_path_str = f"/old/machine/path/to/{sample_file.name}"
    resolved_fallback = svc.resolve_evidence_path(relocated_path_str)
    assert resolved_fallback == sample_file

    # Act & Assert 4: Windows-formatted path fallback (POSIX migration safety)
    windows_path_str = rf"Z:\OldMachine\STEN-F\data\storage\{sample_file.name}"
    assert svc.resolve_evidence_path(windows_path_str) == sample_file
    assert svc.resolve_evidence_path(r"..\secret.env") is None

    # Act & Assert 5: Non-existent file returns None
    assert svc.resolve_evidence_path("non_existent_file.pdf") is None


def test_migrate_legacy_data_to_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify legacy root assets (bookkeeping.db, storage/, backups/, .env) migrate into data/."""
    # Arrange
    proj_root = tmp_path / "project"
    proj_root.mkdir()
    data_dir = proj_root / "data"
    storage_dir = data_dir / "storage"
    backup_dir = data_dir / "backups"

    legacy_db = proj_root / "bookkeeping.db"
    legacy_db.write_bytes(b"legacy-sqlite")
    legacy_wal = proj_root / "bookkeeping.db-wal"
    legacy_wal.write_bytes(b"legacy-wal")

    legacy_storage = proj_root / "storage"
    legacy_storage.mkdir()
    (legacy_storage / "old_receipt.pdf").write_bytes(b"pdf-data")

    legacy_backups = proj_root / "backups"
    legacy_backups.mkdir()
    old_snap = legacy_backups / "20260101_120000"
    old_snap.mkdir()
    (old_snap / "backup.txt").write_text("snap", encoding="utf-8")

    root_env = proj_root / ".env"
    root_env.write_text("GEMINI_API_KEY=testkey", encoding="utf-8")

    monkeypatch.setattr(settings, "PROJECT_ROOT", proj_root)
    monkeypatch.setattr(settings, "DATA_DIR", data_dir)
    monkeypatch.setattr(settings, "STORAGE_DIR", storage_dir)
    monkeypatch.setattr(settings, "BACKUP_DIR", backup_dir)
    monkeypatch.setattr(settings, "DB_NAME", "sten_f.db")

    # Act 1: Run migration
    migrate_legacy_data_to_data_dir()

    # Assert 1: Assets properly migrated
    assert (data_dir / "sten_f.db").read_bytes() == b"legacy-sqlite"
    assert (data_dir / "sten_f.db-wal").read_bytes() == b"legacy-wal"
    assert (storage_dir / "old_receipt.pdf").read_bytes() == b"pdf-data"
    assert (backup_dir / "20260101_120000" / "backup.txt").read_text(
        encoding="utf-8"
    ) == "snap"
    assert (data_dir / ".env").read_text(encoding="utf-8") == "GEMINI_API_KEY=testkey"

    # Act 2: Re-run migration should not overwrite existing target assets
    (data_dir / "sten_f.db").write_bytes(b"modified-sten-f-db")
    migrate_legacy_data_to_data_dir()
    assert (data_dir / "sten_f.db").read_bytes() == b"modified-sten-f-db"


# --- 3. Persistence Repository Tests ---
@pytest.mark.asyncio
async def test_master_repository_system_settings_crud_lifecycle(
    container: Container,
) -> None:
    """Verify CRUD lifecycle of system settings in SQLAlchemyMasterRepository."""
    # Arrange
    async with container.session_scope() as session:
        repo = SQLAlchemyMasterRepository(session)

        # Act
        settings_record = await repo.get_system_settings()
        settings_record.backup_path = "/tmp/custom_backup"
        saved_s = await repo.save_system_settings(settings_record)
        fetched_s = await repo.get_system_settings()

        # Assert
        assert saved_s.backup_path == "/tmp/custom_backup"
        assert fetched_s.backup_path == "/tmp/custom_backup"


@pytest.mark.asyncio
async def test_master_repository_corporation_crud_lifecycle(
    container: Container,
) -> None:
    """Verify Corporation persistence lifecycle in SQLAlchemyMasterRepository."""
    # Arrange
    async with container.session_scope() as session:
        repo = SQLAlchemyMasterRepository(session)

        # Act
        corp = await repo.get_corporation()
        if corp is None:
            corp = Corporation(name="初期法人名")
        corp.name = "合同会社ゴールデン"
        saved_c = await repo.save_corporation(corp)
        refetched = await repo.get_corporation()

        # Assert
        assert saved_c.name == "合同会社ゴールデン"
        assert isinstance(refetched, Corporation)
        assert refetched.name == "合同会社ゴールデン"


@pytest.mark.asyncio
async def test_master_repository_fiscal_year_crud_and_nonexistent_lookups(
    container: Container,
) -> None:
    """Verify FiscalYear CRUD and boundary checks on nonexistent IDs in SQLAlchemyMasterRepository."""
    # Arrange
    async with container.session_scope() as session:
        repo = SQLAlchemyMasterRepository(session)
        test_fy = FiscalYear(
            name="リポジトリテスト期",
            start_date=date(2025, 1, 1),
            end_date=date(2025, 12, 31),
            period_number=10,
            status="OPEN",
        )

        # Act
        saved_fy = await repo.save_fiscal_year(test_fy)
        assert saved_fy.id is not None
        fetched_fy = await repo.get_fiscal_year(saved_fy.id)
        non_existent_fy = await repo.get_fiscal_year(999999)
        delete_success = await repo.delete_fiscal_year(saved_fy.id)
        delete_non_existent = await repo.delete_fiscal_year(999999)

        # Assert
        assert isinstance(fetched_fy, FiscalYear)
        assert fetched_fy.id == saved_fy.id
        assert fetched_fy.name == "リポジトリテスト期"
        assert fetched_fy.period_number == 10
        assert fetched_fy.status == "OPEN"
        assert fetched_fy.start_date == date(2025, 1, 1)
        assert fetched_fy.end_date == date(2025, 12, 31)
        assert non_existent_fy is None
        assert delete_success is True
        assert delete_non_existent is False


@pytest.mark.asyncio
async def test_master_repository_account_crud_and_nonexistent_deletion(
    container: Container,
) -> None:
    """Verify Account CRUD operations and nonexistent deletion contract."""
    # Arrange
    async with container.session_scope() as session:
        repo = SQLAlchemyMasterRepository(session)
        new_account = Account(code="9999", name="テスト科目", type=AccountType.SGA)

        # Act
        saved_acc = await repo.save_account(new_account)
        assert saved_acc.id is not None
        all_accs = await repo.get_accounts()
        delete_success = await repo.delete_account(saved_acc.id)
        delete_fail = await repo.delete_account(999999)

        # Assert
        assert any(a.code == "9999" and a.name == "テスト科目" for a in all_accs)
        assert delete_success is True
        assert delete_fail is False


@pytest.mark.asyncio
async def test_master_repository_counterparty_and_abstract_crud(
    container: Container,
) -> None:
    """Verify Counterparty and Abstract entity persistence and keyword searches."""
    # Arrange
    async with container.session_scope() as session:
        repo = SQLAlchemyMasterRepository(session)
        first_acc = (await repo.get_accounts())[0]
        assert first_acc.id is not None

        # Act
        cp = await repo.save_counterparty(
            Counterparty(
                name="リポジトリ専用取引先",
                trade_name="専用屋号カフェ",
                invoice_number="9876543210123",
            )
        )
        assert cp.id is not None
        assert cp.trade_name == "専用屋号カフェ"
        assert cp.invoice_number == "T9876543210123"

        matched_cp = await repo.get_counterparty_by_keyword("専用取引先")
        matched_by_trade = await repo.get_counterparty_by_keyword("専用屋号")
        matched_by_inv_digits = await repo.get_counterparty_by_keyword("9876543210123")
        matched_by_inv_full = await repo.get_counterparty_by_keyword("T9876543210123")
        unmatched_cp = await repo.get_counterparty_by_keyword("存在しない取引先名XYZ")

        ab = await repo.save_abstract(
            Abstract(account_id=first_acc.id, text="テスト摘要")
        )
        assert ab.id is not None
        all_abs = await repo.get_abstracts()

        delete_cp_res = await repo.delete_counterparty(cp.id)
        delete_cp_nonexistent = await repo.delete_counterparty(999999)
        delete_ab_res = await repo.delete_abstract(ab.id)
        delete_ab_nonexistent = await repo.delete_abstract(999999)

        # Assert
        assert isinstance(matched_cp, Counterparty)
        assert matched_cp.id == cp.id
        assert matched_cp.name == "リポジトリ専用取引先"
        assert matched_by_trade is not None and matched_by_trade.id == cp.id
        assert matched_by_inv_digits is not None and matched_by_inv_digits.id == cp.id
        assert matched_by_inv_full is not None and matched_by_inv_full.id == cp.id
        assert unmatched_cp is None
        assert any(a.id == ab.id and a.text == "テスト摘要" for a in all_abs)
        assert delete_cp_res is True
        assert delete_cp_nonexistent is False
        assert delete_ab_res is True
        assert delete_ab_nonexistent is False


@pytest.mark.asyncio
async def test_ledger_repository_operations(container: Container) -> None:
    """Verify CRUD, evidence path updates, and query aggregation in ledger repository."""
    # Arrange
    async with container.session_scope() as session:
        master_repo = SQLAlchemyMasterRepository(session)
        ledger_repo = SQLAlchemyLedgerRepository(session)

        accounts = await master_repo.get_accounts()
        acc1, acc2 = accounts[0], accounts[1]
        assert acc1.id is not None and acc2.id is not None

        tx = Transaction(
            date=date.today(),
            description="Golden Transaction",
            lines=[
                TransactionLine(account_id=acc1.id, debit=5000, credit=0),
                TransactionLine(account_id=acc2.id, debit=0, credit=5000),
            ],
            counterparty="ゴールデン顧客",
        )

        # Act
        tx_id = await ledger_repo.add_transaction(tx)
        await ledger_repo.commit()
        txs = await ledger_repo.get_transactions()
        saved = next((t for t in txs if t.id == tx_id), None)
        has_tx = await ledger_repo.has_transactions_for_account(acc1.id)

        # Rule 1 checks: Direct UPDATE, DELETE, and post-update of evidence are strictly prohibited
        assert saved is not None
        with pytest.raises(NotImplementedError):
            await ledger_repo.update_evidence_path(tx_id, "/storage/receipt.pdf")
        with pytest.raises(NotImplementedError):
            await ledger_repo.update_transaction(saved)
        with pytest.raises(NotImplementedError):
            await ledger_repo.delete_transaction(tx_id)

        # Reversing entry creation
        rev_id = await ledger_repo.reverse_transaction(tx_id, reason="誤入力取消")
        await ledger_repo.commit()
        txs_after = await ledger_repo.get_transactions()
        rev_saved = next((t for t in txs_after if t.id == rev_id), None)
        updated = next(t for t in txs_after if t.id == tx_id)

        # Assert
        assert tx_id > 0
        assert rev_id > 0
        assert isinstance(saved, Transaction)
        assert saved.id == tx_id
        assert saved.description == "Golden Transaction"
        assert updated.description == saved.description
        assert len(updated.lines) == len(saved.lines)
        assert saved.counterparty == "ゴールデン顧客"
        assert len(saved.lines) == 2
        assert has_tx is True
        assert rev_saved is not None
        assert "[取消: 誤入力取消]" in rev_saved.description
        assert any(
            ln.account_id == acc1.id and ln.credit == 5000 for ln in rev_saved.lines
        )


@pytest.mark.asyncio
async def test_ledger_repository_get_transactions_filtered_by_date_range(
    container: Container,
) -> None:
    """Verify transaction querying with date boundary filters."""
    # Arrange
    async with container.session_scope() as session:
        master_repo = SQLAlchemyMasterRepository(session)
        ledger_repo = SQLAlchemyLedgerRepository(session)
        accounts = await master_repo.get_accounts()
        acc1, acc2 = accounts[0], accounts[1]
        assert acc1.id is not None and acc2.id is not None

        target_date = date.today()
        tx_today = Transaction(
            date=target_date,
            description="日付フィルタテスト（本日）",
            lines=[
                TransactionLine(account_id=acc1.id, debit=1000, credit=0),
                TransactionLine(account_id=acc2.id, debit=0, credit=1000),
            ],
        )
        tx_past = Transaction(
            date=target_date - timedelta(days=10),
            description="日付フィルタテスト（過去）",
            lines=[
                TransactionLine(account_id=acc1.id, debit=2000, credit=0),
                TransactionLine(account_id=acc2.id, debit=0, credit=2000),
            ],
        )

        id_today = await ledger_repo.add_transaction(tx_today)
        id_past = await ledger_repo.add_transaction(tx_past)
        await ledger_repo.commit()

        # Act
        filtered_txs = await ledger_repo.get_transactions(
            start_date=target_date, end_date=target_date
        )

        # Assert
        filtered_ids = [t.id for t in filtered_txs]
        assert id_today in filtered_ids
        assert id_past not in filtered_ids


# --- 4. Database Schema Auto-Migration Test ---
@pytest.mark.asyncio
async def test_database_auto_migration_backup_path_injects_missing_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify auto-migration script safely injects missing backup_path column on legacy schema."""
    # Arrange
    temp_db_file = tmp_path / "test_migration.db"
    temp_db_url = f"sqlite+aiosqlite:///{temp_db_file}"
    temp_engine = create_async_engine(temp_db_url)

    monkeypatch.setattr(settings, "DATABASE_URL", temp_db_url)

    try:
        async with temp_engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE system_config (id INTEGER PRIMARY KEY AUTOINCREMENT, ai_api_key TEXT)"
                )
            )
            await conn.execute(
                text("INSERT INTO system_config (ai_api_key) VALUES ('test-key')")
            )

        # Act
        await init_db(temp_engine)

        # Assert
        async with temp_engine.begin() as conn:
            result = await conn.execute(
                text("SELECT backup_path FROM system_config LIMIT 1")
            )
            row = result.fetchone()
            assert row is not None
            assert tuple(row) == (None,)
    finally:
        await temp_engine.dispose()


@pytest.mark.asyncio
async def test_seed_accounts_with_service_populates_defaults_idempotently(
    container: Container,
) -> None:
    """Verify seed_accounts_with_service seeds DEFAULT_ACCOUNTS and subsequent runs are no-ops."""
    # Arrange
    from app.storage_repository import seed_accounts_with_service

    async with container.master_service_scope() as service:
        # Act 1: Seed accounts into database
        await seed_accounts_with_service(service.repository)
        first_run_accounts = await service.get_accounts()

        # Assert 1: All default accounts populated
        assert len(first_run_accounts) >= 47

        # Act 2: Re-run seed on already populated database
        await seed_accounts_with_service(service.repository)
        second_run_accounts = await service.get_accounts()

        # Assert 2: No duplicate accounts inserted
        assert len(second_run_accounts) == len(first_run_accounts)


@pytest.mark.asyncio
async def test_call_fiscal_year_helper_function(
    container: Container,
) -> None:
    """Verify call_fiscal_year helper function executes under active scope."""
    # Arrange & Act: call_fiscal_year
    fys = call_fiscal_year(lambda s: s.master_service.get_fiscal_years())

    # Assert
    assert isinstance(fys, list)
    assert len(fys) > 0


@pytest.mark.asyncio
async def test_master_repository_save_counterparty_merges_on_matching_invoice_or_name(
    container: Container,
) -> None:
    """Verify save_counterparty updates existing record when ID is None but invoice_number or name matches."""
    # Arrange
    async with container.session_scope() as session:
        repo = SQLAlchemyMasterRepository(session)
        cp_initial = await repo.save_counterparty(
            Counterparty(
                name="インボイス名寄せテスト商事",
                invoice_number="T1111111111111",
            )
        )
        assert cp_initial.id is not None

        # Act 1: Same invoice_number, ID=None, updated name
        cp_updated_by_inv = await repo.save_counterparty(
            Counterparty(
                id=None,
                name="インボイス名寄せテスト商事（改名）",
                invoice_number="T1111111111111",
            )
        )

        # Assert 1: Same ID retained, name updated
        assert cp_updated_by_inv.id == cp_initial.id
        assert cp_updated_by_inv.name == "インボイス名寄せテスト商事（改名）"

        # Act 2: Same name, ID=None, new invoice_number
        cp_updated_by_name = await repo.save_counterparty(
            Counterparty(
                id=None,
                name="インボイス名寄せテスト商事（改名）",
                invoice_number="T2222222222222",
            )
        )

        # Assert 2: Same ID retained, invoice_number updated
        assert cp_updated_by_name.id == cp_initial.id
        assert cp_updated_by_name.invoice_number == "T2222222222222"


@pytest.mark.asyncio
async def test_ledger_repository_get_transactions_by_account_respects_occurred_at(
    container: Container,
) -> None:
    """Verify get_transactions_by_account filters and orders correctly using occurred_at per Rule 3."""
    async with container.session_scope() as session:
        master_repo = SQLAlchemyMasterRepository(session)
        ledger_repo = SQLAlchemyLedgerRepository(session)
        accounts = await master_repo.get_accounts()
        acc1, acc2 = accounts[0], accounts[1]
        assert acc1.id is not None and acc2.id is not None

        tx = Transaction(
            occurred_at=date(2026, 5, 20),
            description="Account Specific Dual-Timestamp Tx",
            lines=[
                TransactionLine(account_id=acc1.id, debit=12000, credit=0),
                TransactionLine(account_id=acc2.id, debit=0, credit=12000),
            ],
        )
        tx_id = await ledger_repo.add_transaction(tx)
        await ledger_repo.commit()

        # Query matching range by occurred_at
        txs = await ledger_repo.get_transactions_by_account(
            account_id=acc1.id,
            start_date=date(2026, 5, 1),
            end_date=date(2026, 5, 31),
        )
        assert any(t.id == tx_id for t in txs)

        # Query outside range by occurred_at
        txs_outside = await ledger_repo.get_transactions_by_account(
            account_id=acc1.id,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 30),
        )
        assert not any(t.id == tx_id for t in txs_outside)


@pytest.mark.asyncio
async def test_ledger_repository_add_transaction_unbalanced_raises_value_error(
    container: Container,
) -> None:
    """Verify add_transaction enforces Zero-Tolerance Balance (Rule 2) defense-in-depth at persistence barrier."""
    async with container.session_scope() as session:
        master_repo = SQLAlchemyMasterRepository(session)
        ledger_repo = SQLAlchemyLedgerRepository(session)
        accounts = await master_repo.get_accounts()
        acc1, acc2 = accounts[0], accounts[1]
        assert acc1.id is not None and acc2.id is not None

        # Bypass pydantic validation directly by modifying lines post-creation or construct invalid lines
        tx = Transaction(
            occurred_at=date(2026, 5, 20),
            description="Balanced Initially",
            lines=[
                TransactionLine(account_id=acc1.id, debit=1000, credit=0),
                TransactionLine(account_id=acc2.id, debit=0, credit=1000),
            ],
        )
        # Corrupt balance
        tx.lines[0].debit = 9999

        with pytest.raises(ValueError, match="Zero-Tolerance Balance Violation"):
            await ledger_repo.add_transaction(tx)


@pytest.mark.asyncio
async def test_counterparty_tax_rate_decimal_and_legacy_real_compatibility(
    tmp_path: Path,
) -> None:
    """Verify Counterparty.tax_rate stores Decimal and reads legacy REAL columns without loss."""
    coerced = Counterparty.model_validate({"name": "浮動小数点検証", "tax_rate": 0.08})
    assert coerced.tax_rate == Decimal("0.08")

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'tax_rate_legacy.db'}"
    test_engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(test_engine, expire_on_commit=False)
    try:
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with session_factory() as session:
            repo = SQLAlchemyMasterRepository(session)
            saved = await repo.save_counterparty(
                Counterparty(name="軽減税率業者", tax_rate=Decimal("0.08"))
            )
            assert saved.tax_rate == Decimal("0.08")

        # Insert raw REAL directly to simulate legacy SQLite storage before Numeric(5, 4)
        async with test_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO counterparties (name, tax_rate) VALUES ('レガシー業者', 0.10)"
                )
            )

        async with session_factory() as session:
            repo = SQLAlchemyMasterRepository(session)
            loaded = await repo.get_counterparty_by_keyword("レガシー業者")
            assert loaded is not None
            assert isinstance(loaded.tax_rate, Decimal)
            assert loaded.tax_rate == Decimal("0.10")
    finally:
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_audit_save_system_settings_preserves_unspecified_backup_path(
    container: Container,
) -> None:
    """M-1: Verify partial SystemSettings update preserves existing backup_path."""
    from app.domain_contracts import SystemSettings

    async with container.session_scope() as session:
        repo = SQLAlchemyMasterRepository(session)
        initial = await repo.get_system_settings()
        initial.backup_path = "/tmp/preserved_backup"
        initial.ai_api_key = "old-key"
        await repo.save_system_settings(initial)

        # Update only ai_api_key without specifying backup_path
        await repo.save_system_settings(SystemSettings(ai_api_key="new-key"))
        fetched = await repo.get_system_settings()
        assert fetched.ai_api_key == "new-key"
        assert fetched.backup_path == "/tmp/preserved_backup"
