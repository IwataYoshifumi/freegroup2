# freegroup2

Source-available business card organizer

## Overview

FreeGroup2 is a business-support application built around business card management. Uploaded card images flow through a four-layer data model — OriginalImage → BusinessCard → Contact → Person — separating raw scans, recognized cards, normalized contact data, and consolidated people. The project is under active development: core data models are complete through v1.5, and v1.6 email-delivery features are in preparation.

OCR runs via the Claude API by default; for the external worker route (`OCR_BACKEND=worker_cowork`), the operator prompt for the worker (Cowork) is [`cards/prompts/worker_cowork_ocr_prompt.txt`](cards/prompts/worker_cowork_ocr_prompt.txt).

## Roadmap

- **v1.6**: email delivery with click tracking.
- **Future**: starting with FreeGroup2 for Sales, expanding into a groupware suite covering email delivery, project management, scheduling, and facility reservation.

## Docker 運用とデータ永続化（`protected_media`）

### 永続化対象と構成
- **`protected_media`（`./protected_media:/app/protected_media`）**: 見積書・請求書・案件・活動報告などの**添付ファイル、自社設定の会社ロゴ・角印画像**などの保護されたファイルが保存されます。
- URL から直接参照されないファイルのため、[`docker-compose.yml`](docker-compose.yml) では `web` と `cron` のみに割り当て、`nginx` には割り当てません（ブラウザから直接アクセスできない構成を維持します）。
- **別 compose ファイル利用時の注意**: サーバーごとに別の compose ファイル（`docker-compose.override.yml` や `-f` 指定の別ファイルなど）を使っている場合は、そのファイルにも `web` と `cron` 両方への `./protected_media:/app/protected_media` 割り当てを同じように反映してください。

### バックアップ
バックアップは必ず以下の **3 つをそろえて** 取得してください。どれか 1 つでも欠けるとレコードとファイル・画像の整合が失われます。
1. **データベース**（`db` コンテナ内の PostgreSQL データ）
2. **`./media`**（名刺画像・OCR 切り出し画像など公開メディア）
3. **`./protected_media`**（添付ファイル・会社ロゴ・角印など保護メディア）

### すでに稼働中のサーバーへ反映する手順（重要）

> **注意**: `./protected_media` のマウント設定を入れずに**先にコンテナを作り直すと、コンテナ内に保存されていた `protected_media` は消滅し、ファイルは元に戻せません**。必ず下の順番どおりに作業してください。

1. **コンテナを作り直す前に、コンテナ内の `protected_media` をホスト側へ退避する**
   - `web` と `cron` の両方のコンテナ内 `/app/protected_media` を確認し、ファイルが存在する場合はホスト側の `./protected_media` へコピーして写します（片方だけでなく、`web`・`cron` の両方を確認してください）。
   - `web` と `cron` の両方に同じ名前のファイルがあるときは、中身が同じか確認してから写してください。

   Linux（bash）の例:
   ```bash
   mkdir -p ./protected_media
   docker compose exec web sh -c "find /app/protected_media -type f"
   docker compose exec cron sh -c "find /app/protected_media -type f"
   docker compose cp web:/app/protected_media/. ./protected_media/
   docker compose cp cron:/app/protected_media/. ./protected_media/
   ```

   Windows（PowerShell）でフォルダーを作成する場合の例（`docker compose exec` / `docker compose cp` は同じ手順で実行）:
   ```powershell
   New-Item -ItemType Directory -Force -Path .\protected_media | Out-Null
   docker compose exec web sh -c "find /app/protected_media -type f"
   docker compose exec cron sh -c "find /app/protected_media -type f"
   docker compose cp web:/app/protected_media/. ./protected_media/
   docker compose cp cron:/app/protected_media/. ./protected_media/
   ```
2. **ファイルの数が合っていることを確認する**
   - コピー前（`web` / `cron` コンテナ内のファイル一覧・ファイル数）と、コピー後のホスト側 `./protected_media` のファイル数が一致し、取りこぼしがないことを確認します。

   Linux（bash）の例:
   ```bash
   find ./protected_media -type f | wc -l
   ```

   Windows（PowerShell）の例:
   ```powershell
   (Get-ChildItem -Path .\protected_media -Recurse -File | Measure-Object).Count
   ```
3. **新しい設定を入れてコンテナを作り直す**
   - 退避と件数確認が終わってから、`docker-compose.yml`（および別の compose ファイルを使っている場合はそちら）・`.dockerignore` の変更を取り込み、コンテナを作り直します。
   ```bash
   docker compose up -d --build
   ```
4. **画面で表示・ダウンロードを確認する**
   - ブラウザで画面にログインし、既存の**添付ファイル**と**会社ロゴ**（必要に応じて角印や PDF 出力など）が正しく開けることを確認します。

## License

FreeGroup2 is source-available software provided under the FreeGroup2 License v1.0. Internal use within your own organization is free of charge; commercial use requires registration. Modification is permitted and may be kept fully private, while redistribution is not allowed. See [`LICENSE.md`](LICENSE.md) for the full terms.

## Contributing

Contributions are accepted only from registered businesses or their affiliated persons. Before submitting a pull request, you must agree to the applicable Contributor License Agreement:

- Individual contributors: [`CLA-individual.md`](CLA-individual.md) (ICLA)
- Corporate contributors: [`CLA-corporate.md`](CLA-corporate.md) (CCLA)

See [`LICENSE.md`](LICENSE.md) for details on the license and contribution model.

## Contact

Network Tokai Co., Ltd. (株式会社ネットワーク東海)
Representative: Yoshifumi Iwata (岩田好史)
Toyota, Aichi, Japan
Website: https://www.network-tokai.jp/
