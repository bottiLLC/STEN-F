# STEN-F AI Handoff Specification

## 1. Purpose & Runtime
- **Scope**: Local-first, single-tenant, 100% Pure Python Japanese double-entry bookkeeping app (`sten-f` v`1.2.3`, GPL-3.0). Supports Electronic Bookkeeping Act (電帳法), Qualified Invoice System (インボイス制度), and multimodal AI OCR receipt transcription.
- **Runtime & Stack** (`pyproject.toml`, `.python-version`):
  - Python `3.14` (`requires-python = ">=3.14"`), managed with `uv` (`uv.lock`).
  - Core: `streamlit>=1.67`, `sqlalchemy>=2.0.38`, `aiosqlite>=0.21.0`, `pydantic>=2.10.6`, `pydantic-settings>=2.8.0`, `structlog>=25.1.0`, `aiofiles>=24.1.0`, `reportlab>=4.3.1`, `pandas>=3.0.1`, `tenacity>=9.1.0`, `pymupdf>=1.25.0`, `google-genai>=3.8.0`, `rapidfuzz>=3.10.0`, `pillow>=10.0.0`, `sniffio>=1.3.0`.
  - Dev: `pytest>=8.3.4`, `pytest-asyncio>=0.25.3`, `mypy>=1.15.0`, `ruff>=0.9.0`, `hypothesis>=6.100.0`, `pytest-mock>=3.14.0`, `respx>=0.21.0`, `pytest-cov>=7.1.0`.
- **Entrypoints**: `app.py` (Streamlit root), `backup_manager.py` (backup engine), `run.bat` (Windows), `start.command` (macOS/Linux).
- **Commands**:
  - Run: `uv run streamlit run app.py --server.headless false`
  - CI (`.github/workflows/ci.yml`):
    - `uv run ruff check app tests backup_manager.py app.py`
    - `uv run ruff format --check app tests backup_manager.py app.py`
    - `uv run mypy app tests backup_manager.py && uv run mypy app.py`
    - `PYTHONPATH=.:app DATABASE_URL="sqlite+aiosqlite:///:memory:" GEMINI_API_KEY="dummy-key-for-ci" uv run pytest -v -m "not fuzz" --cov=app --cov=backup_manager`

## 2. Architecture & Data Flow
```mermaid
flowchart TD
    app_py["app.py"] --> design["app/ui/design_system.py"]
    app_py --> backup["backup_manager.py"]
    app_py --> j_view["app/ui/views/journal_view.py"]
    app_py --> l_view["app/ui/views/ledger_view.py"]
    app_py --> m_view["app/ui/views/master_view.py"]

    j_view --> j_entry["app/ui/journal_entry_section.py"]
    j_entry --> ocr_client["app/ai_ocr_service/client.py"]
    ocr_client --> ocr_match["app/ai_ocr_service/matching.py"]
    ocr_client --> gemini["Google Gemini API"]
    j_entry --> j_svc["app/application_services/journal_service.py"]
    j_view --> j_svc
    j_view --> file_svc["app/file_storage_service.py"]

    l_view --> l_svc["app/application_services/ledger_service.py"]
    l_view --> fs_ui["app/ui/financial_statements.py"]
    l_view --> pdf_svc["app/pdf_report_service.py"]

    m_view --> m_sec["app/ui/master_sections.py"]
    m_view --> m_cat["app/ui/master_catalog_sections.py"]
    m_sec --> m_svc["app/application_services/master_service.py"]
    m_sec --> j_svc
    m_sec --> fy_svc["app/application_services/fiscal_year_service.py"]
    m_cat --> m_svc

    app_py --> container["app/application_services/container.py"]
    container --> j_svc
    container --> l_svc
    container --> m_svc
    container --> fy_svc
    fy_svc --> m_svc
    fy_svc --> l_svc
    fy_svc --> j_svc

    j_svc --> ledger_repo["app/storage_repository/ledger_repository.py"]
    j_svc --> master_repo["app/storage_repository/master_repository.py"]
    j_svc --> file_svc
    l_svc --> ledger_repo
    m_svc --> master_repo

    ledger_repo --> db_mod["app/storage_repository/database.py"]
    master_repo --> db_mod
    db_mod --> sqlite_db[("data/sten_f.db (SQLite WAL)")]
    file_svc --> storage_dir[("data/storage/")]
    backup --> sqlite_db
    backup --> storage_dir
    backup --> backup_dir[("data/backups/")]
```

## 3. Module Boundaries & I/O Contracts
| File / Module | Responsibility | Inputs (Args / State) | Outputs / Return | Side Effects (DB / File / Session / Network) |
| :--- | :--- | :--- | :--- | :--- |
| `app.py` | Root Streamlit shell, `st.navigation`, startup seeding, sidebar org/FY status, backup UI, debug-gated diagnostic | `st.session_state["initialized"]`, `DI.get_master_service()`, `backup_manager`, `is_debug_mode_enabled()` | Renders Streamlit app | DB init/seed, `st.session_state["initialized"]`, backup file write, logs |
| `backup_manager.py` | Atomic ZIP backup of `data/` (excl. `.env`) with timed SQLite `Connection.backup()` hot snapshot & `testzip()` verify | `app_name`, `source_dir`, `target_dir`, `BACKUP_DIR`, `data/backup_config.json` | `Path` / `dict[str, str \| bool]` | Reads/writes `data/backup_config.json`, temp dir snapshot, atomic `.zip` write |
| `app/core_foundation.py` | `Settings`, `MAX_AMOUNT`, `normalize_amount`, `parse_strict_amount`, `is_debug_mode_enabled`, `redact_secrets`, structlog rotating logger, `run_async`/`run_scoped`, `DI` facade | `data/.env`, `.env`, OS env vars, coroutines | `Settings`, `int`, `bool`, `str`, coroutine result `T` | Creates `data/{storage,backups,logs}`, writes redacted JSON logs to `data/logs/app.log` + stdout |
| `app/domain_contracts.py` | Pure Pydantic v2 models (`AccountType`, `Account`, `Transaction`, `TransactionLine`, `FiscalYear`, etc.), repo ABCs, pure helpers | Raw dicts/models | Validated models, sort keys, cancelled ID sets | None (pure) |
| `app/storage_repository/database.py` | Async engine (`NullPool` for file SQLite), ORM tables, SQLite PRAGMAs, legacy migration, idempotent migrations, indexes, triggers | `settings.DATABASE_URL`, optional `target_engine` | `AsyncEngine`, `async_sessionmaker`, `None` | Migrates legacy root files to `data/`, creates tables/indexes/triggers |
| `app/storage_repository/ledger_repository.py` | Append-only journal persistence, reversal insert, T/B SQL aggregation, G/L `EXISTS` query (`SQLAlchemyLedgerRepository`) | `AsyncSession`, `Transaction`, `fiscal_year_id`, `account_id`, dates | `int` (tx id), `list[Transaction]`, `list[TrialBalanceRawRow]`, `bool` | SQLite INSERT/SELECT (UPDATE/DELETE refused) |
| `app/storage_repository/master_repository.py` | CRUD for `system_config`, `corporation`, `fiscal_years`, `accounts`, `abstracts`, `counterparties`; `seed_accounts` | `AsyncSession`, domain models, `auto_commit` | Domain models / `bool` | SQLite INSERT/UPDATE/DELETE, `init_db()` on seed |
| `app/application_services/container.py` | Session-scoped async context managers (`session_scope`, `*_service_scope`) and factories (`Container`, `container`) | `AsyncSessionLocal` | Scoped service instances | Opens/rolls back/closes `AsyncSession` |
| `app/application_services/journal_service.py` | Fiscal period lock, B/S-only opening balance, red-slip rules, evidence atomicity, counterparty auto-learning (`JournalService`) | `Transaction`, evidence bytes, `LocalFileService`, opening dicts | `int` (tx id) / `list[Transaction]` | DB inserts, saves/unlinks evidence files, auto-learns `Counterparty` |
| `app/application_services/ledger_service.py` | Projects T/B, G/L (`pd.DataFrame`, opening/rollover-first, compound-line sum), B/S & P/L `FinancialReport` (`LedgerService`) | `fiscal_year_id`, `account_id` | `list[TrialBalanceRow]`, `pd.DataFrame`, `FinancialReport` | Read-only DB queries |
| `app/application_services/master_service.py` | Master validation: unique account code/name, protected `3120`, `CLOSED`-FY account immutability, batch save/swap (`save_accounts_batch`/`save_counterparties_batch`), FY bounds/lock, unique counterparty (`MasterService`) | Domain models, `delete_ids`, `auto_commit` | Domain models / `None` | DB writes via `IMasterRepository` |
| `app/application_services/fiscal_year_service.py` | Atomic period-end close: net income, next FY resolve/create (preserving `period_number=None`), `前期繰越` to `3120`, marks current FY `CLOSED` (`FiscalYearService`) | `fiscal_year_id`, optional `next_fy_name` | Next `FiscalYear` | Single-transaction DB commit across `fiscal_years` & `transactions` |
| `app/ai_ocr_service/client.py` | PDF-to-PNG (`fitz`, tracks `pdf_page_count`), `google-genai` Interactions API (`client.interactions.create`, `store=False`, top-level `response_format` JSON schema, base64 inline image) with `tenacity` retry (3x on 429/5xx/network/`httpx` and Interactions `status_code` errors), secret-redacted errors, master matching (`GeminiOCRService`) | `file_bytes`, `file_type`, `model_id` (`gemini-3.5-flash-lite` / `gemini-helium`) | `ReceiptData` | Reads DB `system_config` + `counterparties`, HTTPS Gemini API (60s timeout), redacted logs |
| `app/ai_ocr_service/matching.py` | Pure OCR post-processing, `rapidfuzz` composite matching (threshold `75.0`), Pillow EXIF transpose + fail-fast corrupt/bomb check + resize/compress, structure validation | `ReceiptRawExtractionSchema`, `list[VendorMasterRecord]`, image bytes | `MatchScoreResult`, `ReceiptData`, `(bytes, mime)` | None (pure) |
| `app/file_storage_service.py` | Saves/resolves evidence files under `data/storage/` with traversal guard & `{YYYYMMDD}_{amount}_{corp}_{id_or_hash_uuid}.{ext}` (`LocalFileService`) | `file_bytes`, metadata, `path_str` | `str` path / `Path \| None` | Async write (`aiofiles`) under `data/storage/` |
| `app/pdf_report_service.py` | ReportLab multi-page Japanese annual report PDF (cover, synced 2-col B/S, paginated P/L, schedules, optional audit; `_fit_label_to_width` everywhere, `period_number=None` fallback) (`PDFService`) | `Corporation`, `FinancialReport`, `FiscalYear`, `report_date`, `audit_date`, `include_audit_section` | `bytes` (PDF payload) | Registers font (`MSGothic` / `HeiseiMin-W3`) |
| `app/external_services.py` | Backward-compatible re-export facade (`LocalFileService`, `PDFService`, `_sanitize_file_name`) | — | Re-exports | None |
| `app/ui/design_system.py` | STEN-F CSS tokens, destructive button helpers, sidebar log diagnostic expander, balance KPI strip | `log_path`, totals | Renders HTML/metrics | `st.session_state["_run_count"]`, reads tail of `data/logs/app.log` |
| `app/ui/editor.py` | Version-keyed `st.data_editor` wrapper with Save/Cancel bar and `clean_editor_text` NaN/NA guard | `pd.DataFrame`, `base_key`, `on_commit` | Edited `pd.DataFrame` | Mutates `{base_key}_version`, calls `on_commit` & `st.rerun()` |
| `app/ui/financial_statements.py` | Pure HTML/CSS generators + Streamlit renderers for aligned 2-col B/S and waterfall P/L | `FinancialReport \| dict`, `hide_zero` | HTML `str` / renders markdown | None |
| `app/ui/journal_helpers.py` | Pure transforms & strict validation for voucher entry and journal history views | `list[Transaction]`, `ReceiptData`, `pd.DataFrame`, account maps | Filtered lists, display rows, `Transaction` | None (pure) |
| `app/ui/journal_entry_section.py` | Step 1 evidence upload & dual-model Gemini OCR (`GEMINI_DEFAULT_MODEL` / `GEMINI_HIGH_PRECISION_MODEL`); Step 2 compound transfer voucher editor & submit | Account/abstract options, OCR `session_state` | Renders UI | Calls `DI.get_ocr_service()`, `call_journal()`, mutates OCR/form `session_state` |
| `app/ui/master_helpers.py` | Pure DataFrame builders & diff-to-`CommitPlan` translators for master editors | Domain lists, editor deltas | `pd.DataFrame`, `CommitPlan[T]` | None (pure) |
| `app/ui/master_catalog_sections.py` | Editable grids & modal batch-delete dialogs for Accounts, Counterparties, Abstracts | Master lists, account maps | Renders UI | Atomic batch save/delete via `call_master()`, mutates version/pending keys |
| `app/ui/master_sections.py` | Forms for Corporation, FY setup/closing, opening balance, AI API key / system settings | `list[FiscalYear]`, `list[Account]` | Renders UI | Calls `call_master()`, `register_opening_balance`, `close_fiscal_year` |
| `app/ui/views/journal_view.py` | Page 1 (`仕訳・記帳`): voucher/OCR entry tab & journal history tab (filter, CSV, evidence popup, red-slip) | DB via `call_master`/`call_journal` | Renders page | Calls `reverse_journal_entry`, rotates `hist_journal_editor_version`, reads evidence |
| `app/ui/views/ledger_view.py` | Page 2 (`元帳・決算`): FY selector, parallel-open warning, T/B (CSV), G/L (CSV), B/S・P/L + PDF download | DB via `call_master`, `call_ledger`, `DI.get_pdf_service()` | Renders page & downloads | Read-only DB queries, in-memory PDF/CSV |
| `app/ui/views/master_view.py` | Page 3 (`マスタ・設定`): segmented control routing across the 7 master/settings sections | DB via `call_master()` | Renders page | Delegates to `master_sections.py` & `master_catalog_sections.py` |

## 4. Data & State Schema

### SQLite PRAGMAs (`app/storage_repository/database.py` `_enable_sqlite_pragmas`)
- `PRAGMA journal_mode=WAL` (file DB only)
- `PRAGMA foreign_keys=ON`
- `PRAGMA busy_timeout=5000`

### SQLite Tables (8 tables)
| Table (ORM Class) | Key Columns & Types | Constraints / Indexes / Triggers |
| :--- | :--- | :--- |
| `accounts` (`AccountTable`) | `id` INT PK, `code` TEXT NOT NULL, `name` TEXT NOT NULL, `type` TEXT NOT NULL (`AccountType` StrEnum), `description` TEXT NULL | `UNIQUE (code)` (`uq_accounts_code`) |
| `corporation` (`CorporationTable`) | `id` INT PK, `name` TEXT NOT NULL, `address` TEXT NULL, `representative_title` TEXT NULL, `representative_name` TEXT NULL, `invoice_number` TEXT NULL (`^T[0-9]{13}$`) | PK auto-increment |
| `counterparties` (`CounterpartyTable`) | `id` INT PK, `name` TEXT NOT NULL, `name_kana` TEXT NULL, `trade_name` TEXT NULL, `invoice_number` TEXT NULL, `debit_account_id` INT NULL, `credit_account_id` INT NULL, `description_template` TEXT NULL, `tel` TEXT NULL, `tax_rate` NUMERIC(5,4) NULL | `UNIQUE (invoice_number)`, FK `debit_account_id` / `credit_account_id` -> `accounts.id` |
| `fiscal_years` (`FiscalYearTable`) | `id` INT PK, `name` TEXT NOT NULL, `start_date` DATE NOT NULL, `end_date` DATE NOT NULL, `status` TEXT DEFAULT `'OPEN'` (`OPEN`/`CLOSED`), `period_number` INT NULL | PK auto-increment |
| `abstracts` (`AbstractTable`) | `id` INT PK, `account_id` INT NOT NULL, `text` TEXT NOT NULL | FK `account_id` -> `accounts.id` |
| `transactions` (`TransactionTable`) | `id` INT PK, `occurred_at` DATE INDEX NULL, `recorded_at` TIMESTAMP NULL (UTC), `date` DATE NOT NULL (legacy alias == `occurred_at`), `description` TEXT NULL, `is_deleted` BOOL DEFAULT `0`, `deleted_at` TIMESTAMP NULL, `counterparty` TEXT NULL, `invoice_number` TEXT NULL, `evidence_path` TEXT NULL, `reversed_transaction_id` INT INDEX NULL | FK `reversed_transaction_id` -> `transactions.id`; partial unique index `uq_transactions_reversed_tx_id ON transactions (reversed_transaction_id) WHERE reversed_transaction_id IS NOT NULL AND is_deleted = 0`; triggers `trg_transactions_no_update`, `trg_transactions_no_delete` (`RAISE(ABORT, ...)`) |
| `transaction_lines` (`TransactionLineTable`) | `id` INT PK, `transaction_id` INT NOT NULL, `account_id` INT NOT NULL, `debit` INT DEFAULT `0`, `credit` INT DEFAULT `0` | FK `transaction_id` -> `transactions.id`, FK `account_id` -> `accounts.id`; `CheckConstraint` `ck_transaction_lines_single_positive_side`: `debit >= 0 AND credit >= 0 AND ((debit > 0 AND credit = 0) OR (debit = 0 AND credit > 0))`; triggers `trg_transaction_lines_no_update`, `trg_transaction_lines_no_delete` |
| `system_config` (`SystemTable`) | `id` INT PK, `ai_api_key` TEXT NULL, `backup_path` TEXT NULL | Singleton config row |

### Config / Env Keys
- `DATABASE_URL` (default: `sqlite+aiosqlite:///data/sten_f.db`; legacy `bookkeeping.db` URLs overridden to `data/sten_f.db`)
- `GEMINI_API_KEY` (aliases: `Gemini_API_KEY`, `gemini_api_key`; overridden by DB `system_config.ai_api_key` when set)
- `GEMINI_DEFAULT_MODEL` (default: `gemini-3.5-flash-lite`)
- `GEMINI_HIGH_PRECISION_MODEL` (default: `gemini-helium`)
- `BACKUP_DIR` (fallback in `backup_manager.py` when `data/backup_config.json` absent or malformed)
- `STEN_F_DEBUG` (truthy `1`/`true`/`yes`/`on` enables sidebar `System Diagnostic`; default off)
- Loaded from `data/.env` then root `.env` (`Settings.model_config`: root `.env` overrides `data/.env`). Streamlit UI config in `.streamlit/config.toml` (`127.0.0.1`, `maxUploadSize = 200`, `magicEnabled = false`).

### Persistent Files (`./data/`)
- `data/sten_f.db` (+ `-wal` / `-shm` sidecars)
- `data/storage/{YYYYMMDD}_{amount}_{corp}_{tx_id|sha256_8_uuid_8}.{ext}` (allowed: `pdf,png,jpg,jpeg,webp`)
- `data/backups/{app_name}_backup_{YYYYMMDD_HHMMSS}[_{uuid6}].zip`
- `data/backup_config.json` (`{"backup_dir": "..."}`)
- `data/logs/app.log` (RotatingFileHandler: 10MB x 5 backups, JSON lines)
- `data/.env` (mirrored from root `.env` by `migrate_legacy_data_to_data_dir`)

### `st.session_state` Keys
- `app.py`: `initialized`
- `app/ui/design_system.py`: `_run_count`
- `app/ui/journal_entry_section.py`: `ocr_result`, `ocr_bytes`, `ocr_filename`, `voucher_prefill_version`, `journal_entry_form_version`, `journal_tx_submitting`, `tx_header_abs_choice_{suffix}`, `tx_header_desc_{suffix}`
- `app/ui/views/journal_view.py`: `hist_journal_editor_version`, `hist_s_date_{fy_key_suffix}`, `hist_e_date_{fy_key_suffix}`
- `app/ui/editor.py`: `{base_key}_version`, `{base_key}_v{ver}`
- `app/ui/master_catalog_sections.py`: `editor_accounts_version`, `editor_counterparties_version`, `editor_abstracts_version`, `btn_delete_selected_accounts_pending_ids`, `btn_delete_selected_counterparties_pending_ids`, `btn_delete_selected_abstracts_pending_ids`
- `app/ui/master_sections.py`: `op_acc_{open_fy.id}_{a.id}` (FY-isolated opening balance inputs)

## 5. Design Invariants & Failure Boundaries
- **Append-Only Immutability**: SQLite `BEFORE UPDATE`/`BEFORE DELETE` triggers on `transactions` & `transaction_lines` (`database.py`) plus repo refusals in `SQLAlchemyLedgerRepository` (`update_transaction`, `delete_transaction`, `update_evidence_path`). `uq_transactions_reversed_tx_id` prevents concurrent double-reversal. `init_db` drops `trg_transactions_no_update` only when NULL backfill / `transactions` column migration is required, and unconditionally recreates all 4 triggers in `finally:` (guarding against Python sqlite3 implicit DDL commits).
- **Zero-Tolerance Integer Balance & Bounds**: `TransactionLine.validate_single_side` + `ck_transaction_lines_single_positive_side` enforce `(debit > 0) != (credit > 0)`; `Transaction.check_balance` enforces `sum(debit) == sum(credit) > 0`; `parse_strict_amount` (`core_foundation.py`) rejects floats/bools/NaN/negatives/scientific notation and enforces `MAX_AMOUNT = 999_999_999_999_999` (mirrored in `TransactionLine` `le=MAX_AMOUNT`, voucher `NumberColumn`, and opening-balance `number_input`).
- **Dual-Timestamp Separation**: `occurred_at` (business date; must match legacy `date` if both provided) vs `recorded_at` (normalized to UTC-aware in `Transaction._normalize_recorded_at_utc` & `_to_domain_transaction`).
- **Fiscal Period Lock & Atomic Closing**: `JournalService._resolve_open_fiscal_year_for_date` rejects `CLOSED`/unconfigured periods; `reverse_journal_entry` requires original and red slip in the **same** `OPEN` period and blocks reversing red slips, deleted rows, or `前期繰越` rollovers. `is_red_slip_transaction` / `identify_cancelled_transaction_ids` normalize descriptions with `.strip()`. Opening balance is B/S-only (contra-assets/deficit supported). `FiscalYearService.close_fiscal_year` preserves `period_number=None` and commits next FY + `前期繰越` (`3120` EQUITY) + `CLOSED` status in a single DB transaction.
- **Master Referential Integrity & Atomic Batch Commit**: `MasterService` protects `3120` (`繰越利益剰余金`), blocks `code`/`name`/`type` changes for any account posted in a `CLOSED` FY (`description` allowed), blocks `Account.type` change once transactions exist, blocks account deletion if referenced by `abstracts`/`counterparties`/`transaction_lines`, and enforces unique account code/name and counterparty name/invoice. `save_accounts_batch` / `save_counterparties_batch` delete first, validate final uniqueness, and apply 2-phase staging for swaps; `_execute_commit_plan` rolls back immediately on DB errors. `Account`, `Counterparty`, and `Abstract` reject whitespace-only required strings; `SystemSettings.ai_api_key` normalizes whitespace-only values to `None`.
- **Evidence Atomicity & Path Safety**: `JournalService.add_journal_entry_with_evidence` pre-validates FY/accounts before writing, generates UUID-suffixed names (`LocalFileService`), restores `transaction.evidence_path` and unlinks only its own file on DB failure. Counterparty auto-learning executes inside `session.begin_nested()` SAVEPOINT so failures never dirty the parent session. `resolve_evidence_path` enforces `is_relative_to(storage_root)`.
- **Consistent Hot Backup & Secret Hygiene**: `backup_manager.run_backup` excludes `.env`, `backup_config.json`, backup dir, and `-wal`/`-shm` sidecars; validates `backup_config.json` types/whitespace safely; snapshots `.db`/`.sqlite3` via `sqlite3.Connection.backup()` with `_SQLITE_BACKUP_TIMEOUT_SEC = 10.0`, lock pre-check, `threading.Timer` (`_interrupt_safely`), and `progress` deadline callback; verifies with `ZipFile.testzip()`; atomically replaces `.tmp` via `os.replace()`.
- **OCR Resilience & Secret Redaction**: `_call_gemini_api` invokes the Gemini Interactions API (`client.interactions.create`, `store=False`, top-level `response_format` JSON schema, reading `interaction.output_text` and inspecting `status`/`errors` when empty). `_is_gemini_api_error` / `_extract_api_error_code` handle both legacy `APIError` and Interactions SDK `status_code` errors, and `_is_retryable_ocr_error` retries transient 429/5xx errors and `httpx.TimeoutException`/`httpx.NetworkError`/`httpx.RemoteProtocolError`. `optimize_receipt_image` fails fast (`ValueError`) on `UnidentifiedImageError`/`DecompressionBombError` and always re-encodes EXIF Orientation ≠ 1 images after `exif_transpose`. `_prepare_ocr_payload_with_pages` populates `ReceiptData.pdf_page_count` so `journal_entry_section.py` warns on multi-page PDFs (page 1 only). `validate_receipt_structure` joins messages with `" | "`. `redact_secrets()` + structlog `_redact_log_event` mask API keys, Bearer tokens, `x-goog-api-key`, and `?key=` in logs and OCR error messages.
- **UI Data & State Hygiene**: `st.data_editor` numeric/text cells are sanitized via `pd.isna()`, `clean_editor_text()`, and `parse_strict_amount()`/`normalize_amount()`; `build_account_commit_plan` catches `ValidationError` on added rows (`max_chars=10`); `journal_tx_submitting` resets in `finally:` even on `BaseException`; batch-delete clears `pending_key` on error or selection divergence; widget version keys rotate after reversal/batch-delete.

## 6. Debug Checkpoints
- **Logs**: `./data/logs/app.log` (JSON lines, 10MB x 5 rotation, secret-redacted via `_redact_log_event`), tail viewable in sidebar popover via `render_system_diagnostic(settings.LOGS_DIR / "app.log")` only when `STEN_F_DEBUG` is truthy. `WindowsSocketNoiseFilter` suppresses benign Windows `WinError 10054`/pipe noise.
- **High-Risk Failure Boundaries**:
  - Sync-to-async bridge in Streamlit (`core_foundation.run_async` / `run_scoped`) + SQLAlchemy `NullPool` per-request session scoping (`Container.session_scope`).
  - Migration backfill vs immutability trigger creation ordering in `app/storage_repository/database.py:init_db`.
  - Gemini API auth/quota/JSON parsing & retryable vs non-retryable status handling in `app/ai_ocr_service/client.py:_call_gemini_api`.
  - `st.data_editor` `NaN`/`pd.NA` coercion and stale widget key rotation (`app/ui/editor.py`, `app/ui/views/journal_view.py`, `app/ui/master_catalog_sections.py`).
- **Smoke / Repro Commands**:
  - Fast suite: `uv run pytest -m "not fuzz" -q`
  - Accounting invariants: `uv run pytest tests/test_audit_remediation.py tests/test_domain_and_services.py -q`
  - Backup & storage: `uv run pytest tests/test_backup_manager.py tests/test_core_and_storage.py -q`
  - OCR & PDF: `uv run pytest tests/test_ocr_and_external.py -q`
  - Fuzz invariants: `uv run pytest -m fuzz -q`
