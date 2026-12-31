# ACL（AccessList）導入 本番移行手順書

本書は、FreeGroup2 に AccessList（データレベル権限制御・保護メディア配信を含む）を本番導入する際の、**バックアップ・実行順・確認項目・切り戻し手順**をまとめた運用手順書です（設計方針 v1.29 第9.1〜9.2.2節・第8.3.7節・第6.6節に基づく）。

> **重要原則**
> - **本番切り替え前に、必ず本番 DB のコピー（検証環境）で手順 1〜4 を通し確認してください。**
> - **ACL の絞り込み・差分確認・ロール確認・問題担当者の付け替えが終わるまで、一般ユーザーには公開しないでください（メンテナンス状態で管理者のみ作業します）。**

---

## 1. 事前バックアップ（必須）

移行作業に入る前に、以下を必ずすべて取得してください（どれか 1 つでも欠けると整合復旧ができなくなります）。

1. **PostgreSQL データベース**
   ```bash
   mkdir -p backups/$(date +%Y%m%d)
   docker compose exec -T db pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc > backups/$(date +%Y%m%d)/freegroup2_pre_acl.dump
   ```
2. **`protected_media`（稼働中コンテナ内ファイルの確認・退避を含む）**
   - 既存コンテナ（`web`・`cron`）にホスト側未マウントの `/app/protected_media` がある場合は、先にコンテナを止めずにホスト `./protected_media/` へ退避し、ファイル数一致を確認します（詳細はリポジトリ直下の `README.md`「すでに稼働中のサーバーへ反映する手順」を参照）。
   ```bash
   cp -a ./protected_media backups/$(date +%Y%m%d)/protected_media_bak
   ```
3. **`media`（名刺画像・OCR JSON・デバッグ画像・CSV 一時ファイル等）**
   ```bash
   cp -a ./media backups/$(date +%Y%m%d)/media_bak
   ```
4. **設定ファイル（`.env` / `docker-compose.yml` 等）と現在の Git コミット確認**
   ```bash
   git rev-parse HEAD > backups/$(date +%Y%m%d)/pre_acl_commit.txt
   ```

---

## 2. 実行手順（移行前〜公開まで）

### 手順 1：移行前（`main` DB の状態）での検査とスナップショット取得

`accounts 0029` / `0030` のマイグレーションを実行すると旧 `view_all_*` / `edit_all_*` が権限グループから外れるため、**必ず `migrate` を実行する前**に `main` の DB（検証用コピー DB、またはメンテナンス入り直後の本番 DB）に対して新コードから `--pre-migrate` を実行します。このコマンドは読み取り専用で、DB を一切変更しません。

```bash
# 例：新しいイメージ／コードを用意し、migrate を流さずにコマンドだけ実行する
docker compose run --rm --no-deps web \
  python manage.py check_acl_migration --pre-migrate --output /app/protected_media/acl_pre_snapshot.json
```

*(コンテナ外に保存する場合はホストにマウントされたディレクトリ、またはローカルパスを指定してください)*

#### 手順 1 で必ず確認すること
- **`[移行が止まる原因]` が 0 件であること**：
  1. 有効なスーパーユーザーが 1 名以上いること（0 名なら `createsuperuser` で先に作成）。
  2. 案件とキャンペーンの両方に紐づく活動がないこと（あれば移行前に `main` 側でどちらかを解除）。
  3. 作成者・実施者・案件担当者の 3 段目まで空の活動がないこと（あれば移行前に `main` 側で実施者または作成者を設定）。
  4. 作成者（`created_by`）が空のキャンペーンがないこと（あれば移行前に `main` 側で設定）。
- **`[ロールのない有効ユーザー]`**・**`[旧全件バイパス権限の保持者]`**・**`[問題のある担当者候補]`** を控えておきます。
- スナップショット JSON ファイル（`acl_pre_snapshot.json`）が保存されたことを確認します。

---

### 手順 2：コンテナ更新・DB マイグレーション・初期設定・保護領域移行

メンテナンス入り後（一般ユーザーのアクセス遮断中）に、以下を順に実行します。

```bash
# 1. 新しいコンテナを構築・起動（web 起動コマンドで migrate が自動実行される構成の場合）
docker compose up -d --build

# ※ 手動で実行する場合の順序：
# docker compose exec web python manage.py migrate
# docker compose exec web python manage.py setup_initial_acls

# 2. 5種のデフォルトリスト・既定ACL・管理者グループが揃っているか念のため冪等実行
docker compose exec web python manage.py setup_initial_acls

# 3. 既存の名刺関連画像・OCR JSON を protected_media へ移動（まず --dry-run で件数・競合確認）
docker compose exec web python manage.py migrate_cards_to_protected_media --dry-run
docker compose exec web python manage.py migrate_cards_to_protected_media

# 4. LDAP を利用している環境のみ：部署ツリー読み込み → ACL 全再計算
# docker compose exec web python manage.py import_ldap_departments
docker compose exec web python manage.py rebuild_all_access_lists
```

---

### 手順 3：ACL 設定と、導入前後の件数差分確認（一般公開前）

1. **ACL・リストの初期調整（管理者作業）**
   - スーパーユーザー（または権限を持つ管理者）でログインし、必要に応じて限定用のアクセスリスト／5リストの作成・割り当て、およびデフォルトリストの公開範囲調整を行います。
   - 手順 1 で控えた旧 `view_all_*` / `edit_all_*` / `document_admin` 保持者のうち、今後も全件または複数リストを見せる必要があるユーザーについて、対象リストの ACL に閲覧者／編集者として入っているか確認します。

2. **件数差分の確認（読み取り専用）**
   ```bash
   docker compose exec web python manage.py check_acl_migration \
     --snapshot /app/protected_media/acl_pre_snapshot.json
   ```
   - ユーザーごとに **案件・パーソン・見積書・請求書・活動・キャンペーン** の
     `今の件数 -> 導入後の件数 (-見えなくなる件数 / +新しく見える件数)` を確認します。
   - 想定外に「見えなくなる件数」が大きいユーザーがいる場合は、ACL 設定漏れとして調整し、差分がすべて説明できるまで一般公開しないでください。

---

### 手順 4：ロール未設定ユーザーと問題担当者レコードの解消

1. ブラウザで **「ユーザ管理」＞「データアクセス範囲設定」＞「担当者移行確認」**（`/owner-migration/`）を開きます。
2. **「ロール未設定の有効ユーザー（承認待ちになる対象）」** が 0 名であることを確認します。該当者がいる場合は、一般公開前に「ユーザ管理」からロールを割り当ててください（未設定のまま公開すると、そのユーザーは承認待ち画面で止まります）。
3. **「担当者に問題があるレコード一覧」**（アーカイブ済みも含む）を確認します。
   - 対象：
     - 担当者が未設定、または退職（無効）済みの案件
     - 担当者が退職済み、または作成者不明でスーパーユーザーが仮設定された見積書・請求書
     - 担当者が退職済みのキャンペーン・活動
     - 担当者が退職済みの元画像（※元画像はスーパーユーザーのみ付け替え可能）
   - 付け替えるレコードをチェックし、新しい担当者（有効ユーザー）を選んで確認画面へ進みます。
   - 確認画面で「対象外となるレコード（移行先が実効リストの編集者以上でない等）」や「先にACLに編集者を追加してください」の警告が出ないことを確認し、「担当者を付け替える」を実行します。
4. 完了後、一時ファイルである `acl_pre_snapshot.json` は機密データ整理のため必要に応じて削除してください（`protected_media` 内に置いた場合）。

---

## 3. 一般公開前の最終確認チェックリスト

- [ ] `check_acl_migration --snapshot ...` の全ユーザーの差分が説明できる。
- [ ] ロール未設定の有効な一般ユーザーが **0 名** である。
- [ ] `/owner-migration/` の要確認レコードがすべて解消されている（または意図して保留する理由が明確）。
- [ ] `python manage.py reconcile_card_images` で欠損がない。
- [ ] 管理者以外のテストアカウントでログインし、以下を確認できる：
  - 閲覧できるパーソン／案件／帳票／活動／キャンペーンが ACL どおりであること
  - コンタクト付きの名刺切り抜き画像が表示され、未認証で `/originals/<id>/image/`・`/cards/<id>/image/`・`/media/...` が開けないこと
  - 見られない相手先や元画像 OCR JSON が漏れないこと
- [ ] メンテナンス解除・一般ユーザーへの公開アナウンス。

---

## 4. 戻し方（ロールバック手順）

DB マイグレーションでは複数アプリにまたがる NOT NULL 制約・CHECK 制約・データ埋め込み・権限グループの削除を行っているため、**部分的な `migrate <app> <prev>` による巻き戻しは推奨しません。** 異常や想定外の権限差分が見つかり切り戻す場合は、**手順 1 で取得したバックアップからの完全復元**を行います。

1. **アプリ・cron コンテナを停止する**
   ```bash
   docker compose stop web cron nginx
   ```
2. **DB を移行前バックアップへ戻す**
   ```bash
   docker compose exec -T db pg_restore -U "$DB_USER" -d "$DB_NAME" --clean --if-exists < backups/<日付>/freegroup2_pre_acl.dump
   ```
   *(必要に応じて一度 `DROP SCHEMA public CASCADE; CREATE SCHEMA public;` または空 DB へリストアしてください)*
3. **`media` と `protected_media` を移行前バックアップへ戻す**
   - `migrate_cards_to_protected_media` はファイルを `./media` から `./protected_media` へ移動するため、旧バージョンのコード（`main`）に戻す前に両方ともバックアップ時点へ復元します。
   ```bash
   rm -rf ./media ./protected_media
   cp -a backups/<日付>/media_bak ./media
   cp -a backups/<日付>/protected_media_bak ./protected_media
   ```
4. **コードを移行前コミット（`main`）に戻して起動する**
   ```bash
   git checkout <pre_acl_commit>
   docker compose up -d --build
   ```
5. **復元確認**
   - 主要画面（案件一覧・名刺一覧・見積書一覧・画像表示）が開けることを確認し、移行を再計画します。
