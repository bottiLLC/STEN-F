# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

"""Statutory Japanese financial statement PDF generation service using ReportLab."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import io
from typing import Literal

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from app.core_foundation import settings
from app.domain_contracts import (
    Corporation,
    FinancialReport,
    FinancialSection,
    FiscalYear,
)


@dataclass(frozen=True, slots=True)
class _PdfPageContext:
    """Immutable A4 page geometry and period metadata shared across PDF renderers."""

    canvas: canvas.Canvas
    width: float
    height: float
    margin_x: float
    period_title: str
    date_range: str
    font_name: str


def _register_reportlab_fonts() -> str:
    """Register Japanese font glyph metrics with ReportLab and return usable font name."""
    registered = set(pdfmetrics.getRegisteredFontNames())
    if settings.FONT_PATH and settings.FONT_PATH.exists():
        if settings.FONT_NAME in registered:
            return settings.FONT_NAME
        try:
            pdfmetrics.registerFont(TTFont(settings.FONT_NAME, str(settings.FONT_PATH)))
            return settings.FONT_NAME
        except Exception:
            pass

    fallback_name = "HeiseiMin-W3"
    if fallback_name not in registered:
        from reportlab.pdfbase import cidfonts

        pdfmetrics.registerFont(cidfonts.UnicodeCIDFont(fallback_name))
    return fallback_name


def _fit_label_to_width(
    text: str,
    font_name: str,
    font_size: float,
    max_width: float,
) -> tuple[str, float]:
    """Shrink font down to 8pt or ellipsize text so it never overlaps adjacent amounts."""
    if max_width <= 0:
        return "", font_size
    if pdfmetrics.stringWidth(text, font_name, font_size) <= max_width:
        return text, font_size
    min_size = 8.0
    if font_size > min_size:
        scaled = max(
            min_size,
            font_size
            * (max_width / max(pdfmetrics.stringWidth(text, font_name, font_size), 1)),
        )
        if pdfmetrics.stringWidth(text, font_name, scaled) <= max_width:
            return text, scaled
        font_size = min_size
    ellipsis = "…"
    trimmed = text
    while (
        trimmed
        and pdfmetrics.stringWidth(trimmed + ellipsis, font_name, font_size) > max_width
    ):
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis if trimmed else ellipsis), font_size


def _draw_pdf_header(
    ctx: _PdfPageContext,
    subtitle: str,
    *,
    include_date_range: bool = True,
) -> None:
    """Draw shared statutory header and divider line on an A4 PDF page."""
    c = ctx.canvas
    max_w = ctx.width - 2 * ctx.margin_x
    title_text, title_size = _fit_label_to_width(
        ctx.period_title, ctx.font_name, 16.0, max_w
    )
    c.setFont(ctx.font_name, title_size)
    c.drawCentredString(ctx.width / 2, ctx.height - 22 * mm, title_text)
    sub_text, sub_size = _fit_label_to_width(subtitle, ctx.font_name, 12.0, max_w)
    c.setFont(ctx.font_name, sub_size)
    c.drawCentredString(ctx.width / 2, ctx.height - 29 * mm, sub_text)
    if include_date_range and ctx.date_range:
        c.setFont(ctx.font_name, 9)
        c.drawRightString(
            ctx.width - ctx.margin_x, ctx.height - 34.5 * mm, ctx.date_range
        )
    c.setLineWidth(0.5)
    c.line(
        ctx.margin_x,
        ctx.height - 36.5 * mm,
        ctx.width - ctx.margin_x,
        ctx.height - 36.5 * mm,
    )


def _draw_cover_page(
    ctx: _PdfPageContext,
    corp: Corporation,
) -> None:
    """Render report cover page with period range and corporate signatory."""
    c = ctx.canvas
    max_w = ctx.width - 2 * ctx.margin_x
    title_text, title_size = _fit_label_to_width(
        ctx.period_title, ctx.font_name, 24.0, max_w
    )
    c.setFont(ctx.font_name, title_size)
    c.drawCentredString(ctx.width / 2, ctx.height - 90 * mm, title_text)
    c.setFont(ctx.font_name, 12)
    c.drawCentredString(ctx.width / 2, ctx.height - 105 * mm, ctx.date_range)
    corp_text, corp_size = _fit_label_to_width(corp.name, ctx.font_name, 16.0, max_w)
    c.setFont(ctx.font_name, corp_size)
    c.drawCentredString(ctx.width / 2, ctx.height - 150 * mm, corp_text)
    if corp.representative_title and corp.representative_name:
        rep_raw = f"{corp.representative_title}  {corp.representative_name}"
        rep_text, rep_size = _fit_label_to_width(rep_raw, ctx.font_name, 12.0, max_w)
        c.setFont(ctx.font_name, rep_size)
        c.drawCentredString(ctx.width / 2, ctx.height - 160 * mm, rep_text)
    c.showPage()


@dataclass(frozen=True, slots=True)
class _BsLine:
    """Structured row item for synchronized two-column Balance Sheet pagination."""

    kind: Literal["header", "item", "rule", "subtotal"]
    label: str = ""
    amount: int | None = None


def _append_bs_section_lines(
    lines: list[_BsLine],
    sec: FinancialSection,
    total_label: str,
    total_val: int,
) -> None:
    """Append section header, non-zero items, divider rule, and subtotal line."""
    lines.append(_BsLine(kind="header", label=sec.title))
    for r in sec.rows:
        if r.balance != 0:
            lines.append(_BsLine(kind="item", label=r.account_name, amount=r.balance))
    lines.append(_BsLine(kind="rule"))
    lines.append(_BsLine(kind="subtotal", label=total_label, amount=total_val))


def _draw_bs_column_line(
    c: canvas.Canvas,
    font_name: str,
    line: _BsLine,
    x_header: float,
    x_label: float,
    x_value: float,
    y: float,
) -> None:
    """Render a single structured Balance Sheet row at exact coordinates."""
    if line.kind == "header":
        c.setFont(font_name, 11)
        c.drawString(x_header, y, line.label)
    elif line.kind == "rule":
        c.line(x_label, y + 2 * mm, x_value, y + 2 * mm)
    else:
        formatted = ""
        if line.amount is not None:
            formatted = (
                f"△{abs(line.amount):,}"
                if line.label == "当期純損失" and line.amount < 0
                else f"{line.amount:,}"
            )
        val_w = pdfmetrics.stringWidth(formatted, font_name, 10) if formatted else 0.0
        max_label_w = (x_value - x_label) - val_w - (3 * mm if formatted else 0.0)
        display_label, label_size = _fit_label_to_width(
            line.label, font_name, 10.0, max_label_w
        )
        c.setFont(font_name, label_size)
        c.drawString(x_label, y, display_label)
        if formatted:
            c.setFont(font_name, 10)
            c.drawRightString(x_value, y, formatted)


def _draw_balance_sheet_page(
    ctx: _PdfPageContext,
    rpt: FinancialReport,
) -> None:
    """Render side-by-side Balance Sheet pages with synchronized column pagination."""
    c = ctx.canvas
    left_lines: list[_BsLine] = []
    _append_bs_section_lines(
        left_lines, rpt.current_assets, "流動資産合計", rpt.current_assets.total
    )
    _append_bs_section_lines(
        left_lines, rpt.fixed_assets, "固定資産合計", rpt.fixed_assets.total
    )
    if rpt.deferred_assets.total != 0 or any(
        r.balance != 0 for r in rpt.deferred_assets.rows
    ):
        _append_bs_section_lines(
            left_lines, rpt.deferred_assets, "繰延資産合計", rpt.deferred_assets.total
        )

    right_lines: list[_BsLine] = []
    _append_bs_section_lines(
        right_lines,
        rpt.current_liabilities,
        "流動負債合計",
        rpt.current_liabilities.total,
    )
    _append_bs_section_lines(
        right_lines, rpt.fixed_liabilities, "固定負債合計", rpt.fixed_liabilities.total
    )
    right_lines.append(_BsLine(kind="rule"))
    right_lines.append(
        _BsLine(kind="subtotal", label="負債合計", amount=rpt.total_liabilities)
    )
    right_lines.append(_BsLine(kind="header", label="【純資産の部】"))
    for r in rpt.equity.rows:
        if r.balance != 0:
            right_lines.append(
                _BsLine(kind="item", label=r.account_name, amount=r.balance)
            )
    income_label = "当期純利益" if rpt.net_income >= 0 else "当期純損失"
    right_lines.append(_BsLine(kind="item", label=income_label, amount=rpt.net_income))
    right_lines.append(_BsLine(kind="rule"))
    right_lines.append(
        _BsLine(kind="subtotal", label="純資産合計", amount=rpt.total_equity)
    )

    y_top = ctx.height - 44 * mm
    row_step = 5.5 * mm
    rows_per_page = max(1, int((y_top - 28 * mm) // row_step))
    total_rows = max(len(left_lines), len(right_lines), 1)
    page_count = (total_rows + rows_per_page - 1) // rows_per_page

    last_page_rows = 0
    for page_idx in range(page_count):
        subtitle = "貸借対照表 (Balance Sheet)" if page_idx == 0 else "貸借対照表 (続)"
        _draw_pdf_header(ctx, subtitle)
        start = page_idx * rows_per_page
        end = start + rows_per_page
        l_slice = left_lines[start:end]
        r_slice = right_lines[start:end]
        last_page_rows = max(len(l_slice), len(r_slice))

        for row_idx in range(last_page_rows):
            cy = y_top - (row_idx * row_step)
            if row_idx < len(l_slice):
                _draw_bs_column_line(
                    c, ctx.font_name, l_slice[row_idx], 22 * mm, 25 * mm, 101 * mm, cy
                )
            if row_idx < len(r_slice):
                _draw_bs_column_line(
                    c, ctx.font_name, r_slice[row_idx], 109 * mm, 112 * mm, 188 * mm, cy
                )
        if page_idx < page_count - 1:
            c.showPage()

    # Enforce bottom alignment (equal visual height) between Assets and Liabilities/Equity
    grand_total_y = y_top - (last_page_rows * row_step) - 8 * mm
    if grand_total_y < 20 * mm:
        c.showPage()
        _draw_pdf_header(ctx, "貸借対照表 (続)")
        grand_total_y = ctx.height - 50 * mm
    rule_y = grand_total_y + 6 * mm
    c.setFont(ctx.font_name, 11)
    c.line(25 * mm, rule_y, 101 * mm, rule_y)
    c.drawString(25 * mm, grand_total_y, "資産合計")
    c.drawRightString(101 * mm, grand_total_y, f"{rpt.total_assets:,}")
    c.line(112 * mm, rule_y, 188 * mm, rule_y)
    c.drawString(112 * mm, grand_total_y, "負債・純資産合計")
    c.drawRightString(
        188 * mm, grand_total_y, f"{rpt.total_liabilities + rpt.total_equity:,}"
    )
    c.showPage()


def _draw_profit_and_loss_pages(
    ctx: _PdfPageContext,
    rpt: FinancialReport,
) -> None:
    """Render vertical waterfall Profit and Loss pages with automatic page breaks."""
    c = ctx.canvas
    _draw_pdf_header(ctx, "損益計算書 (Profit & Loss)")
    y, xl, xv = ctx.height - 42 * mm, 30 * mm, 170 * mm

    def ensure_space(required_mm: float) -> None:
        nonlocal y
        if y - required_mm < 22 * mm:
            c.showPage()
            _draw_pdf_header(ctx, "損益計算書 (続)")
            y = ctx.height - 42 * mm

    def draw_pl_sec(sec: FinancialSection) -> None:
        nonlocal y
        active_rows = [r for r in sec.rows if r.balance != 0]
        ensure_space(12 * mm)

        c.setFont(ctx.font_name, 10.5)
        c.drawString(xl - 5 * mm, y, sec.title)
        y -= 5 * mm
        for r in active_rows:
            ensure_space(5.5 * mm)
            val_str = f"{r.balance:,}"
            val_w = pdfmetrics.stringWidth(val_str, ctx.font_name, 9.5)
            max_label_w = (xv - 10 * mm) - (xl + 5 * mm) - val_w - 3 * mm
            display_label, label_size = _fit_label_to_width(
                r.account_name, ctx.font_name, 9.5, max_label_w
            )
            c.setFont(ctx.font_name, label_size)
            c.drawString(xl + 5 * mm, y, display_label)
            c.setFont(ctx.font_name, 9.5)
            c.drawRightString(xv - 10 * mm, y, val_str)
            y -= 4.2 * mm
        ensure_space(7 * mm)
        c.setFont(ctx.font_name, 9.5)
        c.drawString(
            xl + 5 * mm, y, f"{sec.title.replace('【', '').replace('】', '')} 合計"
        )
        c.drawRightString(xv, y, f"{sec.total:,}")
        y -= 5.5 * mm

    def draw_pl_step(title: str, val: int) -> None:
        nonlocal y
        ensure_space(7.5 * mm)
        c.setFont(ctx.font_name, 10.5)
        c.drawString(xl, y, title)
        display_val = (
            f"{abs(val):,}" if val < 0 and title.endswith("損失") else f"{val:,}"
        )
        c.drawRightString(xv, y, display_val)
        y -= 6.5 * mm

    draw_pl_sec(rpt.revenue)
    draw_pl_sec(rpt.cost_of_sales)
    draw_pl_step(
        "売上総利益" if rpt.gross_profit >= 0 else "売上総損失",
        rpt.gross_profit,
    )
    draw_pl_sec(rpt.sga)
    draw_pl_step(
        "営業利益" if rpt.operating_income >= 0 else "営業損失",
        rpt.operating_income,
    )
    draw_pl_sec(rpt.non_op_income)
    draw_pl_sec(rpt.non_op_expense)
    draw_pl_step(
        "経常利益" if rpt.ordinary_income >= 0 else "経常損失",
        rpt.ordinary_income,
    )
    draw_pl_sec(rpt.extra_income)
    draw_pl_sec(rpt.extra_loss)
    draw_pl_step(
        "税引前当期純利益" if rpt.income_before_tax >= 0 else "税引前当期純損失",
        rpt.income_before_tax,
    )
    draw_pl_sec(rpt.taxes)
    draw_pl_step(
        "当期純利益" if rpt.net_income >= 0 else "当期純損失",
        rpt.net_income,
    )
    c.showPage()


def _draw_supporting_schedules_page(
    ctx: _PdfPageContext,
    rpt: FinancialReport,
) -> None:
    """Render supporting schedules for SG&A and Cost of Sales with pagination."""
    c = ctx.canvas
    _draw_pdf_header(ctx, "附属明細書", include_date_range=False)
    y = ctx.height - 42 * mm

    def ensure_space(required_mm: float) -> None:
        nonlocal y
        if y - required_mm < 22 * mm:
            c.showPage()
            _draw_pdf_header(ctx, "附属明細書 (続)", include_date_range=False)
            y = ctx.height - 42 * mm

    for sec in (rpt.sga, rpt.cost_of_sales):
        ensure_space(16 * mm)
        c.setFont(ctx.font_name, 11)
        c.drawString(
            30 * mm, y, f"{sec.title.replace('【', '').replace('】', '')} 明細"
        )
        y -= 6 * mm
        c.setFont(ctx.font_name, 10)
        active_rows = [r for r in sec.rows if r.balance != 0]
        if not active_rows:
            c.drawString(35 * mm, y, "(該当なし)")
            y -= 8 * mm
            continue
        for r in active_rows:
            ensure_space(6 * mm)
            val_str = f"{r.balance:,}"
            val_w = pdfmetrics.stringWidth(val_str, ctx.font_name, 10)
            max_label_w = (150 * mm) - (35 * mm) - val_w - 3 * mm
            display_label, label_size = _fit_label_to_width(
                r.account_name, ctx.font_name, 10.0, max_label_w
            )
            c.setFont(ctx.font_name, label_size)
            c.drawString(35 * mm, y, display_label)
            c.setFont(ctx.font_name, 10)
            c.drawRightString(150 * mm, y, val_str)
            y -= 5 * mm
        ensure_space(12 * mm)
        y -= 2 * mm
        c.line(35 * mm, y, 150 * mm, y)
        c.drawString(35 * mm, y - 6 * mm, "合計")
        c.drawRightString(150 * mm, y - 6 * mm, f"{sec.total:,}")
        y -= 18 * mm
    c.showPage()


def _draw_signature_page(
    ctx: _PdfPageContext,
    corp: Corporation,
    rep_date: date,
    aud_date: date,
    *,
    include_audit_section: bool = False,
) -> None:
    """Render corporate report attestation and optional audit signature page."""
    c = ctx.canvas
    y = ctx.height - 40 * mm
    c.line(ctx.margin_x, y, ctx.width - ctx.margin_x, y)
    c.setFont(ctx.font_name, 11)
    c.drawString(30 * mm, y - 10 * mm, "上記の通りご報告申し上げます。")
    c.drawString(30 * mm, y - 20 * mm, f"報告日：{rep_date.strftime('%Y年%m月%d日')}")
    max_sig_w = ctx.width - 30 * mm - ctx.margin_x
    corp_text, corp_size = _fit_label_to_width(
        corp.name, ctx.font_name, 12.0, max_sig_w
    )
    c.setFont(ctx.font_name, corp_size)
    c.drawString(30 * mm, y - 30 * mm, corp_text)
    if corp.representative_title and corp.representative_name:
        rep_raw = f"{corp.representative_title}  {corp.representative_name}"
        rep_text, rep_size = _fit_label_to_width(
            rep_raw, ctx.font_name, 12.0, max_sig_w
        )
        c.setFont(ctx.font_name, rep_size)
        c.drawString(30 * mm, y - 38 * mm, rep_text)
    if include_audit_section:
        c.setFont(ctx.font_name, 11)
        c.drawString(
            30 * mm, y - 63 * mm, "監査の結果、適法かつ正確なることを認めます。"
        )
        c.drawString(
            30 * mm, y - 73 * mm, f"監査日：{aud_date.strftime('%Y年%m月%d日')}"
        )


class PDFService:
    """Service rendering statutory Japanese financial statements using ReportLab."""

    @staticmethod
    def generate_annual_report(
        corp: Corporation,
        rpt: FinancialReport,
        fy: FiscalYear | None = None,
        report_date: date | None = None,
        audit_date: date | None = None,
        *,
        include_audit_section: bool = False,
    ) -> bytes:
        """Synthesize A4 PDF annual financial statements.

        Args:
            corp: Legal entity corporation metadata.
            rpt: Computed financial statement totals and sections.
            fy: Active fiscal period metadata.
            report_date: Report issuance date.
            audit_date: Statutory audit completion date.

        Returns:
            Raw PDF bytes stream.
        """
        target_fy: FiscalYear = fy if fy is not None else rpt.fiscal_year
        rep_date: date = report_date if report_date is not None else date.today()
        aud_date: date = audit_date if audit_date is not None else rep_date
        period_title = (
            f"第{target_fy.period_number}期 決算報告書"
            if target_fy.period_number is not None
            else f"{target_fy.name} 決算報告書"
        )
        drange = f"自 {target_fy.start_date.strftime('%Y年%m月%d日')}  至 {target_fy.end_date.strftime('%Y年%m月%d日')}"

        font_name = _register_reportlab_fonts()
        buffer = io.BytesIO()
        c = canvas.Canvas(buffer, pagesize=A4)
        w, h = A4
        mx = 20 * mm

        ctx = _PdfPageContext(
            canvas=c,
            width=w,
            height=h,
            margin_x=mx,
            period_title=period_title,
            date_range=drange,
            font_name=font_name,
        )

        _draw_cover_page(ctx, corp)
        _draw_balance_sheet_page(ctx, rpt)
        _draw_profit_and_loss_pages(ctx, rpt)
        _draw_supporting_schedules_page(ctx, rpt)
        _draw_signature_page(
            ctx,
            corp,
            rep_date,
            aud_date,
            include_audit_section=include_audit_section,
        )

        c.save()
        buffer.seek(0)
        return buffer.getvalue()
