# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

from __future__ import annotations

from datetime import date
from decimal import Decimal
import hashlib
import io
from pathlib import Path
from PIL import Image
import pytest
from pytest_mock import MockerFixture
from google.genai.errors import APIError
import fitz

from app.ai_ocr_service import GeminiOCRService, normalize_receipt_file_format
from app.application_services import Container
from app.domain_contracts import (
    AccountType,
    Corporation,
    Counterparty,
    FinancialReport,
    FinancialSection,
    FiscalYear,
    ReceiptData,
    TaxBreakdownItem,
    TrialBalanceRow,
)
from app.external_services import LocalFileService, PDFService


def _create_dummy_image() -> bytes:
    """Generate minimal PNG image byte array for OCR mocking."""
    img = Image.new("RGB", (60, 60), color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_normalize_receipt_file_format() -> None:
    """Verify normalize_receipt_file_format normalizes MIME types, extensions, and paths."""
    # MIME types
    assert normalize_receipt_file_format("application/pdf") == "pdf"
    assert normalize_receipt_file_format("APPLICATION/PDF") == "pdf"
    assert normalize_receipt_file_format("image/png") == "png"
    assert normalize_receipt_file_format("image/jpeg") == "jpeg"
    assert normalize_receipt_file_format("image/jpg") == "jpeg"
    assert normalize_receipt_file_format("image/pjpeg") == "jpeg"
    assert normalize_receipt_file_format("image/webp") == "webp"

    # Dotted extensions & filenames
    assert normalize_receipt_file_format(".pdf") == "pdf"
    assert normalize_receipt_file_format("receipt.PDF") == "pdf"
    assert normalize_receipt_file_format(".png") == "png"
    assert normalize_receipt_file_format("test.jpg") == "jpg"
    assert normalize_receipt_file_format(".jpeg") == "jpeg"
    assert normalize_receipt_file_format("sample.webp") == "webp"

    # Bare extensions
    assert normalize_receipt_file_format("pdf") == "pdf"
    assert normalize_receipt_file_format("png") == "png"
    assert normalize_receipt_file_format("jpg") == "jpg"
    assert normalize_receipt_file_format("jpeg") == "jpeg"
    assert normalize_receipt_file_format("webp") == "webp"

    # Unsupported formats
    with pytest.raises(ValueError, match="サポートされていないファイル形式です: exe"):
        normalize_receipt_file_format("exe")
    with pytest.raises(ValueError, match="サポートされていないファイル形式です"):
        normalize_receipt_file_format("application/zip")
    with pytest.raises(ValueError, match="サポートされていないファイル形式です"):
        normalize_receipt_file_format("document.docx")


# --- 1. OCR Service Extraction & Mocking Tests ---
@pytest.mark.asyncio
async def test_ocr_service_validations(container: Container) -> None:
    """Verify OCR input boundary validation."""
    # Arrange
    service = GeminiOCRService()
    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-gemini-key"
        await ms.save_system_settings(settings_obj)

    # Act & Assert
    with pytest.raises(ValueError, match="アップロードされたファイルが空です"):
        await service.extract_receipt_data(b"", "application/pdf")

    with pytest.raises(ValueError, match="サポートされていないファイル形式です"):
        await service.extract_receipt_data(b"dummy", "exe")


@pytest.mark.asyncio
async def test_ocr_service_extraction_without_api_key_raises_value_error(
    container: Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure OCR extraction fails with actionable error message when AI API key is not configured."""
    # Arrange
    from app.core_foundation import settings

    monkeypatch.setattr(settings, "GEMINI_API_KEY", None)
    service = GeminiOCRService()
    dummy_img = _create_dummy_image()

    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = ""
        await ms.save_system_settings(settings_obj)

    # Act & Assert
    with pytest.raises(
        ValueError, match="AI連携用のAPIキー（Gemini）が設定されていません"
    ):
        await service.extract_receipt_data(dummy_img, "png")


@pytest.mark.asyncio
async def test_ocr_service_extraction_with_mock(
    container: Container, mocker: MockerFixture
) -> None:
    """Verify Gemini API JSON response parsing, single-shot execution, and data contracts."""
    # Arrange
    service = GeminiOCRService()
    dummy_img = _create_dummy_image()

    mock_resp = mocker.MagicMock()
    mock_resp.output_text = '{"raw_company_name": "㈱テストストア", "date": "2026-05-10", "total_amount": 4800, "invoice_number": "T1234567890123"}'
    mock_resp.status = "completed"
    mock_resp.errors = None
    mock_resp.error = None
    mock_create = mocker.patch(
        "google.genai._gaos.google_genai.GeminiNextGenInteractions.create",
        return_value=mock_resp,
    )

    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-golden-key"
        await ms.save_system_settings(settings_obj)

    # Act
    receipt = await service.extract_receipt_data(dummy_img, "png")

    # Assert - Single shot execution
    assert mock_create.call_count == 1
    assert receipt.transaction_date == "2026-05-10"
    assert receipt.total_amount_incl_tax == 4800
    assert receipt.invoice_registration_number == "T1234567890123"


@pytest.mark.asyncio
async def test_ocr_service_dual_model_invocation(
    container: Container, mocker: MockerFixture
) -> None:
    """Verify that both gemini-3.5-flash-lite and gemini-helium can be invoked via Interactions API."""
    from app.core_foundation import settings

    assert settings.GEMINI_DEFAULT_MODEL == "gemini-3.5-flash-lite"
    assert settings.GEMINI_HIGH_PRECISION_MODEL == "gemini-helium"

    # Arrange
    service = GeminiOCRService()
    dummy_img = _create_dummy_image()

    mock_resp = mocker.MagicMock()
    mock_resp.output_text = '{"raw_company_name": "モデルテスト商店", "date": "2026-07-20", "total_amount": 12000, "invoice_number": null}'
    mock_resp.status = "completed"
    mock_resp.errors = None
    mock_resp.error = None
    mock_create = mocker.patch(
        "google.genai._gaos.google_genai.GeminiNextGenInteractions.create",
        return_value=mock_resp,
    )

    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-golden-key"
        await ms.save_system_settings(settings_obj)

    # Act 1: Fast model
    receipt_fast = await service.extract_receipt_data(
        dummy_img, "png", model_id="gemini-3.5-flash-lite"
    )
    assert receipt_fast.total_amount_incl_tax == 12000
    fast_kwargs = mock_create.call_args_list[0].kwargs
    assert fast_kwargs["model"] == "gemini-3.5-flash-lite"
    assert fast_kwargs["store"] is False
    assert fast_kwargs["system_instruction"]
    assert fast_kwargs["response_format"]["type"] == "text"
    assert fast_kwargs["response_format"]["mime_type"] == "application/json"
    assert "schema" in fast_kwargs["response_format"]
    assert "temperature" not in fast_kwargs

    # Act 2: High-precision model
    receipt_boost = await service.extract_receipt_data(
        dummy_img, "png", model_id="gemini-helium"
    )
    assert receipt_boost.total_amount_incl_tax == 12000
    boost_kwargs = mock_create.call_args_list[1].kwargs
    assert boost_kwargs["model"] == "gemini-helium"
    assert boost_kwargs["store"] is False
    assert "temperature" not in boost_kwargs


@pytest.mark.asyncio
async def test_ocr_service_extraction_parses_markdown_fenced_json(
    container: Container, mocker: MockerFixture
) -> None:
    """Verify JSON block extraction when LLM returns markdown fenced code."""
    # Arrange
    service = GeminiOCRService()
    dummy_img = _create_dummy_image()

    mock_resp = mocker.MagicMock()
    mock_resp.output_text = '```json\n{"raw_company_name": "マークダウン商店", "date": "2026-06-01", "total_amount": 3300}\n```'
    mock_resp.status = "completed"
    mock_resp.errors = None
    mock_resp.error = None
    mock_create = mocker.patch(
        "google.genai._gaos.google_genai.GeminiNextGenInteractions.create",
        return_value=mock_resp,
    )

    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-golden-key"
        await ms.save_system_settings(settings_obj)

    # Act
    receipt = await service.extract_receipt_data(dummy_img, "png")

    # Assert
    assert mock_create.call_count == 1
    assert receipt.merchant_name == "マークダウン商店"
    assert receipt.total_amount_incl_tax == 3300
    assert receipt.transaction_date == "2026-06-01"


# --- 1.1 Python Multi-stage Composite Scoring & Extraction Preservation Tests ---
def test_composite_scoring_invoice_13_digits_exact_match_short_circuit() -> None:
    """Verify that 13-digit exact invoice match yields immediate 100 points short-circuit."""
    from app.ai_ocr_service import calculate_match_score
    from app.domain_contracts import ReceiptRawExtractionSchema, VendorMasterRecord

    raw = ReceiptRawExtractionSchema(
        invoice_number="T1234567890123",
        raw_company_name="全く異なる社名",
        tel="09099999999",
    )
    vendor = VendorMasterRecord(
        vendor_id=1,
        name="株式会社本物商事",
        invoice_number="T1234567890123",
        tel="0312345678",
    )

    score, breakdown = calculate_match_score(raw, vendor)
    assert score == 100.0
    assert breakdown["invoice"] == 100.0


def test_composite_scoring_invoice_partial_10_digits_match() -> None:
    """Verify that partial 10-digit invoice match awards 70 points."""
    from app.ai_ocr_service import calculate_match_score
    from app.domain_contracts import ReceiptRawExtractionSchema, VendorMasterRecord

    raw = ReceiptRawExtractionSchema(
        invoice_number="1234567890",  # 10 digits
        raw_company_name=None,
        tel=None,
    )
    vendor = VendorMasterRecord(
        vendor_id=1,
        name="テスト商事",
        invoice_number="T0001234567890",
        tel=None,
    )

    score, breakdown = calculate_match_score(raw, vendor)
    assert score == 70.0
    assert breakdown["invoice"] == 70.0


def test_composite_scoring_telephone_normalized_exact_match() -> None:
    """Verify that telephone number match awards 80 points."""
    from app.ai_ocr_service import calculate_match_score
    from app.domain_contracts import ReceiptRawExtractionSchema, VendorMasterRecord

    raw = ReceiptRawExtractionSchema(
        tel="03-1234-5678",
        raw_company_name=None,
        invoice_number=None,
    )
    vendor = VendorMasterRecord(
        vendor_id=2,
        name="電話一致商事",
        tel="0312345678",
    )

    score, breakdown = calculate_match_score(raw, vendor)
    assert score == 80.0
    assert breakdown["tel"] == 80.0


def test_composite_scoring_fuzzy_company_name_and_threshold_pass() -> None:
    """Verify company name partial ratio scaling and combined threshold clearance."""
    from app.ai_ocr_service import (
        match_counterparty_master,
    )
    from app.domain_contracts import ReceiptRawExtractionSchema, VendorMasterRecord

    raw = ReceiptRawExtractionSchema(
        invoice_number="1234567890",  # +70 pts
        raw_company_name="スターバックス渋谷店",  # partial match with "スターバックス"
        tel=None,
    )
    vendor = VendorMasterRecord(
        vendor_id=3,
        name="スターバックス コーヒー ジャパン 株式会社",
        invoice_number="T9991234567890",
        debit_account="会議費",
        tax_rate=Decimal("0.10"),
    )

    result = match_counterparty_master(raw, [vendor])
    assert result.score >= 75.0
    assert result.is_identified is True
    assert result.matched_vendor is not None
    assert result.matched_vendor.name == "スターバックス コーヒー ジャパン 株式会社"


def test_composite_scoring_below_75_preserves_raw_extracted_fields() -> None:
    """Verify that score < 75 flags manual review while preserving all extracted fields."""
    from app.ai_ocr_service import (
        map_extraction_to_receipt_data,
        match_counterparty_master,
    )
    from app.domain_contracts import ReceiptRawExtractionSchema, VendorMasterRecord

    raw = ReceiptRawExtractionSchema(
        date="2026-08-15",
        total_amount=5400,
        raw_company_name="未登録カフェ",
        invoice_number="T9876543210123",
        tel="0399998888",
    )
    unmatched_vendor = VendorMasterRecord(
        vendor_id=99,
        name="全く無関係な電気通信",
        invoice_number="T1111111111111",
        tel="0300000000",
    )

    match_result = match_counterparty_master(raw, [unmatched_vendor])
    assert match_result.score < 75.0
    assert match_result.is_identified is False

    receipt = map_extraction_to_receipt_data(raw, match_result)
    # Architectural Invariant: Field preservation under unconfirmed status
    assert receipt.needs_manual_review is True
    assert receipt.is_registered_merchant is False
    assert receipt.transaction_date == "2026-08-15"
    assert receipt.total_amount_incl_tax == 5400
    assert receipt.merchant_name == "未登録カフェ"
    assert receipt.raw_company_name == "未登録カフェ"
    assert receipt.invoice_registration_number == "T9876543210123"
    assert receipt.tel == "0399998888"


@pytest.mark.parametrize(
    ("status_code", "error_payload", "expected_keyword"),
    [
        (
            400,
            {"error": {"message": "API_KEY_INVALID: API key not valid."}},
            "Gemini API キーが無効または未設定です",
        ),
        (
            403,
            {"error": {"message": "PERMISSION_DENIED"}},
            "アクセス権限が拒否されました",
        ),
        (
            429,
            {"error": {"message": "RESOURCE_EXHAUSTED: quota exceeded"}},
            "利用上限（クォータ／レート制限）に達しました",
        ),
        (
            500,
            {"error": {"message": "INTERNAL: backend failure"}},
            "Google Gemini サーバー側で一時的な障害が発生しています",
        ),
        (
            503,
            {"error": {"message": "UNAVAILABLE"}},
            "Google Gemini サーバー側で一時的な障害が発生しています",
        ),
    ],
)
def test_ocr_api_error_message_formatting_per_status_code(
    status_code: int, error_payload: dict[str, object], expected_keyword: str
) -> None:
    """Verify Gemini API error codes format to accurate, user-friendly Japanese messages."""
    # Arrange
    service = GeminiOCRService()
    api_err = APIError(status_code, error_payload)

    # Act
    msg = service._format_api_error_message(api_err)

    # Assert
    assert expected_keyword in msg


def test_ocr_api_error_message_formatting_unrecognized_error() -> None:
    """Verify unrecognized APIError formats with standard error prefix and code."""
    # Arrange
    service = GeminiOCRService()
    generic_err = APIError(418, {"error": {"message": "I'm a teapot"}})

    # Act
    msg = service._format_api_error_message(generic_err)

    # Assert
    assert "Gemini API エラー (Code: 418)" in msg
    assert "I'm a teapot" in msg


# --- 2. OCR Structural Validation Tests ---
class TestOCRStructuralValidation:
    """Test suite ensuring fail-fast semantic validation of parsed receipts."""

    def setup_method(self) -> None:
        """Initialize OCR service fixture for structural validation test suite."""
        self.service = GeminiOCRService()

    def test_valid_receipt_passes_without_manual_review(self) -> None:
        """Verify structurally valid receipt payload clears validation flags without errors."""
        # Arrange
        data = ReceiptData(
            tax_breakdown=[
                TaxBreakdownItem(tax_rate="10%", tax_amount=100, amount_excl_tax=1000)
            ],
            total_tax_amount=100,
            total_amount_excl_tax=1000,
            total_amount_incl_tax=1100,
            transaction_date="2023-10-01",
        )

        # Act
        validated = self.service._validate_receipt(data)

        # Assert
        assert validated.needs_manual_review is False
        assert validated.error_message is None

    @pytest.mark.parametrize(
        ("invalid_data", "expected_err"),
        [
            (
                ReceiptData(
                    tax_breakdown=[
                        TaxBreakdownItem(
                            tax_rate="10%", tax_amount=50, amount_excl_tax=1000
                        )
                    ],
                    total_amount_incl_tax=1050,
                ),
                "消費税計算不整合",
            ),
            (
                ReceiptData(
                    tax_breakdown=[
                        TaxBreakdownItem(
                            tax_rate="10%", tax_amount=100, amount_excl_tax=1000
                        )
                    ],
                    total_tax_amount=200,
                ),
                "消費税合計不整合",
            ),
            (
                ReceiptData(
                    total_amount_excl_tax=1000,
                    total_tax_amount=100,
                    total_amount_incl_tax=1200,
                ),
                "支払合計不整合",
            ),
            (
                ReceiptData(transaction_date="2023/10/01"),
                "日付フォーマット不正",
            ),
            (
                ReceiptData(invoice_registration_number="12345"),
                "インボイス番号の形式が不正です",
            ),
        ],
    )
    def test_structural_validation_rules_flag_manual_review(
        self, invalid_data: ReceiptData, expected_err: str
    ) -> None:
        """Verify individual validation anomalies flag needs_manual_review and set error message."""
        # Act
        validated = self.service._validate_receipt(invalid_data)

        # Assert
        assert validated.needs_manual_review is True
        assert validated.error_message is not None
        assert expected_err in validated.error_message

    def test_invoice_number_cleaning_and_whitespace_removal(self) -> None:
        """Verify that dirty invoice number strings are cleansed to valid T-numbers."""
        # Arrange
        data_dirty = ReceiptData(
            invoice_registration_number="登録番号: T1234567890123 です"
        )

        # Act
        validated_dirty = self.service._validate_receipt(data_dirty)

        # Assert
        assert validated_dirty.needs_manual_review is False
        assert validated_dirty.invoice_registration_number == "T1234567890123"


# --- 3. PDF Financial Report Generation & Dencho Compliance Tests ---
def test_pdf_service_generation_with_standard_profit_report() -> None:
    """Verify ReportLab rendering of financial report PDF with positive net income."""
    # Arrange
    corp = Corporation(
        name="合同会社テスト",
        address="東京都渋谷区1-2-3",
        representative_title="代表社員",
        representative_name="山田 太郎",
    )
    fy = FiscalYear(
        id=1,
        name="第1期",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        period_number=1,
        status="OPEN",
    )

    def make_sec(title: str, t: AccountType, amount: int = 100) -> FinancialSection:
        return FinancialSection(
            title=title,
            rows=[
                TrialBalanceRow(
                    account_id=1,
                    account_code="1110",
                    account_name="現金",
                    account_type=t,
                    debit_total=amount,
                    credit_total=0,
                    balance=amount,
                    debit_balance=amount,
                    credit_balance=0,
                )
            ],
            total=amount,
        )

    rpt = FinancialReport(
        fiscal_year=fy,
        current_assets=make_sec("流動資産", AccountType.CURRENT_ASSET, 300),
        fixed_assets=make_sec("固定資産", AccountType.FIXED_ASSET, 0),
        deferred_assets=make_sec("繰延資産", AccountType.DEFERRED_ASSET, 0),
        current_liabilities=make_sec("流動負債", AccountType.CURRENT_LIABILITY, 100),
        fixed_liabilities=make_sec("固定負債", AccountType.FIXED_LIABILITY, 0),
        equity=make_sec("純資産", AccountType.EQUITY, 200),
        revenue=make_sec("売上高", AccountType.REVENUE, 500),
        cost_of_sales=make_sec("売上原価", AccountType.COST_OF_SALES, 200),
        sga=make_sec("販売管理費", AccountType.SGA, 100),
        non_op_income=make_sec("営業外収益", AccountType.NON_OPERATING_INCOME, 0),
        non_op_expense=make_sec("営業外費用", AccountType.NON_OPERATING_EXPENSE, 0),
        extra_income=make_sec("特別利益", AccountType.EXTRAORDINARY_INCOME, 0),
        extra_loss=make_sec("特別損失", AccountType.EXTRAORDINARY_LOSS, 0),
        total_assets=300,
        total_liabilities=100,
        total_equity=200,
        gross_profit=300,
        operating_income=200,
        ordinary_income=200,
        income_before_tax=200,
        net_income=200,
    )

    # Act
    pdf_bytes = PDFService.generate_annual_report(
        corp=corp,
        rpt=rpt,
        fy=fy,
        report_date=date(2026, 12, 31),
        audit_date=date(2026, 12, 31),
    )

    # Assert
    assert isinstance(pdf_bytes, bytes)
    assert len(pdf_bytes) > 1000
    assert pdf_bytes.startswith(b"%PDF")


def test_pdf_service_generation_with_deficit_and_missing_representative() -> None:
    """Verify ReportLab rendering of financial report with net loss and minimal corporation profile."""
    # Arrange
    corp = Corporation(name="合同会社赤字テスト")
    fy = FiscalYear(
        id=2,
        name="第2期",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        period_number=2,
        status="OPEN",
    )
    empty_sec = FinancialSection(title="空セクション", rows=[], total=0)
    rpt = FinancialReport(
        fiscal_year=fy,
        current_assets=empty_sec,
        fixed_assets=empty_sec,
        deferred_assets=empty_sec,
        current_liabilities=empty_sec,
        fixed_liabilities=empty_sec,
        equity=empty_sec,
        revenue=empty_sec,
        cost_of_sales=empty_sec,
        sga=FinancialSection(
            title="販売管理費",
            rows=[
                TrialBalanceRow(
                    account_id=1,
                    account_code="6110",
                    account_name="給料手当",
                    account_type=AccountType.SGA,
                    balance=50000,
                    debit_balance=50000,
                )
            ],
            total=50000,
        ),
        non_op_income=empty_sec,
        non_op_expense=empty_sec,
        extra_income=empty_sec,
        extra_loss=empty_sec,
        total_assets=0,
        total_liabilities=0,
        total_equity=0,
        gross_profit=0,
        operating_income=-50000,
        ordinary_income=-50000,
        income_before_tax=-50000,
        net_income=-50000,
    )

    # Act
    from unittest.mock import patch
    from reportlab.pdfgen.canvas import Canvas

    drawn_strings: list[str] = []
    orig_draw_string = Canvas.drawString

    def spy_draw_string(self: Canvas, x: float, y: float, text: str) -> None:
        drawn_strings.append(text)
        orig_draw_string(self, x, y, text)

    with patch.object(Canvas, "drawString", spy_draw_string):
        pdf_bytes = PDFService.generate_annual_report(
            corp=corp,
            rpt=rpt,
            fy=fy,
        )

    # Assert
    assert isinstance(pdf_bytes, bytes)
    assert len(pdf_bytes) > 1000
    assert pdf_bytes.startswith(b"%PDF")
    assert "当期純損失" in drawn_strings
    assert "営業損失" in drawn_strings


# --- 4. Filename Sanitization & OCR Defensive Handling ---
@pytest.mark.parametrize(
    ("raw_name", "expected_clean"),
    [
        ("領収書 / PC購入: 2026", "領収書  PC購入 2026"),
        ("Invoice*?<>|", "Invoice"),
        ("  test-file_01  ", "test-file_01"),
        ("", ""),
    ],
)
def test_sanitize_file_name_cleans_forbidden_filesystem_characters(
    raw_name: str, expected_clean: str
) -> None:
    """Verify filename sanitizer strips characters invalid in standard filesystem paths."""
    # Arrange
    from app.external_services import _sanitize_file_name

    # Act
    cleaned = _sanitize_file_name(raw_name)

    # Assert
    assert cleaned == expected_clean


@pytest.mark.parametrize(
    ("raw_text", "expected_contains"),
    [
        ("", ""),
        ("   ", ""),
        ('{"merchant": "A"}', '{"merchant": "A"}'),
        ('```json\n{"merchant": "B"}\n```', '{"merchant": "B"}'),
        ('```\n{"merchant": "C"}\n```', '{"merchant": "C"}'),
        ('  {"merchant": "D"}  ', '{"merchant": "D"}'),
    ],
)
def test_ocr_clean_json_codeblock_extracts_clean_json_payload(
    raw_text: str, expected_contains: str
) -> None:
    """Verify markdown code fence stripping and whitespace trimming from LLM responses."""
    # Arrange
    from app.ai_ocr_service import clean_json_codeblock

    # Act
    extracted = clean_json_codeblock(raw_text)

    # Assert
    assert extracted == expected_contains


@pytest.mark.asyncio
async def test_ocr_service_handles_safety_blocked_response_raises_value_error(
    container: Container, mocker: MockerFixture
) -> None:
    """Verify OCR handles candidate safety blocking by raising informative ValueError."""
    # Arrange
    service = GeminiOCRService()
    dummy_img = _create_dummy_image()

    mock_resp = mocker.MagicMock()
    mock_resp.output_text = ""
    mock_resp.status = "failed"
    mock_resp.errors = ["SAFETY"]
    mock_resp.error = None
    mocker.patch(
        "google.genai._gaos.google_genai.GeminiNextGenInteractions.create",
        return_value=mock_resp,
    )

    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-key"
        await ms.save_system_settings(settings_obj)

    # Act & Assert
    with pytest.raises(
        ValueError, match="コンテンツ安全フィルターにより生成がブロックされました"
    ):
        await service.extract_receipt_data(dummy_img, "png")


@pytest.mark.asyncio
async def test_ocr_service_extraction_with_registered_counterparty_sets_dictionary_matched(
    container: Container, mocker: MockerFixture
) -> None:
    """Verify OCR matches registered counterparty dictionary and sets matching flags."""
    # Arrange
    service = GeminiOCRService()
    dummy_img = _create_dummy_image()

    mock_resp = mocker.MagicMock()
    mock_resp.output_text = '{"raw_company_name": "登録済み珈琲店", "date": "2026-05-15", "total_amount": 650, "invoice_number": "T1234567890123"}'
    mock_resp.status = "completed"
    mock_resp.errors = None
    mock_resp.error = None
    mocker.patch(
        "google.genai._gaos.google_genai.GeminiNextGenInteractions.create",
        return_value=mock_resp,
    )

    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-key"
        await ms.save_system_settings(settings_obj)
        await ms.save_counterparty(
            Counterparty(name="登録済み珈琲店", invoice_number="T1234567890123")
        )

    # Act
    receipt = await service.extract_receipt_data(dummy_img, "png")

    # Assert
    assert receipt.merchant_name == "登録済み珈琲店"
    assert receipt.is_registered_merchant is True
    assert receipt.is_dictionary_matched is True


@pytest.mark.asyncio
async def test_ocr_service_extraction_with_recitation_blocked_raises_value_error(
    container: Container, mocker: MockerFixture
) -> None:
    """Verify GeminiOCRService raises ValueError when interaction errors indicate RECITATION."""
    # Arrange
    service = GeminiOCRService()
    dummy_img = _create_dummy_image()

    mock_resp = mocker.MagicMock()
    mock_resp.output_text = ""
    mock_resp.status = "failed"
    mock_resp.errors = ["RECITATION"]
    mock_resp.error = None
    mocker.patch(
        "google.genai._gaos.google_genai.GeminiNextGenInteractions.create",
        return_value=mock_resp,
    )

    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-key"
        await ms.save_system_settings(settings_obj)

    # Act & Assert
    with pytest.raises(
        ValueError, match="著作権・引用制限（Recitation）により生成がブロックされました"
    ):
        await service.extract_receipt_data(dummy_img, "png")


@pytest.mark.asyncio
async def test_ocr_service_extraction_with_other_finish_reason_raises_value_error(
    container: Container, mocker: MockerFixture
) -> None:
    """Verify GeminiOCRService raises ValueError when interaction status indicates interruption."""
    # Arrange
    service = GeminiOCRService()
    dummy_img = _create_dummy_image()

    mock_resp = mocker.MagicMock()
    mock_resp.output_text = ""
    mock_resp.status = "incomplete"
    mock_resp.errors = None
    mock_resp.error = None
    mocker.patch(
        "google.genai._gaos.google_genai.GeminiNextGenInteractions.create",
        return_value=mock_resp,
    )

    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-key"
        await ms.save_system_settings(settings_obj)

    # Act & Assert
    with pytest.raises(ValueError, match="AIモデルの出力が中断されました"):
        await service.extract_receipt_data(dummy_img, "png")


@pytest.mark.asyncio
async def test_ocr_service_extraction_with_empty_response_text_raises_value_error(
    container: Container, mocker: MockerFixture
) -> None:
    """Verify GeminiOCRService raises ValueError when response has no text and completed status."""
    # Arrange
    service = GeminiOCRService()
    dummy_img = _create_dummy_image()

    mock_resp = mocker.MagicMock()
    mock_resp.output_text = ""
    mock_resp.status = "completed"
    mock_resp.errors = None
    mock_resp.error = None
    mocker.patch(
        "google.genai._gaos.google_genai.GeminiNextGenInteractions.create",
        return_value=mock_resp,
    )

    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-key"
        await ms.save_system_settings(settings_obj)

    # Act & Assert
    with pytest.raises(ValueError, match="Gemini APIから空の応答が返されました。"):
        await service.extract_receipt_data(dummy_img, "png")


@pytest.mark.asyncio
async def test_ocr_service_extraction_with_corrupted_pdf_raises_value_error(
    container: Container,
) -> None:
    """Verify extract_receipt_data raises ValueError when provided invalid/corrupted PDF bytes."""
    # Arrange
    service = GeminiOCRService()
    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-key"
        await ms.save_system_settings(settings_obj)

    corrupted_pdf = b"%PDF-corrupted invalid byte sequence"

    # Act & Assert
    with pytest.raises(
        ValueError, match="PDFファイルの読み込み・レンダリングに失敗しました"
    ):
        await service.extract_receipt_data(corrupted_pdf, "pdf")

    with pytest.raises(
        ValueError, match="PDFファイルの読み込み・レンダリングに失敗しました"
    ):
        await service.extract_receipt_data(corrupted_pdf, "application/pdf")


@pytest.mark.asyncio
async def test_ocr_service_extraction_with_empty_page_pdf_raises_value_error(
    container: Container, mocker: MockerFixture
) -> None:
    """Verify extract_receipt_data raises ValueError when provided 0-page PDF bytes."""
    # Arrange
    service = GeminiOCRService()
    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-key"
        await ms.save_system_settings(settings_obj)

    mock_doc = mocker.MagicMock()
    mock_doc.__len__.return_value = 0
    mocker.patch("fitz.open", return_value=mock_doc)

    # Act & Assert
    with pytest.raises(ValueError, match="PDFファイルが空（0ページ）です"):
        await service.extract_receipt_data(b"%PDF-sample", "application/pdf")


@pytest.mark.asyncio
async def test_ocr_service_extraction_with_valid_pdf_renders_and_parses(
    container: Container, mocker: MockerFixture
) -> None:
    """Verify Gemini OCR parses valid PDF bytes via PyMuPDF rendering and accepts MIME types."""
    # Arrange
    service = GeminiOCRService()
    doc = fitz.open()
    doc.new_page(width=300, height=300)
    pdf_bytes = doc.tobytes()

    mock_resp = mocker.MagicMock()
    mock_resp.output_text = (
        '{"raw_company_name": "㈱PDFストア", "date": "2026-06-15", '
        '"total_amount": 9900, "invoice_number": "T9999999999999"}'
    )
    mock_resp.status = "completed"
    mock_resp.errors = None
    mock_resp.error = None
    mock_create = mocker.patch(
        "google.genai._gaos.google_genai.GeminiNextGenInteractions.create",
        return_value=mock_resp,
    )

    async with container.master_service_scope() as ms:
        settings_obj = await ms.get_system_settings()
        settings_obj.ai_api_key = "test-golden-key"
        await ms.save_system_settings(settings_obj)

    # Act - invoke with MIME type "application/pdf"
    receipt = await service.extract_receipt_data(pdf_bytes, "application/pdf")

    # Assert
    assert mock_create.call_count == 1
    assert receipt.transaction_date == "2026-06-15"
    assert receipt.total_amount_incl_tax == 9900
    assert receipt.invoice_registration_number == "T9999999999999"


@pytest.mark.asyncio
async def test_local_file_service_save_evidence_for_transaction_sanitizes_legal_prefixes(
    tmp_path: Path,
) -> None:
    """Verify save_evidence_for_transaction cleans Japanese corporate entity prefixes from filename."""
    # Arrange
    file_service = LocalFileService(base_dir=tmp_path)
    file_payload = b"dummy electronic receipt payload"
    tx_date = date(2026, 4, 15)

    # Act
    saved_path_str = await file_service.save_evidence_for_transaction(
        file_bytes=file_payload,
        transaction_id=101,
        date_obj=tx_date,
        amount=12000,
        corp_name="株式会社サンプル合同会社パートナーズ",
    )

    # Assert
    saved_path = Path(saved_path_str)
    assert saved_path.exists()
    assert saved_path.name == "20260415_12000_サンプルパートナーズ_101.pdf"
    assert saved_path.read_bytes() == file_payload


@pytest.mark.asyncio
async def test_local_file_service_save_evidence_for_transaction_preserves_extension(
    tmp_path: Path,
) -> None:
    """Verify save_evidence_for_transaction preserves specified image extension."""
    file_service = LocalFileService(base_dir=tmp_path)
    file_payload = b"dummy png receipt payload"
    tx_date = date(2026, 4, 15)

    saved_path_str = await file_service.save_evidence_for_transaction(
        file_bytes=file_payload,
        transaction_id=102,
        date_obj=tx_date,
        amount=5000,
        corp_name="テスト商店",
        extension=".png",
    )

    saved_path = Path(saved_path_str)
    assert saved_path.exists()
    assert saved_path.name == "20260415_5000_テスト商店_102.png"
    assert saved_path.read_bytes() == file_payload


@pytest.mark.asyncio
async def test_local_file_service_save_evidence_without_transaction_id_uses_content_hash(
    tmp_path: Path,
) -> None:
    """Verify save_evidence_for_transaction uses sha256 prefix when transaction_id is None per Rule 1."""
    file_service = LocalFileService(base_dir=tmp_path)
    file_payload = b"dummy electronic receipt for content hash"
    tx_date = date(2026, 4, 15)
    expected_hash = hashlib.sha256(file_payload).hexdigest()[:8]

    saved_path_str = await file_service.save_evidence_for_transaction(
        file_bytes=file_payload,
        transaction_id=None,
        date_obj=tx_date,
        amount=8000,
        corp_name="テスト商事",
    )

    saved_path = Path(saved_path_str)
    assert saved_path.exists()
    assert saved_path.name.startswith(f"20260415_8000_テスト商事_{expected_hash}_")
    assert saved_path.suffix == ".pdf"
    assert saved_path.read_bytes() == file_payload


def test_audit_pdf_multipage_bs_and_pl_pagination() -> None:
    """H-3: Verify multi-page B/S and P/L PDFs paginate cleanly without clipping or collision."""
    import fitz

    from app.domain_contracts import (
        AccountType,
        Corporation,
        FinancialReport,
        FinancialSection,
        FiscalYear,
        TrialBalanceRow,
    )
    from app.pdf_report_service import PDFService

    fy = FiscalYear(
        id=1,
        name="FY2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        status="OPEN",
        period_number=1,
    )
    asset_rows = [
        TrialBalanceRow(
            account_id=100 + i,
            account_code=f"1{i:03d}",
            account_name=f"流動資産科目_{i:02d}",
            account_type=AccountType.CURRENT_ASSET,
            debit_total=1000,
            credit_total=0,
            balance=1000,
            debit_balance=1000,
        )
        for i in range(60)
    ]
    liab_rows = [
        TrialBalanceRow(
            account_id=200 + i,
            account_code=f"2{i:03d}",
            account_name=f"流動負債科目_{i:02d}",
            account_type=AccountType.CURRENT_LIABILITY,
            debit_total=0,
            credit_total=500,
            balance=500,
            credit_balance=500,
        )
        for i in range(60)
    ]
    sga_rows = [
        TrialBalanceRow(
            account_id=600 + i,
            account_code=f"6{i:03d}",
            account_name=f"販管費科目_{i:02d}",
            account_type=AccountType.SGA,
            debit_total=100,
            credit_total=0,
            balance=100,
            debit_balance=100,
        )
        for i in range(60)
    ]
    rpt = FinancialReport(
        fiscal_year=fy,
        current_assets=FinancialSection(
            title="【流動資産】", rows=asset_rows, total=60000
        ),
        fixed_assets=FinancialSection(title="【固定資産】", rows=[], total=0),
        deferred_assets=FinancialSection(title="【繰延資産】", rows=[], total=0),
        current_liabilities=FinancialSection(
            title="【流動負債】", rows=liab_rows, total=30000
        ),
        fixed_liabilities=FinancialSection(title="【固定負債】", rows=[], total=0),
        equity=FinancialSection(
            title="【純資産の部】",
            rows=[
                TrialBalanceRow(
                    account_id=3110,
                    account_code="3110",
                    account_name="資本金",
                    account_type=AccountType.EQUITY,
                    credit_total=24000,
                    balance=24000,
                    credit_balance=24000,
                )
            ],
            total=24000,
        ),
        revenue=FinancialSection(
            title="【売上高】",
            rows=[
                TrialBalanceRow(
                    account_id=4110,
                    account_code="4110",
                    account_name="売上高",
                    account_type=AccountType.REVENUE,
                    credit_total=12000,
                    balance=12000,
                    credit_balance=12000,
                )
            ],
            total=12000,
        ),
        cost_of_sales=FinancialSection(title="【売上原価】", rows=[], total=0),
        sga=FinancialSection(
            title="【販売費及び一般管理費】", rows=sga_rows, total=6000
        ),
        non_op_income=FinancialSection(title="【営業外収益】", rows=[], total=0),
        non_op_expense=FinancialSection(title="【営業外費用】", rows=[], total=0),
        extra_income=FinancialSection(title="【特別利益】", rows=[], total=0),
        extra_loss=FinancialSection(title="【特別損失】", rows=[], total=0),
        taxes=FinancialSection(title="【法人税等】", rows=[], total=0),
        total_assets=60000,
        total_liabilities=30000,
        total_equity=30000,
        gross_profit=12000,
        operating_income=6000,
        ordinary_income=6000,
        income_before_tax=6000,
        net_income=6000,
    )

    pdf_bytes = PDFService.generate_annual_report(
        Corporation(name="テスト株式会社"), rpt, fy
    )
    assert pdf_bytes.startswith(b"%PDF")
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    # Cover + >=2 BS pages + >=2 PL pages + >=2 schedule pages + signature >= 8 pages
    assert len(doc) >= 7
    full_text = "\n".join(page.get_text() for page in doc)
    assert "流動資産科目_59" in full_text
    assert "流動負債科目_59" in full_text
    assert "販管費科目_59" in full_text
    assert "資産合計" in full_text
    assert "負債・純資産合計" in full_text


def test_ocr_retry_filter_invoice_normalization_and_rgba_png() -> None:
    """Verify retry filtering, strict NFKC/hyphen invoice handling, and RGBA PNG white compositing."""
    import io

    from google.genai.errors import APIError
    from PIL import Image

    from app.ai_ocr_service.client import _is_retryable_ocr_error
    from app.ai_ocr_service.matching import (
        calculate_match_score,
        optimize_receipt_image,
        validate_receipt_structure,
    )
    from app.domain_contracts import (
        ReceiptData,
        ReceiptRawExtractionSchema,
        VendorMasterRecord,
    )

    assert _is_retryable_ocr_error(ValueError("SAFETY")) is False
    assert _is_retryable_ocr_error(APIError(404, {"message": "NOT_FOUND"})) is False
    assert _is_retryable_ocr_error(APIError(429, {"message": "RATE_LIMIT"})) is True
    assert _is_retryable_ocr_error(TimeoutError("timed out")) is True

    class _InteractionsStatusError(Exception):
        __module__ = "google.genai._gaos.errors"

        def __init__(self, status_code: int, message: str) -> None:
            super().__init__(message)
            self.status_code = status_code

    assert _is_retryable_ocr_error(_InteractionsStatusError(429, "RATE_LIMIT")) is True
    assert _is_retryable_ocr_error(_InteractionsStatusError(404, "NOT_FOUND")) is False
    svc = GeminiOCRService()
    formatted_404 = svc._format_api_error_message(
        _InteractionsStatusError(404, "NOT_FOUND"),
        model_id="gemini-helium",
    )
    assert "gemini-helium" in formatted_404
    assert "404" in formatted_404

    # 14-digit invoice must fail validation instead of silently truncating to 13 digits
    bad_inv = validate_receipt_structure(
        ReceiptData(invoice_registration_number="T12345678901234")
    )
    assert bad_inv.needs_manual_review is True
    assert "インボイス番号の形式が不正" in (bad_inv.error_message or "")

    # Full-width hyphenated invoice & tel match ASCII master record
    vendor = VendorMasterRecord(
        vendor_id=1,
        name="テスト商店",
        invoice_number="T1234567890123",
        tel="0312345678",
    )
    score, breakdown = calculate_match_score(
        ReceiptRawExtractionSchema(
            invoice_number="Ｔ１－２３４５－６７８９－０１２３",
            tel="０３－１２３４－５６７８",
        ),
        vendor,
    )
    assert score == 100.0
    assert breakdown["invoice"] == 100.0

    # Transparent PNG composites onto white (not black)
    rgba = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    buf = io.BytesIO()
    rgba.save(buf, format="PNG")
    out_bytes, out_mime = optimize_receipt_image(buf.getvalue(), "image/png")
    assert out_mime == "image/jpeg"
    with Image.open(io.BytesIO(out_bytes)) as result_img:
        r, g, b = result_img.getpixel((5, 5))  # type: ignore[misc]
        assert r > 240 and g > 240 and b > 240


def test_pdf_font_fallback_and_long_bs_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify PDF generation falls back cleanly when TTFont registration fails and handles long B/S labels."""
    from app.core_foundation import settings
    from app.domain_contracts import (
        AccountType,
        Corporation,
        FinancialReport,
        FinancialSection,
        FiscalYear,
        TrialBalanceRow,
    )
    from app.pdf_report_service import PDFService

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("font broken")

    monkeypatch.setattr("app.pdf_report_service.TTFont", _boom)
    monkeypatch.setattr(settings, "FONT_NAME", "BrokenMissingFont")
    fy = FiscalYear(
        id=1,
        name="FY2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        status="OPEN",
        period_number=1,
    )
    long_asset = TrialBalanceRow(
        account_id=1,
        account_code="1130",
        account_name="普通預金（みずほ銀行本店営業部法人第一支店）",
        account_type=AccountType.CURRENT_ASSET,
        debit_total=12345678,
        credit_total=0,
        balance=12345678,
        debit_balance=12345678,
    )
    empty = FinancialSection(title="【空】", rows=[], total=0)
    rpt = FinancialReport(
        fiscal_year=fy,
        current_assets=FinancialSection(
            title="【流動資産】", rows=[long_asset], total=12345678
        ),
        fixed_assets=empty,
        deferred_assets=empty,
        current_liabilities=empty,
        fixed_liabilities=empty,
        equity=FinancialSection(title="【純資産】", rows=[], total=0),
        revenue=empty,
        cost_of_sales=empty,
        sga=empty,
        non_op_income=empty,
        non_op_expense=empty,
        extra_income=empty,
        extra_loss=empty,
        taxes=empty,
        total_assets=12345678,
        total_liabilities=0,
        total_equity=12345678,
        gross_profit=0,
        operating_income=0,
        ordinary_income=0,
        income_before_tax=0,
        net_income=12345678,
    )
    pdf_bytes = PDFService.generate_annual_report(
        Corporation(name="テスト株式会社"), rpt, fy
    )
    assert pdf_bytes.startswith(b"%PDF-")
