# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

"""Regression tests for STEN-F Bug Fix Batch 2 (BUG-11 to BUG-16)."""

from __future__ import annotations

from datetime import date
import importlib.util
import io
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import fitz
from google.genai.errors import APIError
import pandas as pd
from PIL import Image
from pydantic import ValidationError
import pytest
import streamlit as st

from app.ai_ocr_service.client import GeminiOCRService
from app.ai_ocr_service.matching import (
    optimize_receipt_image,
    validate_receipt_structure,
)
from app.application_services import Container
from app.domain_contracts import (
    Abstract,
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
    identify_cancelled_transaction_ids,
    is_red_slip_transaction,
)
from app.file_storage_service import LocalFileService
from app.pdf_report_service import PDFService
from app.ui.master_catalog_sections import _render_batch_delete_bar
from app.ui.master_helpers import build_account_commit_plan
from app.ui.master_sections import render_opening_balance_section

_APP_PATH = Path(__file__).resolve().parent.parent / "app.py"
_SPEC = importlib.util.spec_from_file_location("main_app_batch2", _APP_PATH)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError("Failed to load app.py")
_APP_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_APP_MOD)


# ---------------------------------------------------------------------------
# BUG-11: PDF long names, header margin, and period_number=None title
# ---------------------------------------------------------------------------


def test_bug11_pdf_long_names_no_overlap_no_overflow_and_none_period() -> None:
    """Verify PDF fits long corp/account names inside A4 without overlap and handles period_number=None."""
    fy = FiscalYear(
        id=1,
        name="第5期",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        status="OPEN",
        period_number=None,
    )
    corp = Corporation(
        name="合同会社" + "超長法人名テスト商事ホールディングス" * 2,
        representative_title="代表社員",
        representative_name="非常に長い代表者氏名テスト太郎" * 2,
    )
    long_name = "非常に長い販売費及び一般管理費の勘定科目名称テスト" * 2
    sga_rows = [
        TrialBalanceRow(
            account_id=i,
            account_code=str(6100 + i),
            account_name=f"{long_name}_{i}",
            account_type=AccountType.SGA,
            balance=12345678,
        )
        for i in range(1, 4)
    ]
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
        sga=FinancialSection(
            title="【販売費及び一般管理費】",
            rows=sga_rows,
            total=sum(r.balance for r in sga_rows),
        ),
        non_op_income=FinancialSection(title="【営業外収益】"),
        non_op_expense=FinancialSection(title="【営業外費用】"),
        extra_income=FinancialSection(title="【特別利益】"),
        extra_loss=FinancialSection(title="【特別損失】"),
        net_income=-sum(r.balance for r in sga_rows),
    )

    pdf_bytes = PDFService.generate_annual_report(corp, rpt, fy)
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        cover_text = doc[0].get_text()
        assert "第1期" not in cover_text
        assert "第5期 決算報告書" in cover_text

        for pidx, page in enumerate(doc):
            pw = page.rect.width
            for blk in page.get_text("dict")["blocks"]:
                for line in blk.get("lines", []):
                    x0, _y0, x1, _y1 = line["bbox"]
                    assert x0 >= 0.0, f"page {pidx + 1} left overflow: {x0}"
                    assert x1 <= pw, f"page {pidx + 1} right overflow: {x1} > {pw}"

            if pidx in (1, 2, 3):
                spans = [
                    (s["bbox"], s["text"])
                    for blk in page.get_text("dict")["blocks"]
                    for line in blk.get("lines", [])
                    for s in line.get("spans", [])
                ]
                for i in range(len(spans)):
                    for j in range(i + 1, len(spans)):
                        b1, t1 = spans[i]
                        b2, t2 = spans[j]
                        if abs(b1[1] - b2[1]) < 3.0:
                            overlaps = b1[2] > b2[0] and b2[2] > b1[0]
                            assert not overlaps, (
                                f"page {pidx + 1} overlap: {t1!r} {b1} vs {t2!r} {b2}"
                            )
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# BUG-12: build_account_commit_plan catches ValidationError on added rows
# ---------------------------------------------------------------------------


def test_bug12_build_account_commit_plan_catches_validation_error_on_added_row() -> (
    None
):
    """Verify added account row with >10 char code produces error instead of raising."""
    plan = build_account_commit_plan(
        [{"code": "12345678901", "name": "長コード", "type": "販管費"}],
        {},
        [],
        [],
    )
    assert plan.to_save == []
    assert len(plan.errors) == 1
    assert "追加行 1" in plan.errors[0]


# ---------------------------------------------------------------------------
# BUG-13: corrupt image, DecompressionBombError, EXIF rotation, multi-page PDF
# ---------------------------------------------------------------------------


def test_bug13_ocr_corrupt_image_decompression_bomb_exif_and_multipage_pdf() -> None:
    """Verify corrupt/bomb images fail fast, small EXIF JPEG transposes, and multi-page PDF tracks count."""
    with pytest.raises(ValueError, match="画像"):
        optimize_receipt_image(b"NOT_AN_IMAGE", "image/jpeg")

    with patch(
        "app.ai_ocr_service.matching.Image.open",
        side_effect=Image.DecompressionBombError("too big"),
    ):
        with pytest.raises(ValueError, match="画像"):
            optimize_receipt_image(b"fake", "image/jpeg")

    # Small 20x10 JPEG with EXIF Orientation=6 (rotate 90 CW -> 10x20)
    img = Image.new("RGB", (20, 10), color=(255, 0, 0))
    exif = Image.Exif()
    exif[274] = 6
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    opt_bytes, opt_mime = optimize_receipt_image(buf.getvalue(), "image/jpeg")
    assert opt_mime == "image/jpeg"
    with Image.open(io.BytesIO(opt_bytes)) as out_img:
        assert out_img.size == (10, 20)

    # Multi-page PDF returns page_count == 2
    from app.ai_ocr_service.client import _prepare_ocr_payload_with_pages

    pdf = fitz.open()
    pdf.new_page()
    pdf.new_page()
    pdf_bytes = pdf.tobytes()
    pdf.close()
    _b, _m, page_count = _prepare_ocr_payload_with_pages(pdf_bytes, "pdf")
    assert page_count == 2


# ---------------------------------------------------------------------------
# BUG-14: batch delete clears stale pending_ids & opening balance key has fy.id
# ---------------------------------------------------------------------------


def test_bug14_batch_delete_clears_stale_pending_ids_and_opening_key_has_fy() -> None:
    """Verify stale pending_ids are cleared when selection changes and opening balance key includes fy.id."""
    st.session_state["btn_del_test_pending_ids"] = [101]
    edited_df = pd.DataFrame([{"selected": True, "id": 202}])

    with (
        patch("streamlit.columns", return_value=(MagicMock(), MagicMock())),
        patch("streamlit.warning"),
        patch("streamlit.container"),
        patch("streamlit.button", return_value=False),
        patch(
            "app.ui.master_catalog_sections._open_batch_delete_dialog"
        ) as mock_dialog,
    ):
        _render_batch_delete_bar(
            edited_df,
            "勘定科目",
            "ver_key",
            "btn_del_test",
            AsyncMock(return_value=None),
        )

    mock_dialog.assert_not_called()
    assert "btn_del_test_pending_ids" not in st.session_state

    # Opening balance widget key includes open_fy.id
    fy = FiscalYear(
        id=42,
        name="FY2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        status="OPEN",
        period_number=1,
    )
    acc = Account(id=7, code="1110", name="現金", type=AccountType.CURRENT_ASSET)
    captured_keys: list[str] = []

    def fake_num_input(*_args: object, **kwargs: object) -> int:
        captured_keys.append(str(kwargs.get("key", "")))
        return 0

    with (
        patch("app.ui.master_sections.call_journal", return_value=[]),
        patch("streamlit.subheader"),
        patch("streamlit.caption"),
        patch("streamlit.form"),
        patch("streamlit.columns", return_value=(MagicMock(), MagicMock())),
        patch("streamlit.markdown"),
        patch("streamlit.divider"),
        patch("streamlit.container"),
        patch("streamlit.form_submit_button", return_value=False),
        patch("streamlit.number_input", side_effect=fake_num_input),
        patch("app.ui.master_sections.render_balance_metrics"),
    ):
        render_opening_balance_section([fy], [acc])

    assert "op_acc_42_7" in captured_keys


# ---------------------------------------------------------------------------
# BUG-15: System Diagnostic gated by STEN_F_DEBUG & secret redaction
# ---------------------------------------------------------------------------


def test_bug15_debug_gate_and_secret_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify STEN_F_DEBUG gates System Diagnostic and secrets are redacted in logs/errors."""
    from app.core_foundation import is_debug_mode_enabled, redact_secrets

    for val in ("", "0", "false", "no"):
        monkeypatch.setenv("STEN_F_DEBUG", val)
        assert is_debug_mode_enabled() is False
    for val in ("1", "true", "yes", "TRUE"):
        monkeypatch.setenv("STEN_F_DEBUG", val)
        assert is_debug_mode_enabled() is True

    monkeypatch.delenv("STEN_F_DEBUG", raising=False)
    with (
        patch("streamlit.sidebar"),
        patch("streamlit.title"),
        patch("streamlit.caption"),
        patch("streamlit.divider"),
        patch("streamlit.warning"),
        patch.object(_APP_MOD, "_render_sidebar_backup"),
        patch.object(_APP_MOD, "render_system_diagnostic") as mock_diag,
    ):
        _APP_MOD.render_sidebar(None, None)
        mock_diag.assert_not_called()

        monkeypatch.setenv("STEN_F_DEBUG", "1")
        _APP_MOD.render_sidebar(None, None)
        mock_diag.assert_called_once()

    raw = (
        "key=AIzaSyDummySecretKey1234567890abcdef "
        "Authorization: Bearer sk-secret-token-123 "
        "x-goog-api-key: my-header-secret"
    )
    redacted = redact_secrets(raw, extra_secrets=("my-custom-secret-99",))
    assert "AIzaSyDummySecretKey1234567890abcdef" not in redacted
    assert "sk-secret-token-123" not in redacted
    assert "my-header-secret" not in redacted
    assert "[REDACTED]" in redacted

    svc = GeminiOCRService()
    err = APIError(
        401, {"error": {"message": "bad key AIzaSyDummySecretKey1234567890abcdef"}}
    )
    formatted = svc._format_api_error_message(
        err, extra_secrets=("AIzaSyDummySecretKey1234567890abcdef",)
    )
    assert "AIzaSyDummySecretKey1234567890abcdef" not in formatted
    assert "[REDACTED]" in formatted


# ---------------------------------------------------------------------------
# BUG-16: 5 miscellaneous fixes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug16_misc_five_fixes(container: Container, tmp_path: Path) -> None:
    """Verify BUG-16 items: error concat, period_number=None rollover, red-slip strip, evidence restore, whitespace validators."""
    # (1) error_message separator preserved
    rd = ReceiptData(error_message="既存エラー", transaction_date="bad-date")
    validated = validate_receipt_structure(rd)
    assert validated.error_message == "既存エラー | 日付フォーマット不正: bad-date"

    # (2) period_number=None rollover preserves None (does not become 1)
    async with container.master_service_scope() as ms:
        fy_old = (await ms.get_fiscal_years())[0]
        assert fy_old.id is not None
        await ms.save_fiscal_year(fy_old.model_copy(update={"period_number": None}))
        await ms.save_account(
            Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
        )
        accs = await ms.get_accounts()
        acc_cash = next(a for a in accs if a.code == "1110")
        acc_sales = next(a for a in accs if a.code == "4110")
        assert acc_cash.id is not None and acc_sales.id is not None

    async with container.fiscal_year_service_scope() as fys:
        next_fy = await fys.close_fiscal_year(fy_old.id)
        assert next_fy.period_number is None
        assert not next_fy.name.startswith("第1期")

    # (3) is_red_slip_transaction / identify_cancelled_transaction_ids strip whitespace
    tx_orig = Transaction(
        id=1,
        occurred_at=date(2026, 5, 1),
        description="売上",
        lines=[
            TransactionLine(account_id=1, debit=100, credit=0),
            TransactionLine(account_id=2, debit=0, credit=100),
        ],
    )
    tx_red = Transaction(
        id=2,
        occurred_at=date(2026, 5, 1),
        description="  [取消: 誤謬] 売上",
        lines=[
            TransactionLine(account_id=1, debit=0, credit=100),
            TransactionLine(account_id=2, debit=100, credit=0),
        ],
    )
    assert is_red_slip_transaction(tx_red) is True
    assert identify_cancelled_transaction_ids([tx_orig, tx_red]) == {1}

    # (4) add_journal_entry_with_evidence restores evidence_path on DB failure
    file_svc = LocalFileService(base_dir=tmp_path)
    tx_ev = Transaction(
        occurred_at=next_fy.start_date,
        description="証憑復元テスト",
        counterparty="テスト商店",
        lines=[
            TransactionLine(account_id=acc_cash.id, debit=1000, credit=0),
            TransactionLine(account_id=acc_sales.id, debit=0, credit=1000),
        ],
    )
    assert tx_ev.evidence_path is None
    async with container.journal_service_scope() as js:
        with patch.object(js, "add_journal_entry", side_effect=RuntimeError("db fail")):
            with pytest.raises(RuntimeError, match="db fail"):
                await js.add_journal_entry_with_evidence(
                    tx_ev, b"%PDF-1.4 test", file_svc
                )
    assert tx_ev.evidence_path is None

    # (5) whitespace-only master fields rejected
    for fn in (
        lambda: Account(code="   ", name="X", type=AccountType.SGA),
        lambda: Account(code="9999", name="   ", type=AccountType.SGA),
        lambda: Counterparty(name="   "),
        lambda: Abstract(account_id=1, text="   "),
    ):
        with pytest.raises(ValidationError):
            fn()
