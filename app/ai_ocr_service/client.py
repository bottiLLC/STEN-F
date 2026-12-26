# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import json
from typing import Final

import fitz
from google import genai
from google.genai.errors import APIError
import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from app.ai_ocr_service.matching import (
    clean_json_codeblock,
    map_extraction_to_receipt_data,
    match_counterparty_master,
    normalize_receipt_file_format,
    optimize_receipt_image,
    validate_receipt_structure,
)
from app.core_foundation import log, redact_secrets, settings
from app.domain_contracts import (
    ReceiptData,
    ReceiptRawExtractionSchema,
    VendorMasterRecord,
)

MatcherFunc = Callable[[int | None, str], bool]
FormatterFunc = Callable[[str, str], str]

_RETRYABLE_STATUS_CODES: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})
_RETRYABLE_ERROR_KEYWORDS: Final[tuple[str, ...]] = (
    "RESOURCE_EXHAUSTED",
    "RATE_LIMIT",
    "QUOTA_EXCEEDED",
    "TOO_MANY_REQUESTS",
    "DEADLINE_EXCEEDED",
    "SERVICE_UNAVAILABLE",
    "UNAVAILABLE",
    "INTERNAL",
)


def _extract_api_error_code(exc: BaseException) -> int | None:
    """Extract HTTP status code from legacy or Interactions Gemini SDK errors."""
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code
    return None


def _is_gemini_api_error(exc: BaseException) -> bool:
    """Return True for legacy APIError or Interactions SDK HTTP API errors."""
    if isinstance(exc, APIError):
        return True
    return type(exc).__module__.startswith("google.genai") and (
        _extract_api_error_code(exc) is not None
    )


def _is_retryable_ocr_error(exc: BaseException) -> bool:
    """Return True only for transient network, timeout, rate-limit, or 5xx Gemini errors."""
    if isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            OSError,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ),
    ):
        return True
    if _is_gemini_api_error(exc):
        code = _extract_api_error_code(exc)
        if code in _RETRYABLE_STATUS_CODES:
            return True
        if code in (400, 401, 403, 404, 416, 499):
            return False
        raw_msg = (getattr(exc, "message", None) or str(exc)).upper()
        return any(k in raw_msg for k in _RETRYABLE_ERROR_KEYWORDS)
    return False


_API_ERROR_RULES: Final[tuple[tuple[MatcherFunc, FormatterFunc], ...]] = (
    (
        lambda c, m: (
            any(
                k in m
                for k in (
                    "API_KEY_INVALID",
                    "API KEY NOT VALID",
                    "AUTHENTICATION",
                    "UNAUTHENTICATED",
                )
            )
            or c == 401
            or (c == 400 and "API KEY" in m)
        ),
        lambda msg, _mid: (
            f"**Gemini API キーが無効または未設定です**\n\nGoogle AI Studio で取得した有効な API キーが登録されているかご確認ください。\n「マスタ・システム管理」画面の「AI・システム設定」タブ、または `.env` ファイルから再設定できます。\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: "PERMISSION_DENIED" in m or c == 403,
        lambda msg, _mid: (
            f"**Gemini API へのアクセス権限が拒否されました (403 Forbidden)**\n\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: any(k in m for k in ("NOT_FOUND", "MODEL_NOT_FOUND")) or c == 404,
        lambda msg, mid: (
            f"**指定されたAIモデル（`{mid}`）が見つかりません (404 Not Found)**\n\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: (
            any(
                k in m
                for k in (
                    "RESOURCE_EXHAUSTED",
                    "RATE_LIMIT",
                    "QUOTA_EXCEEDED",
                    "TOO_MANY_REQUESTS",
                )
            )
            or c == 429
        ),
        lambda msg, _mid: (
            f"**Gemini API の利用上限（クォータ／レート制限）に達しました (429 Too Many Requests)**\n\nしばらく時間をおいてから再試行してください。\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: "FAILED_PRECONDITION" in m,
        lambda msg, _mid: (
            f"**API リクエストの前提条件が満たされていません (400 Failed Precondition)**\n\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: "OUT_OF_RANGE" in m or c == 416,
        lambda msg, _mid: (
            f"**リクエストパラメータが許容範囲外です (416 Out of Range)**\n\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: "SAFETY" in m or "IMAGE_SAFETY" in m,
        lambda msg, _mid: (
            f"**コンテンツ安全フィルターによりリクエストがブロックされました (Safety Blocked)**\n\n画像内容をご確認の上、鮮明な別の画像でお試しください。\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: "RECITATION" in m or "IMAGE_RECITATION" in m,
        lambda msg, _mid: (
            f"**著作権・引用制限（Recitation）によりリクエストがブロックされました**\n\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: (
            any(k in m for k in ("INVALID_REQUEST", "PARAMETER_UNKNOWN"))
            or (c == 400 and "INVALID_ARGUMENT" in m)
        ),
        lambda msg, _mid: (
            f"**API リクエストの形式またはパラメータが不正です (400 Bad Request)**\n\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: "DEADLINE_EXCEEDED" in m or c == 504,
        lambda msg, _mid: (
            f"**Gemini API 通信がタイムアウトしました (504 Gateway Timeout)**\n\nネットワーク接続をご確認の上、再試行してください。\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: (
            c in (500, 502, 503)
            or any(
                k in m
                for k in (
                    "INTERNAL",
                    "SERVICE_UNAVAILABLE",
                    "UNAVAILABLE",
                )
            )
        ),
        lambda msg, _mid: (
            f"**Google Gemini サーバー側で一時的な障害が発生しています (500/503 Service Unavailable)**\n\n時間をおいて再試行してください。\n(詳細エラー: `{msg}`)"
        ),
    ),
    (
        lambda c, m: "CANCELLED" in m or c == 499,
        lambda msg, _mid: (
            f"**リクエストがクライアント側で中断されました (499 Cancelled)**\n\n(詳細エラー: `{msg}`)"
        ),
    ),
)


_OCR_SYSTEM_INSTRUCTION: Final[str] = (
    "You are an expert OCR assistant. Extract text accurately from the receipt or invoice image into the structured JSON schema.\n"
    "Do not make any accounting inferences, assumptions, or translations.\n\n"
    "Extract the following fields:\n"
    "1. date: Transaction date formatted as YYYY-MM-DD. If illegible or missing, return null.\n"
    "2. total_amount: Total paid amount including tax as an integer. If illegible, return null.\n"
    "3. invoice_number: Japanese invoice registration number (T+13 digits or partial digits exactly as visible). Return raw string without alteration. If absent, null.\n"
    "4. raw_company_name: Store, merchant, or company name exactly as visible on the receipt. If illegible, return null.\n"
    "5. tel: Telephone number as printed on the receipt (with or without hyphens). If illegible, return null."
)


def _prepare_ocr_payload_with_pages(
    file_bytes: bytes, file_type: str
) -> tuple[bytes, str, int]:
    """Rasterize PDF first page if needed and return optimized payload plus PDF page count."""
    fmt = normalize_receipt_file_format(file_type)
    page_count = 1
    if fmt == "pdf":
        try:
            with fitz.open(stream=file_bytes, filetype="pdf") as doc:
                page_count = len(doc)
                if page_count == 0:
                    raise ValueError("PDFファイルが空（0ページ）です。")
                pix = doc.load_page(0).get_pixmap(dpi=200, alpha=False)
                raw_bytes, mime_type = pix.tobytes("png"), "image/png"
        except Exception as e:
            raise ValueError(
                f"PDFファイルの読み込み・レンダリングに失敗しました: {e!s}"
            ) from e
    else:
        raw_bytes = file_bytes
        mime_type = "image/jpeg" if fmt in ("jpg", "jpeg") else f"image/{fmt}"
    opt_bytes, opt_mime = optimize_receipt_image(raw_bytes, mime_type)
    return opt_bytes, opt_mime, page_count


def _prepare_ocr_payload(file_bytes: bytes, file_type: str) -> tuple[bytes, str]:
    """Rasterize PDF first page if needed and optimize image payload for OCR."""
    opt_bytes, opt_mime, _page_count = _prepare_ocr_payload_with_pages(
        file_bytes, file_type
    )
    return opt_bytes, opt_mime


async def _load_vendor_master_records() -> list[VendorMasterRecord]:
    """Load counterparty and account master data mapped for composite matching."""
    from app.application_services import container

    async with container.master_service_scope() as master_service:
        cps = await master_service.get_counterparties()
        return [
            VendorMasterRecord(
                vendor_id=cp.id or 0,
                name=cp.name,
                trade_name=cp.trade_name,
                invoice_number=cp.invoice_number,
                tel=cp.tel,
                debit_account=(
                    str(cp.debit_account_id)
                    if cp.debit_account_id is not None
                    else None
                ),
                credit_account=(
                    str(cp.credit_account_id)
                    if cp.credit_account_id is not None
                    else None
                ),
                description_template=cp.description_template,
                tax_rate=cp.tax_rate,
            )
            for cp in cps
        ]


class GeminiOCRService:
    """Multimodal OCR extraction engine utilizing Google Gemini models."""

    def __init__(self) -> None:
        """Bind structured logger."""
        self.log = log.bind(service="GeminiOCRService")

    async def extract_receipt_data(
        self,
        file_bytes: bytes,
        file_type: str,
        model_id: str = "gemini-3.5-flash-lite",
    ) -> ReceiptData:
        """Extract structured receipt metadata and execute Python composite master matching.

        Args:
            file_bytes: Raw binary file payload.
            file_type: File extension or format type.
            model_id: Gemini model identifier (e.g. gemini-3.5-flash-lite or gemini-helium).

        Returns:
            Extracted, matched, and validated ReceiptData domain model.

        Raises:
            ValueError: If API key missing, file invalid, or parsing fails.
        """
        from app.application_services import container

        async with container.master_service_scope() as ms:
            settings_obj = await ms.get_system_settings()
            api_key = (settings_obj.ai_api_key or "").strip() or (
                settings.GEMINI_API_KEY or ""
            ).strip()

        if not api_key:
            raise ValueError(
                "AI連携用のAPIキー（Gemini）が設定されていません。\n"
                "「マスタ・システム管理」画面の「AI・システム設定」タブ、または .env ファイルに GEMINI_API_KEY を登録してください。"
            )
        if not file_bytes:
            raise ValueError("アップロードされたファイルが空です。")

        opt_bytes, opt_mime, page_count = _prepare_ocr_payload_with_pages(
            file_bytes, file_type
        )
        try:
            with genai.Client(
                api_key=api_key,
                http_options={"timeout": 60_000},
            ) as client:
                resp = await self._call_gemini_api(
                    client,
                    _OCR_SYSTEM_INSTRUCTION,
                    opt_bytes,
                    opt_mime,
                    model_id=model_id,
                )
            if not resp:
                raise ValueError("Gemini APIから応答が得られませんでした。")
            try:
                data = json.loads(clean_json_codeblock(resp))
            except json.JSONDecodeError as e:
                raise ValueError(f"AI解析結果のJSONパースに失敗しました: {e!s}") from e

            raw_extracted = ReceiptRawExtractionSchema.model_validate(data)
            master_records = await _load_vendor_master_records()
            match_result = match_counterparty_master(raw_extracted, master_records)
            receipt = map_extraction_to_receipt_data(raw_extracted, match_result)
            receipt.pdf_page_count = page_count
            return validate_receipt_structure(receipt)

        except ValueError:
            raise
        except Exception as e:
            safe_err = redact_secrets(str(e), extra_secrets=(api_key,))
            if _is_gemini_api_error(e):
                self.log.error(
                    "gemini_api_error",
                    error=safe_err,
                    code=_extract_api_error_code(e),
                )
                raise ValueError(
                    self._format_api_error_message(
                        e, model_id=model_id, extra_secrets=(api_key,)
                    )
                ) from e
            self.log.exception("ocr_unexpected_failure", error=safe_err)
            raise ValueError(
                f"AI証憑解析処理中に予期せぬエラーが発生しました: {safe_err}"
            ) from e

    @retry(
        retry=retry_if_exception(_is_retryable_ocr_error),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _call_gemini_api(
        self,
        client: genai.Client,
        sys_instruct: str,
        image_bytes: bytes,
        mime_type: str,
        model_id: str = "gemini-3.5-flash-lite",
    ) -> str:
        """Call Gemini Interactions API under retry clamping."""
        encoded_image = base64.b64encode(image_bytes).decode("ascii")
        interaction = await asyncio.to_thread(
            lambda: client.interactions.create(
                model=model_id,
                system_instruction=sys_instruct,
                input=[
                    {
                        "type": "image",
                        "mime_type": mime_type,
                        "data": encoded_image,
                    },
                    {
                        "type": "text",
                        "text": "Extract the structured receipt fields from this image.",
                    },
                ],
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": ReceiptRawExtractionSchema.model_json_schema(),
                },
                store=False,
            )
        )
        result = getattr(interaction, "output_text", None) or ""
        if not result:
            status = str(getattr(interaction, "status", "") or "").upper()
            errors = getattr(interaction, "errors", None)
            error = getattr(interaction, "error", None)
            detail = (
                ", ".join(str(err) for err in errors)
                if errors
                else (str(error) if error else "")
            )
            reason_upper = f"{status} {detail}".upper()
            if "SAFETY" in reason_upper:
                raise ValueError(
                    "**コンテンツ安全フィルターにより生成がブロックされました**\n\n画像内容をご確認の上、鮮明な別の画像でお試しください。"
                )
            if "RECITATION" in reason_upper:
                raise ValueError(
                    "**著作権・引用制限（Recitation）により生成がブロックされました**"
                )
            if detail or (status and status != "COMPLETED"):
                raise ValueError(
                    f"**AIモデルの出力が中断されました (理由: {detail or status})**"
                )
            raise ValueError("Gemini APIから空の応答が返されました。")
        return str(result)

    def _format_api_error_message(
        self,
        e: BaseException,
        model_id: str | None = None,
        *,
        extra_secrets: tuple[str, ...] = (),
    ) -> str:
        """Transform low-level Gemini API exception into user-friendly error string."""
        code = _extract_api_error_code(e)
        raw_msg = redact_secrets(
            getattr(e, "message", None) or str(e),
            extra_secrets=extra_secrets,
        )
        msg_u = raw_msg.upper()
        resolved_model = model_id or settings.GEMINI_DEFAULT_MODEL
        for matcher, formatter in _API_ERROR_RULES:
            if matcher(code, msg_u):
                return formatter(raw_msg, resolved_model)
        return f"**Gemini API エラー (Code: {code or '不明'})**\n\n{raw_msg}"

    _validate_receipt = staticmethod(validate_receipt_structure)
