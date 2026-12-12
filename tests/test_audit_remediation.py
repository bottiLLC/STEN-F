# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

"""Regression tests covering all accounting and engineering audit remediations."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import fitz
import pandas as pd
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.ai_ocr_service.matching import validate_receipt_structure
from app.application_services import Container
from app.application_services.fiscal_year_service import _build_rollover_lines
from app.core_foundation import parse_strict_amount
from app.domain_contracts import (
    DEFAULT_ACCOUNTS,
    Account,
    AccountType,
    Corporation,
    Counterparty,
    FinancialReport,
    FinancialSection,
    FiscalYear,
    ReceiptData,
    Transaction,
    TransactionLine,
    TrialBalanceRow,
    VendorMasterRecord,
    compute_next_fiscal_year_dates,
    identify_cancelled_transaction_ids,
)
from app.file_storage_service import LocalFileService
from app.pdf_report_service import PDFService
from app.storage_repository.database import (
    TransactionLineTable,
    TransactionTable,
    engine,
)
from app.ui.journal_helpers import (
    parse_voucher_editor_lines,
    validate_voucher_editor_lines,
)
from backup_manager import run_backup


@pytest.mark.asyncio
async def test_db_partial_unique_index_and_immutability_triggers(
    container: Container,
) -> None:
    """Verify DB enforces partial unique index on reversed_transaction_id and blocks UPDATE/DELETE."""
    async with container.journal_service_scope() as js:
        accs = await js.repository.get_accounts()
        acc_cash = next(a for a in accs if a.code == "1110")
        acc_sales = next(a for a in accs if a.code == "4110")
        assert acc_cash.id is not None and acc_sales.id is not None

        tx_id = await js.add_journal_entry(
            Transaction(
                occurred_at=date(date.today().year, 5, 1),
                description="売上計上",
                lines=[
                    TransactionLine(account_id=acc_cash.id, debit=10000, credit=0),
                    TransactionLine(account_id=acc_sales.id, debit=0, credit=10000),
                ],
            )
        )
        await js.reverse_journal_entry(tx_id, reason="初回取消")

        # Direct repository reverse_transaction bypassing service check must hit DB unique index
        with pytest.raises(IntegrityError):
            await js.repository.reverse_transaction(tx_id, reason="競合二重取消")
            await js.repository.commit()

    # DB triggers must abort raw SQL UPDATE and DELETE on transactions and transaction_lines
    async with engine.begin() as conn:
        with pytest.raises(IntegrityError, match="prohibited by Rule 1"):
            await conn.execute(
                text("UPDATE transactions SET description = '改ざん' WHERE id = :id"),
                {"id": tx_id},
            )
        with pytest.raises(IntegrityError, match="prohibited by Rule 1"):
            await conn.execute(
                text("DELETE FROM transactions WHERE id = :id"),
                {"id": tx_id},
            )
        with pytest.raises(IntegrityError, match="prohibited by Rule 1"):
            await conn.execute(
                text(
                    "UPDATE transaction_lines SET debit = 99999 WHERE transaction_id = :id"
                ),
                {"id": tx_id},
            )
        with pytest.raises(IntegrityError, match="prohibited by Rule 1"):
            await conn.execute(
                text("DELETE FROM transaction_lines WHERE transaction_id = :id"),
                {"id": tx_id},
            )


@pytest.mark.asyncio
async def test_general_ledger_handles_naive_aware_and_opening_priority(
    container: Container,
) -> None:
    """Verify G/L normalizes naive/aware recorded_at and sorts opening balance before same-day entries."""
    today_year = date.today().year
    jan1 = date(today_year, 1, 1)

    async with container.master_service_scope() as ms:
        accs = await ms.get_accounts()
        acc_cash = next(a for a in accs if a.code == "1110")
        acc_sales = next(a for a in accs if a.code == "4110")
        acc_cap = await ms.save_account(
            Account(code="3110", name="資本金", type=AccountType.EQUITY)
        )
        fys = await ms.get_fiscal_years()
        fy_id = fys[0].id
        assert fy_id is not None and acc_cash.id is not None
        assert acc_sales.id is not None and acc_cap.id is not None

    # Insert regular Jan 1 sale first (naive recorded_at via raw ORM)
    async with container.session_scope() as session:
        tx_sale = TransactionTable(
            occurred_at=jan1,
            date=jan1,
            recorded_at=datetime(today_year, 1, 1, 10, 0, 0),  # naive
            description="元日売上",
            is_deleted=False,
        )
        session.add(tx_sale)
        await session.flush()
        session.add_all(
            [
                TransactionLineTable(
                    transaction_id=tx_sale.id,
                    account_id=acc_cash.id,
                    debit=50000,
                    credit=0,
                ),
                TransactionLineTable(
                    transaction_id=tx_sale.id,
                    account_id=acc_sales.id,
                    debit=0,
                    credit=50000,
                ),
            ]
        )
        await session.commit()

    # Register opening balance on the same date afterwards (aware UTC recorded_at)
    async with container.journal_service_scope() as js:
        await js.register_opening_balance(
            jan1,
            debit_balances={str(acc_cash.id): "1000000"},
            credit_balances={str(acc_cap.id): "1000000"},
        )

    async with container.ledger_service_scope() as ls:
        df_gl = await ls.get_general_ledger(fy_id, acc_cash.id)
        assert len(df_gl) == 2
        assert df_gl.iloc[0]["摘要"] == "期首残高"
        assert df_gl.iloc[0]["残高"] == 1000000
        assert df_gl.iloc[1]["摘要"] == "元日売上"
        assert df_gl.iloc[1]["残高"] == 1050000


@pytest.mark.asyncio
async def test_contra_asset_opening_balance_and_default_accounts(
    container: Container,
) -> None:
    """Verify micro-corp default accounts exist and contra-asset negative opening balances work."""
    codes = {a["code"] for a in DEFAULT_ACCOUNTS}
    assert {"1185", "1550", "1590", "2520", "7125", "7515"}.issubset(codes)

    async with container.master_service_scope() as ms:
        acc_bldg = await ms.save_account(
            Account(code="1510", name="建物", type=AccountType.FIXED_ASSET)
        )
        acc_accum = await ms.save_account(
            Account(code="1590", name="減価償却累計額", type=AccountType.FIXED_ASSET)
        )
        acc_cap = await ms.save_account(
            Account(code="3110", name="資本金", type=AccountType.EQUITY)
        )
        fys = await ms.get_fiscal_years()
        fy_id = fys[0].id
        assert fy_id is not None and acc_bldg.id is not None
        assert acc_accum.id is not None and acc_cap.id is not None

    async with container.journal_service_scope() as js:
        await js.register_opening_balance(
            date(date.today().year, 1, 1),
            debit_balances={
                str(acc_bldg.id): "2000000",
                str(acc_accum.id): "-500000",
            },
            credit_balances={str(acc_cap.id): "1500000"},
        )

    async with container.ledger_service_scope() as ls:
        rpt = await ls.generate_financial_report(fy_id)
        assert rpt.total_assets == 1500000
        assert rpt.total_equity == 1500000


@pytest.mark.asyncio
async def test_evidence_unique_filename_prevents_rollback_collateral_delete(
    container: Container, tmp_path: Path
) -> None:
    """Verify failed second upload with identical receipt does not delete first transaction's evidence."""
    file_svc = LocalFileService(base_dir=tmp_path)
    pdf_bytes = b"%PDF-1.4 duplicate receipt content"
    today_year = date.today().year

    async with container.journal_service_scope() as js:
        accs = await js.repository.get_accounts()
        acc_cash = next(a for a in accs if a.code == "1110")
        acc_sales = next(a for a in accs if a.code == "4110")
        assert acc_cash.id is not None and acc_sales.id is not None

        tx1 = Transaction(
            occurred_at=date(today_year, 6, 1),
            description="1件目",
            counterparty="テスト商店",
            lines=[
                TransactionLine(account_id=acc_cash.id, debit=1000, credit=0),
                TransactionLine(account_id=acc_sales.id, debit=0, credit=1000),
            ],
        )
        await js.add_journal_entry_with_evidence(tx1, pdf_bytes, file_svc)
        assert tx1.evidence_path is not None
        path1 = Path(tx1.evidence_path)
        assert path1.exists()

        # Second call fails during add_journal_entry; path1 must remain intact
        tx2 = Transaction(
            occurred_at=date(today_year, 6, 1),
            description="2件目",
            counterparty="テスト商店",
            lines=[
                TransactionLine(account_id=acc_cash.id, debit=1000, credit=0),
                TransactionLine(account_id=acc_sales.id, debit=0, credit=1000),
            ],
        )
        with patch.object(
            js, "add_journal_entry", side_effect=RuntimeError("simulated DB failure")
        ):
            with pytest.raises(RuntimeError, match="simulated DB failure"):
                await js.add_journal_entry_with_evidence(tx2, pdf_bytes, file_svc)

        assert path1.exists()


def test_parse_strict_amount_and_voucher_validation() -> None:
    """Verify parse_strict_amount and voucher validator reject decimals, negatives, and bad strings."""
    assert parse_strict_amount("1,200") == 1200
    assert parse_strict_amount(None) == 0
    assert parse_strict_amount(-500, allow_negative=True) == -500

    for bad in (True, 100.5, "100.5", "1,000円", float("nan")):
        with pytest.raises(ValueError):
            parse_strict_amount(bad)
    with pytest.raises(ValueError):
        parse_strict_amount(-100, allow_negative=False)

    df = pd.DataFrame(
        [
            {
                "debit_account": "",
                "debit_amount": -1000,
                "credit_account": "",
                "credit_amount": 100.5,
            }
        ]
    )
    errors = validate_voucher_editor_lines(df, {"1110: 現金": 1})
    assert len(errors) == 2


def test_run_backup_fails_closed_on_sqlite_backup_error(tmp_path: Path) -> None:
    """Verify run_backup returns failure instead of raw-copying DB when sqlite3.backup fails."""
    data_dir = tmp_path / "data"
    backup_dir = tmp_path / "backups"
    data_dir.mkdir()
    db_file = data_dir / "sten_f.db"
    db_file.write_bytes(b"not a valid sqlite database")

    with patch("backup_manager.get_backup_dir", return_value=backup_dir):
        res = run_backup(app_name="test", source_dir=str(data_dir))
    assert res["success"] is False
    assert "ホットバックアップに失敗" in str(res["message"])


@pytest.mark.asyncio
async def test_retained_earnings_protection_and_rollover_lookup(
    container: Container,
) -> None:
    """Verify rollover prefers 3120+EQUITY and MasterService blocks duplicate names or 3120 code change."""
    tb_rows = [
        TrialBalanceRow(
            account_id=10,
            account_code="6999",
            account_name="繰越利益剰余金",
            account_type=AccountType.SGA,
            balance=100,
        ),
        TrialBalanceRow(
            account_id=20,
            account_code="3120",
            account_name="繰越利益剰余金",
            account_type=AccountType.EQUITY,
            balance=50000,
        ),
        TrialBalanceRow(
            account_id=1,
            account_code="1110",
            account_name="現金",
            account_type=AccountType.CURRENT_ASSET,
            balance=50000,
        ),
    ]
    lines = _build_rollover_lines(tb_rows, net_income=0)
    assert any(ln.account_id == 20 and ln.credit == 50000 for ln in lines)

    async with container.master_service_scope() as ms:
        re_acc = await ms.save_account(
            Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
        )
        assert re_acc.id is not None
        with pytest.raises(ValueError, match="科目コードは変更できません"):
            await ms.save_account(
                Account(
                    id=re_acc.id,
                    code="3199",
                    name="繰越利益剰余金",
                    type=AccountType.EQUITY,
                )
            )
        with pytest.raises(ValueError, match="既に使用されています"):
            await ms.save_account(
                Account(code="1119", name="現金", type=AccountType.CURRENT_ASSET)
            )


@pytest.mark.asyncio
async def test_master_service_blocks_duplicate_counterparty_on_create(
    container: Container,
) -> None:
    """Verify MasterService rejects duplicate invoice_number or name even when id is None."""
    async with container.master_service_scope() as ms:
        await ms.save_counterparty(
            Counterparty(name="重複テスト株式会社", invoice_number="T1234567890123")
        )
        with pytest.raises(ValueError, match="インボイス番号"):
            await ms.save_counterparty(
                Counterparty(name="別社名", invoice_number="T1234567890123")
            )
        with pytest.raises(ValueError, match="取引先名"):
            await ms.save_counterparty(Counterparty(name="重複テスト株式会社"))


def test_tax_exempt_ocr_defaults_and_validation() -> None:
    """Verify VendorMasterRecord defaults tax_rate to None and validation ignores absent breakdown."""
    rec = VendorMasterRecord(vendor_id=1, name="テスト商事")
    assert rec.tax_rate is None

    receipt = ReceiptData(
        total_amount_incl_tax=1100,
        total_tax_amount=100,
        total_amount_excl_tax=1000,
        tax_breakdown=None,
    )
    validated = validate_receipt_structure(receipt)
    assert validated.needs_manual_review is False
    assert validated.error_message is None


def test_identify_cancelled_ignores_deleted_red_slips() -> None:
    """Verify logically deleted red slips do not mark original transactions as cancelled."""
    today_year = date.today().year
    orig = Transaction(
        id=1,
        occurred_at=date(today_year, 3, 1),
        description="通常仕訳",
        lines=[
            TransactionLine(account_id=1, debit=1000, credit=0),
            TransactionLine(account_id=2, debit=0, credit=1000),
        ],
    )
    deleted_red = Transaction(
        id=2,
        occurred_at=date(today_year, 3, 1),
        description="[取消: 誤謬] 通常仕訳",
        reversed_transaction_id=1,
        is_deleted=True,
        lines=[
            TransactionLine(account_id=1, debit=0, credit=1000),
            TransactionLine(account_id=2, debit=1000, credit=0),
        ],
    )
    assert identify_cancelled_transaction_ids([orig, deleted_red]) == set()


def test_pdf_optional_audit_section_and_loss_formatting() -> None:
    """Verify PDF audit section is omitted by default and included only when requested."""
    fy = FiscalYear(
        id=1,
        name="FY2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        status="CLOSED",
        period_number=1,
    )
    rpt = FinancialReport(
        fiscal_year=fy,
        current_assets=FinancialSection(title="【流動資産】"),
        fixed_assets=FinancialSection(title="【固定資産】"),
        deferred_assets=FinancialSection(title="【繰延資産】"),
        current_liabilities=FinancialSection(title="【流動負債】"),
        fixed_liabilities=FinancialSection(title="【固定負債】"),
        equity=FinancialSection(title="【純資産の部】"),
        revenue=FinancialSection(title="【売上高】"),
        cost_of_sales=FinancialSection(title="【売上原価】"),
        sga=FinancialSection(title="【販管費】"),
        non_op_income=FinancialSection(title="【営業外収益】"),
        non_op_expense=FinancialSection(title="【営業外費用】"),
        extra_income=FinancialSection(title="【特別利益】"),
        extra_loss=FinancialSection(title="【特別損失】"),
        net_income=-50000,
    )
    corp = Corporation(name="テスト合同会社")

    pdf_no_audit = PDFService.generate_annual_report(
        corp, rpt, fy, date(2027, 2, 1), include_audit_section=False
    )
    doc_no = fitz.open(stream=pdf_no_audit, filetype="pdf")
    text_no = "\n".join(page.get_text() for page in doc_no)
    assert "監査の結果" not in text_no
    assert "2027年02月01日" in text_no

    pdf_with_audit = PDFService.generate_annual_report(
        corp, rpt, fy, date(2027, 2, 1), date(2027, 2, 10), include_audit_section=True
    )
    doc_yes = fitz.open(stream=pdf_with_audit, filetype="pdf")
    text_yes = "\n".join(page.get_text() for page in doc_yes)
    assert "監査の結果" in text_yes
    assert "2027年02月10日" in text_yes


def test_compute_next_fiscal_year_dates_leap_day() -> None:
    """Verify leap-day period start yields a full-year end date (Feb 28, not Feb 27)."""
    next_start, next_end = compute_next_fiscal_year_dates(date(2024, 2, 28))
    assert next_start == date(2024, 2, 29)
    assert next_end == date(2025, 2, 28)


def test_voucher_editor_compound_lines_handle_nan_and_pd_na() -> None:
    """Verify compound voucher validation and parsing safely handle float('nan') and pd.NA."""
    acc_map: dict[str, int | None] = {
        "1130: 普通預金": 1,
        "1185: 仮払法人税等": 2,
        "7120: 受取配当金": 3,
    }
    df_nan = pd.DataFrame(
        [
            {
                "debit_account": "1130: 普通預金",
                "debit_amount": 84685,
                "credit_account": "7120: 受取配当金",
                "credit_amount": 100000,
            },
            {
                "debit_account": "1185: 仮払法人税等",
                "debit_amount": 15315,
                "credit_account": float("nan"),
                "credit_amount": 0,
            },
        ]
    )
    assert validate_voucher_editor_lines(df_nan, acc_map) == []
    lines_nan = parse_voucher_editor_lines(df_nan, acc_map)
    assert len(lines_nan) == 3
    assert (
        sum(ln.debit for ln in lines_nan)
        == sum(ln.credit for ln in lines_nan)
        == 100000
    )

    df_na = pd.DataFrame(
        [
            {
                "debit_account": pd.NA,
                "debit_amount": 0,
                "credit_account": "7120: 受取配当金",
                "credit_amount": 100000,
            },
            {
                "debit_account": "1130: 普通預金",
                "debit_amount": 100000,
                "credit_account": pd.NA,
                "credit_amount": 0,
            },
        ]
    )
    assert validate_voucher_editor_lines(df_na, acc_map) == []
    lines_na = parse_voucher_editor_lines(df_na, acc_map)
    assert len(lines_na) == 2
    assert (
        sum(ln.debit for ln in lines_na) == sum(ln.credit for ln in lines_na) == 100000
    )


@pytest.mark.asyncio
async def test_rollover_reversal_prohibited_while_opening_balance_reversible(
    container: Container,
) -> None:
    """Verify automatic '前期繰越' cannot be reversed, while manual '期首残高' remains reversible."""
    async with container.master_service_scope() as ms:
        fys = await ms.get_fiscal_years()
        fy1 = fys[0]
        assert fy1.id is not None
        accs = await ms.get_accounts()
        acc_cash = next(a for a in accs if a.code == "1110")
        acc_cap = await ms.save_account(
            Account(code="3110", name="資本金", type=AccountType.EQUITY)
        )
        await ms.save_account(
            Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
        )
        assert acc_cash.id is not None and acc_cap.id is not None

    async with container.journal_service_scope() as js:
        ob_tx_id = await js.register_opening_balance(
            fy1.start_date,
            {str(acc_cash.id): "100000"},
            {str(acc_cap.id): "100000"},
        )
        rev_ob_id = await js.reverse_journal_entry(ob_tx_id, reason="期首残高修正")
        assert rev_ob_id > ob_tx_id

        await js.register_opening_balance(
            fy1.start_date,
            {str(acc_cash.id): "200000"},
            {str(acc_cap.id): "200000"},
        )

    async with container.fiscal_year_service_scope() as fys_svc:
        next_fy = await fys_svc.close_fiscal_year(fy1.id, next_fy_name="FY_NEXT")

    async with container.journal_service_scope() as js:
        entries = await js.get_entries(
            start_date=next_fy.start_date, end_date=next_fy.end_date
        )
        rollover_tx = next(e for e in entries if e.description == "前期繰越")
        assert rollover_tx.id is not None
        with pytest.raises(ValueError, match="前期繰越"):
            await js.reverse_journal_entry(rollover_tx.id, reason="誤取消")
