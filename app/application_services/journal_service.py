# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Final

from app.application_services.master_service import MasterService
from app.core_foundation import log, parse_strict_amount
from sqlalchemy.exc import IntegrityError
from app.domain_contracts import (
    Account,
    AccountType,
    Counterparty,
    FiscalYear,
    ILedgerRepository,
    IMasterRepository,
    Transaction,
    TransactionLine,
    identify_cancelled_transaction_ids,
    is_red_slip_transaction,
)

if TYPE_CHECKING:
    from app.external_services import LocalFileService

_BS_ACCOUNT_TYPES: Final[frozenset[AccountType]] = frozenset(
    {
        AccountType.CURRENT_ASSET,
        AccountType.FIXED_ASSET,
        AccountType.DEFERRED_ASSET,
        AccountType.CURRENT_LIABILITY,
        AccountType.FIXED_LIABILITY,
        AccountType.EQUITY,
    }
)


class JournalService:
    """Service governing journal entries, fiscal validation, and exports."""

    def __init__(
        self,
        repository: ILedgerRepository,
        master_repository: IMasterRepository | None = None,
    ) -> None:
        """Bind repository dependencies.

        Args:
            repository: Implementation of ILedgerRepository.
            master_repository: Optional implementation of IMasterRepository.
        """
        self.repository = repository
        self.master_repository = master_repository

    @asynccontextmanager
    async def _master_scope(
        self,
    ) -> AsyncGenerator[IMasterRepository | MasterService, None]:
        """Resolve master repository boundary.

        Yields:
            IMasterRepository or MasterService instance.
        """
        if self.master_repository:
            yield self.master_repository
        else:
            from app.application_services.container import container

            async with container.master_service_scope() as ms:
                yield ms

    async def _resolve_open_fiscal_year_for_date(
        self, transaction_date: date
    ) -> FiscalYear:
        """Resolve active OPEN fiscal year containing transaction_date.

        Args:
            transaction_date: Transaction date to validate.

        Returns:
            Matching OPEN FiscalYear instance.

        Raises:
            ValueError: If no open fiscal period exists or date is out of range.
        """
        async with self._master_scope() as m:
            fys = await m.get_fiscal_years()
        open_fys = [fy for fy in fys if fy.status == "OPEN"]
        if not open_fys:
            raise ValueError("現在「OPEN」ステータスの会計年度が存在しません。")

        matching = next(
            (fy for fy in open_fys if fy.start_date <= transaction_date <= fy.end_date),
            None,
        )
        if matching is None:
            periods = ", ".join(
                f"{fy.start_date.strftime('%Y/%m/%d')}〜{fy.end_date.strftime('%Y/%m/%d')}"
                for fy in open_fys
            )
            raise ValueError(
                f"指定された日付は、現在「OPEN」な会計年度の範囲外です。\n(入力可能範囲: {periods})"
            )
        return matching

    async def _validate_transaction_date(self, transaction_date: date) -> None:
        """Validate transaction date falls within an open fiscal year.

        Args:
            transaction_date: Transaction date to validate.

        Raises:
            ValueError: If no open fiscal period exists or date is out of range.
        """
        await self._resolve_open_fiscal_year_for_date(transaction_date)

    async def _validate_transaction_accounts(
        self, transaction: Transaction
    ) -> dict[int, Account]:
        """Validate all transaction line account IDs exist in master accounts."""
        accounts = await self.repository.get_accounts()
        acc_map = {acc.id: acc for acc in accounts if acc.id is not None}
        missing_ids = sorted(
            {ln.account_id for ln in transaction.lines if ln.account_id not in acc_map}
        )
        if missing_ids:
            raise ValueError(
                f"存在しない勘定科目IDが指定されています: {', '.join(map(str, missing_ids))}"
            )
        return acc_map

    async def add_journal_entry(
        self,
        transaction: Transaction,
        *,
        auto_commit: bool = True,
        allow_system_rollover: bool = False,
        allow_opening_balance: bool = False,
    ) -> int:
        """Validate and record double-entry journal transaction.

        Args:
            transaction: Balanced Transaction domain model.
            auto_commit: Whether to commit immediately or defer to caller unit of work.
            allow_system_rollover: Internal flag allowing fiscal year closing rollover entries.
            allow_opening_balance: Internal flag allowing opening balance registration entries.

        Returns:
            Database primary key ID of created transaction.
        """
        if transaction.reversed_transaction_id is not None:
            raise ValueError(
                "取消仕訳（赤伝）は reverse_journal_entry 経由で起票してください。"
            )
        desc_stripped = (transaction.description or "").strip()
        if desc_stripped.startswith("[取消:"):
            raise ValueError(
                "摘要に予約プレフィックス「[取消:」は使用できません。取消は赤伝起票（reverse_journal_entry）を使用してください。"
            )
        if not allow_system_rollover and desc_stripped == "前期繰越":
            raise ValueError(
                "摘要「前期繰越」は年度締め処理専用です。手動で期首残高を登録する場合は「期首残高設定」を使用してください。"
            )
        if not allow_opening_balance and desc_stripped == "期首残高":
            raise ValueError(
                "摘要「期首残高」は期首残高設定専用です。「期首残高設定」画面から登録してください。"
            )
        tx_date = transaction.occurred_at or transaction.date
        if not tx_date:
            raise ValueError("Transaction requires occurred_at or date")
        await self._validate_transaction_date(tx_date)
        await self._validate_transaction_accounts(transaction)

        tx_id = await self.repository.add_transaction(transaction)
        if auto_commit:
            await self.repository.commit()

        if auto_commit and transaction.counterparty:
            try:
                async with self._master_scope() as m:
                    existing_cps = await m.get_counterparties()
                    already_exists = any(
                        cp.name == transaction.counterparty
                        or (
                            transaction.invoice_number is not None
                            and cp.invoice_number == transaction.invoice_number
                        )
                        for cp in existing_cps
                    )
                    if not already_exists:
                        d_line = max(
                            transaction.lines, key=lambda ln: ln.debit, default=None
                        )
                        c_line = max(
                            transaction.lines, key=lambda ln: ln.credit, default=None
                        )
                        cp_payload = Counterparty(
                            name=transaction.counterparty,
                            invoice_number=transaction.invoice_number,
                            debit_account_id=d_line.account_id
                            if d_line and d_line.debit > 0
                            else None,
                            credit_account_id=c_line.account_id
                            if c_line and c_line.credit > 0
                            else None,
                            description_template=transaction.description,
                        )
                        session = getattr(m, "session", None) or getattr(
                            getattr(m, "repository", None), "session", None
                        )
                        if session is not None and hasattr(session, "begin_nested"):
                            async with session.begin_nested():
                                await m.save_counterparty(cp_payload, auto_commit=False)
                            await m.commit()
                        else:
                            await m.save_counterparty(cp_payload)
            except Exception as e:
                log.warning("counterparty_autolearn_fail", error=str(e))
        return tx_id

    async def register_opening_balance(
        self,
        opening_date: date,
        debit_balances: dict[str, str],
        credit_balances: dict[str, str],
    ) -> int:
        """Record opening balance journal entries from mapped inputs.

        Args:
            opening_date: Transaction date for opening balance.
            debit_balances: Map of account ID string to debit monetary string.
            credit_balances: Map of account ID string to credit monetary string.

        Returns:
            Created Transaction ID.

        Raises:
            ValueError: If no non-zero amounts provided or already registered.
        """
        target_fy = await self._resolve_open_fiscal_year_for_date(opening_date)
        existing_entries = await self.get_entries(
            start_date=target_fy.start_date, end_date=target_fy.end_date
        )
        cancelled_ids = identify_cancelled_transaction_ids(existing_entries)
        if any(
            (tx.description or "").strip() in ("期首残高", "前期繰越")
            and tx.id not in cancelled_ids
            and not is_red_slip_transaction(tx)
            for tx in existing_entries
        ):
            raise ValueError(
                "指定日の会計年度には既に「期首残高」または「前期繰越」が登録されています。"
                "訂正が必要な場合は、過去仕訳に対し赤伝（反対仕訳）を起票してください。"
            )

        lines: list[TransactionLine] = []
        for acc_id, val in debit_balances.items():
            amt = parse_strict_amount(val, allow_negative=True)
            if amt > 0:
                lines.append(
                    TransactionLine(account_id=int(acc_id), debit=amt, credit=0)
                )
            elif amt < 0:
                lines.append(
                    TransactionLine(account_id=int(acc_id), debit=0, credit=abs(amt))
                )
        for acc_id, val in credit_balances.items():
            amt = parse_strict_amount(val, allow_negative=True)
            if amt > 0:
                lines.append(
                    TransactionLine(account_id=int(acc_id), debit=0, credit=amt)
                )
            elif amt < 0:
                lines.append(
                    TransactionLine(account_id=int(acc_id), debit=abs(amt), credit=0)
                )
        if not lines:
            raise ValueError("入力された金額がありません。")
        accounts = await self.repository.get_accounts()
        acc_map = {a.id: a for a in accounts if a.id is not None}
        for ln in lines:
            acc = acc_map.get(ln.account_id)
            if acc is not None and acc.type not in _BS_ACCOUNT_TYPES:
                raise ValueError(
                    f"期首残高には貸借対照表（B/S）科目のみ指定できます: {acc.code} {acc.name}"
                )
        return await self.add_journal_entry(
            Transaction(occurred_at=opening_date, description="期首残高", lines=lines),
            allow_opening_balance=True,
        )

    async def reverse_journal_entry(
        self,
        transaction_id: int,
        reason: str = "誤謬取消",
        cancel_date: date | None = None,
    ) -> int:
        """Rectify journal entry solely by inserting a reversing entry under Rule 1.

        Args:
            transaction_id: Target transaction ID to reverse.
            reason: Cancellation explanation or memo.
            cancel_date: Reversing entry occurrence date (defaults to original occurrence date).

        Returns:
            Newly created reversing transaction ID.

        Raises:
            ValueError: If original transaction not found, already reversed/cancelling, or date outside open fiscal year.
        """
        all_txs = await self.repository.get_transactions(include_deleted=True)
        orig = next((t for t in all_txs if t.id == transaction_id), None)
        if not orig:
            raise ValueError(f"仕訳ID {transaction_id} が見つかりません。")
        if orig.is_deleted:
            raise ValueError(
                f"仕訳ID {transaction_id} は論理削除済みのため、取消（赤伝）処理できません。"
            )

        if is_red_slip_transaction(orig):
            raise ValueError("取消仕訳（赤伝）自体を再度取り消すことはできません。")

        if (orig.description or "").strip() == "前期繰越":
            raise ValueError(
                "年度締め処理で自動生成された「前期繰越」仕訳は、期首・期末の連続性保持のため赤伝取消できません。"
            )

        already_reversed_ids = identify_cancelled_transaction_ids(all_txs)
        if transaction_id in already_reversed_ids:
            raise ValueError(
                f"仕訳ID {transaction_id} は既に取消（赤伝）処理済みです。"
            )

        orig_date = orig.occurred_at or orig.date
        if not orig_date:
            raise ValueError("Transaction requires occurred_at or date")
        orig_fy = await self._resolve_open_fiscal_year_for_date(orig_date)

        target_date = cancel_date or orig_date
        target_fy = await self._resolve_open_fiscal_year_for_date(target_date)
        if target_fy.id != orig_fy.id:
            raise ValueError(
                "取消仕訳（赤伝）の日付は、元仕訳と同一の進行中会計年度内である必要があります。"
            )

        try:
            rev_id = await self.repository.reverse_transaction(
                original_tx_id=transaction_id,
                reason=reason,
                occurred_at=cancel_date,
            )
            await self.repository.commit()
        except IntegrityError as e:
            raise ValueError(
                f"仕訳ID {transaction_id} は既に取消（赤伝）処理済みです。"
            ) from e
        return rev_id

    async def update_journal_entry(self, transaction: Transaction) -> bool:
        """Prohibited by Rule 1 (Absolute Immutability). Use reverse_journal_entry."""
        raise NotImplementedError(
            "UPDATE operations on Journal Entries are strictly prohibited by Rule 1 (Absolute Immutability). "
            "Rectify transactions solely by inserting reversing entries via reverse_journal_entry."
        )

    async def get_entries(
        self,
        start_date: date | None = None,
        end_date: date | None = None,
        include_deleted: bool = False,
    ) -> list[Transaction]:
        """Fetch transactions within optional date range.

        Args:
            start_date: Optional inclusive start date.
            end_date: Optional inclusive end date.
            include_deleted: Whether to include logically deleted entries.

        Returns:
            List of Transaction domain models.
        """
        return await self.repository.get_transactions(
            start_date, end_date, include_deleted=include_deleted
        )

    async def add_journal_entry_with_evidence(
        self,
        transaction: Transaction,
        file_bytes: bytes,
        file_service: LocalFileService,
        extension: str = ".pdf",
    ) -> int:
        """Persist journal entry and link stored electronic evidence file.

        Args:
            transaction: Balanced Transaction domain model.
            file_bytes: Raw binary content of receipt/invoice file.
            file_service: LocalFileService instance for file saving.
            extension: File extension suffix (defaults to .pdf).

        Returns:
            Created Transaction ID.
        """
        total_amt = sum(line.debit for line in transaction.lines)
        corp = transaction.counterparty or "Unknown"

        tx_date = transaction.occurred_at or transaction.date
        if not tx_date:
            raise ValueError("Transaction requires occurred_at or date")
        # Validate open fiscal period and account IDs before persisting evidence bytes to avoid orphaned files
        await self._validate_transaction_date(tx_date)
        await self._validate_transaction_accounts(transaction)
        path = await file_service.save_evidence_for_transaction(
            file_bytes=file_bytes,
            transaction_id=None,
            date_obj=tx_date,
            amount=total_amt,
            corp_name=corp,
            extension=extension,
        )
        orig_evidence_path = transaction.evidence_path
        transaction.evidence_path = path
        try:
            return await self.add_journal_entry(transaction)
        except Exception:
            transaction.evidence_path = orig_evidence_path
            Path(path).unlink(missing_ok=True)
            raise

    async def delete_entry(self, transaction_id: int) -> None:
        """Prohibited by Rule 1 (Absolute Immutability). Use reverse_journal_entry."""
        raise NotImplementedError(
            "DELETE operations on Journal Entries are strictly prohibited by Rule 1 (Absolute Immutability). "
            "Rectify transactions solely by inserting reversing entries via reverse_journal_entry."
        )
