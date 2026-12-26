# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

"""Unit tests for pure UI helpers, alphanumeric account sorting, and PDF alignment."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import patch
import pandas as pd
import pytest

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
    account_code_sort_key,
)
from app.external_services import PDFService
from app.ui.editor import clean_editor_text
from app.ui.journal_helpers import (
    build_detail_line_rows,
    build_journal_display_rows,
    build_voucher_initial_df,
    build_voucher_transaction,
    filter_journal_entries,
    identify_cancelled_transaction_ids,
    is_red_slip_transaction,
    parse_voucher_editor_lines,
    resolve_evidence_mime,
    resolve_ocr_date,
    resolve_ocr_initial_accounts,
)
from app.ui.master_helpers import (
    build_abstract_commit_plan,
    build_abstract_df,
    build_account_commit_plan,
    build_account_df,
    build_counterparty_commit_plan,
    build_counterparty_df,
    build_fiscal_year_rows,
    extract_selected_pk_ids,
    partition_opening_balance_accounts,
)


def test_account_code_sort_key_orders_numeric_then_alphanumeric() -> None:
    """Verify alphanumeric account codes sort numerically first, then lexicographically."""
    codes = ["A10", "1000", "200", "B01", "1110", "A02"]
    assert sorted(codes, key=account_code_sort_key) == [
        "200",
        "1000",
        "1110",
        "A02",
        "A10",
        "B01",
    ]


@pytest.mark.parametrize(
    ("raw_val", "expected"),
    [
        (None, None),
        (float("nan"), None),
        ("", None),
        ("   ", None),
        ("  テスト  ", "テスト"),
    ],
)
def test_clean_editor_text_handles_nan_and_whitespace(
    raw_val: object, expected: str | None
) -> None:
    """Verify clean_editor_text converts None, NaN, and blank strings to None."""
    assert clean_editor_text(raw_val) == expected


def test_journal_helpers_filter_and_legacy_red_slip_pairing() -> None:
    """Verify cancellation detection handles both explicit FK and legacy description pairing."""
    tx_valid = Transaction(
        id=1,
        occurred_at=date(2026, 4, 5),
        description="通常売上",
        evidence_path="receipt.pdf",
        lines=[
            TransactionLine(account_id=1, debit=1000, credit=0),
            TransactionLine(account_id=2, debit=0, credit=1000),
        ],
    )
    tx_legacy_orig = Transaction(
        id=2,
        occurred_at=date(2026, 4, 6),
        description="誤謬仕訳",
        lines=[
            TransactionLine(account_id=1, debit=500, credit=0),
            TransactionLine(account_id=2, debit=0, credit=500),
        ],
    )
    tx_legacy_red = Transaction(
        id=3,
        occurred_at=date(2026, 4, 6),
        description="[取消: 誤り] 誤謬仕訳",
        lines=[
            TransactionLine(account_id=1, debit=0, credit=500),
            TransactionLine(account_id=2, debit=500, credit=0),
        ],
    )
    assert is_red_slip_transaction(tx_legacy_red) is True
    assert is_red_slip_transaction(tx_valid) is False

    cancelled_ids = identify_cancelled_transaction_ids(
        [tx_valid, tx_legacy_orig, tx_legacy_red]
    )
    assert cancelled_ids == {2}

    filtered, _ = filter_journal_entries(
        [tx_valid, tx_legacy_orig, tx_legacy_red],
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
        exclude_cancelled=True,
        evidence_only=True,
    )
    assert [t.id for t in filtered] == [1]


def test_journal_helpers_row_builders_and_voucher_parsing() -> None:
    """Verify display row flattening, OCR account resolution, and voucher DataFrame parsing."""
    tx = Transaction(
        id=10,
        occurred_at=date(2026, 5, 1),
        description="複合仕訳",
        evidence_path="ev.png",
        lines=[
            TransactionLine(account_id=1, debit=600, credit=0),
            TransactionLine(account_id=2, debit=400, credit=0),
            TransactionLine(account_id=3, debit=0, credit=1000),
        ],
    )
    id_to_lbl: dict[int | None, str] = {
        1: "1110: 現金",
        2: "6170: 消耗品費",
        3: "2110: 買掛金",
    }
    lbl_to_id: dict[str, int | None] = {v: k for k, v in id_to_lbl.items()}

    display_rows = build_journal_display_rows([tx], id_to_lbl)
    assert len(display_rows) == 2
    assert display_rows[0]["証憑"] == "あり"
    assert display_rows[1]["証憑"] == ""
    assert display_rows[1]["借方金額"] == 400

    detail_rows = build_detail_line_rows(tx, id_to_lbl)
    assert len(detail_rows) == 2
    assert detail_rows[0]["貸方科目"] == "2110: 買掛金"

    ocr = ReceiptData(
        total_amount_incl_tax=2500,
        inferred_debit_account_id="2",
        inferred_credit_account_id="現金",
    )
    d_lbl, c_lbl, amt = resolve_ocr_initial_accounts(
        ocr, id_to_lbl, ["", *id_to_lbl.values()]
    )
    assert (d_lbl, c_lbl, amt) == ("6170: 消耗品費", "1110: 現金", 2500)

    edited_df = pd.DataFrame(
        [
            {
                "debit_account": "6170: 消耗品費",
                "debit_amount": "１，５００",
                "credit_account": "1110: 現金",
                "credit_amount": float("nan"),
            },
            {
                "debit_account": "",
                "debit_amount": 0,
                "credit_account": "1110: 現金",
                "credit_amount": 1500,
            },
        ]
    )
    lines = parse_voucher_editor_lines(edited_df, lbl_to_id)
    assert len(lines) == 2
    assert lines[0].debit == 1500
    assert lines[1].credit == 1500


def test_master_helpers_counterparty_preserves_tel_and_tax_rate() -> None:
    """Verify Counterparty edit planning preserves hidden tel and tax_rate attributes under Rule 6."""
    existing_cp = Counterparty(
        id=7,
        name="テスト商事",
        name_kana="テストショウジ",
        trade_name="テスト屋号",
        invoice_number="T1234567890123",
        tel="03-1111-2222",
        tax_rate=Decimal("0.08"),
        debit_account_id=10,
        credit_account_id=20,
        description_template="定例仕入",
    )
    id_to_lbl: dict[int | None, str] = {10: "6170: 消耗品費", 20: "1110: 現金"}
    lbl_to_id: dict[str, int | None] = {v: k for k, v in id_to_lbl.items()}

    cp_df = build_counterparty_df([existing_cp], id_to_lbl)
    assert list(cp_df.columns) == [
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

    plan = build_counterparty_commit_plan(
        added=[{"name": "新規取引先", "invoice_number": "999"}],
        edited={7: {"trade_name": "新屋号"}},
        deleted=[99],
        existing_cps=[existing_cp],
        acc_label_to_id=lbl_to_id,
        acc_id_to_label=id_to_lbl,
    )
    assert len(plan.errors) == 1
    assert len(plan.to_save) == 1
    updated = plan.to_save[0]
    assert updated.trade_name == "新屋号"
    assert updated.tel == "03-1111-2222"
    assert updated.tax_rate == Decimal("0.08")
    assert plan.to_delete == [99]


def test_master_helpers_account_abstract_and_pk_extraction() -> None:
    """Verify Account/Abstract commit planners sanitize NaN and extract selected IDs safely."""
    acc = Account(id=1, code="1110", name="現金", type=AccountType.CURRENT_ASSET)
    acc_df = build_account_df([acc])
    assert acc_df.iloc[0]["code"] == "1110"

    acc_plan = build_account_commit_plan(
        added=[
            {
                "code": "9901",
                "name": "テスト科目",
                "type": "流動資産",
                "description": float("nan"),
            },
            {"code": "", "name": "欠損行", "type": float("nan")},
        ],
        edited={1: {"description": "更新メモ"}},
        deleted=[2],
        existing_accounts=[acc],
    )
    assert len(acc_plan.errors) == 1
    assert len(acc_plan.to_save) == 2
    assert acc_plan.to_save[0].description is None
    assert acc_plan.to_save[1].description == "更新メモ"
    assert acc_plan.to_delete == [2]

    abs_item = Abstract(id=5, account_id=1, text="旅費精算")
    abs_df = build_abstract_df([abs_item], {1: "1110: 現金"})
    assert abs_df.iloc[0]["account"] == "1110: 現金"
    abs_plan = build_abstract_commit_plan(
        added=[{"text": "会議費", "account": "1110: 現金"}],
        edited={5: {"text": "出張旅費"}},
        deleted=[6],
        existing_abs=[abs_item],
        acc_label_to_id={"1110: 現金": 1},
    )
    assert [a.text for a in abs_plan.to_save] == ["会議費", "出張旅費"]
    assert abs_plan.to_delete == [6]

    sel_df = pd.DataFrame(
        [
            {"selected": True, "id": 10},
            {"selected": True, "id": float("nan")},
            {"selected": False, "id": 20},
        ]
    )
    assert extract_selected_pk_ids(sel_df) == [10]


@pytest.mark.asyncio
async def test_trial_balance_uses_alphanumeric_account_code_sorting(
    container: Container,
) -> None:
    """Verify LedgerService.get_trial_balance sorts numeric codes before alphanumeric codes."""
    async with container.master_service_scope() as ms:
        fy = (await ms.get_fiscal_years())[0]
        await ms.save_account(
            Account(code="A01", name="特殊科目", type=AccountType.SGA)
        )
        await ms.save_account(
            Account(code="200", name="数値200", type=AccountType.CURRENT_ASSET)
        )

    async with container.ledger_service_scope() as ls:
        rows = await ls.get_trial_balance(fy.id or 0)
    codes = [r.account_code for r in rows]
    assert codes.index("200") < codes.index("1110") < codes.index("A01")


def test_pdf_service_liabilities_equity_total_baseline_aligned() -> None:
    """Verify PDFService renders 負債・純資産合計 label and amount on identical Y baseline."""
    fy = FiscalYear(
        id=1,
        name="FY2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        status="OPEN",
        period_number=1,
    )
    rpt = FinancialReport(
        fiscal_year=fy,
        current_assets=FinancialSection(
            title="【流動資産】",
            rows=[
                TrialBalanceRow(
                    account_id=1,
                    account_code="1110",
                    account_name="現金",
                    account_type=AccountType.CURRENT_ASSET,
                    balance=1000,
                )
            ],
            total=1000,
        ),
        fixed_assets=FinancialSection(title="【固定資産】"),
        deferred_assets=FinancialSection(title="【繰延資産】"),
        current_liabilities=FinancialSection(title="【流動負債】"),
        fixed_liabilities=FinancialSection(title="【固定負債】"),
        equity=FinancialSection(
            title="【純資産の部】",
            rows=[
                TrialBalanceRow(
                    account_id=2,
                    account_code="3110",
                    account_name="資本金",
                    account_type=AccountType.EQUITY,
                    balance=1000,
                )
            ],
            total=1000,
        ),
        revenue=FinancialSection(title="【売上高】"),
        cost_of_sales=FinancialSection(title="【売上原価】"),
        sga=FinancialSection(title="【販売費及び一般管理費】"),
        non_op_income=FinancialSection(title="【営業外収益】"),
        non_op_expense=FinancialSection(title="【営業外費用】"),
        extra_income=FinancialSection(title="【特別利益】"),
        extra_loss=FinancialSection(title="【特別損失】"),
        total_assets=1000,
        total_liabilities=0,
        total_equity=1000,
        net_income=0,
    )

    drawn_labels: list[tuple[float, str]] = []
    drawn_amounts: list[tuple[float, str]] = []

    from reportlab.pdfgen.canvas import Canvas

    orig_draw_string = Canvas.drawString
    orig_draw_right_string = Canvas.drawRightString

    def spy_draw_string(self: Canvas, x: float, y: float, text: str) -> None:
        drawn_labels.append((y, text))
        orig_draw_string(self, x, y, text)

    def spy_draw_right_string(self: Canvas, x: float, y: float, text: str) -> None:
        drawn_amounts.append((y, text))
        orig_draw_right_string(self, x, y, text)

    with (
        patch.object(Canvas, "drawString", spy_draw_string),
        patch.object(Canvas, "drawRightString", spy_draw_right_string),
    ):
        pdf_bytes = PDFService.generate_annual_report(
            Corporation(name="テスト株式会社"), rpt, fy
        )

    assert pdf_bytes.startswith(b"%PDF")
    assets_total_y = next(y for y, txt in drawn_labels if txt == "資産合計")
    label_y = next(y for y, txt in drawn_labels if txt == "負債・純資産合計")
    amount_y = next(
        y for y, txt in drawn_amounts if txt == "1,000" and abs(y - label_y) < 1.0
    )
    assert label_y == pytest.approx(amount_y)
    assert assets_total_y == pytest.approx(label_y)


def test_refactored_ui_and_domain_helpers() -> None:
    """Verify newly extracted journal/master pure helpers and domain defaults."""
    assert resolve_evidence_mime("scan.PDF") == "application/pdf"
    assert resolve_evidence_mime("photo.png") == "image/png"
    assert resolve_evidence_mime("img.webp") == "image/webp"
    assert resolve_evidence_mime("doc.jpg") == "image/jpeg"

    fallback = date(2026, 4, 1)
    assert resolve_ocr_date(
        ReceiptData(transaction_date="2026-05-15"), fallback
    ) == date(2026, 5, 15)
    assert (
        resolve_ocr_date(ReceiptData(transaction_date="invalid"), fallback) == fallback
    )
    assert resolve_ocr_date(None, fallback) == fallback

    ocr = ReceiptData(
        total_amount_incl_tax=1500,
        inferred_debit_account_id="1",
        inferred_credit_account_id="2",
        description="会議費",
    )
    df_init = build_voucher_initial_df(
        ocr,
        {1: "6180: 接待交際費", 2: "1110: 現金"},
        ["", "1110: 現金", "6180: 接待交際費"],
    )
    assert df_init.iloc[0]["debit_amount"] == 1500
    assert df_init.iloc[0]["debit_account"] == "6180: 接待交際費"

    tx = build_voucher_transaction(
        date(2026, 5, 15),
        " 会議費 ",
        " テストカフェ ",
        "1234567890123",
        [
            TransactionLine(account_id=1, debit=1500, credit=0),
            TransactionLine(account_id=2, debit=0, credit=1500),
        ],
    )
    assert tx.description == "会議費"
    assert tx.counterparty == "テストカフェ"
    assert tx.invoice_number == "T1234567890123"

    accounts = [
        Account(id=1, code="1110", name="現金", type=AccountType.CURRENT_ASSET),
        Account(id=2, code="2110", name="買掛金", type=AccountType.CURRENT_LIABILITY),
        Account(id=3, code="4110", name="売上高", type=AccountType.REVENUE),
    ]
    d_accs, c_accs = partition_opening_balance_accounts(accounts)
    assert [a.code for a in d_accs] == ["1110"]
    assert [a.code for a in c_accs] == ["2110"]

    fy_rows = build_fiscal_year_rows(
        [
            FiscalYear(
                id=1,
                name="FY2025",
                start_date=date(2025, 1, 1),
                end_date=date(2025, 12, 31),
                status="CLOSED",
                period_number=1,
            ),
            FiscalYear(
                id=2,
                name="FY2026",
                start_date=date(2026, 1, 1),
                end_date=date(2026, 12, 31),
                status="OPEN",
                period_number=2,
            ),
        ]
    )
    assert [r["年度名称"] for r in fy_rows] == ["FY2026", "FY2025"]
    assert fy_rows[0]["状態"] == "進行中 (OPEN)"

    corp = Corporation(name="テスト", invoice_number=" 1234567890123 ")
    assert corp.invoice_number == "T1234567890123"
    s1 = FinancialSection(title="A")
    s2 = FinancialSection(title="B")
    assert s1.rows is not s2.rows


def test_build_abstract_commit_plan_collects_validation_errors() -> None:
    """Verify build_abstract_commit_plan emits explicit errors on invalid rows and skips blanks."""
    existing_abs = [Abstract(id=1, account_id=10, text="タクシー代")]
    acc_map: dict[str, int | None] = {"1110: 現金": 10}
    added = [
        {"account": "", "text": ""},  # completely blank placeholder row -> ignored
        {"account": "1110: 現金", "text": ""},  # missing text -> error
        {"account": "9999: 不明科目", "text": "送料"},  # unresolved account -> error
    ]
    edited = {
        1: {"text": "   "},  # clearing text on existing row -> error
    }

    plan = build_abstract_commit_plan(added, edited, [], existing_abs, acc_map)
    assert plan.to_save == []
    assert len(plan.errors) == 3
    assert any("追加行 2" in e and "摘要と勘定科目" in e for e in plan.errors)
    assert any("追加行 3" in e and "摘要と勘定科目" in e for e in plan.errors)
    assert any("タクシー代" in e and "更新内容が不正" in e for e in plan.errors)
    assert (
        build_abstract_df(existing_abs, {10: "1110: 現金"}).iloc[0]["text"]
        == "タクシー代"
    )


def test_render_balance_metrics_displays_balanced_and_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify render_balance_metrics outputs expected labels and difference amounts."""
    from contextlib import nullcontext
    import streamlit as st
    from app.ui.design_system import render_balance_metrics

    recorded: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(st, "grid", lambda _n: nullcontext())
    monkeypatch.setattr(
        st,
        "metric",
        lambda label, value, border=True: recorded.append((label, value, border)),
    )

    render_balance_metrics(1000, 1000)
    render_balance_metrics(
        500,
        200,
        debit_label="資産合計 (借方)",
        credit_label="負債・純資産合計 (貸方)",
        border=False,
    )

    assert recorded[0] == ("借方合計", "¥1,000", True)
    assert recorded[1] == ("貸方合計", "¥1,000", True)
    assert recorded[2] == ("貸借バランス(差額)", "一致", True)
    assert recorded[3] == ("資産合計 (借方)", "¥500", False)
    assert recorded[4] == ("負債・純資産合計 (貸方)", "¥200", False)
    assert recorded[5] == ("貸借バランス(差額)", "¥300", False)


def test_submit_voucher_transaction_resets_lock_on_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify invalid voucher metadata resets journal_tx_submitting and emits st.error."""
    import streamlit as st
    from app.ui.journal_entry_section import _submit_voucher_transaction

    errors: list[str] = []
    fake_state: dict[str, object] = {"journal_tx_submitting": True}
    monkeypatch.setattr(st, "session_state", fake_state)
    monkeypatch.setattr(st, "error", lambda msg: errors.append(str(msg)))

    _submit_voucher_transaction(
        0,
        0,
        date(2026, 5, 1),
        "テスト摘要",
        "テスト取引先",
        "INVALID_INV",
        [
            TransactionLine(account_id=1, debit=1000, credit=0),
            TransactionLine(account_id=2, debit=0, credit=1000),
        ],
        None,
        None,
    )

    assert fake_state["journal_tx_submitting"] is False
    assert len(errors) == 1
    assert "仕訳登録エラー:" in errors[0]


def test_validate_voucher_editor_lines_flags_incomplete_rows() -> None:
    """Verify B-3: incomplete voucher rows (missing account or zero amount) are flagged."""
    from app.ui.journal_helpers import validate_voucher_editor_lines

    df = pd.DataFrame(
        [
            {
                "debit_account": "",
                "debit_amount": 1000,
                "credit_account": "1110: 現金",
                "credit_amount": 0,
            }
        ]
    )
    errs = validate_voucher_editor_lines(df, {"1110: 現金": 1})
    assert len(errs) == 2


def test_build_counterparty_commit_plan_rejects_missing_company_name() -> None:
    """Verify added rows with data but no name and edits clearing name emit errors."""
    from app.domain_contracts import Counterparty
    from app.ui.master_helpers import build_counterparty_commit_plan

    existing = [Counterparty(id=1, name="既存取引先", invoice_number="T1234567890123")]
    plan_add = build_counterparty_commit_plan(
        added=[{"name": "", "invoice_number": "T9999999999999"}],
        edited={},
        deleted=[],
        existing_cps=existing,
        acc_label_to_id={},
        acc_id_to_label={},
    )
    assert plan_add.to_save == []
    assert any("会社名を入力してください" in e for e in plan_add.errors)

    plan_edit = build_counterparty_commit_plan(
        added=[],
        edited={1: {"name": "   "}},
        deleted=[],
        existing_cps=existing,
        acc_label_to_id={},
        acc_id_to_label={},
    )
    assert plan_edit.to_save == []
    assert any("会社名を入力してください" in e for e in plan_edit.errors)


def test_render_voucher_lines_editor_number_columns_default_zero_optional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify amount columns default to 0 and are not required so dynamic rows aren't dropped."""
    import streamlit as st
    from app.ui.journal_entry_section import _render_voucher_lines_editor

    captured: dict[str, object] = {}

    def fake_data_editor(data: pd.DataFrame, **kwargs: object) -> pd.DataFrame:
        captured["column_config"] = kwargs.get("column_config")
        return data

    monkeypatch.setattr(st, "markdown", lambda *a, **kw: None)
    monkeypatch.setattr(st, "warning", lambda *a, **kw: None)
    monkeypatch.setattr(st, "data_editor", fake_data_editor)
    monkeypatch.setattr(
        "app.ui.journal_entry_section.render_balance_metrics",
        lambda *a, **kw: None,
    )

    _render_voucher_lines_editor(
        0,
        0,
        None,
        ["1110: 現金", "5110: 旅費交通費"],
        {"1110: 現金": 1, "5110: 旅費交通費": 2},
        {1: "1110: 現金", 2: "5110: 旅費交通費"},
    )

    col_cfg = captured["column_config"]
    assert isinstance(col_cfg, dict)
    for col_name in ("debit_amount", "credit_amount"):
        cfg = col_cfg[col_name]
        assert cfg["type_config"]["type"] == "number"
        assert cfg["default"] == 0
        assert cfg["required"] is False


def test_render_ocr_upload_step_bumps_prefill_on_clear_and_replace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify clearing/replacing OCR evidence rotates Step 2 keys without breaking manual entry."""
    from types import SimpleNamespace
    import streamlit as st
    from app.ui.journal_entry_section import _render_ocr_upload_step

    class _NoopCtx:
        def __enter__(self) -> _NoopCtx:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    uploaded_holder: dict[str, object] = {"file": None}
    monkeypatch.setattr(st, "subheader", lambda *a, **kw: None)
    monkeypatch.setattr(st, "info", lambda *a, **kw: None)
    monkeypatch.setattr(st, "image", lambda *a, **kw: None)
    monkeypatch.setattr(st, "container", lambda *a, **kw: _NoopCtx())
    monkeypatch.setattr(st, "button", lambda *a, **kw: False)
    monkeypatch.setattr(st, "file_uploader", lambda *a, **kw: uploaded_holder["file"])

    # Case 1: Manual entry without prior OCR does NOT bump voucher_prefill_version
    state_manual: dict[str, object] = {
        "ocr_result": None,
        "ocr_bytes": None,
        "ocr_filename": None,
        "voucher_prefill_version": 0,
    }
    monkeypatch.setattr(st, "session_state", state_manual)
    assert _render_ocr_upload_step(0) is None
    assert state_manual["voucher_prefill_version"] == 0

    # Case 2: Clearing OCR-processed upload resets OCR state AND bumps voucher_prefill_version
    state_cleared: dict[str, object] = {
        "ocr_result": object(),
        "ocr_bytes": b"receipt-a",
        "ocr_filename": "receipt_a.pdf",
        "voucher_prefill_version": 1,
    }
    monkeypatch.setattr(st, "session_state", state_cleared)
    uploaded_holder["file"] = None
    assert _render_ocr_upload_step(0) is None
    assert state_cleared["ocr_result"] is None
    assert state_cleared["ocr_bytes"] is None
    assert state_cleared["ocr_filename"] is None
    assert state_cleared["voucher_prefill_version"] == 2

    # Case 3: Replacing OCR-processed upload with a different file resets state AND bumps version
    state_replaced: dict[str, object] = {
        "ocr_result": object(),
        "ocr_bytes": b"receipt-a",
        "ocr_filename": "receipt_a.pdf",
        "voucher_prefill_version": 2,
    }
    monkeypatch.setattr(st, "session_state", state_replaced)
    uploaded_holder["file"] = SimpleNamespace(
        name="receipt_b.pdf",
        type="application/pdf",
        getvalue=lambda: b"receipt-b",
    )
    result = _render_ocr_upload_step(0)
    assert result is uploaded_holder["file"]
    assert state_replaced["ocr_result"] is None
    assert state_replaced["ocr_bytes"] is None
    assert state_replaced["ocr_filename"] is None
    assert state_replaced["voucher_prefill_version"] == 3
