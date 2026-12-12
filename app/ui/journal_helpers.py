# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

"""Pure transformation helpers for journal entry and general journal UI views."""

from __future__ import annotations

from datetime import date
import pandas as pd

from app.core_foundation import parse_strict_amount
from app.domain_contracts import (
    ReceiptData,
    Transaction,
    TransactionLine,
    identify_cancelled_transaction_ids as identify_cancelled_transaction_ids,
    is_red_slip_transaction as is_red_slip_transaction,
)
from app.ui.editor import clean_editor_text


def filter_journal_entries(
    transactions: list[Transaction],
    start_date: date,
    end_date: date,
    exclude_cancelled: bool,
    evidence_only: bool,
) -> tuple[list[Transaction], set[int]]:
    """Filter transactions by date bounds, cancellation pair exclusion, and evidence presence."""
    cancelled_orig_ids = identify_cancelled_transaction_ids(transactions)
    entries = [
        tx
        for tx in transactions
        if tx.occurred_at is not None and start_date <= tx.occurred_at <= end_date
    ]
    if exclude_cancelled:
        entries = [
            tx
            for tx in entries
            if tx.id not in cancelled_orig_ids and not is_red_slip_transaction(tx)
        ]
    if evidence_only:
        entries = [tx for tx in entries if tx.evidence_path]
    return entries, cancelled_orig_ids


def build_journal_display_rows(
    entries: list[Transaction],
    account_id_to_label: dict[int | None, str],
) -> list[dict[str, object]]:
    """Flatten balanced journal transactions into display rows for history table and CSV export."""
    rows: list[dict[str, object]] = []
    for tx in entries:
        d_lines = [line for line in tx.lines if line.debit > 0]
        c_lines = [line for line in tx.lines if line.credit > 0]
        for i in range(max(len(d_lines), len(c_lines), 1)):
            d = d_lines[i] if i < len(d_lines) else None
            c = c_lines[i] if i < len(c_lines) else None
            rows.append(
                {
                    "選択": False,
                    "id": tx.id,
                    "発生日": str(tx.occurred_at),
                    "記録日時(UTC)": tx.recorded_at.strftime("%Y-%m-%d %H:%M:%S")
                    if tx.recorded_at
                    else "-",
                    "証憑": ("あり" if tx.evidence_path else "-") if i == 0 else "",
                    "借方科目": account_id_to_label.get(d.account_id, "") if d else "",
                    "借方金額": d.debit if d else 0,
                    "貸方科目": account_id_to_label.get(c.account_id, "") if c else "",
                    "貸方金額": c.credit if c else 0,
                    "摘要": tx.description or "",
                    "取引先": tx.counterparty or "",
                    "インボイス番号": tx.invoice_number or "",
                }
            )
    return rows


def build_detail_line_rows(
    tx: Transaction,
    account_id_to_label: dict[int | None, str],
) -> list[dict[str, object]]:
    """Build line-item table rows for a single selected transaction detail card."""
    d_lines = [line for line in tx.lines if line.debit > 0]
    c_lines = [line for line in tx.lines if line.credit > 0]
    detail_rows: list[dict[str, object]] = []
    for i in range(max(len(d_lines), len(c_lines), 1)):
        d = d_lines[i] if i < len(d_lines) else None
        c = c_lines[i] if i < len(c_lines) else None
        detail_rows.append(
            {
                "借方科目": account_id_to_label.get(d.account_id, "") if d else "",
                "借方金額 (¥)": d.debit if d else 0,
                "貸方科目": account_id_to_label.get(c.account_id, "") if c else "",
                "貸方金額 (¥)": c.credit if c else 0,
                "行摘要": tx.description or "",
            }
        )
    return detail_rows


def _resolve_account_label(
    raw_account_ref: str | None,
    account_id_to_label: dict[int | None, str],
    account_labels: list[str],
) -> str:
    """Resolve inferred OCR account ID or name fragment to UI selectbox label."""
    if not raw_account_ref:
        return ""
    val = str(raw_account_ref).strip()
    if val.isdigit():
        return account_id_to_label.get(int(val), "")
    for lbl in account_labels:
        if lbl == val or lbl.split(": ", 1)[-1] == val:
            return lbl
    for lbl in account_labels:
        if val in lbl:
            return lbl
    return ""


def resolve_ocr_initial_accounts(
    ocr: ReceiptData | None,
    account_id_to_label: dict[int | None, str],
    account_labels: list[str],
) -> tuple[str, str, int]:
    """Derive initial debit label, credit label, and gross amount from OCR result."""
    if ocr is None:
        return "", "", 0
    d_init = _resolve_account_label(
        ocr.inferred_debit_account_id, account_id_to_label, account_labels
    )
    c_init = _resolve_account_label(
        ocr.inferred_credit_account_id, account_id_to_label, account_labels
    )
    init_amt = ocr.total_amount_incl_tax or 0
    return d_init, c_init, init_amt


def validate_voucher_editor_lines(
    edited_df: pd.DataFrame,
    account_code_to_id: dict[str, int | None],
) -> list[str]:
    """Detect incomplete, fractional, negative, or unparseable voucher editor rows."""
    errors: list[str] = []
    for idx, (_, row) in enumerate(edited_df.iterrows(), start=1):
        d_val = row.get("debit_amount")
        c_val = row.get("credit_amount")
        d_acc = clean_editor_text(row.get("debit_account")) or ""
        c_acc = clean_editor_text(row.get("credit_account")) or ""

        d_amt: int | None = 0
        c_amt: int | None = 0
        if d_val is not None and not bool(pd.isna(d_val)):
            try:
                d_amt = parse_strict_amount(d_val, allow_negative=False)
            except ValueError as err:
                errors.append(f"行 {idx} (借方金額): {err}")
                d_amt = None

        if c_val is not None and not bool(pd.isna(c_val)):
            try:
                c_amt = parse_strict_amount(c_val, allow_negative=False)
            except ValueError as err:
                errors.append(f"行 {idx} (貸方金額): {err}")
                c_amt = None

        if d_amt is not None:
            if d_amt > 0 and (not d_acc or account_code_to_id.get(d_acc) is None):
                errors.append(
                    f"行 {idx}: 借方金額が入力されていますが借方科目が未選択です。"
                )
            elif d_acc and d_amt <= 0:
                errors.append(
                    f"行 {idx}: 借方科目が選択されていますが借方金額が0円以下です。"
                )

        if c_amt is not None:
            if c_amt > 0 and (not c_acc or account_code_to_id.get(c_acc) is None):
                errors.append(
                    f"行 {idx}: 貸方金額が入力されていますが貸方科目が未選択です。"
                )
            elif c_acc and c_amt <= 0:
                errors.append(
                    f"行 {idx}: 貸方科目が選択されていますが貸方金額が0円以下です。"
                )
    return errors


def parse_voucher_editor_lines(
    edited_df: pd.DataFrame,
    account_code_to_id: dict[str, int | None],
) -> list[TransactionLine]:
    """Parse sanitized single-sided TransactionLine entries from voucher editor DataFrame."""
    tx_lines: list[TransactionLine] = []
    for _, row in edited_df.iterrows():
        d_val = row.get("debit_amount")
        c_val = row.get("credit_amount")
        try:
            d_amt = (
                0
                if d_val is None or bool(pd.isna(d_val))
                else parse_strict_amount(d_val, allow_negative=False)
            )
        except ValueError:
            d_amt = 0
        try:
            c_amt = (
                0
                if c_val is None or bool(pd.isna(c_val))
                else parse_strict_amount(c_val, allow_negative=False)
            )
        except ValueError:
            c_amt = 0

        d_acc = clean_editor_text(row.get("debit_account"))
        if d_acc and d_amt > 0:
            if aid := account_code_to_id.get(d_acc):
                tx_lines.append(TransactionLine(account_id=aid, debit=d_amt, credit=0))
        c_acc = clean_editor_text(row.get("credit_account"))
        if c_acc and c_amt > 0:
            if aid := account_code_to_id.get(c_acc):
                tx_lines.append(TransactionLine(account_id=aid, debit=0, credit=c_amt))
    return tx_lines


def resolve_evidence_mime(filename: str) -> str:
    """Resolve MIME type string from evidence filename extension."""
    lower_name = filename.lower()
    if lower_name.endswith(".pdf"):
        return "application/pdf"
    if lower_name.endswith(".png"):
        return "image/png"
    if lower_name.endswith(".webp"):
        return "image/webp"
    return "image/jpeg"


def resolve_ocr_date(ocr: ReceiptData | None, fallback: date | None = None) -> date:
    """Resolve valid ISO date from OCR payload or return fallback date."""
    default_date = fallback or date.today()
    if ocr and ocr.transaction_date:
        try:
            return date.fromisoformat(ocr.transaction_date)
        except ValueError:
            return default_date
    return default_date


def build_voucher_initial_df(
    ocr: ReceiptData | None,
    account_id_to_label: dict[int | None, str],
    account_labels: list[str],
) -> pd.DataFrame:
    """Build initial single-row voucher DataFrame seeded from OCR extraction."""
    d_init, c_init, init_amt = resolve_ocr_initial_accounts(
        ocr, account_id_to_label, account_labels
    )
    return pd.DataFrame(
        [
            {
                "debit_account": d_init,
                "debit_amount": init_amt,
                "credit_account": c_init,
                "credit_amount": init_amt,
            }
        ]
    )


def build_voucher_transaction(
    tx_date: date,
    tx_desc: str,
    tx_cp: str,
    tx_inv: str,
    tx_lines: list[TransactionLine],
) -> Transaction:
    """Construct validated Transaction domain object from voucher widget inputs."""
    return Transaction(
        occurred_at=tx_date,
        description=tx_desc.strip() if tx_desc else "振替仕訳",
        counterparty=tx_cp.strip() if tx_cp else None,
        invoice_number=tx_inv.strip() if tx_inv else None,
        lines=tx_lines,
    )
