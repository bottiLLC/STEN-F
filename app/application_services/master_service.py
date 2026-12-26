# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

from __future__ import annotations

from typing import Final
import uuid

from app.domain_contracts import (
    Abstract,
    Account,
    AccountType,
    Corporation,
    Counterparty,
    FiscalYear,
    ILedgerRepository,
    IMasterRepository,
    SystemSettings,
)

_LEGAL_ENTITY_KANA: Final[tuple[str, ...]] = (
    "カブシキガイシャ",
    "カブシキカイシャ",
    "カ）",
    "（カ",
    "ユウゲンガイシャ",
    "ユウゲンカイシャ",
    "ユ）",
    "（ユ",
    "ゴウドウガイシャ",
    "ド）",
    "（ド",
    "イッパンシャダンホウジン",
    "コウエキシャダンホウジン",
    "ガッコウホウジン",
    "シュウキョウホウジン",
    "イリョウホウジン",
    "シャカイフクシホウジン",
    "トクテイヒエイリカツドウホウジン",
    "　",
    " ",
)


def _clean_counterparty_sort_key(cp: Counterparty) -> str:
    """Normalize corporate legal suffix kana to derive alphabetical sorting key.

    Args:
        cp: Counterparty domain model.

    Returns:
        Cleansed kana or name string suitable for sorting.
    """
    key = str(cp.name_kana or cp.trade_name or cp.name or "")
    for token in _LEGAL_ENTITY_KANA:
        key = key.replace(token, "")
    return key


class MasterService:
    """Business service governing master catalog entities and configurations."""

    def __init__(
        self,
        repository: IMasterRepository,
        ledger_repository: ILedgerRepository | None = None,
    ) -> None:
        """Initialize service dependencies.

        Args:
            repository: Implementation of IMasterRepository.
            ledger_repository: Optional implementation of ILedgerRepository.
        """
        self.repository = repository
        self.ledger_repository = ledger_repository

    async def get_system_settings(self) -> SystemSettings:
        """Fetch system-wide settings.

        Returns:
            SystemSettings domain model.
        """
        return await self.repository.get_system_settings()

    async def save_system_settings(self, settings: SystemSettings) -> SystemSettings:
        """Persist modified system settings.

        Args:
            settings: Updated SystemSettings domain model.

        Returns:
            Saved SystemSettings instance.
        """
        return await self.repository.save_system_settings(settings)

    async def get_corporation(self) -> Corporation | None:
        """Fetch corporate identification details.

        Returns:
            Corporation profile or None.
        """
        return await self.repository.get_corporation()

    async def save_corporation(self, corp: Corporation) -> None:
        """Persist corporate identification details.

        Args:
            corp: Corporation domain model.
        """
        await self.repository.save_corporation(corp)

    async def get_fiscal_years(self) -> list[FiscalYear]:
        """Fetch all fiscal year periods.

        Returns:
            List of FiscalYear domain models.
        """
        return await self.repository.get_fiscal_years()

    async def get_fiscal_year_by_id(self, fy_id: int) -> FiscalYear | None:
        """Fetch single fiscal year period by identifier.

        Args:
            fy_id: Target fiscal year identifier.

        Returns:
            FiscalYear domain model or None.
        """
        return await self.repository.get_fiscal_year(fy_id)

    async def save_fiscal_year(
        self, fy: FiscalYear, *, auto_commit: bool = True
    ) -> FiscalYear:
        """Save fiscal year period boundary with non-overlapping period validation.

        Args:
            fy: FiscalYear domain model.
            auto_commit: Whether to commit immediately or flush within an active unit of work.

        Returns:
            Persisted FiscalYear instance.

        Raises:
            ValueError: If boundaries overlap or existing entries would be orphaned.
        """
        existing = await self.repository.get_fiscal_years()
        for ex in existing:
            if ex.id != fy.id and max(fy.start_date, ex.start_date) <= min(
                fy.end_date, ex.end_date
            ):
                raise ValueError(
                    f"会計年度の期間が既存の年度「{ex.name}」({ex.start_date}〜{ex.end_date}) と重複しています。"
                )
        if fy.id is not None:
            old_fy = await self.repository.get_fiscal_year(fy.id)
            if old_fy is not None and old_fy.status == "CLOSED":
                if fy.status != "CLOSED":
                    raise ValueError(
                        "締め済みの会計年度を再オープン（OPENへ変更）することはできません。"
                    )
                if old_fy.start_date != fy.start_date or old_fy.end_date != fy.end_date:
                    raise ValueError(
                        "締め済みの会計年度の期間（開始日・終了日）は変更できません。"
                    )
            if (
                old_fy is not None
                and self.ledger_repository is not None
                and (
                    old_fy.start_date != fy.start_date or old_fy.end_date != fy.end_date
                )
            ):
                old_txs = await self.ledger_repository.get_transactions(
                    start_date=old_fy.start_date,
                    end_date=old_fy.end_date,
                    include_deleted=True,
                )
                if any(
                    (tx.occurred_at or tx.date) is not None
                    and (
                        (tx.occurred_at or tx.date) < fy.start_date  # type: ignore[operator]
                        or (tx.occurred_at or tx.date) > fy.end_date  # type: ignore[operator]
                    )
                    for tx in old_txs
                ):
                    raise ValueError(
                        "既存の仕訳が変更後の会計年度期間外になるため、期間を変更できません。"
                    )
        return await self.repository.save_fiscal_year(fy, auto_commit=auto_commit)

    async def delete_fiscal_year(self, fy_id: int) -> None:
        """Remove unused open fiscal year record.

        Args:
            fy_id: Target fiscal year identifier.

        Raises:
            ValueError: If fiscal year is closed or contains journal entries.
        """
        target_fy = await self.repository.get_fiscal_year(fy_id)
        if target_fy:
            if target_fy.status == "CLOSED":
                raise ValueError("締め済みの会計年度は削除できません。")
            if self.ledger_repository:
                existing_txs = await self.ledger_repository.get_transactions(
                    start_date=target_fy.start_date,
                    end_date=target_fy.end_date,
                    include_deleted=True,
                )
                if existing_txs:
                    raise ValueError("仕訳が存在する会計年度は削除できません。")
        await self.repository.delete_fiscal_year(fy_id)

    async def get_accounts(self) -> list[Account]:
        """Retrieve full account catalog.

        Returns:
            List of Account domain models.
        """
        return await self.repository.get_accounts()

    async def _is_account_used_in_closed_fiscal_year(self, account_id: int) -> bool:
        """Return True if account appears in any transaction within a CLOSED fiscal year."""
        if self.ledger_repository is None:
            return False
        closed_fys = [
            fy
            for fy in await self.repository.get_fiscal_years()
            if fy.status == "CLOSED"
        ]
        for fy in closed_fys:
            txs = await self.ledger_repository.get_transactions_by_account(
                account_id,
                start_date=fy.start_date,
                end_date=fy.end_date,
                include_deleted=True,
            )
            if txs:
                return True
        return False

    async def _validate_account_update_constraints(
        self, prev: Account, account: Account
    ) -> None:
        """Validate immutability constraints for an existing account being updated."""
        if (
            prev.code != account.code
            or prev.name != account.name
            or prev.type != account.type
        ) and prev.id is not None:
            if await self._is_account_used_in_closed_fiscal_year(prev.id):
                raise ValueError(
                    "締め済みの会計年度の仕訳で使用されている勘定科目のコード・科目名・勘定区分は変更できません。"
                )
        if prev.code == "3120" or prev.name == "繰越利益剰余金":
            if account.type != AccountType.EQUITY:
                raise ValueError(
                    "「繰越利益剰余金」の勘定区分は純資産から変更できません。"
                )
            if account.code != "3120" and account.name != "繰越利益剰余金":
                raise ValueError(
                    "システム必須科目「繰越利益剰余金 (3120)」の科目コードと科目名を同時に変更することはできません。"
                )
            if prev.code == "3120" and account.code != "3120":
                raise ValueError(
                    "システム必須科目「繰越利益剰余金 (3120)」の科目コードは変更できません。"
                )
        if (
            prev.type != account.type
            and prev.id is not None
            and self.ledger_repository is not None
            and await self.ledger_repository.has_transactions_for_account(prev.id)
        ):
            raise ValueError("仕訳で使用されている勘定科目の勘定区分は変更できません。")

    async def save_account(
        self, account: Account, *, auto_commit: bool = True
    ) -> Account:
        """Save account definition enforcing unique code/name and referential type immutability.

        Args:
            account: Account domain model.
            auto_commit: Whether to commit immediately or defer to caller unit of work.

        Returns:
            Persisted Account instance.

        Raises:
            ValueError: If code/name collides, retained earnings is reclassified, or used account type changes.
        """
        existing = await self.repository.get_accounts()
        if any(a.code == account.code and a.id != account.id for a in existing):
            raise ValueError(
                f"勘定科目コード '{account.code}' は既に使用されています。"
            )
        if any(a.name == account.name and a.id != account.id for a in existing):
            raise ValueError(f"勘定科目名 '{account.name}' は既に使用されています。")
        if account.id is not None:
            prev = next((a for a in existing if a.id == account.id), None)
            if prev is not None:
                await self._validate_account_update_constraints(prev, account)
        return await self.repository.save_account(account, auto_commit=auto_commit)

    async def save_accounts_batch(
        self,
        accounts: list[Account],
        *,
        delete_ids: list[int] | None = None,
        auto_commit: bool = True,
    ) -> list[Account]:
        """Atomically apply account deletions, swaps, updates, and additions."""
        for pk in delete_ids or []:
            await self.delete_account(pk, auto_commit=False)

        existing = await self.repository.get_accounts()
        existing_by_id = {a.id: a for a in existing if a.id is not None}
        edited_ids = {a.id for a in accounts if a.id is not None}

        final_codes: set[str] = set()
        final_names: set[str] = set()
        for ex in existing:
            if ex.id not in edited_ids:
                final_codes.add(ex.code)
                final_names.add(ex.name)

        for acc in accounts:
            if acc.id is not None:
                prev = existing_by_id.get(acc.id)
                if prev is not None:
                    await self._validate_account_update_constraints(prev, acc)
            if acc.code in final_codes:
                raise ValueError(
                    f"勘定科目コード '{acc.code}' は既に使用されています。"
                )
            if acc.name in final_names:
                raise ValueError(f"勘定科目名 '{acc.name}' は既に使用されています。")
            final_codes.add(acc.code)
            final_names.add(acc.name)

        existing_codes = {a.code for a in existing}
        staged: list[Account] = []
        for acc in accounts:
            if acc.id is not None:
                prev = existing_by_id.get(acc.id)
                if (
                    prev is not None
                    and prev.code != acc.code
                    and acc.code in existing_codes
                ):
                    temp_acc = acc.model_copy(
                        update={"code": f"~{uuid.uuid4().hex[:9]}"}
                    )
                    await self.repository.save_account(temp_acc, auto_commit=False)
                    staged.append(acc)

        saved: list[Account] = []
        for acc in accounts:
            saved.append(await self.repository.save_account(acc, auto_commit=False))
        if auto_commit:
            await self.commit()
        return saved

    async def delete_account(
        self, account_id: int, *, auto_commit: bool = True
    ) -> None:
        """Delete unused account with system-account, transaction, and master reference checks.

        Args:
            account_id: Target account identifier.
            auto_commit: Whether to commit immediately or defer to caller unit of work.

        Raises:
            ValueError: If account is protected, used in transactions, or referenced by masters.
        """
        accounts = await self.repository.get_accounts()
        target = next((a for a in accounts if a.id == account_id), None)
        if target is not None and (
            target.code == "3120" or target.name == "繰越利益剰余金"
        ):
            raise ValueError("システム必須科目「繰越利益剰余金」は削除できません。")
        if (
            self.ledger_repository
            and await self.ledger_repository.has_transactions_for_account(account_id)
        ):
            raise ValueError("この勘定科目は仕訳で使用されているため削除できません。")
        if await self.repository.has_account_references(account_id):
            raise ValueError(
                "この勘定科目は摘要または取引先マスタで参照されているため削除できません。"
            )
        await self.repository.delete_account(account_id, auto_commit=auto_commit)

    async def get_abstracts(self) -> list[Abstract]:
        """Fetch all predefined transaction abstracts.

        Returns:
            List of Abstract domain models.
        """
        return await self.repository.get_abstracts()

    async def save_abstract(
        self, abstract: Abstract, *, auto_commit: bool = True
    ) -> Abstract:
        """Persist transaction abstract template.

        Args:
            abstract: Abstract domain model.
            auto_commit: Whether to commit immediately or defer to caller unit of work.

        Returns:
            Persisted Abstract instance.
        """
        return await self.repository.save_abstract(abstract, auto_commit=auto_commit)

    async def delete_abstract(
        self, abstract_id: int, *, auto_commit: bool = True
    ) -> None:
        """Delete transaction abstract template.

        Args:
            abstract_id: Target abstract identifier.
            auto_commit: Whether to commit immediately or defer to caller unit of work.
        """
        await self.repository.delete_abstract(abstract_id, auto_commit=auto_commit)

    async def get_counterparties(self) -> list[Counterparty]:
        """Retrieve sorted list of registered business counterparties.

        Returns:
            Sorted list of Counterparty domain models.
        """
        cps = await self.repository.get_counterparties()
        cps.sort(key=_clean_counterparty_sort_key)
        return cps

    async def save_counterparty(
        self, counterparty: Counterparty, *, auto_commit: bool = True
    ) -> Counterparty:
        """Save counterparty record enforcing duplicate invoice_number and name checks.

        Args:
            counterparty: Counterparty domain model.
            auto_commit: Whether to commit immediately or defer to caller unit of work.

        Returns:
            Persisted Counterparty instance.
        """
        existing_cps = await self.repository.get_counterparties()
        if counterparty.invoice_number and any(
            c.id != counterparty.id and c.invoice_number == counterparty.invoice_number
            for c in existing_cps
        ):
            raise ValueError(
                f"インボイス番号 '{counterparty.invoice_number}' は既に他の取引先で使用されています。"
            )
        if any(
            c.id != counterparty.id and c.name == counterparty.name
            for c in existing_cps
        ):
            raise ValueError(f"取引先名 '{counterparty.name}' は既に登録されています。")
        return await self.repository.save_counterparty(
            counterparty, auto_commit=auto_commit
        )

    async def save_counterparties_batch(
        self,
        counterparties: list[Counterparty],
        *,
        delete_ids: list[int] | None = None,
        auto_commit: bool = True,
    ) -> list[Counterparty]:
        """Atomically apply counterparty deletions, swaps, updates, and additions."""
        for pk in delete_ids or []:
            await self.delete_counterparty(pk, auto_commit=False)

        existing = await self.repository.get_counterparties()
        existing_by_id = {c.id: c for c in existing if c.id is not None}
        edited_ids = {c.id for c in counterparties if c.id is not None}

        final_names: set[str] = set()
        final_invoices: set[str] = set()
        for ex in existing:
            if ex.id not in edited_ids:
                final_names.add(ex.name)
                if ex.invoice_number:
                    final_invoices.add(ex.invoice_number)

        for cp in counterparties:
            if cp.invoice_number and cp.invoice_number in final_invoices:
                raise ValueError(
                    f"インボイス番号 '{cp.invoice_number}' は既に他の取引先で使用されています。"
                )
            if cp.name in final_names:
                raise ValueError(f"取引先名 '{cp.name}' は既に登録されています。")
            final_names.add(cp.name)
            if cp.invoice_number:
                final_invoices.add(cp.invoice_number)

        existing_invoices = {
            c.invoice_number for c in existing if c.invoice_number is not None
        }
        for cp in counterparties:
            if cp.id is not None:
                prev = existing_by_id.get(cp.id)
                if (
                    prev is not None
                    and cp.invoice_number is not None
                    and prev.invoice_number != cp.invoice_number
                    and cp.invoice_number in existing_invoices
                ):
                    temp_cp = cp.model_copy(update={"invoice_number": None})
                    await self.repository.save_counterparty(temp_cp, auto_commit=False)

        saved: list[Counterparty] = []
        for cp in counterparties:
            saved.append(await self.repository.save_counterparty(cp, auto_commit=False))
        if auto_commit:
            await self.commit()
        return saved

    async def delete_counterparty(
        self, counterparty_id: int, *, auto_commit: bool = True
    ) -> None:
        """Delete counterparty record.

        Args:
            counterparty_id: Target counterparty identifier.
            auto_commit: Whether to commit immediately or defer to caller unit of work.
        """
        await self.repository.delete_counterparty(
            counterparty_id, auto_commit=auto_commit
        )

    async def commit(self) -> None:
        """Commit pending master unit of work."""
        await self.repository.commit()

    async def get_counterparty_by_keyword(self, keyword: str) -> Counterparty | None:
        """Find counterparty matching substring.

        Args:
            keyword: Substring to search.

        Returns:
            Matched Counterparty model or None.
        """
        if not keyword:
            return None
        return await self.repository.get_counterparty_by_keyword(keyword)
