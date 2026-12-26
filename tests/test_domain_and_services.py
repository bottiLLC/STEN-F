# Copyright (C) 2026 合同会社ぼっち (bottiLLC)
# GNU General Public License v3.0

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
import pytest
from pydantic import ValidationError

from app.application_services import Container
from app.domain_contracts import (
    DEFAULT_ACCOUNTS,
    Abstract,
    Account,
    AccountType,
    Counterparty,
    FiscalYear,
    Transaction,
    TransactionLine,
)
from app.external_services import LocalFileService
from app.storage_repository import seed_accounts_with_service


# --- 1. Master Logic & Account Constraints ---
@pytest.mark.asyncio
async def test_master_service_account_and_counterparty_lifecycle(
    container: Container,
) -> None:
    """Verify MasterService account initialization, abstract management, and counterparty kana sorting."""
    # Arrange
    async with container.master_service_scope() as ms:
        # Act: initialize default accounts
        await seed_accounts_with_service(ms.repository)
        accs = await ms.get_accounts()

        # Assert: default accounts seeded
        assert len(accs) >= len(DEFAULT_ACCOUNTS)
        acc1 = accs[0]
        assert acc1.id is not None

        # Act & Assert: Abstract CRUD
        ab = await ms.save_abstract(Abstract(account_id=acc1.id, text="金物代"))
        assert ab.id is not None
        fetched_abs = await ms.get_abstracts()
        assert any(a.id == ab.id and a.text == "金物代" for a in fetched_abs)
        await ms.delete_abstract(ab.id)

        # Act & Assert: Counterparty sorting by Japanese Kana reading
        cp1 = await ms.save_counterparty(
            Counterparty(name="株式会社ベータ", name_kana="カブシキガイシャベータ")
        )
        cp2 = await ms.save_counterparty(
            Counterparty(name="合同会社アルファ", name_kana="ゴウドウガイシャアルファ")
        )
        assert cp1.id is not None and cp2.id is not None

        cps = await ms.get_counterparties()
        names = [c.name for c in cps]
        assert names.index("合同会社アルファ") < names.index("株式会社ベータ")

        # Act & Assert: Fuzzy search
        matched = await ms.get_counterparty_by_keyword("アルファ")
        assert isinstance(matched, Counterparty)
        assert matched.id == cp2.id
        assert matched.name == "合同会社アルファ"
        assert await ms.get_counterparty_by_keyword("") is None
        assert await ms.get_counterparty_by_keyword("存在しない取引先") is None

        await ms.delete_counterparty(cp1.id)
        await ms.delete_counterparty(cp2.id)


@pytest.mark.asyncio
async def test_account_deletion_with_active_transactions_raises_value_error(
    container: Container,
) -> None:
    """Ensure deleting an account referenced by transactions raises ValueError with explicit message."""
    # Arrange
    async with container.master_service_scope() as ms:
        test_acc = await ms.save_account(
            Account(code="8888", name="使用中科目", type=AccountType.SGA)
        )
        assert test_acc.id is not None
        accs = await ms.get_accounts()
        cash_acc = next(a for a in accs if a.code == "1110")
        assert cash_acc.id is not None

    async with container.journal_service_scope() as js:
        await js.add_journal_entry(
            Transaction(
                date=date.today(),
                description="使用中科目のテスト仕訳",
                lines=[
                    TransactionLine(account_id=test_acc.id, debit=3000, credit=0),
                    TransactionLine(account_id=cash_acc.id, debit=0, credit=3000),
                ],
            )
        )

    # Act & Assert
    async with container.master_service_scope() as ms:
        with pytest.raises(
            ValueError, match="この勘定科目は仕訳で使用されているため削除できません"
        ):
            await ms.delete_account(test_acc.id)


@pytest.mark.asyncio
async def test_master_service_delete_nonexistent_account_executes_safely(
    container: Container,
) -> None:
    """Ensure MasterService handles deletion of nonexistent account ID gracefully without exception."""
    # Arrange & Act & Assert
    async with container.master_service_scope() as ms:
        await ms.delete_account(999999)


# --- 2. Journal Entry Operations & Validation ---
@pytest.mark.asyncio
async def test_journal_entry_lifecycle_and_updates(container: Container) -> None:
    """Verify journal entry recording, updates, CSV export, and deletion."""
    # Arrange
    async with container.master_service_scope() as ms:
        accounts = await ms.get_accounts()
        acc1, acc2 = accounts[0], accounts[1]
        cap_acc = await ms.save_account(
            Account(code="3110", name="資本金", type=AccountType.EQUITY)
        )
        assert acc1.id is not None and acc2.id is not None and cap_acc.id is not None

    async with container.journal_service_scope() as js:
        # Act 1: Record Transaction
        tx = Transaction(
            date=date.today(),
            description="Service Lifecycle Tx",
            lines=[
                TransactionLine(account_id=acc1.id, debit=12000, credit=0),
                TransactionLine(account_id=acc2.id, debit=0, credit=12000),
            ],
            counterparty="新規自動学習取引先",
        )
        tx_id = await js.add_journal_entry(tx)

        # Assert 1: Transaction created & counterparty learned
        assert tx_id > 0
        async with container.master_service_scope() as ms:
            learned_cp = await ms.get_counterparty_by_keyword("新規自動学習取引先")
            assert isinstance(learned_cp, Counterparty)
            assert learned_cp.name == "新規自動学習取引先"

        # Act 2: Verify direct UPDATE is prohibited under Rule 1
        tx_saved = next(t for t in await js.get_entries() if t.id == tx_id)
        with pytest.raises(NotImplementedError):
            await js.update_journal_entry(tx_saved)

        # Act 3: Opening Balance
        op_id = await js.register_opening_balance(
            opening_date=date.today(),
            debit_balances={str(acc1.id): "50000"},
            credit_balances={str(cap_acc.id): "50000"},
        )
        assert op_id > 0

        # Act 4: Verify direct DELETE is prohibited under Rule 1
        with pytest.raises(NotImplementedError):
            await js.repository.delete_transaction(tx_id)

        # Act 5: Verify Reversing Entry (赤伝) creation
        rev_id = await js.reverse_journal_entry(tx_id, reason="誤登録取消")
        assert rev_id > 0
        all_entries = await js.get_entries()
        rev_entry = next(e for e in all_entries if e.id == rev_id)
        assert "[取消" in rev_entry.description
        # Line debit/credit swapped
        assert any(
            ln.account_id == acc1.id and ln.credit == 12000 for ln in rev_entry.lines
        )
        assert any(
            ln.account_id == acc2.id and ln.debit == 12000 for ln in rev_entry.lines
        )


@pytest.mark.asyncio
async def test_journal_entry_register_opening_balance_unbalanced_raises_validation_error(
    container: Container,
) -> None:
    """Verify register_opening_balance rejects unbalanced debit and credit amounts and empty balances."""
    # Arrange
    async with container.master_service_scope() as ms:
        accounts = await ms.get_accounts()
        acc1 = accounts[0]
        cap_acc = await ms.save_account(
            Account(code="3110", name="資本金", type=AccountType.EQUITY)
        )
        assert acc1.id is not None and cap_acc.id is not None

    async with container.journal_service_scope() as js:
        # Act & Assert 1: Unbalanced amounts trigger ValidationError
        with pytest.raises(ValidationError, match="Unbalanced Transaction"):
            await js.register_opening_balance(
                opening_date=date.today(),
                debit_balances={str(acc1.id): "50000"},
                credit_balances={str(cap_acc.id): "40000"},
            )

        # Act & Assert 2: Empty zero balances trigger ValueError
        with pytest.raises(ValueError, match="入力された金額がありません。"):
            await js.register_opening_balance(
                opening_date=date.today(),
                debit_balances={str(acc1.id): "0"},
                credit_balances={str(cap_acc.id): "0"},
            )


@pytest.mark.asyncio
async def test_journal_entry_register_opening_balance_duplicate_raises_value_error(
    container: Container,
) -> None:
    """Verify duplicate opening balance registration for the same date raises ValueError per Rule 4 and Rule 1."""
    async with container.master_service_scope() as ms:
        accounts = await ms.get_accounts()
        acc1 = accounts[0]
        cap_acc = await ms.save_account(
            Account(code="3110", name="資本金", type=AccountType.EQUITY)
        )
        assert acc1.id is not None and cap_acc.id is not None
        fys = await ms.get_fiscal_years()
        open_fy = next(f for f in fys if f.status == "OPEN")

    async with container.journal_service_scope() as js:
        # First registration succeeds
        tx_id = await js.register_opening_balance(
            opening_date=open_fy.start_date,
            debit_balances={str(acc1.id): "10000"},
            credit_balances={str(cap_acc.id): "10000"},
        )
        assert tx_id > 0

        # Duplicate registration raises ValueError
        with pytest.raises(
            ValueError,
            match="指定日の会計年度には既に「期首残高」または「前期繰越」が登録されています",
        ):
            await js.register_opening_balance(
                opening_date=open_fy.start_date,
                debit_balances={str(acc1.id): "20000"},
                credit_balances={str(cap_acc.id): "20000"},
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "out_of_range_offset",
    [
        timedelta(days=-365 * 10),
        timedelta(days=365 * 10),
    ],
)
async def test_journal_entry_with_date_outside_open_fiscal_years_raises_value_error(
    container: Container, out_of_range_offset: timedelta
) -> None:
    """Verify add_journal_entry strictly validates entry date within active OPEN fiscal years."""
    # Arrange
    async with container.master_service_scope() as ms:
        accounts = await ms.get_accounts()
        acc1, acc2 = accounts[0], accounts[1]
        assert acc1.id is not None and acc2.id is not None

    target_date = date.today() + out_of_range_offset

    # Act & Assert
    async with container.journal_service_scope() as js:
        with pytest.raises(
            ValueError, match="指定された日付は、現在「OPEN」な会計年度の範囲外です"
        ):
            await js.add_journal_entry(
                Transaction(
                    date=target_date,
                    description="Out of range transaction",
                    lines=[
                        TransactionLine(account_id=acc1.id, debit=100, credit=0),
                        TransactionLine(account_id=acc2.id, debit=0, credit=100),
                    ],
                )
            )


# --- 3. Ledger & Financial Report Services ---
@pytest.mark.asyncio
async def test_ledger_trial_balance_and_statements(container: Container) -> None:
    """Verify trial balance compilation, general ledger running movements, and financial statements."""
    # Arrange
    async with container.master_service_scope() as ms:
        fys = await ms.get_fiscal_years()
        fy = fys[0]
        assert fy.id is not None
        accounts = await ms.get_accounts()
        first_acc_id = accounts[0].id
        assert isinstance(first_acc_id, int)
        assert first_acc_id > 0

    async with container.ledger_service_scope() as ls:
        # Act
        tb_rows = await ls.get_trial_balance(fy.id)
        df_gl = await ls.get_general_ledger(fy.id, first_acc_id)
        report = await ls.generate_financial_report(fy.id)

        # Assert
        assert len(tb_rows) == len(accounts)
        assert hasattr(df_gl, "columns")
        assert report.fiscal_year.id == fy.id
        assert report.total_assets == report.total_liabilities + report.total_equity
        assert report.operating_income == report.gross_profit - report.sga.total


# --- 4. Fiscal Year Closing & Rollover Flow ---
@pytest.mark.asyncio
async def test_fiscal_year_closing_workflow_and_boundary_checks(
    container: Container,
) -> None:
    """Verify complete period closing, net profit transfer to retained earnings, and rollover journal."""
    # Arrange
    today = date.today()
    async with container.master_service_scope() as ms:
        test_fy = await ms.save_fiscal_year(
            FiscalYear(
                name="締めテスト第99期",
                start_date=date(today.year - 3, 1, 1),
                end_date=date(today.year - 3, 12, 31),
                status="OPEN",
                period_number=99,
            )
        )
        assert test_fy.id is not None
        accs = await ms.get_accounts()
        re_acc = next(
            (a for a in accs if a.name == "繰越利益剰余金" or a.code == "3120"), None
        )
        if not re_acc:
            await ms.save_account(
                Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
            )

    async with container.fiscal_year_service_scope() as fys:
        # Act 1: Close active fiscal year
        next_fy = await fys.close_fiscal_year(test_fy.id)

        # Assert 1: New fiscal year opened and old closed
        assert isinstance(next_fy, FiscalYear)
        assert next_fy.period_number == 100
        assert next_fy.status == "OPEN"
        assert next_fy.start_date == date(today.year - 2, 1, 1)
        assert next_fy.end_date == date(today.year - 2, 12, 31)

        async with container.master_service_scope() as ms:
            closed_fy = await ms.get_fiscal_year_by_id(test_fy.id)
            assert isinstance(closed_fy, FiscalYear)
            assert closed_fy.id == test_fy.id
            assert closed_fy.status == "CLOSED"

        # Act & Assert 2: Attempting to close already closed fiscal year raises ValueError
        with pytest.raises(ValueError, match="Fiscal Year is already closed"):
            await fys.close_fiscal_year(test_fy.id)

        # Act & Assert 3: Closing nonexistent fiscal year raises ValueError
        with pytest.raises(ValueError, match=r"Fiscal Year 999999 not found"):
            await fys.close_fiscal_year(999999)


# --- 5. Invoice Cleansing & Pydantic Field Validation ---
@pytest.mark.parametrize(
    ("raw_input", "expected_invoice"),
    [
        ("  T1234567890123  ", "T1234567890123"),
        ("T1234567890123", "T1234567890123"),
        ("1234567890123", "T1234567890123"),
        ("t1234567890123", "T1234567890123"),
        ("１２３４５６７８９０１２３", "T1234567890123"),
        ("T-1234-5678-90123", "T1234567890123"),
        ("   ", None),
        ("", None),
        (None, None),
    ],
)
def test_invoice_cleansing_validator(
    raw_input: str | None, expected_invoice: str | None
) -> None:
    """Verify invoice number whitespace stripping, auto-T prepending, and strict pattern verification."""
    # Act
    cp = Counterparty(name="テスト商事", invoice_number=raw_input)

    # Assert
    assert cp.invoice_number == expected_invoice


@pytest.mark.parametrize(
    "invalid_invoice",
    [
        "123456789",  # 9 digits (insufficient)
        "T123456789",  # T + 9 digits (insufficient)
        "12345678901234",  # 14 digits (excessive)
        "ABC1234567890",  # non-numeric
    ],
)
def test_counterparty_invalid_invoice_number_raises_validation_error(
    invalid_invoice: str,
) -> None:
    """Verify Counterparty raises ValidationError when invoice_number pattern is mismatched."""
    with pytest.raises(ValidationError):
        Counterparty(name="無効インボイス商事", invoice_number=invalid_invoice)


def test_counterparty_trade_name_and_empty_string_normalization() -> None:
    """Verify Counterparty trade_name attribute and empty string to None normalization."""
    # Act
    cp = Counterparty(
        name="株式会社サンプル",
        name_kana="  ",
        trade_name="サンプルカフェ",
        description_template="   ",
    )

    # Assert
    assert cp.name == "株式会社サンプル"
    assert cp.name_kana is None
    assert cp.trade_name == "サンプルカフェ"
    assert cp.description_template is None


def test_unbalanced_transaction_raises_validation_error() -> None:
    """Verify Transaction validator rejects unbalanced debit and credit lines."""
    # Act & Assert
    with pytest.raises(ValidationError, match="Unbalanced Transaction"):
        Transaction(
            date=date.today(),
            description="Unbalanced",
            lines=[
                TransactionLine(account_id=1, debit=100, credit=0),
                TransactionLine(account_id=2, debit=0, credit=90),
            ],
        )


# --- 6. Domain Model Invariants (Decoupled from inline harnesses) ---
def test_account_type_label_and_constants() -> None:
    """Verify Account domain helper properties and default account catalog."""
    # Arrange & Act
    acc = Account(code="1110", name="現金", type=AccountType.CURRENT_ASSET)

    # Assert
    assert acc.type.label == "流動資産"
    assert len(DEFAULT_ACCOUNTS) >= 20


# --- 7. Boundary Logic & Branch Coverage Tests ---
@pytest.mark.parametrize(
    ("current_end", "expected_start", "expected_end"),
    [
        (date(2025, 3, 31), date(2025, 4, 1), date(2026, 3, 31)),
        (date(2025, 12, 31), date(2026, 1, 1), date(2026, 12, 31)),
        (
            date(2024, 2, 28),
            date(2024, 2, 29),
            date(2025, 2, 28),
        ),  # Leap year boundary branch
    ],
)
def test_compute_next_fiscal_year_dates_handles_standard_and_leap_years(
    current_end: date, expected_start: date, expected_end: date
) -> None:
    """Verify next fiscal period date calculation including leap year day 29 rollover branch."""
    # Arrange
    from app.application_services import _compute_next_fiscal_year_dates

    # Act
    start_dt, end_dt = _compute_next_fiscal_year_dates(current_end)

    # Assert
    assert start_dt == expected_start
    assert end_dt == expected_end


@pytest.mark.asyncio
async def test_master_service_fiscal_year_save_and_delete(
    container: Container,
) -> None:
    """Verify MasterService save_fiscal_year and deletion lifecycle."""
    # Arrange
    async with container.master_service_scope() as ms:
        fy_input = FiscalYear(
            name="エイリアステスト期",
            start_date=date(2030, 1, 1),
            end_date=date(2030, 12, 31),
            period_number=30,
            status="OPEN",
        )

        # Act
        created_fy = await ms.save_fiscal_year(fy_input)
        assert created_fy.id is not None
        await ms.delete_fiscal_year(created_fy.id)
        fetched_fy = await ms.get_fiscal_year_by_id(created_fy.id)

        # Assert
        assert created_fy.name == "エイリアステスト期"
        assert fetched_fy is None


@pytest.mark.asyncio
async def test_ledger_service_general_ledger_boundary_cases(
    container: Container,
) -> None:
    """Verify general ledger behavior on non-existent targets and credit-positive account types."""
    # Arrange
    async with container.master_service_scope() as ms:
        fys = await ms.get_fiscal_years()
        open_fy = next(f for f in fys if f.status == "OPEN")
        assert open_fy.id is not None
        accounts = await ms.get_accounts()
        sales_acc = next(a for a in accounts if a.type == AccountType.REVENUE)
        cash_acc = next(a for a in accounts if a.code == "1110")
        assert sales_acc.id is not None and cash_acc.id is not None

    async with container.journal_service_scope() as js:
        await js.add_journal_entry(
            Transaction(
                date=open_fy.start_date,
                description="GL信用残高テスト",
                lines=[
                    TransactionLine(account_id=cash_acc.id, debit=10000, credit=0),
                    TransactionLine(account_id=sales_acc.id, debit=0, credit=10000),
                ],
            )
        )

    async with container.ledger_service_scope() as ls:
        # Act 1: Non-existent fiscal year returns empty DataFrame
        df_empty_fy = await ls.get_general_ledger(999999, sales_acc.id)

        # Act 2: Non-existent account returns empty DataFrame
        df_empty_acc = await ls.get_general_ledger(open_fy.id, 999999)

        # Act 3: Revenue (credit-positive) general ledger running balance
        df_sales = await ls.get_general_ledger(open_fy.id, sales_acc.id)

        # Assert
        assert df_empty_fy.empty is True
        assert df_empty_acc.empty is True
        assert not df_sales.empty
        assert "残高" in df_sales.columns
        assert df_sales["残高"].iloc[-1] == 10000


@pytest.mark.asyncio
async def test_fiscal_year_closing_when_succeeding_fiscal_year_already_exists(
    container: Container,
) -> None:
    """Verify closing logic seamlessly attaches to pre-existing next fiscal year entity."""
    # Arrange
    today = date.today()
    async with container.master_service_scope() as ms:
        fy_current = await ms.save_fiscal_year(
            FiscalYear(
                name="先行テスト第80期",
                start_date=date(today.year - 5, 1, 1),
                end_date=date(today.year - 5, 12, 31),
                status="OPEN",
                period_number=80,
            )
        )
        fy_preexisting_next = await ms.save_fiscal_year(
            FiscalYear(
                name="先行テスト第81期（予約済）",
                start_date=date(today.year - 4, 1, 1),
                end_date=date(today.year - 4, 12, 31),
                status="OPEN",
                period_number=81,
            )
        )
        accs = await ms.get_accounts()
        if not any(a.name == "繰越利益剰余金" or a.code == "3120" for a in accs):
            await ms.save_account(
                Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
            )
        assert fy_current.id is not None and fy_preexisting_next.id is not None

    async with container.fiscal_year_service_scope() as fys:
        # Act
        next_fy = await fys.close_fiscal_year(fy_current.id)

        # Assert
        assert next_fy.id == fy_preexisting_next.id
        assert next_fy.period_number == 81
        assert next_fy.status == "OPEN"


# --- 6. Exhaustive Boundary and Edge Case Tests ---
@pytest.mark.parametrize(
    ("label", "expected_type"),
    [
        ("流動資産", AccountType.CURRENT_ASSET),
        ("固定資産", AccountType.FIXED_ASSET),
        ("繰延資産", AccountType.DEFERRED_ASSET),
        ("流動負債", AccountType.CURRENT_LIABILITY),
        ("固定負債", AccountType.FIXED_LIABILITY),
        ("純資産", AccountType.EQUITY),
        ("売上高", AccountType.REVENUE),
        ("売上原価", AccountType.COST_OF_SALES),
        ("販管費", AccountType.SGA),
        ("営業外収益", AccountType.NON_OPERATING_INCOME),
        ("営業外費用", AccountType.NON_OPERATING_EXPENSE),
        ("特別利益", AccountType.EXTRAORDINARY_INCOME),
        ("特別損失", AccountType.EXTRAORDINARY_LOSS),
        ("法人税等", AccountType.TAXES),
    ],
)
def test_account_type_from_label_with_valid_label_returns_correct_enum(
    label: str, expected_type: AccountType
) -> None:
    """Verify AccountType.from_label correctly resolves all Japanese category labels."""
    # Arrange & Act
    result = AccountType.from_label(label)

    # Assert
    assert result == expected_type
    assert isinstance(result, AccountType)


@pytest.mark.parametrize(
    "invalid_label",
    ["", "無効な勘定区分", "流動資産 ", "Unknown", "123"],
)
def test_account_type_from_label_with_invalid_label_raises_value_error(
    invalid_label: str,
) -> None:
    """Verify AccountType.from_label raises ValueError with descriptive message on unknown labels."""
    # Arrange & Act & Assert
    with pytest.raises(ValueError, match=f"Unknown label: {invalid_label}"):
        AccountType.from_label(invalid_label)


@pytest.mark.parametrize(
    ("raw_input", "expected_type"),
    [
        (AccountType.FIXED_LIABILITY, AccountType.FIXED_LIABILITY),
        ("固定負債", AccountType.FIXED_LIABILITY),
        ("FixedLiability", AccountType.FIXED_LIABILITY),
        ("FIXED_LIABILITY", AccountType.FIXED_LIABILITY),
        ("AccountType.FIXED_LIABILITY", AccountType.FIXED_LIABILITY),
        ("fixedliability", AccountType.FIXED_LIABILITY),
        ("流動資産", AccountType.CURRENT_ASSET),
        ("AccountType.CURRENT_ASSET", AccountType.CURRENT_ASSET),
    ],
)
def test_account_type_from_any_resolves_all_representations(
    raw_input: AccountType | str, expected_type: AccountType
) -> None:
    """Verify AccountType.from_any resolves enum instances, labels, values, names, and prefixed strings."""
    # Arrange & Act
    resolved = AccountType.from_any(raw_input)

    # Assert
    assert resolved == expected_type
    assert isinstance(resolved, AccountType)
    assert str(AccountType.FIXED_LIABILITY) == "FixedLiability"


@pytest.mark.parametrize(
    "invalid_input",
    ["", "UnknownType", "AccountType.NON_EXISTENT", 123],
)
def test_account_type_from_any_with_invalid_input_raises_value_error(
    invalid_input: object,
) -> None:
    """Verify AccountType.from_any raises ValueError on unresolvable or non-string inputs."""
    with pytest.raises(ValueError):
        AccountType.from_any(invalid_input)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("debit", "credit", "expected_amount"),
    [
        (5000, 0, 5000),
        (0, 8000, 8000),
        (1000000, 0, 1000000),
    ],
)
def test_transaction_line_amount_property_returns_debit_or_credit(
    debit: int, credit: int, expected_amount: int
) -> None:
    """Verify TransactionLine.amount property returns effective debit or credit."""
    # Arrange
    line = TransactionLine(account_id=1, debit=debit, credit=credit)

    # Act
    amount = line.amount

    # Assert
    assert amount == expected_amount
    assert isinstance(amount, int)


@pytest.mark.asyncio
async def test_journal_service_validation_raises_when_no_open_fiscal_year_exists(
    container: Container,
) -> None:
    """Verify JournalService raises ValueError when attempting to record transaction without open fiscal year."""
    # Arrange: close all fiscal years
    async with container.master_service_scope() as ms:
        fys = await ms.get_fiscal_years()
        for fy in fys:
            fy.status = "CLOSED"
            await ms.save_fiscal_year(fy)
        accounts = await ms.get_accounts()
        acc1, acc2 = accounts[0], accounts[1]
        assert acc1.id is not None and acc2.id is not None

    async with container.journal_service_scope() as js:
        tx = Transaction(
            date=date.today(),
            description="No open fiscal year test",
            lines=[
                TransactionLine(account_id=acc1.id, debit=1000, credit=0),
                TransactionLine(account_id=acc2.id, debit=0, credit=1000),
            ],
        )

        # Act & Assert
        with pytest.raises(
            ValueError, match="現在「OPEN」ステータスの会計年度が存在しません。"
        ):
            await js.add_journal_entry(tx)


@pytest.mark.asyncio
async def test_journal_service_validation_raises_when_date_outside_open_fiscal_years(
    container: Container,
) -> None:
    """Verify JournalService raises ValueError when transaction date falls outside open fiscal year range."""
    # Arrange
    async with container.master_service_scope() as ms:
        # Re-open or create an open fiscal year without overlapping existing FYs
        fys = await ms.get_fiscal_years()
        max_end = max((f.end_date for f in fys), default=date(2025, 12, 31))
        fy_start = max_end + timedelta(days=1)
        fy_end = date(fy_start.year + 1, fy_start.month, fy_start.day) - timedelta(
            days=1
        )
        fy = await ms.save_fiscal_year(
            FiscalYear(
                name="期間外検証テスト期",
                start_date=fy_start,
                end_date=fy_end,
                status="OPEN",
                period_number=99,
            )
        )
        assert isinstance(fy, FiscalYear)
        accounts = await ms.get_accounts()
        acc1, acc2 = accounts[0], accounts[1]
        assert acc1.id is not None and acc2.id is not None

    outside_date = date(2024, 1, 1)
    async with container.journal_service_scope() as js:
        tx = Transaction(
            date=outside_date,
            description="Outside range test",
            lines=[
                TransactionLine(account_id=acc1.id, debit=2000, credit=0),
                TransactionLine(account_id=acc2.id, debit=0, credit=2000),
            ],
        )

        # Act & Assert
        with pytest.raises(ValueError, match="現在「OPEN」な会計年度の範囲外です"):
            await js.add_journal_entry(tx)


@pytest.mark.asyncio
async def test_journal_service_add_journal_entry_with_evidence_persists_path(
    container: Container, tmp_path: Path
) -> None:
    """Verify add_journal_entry_with_evidence persists physical evidence and associates path with transaction."""
    # Arrange
    file_service = LocalFileService(base_dir=tmp_path)
    async with container.master_service_scope() as ms:
        fys = await ms.get_fiscal_years()
        open_fy = next(f for f in fys if f.status == "OPEN")
        accounts = await ms.get_accounts()
        acc1, acc2 = accounts[0], accounts[1]
        assert acc1.id is not None and acc2.id is not None

    evidence_payload = b"%PDF-1.4 dummy evidence binary payload"
    tx = Transaction(
        date=open_fy.start_date,
        description="証憑添付付き仕訳テスト",
        counterparty="株式会社テスト仕入先",
        lines=[
            TransactionLine(account_id=acc1.id, debit=3500, credit=0),
            TransactionLine(account_id=acc2.id, debit=0, credit=3500),
        ],
    )

    # Act
    async with container.journal_service_scope() as js:
        tx_id = await js.add_journal_entry_with_evidence(
            tx, evidence_payload, file_service
        )
        entries = await js.get_entries()
        created_tx = next(t for t in entries if t.id == tx_id)

    # Assert
    assert tx_id > 0
    assert isinstance(created_tx, Transaction)
    assert created_tx.evidence_path is not None
    assert Path(created_tx.evidence_path).exists()
    assert Path(created_tx.evidence_path).read_bytes() == evidence_payload


@pytest.mark.asyncio
async def test_journal_service_reversing_entry_workflow_rectifies_transaction(
    container: Container,
) -> None:
    """Verify reverse_journal_entry creates reversing entry that nets balance to zero without deleting historical record."""
    # Arrange
    async with container.master_service_scope() as ms:
        fys = await ms.get_fiscal_years()
        open_fy = next(f for f in fys if f.status == "OPEN")
        accounts = await ms.get_accounts()
        acc1, acc2 = accounts[0], accounts[1]
        assert acc1.id is not None and acc2.id is not None

    async with container.journal_service_scope() as js:
        tx_id = await js.add_journal_entry(
            Transaction(
                occurred_at=open_fy.start_date,
                description="訂正対象仕訳",
                lines=[
                    TransactionLine(account_id=acc1.id, debit=4000, credit=0),
                    TransactionLine(account_id=acc2.id, debit=0, credit=4000),
                ],
            )
        )

        # Direct deletion should be prohibited by Rule 1
        with pytest.raises(NotImplementedError):
            await js.delete_entry(tx_id)

        # Act: Reverse journal entry
        rev_id = await js.reverse_journal_entry(tx_id, reason="金額誤認")
        assert rev_id > 0

        # Assert: Historical record retained and reversing entry added
        all_entries = await js.get_entries()
        orig_tx = next(t for t in all_entries if t.id == tx_id)
        rev_tx = next(t for t in all_entries if t.id == rev_id)

        assert orig_tx is not None
        assert rev_tx is not None
        assert "[取消: 金額誤認]" in rev_tx.description
        assert rev_tx.reversed_transaction_id == tx_id
        assert rev_tx.occurred_at == orig_tx.occurred_at
        assert rev_tx.recorded_at is not None
        # Verify dual timestamps are set
        assert orig_tx.occurred_at == open_fy.start_date
        assert orig_tx.recorded_at is not None

        # Verify Rule 5 Anti-Double-Reversal: Reversing original transaction a second time is rejected
        with pytest.raises(ValueError, match="既に取消"):
            await js.reverse_journal_entry(tx_id, reason="二重取消テスト")

        # Verify Rule 5 Anti-Double-Reversal: Reversing the red slip itself is rejected
        with pytest.raises(ValueError, match="取消仕訳（赤伝）自体"):
            await js.reverse_journal_entry(rev_id, reason="赤伝の取消テスト")


@pytest.mark.asyncio
async def test_fiscal_year_closing_raises_error_when_retained_earnings_account_missing(
    container: Container,
) -> None:
    """Verify close_fiscal_year raises ValueError if required account 繰越利益剰余金 does not exist."""
    # Arrange
    async with container.master_service_scope() as ms:
        fy = await ms.save_fiscal_year(
            FiscalYear(
                name="利益剰余金欠落期",
                start_date=date(2018, 1, 1),
                end_date=date(2018, 12, 31),
                status="OPEN",
                period_number=18,
            )
        )
        assert fy.id is not None

    # Act & Assert
    async with container.fiscal_year_service_scope() as fys:
        fys.ledger_service.get_trial_balance = AsyncMock(return_value=[])  # type: ignore[method-assign]
        with pytest.raises(
            ValueError,
            match="期末処理に必要な必須勘定科目「繰越利益剰余金」が見つかりませんでした。",
        ):
            await fys.close_fiscal_year(fy.id)


@pytest.mark.asyncio
async def test_fiscal_year_closing_with_net_loss_records_debit_to_retained_earnings(
    container: Container,
) -> None:
    """Verify close_fiscal_year records debit entry to 繰越利益剰余金 when fiscal year operates at net loss."""
    # Arrange
    async with container.master_service_scope() as ms:
        await seed_accounts_with_service(ms.repository)
        fy = await ms.save_fiscal_year(
            FiscalYear(
                name="赤字決算テスト期",
                start_date=date(2015, 1, 1),
                end_date=date(2015, 12, 31),
                status="OPEN",
                period_number=15,
            )
        )
        assert fy.id is not None
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        expense = next(a for a in accs if a.code == "6170")
        capital = next(a for a in accs if a.code == "3110")
        assert cash.id is not None and expense.id is not None and capital.id is not None

    async with container.journal_service_scope() as js:
        # Initial capital 100,000 yen: Dr Cash 100,000, Cr Capital 100,000
        await js.add_journal_entry(
            Transaction(
                date=date(2015, 1, 1),
                description="資本金拠出",
                lines=[
                    TransactionLine(account_id=cash.id, debit=100000, credit=0),
                    TransactionLine(account_id=capital.id, debit=0, credit=100000),
                ],
            )
        )
        # Expense 30,000 yen: Dr Expense 30,000, Cr Cash 30,000 (Net Loss: 30,000 yen)
        await js.add_journal_entry(
            Transaction(
                date=date(2015, 6, 1),
                description="消耗品費支払（当期純損失発生）",
                lines=[
                    TransactionLine(account_id=expense.id, debit=30000, credit=0),
                    TransactionLine(account_id=cash.id, debit=0, credit=30000),
                ],
            )
        )

    # Act
    async with container.fiscal_year_service_scope() as fys:
        next_fy = await fys.close_fiscal_year(fy.id)

    # Assert
    assert isinstance(next_fy, FiscalYear)
    assert next_fy.status == "OPEN"
    assert next_fy.period_number == 16

    # Verify rollover entry
    async with container.journal_service_scope() as js:
        entries = await js.get_entries(
            start_date=next_fy.start_date, end_date=next_fy.start_date
        )
        rollover_tx = next(e for e in entries if e.description == "前期繰越")
        assert isinstance(rollover_tx, Transaction)
        async with container.master_service_scope() as ms:
            accs = await ms.get_accounts()
            re_acc = next(a for a in accs if a.code == "3120")
            assert re_acc.id is not None
        re_line = next(
            line for line in rollover_tx.lines if line.account_id == re_acc.id
        )
        assert re_line.debit == 30000
        assert re_line.credit == 0


@pytest.mark.asyncio
async def test_fiscal_year_closing_fails_fast_without_creating_next_fy(
    container: Container,
) -> None:
    """Verify close_fiscal_year validates retained earnings BEFORE creating next fiscal year."""
    async with container.master_service_scope() as ms:
        fys_initial = await ms.get_fiscal_years()
        fy = await ms.save_fiscal_year(
            FiscalYear(
                name="前期未作成検証期",
                start_date=date(2019, 1, 1),
                end_date=date(2019, 12, 31),
                status="OPEN",
                period_number=19,
            )
        )
        assert fy.id is not None

    async with container.fiscal_year_service_scope() as fys:
        fys.ledger_service.get_trial_balance = AsyncMock(return_value=[])  # type: ignore[method-assign]
        with pytest.raises(
            ValueError,
            match="期末処理に必要な必須勘定科目「繰越利益剰余金」が見つかりませんでした。",
        ):
            await fys.close_fiscal_year(fy.id)

    async with container.master_service_scope() as ms:
        fys_after = await ms.get_fiscal_years()
        assert len(fys_after) == len(fys_initial) + 1
        target_fy = next(f for f in fys_after if f.id == fy.id)
        assert target_fy.status == "OPEN"


@pytest.mark.asyncio
async def test_journal_add_entry_with_evidence_fails_fast_without_orphan_file(
    container: Container, tmp_path: Path
) -> None:
    """Verify invalid fiscal period date aborts BEFORE writing evidence file to disk."""
    async with container.master_service_scope() as ms:
        await seed_accounts_with_service(ms.repository)
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        sales = next(a for a in accs if a.code == "4110")
        assert cash.id is not None and sales.id is not None

    file_service = LocalFileService(base_dir=tmp_path)
    out_of_range_tx = Transaction(
        occurred_at=date(2025, 12, 31),
        description="期間外証憑テスト",
        lines=[
            TransactionLine(account_id=cash.id, debit=1000, credit=0),
            TransactionLine(account_id=sales.id, debit=0, credit=1000),
        ],
    )

    async with container.journal_service_scope() as js:
        with pytest.raises(ValueError, match="現在「OPEN」な会計年度の範囲外です"):
            await js.add_journal_entry_with_evidence(
                out_of_range_tx, b"%PDF-1.4 dummy", file_service, ".pdf"
            )

    assert list(file_service.storage_dir.rglob("*")) == []


@pytest.mark.asyncio
async def test_reverse_journal_entry_blocks_double_reversal_on_legacy_red_slip_prefix(
    container: Container,
) -> None:
    """Verify reverse_journal_entry rejects legacy red-slip prefix entries even without link ID."""
    async with container.master_service_scope() as ms:
        await seed_accounts_with_service(ms.repository)
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        sales = next(a for a in accs if a.code == "4110")
        assert cash.id is not None and sales.id is not None

    async with container.journal_service_scope() as js:
        red_id = await js.repository.add_transaction(
            Transaction(
                occurred_at=date(date.today().year, 2, 1),
                description="[取消: 旧誤入力]",
                lines=[
                    TransactionLine(account_id=sales.id, debit=500, credit=0),
                    TransactionLine(account_id=cash.id, debit=0, credit=500),
                ],
            )
        )
        await js.repository.commit()
        with pytest.raises(ValueError, match="取消仕訳（赤伝）"):
            await js.reverse_journal_entry(red_id, reason="二重取消試行")


@pytest.mark.asyncio
async def test_delete_fiscal_year_rejects_closed_or_populated_periods(
    container: Container,
) -> None:
    """Verify delete_fiscal_year blocks CLOSED periods and OPEN periods containing transactions."""
    y = date.today().year
    async with container.master_service_scope() as ms:
        await seed_accounts_with_service(ms.repository)
        fy_closed = await ms.save_fiscal_year(
            FiscalYear(
                name="確定済期",
                start_date=date(y - 2, 1, 1),
                end_date=date(y - 2, 12, 31),
                status="CLOSED",
                period_number=1,
            )
        )
        fy_open = await ms.save_fiscal_year(
            FiscalYear(
                name="仕訳あり期",
                start_date=date(y - 1, 1, 1),
                end_date=date(y - 1, 12, 31),
                status="OPEN",
                period_number=2,
            )
        )
        fy_empty = await ms.save_fiscal_year(
            FiscalYear(
                name="空の期",
                start_date=date(y + 1, 1, 1),
                end_date=date(y + 1, 12, 31),
                status="OPEN",
                period_number=3,
            )
        )
        assert (
            fy_closed.id is not None
            and fy_open.id is not None
            and fy_empty.id is not None
        )
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        sales = next(a for a in accs if a.code == "4110")
        assert cash.id is not None and sales.id is not None

    async with container.journal_service_scope() as js:
        await js.add_journal_entry(
            Transaction(
                occurred_at=date(2025, 5, 1),
                description="削除ガード検証仕訳",
                lines=[
                    TransactionLine(account_id=cash.id, debit=2000, credit=0),
                    TransactionLine(account_id=sales.id, debit=0, credit=2000),
                ],
            )
        )

    async with container.master_service_scope() as ms:
        with pytest.raises(ValueError, match="締め済みの会計年度は削除できません"):
            await ms.delete_fiscal_year(fy_closed.id)

        with pytest.raises(ValueError, match="仕訳が存在する会計年度は削除できません"):
            await ms.delete_fiscal_year(fy_open.id)

        await ms.delete_fiscal_year(fy_empty.id)
        remaining_ids = {fy.id for fy in await ms.get_fiscal_years()}
        assert fy_empty.id not in remaining_ids


@pytest.mark.asyncio
async def test_opening_balance_reregistration_after_reversal_and_deficit(
    container: Container,
) -> None:
    """Verify A-1: reversed opening balance allows re-registration and negative equity (deficit)."""
    async with container.master_service_scope() as ms:
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        re_acc = await ms.save_account(
            Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
        )
        fys = await ms.get_fiscal_years()
        fy = fys[0]
        assert cash.id is not None and re_acc.id is not None

    async with container.journal_service_scope() as js:
        op_id = await js.register_opening_balance(
            fy.start_date,
            {str(cash.id): "100000"},
            {str(re_acc.id): "100000"},
        )
        await js.reverse_journal_entry(op_id, reason="期首残高修正")
        # Re-register with negative equity (accumulated deficit):
        # Cash 50,000 + Deficit (-50,000 -> Dr 50,000) vs ... let's add Capital 100,000
    async with container.master_service_scope() as ms:
        cap_acc = await ms.save_account(
            Account(code="3110", name="資本金", type=AccountType.EQUITY)
        )
        assert cap_acc.id is not None

    async with container.journal_service_scope() as js:
        op_id2 = await js.register_opening_balance(
            fy.start_date,
            {str(cash.id): "50000"},
            {str(cap_acc.id): "100000", str(re_acc.id): "-50000"},
        )
        assert op_id2 > op_id


@pytest.mark.asyncio
async def test_close_fiscal_year_is_atomic_on_failure(
    container: Container,
) -> None:
    """Verify A-2: close_fiscal_year rolls back next FY & rollover if final save fails."""
    async with container.master_service_scope() as ms:
        await ms.save_account(
            Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
        )
        fys = await ms.get_fiscal_years()
        fy = fys[0]
        assert fy.id is not None

    async with container.fiscal_year_service_scope() as fys_svc:
        orig_save = fys_svc.master_service.save_fiscal_year
        call_count = 0

        async def flaky_save(fy: FiscalYear, *, auto_commit: bool = True) -> FiscalYear:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise RuntimeError("Simulated DB failure on close")
            return await orig_save(fy, auto_commit=auto_commit)

        fys_svc.master_service.save_fiscal_year = flaky_save  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="Simulated DB failure"):
            await fys_svc.close_fiscal_year(fy.id, next_fy_name="第2期")

    async with container.master_service_scope() as ms:
        all_fys = await ms.get_fiscal_years()
        assert len(all_fys) == 1
        assert all_fys[0].status == "OPEN"


@pytest.mark.asyncio
async def test_account_referential_integrity_and_same_period_reversal(
    container: Container,
) -> None:
    """Verify A-4 & B-1: protected 3120, used account type lock, FK refs, and same-period reversal."""
    today = date.today()
    async with container.master_service_scope() as ms:
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        sales = next(a for a in accs if a.code == "4110")
        re_acc = await ms.save_account(
            Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
        )
        unused_acc = await ms.save_account(
            Account(code="6170", name="消耗品費", type=AccountType.SGA)
        )
        assert (
            cash.id is not None
            and sales.id is not None
            and re_acc.id is not None
            and unused_acc.id is not None
        )
        await ms.save_abstract(Abstract(account_id=unused_acc.id, text="文具代"))
        with pytest.raises(ValueError, match="システム必須科目"):
            await ms.delete_account(re_acc.id)
        with pytest.raises(ValueError, match="摘要または取引先マスタで参照"):
            await ms.delete_account(unused_acc.id)

        next_fy = await ms.save_fiscal_year(
            FiscalYear(
                name="次期",
                start_date=date(today.year + 1, 1, 1),
                end_date=date(today.year + 1, 12, 31),
                status="OPEN",
                period_number=2,
            )
        )
        assert next_fy.id is not None

    async with container.journal_service_scope() as js:
        with pytest.raises(ValueError, match="存在しない勘定科目ID"):
            await js.add_journal_entry(
                Transaction(
                    occurred_at=date(today.year, 5, 1),
                    description="不正科目",
                    lines=[
                        TransactionLine(account_id=99999, debit=100, credit=0),
                        TransactionLine(account_id=sales.id, debit=0, credit=100),
                    ],
                )
            )
        tx_id = await js.add_journal_entry(
            Transaction(
                occurred_at=date(today.year, 5, 1),
                description="通常売上",
                counterparty="株式会社テスト",
                invoice_number="1234567890123",
                lines=[
                    TransactionLine(account_id=cash.id, debit=1000, credit=0),
                    TransactionLine(account_id=sales.id, debit=0, credit=1000),
                ],
            )
        )
        with pytest.raises(ValueError, match="同一の進行中会計年度内"):
            await js.reverse_journal_entry(
                tx_id, cancel_date=date(today.year + 1, 1, 10)
            )

    async with container.master_service_scope() as ms:
        with pytest.raises(ValueError, match="勘定区分は変更できません"):
            await ms.save_account(
                Account(
                    id=cash.id,
                    code=cash.code,
                    name=cash.name,
                    type=AccountType.CURRENT_LIABILITY,
                )
            )
        cps = await ms.get_counterparties()
        cp = next(c for c in cps if c.name == "株式会社テスト")
        assert cp.invoice_number == "T1234567890123"


@pytest.mark.asyncio
async def test_audit_closed_fy_cannot_reopen_or_change_dates(
    container: Container,
) -> None:
    """C-1: Verify closed fiscal years cannot be reopened or have their date bounds modified."""
    async with container.master_service_scope() as ms:
        fy = await ms.save_fiscal_year(
            FiscalYear(
                name="FY2020",
                start_date=date(2020, 1, 1),
                end_date=date(2020, 12, 31),
                status="CLOSED",
                period_number=90,
            )
        )
        assert fy.id is not None

        with pytest.raises(ValueError, match="再オープン"):
            await ms.save_fiscal_year(
                FiscalYear(
                    id=fy.id,
                    name=fy.name,
                    start_date=fy.start_date,
                    end_date=fy.end_date,
                    status="OPEN",
                    period_number=90,
                )
            )

        with pytest.raises(ValueError, match="変更できません"):
            await ms.save_fiscal_year(
                FiscalYear(
                    id=fy.id,
                    name=fy.name,
                    start_date=date(2020, 1, 1),
                    end_date=date(2020, 12, 30),
                    status="CLOSED",
                    period_number=90,
                )
            )


@pytest.mark.asyncio
async def test_audit_reverse_deleted_legacy_transaction_rejected(
    container: Container,
) -> None:
    """C-2: Verify reversing a logically-deleted legacy transaction is rejected."""
    from app.storage_repository.database import TransactionLineTable, TransactionTable

    async with container.master_service_scope() as ms:
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        sales = next(a for a in accs if a.code == "4110")
        assert cash.id is not None and sales.id is not None

    today = date.today()
    async with container.session_scope() as s:
        legacy_tx = TransactionTable(
            occurred_at=date(today.year, 5, 1),
            date=date(today.year, 5, 1),
            description="レガシー論理削除仕訳",
            is_deleted=True,
        )
        s.add(legacy_tx)
        await s.flush()
        s.add_all(
            [
                TransactionLineTable(
                    transaction_id=legacy_tx.id,
                    account_id=cash.id,
                    debit=1000,
                    credit=0,
                ),
                TransactionLineTable(
                    transaction_id=legacy_tx.id,
                    account_id=sales.id,
                    debit=0,
                    credit=1000,
                ),
            ]
        )
        await s.commit()
        legacy_id = legacy_tx.id

    async with container.journal_service_scope() as js:
        with pytest.raises(ValueError, match="論理削除済み"):
            await js.reverse_journal_entry(legacy_id)


@pytest.mark.asyncio
async def test_audit_opening_balance_rejects_pl_accounts(
    container: Container,
) -> None:
    """H-1: Verify register_opening_balance rejects P/L accounts."""
    async with container.master_service_scope() as ms:
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        sales = next(a for a in accs if a.code == "4110")
        assert cash.id is not None and sales.id is not None

    today = date.today()
    async with container.journal_service_scope() as js:
        with pytest.raises(ValueError, match="貸借対照表（B/S）科目のみ"):
            await js.register_opening_balance(
                date(today.year, 1, 1),
                {str(cash.id): "10000"},
                {str(sales.id): "10000"},
            )


@pytest.mark.asyncio
async def test_audit_transaction_date_mismatch_direct_red_slip_and_evidence_cleanup(
    container: Container, tmp_path: Path
) -> None:
    """H-2: Verify divergent dates, direct reversed_transaction_id, and evidence cleanup on failure."""
    from app.file_storage_service import LocalFileService

    with pytest.raises(ValueError, match="must match"):
        Transaction(
            occurred_at=date(2026, 1, 1),
            date=date(2026, 1, 2),
            description="日付乖離",
            lines=[
                TransactionLine(account_id=1, debit=100, credit=0),
                TransactionLine(account_id=2, debit=0, credit=100),
            ],
        )

    async with container.master_service_scope() as ms:
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        sales = next(a for a in accs if a.code == "4110")
        assert cash.id is not None and sales.id is not None

    today = date.today()
    file_service = LocalFileService(base_dir=tmp_path)
    async with container.journal_service_scope() as js:
        with pytest.raises(ValueError, match="reverse_journal_entry"):
            await js.add_journal_entry(
                Transaction(
                    occurred_at=date(today.year, 2, 1),
                    description="直接赤伝偽装",
                    reversed_transaction_id=999,
                    lines=[
                        TransactionLine(account_id=cash.id, debit=500, credit=0),
                        TransactionLine(account_id=sales.id, debit=0, credit=500),
                    ],
                )
            )

        with pytest.raises(ValueError, match="存在しない勘定科目ID"):
            await js.add_journal_entry_with_evidence(
                Transaction(
                    occurred_at=date(today.year, 2, 1),
                    description="不正科目証憑",
                    lines=[
                        TransactionLine(account_id=99999, debit=500, credit=0),
                        TransactionLine(account_id=sales.id, debit=0, credit=500),
                    ],
                ),
                b"dummy pdf",
                file_service,
            )
        assert list(file_service.storage_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_audit_protected_re_rename_duplicate_cp_and_chronological_open_fy(
    container: Container,
) -> None:
    """H-4, M-2, M-3, M-4: Verify RE rename lock, duplicate invoice ValueError, and chronological FY rules."""
    from app.domain_contracts import resolve_open_fiscal_year

    today = date.today()
    async with container.master_service_scope() as ms:
        re_acc = await ms.save_account(
            Account(code="3120", name="繰越利益剰余金", type=AccountType.EQUITY)
        )
        assert re_acc.id is not None
        with pytest.raises(ValueError, match="同時に変更することはできません"):
            await ms.save_account(
                Account(
                    id=re_acc.id,
                    code="9999",
                    name="別名称剰余金",
                    type=AccountType.EQUITY,
                )
            )

        cp1 = await ms.save_counterparty(
            Counterparty(name="取引先A", invoice_number="T1111111111111")
        )
        cp2 = await ms.save_counterparty(
            Counterparty(name="取引先B", invoice_number="T2222222222222")
        )
        assert cp1.id is not None and cp2.id is not None
        with pytest.raises(ValueError, match="既に他の取引先で使用されています"):
            await ms.save_counterparty(
                Counterparty(
                    id=cp2.id,
                    name="取引先B",
                    invoice_number="T1111111111111",
                )
            )

        await ms.save_fiscal_year(
            FiscalYear(
                name=f"FY{today.year + 1}",
                start_date=date(today.year + 1, 1, 1),
                end_date=date(today.year + 1, 12, 31),
                status="OPEN",
                period_number=2,
            )
        )
        fys = await ms.get_fiscal_years()
        resolved = resolve_open_fiscal_year(fys)
        assert resolved is not None and resolved.start_date == date(today.year, 1, 1)

        # M-4: pre-existing next FY with period_number=11 starting before fy0.end_date
        fy0 = await ms.save_fiscal_year(
            FiscalYear(
                name="FY2022",
                start_date=date(2022, 1, 1),
                end_date=date(2022, 12, 31),
                status="OPEN",
                period_number=10,
            )
        )
        await ms.save_fiscal_year(
            FiscalYear(
                name="FY2021",
                start_date=date(2021, 1, 1),
                end_date=date(2021, 12, 31),
                status="CLOSED",
                period_number=11,
            )
        )
        assert fy0.id is not None

    async with container.fiscal_year_service_scope() as fys_svc:
        with pytest.raises(ValueError, match="開始日"):
            await fys_svc.close_fiscal_year(fy0.id)


@pytest.mark.asyncio
async def test_reserved_descriptions_and_out_of_order_close_guards(
    container: Container,
) -> None:
    """Verify reserved journal descriptions are blocked and earlier OPEN FY prevents closing newer FY."""
    today = date.today()
    async with container.master_service_scope() as ms:
        await seed_accounts_with_service(ms.repository)
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        sales = next(a for a in accs if a.code == "4110")
        assert cash.id is not None and sales.id is not None
        fy_next = await ms.save_fiscal_year(
            FiscalYear(
                name=f"FY{today.year + 1}",
                start_date=date(today.year + 1, 1, 1),
                end_date=date(today.year + 1, 12, 31),
                status="OPEN",
                period_number=2,
            )
        )
        assert fy_next.id is not None

    async with container.journal_service_scope() as js:
        for bad_desc in ("前期繰越", "期首残高", "[取消: 偽装] テスト"):
            with pytest.raises(ValueError):
                await js.add_journal_entry(
                    Transaction(
                        occurred_at=date(today.year, 3, 1),
                        description=bad_desc,
                        lines=[
                            TransactionLine(account_id=cash.id, debit=100, credit=0),
                            TransactionLine(account_id=sales.id, debit=0, credit=100),
                        ],
                    )
                )

    async with container.fiscal_year_service_scope() as fys_svc:
        with pytest.raises(ValueError, match="未締め（OPEN）"):
            await fys_svc.close_fiscal_year(fy_next.id)


@pytest.mark.asyncio
async def test_repository_guards_and_seed_name_dedup(container: Container) -> None:
    """Verify seed skips renamed-code duplicates, settings getter does not write, and reverse guards deleted/red slips."""
    today = date.today()
    async with container.master_service_scope() as ms:
        await seed_accounts_with_service(ms.repository)
        accs = await ms.get_accounts()
        cash = next(a for a in accs if a.code == "1110")
        sales = next(a for a in accs if a.code == "4110")
        deposit = next(a for a in accs if a.code == "1130")
        deposit.code = "1131"
        await ms.save_account(deposit)

        await seed_accounts_with_service(ms.repository)
        after = await ms.get_accounts()
        assert sum(1 for a in after if a.name == "普通預金") == 1

        settings_obj = await ms.repository.get_system_settings()
        assert settings_obj.ai_api_key is None
        assert cash.id is not None and sales.id is not None

    async with container.journal_service_scope() as js:
        tx_id = await js.repository.add_transaction(
            Transaction(
                occurred_at=date(today.year, 4, 1),
                description="flush check",
                lines=[
                    TransactionLine(account_id=cash.id, debit=500, credit=0),
                    TransactionLine(account_id=sales.id, debit=0, credit=500),
                ],
            )
        )
        # Reading in same session before commit must succeed and include flushed lines.
        in_tx = await js.repository.get_transactions(include_relationships=True)
        matched = next(t for t in in_tx if t.id == tx_id)
        assert len(matched.lines) == 2
        assert matched.lines[0].account is not None
        await js.repository.commit()

        red_id = await js.reverse_journal_entry(tx_id, reason="テスト取消")
        with pytest.raises(ValueError, match="再度取り消すことはできません"):
            await js.repository.reverse_transaction(red_id, reason="二重")


@pytest.mark.asyncio
async def test_local_file_service_security_and_name_bounds(tmp_path: Path) -> None:
    """Verify LocalFileService blocks traversal reads/writes, normalizes empty ext, and caps long names."""
    from app.file_storage_service import LocalFileService

    outside = tmp_path / "secret.env"
    outside.write_text("SECRET=1", encoding="utf-8")
    svc = LocalFileService(base_dir=tmp_path)

    assert svc.resolve_evidence_path(str(outside)) is None
    assert svc.resolve_evidence_path("../secret.env") is None

    with pytest.raises(ValueError, match="許可されていないファイル拡張子"):
        await svc.save_evidence_for_transaction(
            b"evil", amount=100, corp_name="テスト", extension="/../../evil.txt"
        )

    saved_empty_ext = await svc.save_evidence_for_transaction(
        b"%PDF-1.4",
        date_obj=date(2026, 5, 1),
        amount=100,
        corp_name="A" * 200,
        extension="",
    )
    assert saved_empty_ext.endswith(".pdf")
    resolved = svc.resolve_evidence_path(saved_empty_ext)
    assert resolved is not None and resolved.exists()
    assert len(Path(saved_empty_ext).name) < 120
