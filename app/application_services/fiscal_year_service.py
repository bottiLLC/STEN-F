# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

from __future__ import annotations

from typing import Final

from app.application_services.journal_service import JournalService
from app.application_services.ledger_service import LedgerService
from app.application_services.master_service import MasterService
from app.domain_contracts import (
    AccountType,
    FiscalYear,
    Transaction,
    TransactionLine,
    TrialBalanceRow,
    compute_next_fiscal_year_dates,
    identify_cancelled_transaction_ids,
    is_red_slip_transaction,
)

_EXPENSE_TYPES: Final[frozenset[AccountType]] = frozenset(
    {
        AccountType.COST_OF_SALES,
        AccountType.SGA,
        AccountType.NON_OPERATING_EXPENSE,
        AccountType.EXTRAORDINARY_LOSS,
        AccountType.TAXES,
    }
)

_INCOME_TYPES: Final[frozenset[AccountType]] = frozenset(
    {
        AccountType.REVENUE,
        AccountType.NON_OPERATING_INCOME,
        AccountType.EXTRAORDINARY_INCOME,
    }
)

_ASSET_TYPES: Final[frozenset[AccountType]] = frozenset(
    {
        AccountType.CURRENT_ASSET,
        AccountType.FIXED_ASSET,
        AccountType.DEFERRED_ASSET,
    }
)

_LIAB_EQUITY_TYPES: Final[frozenset[AccountType]] = frozenset(
    {
        AccountType.CURRENT_LIABILITY,
        AccountType.FIXED_LIABILITY,
        AccountType.EQUITY,
    }
)


def _compute_net_income(tb_rows: list[TrialBalanceRow]) -> int:
    """Compute net income from trial balance income and expense rows."""
    expenses = sum(r.balance for r in tb_rows if r.account_type in _EXPENSE_TYPES)
    income = sum(r.balance for r in tb_rows if r.account_type in _INCOME_TYPES)
    return income - expenses


def _build_rollover_lines(
    tb_rows: list[TrialBalanceRow], net_income: int
) -> list[TransactionLine]:
    """Build balanced opening rollover journal lines from closing trial balance."""
    re_row = next(
        (
            r
            for r in tb_rows
            if r.account_code == "3120" and r.account_type == AccountType.EQUITY
        ),
        None,
    ) or next(
        (
            r
            for r in tb_rows
            if r.account_name == "繰越利益剰余金"
            and r.account_type == AccountType.EQUITY
        ),
        None,
    )
    if not re_row:
        raise ValueError(
            "期末処理に必要な必須勘定科目「繰越利益剰余金」が見つかりませんでした。"
        )
    re_id = re_row.account_id

    lines: list[TransactionLine] = []
    for r in tb_rows:
        if r.balance == 0:
            continue
        if r.account_type in _ASSET_TYPES:
            lines.append(
                TransactionLine(
                    account_id=r.account_id,
                    debit=r.balance if r.balance > 0 else 0,
                    credit=abs(r.balance) if r.balance < 0 else 0,
                )
            )
        elif r.account_type in _LIAB_EQUITY_TYPES and r.account_id != re_id:
            lines.append(
                TransactionLine(
                    account_id=r.account_id,
                    debit=abs(r.balance) if r.balance < 0 else 0,
                    credit=r.balance if r.balance > 0 else 0,
                )
            )

    tot_re = sum(r.balance for r in tb_rows if r.account_id == re_id) + net_income
    if tot_re > 0:
        lines.append(TransactionLine(account_id=re_id, debit=0, credit=tot_re))
    elif tot_re < 0:
        lines.append(TransactionLine(account_id=re_id, debit=abs(tot_re), credit=0))

    total_d = sum(line.debit for line in lines)
    total_c = sum(line.credit for line in lines)
    if total_d != total_c:
        raise ValueError(f"Opening Balance unbalanced: Dr {total_d} != Cr {total_c}")
    return lines


class FiscalYearService:
    """Service governing fiscal year closing calculations and opening balance rollover."""

    def __init__(
        self,
        master_service: MasterService,
        ledger_service: LedgerService,
        journal_service: JournalService,
    ) -> None:
        """Bind cooperating domain services.

        Args:
            master_service: MasterService instance.
            ledger_service: LedgerService instance.
            journal_service: JournalService instance.
        """
        self.master_service = master_service
        self.ledger_service = ledger_service
        self.journal_service = journal_service

    async def _resolve_or_create_next_fiscal_year(
        self,
        current_fy: FiscalYear,
        next_fy_name: str | None,
        *,
        auto_commit: bool = False,
    ) -> FiscalYear:
        """Resolve existing open succeeding fiscal year or create a new one."""
        next_start, next_end = compute_next_fiscal_year_dates(current_fy.end_date)
        all_fys = await self.master_service.get_fiscal_years()
        next_period = (
            current_fy.period_number + 1
            if current_fy.period_number is not None
            else None
        )
        next_fy = next((f for f in all_fys if f.start_date == next_start), None)
        if next_fy is None and next_period is not None:
            next_fy = next((f for f in all_fys if f.period_number == next_period), None)

        if next_fy:
            if next_fy.start_date <= current_fy.end_date:
                raise ValueError(
                    f"次期会計年度「{next_fy.name}」の開始日({next_fy.start_date})が当期終了日({current_fy.end_date})以前のため繰り越しできません。"
                )
            if next_fy.status != "OPEN":
                raise ValueError(
                    f"次期会計年度「{next_fy.name}」が既にクローズされているため繰り越しできません。"
                )
            existing_next_entries = await self.journal_service.get_entries(
                start_date=next_fy.start_date, end_date=next_fy.end_date
            )
            cancelled_ids = identify_cancelled_transaction_ids(existing_next_entries)
            if any(
                (tx.description or "").strip() in ("前期繰越", "期首残高")
                and tx.id not in cancelled_ids
                and not is_red_slip_transaction(tx)
                for tx in existing_next_entries
            ):
                raise ValueError(
                    f"次期会計年度「{next_fy.name}」には既に期首繰越仕訳が登録されています。"
                )
            return next_fy

        default_name = (
            f"第{next_period}期" if next_period is not None else f"FY{next_start.year}"
        )
        return await self.master_service.save_fiscal_year(
            FiscalYear(
                name=next_fy_name or default_name,
                start_date=next_start,
                end_date=next_end,
                status="OPEN",
                period_number=next_period,
            ),
            auto_commit=auto_commit,
        )

    async def close_fiscal_year(
        self, fiscal_year_id: int, next_fy_name: str | None = None
    ) -> FiscalYear:
        """Execute period closing, transfer net income to retained earnings, and rollover.

        Args:
            fiscal_year_id: Target fiscal year identifier to close.
            next_fy_name: Optional custom label for succeeding fiscal year.

        Returns:
            Created or updated succeeding FiscalYear domain instance.

        Raises:
            ValueError: If fiscal year not found, already closed, or required account missing.
        """
        current_fy = await self.master_service.get_fiscal_year_by_id(fiscal_year_id)
        if not current_fy:
            raise ValueError(f"Fiscal Year {fiscal_year_id} not found")
        if current_fy.status != "OPEN":
            raise ValueError("Fiscal Year is already closed")

        all_fys = await self.master_service.get_fiscal_years()
        earlier_open = [
            f
            for f in all_fys
            if f.id != current_fy.id
            and f.status == "OPEN"
            and f.start_date < current_fy.start_date
        ]
        if earlier_open:
            earliest = min(earlier_open, key=lambda f: f.start_date)
            raise ValueError(
                f"より前の会計年度「{earliest.name}」({earliest.start_date}〜{earliest.end_date}) が未締め（OPEN）のため、"
                f"「{current_fy.name}」を先にクローズすることはできません。"
            )

        tb_rows = await self.ledger_service.get_trial_balance(fiscal_year_id)
        net_income = _compute_net_income(tb_rows)
        # Validate rollover feasibility before creating or mutating succeeding fiscal year records
        lines = _build_rollover_lines(tb_rows, net_income)
        next_fy = await self._resolve_or_create_next_fiscal_year(
            current_fy, next_fy_name, auto_commit=False
        )

        if lines:
            await self.journal_service.add_journal_entry(
                Transaction(
                    occurred_at=next_fy.start_date,
                    description="前期繰越",
                    lines=lines,
                ),
                auto_commit=False,
                allow_system_rollover=True,
            )
        current_fy.status = "CLOSED"
        await self.master_service.save_fiscal_year(current_fy, auto_commit=False)
        await self.journal_service.repository.commit()
        return next_fy
