# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

from __future__ import annotations

from datetime import date
import importlib.util
from pathlib import Path
import pytest
from streamlit.testing.v1 import AppTest

from app.ai_ocr_service import GeminiOCRService
from app.application_services import Container
from app.core_foundation import DI, call_journal, call_master
from app.domain_contracts import (
    Corporation,
    Counterparty,
    FiscalYear,
    Transaction,
    TransactionLine,
)
from app.external_services import LocalFileService, PDFService
from app.storage_repository import seed_accounts_with_service


from typing import Final

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent


# --- 1. Streamlit App Navigation & Pages Interaction Tests ---
def test_app_main_navigation_executes_without_exception() -> None:
    """Verify that main app.py executes cleanly and configures sidebar layout."""
    # Arrange
    at = AppTest.from_file(str(_REPO_ROOT / "app.py"), default_timeout=15)

    # Act
    at.run()

    # Assert
    assert not at.exception, f"app.py raised exception: {at.exception}"
    assert len(at.sidebar) >= 1


def test_journal_view_interactions_renders_essential_widgets(
    clean_db: None,
) -> None:
    """Verify journal workspace renders tabs, inputs, and form elements."""
    # Arrange
    at = AppTest.from_file(
        str(_REPO_ROOT / "app" / "ui" / "views" / "journal_view.py"),
        default_timeout=15,
    )

    # Act
    at.run()

    # Assert
    assert not at.exception, f"journal_view.py raised exception: {at.exception}"
    assert len(at.tabs) >= 1
    assert len(at.date_input) >= 1
    assert len(at.file_uploader) >= 1
    assert len(at.checkbox) >= 2
    assert any(
        cb.label == "取消(赤伝)処理したものを非表示" and cb.value is True
        for cb in at.checkbox
    )


def test_evidence_mime_resolver_and_popup_builder() -> None:
    """Verify evidence MIME resolution and self-contained window popup HTML generator."""
    from app.ui.views.journal_view import (
        _build_evidence_popup_html,
        _resolve_evidence_mime,
    )

    assert _resolve_evidence_mime("receipt.pdf") == "application/pdf"
    assert _resolve_evidence_mime("RECEIPT.PDF") == "application/pdf"
    assert _resolve_evidence_mime("scan.png") == "image/png"
    assert _resolve_evidence_mime("photo.webp") == "image/webp"
    assert _resolve_evidence_mime("receipt.jpg") == "image/jpeg"
    assert _resolve_evidence_mime("invoice.jpeg") == "image/jpeg"

    html = _build_evidence_popup_html("SGVsbG8=", "application/pdf")
    assert "証憑の表示" in html
    assert "URL.createObjectURL(blob)" in html
    assert "window.open(fileUrl, '_blank', 'noopener,noreferrer')" in html
    assert "application/pdf" in html


def test_ledger_view_interactions_renders_essential_widgets(
    clean_db: None,
) -> None:
    """Verify ledger workspace renders trial balance, general ledger, and reports."""
    # Arrange
    at = AppTest.from_file(
        str(_REPO_ROOT / "app" / "ui" / "views" / "ledger_view.py"),
        default_timeout=15,
    )

    # Act
    at.run()

    # Assert
    assert not at.exception, f"ledger_view.py raised exception: {at.exception}"
    assert len(at.tabs) >= 1
    assert len(at.selectbox) >= 1


def test_master_view_interactions_renders_essential_widgets(
    clean_db: None,
) -> None:
    """Verify master workspace renders corporate profile, fiscal periods, and editors."""
    # Arrange
    at = AppTest.from_file(
        str(_REPO_ROOT / "app" / "ui" / "views" / "master_view.py"),
        default_timeout=15,
    )

    # Act
    at.run()

    # Assert
    assert not at.exception, f"master_view.py raised exception: {at.exception}"
    assert len(at.segmented_control) == 1

    # Verify account master data editor retains all columns including selected
    at.segmented_control[0].set_value("勘定科目").run()
    assert not at.exception
    acc_editor = at.dataframe[0]
    expected_acc_cols = [
        "selected",
        "id",
        "code",
        "name",
        "type",
        "description",
    ]
    assert list(acc_editor.value.columns) == expected_acc_cols

    # Verify counterparty data editor retains all columns even when table has zero records
    at.segmented_control[0].set_value("取引先").run()
    assert not at.exception
    cp_editor = at.dataframe[0]
    expected_cols = [
        "selected",
        "id",
        "name",
        "name_kana",
        "trade_name",
        "invoice_number",
        "debit_account",
        "credit_account",
        "description_template",
    ]
    assert list(cp_editor.value.columns) == expected_cols

    # Verify frequent abstract data editor retains all columns even when table has zero records
    at.segmented_control[0].set_value("よく使う摘要").run()
    assert not at.exception
    abs_editor = at.dataframe[0]
    expected_abs_cols = ["selected", "id", "text", "account"]
    assert list(abs_editor.value.columns) == expected_abs_cols


def test_format_counterparty_validation_error_insufficient_digits() -> None:
    """Verify _format_counterparty_validation_error generates clear Japanese explanation for short digits."""
    from pydantic import ValidationError
    from app.domain_contracts import Counterparty
    from app.ui.editor import (
        format_counterparty_validation_error as _format_counterparty_validation_error,
    )

    try:
        Counterparty(name="テスト商店", invoice_number="123456789")
    except ValidationError as err:
        msg = _format_counterparty_validation_error(err, "テスト商店", "123456789")
        assert "桁数が不足しています" in msg
        assert "13桁必要ですが現在9桁です" in msg
        assert "'123456789'" in msg


def test_master_view_counterparty_commit_persists_to_database(
    clean_db: None,
) -> None:
    """Verify that clicking save button in counterparty master editor correctly persists new entries to DB."""
    from app.core_foundation import run_async, DI

    at = AppTest.from_file(
        str(_REPO_ROOT / "app" / "ui" / "views" / "master_view.py"),
        default_timeout=15,
    )
    at.run()
    at.segmented_control[0].set_value("取引先").run()

    current_ver = at.session_state.get("editor_counterparties_version", 0)
    current_key = f"editor_counterparties_v{current_ver}"

    test_company = f"統合テスト株式会社_{current_ver}"
    test_invoice = "T9876543210987"
    at.session_state[current_key] = {
        "added_rows": [{"name": test_company, "invoice_number": test_invoice}],
        "edited_rows": {},
        "deleted_rows": [],
    }
    at.run()

    save_btns = [
        b for b in at.button if b.key and "btn_commit_editor_counterparties" in b.key
    ]
    assert len(save_btns) == 1, (
        "Save button should be rendered when pending changes exist"
    )

    save_btns[0].click().run()

    async def _fetch_counterparties() -> list[Counterparty]:
        async with DI.get_master_service() as ms:
            return await ms.get_counterparties()

    counterparties = run_async(_fetch_counterparties())
    saved_cp = next((c for c in counterparties if c.name == test_company), None)
    assert saved_cp is not None, (
        f"Counterparty '{test_company}' should be persisted in database"
    )
    assert saved_cp.invoice_number == test_invoice


def test_master_view_account_edit_and_add_commit_persists_to_database(
    clean_db: None,
) -> None:
    """Verify modifying an initial FIXED_LIABILITY account and adding a new account succeed without AccountType error."""
    from app.core_foundation import DI, run_async
    from app.domain_contracts import Account, AccountType

    async def _ensure_seeded() -> list[Account]:
        async with DI.get_master_service() as ms:
            await seed_accounts_with_service(ms.repository)
            return await ms.get_accounts()

    initial_accs = run_async(_ensure_seeded())
    fixed_liab_acc = next(
        (a for a in initial_accs if a.type == AccountType.FIXED_LIABILITY), None
    )
    assert fixed_liab_acc is not None

    at = AppTest.from_file(
        str(_REPO_ROOT / "app" / "ui" / "views" / "master_view.py"),
        default_timeout=15,
    )
    at.run()
    at.segmented_control[0].set_value("勘定科目").run()

    acc_df = at.dataframe[0].value
    row_indices = acc_df.index[acc_df["id"] == fixed_liab_acc.id].tolist()
    assert len(row_indices) == 1
    row_idx = str(row_indices[0])

    current_ver = at.session_state.get("editor_accounts_version", 0)
    current_key = f"editor_accounts_v{current_ver}"
    new_code = f"98{current_ver:02d}"
    new_name = f"新規追加科目_{current_ver}"
    updated_desc = f"更新後説明_{current_ver}"

    at.session_state[current_key] = {
        "added_rows": [
            {
                "code": new_code,
                "name": new_name,
                "type": "流動資産",
                "description": float("nan"),
            }
        ],
        "edited_rows": {row_idx: {"description": updated_desc}},
        "deleted_rows": [],
    }
    at.run()

    save_btns = [
        b for b in at.button if b.key and "btn_commit_editor_accounts" in b.key
    ]
    assert len(save_btns) == 1
    save_btns[0].click().run()
    assert not at.exception
    assert len(at.error) == 0, (
        f"Unexpected errors during commit: {[e.value for e in at.error]}"
    )

    async def _fetch_accounts_and_cleanup() -> tuple[Account | None, Account | None]:
        async with DI.get_master_service() as ms:
            accs = await ms.get_accounts()
            edited_a = next((a for a in accs if a.id == fixed_liab_acc.id), None)
            added_a = next((a for a in accs if a.code == new_code), None)
            if added_a and added_a.id is not None:
                await ms.delete_account(added_a.id)
            return edited_a, added_a

    edited_res, added_res = run_async(_fetch_accounts_and_cleanup())
    assert edited_res is not None
    assert edited_res.description == updated_desc
    assert edited_res.type == AccountType.FIXED_LIABILITY
    assert added_res is not None
    assert added_res.name == new_name
    assert added_res.type == AccountType.CURRENT_ASSET
    assert added_res.description is None


# --- 2. End-to-End System Integration Tests ---
@pytest.mark.asyncio
async def test_full_system_accounting_cycle(container: Container) -> None:
    """Execute end-to-end corporate financial cycle from master setup through year-end closing."""
    # Arrange: 1. Setup Corporation & Fiscal Year
    async with container.master_service_scope() as ms:
        await seed_accounts_with_service(ms.repository)
        await ms.save_corporation(
            Corporation(
                name="合同会社E2E統合",
                address="東京都千代田区1-1-1",
                representative_title="代表社員",
                representative_name="山田 花子",
            )
        )
        corp = await ms.get_corporation()
        assert isinstance(corp, Corporation)
        assert corp.name == "合同会社E2E統合"
        assert corp.address == "東京都千代田区1-1-1"
        assert corp.representative_title == "代表社員"
        assert corp.representative_name == "山田 花子"

        accounts = await ms.get_accounts()
        cash = next(a for a in accounts if a.code == "1110")
        sales = next(a for a in accounts if a.code == "4110")
        supplies = next(a for a in accounts if a.code == "6170")
        assert cash.id is not None and sales.id is not None and supplies.id is not None

    # Act: 2. Record Journal Entries
    async with container.journal_service_scope() as js:
        # Sales revenue: 100,000 yen
        tx1_id = await js.add_journal_entry(
            Transaction(
                date=date.today(),
                description="E2E売上計上",
                lines=[
                    TransactionLine(account_id=cash.id, debit=100000, credit=0),
                    TransactionLine(account_id=sales.id, debit=0, credit=100000),
                ],
                counterparty="クライアントA",
            )
        )
        # Expense: 20,000 yen
        tx2_id = await js.add_journal_entry(
            Transaction(
                date=date.today(),
                description="E2E消耗品購入",
                lines=[
                    TransactionLine(account_id=supplies.id, debit=20000, credit=0),
                    TransactionLine(account_id=cash.id, debit=0, credit=20000),
                ],
                counterparty="文具店B",
            )
        )

    # Assert: 2. Journal Entry IDs
    assert tx1_id > 0
    assert tx2_id > 0

    # Act & Assert: 3. Verify Financial Report Invariants
    async with container.master_service_scope() as ms:
        fys = await ms.get_fiscal_years()
        fy = next(f for f in fys if f.status == "OPEN")
        assert fy.id is not None

    async with container.ledger_service_scope() as ls:
        rpt = await ls.generate_financial_report(fy.id)
        assert rpt.revenue.total == 100000
        assert rpt.cost_of_sales.total == 0
        assert rpt.gross_profit == 100000
        assert rpt.sga.total == 20000
        assert rpt.operating_income == 80000
        assert rpt.ordinary_income == 80000
        assert rpt.net_income == 80000
        assert rpt.total_assets == 80000
        assert rpt.total_liabilities == 0
        assert rpt.total_equity == 80000

    # Act & Assert: 4. Year-End Closing & Retained Earnings Rollover
    async with container.fiscal_year_service_scope() as fy_svc:
        next_fy = await fy_svc.close_fiscal_year(fy.id)
        assert next_fy.status == "OPEN"
        assert next_fy.period_number == (fy.period_number or 0) + 1

    async with container.master_service_scope() as ms:
        old_fy = await ms.get_fiscal_year_by_id(fy.id)
        assert isinstance(old_fy, FiscalYear)
        assert old_fy.id == fy.id
        assert old_fy.status == "CLOSED"


# --- 3. Dependency Injection & Helper Utilities Tests ---
def test_di_container_resolution_returns_active_service_instances() -> None:
    """Verify DI static resolver methods return active instances with expected contracts."""
    # Assert
    assert hasattr(DI.get_master_service(), "__aenter__")
    assert hasattr(DI.get_journal_service(), "__aenter__")
    assert hasattr(DI.get_ledger_service(), "__aenter__")
    assert hasattr(DI.get_fiscal_year_service(), "__aenter__")
    assert isinstance(DI.get_ocr_service(), GeminiOCRService)
    assert isinstance(DI.get_file_service(), LocalFileService)
    assert isinstance(DI.get_pdf_service(), PDFService)


@pytest.mark.asyncio
async def test_scoped_helper_functions_execute_under_isolated_di_scope(
    container: Container,
) -> None:
    """Verify call_master and call_journal helper functions execute smoothly with strict assertions."""
    # Arrange
    async with container.master_service_scope() as ms:
        await ms.save_corporation(Corporation(name="スコープヘルパー検証法人"))

    # Act
    res_corp = call_master(lambda s: s.get_corporation())
    res_entries = call_journal(lambda s: s.get_entries())

    # Assert
    assert isinstance(res_corp, Corporation)
    assert res_corp.name == "スコープヘルパー検証法人"
    assert isinstance(res_entries, list)
    assert len(res_entries) == 0


_app_spec = importlib.util.spec_from_file_location(
    "sten_root_app", Path(__file__).resolve().parent.parent / "app.py"
)
if _app_spec is None or _app_spec.loader is None:
    raise ImportError("Failed to load app.py specification")
_app_mod = importlib.util.module_from_spec(_app_spec)
_app_spec.loader.exec_module(_app_mod)
resolve_active_fiscal_year = _app_mod.resolve_active_fiscal_year
load_sidebar_metadata = _app_mod.load_sidebar_metadata


def test_resolve_active_fiscal_year_with_mixed_statuses_returns_open_instance() -> None:
    """Verify resolve_active_fiscal_year returns the open fiscal year or None."""
    # Arrange
    fy_closed = FiscalYear(
        name="過去期",
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        status="CLOSED",
        period_number=1,
    )
    fy_open = FiscalYear(
        name="現在期",
        start_date=date(2024, 1, 1),
        end_date=date(2024, 12, 31),
        status="OPEN",
        period_number=2,
    )

    # Act & Assert
    assert resolve_active_fiscal_year([fy_closed, fy_open]) == fy_open
    assert resolve_active_fiscal_year([fy_closed]) is None
    assert resolve_active_fiscal_year([]) is None


@pytest.mark.asyncio
async def test_load_sidebar_metadata_with_structured_concurrency_returns_corp_and_fys(
    container: Container,
) -> None:
    """Verify load_sidebar_metadata retrieves corporation and fiscal years via TaskGroup."""
    # Arrange
    async with container.master_service_scope() as ms:
        await ms.save_corporation(Corporation(name="サイドバー検証会社"))
        corp, fys = await load_sidebar_metadata(ms.repository)

    # Assert
    assert isinstance(corp, Corporation)
    assert corp.name == "サイドバー検証会社"
    assert isinstance(fys, list)
    assert len(fys) > 0


def test_compute_next_fiscal_year_dates_boundaries() -> None:
    """Verify compute_next_fiscal_year_dates calculates accurate roll-over boundaries across edge cases."""
    from app.ui.views.master_view import compute_next_fiscal_year_dates

    # 1. Standard calendar year (Dec 31)
    s1, e1 = compute_next_fiscal_year_dates(date(2026, 12, 31))
    assert s1 == date(2027, 1, 1)
    assert e1 == date(2027, 12, 31)

    # 2. Japanese standard fiscal year (Mar 31)
    s2, e2 = compute_next_fiscal_year_dates(date(2026, 3, 31))
    assert s2 == date(2026, 4, 1)
    assert e2 == date(2027, 3, 31)

    # 3. Leap year rollover (Ending on Feb 29)
    s3, e3 = compute_next_fiscal_year_dates(date(2028, 2, 29))
    assert s3 == date(2028, 3, 1)
    assert e3 == date(2029, 2, 28)

    # 4. Year preceding leap year (Ending on Feb 28, following year is leap year)
    s4, e4 = compute_next_fiscal_year_dates(date(2027, 2, 28))
    assert s4 == date(2027, 3, 1)
    assert e4 == date(2028, 2, 29)


def test_design_system_inject_global_css_invokes_st_html(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify inject_global_design_system invokes st.html with design system CSS."""
    # Arrange
    import streamlit as st
    from app.ui.design_system import (
        GLOBAL_DESIGN_SYSTEM_CSS,
        inject_global_design_system,
    )

    captured_html: list[str] = []
    monkeypatch.setattr(st, "html", lambda content: captured_html.append(content))

    # Act
    inject_global_design_system()

    # Assert
    assert len(captured_html) == 1
    assert captured_html[0] == GLOBAL_DESIGN_SYSTEM_CSS


def test_financial_statements_render_functions_invoke_st_html(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify render_balance_sheet and render_profit_and_loss invoke st.html."""
    # Arrange
    import streamlit as st
    from app.domain_contracts import FinancialReport, FinancialSection, FiscalYear
    from app.ui.financial_statements import (
        render_balance_sheet,
        render_profit_and_loss,
    )

    captured_html: list[str] = []
    monkeypatch.setattr(st, "html", lambda content: captured_html.append(content))
    fy = FiscalYear(
        name="第1期", start_date=date(2026, 1, 1), end_date=date(2026, 12, 31)
    )
    dummy_report = FinancialReport(
        fiscal_year=fy,
        current_assets=FinancialSection(title="流動資産"),
        fixed_assets=FinancialSection(title="固定資産"),
        deferred_assets=FinancialSection(title="繰延資産"),
        current_liabilities=FinancialSection(title="流動負債"),
        fixed_liabilities=FinancialSection(title="固定負債"),
        equity=FinancialSection(title="純資産"),
        revenue=FinancialSection(title="売上高"),
        cost_of_sales=FinancialSection(title="売上原価"),
        sga=FinancialSection(title="販管費"),
        non_op_income=FinancialSection(title="営業外収益"),
        non_op_expense=FinancialSection(title="営業外費用"),
        extra_income=FinancialSection(title="特別利益"),
        extra_loss=FinancialSection(title="特別損失"),
    )

    # Act
    render_balance_sheet(dummy_report, hide_zero=True)
    render_profit_and_loss(dummy_report, hide_zero=True)

    # Assert
    assert len(captured_html) == 2
    assert "貸借対照表" in captured_html[0]
    assert "損益計算書" in captured_html[1]


def test_system_diagnostic_harness_renders_successfully(
    tmp_path: Path,
) -> None:
    """Verify system diagnostic harness extracts logs, formats triage block, and increments run count."""
    import streamlit as st
    from app.ui.design_system import render_system_diagnostic

    log_file = tmp_path / "app.log"
    log_file.write_text(
        "line1: normal operation\nline2: state transition\nline3: success\n",
        encoding="utf-8",
    )
    st.session_state.clear()
    st.session_state["test_key"] = "test_val"

    render_system_diagnostic(log_file)
    assert st.session_state["_run_count"] == 1

    render_system_diagnostic(log_file)
    assert st.session_state["_run_count"] == 2


def test_logging_configuration_rotating_handler_and_noise_filter(
    tmp_path: Path,
) -> None:
    """Verify structured logging configures RotatingFileHandler, StreamHandler, and noise filter."""
    import logging
    from logging.handlers import RotatingFileHandler
    from app.core_foundation import WindowsSocketNoiseFilter, _configure_logging

    log_dir = tmp_path / "logs"
    _configure_logging(log_dir)

    std_logger = logging.getLogger("sten_f")
    has_rfh = any(isinstance(h, RotatingFileHandler) for h in std_logger.handlers)
    has_sh = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
        for h in std_logger.handlers
    )
    assert has_rfh, "RotatingFileHandler must be attached to sten_f logger"
    assert has_sh, "StreamHandler must be attached to sten_f logger"

    # Verify filter
    noise_filter = WindowsSocketNoiseFilter()
    noisy_record = logging.LogRecord(
        name="tornado.general",
        level=logging.WARNING,
        pathname="",
        lineno=0,
        msg="Exception in callback: [WinError 10054] An existing connection was forcibly closed",
        args=(),
        exc_info=None,
    )
    clean_record = logging.LogRecord(
        name="sten_f",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="Normal journal entry created",
        args=(),
        exc_info=None,
    )
    assert noise_filter.filter(noisy_record) is False
    assert noise_filter.filter(clean_record) is True


@pytest.mark.asyncio
async def test_journal_history_cancellation_filtering_isolates_cancelled_pairs(
    container: Container,
) -> None:
    """Verify that cancellation filter properly isolates red slips and original cancelled entries."""
    today = date.today()
    async with container.master_service_scope() as ms:
        accounts = await ms.get_accounts()
        cash = next(a for a in accounts if a.code == "1110")
        sales = next(a for a in accounts if a.code == "4110")

    async with container.journal_service_scope() as js:
        # 1. Valid active transaction
        tx1 = await js.add_journal_entry(
            Transaction(
                occurred_at=today,
                description="有効な売上",
                lines=[
                    TransactionLine(account_id=cash.id, debit=10000, credit=0),
                    TransactionLine(account_id=sales.id, debit=0, credit=10000),
                ],
            )
        )
        # 2. Erroneous transaction to be cancelled
        tx2 = await js.add_journal_entry(
            Transaction(
                occurred_at=today,
                description="誤謬入力仕訳",
                lines=[
                    TransactionLine(account_id=cash.id, debit=5000, credit=0),
                    TransactionLine(account_id=sales.id, debit=0, credit=5000),
                ],
            )
        )
        # 3. Create reversing entry (red slip) for tx2
        await js.reverse_journal_entry(tx2, reason="誤謬入力の取消")

        all_entries = await js.get_entries()
        assert len(all_entries) == 3

        cancelled_orig_ids = {
            t.reversed_transaction_id
            for t in all_entries
            if t.reversed_transaction_id is not None
        }
        assert tx2 in cancelled_orig_ids

        # When exclude_cancelled is applied: only tx1 remains
        filtered = [
            t
            for t in all_entries
            if t.id not in cancelled_orig_ids
            and t.reversed_transaction_id is None
            and not (t.description and t.description.startswith("[取消:"))
        ]
        assert len(filtered) == 1
        assert filtered[0].id == tx1
        assert filtered[0].description == "有効な売上"


def test_ledger_view_renders_single_click_pdf_download_button(
    clean_db: None,
) -> None:
    """Verify ledger_view exposes a single-click PDF出力 download button instead of two-step PDF生成."""
    from app.core_foundation import run_async
    from app.ui.design_system import COLOR_SUCCESS

    assert COLOR_SUCCESS == "#059669"

    async def _seed_fy() -> None:
        async with DI.get_master_service() as ms:
            await seed_accounts_with_service(ms.repository)
            if not await ms.get_fiscal_years():
                await ms.save_fiscal_year(
                    FiscalYear(
                        name="令和8年度",
                        start_date=date(2026, 1, 1),
                        end_date=date(2026, 12, 31),
                        status="OPEN",
                        period_number=1,
                    )
                )

    run_async(_seed_fy())

    at = AppTest.from_file(
        str(_REPO_ROOT / "app" / "ui" / "views" / "ledger_view.py"),
        default_timeout=15,
    )
    at.run()
    assert not at.exception
    download_labels = [b.label for b in at.download_button]
    button_labels = [b.label for b in at.button]
    assert "PDF出力" in download_labels
    assert "PDF生成" not in button_labels


def test_master_batch_delete_requires_two_step_confirmation(
    clean_db: None,
) -> None:
    """Verify batch delete opens confirmation dialog before removing selected counterparty."""
    from app.core_foundation import run_async

    cp_name = "二段階削除テスト商事"

    async def _seed_cp() -> int:
        async with DI.get_master_service() as ms:
            saved = await ms.save_counterparty(Counterparty(name=cp_name))
            assert saved.id is not None
            return saved.id

    cp_id = run_async(_seed_cp())

    at = AppTest.from_file(
        str(_REPO_ROOT / "app" / "ui" / "views" / "master_view.py"),
        default_timeout=15,
    )
    at.run()
    at.segmented_control[0].set_value("取引先").run()

    cp_df = at.dataframe[0].value
    target_indices = cp_df.index[cp_df["id"] == cp_id].tolist()
    assert len(target_indices) == 1

    current_ver = at.session_state.get("editor_counterparties_version", 0)
    at.session_state[f"editor_counterparties_v{current_ver}"] = {
        "added_rows": [],
        "edited_rows": {str(target_indices[0]): {"selected": True}},
        "deleted_rows": [],
    }
    at.run()

    del_btn = next(
        b for b in at.button if b.key == "btn_delete_selected_counterparties"
    )
    del_btn.click().run()

    async def _list_cps() -> list[Counterparty]:
        async with DI.get_master_service() as ms:
            return await ms.get_counterparties()

    # Step 1 click must NOT delete immediately; modal confirmation buttons must be rendered
    assert any(c.id == cp_id for c in run_async(_list_cps()))
    confirm_btns = [
        b for b in at.button if b.key == "btn_delete_selected_counterparties_confirm"
    ]
    cancel_btns = [
        b for b in at.button if b.key == "btn_delete_selected_counterparties_cancel"
    ]
    assert len(confirm_btns) == 1
    assert len(cancel_btns) == 1

    confirm_btns[0].click().run()
    assert not any(c.id == cp_id for c in run_async(_list_cps()))


def test_app_version_matches_pyproject() -> None:
    """Ensure app.__version__ stays synchronized with pyproject.toml."""
    import tomllib
    from pathlib import Path

    import app
    from app.core_foundation import APP_VERSION

    pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    assert app.__version__ == APP_VERSION == data["project"]["version"] == "1.2.3"


def test_audit_master_account_batch_delete_prevalidates_protected_accounts(
    clean_db: None,
) -> None:
    """H-4: Verify batch account deletion blocks protected 3120 without deleting sibling accounts."""
    from app.core_foundation import run_async
    from app.domain_contracts import Account, AccountType

    async def _seed_custom_acc() -> tuple[int, int]:
        async with DI.get_master_service() as ms:
            await seed_accounts_with_service(ms.repository)
            accs = await ms.get_accounts()
            re_acc = next(a for a in accs if a.code == "3120")
            custom = await ms.save_account(
                Account(
                    code="6999",
                    name="一括削除保護テスト費",
                    type=AccountType.SGA,
                )
            )
            assert re_acc.id is not None and custom.id is not None
            return re_acc.id, custom.id

    re_id, custom_id = run_async(_seed_custom_acc())

    at = AppTest.from_file(
        str(_REPO_ROOT / "app" / "ui" / "views" / "master_view.py"),
        default_timeout=15,
    )
    at.run()
    at.segmented_control[0].set_value("勘定科目").run()

    acc_df = at.dataframe[0].value
    re_idx = acc_df.index[acc_df["id"] == re_id].tolist()[0]
    custom_idx = acc_df.index[acc_df["id"] == custom_id].tolist()[0]

    current_ver = at.session_state.get("editor_accounts_version", 0)
    at.session_state[f"editor_accounts_v{current_ver}"] = {
        "added_rows": [],
        "edited_rows": {
            str(re_idx): {"selected": True},
            str(custom_idx): {"selected": True},
        },
        "deleted_rows": [],
    }
    at.run()

    del_btn = next(b for b in at.button if b.key == "btn_delete_selected_accounts")
    del_btn.click().run()

    confirm_btn = next(
        b for b in at.button if b.key == "btn_delete_selected_accounts_confirm"
    )
    confirm_btn.click().run()

    async def _get_acc_ids() -> set[int | None]:
        async with DI.get_master_service() as ms:
            return {a.id for a in await ms.get_accounts()}

    acc_ids = run_async(_get_acc_ids())
    assert re_id in acc_ids
    assert custom_id in acc_ids
    assert any("繰越利益剰余金" in str(e.value) for e in at.error)
