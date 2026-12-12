# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

"""Statutory Japanese financial statement PDF generation service using ReportLab."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import io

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
    period_number: int
    date_range: str


def _register_reportlab_fonts() -> None:
    """Register Japanese font glyph metrics with ReportLab."""
    if settings.FONT_PATH and settings.FONT_PATH.exists():
        try:
            pdfmetrics.registerFont(TTFont(settings.FONT_NAME, str(settings.FONT_PATH)))
        except Exception:
            pass
    elif settings.FONT_NAME == "HeiseiMin-W3":
        try:
            from reportlab.pdfbase import cidfonts

            pdfmetrics.registerFont(cidfonts.UnicodeCIDFont("HeiseiMin-W3"))
        except Exception:
            pass


def _draw_pdf_header(
    ctx: _PdfPageContext,
    subtitle: str,
    *,
    include_date_range: bool = True,
) -> None:
    """Draw shared statutory header and divider line on an A4 PDF page."""
    c = ctx.canvas
    c.setFont(settings.FONT_NAME, 16)
    c.drawCentredString(
        ctx.width / 2, ctx.height - 25 * mm, f"第{ctx.period_number}期 決算報告書"
    )
    c.setFont(settings.FONT_NAME, 12)
    c.drawCentredString(ctx.width / 2, ctx.height - 32 * mm, subtitle)
    if include_date_range and ctx.date_range:
        c.setFont(settings.FONT_NAME, 9)
        c.drawRightString(
            ctx.width - ctx.margin_x, ctx.height - 33 * mm, ctx.date_range
        )
    c.setLineWidth(0.5)
    c.line(
        ctx.margin_x,
        ctx.height - 35 * mm,
        ctx.width - ctx.margin_x,
        ctx.height - 35 * mm,
    )


def _draw_cover_page(
    ctx: _PdfPageContext,
    corp: Corporation,
) -> None:
    """Render report cover page with period range and corporate signatory."""
    c = ctx.canvas
    c.setFont(settings.FONT_NAME, 24)
    c.drawCentredString(
        ctx.width / 2, ctx.height - 90 * mm, f"第{ctx.period_number}期 決算報告書"
    )
    c.setFont(settings.FONT_NAME, 12)
    c.drawCentredString(ctx.width / 2, ctx.height - 105 * mm, ctx.date_range)
    c.setFont(settings.FONT_NAME, 16)
    c.drawCentredString(ctx.width / 2, ctx.height - 150 * mm, corp.name)
    if corp.representative_title and corp.representative_name:
        c.setFont(settings.FONT_NAME, 12)
        c.drawCentredString(
            ctx.width / 2,
            ctx.height - 160 * mm,
            f"{corp.representative_title}  {corp.representative_name}",
        )
    c.showPage()


def _draw_bs_section(
    ctx: _PdfPageContext,
    sec: FinancialSection,
    lbl: str,
    val: int,
    cy: float,
) -> float:
    """Draw one Balance Sheet section block with overflow pagination and return updated Y cursor."""
    c = ctx.canvas
    c.setFont(settings.FONT_NAME, 11)
    is_asset = "負債" not in sec.title and "純資産" not in sec.title
    xt, xl, xv = (
        (30 * mm, 35 * mm, 100 * mm) if is_asset else (110 * mm, 115 * mm, 180 * mm)
    )
    if cy < 32 * mm:
        c.showPage()
        _draw_pdf_header(ctx, "貸借対照表 (続)")
        cy = ctx.height - 42 * mm
        c.setFont(settings.FONT_NAME, 11)
    c.drawString(xt, cy, sec.title)
    cy -= 8 * mm
    c.setFont(settings.FONT_NAME, 10)
    for r in sec.rows:
        if r.balance != 0:
            if cy < 22 * mm:
                c.showPage()
                _draw_pdf_header(ctx, "貸借対照表 (続)")
                cy = ctx.height - 42 * mm
                c.setFont(settings.FONT_NAME, 10)
            c.drawString(xl, cy, r.account_name)
            c.drawRightString(xv, cy, f"{r.balance:,}")
            cy -= 5 * mm
    if cy < 22 * mm:
        c.showPage()
        _draw_pdf_header(ctx, "貸借対照表 (続)")
        cy = ctx.height - 42 * mm
        c.setFont(settings.FONT_NAME, 10)
    cy -= 2 * mm
    c.line(xl, cy, xv, cy)
    cy -= 8 * mm
    c.drawString(xl, cy, lbl)
    c.drawRightString(xv, cy, f"{val:,}")
    return float(cy - 10 * mm)


def _draw_balance_sheet_page(
    ctx: _PdfPageContext,
    rpt: FinancialReport,
) -> None:
    """Render side-by-side Balance Sheet page with aligned liability-equity total."""
    c = ctx.canvas
    _draw_pdf_header(ctx, "貸借対照表 (Balance Sheet)")
    y = ctx.height - 40 * mm

    yl = _draw_bs_section(
        ctx, rpt.current_assets, "流動資産合計", rpt.current_assets.total, y - 6 * mm
    )
    yl = _draw_bs_section(
        ctx, rpt.fixed_assets, "固定資産合計", rpt.fixed_assets.total, yl
    )
    if rpt.deferred_assets.total != 0 or any(
        r.balance != 0 for r in rpt.deferred_assets.rows
    ):
        yl = _draw_bs_section(
            ctx, rpt.deferred_assets, "繰延資産合計", rpt.deferred_assets.total, yl
        )

    yr = _draw_bs_section(
        ctx,
        rpt.current_liabilities,
        "流動負債合計",
        rpt.current_liabilities.total,
        y - 6 * mm,
    )
    yr = _draw_bs_section(
        ctx, rpt.fixed_liabilities, "固定負債合計", rpt.fixed_liabilities.total, yr
    )
    c.line(115 * mm, yr + 2, 180 * mm, yr + 2)
    c.drawString(115 * mm, yr - 6 * mm, "負債合計")
    c.drawRightString(180 * mm, yr - 6 * mm, f"{rpt.total_liabilities:,}")
    yr -= 18 * mm

    if yr < 35 * mm:
        c.showPage()
        _draw_pdf_header(ctx, "貸借対照表 (続)")
        yr = ctx.height - 42 * mm

    c.setFont(settings.FONT_NAME, 11)
    c.drawString(110 * mm, yr, "【純資産の部】")
    yr -= 6 * mm
    c.setFont(settings.FONT_NAME, 10)
    for r in rpt.equity.rows:
        if r.balance != 0:
            if yr < 22 * mm:
                c.showPage()
                _draw_pdf_header(ctx, "貸借対照表 (続)")
                yr = ctx.height - 42 * mm
                c.setFont(settings.FONT_NAME, 10)
            c.drawString(115 * mm, yr, r.account_name)
            c.drawRightString(180 * mm, yr, f"{r.balance:,}")
            yr -= 5 * mm
    income_label = "当期純利益" if rpt.net_income >= 0 else "当期純損失"
    c.drawString(115 * mm, yr, income_label)
    c.drawRightString(180 * mm, yr, f"{rpt.net_income:,}")
    yr -= 7 * mm
    c.line(115 * mm, yr, 180 * mm, yr)
    c.drawString(115 * mm, yr - 8 * mm, "純資産合計")
    c.drawRightString(180 * mm, yr - 8 * mm, f"{rpt.total_equity:,}")

    # Enforce bottom alignment (equal visual height) between Assets and Liabilities/Equity
    grand_total_y = min(yl - 6 * mm, yr - 26 * mm)
    if grand_total_y < 20 * mm:
        c.showPage()
        _draw_pdf_header(ctx, "貸借対照表 (続)")
        grand_total_y = ctx.height - 50 * mm
    rule_y = grand_total_y + 6 * mm
    c.setFont(settings.FONT_NAME, 11)
    c.line(35 * mm, rule_y, 100 * mm, rule_y)
    c.drawString(35 * mm, grand_total_y, "資産合計")
    c.drawRightString(100 * mm, grand_total_y, f"{rpt.total_assets:,}")
    c.line(115 * mm, rule_y, 180 * mm, rule_y)
    c.drawString(115 * mm, grand_total_y, "負債・純資産合計")
    c.drawRightString(
        180 * mm, grand_total_y, f"{rpt.total_liabilities + rpt.total_equity:,}"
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
        sec_height = 5 * mm + (len(active_rows) * 4.2 * mm) + 5.5 * mm
        ensure_space(sec_height)

        c.setFont(settings.FONT_NAME, 10.5)
        c.drawString(xl - 5 * mm, y, sec.title)
        y -= 5 * mm
        c.setFont(settings.FONT_NAME, 9.5)
        for r in active_rows:
            c.drawString(xl + 5 * mm, y, r.account_name)
            c.drawRightString(xv - 10 * mm, y, f"{r.balance:,}")
            y -= 4.2 * mm
        c.drawString(
            xl + 5 * mm, y, f"{sec.title.replace('【', '').replace('】', '')} 合計"
        )
        c.drawRightString(xv, y, f"{sec.total:,}")
        y -= 5.5 * mm

    def draw_pl_step(title: str, val: int) -> None:
        nonlocal y
        ensure_space(7.5 * mm)
        c.setFont(settings.FONT_NAME, 10.5)
        c.drawString(xl, y, title)
        c.drawRightString(xv, y, f"{val:,}")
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
        c.setFont(settings.FONT_NAME, 11)
        c.drawString(
            30 * mm, y, f"{sec.title.replace('【', '').replace('】', '')} 明細"
        )
        y -= 6 * mm
        c.setFont(settings.FONT_NAME, 10)
        active_rows = [r for r in sec.rows if r.balance != 0]
        if not active_rows:
            c.drawString(35 * mm, y, "(該当なし)")
            y -= 8 * mm
            continue
        for r in active_rows:
            ensure_space(6 * mm)
            c.setFont(settings.FONT_NAME, 10)
            c.drawString(35 * mm, y, r.account_name)
            c.drawRightString(150 * mm, y, f"{r.balance:,}")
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
) -> None:
    """Render corporate report attestation and audit signature page."""
    c = ctx.canvas
    y = ctx.height - 40 * mm
    c.line(ctx.margin_x, y, ctx.width - ctx.margin_x, y)
    c.setFont(settings.FONT_NAME, 11)
    c.drawString(30 * mm, y - 10 * mm, "上記の通りご報告申し上げます。")
    c.drawString(30 * mm, y - 20 * mm, f"報告日：{rep_date.strftime('%Y年%m月%d日')}")
    c.setFont(settings.FONT_NAME, 12)
    c.drawString(30 * mm, y - 30 * mm, corp.name)
    if corp.representative_title and corp.representative_name:
        c.drawString(
            30 * mm,
            y - 38 * mm,
            f"{corp.representative_title}  {corp.representative_name}",
        )
    c.setFont(settings.FONT_NAME, 11)
    c.drawString(30 * mm, y - 63 * mm, "監査の結果、適法かつ正確なることを認めます。")
    c.drawString(30 * mm, y - 73 * mm, f"監査日：{aud_date.strftime('%Y年%m月%d日')}")


class PDFService:
    """Service rendering statutory Japanese financial statements using ReportLab."""

    @staticmethod
    def generate_annual_report(
        corp: Corporation,
        rpt: FinancialReport,
        fy: FiscalYear | None = None,
        report_date: date | None = None,
        audit_date: date | None = None,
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
        period_number = target_fy.period_number or 1
        drange = f"自 {target_fy.start_date.strftime('%Y年%m月%d日')}  至 {target_fy.end_date.strftime('%Y年%m月%d日')}"

        _register_reportlab_fonts()
        buffer = io.BytesIO()
        c = canvas.Canvas(buffer, pagesize=A4)
        w, h = A4
        mx = 20 * mm

        ctx = _PdfPageContext(
            canvas=c,
            width=w,
            height=h,
            margin_x=mx,
            period_number=period_number,
            date_range=drange,
        )

        _draw_cover_page(ctx, corp)
        _draw_balance_sheet_page(ctx, rpt)
        _draw_profit_and_loss_pages(ctx, rpt)
        _draw_supporting_schedules_page(ctx, rpt)
        _draw_signature_page(ctx, corp, rep_date, aud_date)

        c.save()
        buffer.seek(0)
        return buffer.getvalue()
