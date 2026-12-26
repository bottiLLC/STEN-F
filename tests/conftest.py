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

from collections.abc import AsyncIterator, Iterator
from datetime import date
import os
import pytest

# Must be set before importing app.* so settings.DATABASE_URL never points to live ./data/sten_f.db.
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

from app.application_services import Container
from app.core_foundation import run_async, settings
from app.domain_contracts import Account, AccountType, Corporation
from app.storage_repository import Base, engine, init_db


@pytest.fixture(scope="session", autouse=True)
def _isolate_test_data_dirs(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Redirect persistent data directories to an isolated temporary root for the test session."""
    base = tmp_path_factory.mktemp("sten_f_test_data")
    data_dir = base / "data"
    storage_dir = data_dir / "storage"
    backup_dir = data_dir / "backups"
    logs_dir = data_dir / "logs"
    for d in (data_dir, storage_dir, backup_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)

    orig_data = settings.DATA_DIR
    orig_storage = settings.STORAGE_DIR
    orig_backup = settings.BACKUP_DIR
    orig_logs = settings.LOGS_DIR

    settings.DATA_DIR = data_dir
    settings.STORAGE_DIR = storage_dir
    settings.BACKUP_DIR = backup_dir
    settings.LOGS_DIR = logs_dir
    try:
        yield
    finally:
        settings.DATA_DIR = orig_data
        settings.STORAGE_DIR = orig_storage
        settings.BACKUP_DIR = orig_backup
        settings.LOGS_DIR = orig_logs


async def _reset_and_seed_db() -> Container:
    """Drop and recreate schema, seed default FY and core accounts."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    await init_db()

    c = Container()

    async with c.session_scope() as session:
        from app.storage_repository import FiscalYearTable

        today = date.today()
        fy_row = FiscalYearTable(
            name=f"FY{today.year}",
            start_date=date(today.year, 1, 1),
            end_date=date(today.year, 12, 31),
            status="OPEN",
            period_number=1,
        )
        session.add(fy_row)
        await session.commit()

    async with c.master_service_scope() as ms:
        await ms.save_corporation(Corporation(name="Test Corp", address="Test Address"))
        await ms.save_account(
            Account(
                code="1110",
                name="現金",
                type=AccountType.CURRENT_ASSET,
                description="Cash",
            )
        )
        await ms.save_account(
            Account(
                code="4110",
                name="売上高",
                type=AccountType.REVENUE,
                description="Sales",
            )
        )
    return c


@pytest.fixture(scope="function")
def clean_db() -> None:
    """Synchronously reset schema and seed baseline data for Streamlit AppTest tests."""
    run_async(_reset_and_seed_db())


@pytest.fixture(scope="function")
async def container() -> AsyncIterator[Container]:
    """Provide an isolated Container instance with clean schema and seed data for each test.

    Yields:
        Initialized and seeded Container instance.
    """
    yield await _reset_and_seed_db()
