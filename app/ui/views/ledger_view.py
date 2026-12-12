# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3 of the License.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

from __future__ import annotations

from datetime import date
import pandas as pd
import streamlit as st

from app.core_foundation import DI, call_ledger, call_master, run_async
from app.domain_contracts import (
    Corporation,
    FiscalYear,
    account_code_sort_key,
)
from app.external_services import PDFService
from app.ui.financial_statements import (
    render_balance_sheet,
    render_profit_and_loss,
)


def _build_annual_report_pdf(
    fy: FiscalYear,
    report_date: date | None = None,
    audit_date: date | None = None,
    *,
    include_audit_section: bool = False,
) -> bytes:
    """Fetch corporate metadata and compile annual financial statement PDF bytes."""

    async def _generate() -> bytes:
        async with DI.get_master_service() as ms, DI.get_ledger_service() as ls:
            corp = await ms.get_corporation() or Corporation()
            report = await ls.generate_financial_report(fy.id or 0)
            return PDFService.generate_annual_report(
                corp,
                report,
                fy,
                report_date or fy.end_date,
                audit_date or report_date or fy.end_date,
                include_audit_section=include_audit_section,
            )

    return run_async(_generate())


def _render_parallel_open_warning(has_unclosed_prior_fy: bool) -> None:
    """Warn when an earlier OPEN fiscal year has not yet rolled over into the selected period."""
    if has_unclosed_prior_fy:
        st.warning(
            "前期が未締め（OPEN）のため、当期の期首残高（前期繰越）はまだ反映されていません。"
        )


@st.fragment
def render_trial_balance_section(
    selected_fy: FiscalYear, *, has_unclosed_prior_fy: bool = False
) -> None:
    """Render trial balance table and debit/credit balance verification metrics.

    Args:
        selected_fy: Target FiscalYear domain model instance.
        has_unclosed_prior_fy: Whether an earlier OPEN fiscal year remains unclosed.
    """
    st.subheader(f"合計残高試算表 (対象: {selected_fy.name})")
    _render_parallel_open_warning(has_unclosed_prior_fy)
    tb_rows = call_ledger(lambda s: s.get_trial_balance(selected_fy.id or 0))
    if not tb_rows:
        st.info("集計対象の仕訳データがありません。")
        return

    tot_db = sum(r.debit_balance for r in tb_rows)
    tot_cb = sum(r.credit_balance for r in tb_rows)
    tot_dt = sum(r.debit_total for r in tb_rows)
    tot_ct = sum(r.credit_total for r in tb_rows)

    tb_display_rows = [
        {
            "コード": r.account_code,
            "勘定科目名": r.account_name,
            "借方残高": r.debit_balance if r.debit_balance > 0 else None,
            "借方合計": r.debit_total if r.debit_total > 0 else None,
            "貸方合計": r.credit_total if r.credit_total > 0 else None,
            "貸方残高": r.credit_balance if r.credit_balance > 0 else None,
        }
        for r in tb_rows
    ]
    tb_display_rows.append(
        {
            "コード": "",
            "勘定科目名": "合計",
            "借方残高": tot_db,
            "借方合計": tot_dt,
            "貸方合計": tot_ct,
            "貸方残高": tot_cb,
        }
    )
    df_tb = pd.DataFrame(tb_display_rows)
    tb_col_cfg = {
        "借方残高": st.column_config.NumberColumn("借方残高", format="¥%d"),
        "借方合計": st.column_config.NumberColumn("借方合計", format="¥%d"),
        "貸方合計": st.column_config.NumberColumn("貸方合計", format="¥%d"),
        "貸方残高": st.column_config.NumberColumn("貸方残高", format="¥%d"),
    }
    st.dataframe(df_tb, column_config=tb_col_cfg, width="stretch", hide_index=True)

    with st.grid(3):
        st.metric("借方残高合計", f"¥{tot_db:,}", border=True)
        st.metric("貸方残高合計", f"¥{tot_cb:,}", border=True)
        if tot_db == tot_cb and tot_dt == tot_ct:
            st.metric("貸借検証", "一致 (OK)", border=True)
        else:
            st.error(
                f"貸借不一致 (残高差: ¥{abs(tot_db - tot_cb):,} / 合計差: ¥{abs(tot_dt - tot_ct):,})"
            )


@st.fragment
def render_general_ledger_section(
    selected_fy: FiscalYear, *, has_unclosed_prior_fy: bool = False
) -> None:
    """Render account-specific general ledger journal history.

    Args:
        selected_fy: Target FiscalYear domain model instance.
        has_unclosed_prior_fy: Whether an earlier OPEN fiscal year remains unclosed.
    """
    st.subheader(f"総勘定元帳 (対象: {selected_fy.name})")
    _render_parallel_open_warning(has_unclosed_prior_fy)
    accounts = sorted(
        call_master(lambda s: s.get_accounts()),
        key=lambda a: account_code_sort_key(a.code),
    )
    acc_map = {f"{a.code}: {a.name}": a for a in accounts}
    selected_acc = acc_map.get(
        st.selectbox("表示する勘定科目", list(acc_map.keys()), key="gl_acc_select")
    )

    if selected_acc is not None and selected_acc.id is not None:
        target_acc_id = selected_acc.id
        df_gl = call_ledger(
            lambda s: s.get_general_ledger(selected_fy.id or 0, target_acc_id)
        )
        if df_gl.empty:
            st.info(f"{selected_acc.name} の取引履歴はありません。")
        else:
            st.dataframe(
                df_gl,
                column_config={
                    "借方": st.column_config.NumberColumn("借方", format="¥%d"),
                    "貸方": st.column_config.NumberColumn("貸方", format="¥%d"),
                    "残高": st.column_config.NumberColumn("残高", format="¥%d"),
                },
                width="stretch",
                hide_index=True,
            )


@st.fragment
def render_financial_statements_section(
    selected_fy: FiscalYear, *, has_unclosed_prior_fy: bool = False
) -> None:
    """Render balance sheet, profit and loss report, and PDF export trigger.

    Args:
        selected_fy: Target FiscalYear domain model instance.
        has_unclosed_prior_fy: Whether an earlier OPEN fiscal year remains unclosed.
    """
    st.subheader(f"決算書: 貸借対照表 (B/S) ＆ 損益計算書 (P/L) - {selected_fy.name}")
    _render_parallel_open_warning(has_unclosed_prior_fy)
    col_chk, col_btn = st.columns([3, 1])
    with col_chk:
        hide_zero = st.checkbox("残高が 0 円の科目を非表示にする", value=True)

    with st.expander("PDF出力設定（報告日・監査欄）", expanded=False):
        c_pdf1, c_pdf2, c_pdf3 = st.columns([2, 2, 2])
        report_date_val = c_pdf1.date_input(
            "報告日",
            value=selected_fy.end_date,
            key=f"pdf_report_date_{selected_fy.id}",
        )
        include_audit = c_pdf2.checkbox(
            "監査証明欄を表示",
            value=False,
            key=f"pdf_include_audit_{selected_fy.id}",
        )
        audit_date_val = c_pdf3.date_input(
            "監査日",
            value=selected_fy.end_date,
            disabled=not include_audit,
            key=f"pdf_audit_date_{selected_fy.id}",
        )

    with col_btn:
        with st.container(horizontal=True, horizontal_alignment="right"):
            st.download_button(
                "PDF出力",
                data=lambda: _build_annual_report_pdf(
                    selected_fy,
                    report_date_val,
                    audit_date_val,
                    include_audit_section=include_audit,
                ),
                file_name=f"report_{selected_fy.name}.pdf",
                mime="application/pdf",
                type="primary",
                icon=":material/picture_as_pdf:",
                on_click="ignore",
                width="content",
                key=f"btn_download_fs_pdf_{selected_fy.id}",
            )

    report = call_ledger(lambda s: s.generate_financial_report(selected_fy.id or 0))

    st.divider()
    render_balance_sheet(report, hide_zero=hide_zero)
    st.divider()
    render_profit_and_loss(report, hide_zero=hide_zero)


def main() -> None:
    """Render ledger and financial statement workspace."""
    st.header("帳簿・決算", divider="gray")

    fys = call_master(lambda s: s.get_fiscal_years())
    if not fys:
        st.warning("会計年度が登録されていません。マスタ・設定から登録してください。")
        st.stop()

    fy_map = {
        f"{f.name} ({f.start_date} 〜 {f.end_date}) [{'進行中' if f.status == 'OPEN' else '締切済'}]": f
        for f in sorted(fys, key=lambda x: x.start_date, reverse=True)
    }
    selected_fy = fy_map[
        st.selectbox("対象会計年度", list(fy_map.keys()), key="ledger_fy_select")
    ]
    has_unclosed_prior_fy = selected_fy.status == "OPEN" and any(
        f.status == "OPEN" and f.end_date < selected_fy.start_date for f in fys
    )

    tab_tb, tab_gl, tab_fs = st.tabs(
        [
            "合計残高試算表 (T/B)",
            "総勘定元帳 (General Ledger)",
            "決算書 (B/S・P/L・PDF)",
        ]
    )

    with tab_tb:
        render_trial_balance_section(
            selected_fy, has_unclosed_prior_fy=has_unclosed_prior_fy
        )
    with tab_gl:
        render_general_ledger_section(
            selected_fy, has_unclosed_prior_fy=has_unclosed_prior_fy
        )
    with tab_fs:
        render_financial_statements_section(
            selected_fy, has_unclosed_prior_fy=has_unclosed_prior_fy
        )


if __name__ == "__main__":
    main()
