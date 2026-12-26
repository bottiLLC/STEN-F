# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import Counter
import datetime as _dt
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import StrEnum
import math
import re
from typing import Final, TypedDict
import unicodedata

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.core_foundation import MAX_AMOUNT

_DIGIT_13_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9]{13}$")


def _normalize_invoice_number(v: object) -> str | None:
    """Normalize invoice number by trimming, removing hyphens, and prepending 'T' if 13 digits.

    Args:
        v: Input invoice number representation.

    Returns:
        Normalized registration number string starting with 'T' or None.
    """
    if not isinstance(v, str):
        return None
    cleaned = (
        unicodedata.normalize("NFKC", v)
        .strip()
        .replace("-", "")
        .replace(" ", "")
        .upper()
    )
    if not cleaned:
        return None
    if _DIGIT_13_PATTERN.fullmatch(cleaned):
        return f"T{cleaned}"
    return cleaned


def _coerce_decimal_rate(v: object) -> Decimal | None:
    """Coerce numeric or string tax rate inputs into exact Decimal values."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return v if v.is_finite() else None
    if isinstance(v, float):
        if not math.isfinite(v):
            return None
        return Decimal(str(v))
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, str):
        stripped = v.strip()
        if not stripped:
            return None
        try:
            parsed = Decimal(stripped)
            return parsed if parsed.is_finite() else None
        except InvalidOperation as e:
            raise ValueError(f"Invalid tax_rate decimal value: {v!r}") from e
    raise ValueError(f"Unsupported tax_rate type: {type(v).__name__}")


# --- 1. Datum Plane (Enums, Constants, and Schemas) ---
class AccountType(StrEnum):
    """Accounting classification category adhering to Japanese double-entry standards."""

    CURRENT_ASSET = "CurrentAsset"
    FIXED_ASSET = "FixedAsset"
    DEFERRED_ASSET = "DeferredAsset"
    CURRENT_LIABILITY = "CurrentLiability"
    FIXED_LIABILITY = "FixedLiability"
    EQUITY = "Equity"
    REVENUE = "Revenue"
    COST_OF_SALES = "CostOfSales"
    SGA = "SGA"
    NON_OPERATING_INCOME = "NonOperatingIncome"
    NON_OPERATING_EXPENSE = "NonOperatingExpense"
    EXTRAORDINARY_INCOME = "ExtraordinaryIncome"
    EXTRAORDINARY_LOSS = "ExtraordinaryLoss"
    TAXES = "Taxes"

    @property
    def label(self) -> str:
        """Japanese localized display label for account classification."""
        labels: Final[dict[str, str]] = {
            "CurrentAsset": "流動資産",
            "FixedAsset": "固定資産",
            "DeferredAsset": "繰延資産",
            "CurrentLiability": "流動負債",
            "FixedLiability": "固定負債",
            "Equity": "純資産",
            "Revenue": "売上高",
            "CostOfSales": "売上原価",
            "SGA": "販管費",
            "NonOperatingIncome": "営業外収益",
            "NonOperatingExpense": "営業外費用",
            "ExtraordinaryIncome": "特別利益",
            "ExtraordinaryLoss": "特別損失",
            "Taxes": "法人税等",
        }
        return labels.get(self.value, self.value)

    @classmethod
    def from_label(cls, label: str) -> AccountType:
        """Resolve AccountType enum variant from Japanese localized label.

        Args:
            label: Japanese accounting category name.

        Returns:
            Resolved AccountType enum member.

        Raises:
            ValueError: If label does not map to any known AccountType.
        """
        for t in cls:
            if t.label == label:
                return t
        raise ValueError(f"Unknown label: {label}")

    @classmethod
    def from_any(cls, value: AccountType | str) -> AccountType:
        """Resolve AccountType enum variant from enum member, label, value, or enum string.

        Args:
            value: AccountType instance, localized label, enum value, member name, or repr string.

        Returns:
            Resolved AccountType enum member.

        Raises:
            ValueError: If value cannot be resolved to any AccountType.
        """
        if isinstance(value, cls):
            return value
        if not isinstance(value, str):
            raise ValueError(
                f"Cannot resolve AccountType from non-string value: {value!r}"
            )
        raw = value.strip()
        for member in cls:
            if member.label == raw:
                return member
        try:
            return cls(raw)
        except ValueError:
            pass
        clean = raw.removeprefix("AccountType.")
        if clean in cls.__members__:
            return cls[clean]
        for member in cls:
            if (
                member.value.lower() == raw.lower()
                or member.name.lower() == clean.lower()
            ):
                return member
        raise ValueError(f"Unknown AccountType value or label: '{value}'")


_RAW_ACCOUNTS: Final[tuple[tuple[str, str, AccountType, str], ...]] = (
    ("1110", "現金", AccountType.CURRENT_ASSET, "手元の現金"),
    ("1120", "当座預金", AccountType.CURRENT_ASSET, "当座預金口座"),
    ("1130", "普通預金", AccountType.CURRENT_ASSET, "普通預金口座"),
    ("1140", "有価証券", AccountType.CURRENT_ASSET, "売買目的の有価証券"),
    ("1150", "仮払金", AccountType.CURRENT_ASSET, "使途不明の支出など"),
    ("1160", "前払費用", AccountType.CURRENT_ASSET, "継続的役務提供の前払い"),
    ("1170", "立替金", AccountType.CURRENT_ASSET, "他者負担分の立替払い"),
    ("1180", "未収入金", AccountType.CURRENT_ASSET, "本業以外の営業外未収金"),
    (
        "1185",
        "仮払法人税等",
        AccountType.CURRENT_ASSET,
        "配当の源泉所得税・中間納付法人税等",
    ),
    ("1190", "売掛金", AccountType.CURRENT_ASSET, "商品・サービスの掛け代金"),
    ("1510", "建物", AccountType.FIXED_ASSET, "事務所・店舗等の建物"),
    ("1520", "車両運搬具", AccountType.FIXED_ASSET, "営業車・トラックなど"),
    ("1530", "工具器具備品", AccountType.FIXED_ASSET, "PC・什器など（10万円以上）"),
    ("1540", "ソフトウェア", AccountType.FIXED_ASSET, "自社利用等の無形固定資産"),
    ("1550", "投資有価証券", AccountType.FIXED_ASSET, "長期保有目的の株式・投資信託等"),
    (
        "1590",
        "減価償却累計額",
        AccountType.FIXED_ASSET,
        "固定資産の減価償却累計額（間接法・評価勘定）",
    ),
    ("1710", "創立費", AccountType.DEFERRED_ASSET, "会社設立にかかった費用"),
    ("1720", "開業費", AccountType.DEFERRED_ASSET, "営業開始までにかかった費用"),
    ("2110", "買掛金", AccountType.CURRENT_LIABILITY, "仕入先への未払代金"),
    ("2120", "未払金", AccountType.CURRENT_LIABILITY, "固定資産購入や経費等の未払額"),
    ("2130", "未払費用", AccountType.CURRENT_LIABILITY, "継続的役務提供の未払分"),
    ("2140", "預り金", AccountType.CURRENT_LIABILITY, "源泉税・社保等の預り分"),
    ("2150", "短期借入金", AccountType.CURRENT_LIABILITY, "1年以内に返済予定の借入金"),
    (
        "2160",
        "未払法人税等",
        AccountType.CURRENT_LIABILITY,
        "確定申告納付予定の法人税等",
    ),
    ("2170", "前受金", AccountType.CURRENT_LIABILITY, "受注時の内金・前受け分"),
    ("2180", "仮受金", AccountType.CURRENT_LIABILITY, "内容未確定の入金"),
    ("2510", "長期借入金", AccountType.FIXED_LIABILITY, "返済期日が1年を超える借入金"),
    ("2520", "役員借入金", AccountType.FIXED_LIABILITY, "代表者・役員からの長期借入金"),
    ("3110", "資本金", AccountType.EQUITY, "出資者から払い込まれた資金"),
    ("3120", "繰越利益剰余金", AccountType.EQUITY, "過年度からの累積利益"),
    ("4110", "売上高", AccountType.REVENUE, "本業のサービス・商品販売収入"),
    ("4120", "その他売上高", AccountType.REVENUE, "本業に付随する少額の収入"),
    ("5110", "仕入高", AccountType.COST_OF_SALES, "販売商品の仕入費用"),
    ("5120", "外注費", AccountType.COST_OF_SALES, "外部への業務委託費用"),
    ("6110", "役員報酬", AccountType.SGA, "役員に対する報酬"),
    ("6120", "給料手当", AccountType.SGA, "従業員に対する給与・賞与"),
    ("6130", "法定福利費", AccountType.SGA, "健康保険・厚生年金の会社負担分"),
    ("6140", "福利厚生費", AccountType.SGA, "従業員のための慶弔費・飲食代等"),
    ("6150", "旅費交通費", AccountType.SGA, "電車代、バス代、出張旅費など"),
    ("6160", "通信費", AccountType.SGA, "電話代、インターネット代、切手代"),
    ("6170", "消耗品費", AccountType.SGA, "10万円未満の物品購入"),
    ("6180", "接待交際費", AccountType.SGA, "取引先との飲食代、贈答品など"),
    ("6190", "租税公課", AccountType.SGA, "固定資産税、印紙代など"),
    ("6200", "支払手数料", AccountType.SGA, "振込手数料、専門家報酬など"),
    ("6210", "減価償却費", AccountType.SGA, "資産の費用化"),
    ("6220", "雑費", AccountType.SGA, "その他少額の費用"),
    ("7110", "受取利息", AccountType.NON_OPERATING_INCOME, "預金利息など"),
    ("7120", "受取配当金", AccountType.NON_OPERATING_INCOME, "株式配当金など"),
    (
        "7125",
        "有価証券売却益",
        AccountType.NON_OPERATING_INCOME,
        "有価証券の売却による利益",
    ),
    ("7130", "雑収入", AccountType.NON_OPERATING_INCOME, "その他営業外の収益"),
    ("7510", "支払利息", AccountType.NON_OPERATING_EXPENSE, "借入金の利息"),
    (
        "7515",
        "有価証券売却損",
        AccountType.NON_OPERATING_EXPENSE,
        "有価証券の売却による損失",
    ),
    ("7520", "創立費償却", AccountType.NON_OPERATING_EXPENSE, "創立費の償却"),
    ("7530", "開業費償却", AccountType.NON_OPERATING_EXPENSE, "開業費の償却"),
    ("9110", "法人税、住民税及び事業税", AccountType.TAXES, "法人税、住民税及び事業税"),
)


class DefaultAccountDict(TypedDict):
    """Dictionary representation of a standard default account template."""

    code: str
    name: str
    type: AccountType
    description: str


class TrialBalanceRawRow(TypedDict):
    """Raw aggregated row from database query representing trial balance totals."""

    account_id: int
    total_debit: int
    total_credit: int


DEFAULT_ACCOUNTS: Final[tuple[DefaultAccountDict, ...]] = tuple(
    {"code": c, "name": n, "type": t, "description": d} for c, n, t, d in _RAW_ACCOUNTS
)


class Account(BaseModel):
    """Chart of accounts entity representing a ledger account."""

    id: int | None = Field(None, description="Database ID")
    code: str = Field(..., min_length=1, max_length=10)
    name: str = Field(..., min_length=1)
    type: AccountType
    description: str | None = None

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    @field_validator("code", "name", mode="before")
    @classmethod
    def _strip_required_fields(cls, v: object) -> object:
        """Strip whitespace so whitespace-only account codes and names fail validation."""
        if isinstance(v, str):
            return v.strip()
        return v


class Corporation(BaseModel):
    """Tenant legal entity profile for financial reporting."""

    id: int | None = None
    name: str = ""
    address: str | None = None
    representative_title: str | None = None
    representative_name: str | None = None
    invoice_number: str | None = Field(None, pattern=r"^T[0-9]{13}$")

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    @field_validator("invoice_number", mode="before")
    @classmethod
    def clean_invoice_number(cls, v: object) -> str | None:
        """Strip whitespace, normalize zenkaku, and auto-prepend 'T' if 13 digits."""
        return _normalize_invoice_number(v)


class Counterparty(BaseModel):
    """Vendor or customer entity for transaction indexing and T-number lookup."""

    id: int | None = None
    name: str = Field(..., min_length=1)
    name_kana: str | None = None
    trade_name: str | None = None
    invoice_number: str | None = Field(None, pattern=r"^T[0-9]{13}$")
    tel: str | None = None
    tax_rate: Decimal | None = None
    debit_account_id: int | None = None
    credit_account_id: int | None = None
    description_template: str | None = None

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    @field_validator("tax_rate", mode="before")
    @classmethod
    def _validate_tax_rate(cls, v: object) -> Decimal | None:
        """Coerce numeric or string tax rate into Decimal."""
        return _coerce_decimal_rate(v)

    @field_validator("invoice_number", mode="before")
    @classmethod
    def clean_invoice_number(cls, v: object) -> str | None:
        """Strip whitespace, normalize zenkaku, and auto-prepend 'T' if 13 digits.

        Args:
            v: Input invoice number representation.

        Returns:
            Normalized registration number string or None.
        """
        return _normalize_invoice_number(v)

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, v: object) -> object:
        """Strip whitespace so whitespace-only counterparty names fail validation."""
        if isinstance(v, str):
            return v.strip()
        return v

    @field_validator(
        "name_kana", "trade_name", "description_template", "tel", mode="before"
    )
    @classmethod
    def clean_empty_strings(cls, v: object) -> str | None:
        """Convert empty strings to None for optional text attributes."""
        if isinstance(v, str):
            s = v.strip()
            return s if s else None
        return None


class FiscalYear(BaseModel):
    """Accounting financial period definition."""

    id: int | None = Field(None, description="ID")
    name: str = Field(..., description="年度名 (例: 第10期)")
    start_date: date = Field(..., description="開始日")
    end_date: date = Field(..., description="終了日")
    status: str = Field("OPEN", description="ステータス (OPEN/CLOSED)")
    period_number: int | None = Field(None, description="期数 (数値)")

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    @model_validator(mode="after")
    def validate_dates_and_status(self) -> FiscalYear:
        """Validate date ordering and status value.

        Returns:
            Validated FiscalYear instance.

        Raises:
            ValueError: If start_date is after end_date or status is invalid.
        """
        if self.start_date > self.end_date:
            raise ValueError("開始日は終了日以前の日付である必要があります。")
        if self.status not in ("OPEN", "CLOSED"):
            raise ValueError(f"無効なステータスです: {self.status}")
        return self


class Abstract(BaseModel):
    """Common transaction summary description snippet."""

    id: int | None = Field(None, description="ID")
    account_id: int = Field(..., description="紐づく勘定科目ID")
    text: str = Field(..., min_length=1, description="摘要内容")
    account_name: str | None = None

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    @field_validator("text", mode="before")
    @classmethod
    def _strip_text(cls, v: object) -> object:
        """Strip whitespace so whitespace-only abstract text fails validation."""
        if isinstance(v, str):
            return v.strip()
        return v


class TransactionLine(BaseModel):
    """Single split leg of a double-entry journal entry."""

    id: int | None = None
    account_id: int
    debit: int = Field(default=0, ge=0, le=MAX_AMOUNT)
    credit: int = Field(default=0, ge=0, le=MAX_AMOUNT)
    account: Account | None = None

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    @model_validator(mode="after")
    def validate_single_side(self) -> TransactionLine:
        """Enforce Single-Side Line and Non-Zero Posting Constraints under Rules 2 & 6.

        Returns:
            Validated TransactionLine instance.

        Raises:
            ValueError: If both debit and credit amounts are positive, or both are zero.
        """
        if self.debit > 0 and self.credit > 0:
            raise ValueError(
                "1つの明細行に借方金額と貸方金額の両方を設定することはできません。"
            )
        if self.debit == 0 and self.credit == 0:
            raise ValueError(
                "1つの明細行に借方金額または貸方金額のいずれか（1円以上）を設定してください。"
            )
        return self

    @property
    def amount(self) -> int:
        """Effective absolute amount of this journal line."""
        return self.debit if self.debit > 0 else self.credit


class Transaction(BaseModel):
    """Double-entry balanced accounting journal transaction entry adhering to Dual-Timestamp and Immutability invariants."""

    id: int | None = None
    occurred_at: _dt.date | None = Field(
        default=None, description="Business transaction occurrence date"
    )
    date: _dt.date | None = Field(
        default=None, description="Backward-compatible alias for occurred_at"
    )
    recorded_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Immutable system recording UTC timestamp",
    )
    description: str
    lines: list[TransactionLine] = Field(default_factory=list)
    is_deleted: bool = False
    deleted_at: datetime | None = None
    counterparty: str | None = None
    invoice_number: str | None = Field(None, pattern=r"^T[0-9]{13}$")
    evidence_path: str | None = None
    reversed_transaction_id: int | None = Field(
        default=None,
        description="Target original transaction ID if this entry is a reversing red slip",
    )

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _remap_occurred_date(cls, data: object) -> object:
        """Map legacy 'date' field to 'occurred_at' if occurred_at is missing."""
        if isinstance(data, dict):
            mapped = dict(data)
            if mapped.get("occurred_at") is None and mapped.get("date") is not None:
                mapped["occurred_at"] = mapped["date"]
            return mapped
        return data

    @model_validator(mode="after")
    def check_balance(self) -> Transaction:
        """Verify date synchronization and strict debit and credit balance conservation under Zero-Tolerance Balance (Rule 2).

        Returns:
            Validated Transaction instance.

        Raises:
            ValueError: If line items are insufficient, dates missing, or debit total does not strictly equal credit total.
        """
        if (
            self.occurred_at is not None
            and self.date is not None
            and self.occurred_at != self.date
        ):
            raise ValueError(
                f"Transaction occurred_at ({self.occurred_at}) and date ({self.date}) must match"
            )
        if self.occurred_at is None and self.date is not None:
            self.occurred_at = self.date
        elif self.occurred_at is not None and self.date is None:
            self.date = self.occurred_at
        if self.occurred_at is None:
            raise ValueError("Transaction requires occurred_at or date")

        if len(self.lines) < 2:
            raise ValueError(
                f"Invalid Transaction: At least 2 lines (debit and credit legs) required, got {len(self.lines)}"
            )
        total_debit = sum(line.debit for line in self.lines)
        total_credit = sum(line.credit for line in self.lines)
        if total_debit != total_credit:
            raise ValueError(
                f"Unbalanced Transaction: Debit({total_debit}) != Credit({total_credit})"
            )
        if total_debit <= 0:
            raise ValueError(
                "Invalid Transaction: Total debit and credit must be greater than 0"
            )
        return self

    @field_validator("recorded_at", mode="after")
    @classmethod
    def _normalize_recorded_at_utc(cls, v: datetime) -> datetime:
        """Normalize recorded_at to timezone-aware UTC to prevent naive/aware sort crashes."""
        if v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc)

    @field_validator("invoice_number", mode="before")
    @classmethod
    def clean_invoice_number(cls, v: object) -> str | None:
        """Sanitize invoice registration number string and auto-prepend 'T' if 13 digits.

        Args:
            v: Input invoice number representation.

        Returns:
            Normalized registration number string or None.
        """
        return _normalize_invoice_number(v)


class TaxBreakdownItem(BaseModel):
    """Tax rate slice extracted from receipts."""

    tax_rate: str
    tax_amount: int | None = None
    amount_excl_tax: int | None = None
    model_config = ConfigDict(from_attributes=True, extra="forbid")


class ReceiptRawExtractionSchema(BaseModel):
    """Structured raw extraction schema for Gemini multimodal OCR."""

    date: str | None = Field(None, description="Transaction date in YYYY-MM-DD format")
    total_amount: int | None = Field(
        None, description="Total amount paid including tax (integer)"
    )
    invoice_number: str | None = Field(
        None,
        description="Invoice registration number exactly as visible on receipt (e.g. T1234567890123 or partial digits)",
    )
    raw_company_name: str | None = Field(
        None, description="Store or company name exactly as visible on image"
    )
    tel: str | None = Field(
        None,
        description="Telephone number visible on receipt (with or without hyphens)",
    )

    model_config = ConfigDict(from_attributes=True, extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def _remap_legacy_fields(cls, data: object) -> object:
        """Remap legacy schema field names for backward compatibility."""
        if isinstance(data, dict):
            mapped = dict(data)
            if "merchant_name" in mapped and "raw_company_name" not in mapped:
                mapped["raw_company_name"] = mapped.pop("merchant_name")
            if "transaction_date" in mapped and "date" not in mapped:
                mapped["date"] = mapped.pop("transaction_date")
            if "total_amount_incl_tax" in mapped and "total_amount" not in mapped:
                mapped["total_amount"] = mapped.pop("total_amount_incl_tax")
            if (
                "invoice_registration_number" in mapped
                and "invoice_number" not in mapped
            ):
                mapped["invoice_number"] = mapped.pop("invoice_registration_number")
            return mapped
        return data


class VendorMasterRecord(BaseModel):
    """Vendor master entry schema for Python-side composite matching."""

    vendor_id: int
    name: str
    trade_name: str | None = None
    invoice_number: str | None = None
    tel: str | None = None
    debit_account: str | None = None
    credit_account: str | None = None
    description_template: str | None = None
    tax_rate: Decimal | None = None

    model_config = ConfigDict(from_attributes=True, extra="ignore")

    @field_validator("tax_rate", mode="before")
    @classmethod
    def _validate_tax_rate(cls, v: object) -> Decimal | None:
        """Coerce numeric or string tax rate into Decimal."""
        return _coerce_decimal_rate(v)


class MatchScoreResult(BaseModel):
    """Evaluation result from multi-stage composite scoring."""

    score: float
    is_identified: bool
    matched_vendor: VendorMasterRecord | None = None
    breakdown: dict[str, float] = Field(default_factory=dict)

    model_config = ConfigDict(from_attributes=True, extra="forbid")


class ReceiptData(BaseModel):
    """Parsed structured data payload from OCR receipts."""

    merchant_name: str | None = None
    raw_company_name: str | None = None
    transaction_date: str | None = None
    total_amount_incl_tax: int | None = None
    invoice_registration_number: str | None = None
    tel: str | None = None
    tax_rate: Decimal | None = None
    tax_breakdown: list[TaxBreakdownItem] | None = None
    total_tax_amount: int | None = None
    total_amount_excl_tax: int | None = None
    match_score: float = 0.0
    needs_manual_review: bool = False
    is_registered_merchant: bool = False
    error_message: str | None = None
    inferred_debit_account_id: str | None = None
    inferred_credit_account_id: str | None = None
    description: str | None = None
    is_dictionary_matched: bool = False
    pdf_page_count: int = 1

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    @field_validator("tax_rate", mode="before")
    @classmethod
    def _validate_tax_rate(cls, v: object) -> Decimal | None:
        """Coerce numeric or string tax rate into Decimal."""
        return _coerce_decimal_rate(v)


class SystemSettings(BaseModel):
    """Global system configuration model stored in database."""

    id: int | None = Field(None, description="Database ID")
    ai_api_key: str | None = Field(None, description="Gemini API Key for AI operations")
    backup_path: str | None = Field(None, description="Database backup directory path")

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    @field_validator("ai_api_key", mode="before")
    @classmethod
    def _normalize_api_key(cls, v: object) -> str | None:
        """Normalize blank or whitespace-only API keys to None."""
        if v is None:
            return None
        stripped = str(v).strip()
        return stripped if stripped else None


class TrialBalanceRow(BaseModel):
    """Single row aggregated in the trial balance sheet."""

    account_id: int
    account_code: str
    account_name: str
    account_type: AccountType
    debit_total: int = 0
    credit_total: int = 0
    balance: int = 0
    debit_balance: int = 0
    credit_balance: int = 0
    model_config = ConfigDict(from_attributes=True, extra="forbid")


class FinancialSection(BaseModel):
    """Grouped financial categories in trial balance or financial reports."""

    title: str
    rows: list[TrialBalanceRow] = Field(default_factory=list)
    total: int = 0
    model_config = ConfigDict(from_attributes=True, extra="forbid")


class FinancialReport(BaseModel):
    """Annual financial statement set (Balance Sheet & Profit and Loss)."""

    fiscal_year: FiscalYear
    current_assets: FinancialSection
    fixed_assets: FinancialSection
    deferred_assets: FinancialSection
    current_liabilities: FinancialSection
    fixed_liabilities: FinancialSection
    equity: FinancialSection
    revenue: FinancialSection
    cost_of_sales: FinancialSection
    sga: FinancialSection
    non_op_income: FinancialSection
    non_op_expense: FinancialSection
    extra_income: FinancialSection
    extra_loss: FinancialSection
    taxes: FinancialSection = Field(
        default_factory=lambda: FinancialSection(title="【法人税等】")
    )
    total_assets: int = 0
    total_liabilities: int = 0
    total_equity: int = 0
    gross_profit: int = 0
    operating_income: int = 0
    ordinary_income: int = 0
    income_before_tax: int = 0
    net_income: int = 0
    model_config = ConfigDict(from_attributes=True, extra="forbid")


# --- 2. Public Domain Interfaces ---
class IMasterRepository(ABC):
    """Abstract contract for master entity persistence and retrieval."""

    @abstractmethod
    async def get_system_settings(self) -> SystemSettings:
        """Fetch singleton system settings."""
        ...

    @abstractmethod
    async def save_system_settings(self, settings: SystemSettings) -> SystemSettings:
        """Persist or update system settings."""
        ...

    @abstractmethod
    async def get_corporation(self) -> Corporation | None:
        """Fetch tenant corporation profile."""
        ...

    @abstractmethod
    async def save_corporation(self, corp: Corporation) -> Corporation:
        """Persist or update corporation profile."""
        ...

    @abstractmethod
    async def get_fiscal_years(self) -> list[FiscalYear]:
        """List all defined fiscal years."""
        ...

    @abstractmethod
    async def get_fiscal_year(self, fy_id: int) -> FiscalYear | None:
        """Fetch specific fiscal year by ID."""
        ...

    @abstractmethod
    async def save_fiscal_year(
        self, fy: FiscalYear, *, auto_commit: bool = True
    ) -> FiscalYear:
        """Persist or update fiscal year."""
        ...

    @abstractmethod
    async def delete_fiscal_year(self, fy_id: int) -> bool:
        """Delete fiscal year by ID."""
        ...

    @abstractmethod
    async def get_counterparties(self) -> list[Counterparty]:
        """List all counterparties."""
        ...

    @abstractmethod
    async def save_counterparty(
        self, counterparty: Counterparty, *, auto_commit: bool = True
    ) -> Counterparty:
        """Persist or update counterparty."""
        ...

    @abstractmethod
    async def get_counterparty_by_keyword(self, keyword: str) -> Counterparty | None:
        """Find counterparty by exact or fuzzy name match."""
        ...

    @abstractmethod
    async def delete_counterparty(
        self, cp_id: int, *, auto_commit: bool = True
    ) -> bool:
        """Delete counterparty by ID."""
        ...

    @abstractmethod
    async def get_accounts(self) -> list[Account]:
        """List all chart of accounts."""
        ...

    @abstractmethod
    async def save_account(
        self, account: Account, *, auto_commit: bool = True
    ) -> Account:
        """Persist or update account."""
        ...

    @abstractmethod
    async def delete_account(
        self, account_id: int, *, auto_commit: bool = True
    ) -> bool:
        """Delete account by ID."""
        ...

    @abstractmethod
    async def has_account_references(self, account_id: int) -> bool:
        """Check whether account ID is referenced by abstracts or counterparties."""
        ...

    @abstractmethod
    async def get_abstracts(self) -> list[Abstract]:
        """List all predefined abstracts."""
        ...

    @abstractmethod
    async def save_abstract(
        self, abstract: Abstract, *, auto_commit: bool = True
    ) -> Abstract:
        """Persist or update abstract."""
        ...

    @abstractmethod
    async def delete_abstract(self, abs_id: int, *, auto_commit: bool = True) -> bool:
        """Delete abstract by ID."""
        ...

    @abstractmethod
    async def commit(self) -> None:
        """Commit pending unit of work."""
        ...


class ILedgerRepository(ABC):
    """Abstract contract for double-entry bookkeeping ledger operations."""

    @abstractmethod
    async def get_accounts(self) -> list[Account]:
        """List all chart of accounts."""
        ...

    @abstractmethod
    async def get_transactions(
        self,
        start_date: date | None = None,
        end_date: date | None = None,
        include_deleted: bool = False,
        include_relationships: bool = False,
    ) -> list[Transaction]:
        """Query transactions matching date range and deletion flags."""
        ...

    @abstractmethod
    async def get_transactions_by_account(
        self,
        account_id: int,
        start_date: date | None = None,
        end_date: date | None = None,
        include_deleted: bool = False,
    ) -> list[Transaction]:
        """Query transactions impacting specific account ID."""
        ...

    @abstractmethod
    async def add_transaction(self, transaction: Transaction) -> int:
        """Insert new double-entry transaction and return ID."""
        ...

    @abstractmethod
    async def reverse_transaction(
        self,
        original_tx_id: int,
        reason: str = "誤謬取消",
        occurred_at: date | None = None,
    ) -> int:
        """Rectify error solely by creating a new reversing entry (red slip) under Rule 1."""
        ...

    @abstractmethod
    async def has_transactions_for_account(self, account_id: int) -> bool:
        """Check whether any transaction references given account ID."""
        ...

    @abstractmethod
    async def delete_transaction(self, transaction_id: int) -> bool:
        """Deprecated: Direct deletion prohibited by Rule 1. Use reverse_transaction."""
        ...

    @abstractmethod
    async def get_trial_balance_data(
        self, fiscal_year_id: int
    ) -> list[TrialBalanceRawRow]:
        """Compute aggregated trial balance rows for fiscal period."""
        ...

    @abstractmethod
    async def commit(self) -> None:
        """Commit transaction unit of work."""
        ...

    @abstractmethod
    async def update_transaction(self, transaction: Transaction) -> bool:
        """Deprecated: Direct update prohibited by Rule 1. Use reverse_transaction."""
        ...

    @abstractmethod
    async def update_evidence_path(self, transaction_id: int, path: str) -> bool:
        """Prohibited by Rule 1 (Absolute Immutability). Use add_journal_entry_with_evidence."""
        ...

    @abstractmethod
    async def get_fiscal_year(self, fiscal_year_id: int) -> FiscalYear | None:
        """Fetch fiscal year metadata."""
        ...


def account_code_sort_key(code: str) -> tuple[int, str]:
    """Derive deterministic numeric-first sort key for alphanumeric account codes."""
    stripped = code.strip()
    return (int(stripped) if stripped.isdigit() else 999999, stripped)


def compute_next_fiscal_year_dates(current_end: date) -> tuple[date, date]:
    """Calculate start and end boundary dates for succeeding fiscal period."""
    next_start = current_end + timedelta(days=1)
    if next_start.month == 2 and next_start.day == 29:
        return next_start, _dt.date(next_start.year + 1, 2, 28)
    try:
        target = next_start.replace(year=next_start.year + 1)
    except ValueError:
        target = next_start.replace(year=next_start.year + 1, month=2, day=28)
    return next_start, target - timedelta(days=1)


def resolve_open_fiscal_year(fys: list[FiscalYear]) -> FiscalYear | None:
    """Return the chronologically earliest active OPEN fiscal year from a collection."""
    open_fys = [fy for fy in fys if fy.status == "OPEN"]
    return min(open_fys, key=lambda fy: fy.start_date) if open_fys else None


def is_red_slip_transaction(tx: Transaction) -> bool:
    """Return True when transaction is a reversing (red slip) journal entry."""
    return tx.reversed_transaction_id is not None or (
        tx.description or ""
    ).strip().startswith("[取消:")


def _is_inverted_lines(orig: Transaction, rev: Transaction) -> bool:
    """Return True when rev lines are the exact debit/credit inversion of orig lines."""
    orig_sig = Counter((ln.account_id, ln.debit, ln.credit) for ln in orig.lines)
    rev_sig = Counter((ln.account_id, ln.credit, ln.debit) for ln in rev.lines)
    return orig_sig == rev_sig


def identify_cancelled_transaction_ids(transactions: list[Transaction]) -> set[int]:
    """Identify original transaction IDs cancelled by active reversing entries, including legacy rows."""
    active_txs = [tx for tx in transactions if not tx.is_deleted]
    cancelled_orig_ids: set[int] = {
        tx.reversed_transaction_id
        for tx in active_txs
        if tx.reversed_transaction_id is not None
    }

    sorted_cands = sorted(
        (c for c in active_txs if c.id is not None),
        key=lambda c: c.id or 0,
        reverse=True,
    )

    for tx in active_txs:
        tx_desc_stripped = (tx.description or "").strip()
        if tx.reversed_transaction_id is None and tx_desc_stripped.startswith("[取消:"):
            target_desc = (
                tx_desc_stripped.split("]", 1)[-1].strip()
                if "]" in tx_desc_stripped
                else ""
            )
            for cand in sorted_cands:
                if (
                    cand.id is not None
                    and tx.id is not None
                    and cand.id < tx.id
                    and cand.id not in cancelled_orig_ids
                    and not is_red_slip_transaction(cand)
                    and (cand.description or "").strip() == target_desc
                    and _is_inverted_lines(cand, tx)
                ):
                    cancelled_orig_ids.add(cand.id)
                    break

    return cancelled_orig_ids
