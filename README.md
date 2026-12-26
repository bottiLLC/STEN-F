# STEN-F

![Version](https://img.shields.io/badge/version-v1.2.3-1E3A8A.svg)
[![CI](https://github.com/bottiLLC/STEN-F/actions/workflows/ci.yml/badge.svg)](https://github.com/bottiLLC/STEN-F/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.14-blue.svg)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)

ローカルファースト・100% Pure Python の複式簿記／財務会計アプリケーションです。Streamlit UI、SQLAlchemy Async（SQLite）、および Google GenAI マルチモーダル OCR を組み合わせ、電子帳簿保存法・適格請求書等保存方式（インボイス制度）に対応します。

外部 AI 連携・デバッグ用の詳細アーキテクチャ仕様書は [docs/AI_HANDOFF.md](docs/AI_HANDOFF.md) を参照してください。

## 前提環境とセットアップ

- Python `3.14` 以上（`.python-version`: `3.14`）
- [uv](https://github.com/astral-sh/uv)

```bash
git clone https://github.com/bottiLLC/STEN-F.git
cd STEN-F
uv sync --all-groups
cp .env.sample .env
# Windows: copy .env.sample .env
```

`.env` を編集し、必要に応じて `GEMINI_API_KEY` などを設定してください（API キーは画面の「マスタ・設定」からも登録・保存できます）。

## 主要環境変数

| 環境変数 | デフォルト値 | 説明 |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | *(未設定 / OCR利用時必須)* | Google Gemini API キー（DB の `system_config.ai_api_key` が設定されている場合はそちらが優先） |
| `GEMINI_DEFAULT_MODEL` | `gemini-3.5-flash-lite` | 証憑 AI OCR（通常読取）に使用する Gemini モデル識別子 |
| `GEMINI_HIGH_PRECISION_MODEL` | `gemini-helium` | 証憑 AI OCR（高精度読取）に使用する Gemini モデル識別子 |
| `DATABASE_URL` | `sqlite+aiosqlite:///data/sten_f.db` | 非同期 SQLAlchemy SQLite 接続文字列 |
| `BACKUP_DIR` | `data/backups` | 自動バックアップ ZIP の保存先ディレクトリ（`data/backup_config.json` 未設定時の既定） |
| `STEN_F_DEBUG` | *(未設定 / `false`)* | `1` / `true` / `yes` / `on` のときのみサイドバーに診断パネル（`System Diagnostic`）を表示 |

## 起動・テスト・CI コマンド

```bash
# アプリケーション起動（Windows は run.bat、macOS/Linux は start.command でも可）
uv run streamlit run app.py --server.headless false

# Lint / Format
uv run ruff check app tests backup_manager.py app.py
uv run ruff format --check app tests backup_manager.py app.py

# 型チェック (mypy strict)
uv run mypy app tests backup_manager.py
uv run mypy app.py

# テスト実行
uv run pytest -m "not fuzz"
# ファズテスト（任意）
uv run pytest -m fuzz
```

## トップレベルディレクトリ構成

```text
STEN-F/
├── app/                 # アプリ本体（UI / services / domain / repository / OCR / PDF / file storage）
├── data/                # 永続データ隔離領域（sten_f.db / storage / backups / logs / backup_config.json / .env）
├── docs/
│   └── AI_HANDOFF.md    # 外部AI向け詳細仕様・ハンドオフドキュメント
├── tests/               # pytest スイート（単体・結合・回帰・ファズテスト）
├── .github/workflows/   # GitHub Actions CI (ci.yml)
├── app.py               # Streamlit メインエントリポイント
├── backup_manager.py    # ホットバックアップ・整合性検証エンジン（SQLite backup API + testzip）
├── pyproject.toml       # 依存関係・mypy / ruff / pytest 設定
├── run.bat              # Windows 自動セットアップ＆起動スクリプト
└── start.command        # macOS / Linux 自動セットアップ＆起動スクリプト
```

## 制約事項

- SQLite ベースのシングルテナント・ローカル運用を前提としています。
- ルート `.env` が `data/.env` より優先されます。バックアップ ZIP からは `.env` を除外しますが、DB 内の設定情報（`system_config.ai_api_key` 等）は SQLite スナップショットに含まれるため保管に注意してください。
- 帳簿の適法性および最終的な税務申告内容の確認は利用者の責任となります。
- AI OCR は Google Gemini API への接続と API クオータを必要とします（未設定・オフライン時は手動起票が可能）。

---
Copyright (C) 2026 合同会社ぼっち (bottiLLC). Licensed under GPL-3.0.
