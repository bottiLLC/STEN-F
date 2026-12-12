# STEN-F (Simple Tough Effective Next-generation Finance)

![Version](https://img.shields.io/badge/version-v1.2.2-1E3A8A.svg)
[![CI](https://github.com/bottiLLC/STEN-F/actions/workflows/ci.yml/badge.svg)](https://github.com/bottiLLC/STEN-F/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.14-blue.svg)
[![Streamlit](https://img.shields.io/badge/Streamlit-1.67+-FF4B4B.svg)](https://streamlit.io/)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
![Code Style: Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)
![Type Checked: mypy](https://www.mypy-lang.org/static/mypy_badge.svg)
[![Coverage](https://img.shields.io/badge/coverage-pytest--cov-green)](https://pytest.org/)

[English](#english) | [日本語](#japanese)

---

## English

### Overview
**STEN-F** is a local-first, 100% pure Python double-entry bookkeeping and financial accounting application. Built with Streamlit and modern clean architecture, it fully complies with Japanese accounting principles, the Electronic Bookkeeping Act (電帳法), and the Qualified Invoice System (インボイス制度). It features multimodal AI OCR via the Google GenAI SDK to automatically transcribe invoices/receipts directly into balanced compound journal slips.

### System Architecture
STEN-F enforces a strict Monocoque Clean Architecture isolating UI, domain contracts, and asynchronous persistence.

```mermaid
flowchart TD
    subgraph UI ["Presentation Layer (Streamlit)"]
        A["Journal Slip Entry / OCR View"]
        B["Ledgers & Trial Balance Grid"]
        C["Financial Statements (B/S & P/L)"]
        D["Backup & Restore Sidebar"]
    end

    subgraph Service ["Application Services"]
        E["Journal Entry Service"]
        F["Ledger & Financial Query Service"]
        G["Gemini AI OCR Service"]
        H["Backup Manager"]
    end

    subgraph Domain ["Domain Contracts & Invariants"]
        I["Transaction & Line Validations (Pydantic v2)"]
        J["Debit-Credit Zero Tolerance Guard"]
        K["Period Lock & Reversal Entry Rules"]
    end

    subgraph Persistence ["Persistence Layer (SQLAlchemy 2.0 Async / SQLite)"]
        L["Async Engine (aiosqlite)"]
        M[("./data/sten_f.db (Append-Only Log)")]
        N[("./data/storage/ (Attached Vouchers)")]
        O[("./data/backups/ (Atomic ZIPs)")]
    end

    A --> E
    A --> G
    B --> F
    C --> F
    D --> H
    E --> I
    E --> J
    E --> K
    E --> L
    F --> L
    L --> M
    G --> N
    H --> M
    H --> N
    H --> O
```

### Directory Structure
All runtime states, local databases, logs, and attachments are strictly isolated under `./data` relative to the project root.

```
STEN-F/
├── app/                        # Monocoque Application Packages
│   ├── ai_ocr_service/         # Gemini GenAI multimodal OCR & composite matching (client.py, matching.py)
│   ├── application_services/   # Business workflows (container.py, fiscal_year_service.py, journal_service.py, ledger_service.py, master_service.py)
│   ├── core_foundation.py      # App configuration, logging, and error handling
│   ├── domain_contracts.py     # Pydantic v2 models, entities, and validation invariants
│   ├── external_services.py    # NTA T-number lookup & external service re-exports
│   ├── file_storage_service.py # Local voucher file storage service
│   ├── pdf_report_service.py   # ReportLab B/S & P/L PDF report generation
│   ├── storage_repository/     # Async SQLAlchemy persistence (database.py, ledger_repository.py, master_repository.py)
│   └── ui/                     # Streamlit views/, design_system.py, financial_statements.py, editor.py, *_section(s).py, *_helpers.py
├── data/                       # STRICT DATA ISOLATION ROOT (Persistent state)
│   ├── backups/                # Verified atomic ZIP backup archives
│   ├── logs/                   # Rotated execution and audit logs
│   ├── storage/                # Stored receipt/invoice files (PDF, PNG, JPG)
│   └── sten_f.db               # SQLite database file (aiosqlite)
├── tests/                      # Pytest suite (unit, integration, characterization, fuzz)
├── app.py                      # Main Streamlit application entry point
├── backup_manager.py           # Independent atomic backup & verify engine
├── pyproject.toml              # Project metadata and locked dependency configuration
├── run.bat                     # Windows automated launcher script
└── start.command               # macOS automated launcher script
```

### Key Accounting Invariants
1. **Absolute Immutability**: Historical journal entries are strictly append-only. UPDATE and DELETE operations are prohibited at the engine boundary. Corrections are executed exclusively via reversing entries ("red slips").
2. **Zero-Tolerance Debit/Credit Balance**: Every journal slip must satisfy `SUM(debit_amount) == SUM(credit_amount)` using integer cents/yen (floating-point arithmetic is strictly banned).
3. **Dual-Timestamp Separation**: Maintains both business transaction date (`occurred_at`) and system audit recording timestamp (`recorded_at`).
4. **Fiscal Period Lock**: Closed periods (`CLOSED`) reject all posting attempts including reversal entries and opening balances.

### Environment Variables
Configure environment variables via `.env` or system environment:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | *(None / Required)* | Google Gemini API key for multimodal voucher OCR |
| `GEMINI_DEFAULT_MODEL` | `gemini-3.5-flash-lite` | Gemini model name used for document extraction |
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/sten_f.db` | Async SQLAlchemy SQLite connection string |
| `BACKUP_DIR` | `data/backups` | Target path for verified atomic backup ZIP archives |

### Setup & Execution

#### Prerequisites
- Python 3.14+
- [uv](https://github.com/astral-sh/uv) (recommended package manager)

#### Installation & Run
```bash
# 1. Clone repository
git clone https://github.com/bottiLLC/STEN-F.git
cd STEN-F

# 2. Sync dependencies
uv sync --all-groups

# 3. Configure environment
cp .env.sample .env
# Edit .env and supply GEMINI_API_KEY

# 4. Run test suite
uv run pytest -m "not fuzz"

# 5. Launch Application
uv run streamlit run app.py
```
*(On Windows, you can alternatively double-click `run.bat` for one-click bootstrap and launch).*

### Limits & Trade-offs
- **Single-Tenant Local Focus**: Designed as a single-organization, single-user desktop accounting tool running on local SQLite. Multi-tenant concurrent writes are out of scope.
- **Statutory Compliance Responsibility**: STEN-F provides tools supporting statutory accounting standards and E-Bookkeeping Act requirements, but legal audit and final tax reporting accuracy remain the user's responsibility.
- **AI OCR Cloud Quotas**: OCR transcription requires connectivity to Google Gemini API endpoints and depends on user API quota. Manual entry is always available as zero-dependency fallback.

### Release Notes (v1.2.2)
- **DB-Level Immutability & Concurrency Guards**: Added SQLite `BEFORE UPDATE` / `BEFORE DELETE` triggers on `transactions` and `transaction_lines`, `WAL` mode, `PRAGMA foreign_keys = ON`, `reversed_transaction_id` foreign key & partial unique index preventing double-reversal, and atomic single-transaction period-end closing (`close_fiscal_year`).
- **Hardened Accounting, Master & OCR Validation**: Enforced non-zero single-side lines, strict integer monetary parsing (`parse_strict_amount`), UTC `recorded_at` normalization, B/S-only opening balances with contra-asset/deficit support, protected retained earnings (`3120`), exact-ID OCR account resolution, and full-attribute preservation on partial updates.
- **Multi-Page PDF, Hot Backup & UI Fidelity**: Added automatic multi-page pagination with synchronized B/S columns and explicit `report_date`/audit options in PDF reports, SQLite `Connection.backup()` hot snapshots in `backup_manager.py`, compound-entry G/L aggregation, parallel-period warnings, and voucher UI state/key hygiene.

---

## 日本語

### 概要
**STEN-F**（Simple Tough Effective Next-generation Finance）は、日本の複式簿記原則、電子帳簿保存法（スキャナ保存・優良電子帳簿要件）、および適格請求書等保存方式（インボイス制度）に完全準拠した、100% Pure Python 製のローカルファースト経理・財務会計システムです。Streamlit による洗練されたインダストリアルUIを備え、Google GenAI SDK によるマルチモーダル AI OCR により、PDF・画像証憑から取引日・適格請求書発行事業者番号（T番号）・金額・勘定科目を高精度に自動抽出し、貸借一致した振替伝票へ即座に自動展開します。

### システムアーキテクチャ
UI層、ドメイン契約層、非同期永続化層が厳格に分離された Monocoque Clean Architecture を採用しています。

```mermaid
flowchart TD
    subgraph UI ["プレゼンテーション層 (Streamlit)"]
        A["振替伝票入力・AI OCR 読取画面"]
        B["総勘定元帳・合計残高試算表"]
        C["決算書 (B/S & P/L)"]
        D["バックアップ・復元サイドバー"]
    end

    subgraph Service ["アプリケーションサービス層"]
        E["伝票処理サービス (JournalEntryService)"]
        F["元帳・財務諸表集計サービス"]
        G["Gemini AI OCR サービス"]
        H["バックアップマネージャー"]
    end

    subgraph Domain ["ドメイン契約・会計不変性制約"]
        I["取引・明細バリデーション (Pydantic v2)"]
        J["貸借一致ゼロトレランス検査"]
        K["会計期間ロック・赤伝票制約"]
    end

    subgraph Persistence ["永続化層 (SQLAlchemy 2.0 Async / SQLite)"]
        L["非同期エンジン (aiosqlite)"]
        M[("./data/sten_f.db (追記限定仕訳ログ)")]
        N[("./data/storage/ (保存証憑ファイル)")]
        O[("./data/backups/ (アトミック ZIP)")]
    end

    A --> E
    A --> G
    B --> F
    C --> F
    D --> H
    E --> I
    E --> J
    E --> K
    E --> L
    F --> L
    L --> M
    G --> N
    H --> M
    H --> N
    H --> O
```

### ディレクトリ構成
すべてのデータベース、証憑ファイル、ログ、バックアップアーカイブはプロジェクトルート直下の `./data` に完全に隔離・集約されます。

```
STEN-F/
├── app/                        # アプリケーションパッケージ
│   ├── ai_ocr_service/         # Gemini GenAI マルチモーダル OCR・複合照合 (client.py, matching.py)
│   ├── application_services/   # 会計ビジネスロジック (container.py, fiscal_year_service.py, journal_service.py, ledger_service.py, master_service.py)
│   ├── core_foundation.py      # 設定管理・構造化ログ・例外定義
│   ├── domain_contracts.py     # Pydantic v2 ドメインモデル・契約・バリデータ
│   ├── external_services.py    # 国税庁T番号照合・外部サービス再エクスポート
│   ├── file_storage_service.py # ローカル証憑ファイル保存サービス
│   ├── pdf_report_service.py   # ReportLab 決算書 (B/S・P/L) PDF生成
│   ├── storage_repository/     # SQLAlchemy 2.0 Async 永続化層 (database.py, ledger_repository.py, master_repository.py)
│   └── ui/                     # Streamlit views/, design_system.py, financial_statements.py, editor.py, *_section(s).py, *_helpers.py
├── data/                       # 永続化データ絶対隔離ディレクトリ
│   ├── backups/                # testzip 検証済みアトミック ZIP バックアップ
│   ├── logs/                   # 日次ローテーション実行ログ
│   ├── storage/                # アップロード保存証憑ファイル (PDF, PNG, JPG)
│   └── sten_f.db               # SQLite データベース実体 (aiosqlite)
├── tests/                      # テストスイート (単体・結合・特性・ファズテスト)
├── app.py                      # Streamlit メインエントリポイント
├── backup_manager.py           # 独立実行可能なバックアップ・整合性検証エンジン
├── pyproject.toml              # プロジェクト構成および依存関係定義
├── run.bat                     # Windows 用自動セットアップ＆起動スクリプト
└── start.command               # macOS 用自動セットアップ＆起動スクリプト
```

### 会計コア不変性制約
1. **仕訳の完全不変性（Append-Only）**: 仕訳テーブルに対する `UPDATE` および `DELETE` の実行は厳格に禁止されています。入力誤りの訂正は、貸借を反転させた「赤伝票（反対仕訳）」の起票によってのみ行われ、完全な監査証跡が担保されます。
2. **貸借ゼロトレランス（Debit-Credit Equality）**: 金銭計算における浮動小数点数（Float）の使用を完全排除し、整数型で計算されます。`SUM(借方金額) == SUM(貸方金額)` を満たさない伝票は永続化を拒絶します。
3. **二重タイムスタンプ分離**: 取引発生日（`occurred_at`）とシステム記録日時（`recorded_at` UTC）の2軸を厳格に保持します。
4. **会計期間ロック（Fiscal Period Lock）**: 決算確定済みの締日年度（`CLOSED`）に対する仕訳起票・赤伝起票・期首残高登録はすべて遮断されます。

### 環境変数設定
`.env` ファイルまたはシステム環境変数で設定します：

| 環境変数名 | デフォルト値 | 説明 |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | *(未設定 / 必須)* | Google Gemini API キー（AI OCR 証憑読取機能に必要） |
| `GEMINI_DEFAULT_MODEL` | `gemini-3.5-flash-lite` | OCR推論に使用するデフォルト Gemini モデル識別子 |
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/sten_f.db` | 非同期 SQLAlchemy 接続文字列 |
| `BACKUP_DIR` | `data/backups` | 自動バックアップ ZIP アーカイブの出力先ディレクトリ |

### セットアップと実行方法

#### 前提要件
- Python 3.14 以上
- [uv](https://github.com/astral-sh/uv)（推奨パッケージマネージャー）

#### 手順
```bash
# 1. リポジトリのクローン
git clone https://github.com/bottiLLC/STEN-F.git
cd STEN-F

# 2. 依存関係の同期
uv sync --all-groups

# 3. 環境設定
cp .env.sample .env
# .env を編集して GEMINI_API_KEY を設定

# 4. テストの実行
uv run pytest -m "not fuzz"

# 5. アプリケーションの起動
uv run streamlit run app.py
```
*(Windows 環境では、ルートディレクトリの `run.bat` をダブルクリックするだけで環境構築とアプリ起動が全自動で完了します)*

### 制約事項とトレードオフ
- **シングルテナント排他仕様**: SQLite を基盤とした単一事業者・デスクトップ向けの設計であり、複数ユーザーからの同時書き込みトランザクションは対象外としています。
- **税務申告の利用者自己責任**: 本システムは複式簿記および電帳法・インボイス制度の要件支援を提供しますが、帳簿の適法性および確定申告書類の最終妥当性は利用者が自己の責任において確認・判断するものとします。
- **外部 API 依存とフォールバック**: AI OCR は Google Gemini API を利用するため、API の利用制限（Quota）やネットワーク切断時には手動での伝票起票へフォールバックして運用を継続できます。

### リリースノート (v1.2.2)
- **DBレベルの不変性・排他制御強化**: `transactions` / `transaction_lines` への `BEFORE UPDATE` / `BEFORE DELETE` トリガー、`WAL` モード、`PRAGMA foreign_keys = ON`、二重赤伝を防止する `reversed_transaction_id` 外部キーおよび部分一意インデックス、単一トランザクションによるアトミックな期末締め処理（`close_fiscal_year`）を実装。
- **会計・マスタ・OCR バリデーションの厳格化**: 非ゼロ片側明細チェック、厳格な整数金額パース（`parse_strict_amount`）、`recorded_at` の UTC 正規化、評価勘定・繰越欠損金対応の B/S 限定期首残高、繰越利益剰余金（`3120`）の削除・変更保護、OCR 勘定科目の厳密ID照合および部分更新時の属性保持を徹底。
- **複数ページ PDF・ホットバックアップ・UI 整合性向上**: 決算書 PDF の B/S 左右同期自動改ページと `report_date`／監査欄オプション対応、`backup_manager.py` の `sqlite3.Connection.backup()` によるホットスナップショット化、複合仕訳の総勘定元帳完全集計、並行期間警告、および伝票 UI の状態・キー同期を改善。

---
Copyright (C) 2026 合同会社ぼっち (bottiLLC). All rights reserved.
