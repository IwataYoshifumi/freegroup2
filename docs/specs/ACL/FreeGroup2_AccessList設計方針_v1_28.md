# FreeGroup2 AccessList設計方針 v1.28

**本体と「履歴と経緯」**：この本体には、今のルールだけを書く。改訂履歴、第12章・第13章・第15章は、別ファイル`FreeGroup2_AccessList設計方針_v1_28_履歴と経緯.md`に移した（章の番号はそのまま）。違いがあれば本体が正しい。実装は本体だけを読めばよい。「CSVインポート（v1.7）」などの版は、FG2製品側の版を指す。

**v1.28で変えた点**：①予約配信は、送れる相手が0件なら予約できない。下書きに戻した理由は、ActionLogに残す。②部署が決まらないLDAPユーザーは、所属を空欄にする。③部署・UserGroupの削除を断る画面は、ACLの件数だけを出す。④退職には新しい仕組みを足さず、無効化が確定した後にセッションを切る。⑤古い記述と別表の書き漏れを修正。

---

# 確定ルール早見表

詳細は各節。**全件を見られる例外は、スーパーユーザーだけ**（全件バイパスの権限は廃止。第6.2節）。**レコードごとの特例は、右端の列に書いたものだけ**（owner・DealUser・Contactの作成者・帳票の作成者・活動の当事者）。それ以外は、ACLだけで判定する。データの権限（ACL）と、機能の権限（ロール）は**AND**（**閲覧も同じ**。ロールのない承認待ちの人は、承認待ち画面だけ）。編集は、さらに**編集範囲**（`edit_scope`）とAND（第3.3節）。

| 対象 | 閲覧の判定 | 編集の判定 | 例外・特例（ACLの外の経路） |
|---|---|---|---|
| 案件（Deal） | `visible_for()`／`can_view_deal()`：案件リストの閲覧者以上、**または**owner、**または**DealUser。どれも`view_deal`が要る | `can_edit_deal()`：案件リストの編集者以上 **AND** 編集範囲（owner／**「編集可」が付いたDealUser**）**AND** 機能権限 | owner・DealUser（関与者）の閲覧。作成者特例なし。スーパーユーザー |
| パーソン（Person） | パーソンリストの閲覧者以上 **AND** `view_person` | `can_edit_person()`：パーソンリストの編集者以上 **AND** 編集範囲 | スーパーユーザー |
| Contact・名刺 | Person経由（**`edit_all_contacts`と`managed_by`による制限は廃止。v1.22**。名刺の切り抜き画像はContactの見え方に従う。**元画像は別扱い**：アップロード者・owner・スーパーユーザーだけ、第8.3.3節） | `can_edit_contact()` | **作成者`created_by`の特例**（閲覧・編集。自分が作ったContact1件と、その名刺の切り抜き画像だけ）。ownerは持たない |
| 帳票（見積書・請求書） | `can_view_*`／`visible_*_for()`：連動なら**案件の判定そのまま**（`can_view_deal()`＝案件リストの閲覧者以上、またはowner、またはDealUser。第4.12.1節）、見積リストを選んでいれば**その見積リストの閲覧者以上だけ**（案件のowner・DealUserであることは効かない）、**または作成者** | 連動＝`can_edit_deal()`、見積リスト選択＝見積リストの編集者以上 **AND** 編集範囲（`creator_only`はowner） | **作成者`created_by`は閲覧だけ可、編集は不可**（後任が「複製」して作り直す）。帳票管理者のバイパスなし。スーパーユーザー |
| キャンペーン | `can_view_campaign()`／`visible_campaigns_for()`：キャンペーンリストの閲覧者以上 **AND** `view_campaign` | `can_edit_campaign()`：編集者以上 **AND** 編集範囲（`creator_only`はowner）**AND** `change_campaign`。配信の実行は、さらに`send_campaign` | スーパーユーザーのみ |
| 活動 | `can_view_activity()`／`visible_activities_for()`：連動（案件／キャンペーンのACL）または活動リストの閲覧者以上 **AND** `view_activity` | `can_edit_activity()`：実効のリストで編集者以上 **AND** 担当者（owner）・同席者・連動先のACL管理者（連動中）／活動リストの編集範囲 **AND** `change_activity` | **当事者（実施者・作成者・同席者）は閲覧だけ可、見えるのは内容と添付だけ**（案件名・金額・リンクは出さない）。社外参加者は対象外。スーパーユーザー |
| ACL自体（AccessList） | `accessible_access_list_ids()`：自分が何らかの権限を持つACL | **そのACLの管理者（`AccessListUserRole`が管理者）かつ`permissions.change_accesslist`**（v1.20で統一。第4.2.1節）。**リストに設定できるACLは、自分が管理者のものだけ** | スーパーユーザーのみ（`view_all_access_lists`は廃止） |
| 元画像（OriginalImage） | **アップロード者・owner・スーパーユーザーだけ**（第8.3.3節）。機能権限（`cards.view_originalimage`）とAND | 現owner本人・スーパーユーザー（owner変更）。内容の編集は別の機能権限 | 名刺の切り抜き画像はContactの見え方に従う。リストによる継承はしない |
| UserGroup | メンバー一覧は、そのグループのACLの**閲覧者以上**とスーパーユーザー | **そのグループのACLの管理者**とスーパーユーザー（編集・メンバー変更・削除。**機能権限は要らない**）。作成は`accounts.add_usergroup` | 第4.4節。**どれかのACLで使われているグループは削除できず、メンバーを外すときは警告**。自分が管理者から外れる操作は警告。使われているときの警告は、グループのACL管理者・スーパーユーザーにだけ |

**共通のルール**：①並び順は**先勝ち**。「未設定」で打ち消す。②**管理者の行は先頭にまとめる**（管理者グループ内の個人除外はできない）。③**管理者のいないACLは作れない**（最後の管理者の削除・退職・無効化も止める。夜間に検出して通知する）。④退職は「**引継者を指定して退職**」。付け替えるのは判定用の**owner**だけ（実施者・`created_by`は付け替えない）。⑤ownerの手動変更は、現owner本人（まだ実効の編集者以上）・リストの管理者・スーパーユーザー。⑥Personのマージでは、`person_list`を変えない。⑦案件の削除は誤登録用（止まったらアーカイブ。強制削除はスーパーユーザーのみ。帳票がある案件は、スーパーユーザーでも削除不可）。
**v1.20で足した共通のルール**：⑧**削除できるのは、そのレコードのowner（**そのリストの編集者以上であるときだけ**）、そのリストのACL管理者、スーパーユーザーだけ**。アーカイブ・解除は、そのレコードを編集できる人（**活動は、ownerとそのリストのACL管理者だけ**。第4.15節）。⑨**一覧・検索・Django Adminは、同じ`visible_*_for`**で絞る。**CSVの書き出しだけは、閲覧特例を除く「ACLのみ」**（第4.17節・第4.18節）。⑩参加者（DealUser・ActivityUser）は**社内のログインユーザーだけ**で、追加できるのはそのリストの閲覧者以上（第4.16節）。
**v1.23で足した共通のルール**：⑪**編集範囲が「作成者のみ」でも、そのリストのACL管理者は編集できる**（管理者は編集者より上。第6.2節）。⑫**デフォルトのリストは、無効化も削除もできない**（第4.10節）。⑬**ユーザーは、通常は無効化だけ**。誤って作ったものだけ、`is_staff`かつ`accounts.delete_customuser`の人が削除できる（第4.20節）。⑭**帳票のある案件は、削除せずアーカイブだけ**（第8.1.1節）。
**v1.24で足した共通のルール**：⑮**ACLの対象に「全ユーザー」を追加**。全社公開は、これで表す（第4.2節）。⑯**活動のアーカイブ・解除は、ownerとそのリストのACL管理者だけ**（第4.13.3節）。⑰**画像（元画像・切り抜き・OCRのJSON）は、認証つきで配る**（第8.3.7節）。⑱**一覧を出す画面は、ACLで絞る**（会社自体は全員が見られる。第8.9節）。
**v1.25で足した共通のルール**：⑲**UserGroupの作成は`add_usergroup`を持つ人。編集・メンバー変更・削除は、そのグループのACLの管理者とスーパーユーザーだけ**（機能権限は要らない。第4.4節）。⑳**配信リスト自体はACLの対象外**（第8.8節）。㉑**非表示は、5種類の一覧と検索・会社詳細の一覧・ホームの集計で隠す**（CSV・選択欄・詳細は隠さない。第4.11.4節）。㉒**部署は、LDAPのouから読み込む**（第6.6節）。手動の部署とローカルユーザーも併存する。**1人1部署**。
**v1.26で足した共通のルール**：㉓**閲覧にも機能権限が要る**（第8章）。㉔**夜間に、FG2にいるLDAPユーザーの存在と所属を確認する**。消えた人は無効化せず、管理者へ通知する（第4.20節・第6.6節）。㉕**ACLの行で使われているUserGroupは、削除できない**（権限レベルを問わない。第4.4節）。㉖**配信で「見られない宛先」は、キャンペーンの担当者（owner）で判定する**（第8.8節）。
**v1.27で足した共通のルール**：㉗**ロールのないログインユーザー（スーパーユーザー以外）は、承認待ち画面だけ**（第3章）。㉘**ACLの行に設定されている部署とUserGroupは、権限レベルを問わず削除できない**（第4.2.1節・第4.4節）。㉙**無効化した人のセッションは、無効化が確定した直後に切る**（第4.14節）。㉚**キャンペーンと配信の画面に出す宛先の氏名・メールアドレスは、開いた人が見られる人だけ**。件数は全体を出す（第8.8節）。

**v1.28で足した共通のルール**：㉛**部署が決まらないLDAPユーザーは、所属を空欄にする**（第6.6節）。㉜**送れる相手が0件の配信は、予約できない**（第8.8節）。

---

# 第1章 本ドキュメントの位置付け

本書は、FreeGroup2（FG2）における**データレベル権限（AccessList）**の設計方針を、たんたん（岩田好史）との議論結果としてまとめたものである。

姉妹資料：

- `FreeGroup_PHP版_アクセスリスト機構_調査結果`（ジット君による旧FreeGroup(PHP/Laravel版)のACL実装調査。`AccessListUserRoleUpdate`の再計算ロジック、`accesslistables`（morphedByMany）テーブルの実態、Group/Calendar/ReportList/TaskList/Facility（設備）の新規作成時のAccessList選択方式（v1.7訂正：v1.6まではFileを含む5モデルと記載していたが、実コードではFileは入らずFacilityが入る）（フォームでの単一選択、`sync([$request->access_list_id])`）、日報リストの「編集範囲」設定（作成者／作成者・参加者／作成者・参加者・リスト編集者全員の3択セレクトボックス、実機`freegroup.work`のスクリーンショットで確認済み）等の一次情報。v1.2はこの調査結果を反映）
- `_最終版_FreeGroup2_v1_5_0_認証_認可_LDAP_設計方針v1_5_3`（機能レベル権限・Department・UserGroup等の土台設計。本書はこれを前提とする。`is_staff`分離原則（§6.1）・Role/Group/Permission三段構造（§6）も本書の権限判定はここに従う）
- `FreeGroup2_案件管理機能_仕様書_v1_16`（Deal/Activity/Companyの現行仕様。DealUser/ActivityUserはAccessList導入後も存続する前提で設計済み）
- `FreeGroup2_インポートエクスポート機能_仕様書_v1_6`（CSVインポート機能。v1.2で新設した第8.3.6節の内容と突合が必要）
- `FreeGroup2_見積書DB_仕様書_v0_6_32`（見積書・請求書。案件がある帳票は案件の権限に従い、案件がない帳票は暫定で「作成者本人＋帳票管理者」としている（§13.1・§19）。v1.7でこの暫定ルールをACLに置き換える。突合が必要な箇所は「履歴と経緯」の第15章）
- 旧FG ACL実装の再調査結果（ジット君、2026-12。v1.7で反映。DB制約の有無、ユーザー別設定、旧FGにあってFG2にない機能の洗い出し。「履歴と経緯」の第12章・「履歴と経緯」の第13章に要点を整理）

本書は上記の資料の内容と競合しない。競合が判明した場合は個別に協議のうえ、該当資料側を改訂する。

**重要な前提の確認**：本書で扱うPerson/Contactのマージ処理は、`FreeGroup2本編仕様書_v1_6_3` §9.4.2の通り、マージド側Personに紐づく全Contactをサバイブ側Personへ**FK付け替えする**設計である。これはメール配信機能（v1.6メルマガ仕様書）で採用されている「A-1原則＝マージ時FK付け替えゼロ」とは**別の原則**であり、混同しないこと（A-1原則はDeliveryHistory等メール配信専用の6モデルにのみ適用される）。したがって`contact.person`は常に最新の生存Personを指しており、本書の各所で`get_surviving_person()`を明示的に呼び出す必要はない。

# 第2章 スコープ

## 2.1 本ドキュメントで確定する範囲

- AccessList／ACLEntry／AccessListUserRoleのモデル定義と評価ロジック
- UserGroup・DealList・PersonListの新設
- Department階層継承の扱いとgrant/revoke相当の例外処理
- 再計算トリガの設計（イベント駆動＋cronによる自己修復の役割分担）
- 案件（Deal）・活動履歴（Activity）・パーソン階層（Person/Contact/BusinessCard/OriginalImage）への適用方法
- 導入時のデフォルトリストと既存データ移行方針
- Person統合（マージ）時にPersonListが競合する場合の扱い
- **新規レコード（Deal／Person）作成時のリスト選択方式、およびリスト単位の編集範囲設定**
- **AccessList／ACLEntry／UserGroup／DealList／PersonListのCRUD画面のルート・View名・入力項目の骨格（第2.3節）**
- **見積書・請求書（quotationsアプリ）のACL対象化と、見積リストの新設（第4.12節・第8.5節）**
- **DealList／PersonList／見積リストの無効化（第4.10節）、ユーザー別の表示設定（色・非表示、v1.7で追加、第4.11節）、ACL詳細画面の展開結果・使用先一覧（第2.3.1.1節）、「全員は閲覧・一部は編集」の表現とひな形（第5.4節）**

- **LDAPの組織（ou）を読み込んで部署に反映する仕組み（第6.6節。ACL実装の最初の段階で作る）**
## 2.2 引き続き含まないもの（次フェーズ送り）

| 項目 | 理由 |
|---|---|
| 制限閲覧者（freeBusyReader。一覧でタイトルだけ見える） | **今回は入れない**。理由：旧FGでも仕様が未完で、入れると全部の画面に「タイトルだけ見せる」分岐が要る。**将来、主な一覧6つ（案件・パーソン・見積書・請求書・キャンペーン・活動）だけで追加する** |
| UI画面の具体的なデザイン（レイアウト・配色・ワイヤーフレーム） | HIG・app.css/app.js v3.1.1準拠を前提とするが、画面デザイン自体は別途。**ルート・View名・入力項目の骨格自体は第2.3節でスコープに含めた** |
| ACLEntry並び順の操作性強化（ドラッグ&ドロップ等） | 初期リリースは素朴な入れ替えUI（第2.3節No.9）で足りると判断。操作性向上は次フェーズ |
| `Department.descendants()`のmptt/treebeard/CTEへの置換 | 現時点では不要と判断（第7章参照）。将来の規模拡大時に再検討 |
| Personの「参加者」概念の新設 | v1.2で旧FGの3段階編集範囲設定を検討したが、Personには参加者に相当する概念がないため2段階（作成者のみ／リスト編集者全員）に簡略化して確定。DealUserに相当する新モデルは導入しない |
| ユーザー別の「表示名」 | 旧FGのユーザー別設定にはあったが、v1.7の表示設定は最小項目（色・非表示）に絞るため見送り。将来対応（第4.11.7節） |
| LDAPユーザーの一括取り込み・自動の退職処理、手で親部署を設定する画面 | ouの読み込みで取り込むのは部署だけ。ユーザーは今まで通りログインのときに作る。夜間の確認は、**すでにFG2にいるLDAPユーザー**の所属の更新と通知だけで、無効化はしない（第6.6節） |
| 旧FGの機能のうち作らないもの | ユーザー作成時の本人用ACL・リストの自動生成、Googleカレンダー同期、人数列（`num_*`）、個人別の編集範囲の初期値・新規作成の停止、「全社公開」というリストの種別（経緯は「履歴と経緯」の第12.3節） |
| 配信リストのACL | 配信リストは全社で共有する宛先名簿のため、機能権限だけで管理する（第8.8節） |

## 2.3 UI画面・ルート一覧

データモデル・評価ロジックだけでは運用を開始できない（AccessList／ACLEntry／UserGroup／DealList／PersonListを実際に作成・編集する画面がなければ、Step 1〜3を実装しても初日から使えない）ため、CRUD画面のルート・View名・入力項目の骨格を本節で確定する。画面のレイアウト・配色等の具体的デザインはHIG・app.css/app.js v3.1.1準拠を前提に別途行う（第2.2節）。

### 2.3.1 AccessList管理系（新規画面）

| No. | ルート | メソッド | View名 | 備考 |
|---|---|---|---|---|
| 1 | `/access-lists/` | GET | AccessListListView | 一覧 |
| 2 | `/access-lists/create/` | GET/POST | AccessListCreateView | 名前・説明。**v1.7で「ひな形」選択を追加**（第5.4節。ひな形を選ぶとACLEntryが事前入力された状態で作成される） |
| 3 | `/access-lists/<uuid:pk>/` | GET | AccessListDetailView | ACLEntry一覧を表示するメイン画面。並び順（第5.1節）通りに表示すること。**v1.7で「ユーザーの権限リスト（展開結果）」「使用先一覧」の2区画を追加**（下記2.3.1.1） |
| 4 | `/access-lists/<uuid:pk>/update/` | GET/POST | AccessListUpdateView | 名前・説明編集 |
| 5 | `/access-lists/<uuid:pk>/delete/` | POST | AccessListDeleteView | DealList／PersonList／見積リスト／キャンペーンリスト／活動リスト（v1.7で見積リスト、v1.13でキャンペーンリスト・活動リスト）からPROTECT参照されている間は削除不可（画面上でエラーメッセージ表示） |
| 6 | `/access-lists/<uuid:pk>/entries/create/` | GET/POST | ACLEntryCreateView | 対象（個人／部署／UserGroup／全ユーザー）・権限レベル・並び順の追加 |
| 7 | `/access-lists/<uuid:pk>/entries/<uuid:entry_pk>/update/` | GET/POST | ACLEntryUpdateView | |
| 8 | `/access-lists/<uuid:pk>/entries/<uuid:entry_pk>/delete/` | POST | ACLEntryDeleteView | |
| 9 | `/access-lists/<uuid:pk>/entries/reorder/` | POST（AJAX） | ACLEntryReorderView | 並び順の入れ替え。第5.1節「先勝ちルール」の要であり、誤操作時の影響が大きいため、保存前の確認表示を設けること |

**影響するリストの表示**：ACLの行を保存する確認画面に、**そのACLを使っているリストの名前**を出す（第2.3.1.1節の使用先一覧と同じ絞り方）。1つのACLを複数のリストが共有するため（既定ACLは5種類のリストで共有。第9.1節）。

#### 2.3.1.1 ACL詳細画面に追加する2区画

旧FGのACL詳細画面にあり、v1.6までのFG2に無かった2区画を、AccessListDetailView（No.3）に追加する。新しいルートは作らない。

**(1) ユーザーの権限リスト（展開結果）**

- AccessListUserRole（第4.3節）を読み、そのACLで実際に権限を持つユーザーを一覧する。列は「ユーザー名・所属部署・権限レベル（管理者／編集者／閲覧者）」。
- 「未設定」で打ち消された人、どの行にも該当しない人、退職者は、キャッシュに行がないため載らない（＝権限なし、第4.2節・第5.1節）。
- 表示のために再計算は行わない（キャッシュをそのまま読む）。ずれが疑われるときは`rebuild_all_access_lists`（第6.3節）で再構築する。
- 人数が多いため、ページ分割・氏名検索・権限レベルの絞り込みを設ける。
- 目的：先勝ちの並び順（第5.1節）や「未設定」による打ち消し（第5.3節）が、意図どおりの人に効いているかを、設定した人が目で確認できるようにする（第5.1節の「並び順ミスの事故防止」への対策）。
- 将来対応：各ユーザーについて「どの行で権限が決まったか」の表示（AccessListUserRoleには決定元の行を持たないため、v1.7では扱わない）。
- 見られる人：**そのACLの閲覧者以上（閲覧者・編集者・管理者）**。だれが対象かを、全員が分かるようにするため。**`permissions.change_accesslist`だけを持つ人は、そのACLに権限がなければ見られない**（スーパーユーザーは見られる）。

**(2) 使用先一覧**

- そのAccessListを参照しているDealList／PersonList／見積リスト／キャンペーンリスト／活動リスト（`deal_lists`／`person_lists`／`quotation_lists`／`campaign_lists`／`activity_lists`、第4.7節。v1.18で後ろの2つを追加）を一覧する。列は「種別・名前・無効かどうか（第4.10節）」。
- 「見えてはいけないものを見せない」方針（第6.2節）に従い、名前を表示するのは閲覧権限（`accessible_*_list_ids()`）のあるリストだけとし、それ以外は「閲覧権限のないリスト N件」と件数のみ示す（現案、「履歴と経緯」の第15章）。
- AccessListが削除できない理由（No.5：PROTECT参照）を、画面上で確認できるようにする。

### 2.3.2 UserGroup管理系（新規画面）

| No. | ルート | メソッド | View名 | 備考 |
|---|---|---|---|---|
| 10 | `/user-groups/` | GET | UserGroupListView | ログインしていれば開ける。並ぶのは、**自分がそのグループのACLの閲覧者以上のグループだけ**（スーパーユーザーは全件） |
| 11 | `/user-groups/create/` | GET/POST | UserGroupCreateView | `accounts.add_usergroup`を持つ人だけ。ACLは、自分が管理者のものから選ぶ。**新しい専用ACLを同時に作れるのは、`permissions.add_accesslist`も持つ人だけ** |
| 12 | `/user-groups/<uuid:pk>/` | GET | UserGroupDetailView | メンバー一覧（そのグループのACLの**閲覧者以上**に見せる）。**どれかのACLで使われているときは、「N件のACLで使われています」と、ACL名・権限レベルの一覧を出す**。**見る人が閲覧できないACLは、名前を出さず「閲覧権限のないACL N件」と件数だけ**（見せる相手は、**そのグループのACLの管理者**とスーパーユーザーだけ） |
| 13 | `/user-groups/<uuid:pk>/update/` | GET/POST | UserGroupUpdateView | そのグループのACLの管理者・スーパーユーザーだけ。同じ警告を出す。**グループのACLの差し替えも、ここで行う（自分が管理者のACLだけ選べる）** |
| 14 | `/user-groups/<uuid:pk>/delete/` | POST | UserGroupDeleteView | そのグループのACLの管理者・スーパーユーザーだけ。機能権限は要らない。**どれかのACLの行で使われている間は、削除を拒否**し、「このグループはN件のACLで使われているため、削除できません」と件数だけを出す（誰にでも同じ文） |
| 15 | `/user-groups/<uuid:pk>/add-member/` | POST（AJAX） | UserGroupAddMemberView | そのグループのACLの管理者・スーパーユーザーだけ。管理者の行で使われているグループへの追加は、**確認画面に同じ警告を出す** |
| 16 | `/user-groups/<uuid:pk>/remove-member/` | POST（AJAX） | UserGroupRemoveMemberView | 同上。**どれかのACLで使われているグループから外すときは、ACL名と権限レベルを出して警告する**（閲覧できないACLは件数だけ）。最後の管理者を外す操作は拒否（第4.2.1節）。**自分がこのグループのACLの管理者でなくなる操作（自分を外す、グループのACLの管理者の行から自分が抜けるなど）は、実行前に警告し、確認を求める**（必須。旧FGと同じ）。以上、No.13〜16は機能権限を使わない |

**画面上の注意書き**：第4.4節の運用上の注意（UserGroupはDepartment異動と自動連動しない）を、UserGroup編集画面に注意書きとして表示すること。

### 2.3.3 DealList／PersonList管理系（新規画面）

| No. | ルート | メソッド | View名 | 備考 |
|---|---|---|---|---|
| 17 | `/deal-lists/` | GET | DealListListView | |
| 18 | `/deal-lists/create/` | GET/POST | DealListCreateView | 名前・説明・アクセスリスト選択・編集範囲選択（3択）。**アクセスリストの選択肢は、自分が管理者のACLだけ**（`AccessListService.administrable_access_list_ids(user)`。第6.2節。v1.23。リストを作る人は、そのACLの管理者でもあるはず、という決定。閲覧だけできるACLは選べない） |
| 19 | `/deal-lists/<uuid:pk>/update/` | GET/POST | DealListUpdateView | 同上（選択肢は自分が管理者のACLだけ。**開けるのは、そのリストのACL管理者とスーパーユーザーだけ**（下記））。**変更・無効化・削除は、そのリストのACL管理者かつ機能権限**（第4.10節） |
| 20 | `/deal-lists/<uuid:pk>/delete/` | POST | DealListDeleteView | 所属Dealが存在する間はPROTECTにより削除不可 |
| 21 | `/person-lists/` | GET | PersonListListView | |
| 22 | `/person-lists/create/` | GET/POST | PersonListCreateView | 名前・説明・アクセスリスト選択・編集範囲選択（2択）。**アクセスリストの選択肢は、自分が管理者のACLだけ（同上）** |
| 23 | `/person-lists/<uuid:pk>/update/` | GET/POST | PersonListUpdateView | 同上（選択肢は自分が管理者のACLだけ。**開けるのは、そのリストのACL管理者とスーパーユーザーだけ**（下記））。**変更・無効化・削除は、そのリストのACL管理者かつ機能権限** |
| 24 | `/person-lists/<uuid:pk>/delete/` | POST | PersonListDeleteView | 所属Personが存在する間はPROTECTにより削除不可 |

**Update画面を開ける人**：リストの変更画面（DealListUpdateView・PersonListUpdateViewなど、5リスト共通）は、**そのリストのACL管理者（かつ`change_*`の機能権限）とスーパーユーザーだけ**が開ける。それ以外は**403**とする。開ける人は、現在のACLの管理者なので、現在値は必ず`administrable_access_list_ids(user)`の選択肢に含まれる。v1.6〜v1.25の「アクセスリスト欄だけ読み取り専用にして、他の項目は保存できる」扱いは、**廃止**した（管理者でない人が、名前や編集範囲を変えられてしまうため）。

### 2.3.4 既存画面への項目追加（新規ルートではない）

| 対象画面 | 追加内容 | 関連節 |
|---|---|---|
| Deal作成画面 | `deal_list`選択を必須項目として追加。選択肢は`editable_deal_list_ids(user)`で絞り込む | 第4.5節 |
| 会社詳細 | コンタクト・案件・活動は、ACLと閲覧の機能権限で見えるものだけ。非表示のリストは除き、「非表示のリストも含める」で解除 | 第8.9節・第4.11.4節 |
| 配信リストの画面・配信の送信前の確認画面 | 配信リストの画面は「あなたが見られない宛先が○件あります」、送信前の確認画面は「担当者が見られない宛先が○件」 | 第8.8節 |
| ACL詳細画面 | 手動の再計算ボタン（1件は、そのACLの管理者。全件は、スーパーユーザー）。ルートは実装時に決める | 第6.5節 |
| 承認待ち画面 | ロールのないログインユーザーは、この画面とログアウトなどだけ | 第3章 |
| ContactCreateView（名刺なしでのPerson新規作成） | `person_list`選択を必須項目として追加。選択肢は`editable_person_list_ids(user)`で絞り込む | 第4.6節 |
| OriginalImageUploadView（名刺画像アップロード） | `person_list`選択を必須項目として追加 | 第8.3.5節 |
| CSVインポート画面（`FreeGroup2_インポートエクスポート機能_仕様書_v1_6`側、v1.7で実装予定） | インポート実行前に`person_list`選択ステップを追加し、当該回の新規作成分全件に適用 | 第8.3.6節 |
| DuplicateCandidateGroupUpdateView（マージレビュー画面）と、マージ実行の確認画面 | 両PersonのPersonList・編集範囲設定が異なる場合の警告表示を追加（リストは変えない）。**リストが異なるときは、実行前に「見えるようになる人・見えなくなる人」の確認画面を挟む**（帳票の選び直しの確認画面と同じ作り）。**確認済みの印は、実行時に差分を計算し直して検証する**。取り消し（Undo）の実行前にも、逆向きの確認画面を出す | 第10.1節 |
| Deal／Personの一覧・詳細画面（管理者限定の付け替え操作） | 既存Deal／Personが属するDealList／PersonListを付け替える専用機能を新設（一般ユーザー向け編集画面とは別立て） | 第4.5節・第4.6節 |
| DealList／PersonList／見積リスト／キャンペーンリスト／活動リストの管理一覧（No.17・21・35・39・43、v1.7で追加） | 既定では無効リストを除いて表示し、「無効も含める」で解除できる。リスト名に本人の表示色（第4.11節）を反映する | 第4.10節・第4.11節 |
| 案件一覧・パーソン一覧・検索画面 | 本人が「非表示」にしたリストの案件・パーソンを既定では除き、「非表示のリストも含める」で解除できる。権限判定は変えない | 第4.11節 |
| 見積書・請求書の作成ウィザード・作成／編集画面（見積書DB仕様書側の画面） | **「アクセス権（見積リスト）」の選択欄**を設ける。案件がある帳票：初期値は「案件と同じアクセス権（案件に連動）」で、そのほかの選択肢は、自分が編集者以上の見積リスト（`editable_quotation_list_ids(user)`）。案件がない帳票：必須で、「案件に連動」の選択肢は出さず、初期値も置かない（複製・請求書作成の初期値は第4.12.4節）。「案件に連動」へ戻す操作も同じ欄で行う | 第4.12節 |
| 帳票（見積書・請求書）の詳細画面 | アクセス権の表示：「案件に連動（案件リスト名）」または「見積リスト：名前」。**見積リストを選んだ案件ありの帳票には「案件と別のアクセス権です」の帯**を出す。ACLと担当者・作成者のずれの帯（第8.6節）も出す。選び直し・連動へ戻す操作は、**案件を編集できる人であり、かつその帳票を編集できる人（確定後は「確定」権限も要る）だけ**（第4.12.4節）。アーカイブ済みは不可 | 第4.12節・第8.6節 |
| 見積リストの選び直し・連動へ戻すの確認画面 | 実行前に「案件を見られる人のうち、この帳票を見られなくなる人」と「案件を見られないが、この帳票を新たに見られるようになる人」を一覧で見せ、確認してから実行する（実行ボタンはこの画面にだけ置く） | 第4.12.4節 |
| 案件の詳細画面 | ownerが案件リストで権限を失っているとき、帯で知らせる（判定は変えない） | 第8.6節 |
| 案件・キャンペーンの削除の確認画面（案件管理機能仕様書・メール配信仕様書側の画面） | 種類別の件数、関連データ（活動など）を一緒に消すかの選択、**消さないときの移し先の活動リストの選択**。削除権限のない活動があるときは止め、「アーカイブしてください」と案内する。**強制削除ボタンは、スーパーユーザーにだけ出す**。帳票がある案件は、スーパーユーザーにも削除ボタンを出さない | 第8.1.1節 |
| ownerの手動変更（案件・活動・帳票・キャンペーンの詳細画面） | 「担当者を変更」。**現ownerの本人、リストの管理者、スーパーユーザーにだけ**出す。移譲先は、そのリストの実効の編集者以上の有効なユーザー | 第4.14.1節 |
| 帳票の作成者特例の集計 | **画面は作らず、管理コマンド**（名前は仮：`report_creator_visible_documents`）で、特例だけで見えている帳票を、ユーザーごとに一覧・集計する。**出力：帳票・案件・リスト・作成者・見えている理由**。管理者が実行する | 第8.5節 |
| 帳票の一覧 | 実効のリスト（連動なら案件リスト、見積リストを選んでいればその見積リスト）の本人の表示色・「非表示」を反映する（「非表示のリストも含める」で解除） | 第4.11節 |
| Deal作成・Person作成・OriginalImageアップロード・CSVインポートのリスト選択 | 選択肢から無効リストを除く（新規ルートなし。すでに`editable_*_list_ids()`で絞っているため、そこに無効の除外が加わるだけ） | 第4.10節 |

### 2.3.5 無効化・有効化の画面（v1.9で整理、仮）

DealList・PersonList・見積リスト・キャンペーンリスト・活動リストの**5リスト**の無効化・有効化（第4.10節）。この表のNo.25〜30は最初の3リスト（案件・パーソン・見積）の分で、キャンペーンリスト・活動リストの分は**第2.3.8節のNo.47〜50**。いずれもPOST専用で、HIGに沿い確認を挟み、ActionLogに記録する（第4.9節）。

| No. | ルート | メソッド | View名 | 備考 |
|---|---|---|---|---|
| 25 | `/deal-lists/<uuid:pk>/disable/` | POST | DealListDisableView | 無効化。`deals.change_deallist`保有者**かつ、そのリストのACL管理者**（またはスーパーユーザー） |
| 26 | `/deal-lists/<uuid:pk>/enable/` | POST | DealListEnableView | 有効に戻す。同上（機能権限かつ、そのリストのACL管理者、またはスーパーユーザー） |
| 27 | `/person-lists/<uuid:pk>/disable/` | POST | PersonListDisableView | 無効化。`persons.change_personlist`保有者**かつ、そのリストのACL管理者**（またはスーパーユーザー） |
| 28 | `/person-lists/<uuid:pk>/enable/` | POST | PersonListEnableView | 有効に戻す。同上（機能権限かつ、そのリストのACL管理者、またはスーパーユーザー） |
| 29 | `/quotation-lists/<uuid:pk>/disable/` | POST | QuotationListDisableView | 無効化。`quotations.change_quotationlist`保有者**かつ、そのリストのACL管理者**（またはスーパーユーザー） |
| 30 | `/quotation-lists/<uuid:pk>/enable/` | POST | QuotationListEnableView | 有効に戻す。同上（機能権限かつ、そのリストのACL管理者、またはスーパーユーザー） |

### 2.3.6 ユーザー別表示設定の画面（v1.9で整理、仮）

| No. | ルート | メソッド | View名 | 備考 |
|---|---|---|---|---|
| 31 | `/list-prefs/` | GET | ListPrefIndexView | 自分用の表示設定の一覧。本人が閲覧できる**5リスト**（案件・パーソン・見積・キャンペーン・活動）だけを、色の見本と「非表示」の状態つきで並べる。個別の編集画面は、この表のNo.32〜34と、第2.3.8節のNo.51・52 |
| 32 | `/list-prefs/deal-lists/<uuid:list_pk>/` | GET/POST | DealListPreferenceUpdateView | 背景色・文字色・非表示の編集。本人の分だけ。ログインしていれば機能レベル権限は不要 |
| 33 | `/list-prefs/person-lists/<uuid:list_pk>/` | GET/POST | PersonListPreferenceUpdateView | 同上（パーソンリスト） |
| 34 | `/list-prefs/quotation-lists/<uuid:list_pk>/` | GET/POST | QuotationListPreferenceUpdateView | 同上（見積リスト） |

### 2.3.7 見積リスト管理系（v1.9で整理、仮）

DealList／PersonListの管理画面（第2.3.3節）と同じ作りとする。アクセスリストの選択肢の絞り込み（`administrable_access_list_ids(user)`。自分が管理者のACLだけ）と、Update画面を開ける人（第2.3.3節）も、そのまま適用する。無効化・有効化は第2.3.5節（No.29・30）。

| No. | ルート | メソッド | View名 | 備考 |
|---|---|---|---|---|
| 35 | `/quotation-lists/` | GET | QuotationListListView | 既定では無効を除く。「無効も含める」で表示。リスト名に本人の表示色（第4.11節）を反映する |
| 36 | `/quotation-lists/create/` | GET/POST | QuotationListCreateView | 名前・説明・アクセスリスト選択・編集範囲選択（2択） |
| 37 | `/quotation-lists/<uuid:pk>/update/` | GET/POST | QuotationListUpdateView | 同上 |
| 38 | `/quotation-lists/<uuid:pk>/delete/` | POST | QuotationListDeleteView | 所属する帳票（見積書・請求書）がある間はPROTECTにより削除不可 |

ルートは仮で、実装時にFG2の既存URL規約に合わせて確定する。これでルートは、v1.4の24本から38本になる（v1.13で、第2.3.8節の追加により52本に更新した）。

### 2.3.8 キャンペーンリスト・活動リストの管理系、無効化、表示設定（仮）

DealList／見積リストの管理画面（第2.3.3節・第2.3.7節）と同じ作りとする。アクセスリストの選択肢の絞り込みと、Update画面を開ける人の決まりも、そのまま適用する。

| No. | ルート | メソッド | View名 | 備考 |
|---|---|---|---|---|
| 39 | `/campaign-lists/` | GET | CampaignListListView | 既定では無効を除く。リスト名に本人の表示色を反映する |
| 40 | `/campaign-lists/create/` | GET/POST | CampaignListCreateView | 名前・説明・アクセスリスト選択・編集範囲選択（2択） |
| 41 | `/campaign-lists/<uuid:pk>/update/` | GET/POST | CampaignListUpdateView | 同上 |
| 42 | `/campaign-lists/<uuid:pk>/delete/` | POST | CampaignListDeleteView | 所属するキャンペーンがある間はPROTECTにより削除不可。削除は`mailings.delete_campaignlist`保有者かつ、そのリストのACL管理者（またはスーパーユーザー） |
| 43 | `/activity-lists/` | GET | ActivityListListView | 同上（活動リスト） |
| 44 | `/activity-lists/create/` | GET/POST | ActivityListCreateView | 編集範囲は3択 |
| 45 | `/activity-lists/<uuid:pk>/update/` | GET/POST | ActivityListUpdateView | 同上 |
| 46 | `/activity-lists/<uuid:pk>/delete/` | POST | ActivityListDeleteView | 所属する活動がある間は削除不可。削除は`activities.delete_activitylist`保有者かつ、そのリストのACL管理者（またはスーパーユーザー） |
| 47 | `/campaign-lists/<uuid:pk>/disable/` | POST | CampaignListDisableView | 無効化。`mailings.change_campaignlist`保有者**かつ、そのキャンペーンリストのACL管理者**（またはスーパーユーザー） |
| 48 | `/campaign-lists/<uuid:pk>/enable/` | POST | CampaignListEnableView | 有効に戻す。同上（機能権限かつ、そのリストのACL管理者、またはスーパーユーザー） |
| 49 | `/activity-lists/<uuid:pk>/disable/` | POST | ActivityListDisableView | 無効化。`activities.change_activitylist`保有者**かつ、その活動リストのACL管理者**（またはスーパーユーザー） |
| 50 | `/activity-lists/<uuid:pk>/enable/` | POST | ActivityListEnableView | 有効に戻す。同上（機能権限かつ、そのリストのACL管理者、またはスーパーユーザー） |
| 51 | `/list-prefs/campaign-lists/<uuid:list_pk>/` | GET/POST | CampaignListPreferenceUpdateView | 背景色・文字色・非表示（本人の分だけ）。自分用の表示設定の一覧（No.31）にも並べる |
| 52 | `/list-prefs/activity-lists/<uuid:list_pk>/` | GET/POST | ActivityListPreferenceUpdateView | 同上（活動リスト） |

ルートは仮で、実装時にFG2の既存URL規約に合わせて確定する。これでルートは、38本から52本になる（v1.13で更新）。

**v1.21での統一（5リストすべて）**：案件・パーソン・見積・キャンペーン・活動の各リストの管理画面（第2.3.3節・第2.3.5節・第2.3.7節・本節）で、**新設（Create）は、機能権限`add_*`だけ**で足りる。**変更（Update）・無効化・有効化・削除（Delete）は、機能権限（`change_*`・`delete_*`）かつ、そのリストのACL管理者（またはスーパーユーザー）**が必要である。機能権限は、新グループ`list_admin`にまとめて配る（第3.4節）。

---

# 第3章 概念モデル・用語定義

FG2の権限は「機能レベル権限」と「データレベル権限」の2層構造である。

```
[機能レベル権限] ← Role + PermissionSet（Django標準Permission/Group）
  例：「案件を編集する機能」が使えるか

[データレベル権限] ← AccessList
  例：「この案件（Deal）」を見れる・編集できるか
```

両方を満たして初めて、特定のレコードを編集できる（AND条件）。

**閲覧も同じAND**：レコードを見るには、ACLに加えて、**閲覧の機能権限**（`view_deal`・`view_person`・`view_contact`・`view_activity`など）が要る。LDAPで初めてログインした承認待ちの人（ロールなし）は、有効なユーザーなので「全ユーザー」の行には入るが、機能権限がないため、レコードは何も見えない（使えるのは承認待ち画面だけ）。

**承認待ちの人（ロールなし）の扱い**：**ログイン中で、ロールがなく、スーパーユーザーでもない人は、承認待ち画面だけ**を使える。画面には「**管理者に連絡してください**」と表示する。画面ごとに権限を足すのではなく、**ミドルウェアで一律に止める**（今の二段階認証の強制`TwoFactorEnforcementMiddleware`と同じ作り）。通すのは、承認待ち画面（**新しく作る**）、ログアウト（管理画面側も）、二段階認証の登録、パスワードの変更・再設定、静的ファイル、公開ページ（見積の`/q/`、配信停止、クリック計測など、ログインなしで使う画面）。二段階認証が必須の人は、登録が先。LDAPの初回ログインの人だけでなく、ロールを外した人や、ロールのないローカルユーザーも同じ（手でGroupだけ付けた人も止まるので、導入前にロールを付ける）。`createsuperuser`で作った人はロールがないため、スーパーユーザーは止めない。これまで開けた会社一覧・会社詳細も、開けなくなる。

**v1.2での追加**：データレベル権限のうち「編集」については、さらに**リスト単位の編集範囲設定**（第4.5節・第4.6節、第6.2節）による絞り込みが加わる。これは第3.3節の権限レベル（管理者／編集者／閲覧者）とは別軸であり、「編集者」権限を持っていても、編集範囲設定が「作成者のみ」であれば、作成者本人（owner）とリストのACL管理者以外は編集できない（AND条件でさらに絞られる）。

```
[機能レベル権限] AND [データレベル権限：権限レベル] AND [データレベル権限：編集範囲]
  → この3つをすべて満たして初めて編集できる
```

## 3.1 用語

本書では、アクセス権の単位となるものを**「リスト」**で統一する（案件リスト・パーソンリスト・見積リスト。v1.8）。「コンテナ」は、旧FGの説明など総称の説明語としてだけ使う。

| 用語 | 説明 |
|---|---|
| AccessList | 権限の集合を表す独立したエンティティ。名前・説明を持つ。複数のリストやUserGroupから参照され、使い回される |
| ACLEntry | AccessList内の1行。対象（個人／Department／UserGroup／全ユーザー）と権限レベル、評価順序（order）を持つ |
| AccessListUserRole | ACLEntryを展開して確定した「ユーザーごとの最終的な権限レベル」を保持するフラット化キャッシュ |
| UserGroup | 業務管理者が手動で作る横断グループ（LDAP由来のLdapGroupとは別物）。ACLEntryの対象種別の1つ。グループ自身のACLを持つ（第4.4節） |
| DealList | 案件（Deal）を入れるリスト（案件リスト）。1つのAccessListをFKで参照する。編集範囲設定を持つ |
| PersonList | パーソン（Person）を入れるリスト（パーソンリスト）。1つのAccessListをFKで参照する。旧称「BusinessCardList」から改称（名刺を持たないPersonが存在するため）。編集範囲設定を持つ |
| 見積リスト（v1.7） | 見積書・請求書を入れるリスト。1つのAccessListをFKで参照する。請求書も同じリストを使う。案件がない帳票は必ずこれを選び、案件がある帳票は、既定では持たず案件の案件リストに連動する（ACLを分けたいときだけ選ぶ、第4.12節、v1.8） |
| キャンペーンリスト | 配信キャンペーンを入れるリスト。1つのAccessListをFKで参照する。キャンペーンは作成時に必ず1つ選ぶ（第4.13節）。編集範囲は2段階 |
| 活動リスト | 活動を入れるリスト。1つのAccessListをFKで参照する。案件にもキャンペーンにも紐づかない活動は必ず1つ選ぶ。案件・キャンペーンに紐づく活動は、既定では持たず、それらのACLに連動する（第4.13節）。編集範囲は3段階 |
| 無効（v1.7） | DealList／PersonList／見積リスト／キャンペーンリスト／活動リストが持つフラグ。新規作成の選択肢と管理一覧から退けるが、中の案件・パーソン・帳票は従来どおり読める（第4.10節）。旧FGの「新規作成停止（not_use）」に近い（中身も編集できなくなる旧FGの「無効化（disabled）」とは違う） |
| ユーザー別表示設定（v1.7） | ユーザーごとの、リストの表示色（背景・文字）と「非表示」。見た目の設定であり、権限ではない（第4.11節） |

## 3.2 全体関係図（概念）

```
DealList   → FK → AccessList  （複数のDealListが同じAccessListを参照できる＝使い回し）
PersonList → FK → AccessList  （同上）

DealList   → Deal（多数）
PersonList → Person（多数） → Contact → BusinessCard → OriginalImage
                                              ↑
                                     （委譲できないケースは
                                      元画像のアップロード者・owner・スーパーユーザーで判定）

ACLEntry.target → CustomUser / Department（階層継承あり） / UserGroup / 全ユーザー
UserGroup  → FK → AccessList  （グループ自身のACL。管理者が編集・削除できる。第4.4節）

QuotationList → FK → AccessList  （v1.7。見積リスト。複数の見積リストが同じAccessListを参照できる）

QuotationList → 帳票（Quotation / Invoice）（多数）
                 ↑ 見積リストを選んだ帳票：案件がない帳票は必ずこちら。案件がある帳票も、ACLを分けたいときに選べる

帳票（Quotation / Invoice）
  ├─ 既定（案件がある）→ Deal → DealList → AccessList  （案件のACLに連動。見積リストは空）
  └─ 見積リストを選んだ帳票 → QuotationList → AccessList  （案件の有無を問わない）

DealList   ← (ユーザー, リスト) ← DealListPreference   （見た目のみ。権限判定には使わない、v1.7）
PersonList ← (ユーザー, リスト) ← PersonListPreference （同上）
QuotationList ← (ユーザー, リスト) ← QuotationListPreference （同上、v1.8）

CampaignList → FK → AccessList  （v1.13。複数のキャンペーンリストが同じAccessListを参照できる）
ActivityList → FK → AccessList  （v1.13。同上）

CampaignList → Campaign（多数。作成時に必ず1つ選ぶ）

活動（Activity）
  ├─ 案件がある → Deal → DealList → AccessList  （既定。案件のACLに連動。活動リストは空）
  ├─ キャンペーンがある（案件がない）→ Campaign → CampaignList → AccessList  （既定。キャンペーンのACLに連動）
  └─ 活動リストを選んだ活動 → ActivityList → AccessList  （案件・キャンペーンのない活動は必ずこちら。ほかも分けたいときに選べる）

CampaignList ← (ユーザー, リスト) ← CampaignListPreference （同上）
ActivityList ← (ユーザー, リスト) ← ActivityListPreference （同上）
```

**v0.3での変更**：v0.2まではDealList／PersonListとAccessListをM2Mで結んでいたが、FK（多対1）に変更した。理由は第4.5節・第4.6節を参照。

## 3.3 権限レベルの権能定義

データレベル権限（AccessList側）が許容する操作範囲を明確にする。実際に操作できるかは、ここに機能レベル権限（`contacts.change_contact`等）のAND判定が加わって最終決定される点に注意。**v1.2以降は、これに加えて第4.5節・第4.6節の「編集範囲」設定によるAND判定も加わる**（後述の権能表は「リスト編集者全員」設定時の挙動そのものであり、他の設定ではさらに絞られる）。

| 権限レベル | 閲覧 | 編集・追加 | 削除 | リスト自体の設定変更 | 他者への権限管理 |
|---|---|---|---|---|---|
| 管理者 | ○ | ○ | ○ | ○ | ○ |
| 編集者 | ○ | ○ | ✕ | ✕ | ✕ |
| 閲覧者 | ○ | ✕ | ✕ | ✕ | ✕ |
| 制限閲覧者 | 今回は入れない（第2.2節） | | | | |
| 未設定 | ✕ | ✕ | ✕ | ✕ | ✕ |

## 3.4 リスト・グループの管理権限（機能レベル）

「リストやUserGroupそのものを新設・削除できるのは誰か」は、データレベル権限（AccessList内の管理者権限）とは別の、**機能レベル権限**で管理する。一般社員（sales／viewerロール）がリストを乱立させないよう、管理者ロール限定とする。

**配布方法についての注記（v0.5で追加）**：FG2の認可基盤では、Roleは直接Permissionを持たず、`Role → Group（default_groups） → Permission`という構造を取る（`_最終版_FreeGroup2_v1_5_0_認証_認可_LDAP_設計方針v1_5_3`参照）。したがって以下の権限は、実際にはDjangoのGroupに割り当て、そのGroupをadminロールの`default_groups`に含める形で配布する。

| 対象 | 必要な機能レベル権限 | 配布先Group |
|---|---|---|
| AccessList | `permissions.add_accesslist` / `permissions.change_accesslist` | 既存の`user_admin`Group、または新規`permission_admin`Groupを作りadminロールの`default_groups`に追加する（ACLEntryの中身自体を直接編集できる権限のため、配布範囲は最も狭くする） |
| UserGroup（作成だけ。編集・メンバー変更・削除は機能権限を使わず、そのグループのACLの管理者とスーパーユーザー。第4.4節） | `accounts.add_usergroup` | 既存の`user_admin`Group（`user_admin`相当のadminロール`default_groups`） |
| DealList | `deals.add_deallist` / `deals.change_deallist` / `deals.delete_deallist`（v1.21で`delete`を追加。いずれも本書で作るモデルの標準権限で、これから作る） | **`list_admin`Group**（下の注記）。`deal_admin`には配らない |
| PersonList | `persons.add_personlist` / `persons.change_personlist` / `persons.delete_personlist`（v1.21で`delete`を追加。これから作る） | **`list_admin`Group**。パーソンの業務の管理者グループは**`person_admin`**（名前を確定）だが、リストの権限は配らない |
| DealList／PersonListの無効化・有効化（v1.7） | 既存の`deals.change_deallist` / `persons.change_personlist`を流用（新しい権限は作らない）。**さらに、そのリストのACL管理者（またはスーパーユーザー）であること** | `list_admin`Group |
| 見積リスト（v1.7） | `quotations.add_quotationlist` / `quotations.change_quotationlist` / `quotations.delete_quotationlist`（新設。見積リストの無効化・有効化には`change`を使う。帳票の見積リストの選び直しには要らない。第4.12.4節） | **`list_admin`Group**（v1.20までの「帳票管理者Group（`document_admin`）を現案」は取り下げた） |
| キャンペーンリスト | `mailings.add_campaignlist` / `mailings.change_campaignlist` / `mailings.delete_campaignlist`（新設。無効化・有効化には`change`を使う。キャンペーンのリストの選び直しには要らない） | **`list_admin`Group**（`campaign_admin`には配らない） |
| 活動リスト | `activities.add_activitylist` / `activities.change_activitylist` / `activities.delete_activitylist`（新設。無効化・有効化には`change`を使う。活動のリストの選び直しには要らない） | **`list_admin`Group**（`activity_admin`には配らない） |
| ユーザー別表示設定（v1.7） | **不要**（ログインしている本人が、自分の行だけを編集できる。見た目の設定のため。ただし閲覧できないリストの設定は受け付けない、第4.11.6節） | — |
| ACL詳細画面の展開結果 | **不要**（データ権限：そのACLの閲覧者以上。第2.3.1.1節） | 配布先なし（Groupには配らない） |

**ACLの削除**：`permissions.delete_accesslist`は使わない。削除には、`permissions.change_accesslist`と、そのACLの管理者であること（またはスーパーユーザー）が要る。Django Adminの削除も、同じ判定にする。

**v1.20での整理（機能権限とデータ権限をそろえる）**：データ権限（ACLの管理者）と機能権限（上の表）は、**どちらも必要（AND）**である。(1)**ACLを変えられる人＝そのACLの管理者（`AccessListUserRole`が管理者）かつ`permissions.change_accesslist`**（第4.2.1節）。(2)**例外はUserGroup**：編集・メンバー変更・削除は、**そのグループのACLの管理者（またはスーパーユーザー）だけで、機能権限は要らない**（第4.4節）。(3)**リスト（案件・パーソン・見積・キャンペーン・活動）の無効化・有効化・変更・削除ができる人＝上の機能権限かつ、そのリストのACL管理者（またはスーパーユーザー）**（第4.10節）。新設（add）は、既存のリストがまだないので、機能権限だけで足りる（ただし、リストに設定できるACLは、自分が管理者のものだけ。第2.3.3節）。**ユーザーの削除**は、`is_staff`かつ`accounts.delete_customuser`（第4.20節）。

**新グループ`list_admin`**：5つのリスト（案件・パーソン・見積・キャンペーン・活動）の管理の機能権限は、**新しいGroup`list_admin`**にまとめ、**adminロールの`default_groups`に付ける**。`list_admin`が持つ権限は、**各リストの`add`・`change`・`delete`の計15権限**（`deals`・`persons`・`quotations`・`mailings`・`activities`の各`*_deallist`・`*_personlist`・`*_quotationlist`・`*_campaignlist`・`*_activitylist`。別表I）。**`deal_admin`・`document_admin`・`campaign_admin`・`activity_admin`・`person_admin`などの業務のGroupには、リストの権限を配らない**（リストを作る・変える人と、業務のデータを扱う人を分けるため）。**ACL（`permissions.add_accesslist`・`change_accesslist`）とUserGroupの作成（`accounts.add_usergroup`）の権限は、上の表のとおり**（`list_admin`には入れない）。**機能権限だけでは足りない**：リストの**変更・無効化・有効化・削除**は、そのリストが参照するACLの管理者でもあること（またはスーパーユーザー）が必要である（第4.10節）。新設（add）は、機能権限だけでよい。

**補足**：`is_staff`は上記いずれの機能レベル権限とも独立である（`_最終版_FreeGroup2_v1_5_0_認証_認可_LDAP_設計方針v1_5_3` §6.1「is_staff分離原則」）。`is_staff=True`はDjango Admin（`/admin/`）への入口ガードのみを意味し、単独ではACL関連の編集権限を持たない。Django Admin上でACLEntry等を編集するには`is_staff=True`に加えて上表の機能レベル権限が必要であり、`is_superuser=True`はこれらすべてを自動的に満たす（Djangoの`has_perm()`が常にTrueを返すため）。AccessList管理者が組織内に1人もいなくなった場合の最終的な救済経路は、この機能レベル権限保持者またはスーパーユーザーである。

---

# 第4章 モデル定義

日本語のモデル名・フィールド名で記述する。コーディング名との対照は巻末別表を参照。

**v1.24での補足（編集範囲`creator_only`と、リストのACL管理者）**：**編集範囲が`creator_only`・`creator_and_participants`のときも、そのリストのACL管理者は、編集できる**（v1.23。管理者は、編集者より上の権限レベルであるため）。この例外は、**案件・パーソン・見積・キャンペーン・活動の5リスト共通**で、**連動中の活動・帳票（案件・キャンペーンのACLに連動）も、連動先のACL管理者が編集できる**。第3.3節・第4.5節・第4.6節・第4.12.2節・第4.13節・第8.5節・早見表の「編集の判定」に、同じ例外がある、と読むこと。**活動のアーカイブ・解除と、同席者の編集の範囲は、第4.13.3節・第4.15節の決定が優先**する。


## 4.1 AccessList（アクセスリスト）

| フィールド名 | 型 | 説明 |
|---|---|---|
| ID | UUIDField (PK) | |
| 名前 | CharField(100) | 例：「営業部と社長」「役員限定」 |
| 説明 | TextField (blank) | |
| 作成者 | FK(CustomUser, PROTECT) | |
| 作成日時 | DateTimeField (auto_now_add) | |
| 更新日時 | DateTimeField (auto_now) | |

## 4.2 ACLEntry（アクセスリスト内エントリ）

| フィールド名 | 型 | 説明 |
|---|---|---|
| ID | UUIDField (PK) | |
| アクセスリスト | FK(AccessList, CASCADE) | |
| 並び順 | PositiveIntegerField | 昇順で評価。初出のユーザーが該当行の権限レベルを採用（先勝ち） |
| 権限レベル | CharField(choices) | 管理者／編集者／閲覧者／制限閲覧者（今回は入れない。第2.2節）／未設定 |
| 対象種別 | ForeignKey(ContentType, **null可**) | GenericForeignKeyの型部分。**「全ユーザー」の行は空（null）にする** |
| 全ユーザー | BooleanField（デフォルトFalse） | **Trueのとき、「全ユーザー」を対象にする行**（`対象種別`・`対象ID`は空）。制約：「全ユーザー」か、ユーザー・部署・UserGroupのどれか1つだけ、のどちらか一方（両方・どちらもなし、は不可） |
| 対象ID | CharField(64) | GenericForeignKeyのID部分。CustomUser・Department（どちらも**整数PK。UUIDではない**）とUserGroup（UUID PK）でPK型が混在するため、文字列型に統一して両対応する。「全ユーザー」の行は空文字（`blank=True, default=""`） |
| 対象 | GenericForeignKey | CustomUser／Department／UserGroupのいずれかを指す（「全ユーザー」の行は空） |
| 作成日時 | DateTimeField (auto_now_add) | |
| 更新日時 | DateTimeField (auto_now) | |

**権限レベル「未設定」の用途**：Department階層継承によって自動的に付与された権限を、特定のUserGroupやユーザー個人に対してだけ打ち消したい場合に使う。「未設定」のエントリを打ち消したい対象より上位の順序に置くことで、先勝ちルールにより上書きできる（第5章参照）。この仕組みにより、grant/revokeという別軸のフラグは持たない。**並び順評価の結果「未設定」が採用されたユーザーについては、AccessListUserRoleにレコードを作成しない（スキップする）**。レコードが存在しないことをもって「権限なし」とする（第5.1節）。

**v1.2での確認事項**：この「未設定」による打ち消しは、対象ユーザーがデフォルトAccessList（第9.1節）からの権限すら失う結果になり得る。これは意図的なフェイルセーフとして許容する方針を第9.1節で確定した（編集可能なリストが0件になるユーザーの存在を許容し、新規作成はエラーで弾く。救済ロジックは設けない）。

**GenericForeignKeyの孤児化対策**：CustomUser／Department／UserGroupが削除された場合、Django標準ではGenericForeignKey経由のCASCADEは発火しない。各モデルの`post_delete`シグナルで、対応するACLEntryを明示的に削除するハンドラを、**対象モデルがあるアプリの直下の`signals.py`**（例：`accounts/signals.py`。`apps/`というディレクトリは付かない。v1.18で現物に合わせた）に実装する。**部署とUserGroupは、ACLの行で使われている間は削除を拒否する**（第4.2.1節・第4.4節）ので、この2つのハンドラは、直接の削除などをすり抜けた場合の保険である。

**インデックス（v0.8で追加）**：`rebuild_for_department()` / `rebuild_for_user_group()`（第6.2節）は、対象のDepartment（およびその祖先）やUserGroupから逆引きして該当するACLEntryを検索する。`対象種別`（`target_content_type`）と`対象ID`（`target_object_id`）の組み合わせにインデックスがないと、部署ツリーの判定のたびにACLEntryテーブルのフルスキャンが発生する。`Meta.indexes`に`models.Index(fields=['target_content_type', 'target_object_id'])`を追加すること。

**「全ユーザー」の行**：①対象は、**有効な全ユーザー**（`is_active=True`）。**部署のない人も含み、退職者は含まない**。②**権限レベルに「管理者」は選べない**（編集者・閲覧者・未設定だけ。全員が管理者になる事故を防ぐ。たんたん確認済み、2026-12-29）。③**並び順**は、ひな形では**一番下**（先勝ちなので、個別の行が先に効く。第5.4節）。④1つのACLに、「全ユーザー」の行は**1行まで**。⑤**対象の種類の制限**：`ACLEntry`の対象は、CustomUser・Department・UserGroup・全ユーザーの4種だけ（`clean()`で検証し、ほかの`ContentType`は保存できない）。**同じ対象の重複行は、保存時に拒否する**（`(access_list, 対象種別, 対象ID)`が同じ行）。⑥全社公開は、「最上位部署を指定する」ではなく、この「全ユーザー」で表す。**LDAP同期の部署には親が設定されず、すべて最上位部署になる**ため、ルート部署は「全社」にならない（`main`のLDAP同期の実装による）。

**DBの制約**：PostgreSQLはNULLどうしを重複とみなさないため、単純な一意制約では足りない。①`CheckConstraint`：`is_all_users`がTrueなら`対象種別`は空で`対象ID`は空文字、Falseならどちらも値がある。②部分一意制約：`is_all_users`がTrueの行は、`access_list`で一意。③`CheckConstraint`：`is_all_users`がTrueの行は、権限レベルに管理者を選べない。④部分一意制約：Falseの行は、`(access_list, target_content_type, target_object_id)`で一意。
**承認待ちの人**もこの行の対象に入るが、閲覧の機能権限がないため、承認待ち画面しか使えない（第3章）。


### 4.2.1 保存時の検証：管理者のいないACLは作れない（v1.15で強化）

**方針（たんたんの決定。旧FGでもそうだった）**：AccessListは、**管理者レベルのエントリが1つ以上ある状態でしか保存できない**。旧FGは、保存時に、「1行目が管理者であること」「管理者を先頭にまとめること」「自分が管理者から外れるなら確認すること」をチェックしていた。FG2も同じ考え方で、AccessListの作成・更新（ACLEntryの保存を含む）の画面とサービス関数で、次を検証する。

| 検証 | 内容 |
|---|---|
| 管理者の存在（v1.15で強化） | 権限レベルが「管理者」のエントリを展開して、**実効の管理者が1人以上**であること。対象が実在し、**空の部署・メンバーが0人のUserGroupは、管理者として数えない**（エントリはあるが、人がいない状態を防ぐ）。0人なら保存を拒否する |
| 管理者を先頭にまとめる | 管理者のエントリは、並び順の先頭にまとめる（1行目は管理者）。管理者より前に、編集者・閲覧者・未設定の行を置かせない（先勝ちで管理者が降格されるのを防ぐ） |
| 自分が管理者から外れる確認 | 保存の結果、操作している本人が管理者でなくなるときは、確認画面を挟む（HIG。最終実行だけ赤） |
| 作成時 | 作成した人は、自動で1行目に管理者として入る |
| 最後の管理者を外す操作の拒否 | 実効の管理者が、**そのユーザー1人だけ**になっているACLについて、(a)そのユーザーのエントリの削除・降格、(b)そのユーザーの**退職の処理**、(c)そのユーザーの**無効化**（ログイン停止）、(d)管理者として入っているUserGroupからの除外（UserGroupと部署の削除は、ACLで使われている間は常に拒否する）、を**拒否する**（先に別の管理者を追加させる） |

- **「管理者」の判定基準**：(1)**権限の判定**（ownerの手動変更、ACLの管理画面、リストの管理など）は、**`AccessListUserRole`の`role`が管理者**であるユーザーで行う（再計算済みのキャッシュ。ACLEntryの管理者の**行そのもの**ではない）。管理者の行の対象が、部署やUserGroupなら、**展開されたメンバー全員**が管理者になる。(2)**保存時の検証**（上の「管理者の存在」）は、保存前の`AccessListUserRole`が古いため、**保存後のACLEntryを、その場で展開して**数える（空の部署・メンバー0人のUserGroupは数えない）。(3)**夜間の検出**（第6.3節）は、`AccessListUserRole`で管理者が0人のACLを探す。(4)**「そのリストの管理者」**は、リストが参照する**AccessListの管理者**である（リストごとではなく、ACLごと。複数のリストが同じACLを共有できる）。(5)**引継先として管理者を選ぶとき**（第9.2.2節）：管理者の行が個人なら、その人。**部署・UserGroupの行なら**、展開された管理者（`AccessListUserRole`が管理者のユーザー）から、操作する人が**画面で1人選ぶ**。
- **同時操作への対策**：検証と保存は、**同じtransaction**の中で行う。transactionの最初に、対象の**AccessListの行を`select_for_update`でロック**してから、実効の管理者を数え直し、保存する。これにより、2人が同時に、別々の管理者を外して、管理者が0人になるのを防ぐ。
- **「管理者を先頭にまとめる」ルールは残す**：先勝ち（第5.1節）では、管理者の行が下にあると、先に閲覧者の行で権限が確定してしまい、管理者が降格される。これを防ぐために、管理者の行を先頭にまとめる。その結果、**管理者のUserGroupの中の特定の個人だけを閲覧者に下げる「個人除外」は、管理者グループ内ではできない仕様**とする。管理者から外したい人は、そのグループから抜く（または、管理者を個人のエントリで持つ）。旧FGの実データでの確認は、不要とする。**個人除外が必要なときの運用**：その人を除いた管理者のUserGroupを使う**別のAccessListに分け**、対象のリストを、その別のACLへ付け替える（1つのACLの中で、個人だけを下げる運用はしない）。
- **ACLを変えられる人（v1.20で、3か所の書き方を統一）**：**そのACLの管理者（`AccessListUserRole`の`role`が管理者）、かつ機能権限`permissions.change_accesslist`を持つ人**だけが、そのACLを変えられる（エントリの追加・変更・削除、並び替え、管理者の変更）。スーパーユーザーは、どのACLも変えられる。第3.4節の表・早見表も、この1文にそろえた。**前提**：`change_accesslist`を持たない人は、管理者の行に入っていても、ACLを変えられない（実質、ACL管理者として働けない）。そのため、(a)管理者の行を保存するとき、展開した管理者に`change_accesslist`を持たない人が含まれていれば、画面に注意を出す（現案）、(b)夜間の検出（第6.3節）に、「管理者はいるが、`change_accesslist`を持つ管理者が0人のACL」も含める（現案）。ACLの**閲覧**（ACL詳細画面の展開結果など）は、これとは別の権限である（第2.3.1.1節）。
- **同時の再計算とロックの順番**：部署異動・UserGroupのメンバー変更・LDAP同期・夜間の再計算が同時に走る場合の扱いは、第6.5節に定めた。上の検証と保存のロックも、第6.5節の順番（ACLのIDの昇順）に従う。
- **ACLに設定されている部署は削除できない**：**どれかのACLの行に使われている部署は、権限レベル（管理者・編集者・閲覧者・未設定）を問わず、削除を拒否する**（UserGroupと同じ。第4.4節）。画面には、誰にでも同じ「この部署はN件のACLで使われているため、削除できません」を出し、ACL名は出さない。消したいときは、先にACLから外す。サービス層・モデルの削除・Django Admin（一括削除を含む）で検査する。LDAPから消えた部署は、自動では削除しない（第6.6節）。
- **部署の削除・統廃合の前の検査**：ACLの行に直接使われている部署の削除は、上の項目で常に断る。直接使われていない部署でも、上の部署を対象にした行の展開先が変わるため、部署の削除・統合・親の付け替え・無効化の**前**に、影響を受けるACLについて、**変更後の姿で管理者を展開して数える**（実際には変えずに試算する）。管理者が0人になるACLがあれば、**手動の操作は実行を止め**、先に別の管理者を追加させる（削除を断るときは件数だけ、統合・親の付け替え・無効化を止めるときは該当するACL名を出す）。LDAPの読み込みのような**自動の経路は止められない**ため、読み込みの**直後**に同じ検査を行い、0人のACLがあれば、スーパーユーザーとACL管理者へ通知する（夜間の検出の前倒し）。
- **検証の置き場所**：モデルの`clean()`、サービス関数、フォームの3か所で守る（`CheckConstraint`では書けないため）。Django Adminからの保存も、同じ検証を通す（第4.5節の迂回防止と同じ考え方）。
- **すり抜けるケース**：上の拒否でも防げない経路（Django Adminの直接の削除、`QuerySet.update()`、LDAP同期による所属の変更、部署の統廃合、画面を通らない無効化）では、エントリ上は管理者がいても、**退職・異動・UserGroupのメンバー変更**により、**実効の管理者（AccessListUserRoleで管理者のユーザー）が0人**になることがある。また、対象のCustomUser・Department・UserGroupの削除（ACLで使われている部署・グループの削除は拒否するので、直接のDB操作などに限る）で、GenericForeignKeyの孤児化対策（上記）がACLEntryを削除し、管理者のエントリが消える場合もある。これらは保存時の検証では防げないため、**夜間の再計算（第6.3節）で、実効の管理者が0人のACLを検出して通知する**（保存時の検証をすり抜けた場合の保険）。
- 退職の処理では、上の「最後の管理者を外す操作の拒否」を適用する（第4.14節）。

**v1.24での補足（§4.2.1：実効の管理者とロック）**：①**「実効の管理者」**は、**退職者（`is_active=False`）を数えない**。メンバーが全員退職済みのUserGroup・部署も、管理者0人として扱う（第5.1節は評価時に退職者を除く）。②保存時のロックは、`select_for_update(of=("self",))`で、AccessListの行だけにかける（第6.5節）。③アプリの保存は、**必ず先にロックを取ってから検証する**ので、割り込まれない。ロックを通らない経路（直接のDB操作など）で管理者が0人になった場合は、**夜間に検出して通知する**（再計算では管理者は増えないため、自動では直らない。第6.3節）。④**他のACLの最後の管理者**：UserGroupのメンバーを外すときは、**そのグループ自身のACLだけでなく、そのグループを管理者の行に使っている別のACLでも**、最後の管理者になっていないかを検査する（第4.4節）。⑤**個人管理者の自己参照ロック**：グループ自身のACLの管理者が、そのグループ（メンバーだけ）に限られる状態を作らない。**そのグループ自身を除く管理者（個人など）が、1人以上残ること**を必須とする（最後の1人を外すには、先に別の個人などを管理者に加える）。


## 4.3 AccessListUserRole（フラット化キャッシュ）

| フィールド名 | 型 | 説明 |
|---|---|---|
| ID | UUIDField (PK) | |
| アクセスリスト | FK(AccessList, CASCADE, related_name='user_roles') | |
| ユーザー | FK(CustomUser, CASCADE) | |
| 権限レベル | CharField(choices) | 管理者／編集者／閲覧者 |
| 作成日時 | DateTimeField (auto_now_add) | |

制約：UniqueConstraint(アクセスリスト, ユーザー)。

**インデックス（v0.6で追加）**：`UniqueConstraint(access_list, user)`により`(access_list, user)`順の複合インデックスは自動生成されるが、実際の認可チェックで最も頻繁に実行されるクエリ（例：`...__access_list__user_roles__user=user`）は`user`起点の逆引きである。`Meta.indexes = [models.Index(fields=['user', 'access_list'])]`を明示的に追加すること。

再計算のたびに該当AccessList分を全削除→全挿入する（PHP版`AccessListUserRoleUpdate`と同じ、差分更新ではない）。

**トランザクションの明記（v0.4で追加）**：全削除→全挿入の間にリクエストが来ると、その瞬間だけ該当AccessListの権限が全員分消えた状態になり得る。`AccessListService.rebuild_for_access_list()`は、削除と挿入を含む処理全体を必ず`transaction.atomic()`で囲むこと。

**フィールド名の使い分けについて**：ACLEntryの「権限レベル」（コーディング名`permission_level`、未設定を含みうる生の設定値）と、AccessListUserRoleの「権限レベル」（コーディング名`role`、確定済みの管理者／編集者／閲覧者のいずれかのみ）は、意図的に異なるコーディング名にしている。前者は管理者が入力する生の設定、後者は評価ロジックを通過した後の確定値、という性質の違いを名前で区別するためであり、表記揺れではない。統一しないこと。

## 4.4 UserGroup（業務管理者用横断グループ）

| フィールド名 | 型 | 説明 |
|---|---|---|
| ID | UUIDField (PK) | |
| 名前 | CharField(100) | 例：「経営会議メンバー」「新規事業課」 |
| 説明 | TextField (blank) | |
| メンバー | ManyToManyField(CustomUser) | |
| 作成者 | FK(CustomUser, PROTECT) | |
| **アクセスリスト**（v1.20のowner項目を置き換え） | FK(AccessList, PROTECT, NOT NULL) | **このグループ自身のACL**。そのACLの**管理者**が、メンバーを編集できる。旧FGの「グループにACLを付ける」方式と同じ（「履歴と経緯」の第12.3節）。**ACLの参照があるため、そのACLは削除できない**（PROTECT） |
| 作成日時 | DateTimeField (auto_now_add) | |
| 更新日時 | DateTimeField (auto_now) | |

Department（LDAP同期対象、木構造）とは独立したモデルとする。Departmentをこれ以上細分化すると、LDAP/ADの実際の組織図（ディレクトリ）との不整合が生じるため、部署に馴染まない例外的な括りはUserGroup側で表現する。作成に必要な機能レベル権限は第3.4節参照。

**運用上の注意**：第5.3節の例外処理（配下部署の一部除外）に使うUserGroupは、Department側の異動と自動連動しない。除外対象部署に新しく配属された社員は、管理者が手動でUserGroupにもメンバー追加しない限り、意図せず閲覧可能な状態のままになる。これは仕組み上のトレードオフとして受容し、UI設計時に「このUserGroupは特定Department配下と同期する運用である」旨の注意書きを画面に表示することを検討する（次フェーズ）。

**UserGroupのACL（旧FGの方式を採用し、v1.20のowner方式を置き換える）**：すべてのUserGroupに、**そのグループ自身のACL**（`access_list`）を持たせる。
- **編集・メンバーの変更（追加・除外）・削除ができる人**：**そのグループのACLの管理者**（`AccessListUserRole`が管理者）とスーパーユーザーだけ。**機能権限は要らない**（v1.24までの`accounts.change_usergroup`とのANDは廃止。一般の社員も、自分が管理者のグループは直せる）。**メンバー一覧は、そのACLの閲覧者以上に見せる**（編集者・閲覧者は一覧を見るだけ）。**作成は、`accounts.add_usergroup`を持つ人**で、作るときに、**自分が管理者のACLを選ぶ**（`permissions.add_accesslist`も持つ人は、新しい専用ACLを作れる）。
- **ACLの付け替え**：グループの編集画面で、**自分が管理者のACLだけ**を選べる（第2.3.3節と同じ考え方）。
- **自分が管理者から外れる操作は、UIで警告する（必須。旧FGも同じだった）**：メンバーから自分を外す、グループのACLの管理者の行から自分が抜ける、ACLを付け替えて自分が管理者でなくなる、といった操作は、**実行前に警告し、確認を求める**。最後の管理者を外す操作は、これまでどおり拒否する（第4.2.1節）。
- **使われているグループは削除できない**：**どれかのACLの行に使われているUserGroupは、権限レベル（管理者・編集者・閲覧者・未設定）を問わず、削除を拒否する**。「未設定」の行は「見せない人」の指定（第5.3節）なので、グループが消えると見えるようになってしまうため。削除するには、先に、そのACLの管理者が行を外す。GenericForeignKeyはDBで保護できないので、**サービス層・モデルの削除・Django Admin（一括削除を含む）**で検査する。
- **警告（グループがACLで使われているとき）**：詳細画面・編集画面に、「**N件のACLで使われています**」と、ACL名・権限レベルの一覧を出す。**見る人が閲覧できないACL（第2.3.1.1節と同じ考え）は、名前と権限レベルを出さず、件数だけ**にする（「未設定」の行が含まれるときは、その旨の注意は出す）。**メンバーを外すときの確認画面にも出し**、「未設定」の行があれば「外した人が、そのACLで見られるようになる場合があります」と書く。管理者の行で使われているグループは、**メンバー追加の確認画面にも出す**（管理者を増やす操作と同じ重さがあるため）。**見せる相手は、そのグループのACLの管理者とスーパーユーザーだけ**。
- **循環の避け方（v1.24で具体化）**：「グループが、自分自身のACLの管理者になっている」状態は、最初の管理者がいないため作れない。**最初の管理者は、必ず個人（ユーザー）で入れる**。立ち上げでは、**管理者用のUserGroupに、専用のACL（「管理者用グループのACL」。管理者＝`createsuperuser`の個人）を付ける**。既定のACLは、**別のACL**で、管理者の行に、個人と、この管理者用UserGroupの両方を入れる（第9.1節）。**UserGroupの削除も、そのグループのACLの管理者とスーパーユーザーだけ**で、機能権限は要らない。
- **保険として残すもの**：メンバーの変更は、ActionLogに必ず記録する（第4.9節）。夜間の再計算で、UserGroupの**メンバーの差分**を、そのグループが使われているACLの管理者へ通知する（第6.3節）。
- **最後の管理者のガード**（第4.2.1節）は、これまでどおり。
- **移行は要らない**：UserGroupは本書で新しく作るモデルで、`main`にはまだない（7b5aa47で確認。v1.24までの「既存のUserGroupの移行」は削除した）。
- **旧FGとの関係**：旧FGの「グループ自身のACLのownerが、メンバーを編集できた」方式を、そのまま採用した（「履歴と経緯」の第12.3節）。v1.20のowner項目の案は取り下げた（owner項目は作らない）。**退職時の引継ぎ**は、グループのACLの管理者の枠で扱う（第4.2.1節。退職でACLの管理者が0人にならないようにする既存の仕組み）。

## 4.5 DealList（案件リスト）

| フィールド名 | 型 | 説明 |
|---|---|---|
| ID | UUIDField (PK) | |
| 名前 | CharField(100) | |
| 説明 | TextField (blank) | |
| アクセスリスト | FK(AccessList, PROTECT)（v0.3で変更） | 複数のDealListが同じAccessListを参照できる（多対1）。旧FGの`accesslistables`調査結果により、1コンテナは常に1つのAccessListしか実運用で使っていなかったことが判明したため、M2Mではなく素直なFKとする |
| **無効** | BooleanField（デフォルトFalse） | 第4.10節。Trueのとき、新規作成の選択肢と管理一覧から退ける |
| デフォルト（`is_default`） | BooleanField（デフォルトFalse） | 第4.10節。Trueのリストは、種類ごとに1件だけ（部分一意制約）。無効化・削除は拒否 |
| **編集範囲** | CharField(choices) | `creator_only`（作成者のみ。ACL管理者も編集できる）／`creator_and_participants`（作成者・参加者。**参加者は、DealUserの「編集可」が付いた人だけ。v1.20**）／`all_editors`（作成者・参加者・リスト編集者全員）。モデルの既定値は`all_editors`（管理者が画面で作るリスト）。初期設定で作るデフォルトのリストは、第9.1節の値にする。旧FG「日報リスト」の「日報変更権限 初期値」（`default_permission`：`creator`/`attendees`/`writers`）に着想を得たが、**同一設計ではない**。旧FGの`permission`列は**レコードごとの値の初期値**にすぎず、レコードごとに後から変えられる。FG2の編集範囲は**リスト全体に効く強制**である。旧データの`permission`は移行しない（「履歴と経緯」の第13章） |
| 作成者 | FK(CustomUser, PROTECT) | |
| 作成日時 | DateTimeField (auto_now_add) | |
| 更新日時 | DateTimeField (auto_now) | |

`Deal`モデルに`案件リスト`（FK, PROTECT, **NOT NULL（`null=False`かつ`blank=False`、v1.2で確定）**）を追加する。

**v1.2での方針転換（重要）**：v1.1までは「一般ユーザーフォームから`deal_list`を除外し、未指定時はサービス層がデフォルトDealListを自動設定する」方式だったが、旧FG（PHP/Laravel版）の調査結果を踏まえ、**Deal作成時にユーザー自身が案件リストを選択する方式に変更する**。

旧FGの実装調査で確認された事実：
- AccessListが紐づくのは、Group／Calendar／ReportList／TaskListの4モデルと設備（Facility）である（**v1.7訂正**：v1.6までは「Fileを含む5モデル」と記載していたが、実コードではFileは入らずFacilityが入る）。このうち上記4モデルは、いずれも作成時にユーザーがAccessListを1つ選択する方式（例：`$tasklist->access_lists()->sync([$request->access_list_id])`）であり、自動割り当てロジックは一切存在しない
- 部署とAccessListの固定対応表も存在しない
- 実機（`freegroup.work`の日報リスト編集画面）で、アクセスリスト選択が単一選択のセレクトボックスであることを確認済み（選択肢はそのユーザーが作成済みの、またはアクセス可能なAccessListの一覧）

これを踏まえ、Deal作成時は以下の方式とする。

- 選択肢は「そのユーザーが編集者以上の権限を持つDealListのみ」に限定する（第6.2節の`editable_deal_list_ids(user)`を使用）。これにより「役員限定リスト」のような、そのユーザーがアクセス権を持たないリストは選択肢に出てこないため、旧仕様が懸念していた「一般社員が機密リストへ自由に紐付けられる」問題は生じない
- 選択必須のバリデーションをフォーム層に設ける。**未指定時の自動デフォルト設定は行わない**
- **編集者以上のDealListが1件もないユーザーは、新規Deal作成自体ができない**（第9.1節参照。エラーメッセージで案内し、救済ロジックは設けない）
- `blank=True`は撤回し、`blank=False`（デフォルト）に戻す。理由：フォームからフィールドを除外する運用をやめたため、`blank=True`の存在意義（除外時のバリデーション回避）が消滅した。ModelFormを介さない一括操作（第9.2節のデータマイグレーション等）はFKへの直接代入のため`blank=False`の影響を受けない

**Django Admin経由の迂回防止（v1.2でも継続）**：一般ユーザー向けフォームで選択肢を絞っても、Django標準の`DealAdmin`ではドロップダウンが全件表示されたままであり、`is_staff`権限を持つユーザーが管理画面から任意のDealListへ自由に付け替えられてしまう。`DealAdmin.get_readonly_fields()`で、第3.4節の管理権限（`deals.change_deallist`相当）を持たないユーザーには`deal_list`を読み取り専用にすること。

DealListそのものの付け替え（既存Dealが属するDealListの変更）は、引き続き第3.4節の管理権限を持つユーザーのみが、管理画面または専用の付け替え機能から行える設計とする（作成時の選択とは別の操作）。

**`FreeGroup2_案件管理機能_仕様書_v1_16`との連携（v1.3で追加・重要）**：同仕様書 §2.1で定義されているDealFormの`Meta.fields`には、現時点で`deal_list`が含まれていない（`name` / `company` / `stage` / `probability` / `deal_type` / `amount` / `expected_close_date` / `lead_source` / `source_campaign` / `memo`のみ）。AccessList導入ステップの実装時、コード君が同仕様書のフォーム定義をそのまま踏襲すると、モデル側で`Deal.deal_list`が`blank=False`（本節で確定）であるにも関わらずフォームに項目がない状態になり、**Deal新規作成画面が「deal_listが未入力です」というバリデーションエラーで永久に保存できなくなる**。AccessList導入時の実装指示書には、以下を明記すること。

- `DealForm.Meta.fields`に`deal_list`を追加する
- `DealForm.__init__()`で、`deal_list`フィールドのqueryset を`AccessListService.editable_deal_list_ids(user)`（第6.2節）で絞り込む

## 4.6 PersonList（パーソンリスト）

| フィールド名 | 型 | 説明 |
|---|---|---|
| ID | UUIDField (PK) | |
| 名前 | CharField(100) | |
| 説明 | TextField (blank) | |
| アクセスリスト | FK(AccessList, PROTECT)（v0.3で変更） | DealListと同じ理由・構造 |
| **無効** | BooleanField（デフォルトFalse） | 第4.10節。DealListと同じ |
| デフォルト（`is_default`） | BooleanField（デフォルトFalse） | 第4.10節。Trueのリストは、種類ごとに1件だけ（部分一意制約）。無効化・削除は拒否 |
| **編集範囲** | CharField(choices) | `creator_only`（作成者のみ。ACL管理者も編集できる）／`all_editors`（リスト編集者全員）の**2段階**。DealListと異なり「参加者」に相当する概念（DealUser相当）をPersonには新設しないため3段階目は持たない（第2.2節参照） |
| 作成者 | FK(CustomUser, PROTECT) | |
| 作成日時 | DateTimeField (auto_now_add) | |
| 更新日時 | DateTimeField (auto_now) | |

`Person`モデルに`パーソンリスト`（FK, PROTECT, **NOT NULL（`null=False`かつ`blank=False`、v1.2で確定）**）を追加する。Contact・BusinessCard（Contactあり）はPerson経由でこの設定を継承する（独自のリストは持たない、第8章参照）。

**v1.2での方針転換（重要）**：第4.5節のDealListと同じ理由・同じ方式で、Person作成時にユーザー自身がパーソンリストを選択する方式に変更する。

- 選択肢は「編集者以上の権限を持つPersonListのみ」（`editable_person_list_ids(user)`、第6.2節）
- 選択必須、未指定時の自動デフォルト設定は行わない
- 編集者以上のPersonListが1件もないユーザーは新規Person作成不可（第9.1節）
- `blank=True`を撤回し`blank=False`に戻す
- 手動入力（v1.7）でのPerson新規作成、およびOriginalImageアップロード時（第8.3.5節）の双方でこの選択が必要になる
- CSVインポート（v1.7）については第8.3.6節を参照

**Django Admin経由の迂回防止（v1.2でも継続）**：第4.5節のDealListと同じ理由で、`PersonAdmin.get_readonly_fields()`においても、第3.4節の管理権限（`persons.change_personlist`相当）を持たないユーザーには`person_list`を読み取り専用にすること。

付け替え（既存Personのリスト変更）は、引き続き第3.4節の管理権限を持つユーザー限定とする（作成時の選択とは別の操作）。

## 4.7 実装配置規約（v0.5で新設）

コード君がFG2の既存規約通りに一発でマイグレーションを通せるよう、新設モデルの配置アプリと`related_name`を明記する。

**配置アプリ**：

| モデル | 配置先アプリ |
|---|---|
| AccessList／ACLEntry／AccessListUserRole | `permissions`アプリ（新規） |
| UserGroup | `accounts`アプリ |
| DealList | `deals`アプリ |
| PersonList | `persons`アプリ |
| DealListPreference（v1.7） | `deals`アプリ |
| QuotationListPreference | `quotations`アプリ |
| QuotationList（v1.7） | `quotations`アプリ（`permissions`のAccessListに依存。第4.12節） |
| CampaignList／CampaignListPreference | `mailings`アプリ |
| ActivityList／ActivityListPreference | `activities`アプリ |
| PersonListPreference（v1.7） | `persons`アプリ |

アプリをまたぐFKは、FG2の既存規約通り文字列参照（例：`'permissions.AccessList'`）で定義し、循環importを避けること。

**related_nameの明記**（Djangoの自動命名`_set`は使わない）：

| FK | related_name |
|---|---|
| `DealList.アクセスリスト`（→AccessList） | `deal_lists` |
| `PersonList.アクセスリスト`（→AccessList） | `person_lists` |
| `Deal.案件リスト`（→DealList） | `deals` |
| `Person.パーソンリスト`（→PersonList） | `persons` |
| `AccessList.作成者`等の監査用FK（`created_by`） | `+`（逆参照不要、全モデル共通） |
| `OriginalImage.アップロード時指定パーソンリスト`（→PersonList、v1.2で新設、第8.3.5節） | `+`（逆参照不要） |
| `QuotationList.アクセスリスト`（→AccessList、v1.7） | `quotation_lists` |
| `Quotation.見積リスト`（→QuotationList、v1.7。空は「案件に連動」、v1.8で改訂） | `quotations` |
| `Invoice.見積リスト`（→QuotationList、同上） | `invoices` |
| `QuotationListPreference.ユーザー`（→CustomUser、v1.8） | `quotation_list_prefs` |
| `QuotationListPreference.見積リスト`（→QuotationList、v1.8） | `user_prefs` |
| `DealListPreference.ユーザー`（→CustomUser、v1.7） | `deal_list_prefs` |
| `DealListPreference.案件リスト`（→DealList、v1.7） | `user_prefs` |
| `PersonListPreference.ユーザー`（→CustomUser、v1.7） | `person_list_prefs` |
| `PersonListPreference.パーソンリスト`（→PersonList、v1.7） | `user_prefs` |
| `CampaignList.アクセスリスト`（→AccessList） | `campaign_lists` |
| `Campaign.キャンペーンリスト`（→CampaignList） | `campaigns` |
| `ActivityList.アクセスリスト`（→AccessList） | `activity_lists` |
| `Activity.活動リスト`（→ActivityList、v1.13。空は「案件・キャンペーンに連動」） | `activities` |
| `CampaignListPreference.ユーザー`／`ActivityListPreference.ユーザー`（→CustomUser） | `campaign_list_prefs`／`activity_list_prefs` |
| `CampaignListPreference.キャンペーンリスト`／`ActivityListPreference.活動リスト` | `user_prefs` |

`AccessListUserRole.アクセスリスト`の`related_name='user_roles'`は第4.3節の通り。

**マイグレーションの依存関係**：本書の対象は、**7つのアプリ**（`permissions`／`accounts`／`deals`／`persons`／`quotations`／`mailings`／`activities`）で、モデルが新設・拡張されるため、マイグレーションの適用順序が重要になる。`accounts`（UserGroup）・`permissions`（AccessList／ACLEntry／AccessListUserRole）が先、`deals`（DealList・`Deal.deal_list`）・`persons`（PersonList・`Person.person_list`）が後という順序になる。 v1.7以降は、`quotations`（QuotationList・`Quotation`／`Invoice`の見積リストとowner）、v1.13以降は`mailings`（CampaignList・`Campaign.campaign_list`・owner）・`activities`（ActivityList・`Activity.activity_list`・owner）にも、モデルの新設・拡張がある。これらも`permissions`の後に適用し、`dependencies`に`permissions`のマイグレーションを含める。既存データのあるモデル（`Quotation`・`Invoice`・`Campaign`・`Activity`）の新しい列は、「`null=True`で追加→データ移行→必要なら`null=False`」の3段階にする（第9.2.1節・第9.2.2節）。（v1.7：DealListPreference／PersonListPreferenceと「無効」フィールドの追加は、既存データの移行を伴わない単純な追加で、`deals`・`persons`の既存マイグレーションの後に続けるだけでよい。）`deals`・`persons`の新規マイグレーションの`dependencies`に`('permissions', '0001_initial')`（実際のマイグレーション番号はコード君が現物確認）が確実に含まれるようにすること。含まれていないと、CI環境等でテーブル未作成エラー（`relation does not exist`）が発生し得る。

**v1.24での補足（`related_name`）**：**判定用の`owner`（`Quotation`・`Invoice`・`Campaign`・`Activity`・`OriginalImage`の`CustomUser`へのFK）は、`related_name="+"`**（逆参照を作らず、`CustomUser`への複数のFKの衝突を避ける）。**`UserGroup.access_list`も、`related_name="+"`**（AccessList側からは、使用先の一覧として、別の経路で引く）。**`UserGroup`は新しく作るモデルで、`main`にはまだない**（7b5aa47で確認）。`UserGroup.members`の`related_name`は、実装の指示書で決める。


## 4.8 Meta.ordering一覧（v0.6で新設）

FG2の既存コーディング規約では全モデルに`ordering`の明示が義務付けられている。新設モデルの`ordering`を以下の通り指定する。

| モデル | ordering |
|---|---|
| AccessList | `['name']` |
| ACLEntry | `['order', 'created_at', 'id']`（第5.1節で定めた評価順のタイブレーク規則と完全に一致させる） |
| AccessListUserRole | `['access_list', 'user']` |
| UserGroup | `['name']` |
| DealList | `['name']` |
| PersonList | `['name']` |
| QuotationList（v1.7） | `['name']` |
| CampaignList／ActivityList | `['name']` |
| DealListPreference／PersonListPreference／QuotationListPreference／CampaignListPreference／ActivityListPreference（v1.7、見積リスト用はv1.8、キャンペーンリスト・活動リスト用はv1.13） | `['<リスト>__name', 'id']`（リスト名順。実際のフィールド名はコード君が確定） |

## 4.9 ActionLog記録

FG2の既存規約（`ActionLog.record()`、`_最終版_FreeGroup2_v1_5_0_認証_認可_LDAP_設計方針v1_5_3` §12/§13参照）に従い、ACL周りの重要操作は`ActionLog`に記録する。記録する操作の種別（値の一覧）は次の表のとおり（値は文字列を直接書き、`actionlogs/constants.py`は変えない）。表の大文字の名前は仮の呼び名で、実際の文字列の形は、既存のActionLogの値の書き方に合わせる。

| 定数（例） | 記録タイミング |
|---|---|
| `ACCESS_LIST_CREATED` / `ACCESS_LIST_UPDATED` | AccessList作成・更新時 |
| `DEAL_LIST_CHANGED` | DealListの付け替え時（第4.5節、管理者操作） |
| `PERSON_LIST_CHANGED` | PersonListの付け替え時（第4.6節、管理者操作。マージでは、PersonListを変えない。第10.1節） |
| `DEAL_LIST_DISABLED` / `DEAL_LIST_ENABLED`（v1.7） | DealListの無効化・有効化時（第4.10節） |
| `QUOTATION_LIST_DISABLED` / `QUOTATION_LIST_ENABLED`（v1.7） | 見積リストの無効化・有効化時（第4.10節） |
| `CAMPAIGN_LIST_DISABLED` / `CAMPAIGN_LIST_ENABLED`／`ACTIVITY_LIST_DISABLED` / `ACTIVITY_LIST_ENABLED` | キャンペーンリスト・活動リストの無効化・有効化時（第4.10節） |
| `CAMPAIGN_LIST_CHANGED` | キャンペーンのキャンペーンリストの選び直し時（第4.13.1節）。`data`に`kind`＝`reselect` |
| `ACTIVITY_LIST_CHANGED` | 活動のアクセス権の変更時（第4.13.3節）。**定数は1つにし、`data`の`kind`で区別する**（見積リストと同じ方針）：`detach`（連動→活動リストを選ぶ）／`reselect`（活動リスト→別の活動リスト）／`relink`（活動リスト→連動へ戻す）。`data`には、変更前後のリスト名と、見えなくなる人・新たに見られる人の人数を入れる |
| `USER_HANDOVER_EXECUTED`（v1.14、仮） | 退職の処理での引継ぎの一括付け替え時（第4.14節）。**1件に集約**し、`data`に引継者・対象種別ごとの件数を入れる |
| `OWNER_CHANGED`（v1.16、仮） | 退職以外のownerの手動変更時（第4.14.1節）。`data`に旧owner・新owner・対象種別を入れる |
| `QUOTATION_LIST_CHANGED` | 帳票のアクセス権の変更時（第4.12.4節）。**定数は1つにし、`data`に種別`kind`を入れて区別する**：`detach`（連動→見積リストを選ぶ。連動解除）／`reselect`（見積リスト→別の見積リストへ選び直す）／`relink`（見積リスト→「案件に連動」へ戻す）。`data`には、変更前後の見積リストのID（連動は空）も入れる。見積書DB仕様書の帳票側の操作ログ（§15.1）にも同じ事象を記録する |
| `PERSON_LIST_DISABLED` / `PERSON_LIST_ENABLED`（v1.7） | PersonListの無効化・有効化時（第4.10節） |
| `CAMPAIGN_RETURNED_TO_DRAFT`（仮） | 予約配信などを送らずに下書きへ戻したとき（第8.8節）。`data`に理由（宛先が0件／担当者が無効） |

具体的な文言・記録項目の追加要否はコード君の実装時判断とするが、上記の操作（v1.7で無効化・有効化の2組を追加）はいずれか1つでも記録漏れがあると監査ログとして機能しないため、実装チェックリストに含めること。

**v1.20で追加・整理する定数（すべて仮。コード君が実装時に確定）**：次の表の操作は、いずれか1つでも記録漏れがあると監査ログとして機能しないため、実装チェックリストに含める。定数は、第4.9節の既存の運用（プレーンな文字列）に従う。

| 定数（仮） | 記録タイミング | `data`に入れる項目 |
|---|---|---|
| `OWNER_CHANGED`（既存の仮を拡張） | ownerの手動変更（第4.14.1節）。**対象に、元画像（第8.3.3節）を加える**（v1.23：UserGroupはowner方式をやめたため対象外） | 対象種別、対象のID・名前、旧owner、新owner、操作した人 |
| `USER_HANDOVER_EXECUTED`（既存の仮を拡張） | 退職の処理での一括付け替え | 引継者、対象種別ごとの件数。**種別に元画像を加える**（v1.24：UserGroupはowner方式をやめたため対象外） |
| `USER_GROUP_MEMBER_CHANGED` | UserGroupのメンバーの追加・除外 | グループ、追加・除外したユーザー、操作した人、**使われているACLと権限レベルの一覧（警告の対象だったか）** |
| `DEAL_LIST_DISABLED`ほか、リストの無効化・有効化（既存） | 第4.10節 | リスト、操作した人 |
| `LIST_CHANGED_BY_ADMIN`（既存の`DEAL_LIST_CHANGED`・`PERSON_LIST_CHANGED`などの総称） | リストの変更（ACLの差し替え・編集範囲の変更）と、レコードのリストの付け替え | リスト、変更前後の値、操作した人 |
| `PERSON_MERGE_EXECUTED` / `PERSON_MERGE_UNDONE` | Personのマージの実行・取り消し | 生存側・被統合側のPerson、**リストが異なったか、確認画面を通したか、見えるようになる人数・見えなくなる人数**、操作した人 |
| `RECORD_DELETED` | 削除（第4.15節の全モデル） | 種別、対象のID・名前、**件数（関連データを含む）**、操作した人。案件の削除は第8.1.1節 |
| `ACCESS_LIST_DELETED` / `LIST_DELETED` | ACL・リストの削除（第4.19節） | 対象の名前、操作した人 |
| `CSV_EXPORTED` / `CSV_IMPORTED` | CSVの書き出し・取り込み（第4.18節） | 対象種別、検索・絞り込みの条件、件数、操作した人（取り込みは、取り込み先のリストも） |
| `PARTICIPANT_ADDED_WITH_ACL` | 参加者の追加と同時に、ACLへ閲覧者として追加したとき（第4.16節） | ACL、追加したユーザー、操作した人 |
| `LDAP_OU_IMPORTED`（v1.25、仮） | LDAPのouの読み込みの実行（第6.6節） | 追加・改名・移動・消えたou・重複の件数、LDAPユーザーの所属の更新・見つからない人の件数、成功か失敗か |
| `ORIGINAL_IMAGE_OWNER_CHANGED` | `OWNER_CHANGED`（対象種別＝元画像）で足りるため、**独立の定数は作らない** | — |

**v1.7での追記**：ユーザー別の表示設定（第4.11節）の変更は、本人の見た目の設定にすぎないため、ActionLogには記録しない。

**v1.23での補足（ActionLogの記録）**：①**操作の種別（`action`）は、定数クラスを使わず、文字列を直接書く**（v1.24：`actionlogs/constants.py`は変えない）（見積書DB仕様書の方針と同じ。値の一覧は、実装時に別表で管理する）。②次の操作も記録する：再計算の失敗・手動の再計算（誰が・どのACL（または全件）・成功か失敗か・所要時間）、ユーザーの削除（第4.20節）、ユーザーの再有効化、UserGroupのACLの付け替え、デフォルトのリストの無効化・削除の拒否（拒否した事実）。


## 4.10 DealList／PersonList／見積リスト／キャンペーンリスト／活動リストの無効化（v1.13で拡張）

**目的**：使わなくなったリスト（部署の統廃合、終了したプロジェクト等）を、削除せずに「新規作成の選択肢と管理一覧から退ける」ための仕組み。DealList（案件）・PersonList（パーソン）・見積リスト（帳票）・キャンペーンリスト（キャンペーン）・活動リスト（活動）のいずれにも付き、中に入っている案件・パーソン・帳票・キャンペーン・活動は従来どおり読めるため、データを失わず、権限の再計算も要らない。

**旧FGとの違い**：FG2の「無効」は、旧FGの「新規作成停止（not_use）」に近い。旧FGの「無効化（disabled）」は、リストの中身も編集できなくなる別の働きであり、FG2の「無効」はそこまでは行わない（無効リストの中身の編集可否は「変更しない」で決定）。

**フィールド**：DealList（第4.5節）・PersonList（第4.6節）・見積リスト（第4.12節）・キャンペーンリスト・活動リスト（第4.13節）の5つに「無効」（BooleanField、デフォルトFalse）を追加する。

**無効のときの扱い**：

| 場面 | 無効リストの扱い |
|---|---|
| 新規Deal／Person作成の選択肢（`editable_deal_list_ids()` / `editable_person_list_ids()`、第6.2節） | 出さない。特権バイパス（スーパーユーザーのみ）にも例外なく適用する |
| 見積書・請求書の作成・複製・見積リストの選び直し・「案件なしにする」の選択肢（第4.12節） | 出さない（`editable_quotation_list_ids()`。特権バイパスにも例外なく適用）。すでに無効の見積リストを持っている帳票は、そのまま保てる |
| キャンペーンの作成・キャンペーンリストの選び直し、活動の作成・活動リストの選び直しの選択肢（第4.13節） | 出さない（`editable_campaign_list_ids()`・`editable_activity_list_ids()`。特権バイパスにも例外なく適用）。すでに無効のリストを持っているキャンペーン・活動は、そのまま保てる |
| OriginalImageアップロード（第8.3.5節）・CSVインポート（第8.3.6節）の選択肢 | 出さない（同じ`editable_*_list_ids()`を使うため）。ただしアップロード済みでOCR待ちの間にリストが無効化された場合は、すでに指定済みなので、そのリストを適用する |
| 管理者による既存Deal／Personの付け替え先の選択肢（第4.5節・第4.6節） | 出さない |
| DealList／PersonList／見積リスト／キャンペーンリスト／活動リストの管理一覧（No.17・21・35・39・43） | 既定では除く。「無効も含める」で表示（無効のものには「無効」の印を付ける） |
| 中の案件・パーソン・帳票・キャンペーン・活動の閲覧（`visible_for()`、`accessible_*_list_ids()`、第8章） | **変更しない**（読める） |
| 既存の案件・パーソン・キャンペーン・活動・帳票の編集（`can_edit_*()`、第6.2節・第4.12節・第4.13節） | **変更しない**（v1.23で決定：**無効リストの中のレコードは、検索・編集できるまま**。新規登録の選択肢と、リスト管理一覧から外れるだけ。**アーカイブ済みのレコードは、従来どおり編集できない**。帳票は見積リスト、キャンペーンはキャンペーンリスト、活動は活動リストが無効の場合も同じ） |
| AccessListUserRoleの再計算 | 不要（権限に影響しない、第6.1節） |
| 削除 | 従来どおりPROTECT（所属レコードがある間は削除不可）。無効化は削除の代わりではなく、削除できないリストを退ける手段 |
| AccessList詳細の使用先一覧（第2.3.1.1節） | 「無効」を付けて表示する |

**操作できる人（v1.17で、5リストすべてに書いた）**：第3.4節のとおり、リストの新設・変更・無効化・有効化の権限は、**リストの種類ごと**に分かれている。案件リスト＝`deals.*_deallist`、パーソンリスト＝`persons.*_personlist`、見積リスト（帳票。見積書・請求書とも）＝`quotations.*_quotationlist`、キャンペーンリスト＝`mailings.*_campaignlist`、活動リスト＝`activities.*_activitylist`の、`add`・`change`・`delete`の保有者（無効化・有効化は`change`）。**配布先は、新設のGroup`list_admin`**（第3.4節。業務の管理者Groupには配らない）。操作はActionLogに記録する（第4.9節）。

**v1.20で改訂：操作できる人は、「機能権限 かつ、そのリストのACL管理者（またはスーパーユーザー）」**（決定）。無効化・有効化・リストの変更（参照するACLの差し替え、編集範囲の変更）・**削除**は、上の機能権限を持つだけでは足りず、**そのリストが参照するACLの管理者（`AccessListUserRole`が管理者）であること**も必要である。**ACLの差し替えは、差し替え先のACLについても、操作する人が管理者のものだけを選べる**（現案）。**案件・パーソンの所属リストの付け替え**（第4.5節・第4.6節の管理者操作）は、**付け替え元のリストのACL管理者**で、付け替え先は編集者以上のリストを選ぶ（現案）。新設（add）は、既存のリストがまだないため、機能権限だけで足りる（設定できるACLは、自分が管理者のものだけ）。

**全リストが無効になった場合**：選択肢が0件になるため、第9.1節の「編集可能なリストが0件のユーザー」と同じ扱い（新規作成はエラーで弾く）。**デフォルトリスト（第9.1節）は、無効化も削除もできない**（既存データの移行先と、リスト未指定の元画像（第8.3.4節）の受け皿として常に使えるようにするため）。判別のため、リストに**「デフォルト」フラグ**（BooleanField、デフォルトFalse。別表F）を持たせ、フラグが付いたリストの無効化・削除は、画面でもAdminでも拒否する（ActionLogに拒否を記録、第4.9節）。

**v1.23で決定したこと（無効化・リストの変更）**：①**リストに設定できるACLの選択肢（作成・差し替え）は、操作する人が管理者のACLだけ**（`administrable_access_list_ids(user)`。第2.3.3節）。②**変更・無効化・削除は、そのリストのACL管理者かつ機能権限**（上のとおり。画面No.19・23・37・41・45の備考にも書いた）。③無効リストの中身は、検索・編集できる（上の表）。


**v1.24での補足**：①**5リストのモデル表（第4.5節・第4.6節・第4.12.2節・第4.13.1節・第4.13.2節）に、「デフォルト」フラグ`is_default`（BooleanField、デフォルトFalse）を持つ**。②**案件・パーソンの所属リストの付け替え**は、**機能権限（`change_deallist`／`change_personlist`）かつ、付け替え元のリストのACL管理者かつ、付け替え先が編集者以上のリスト**（ANDで揃えた。第4.5節・第4.6節・第2.3.4節）。③**`list_admin`が`change_accesslist`を持たない場合**：リストのACLの選択肢は、自分が管理者のACLだけなので、リストの新設の前に、**ACLの管理者になる**（ACLを作る人は、自動で管理者）。新設画面で選べるACLが0件のときは、「先に、自分が管理者のアクセスリストを作ってください」と案内する。


## 4.11 ユーザー別の表示設定

### 4.11.1 位置づけ

旧FGにあったユーザー別設定を、案件リスト（DealList）・パーソンリスト（PersonList）・見積リスト（QuotationList）・キャンペーンリスト（CampaignList）・活動リスト（ActivityList）の**5つすべて**に、**最小の項目**で設ける（v1.8で見積リスト、v1.13でキャンペーンリスト・活動リストを追加）。項目は「色（背景色・文字色）」と「非表示」だけである。

- **見た目の設定であり、権限ではない。** AccessList・AccessListUserRoleとは無関係で、権限判定（`visible_for()`、`accessible_*`、`editable_*`、`can_edit_*`）には一切使わない。
- 旧FGにあった「個人の変更権限初期値」は入れない（DealListの編集範囲（第4.5節）と二重になるため）。
- 旧FGにあった「表示名」は後回し（将来対応、第4.11.7節）。

### 4.11.2 モデル

案件リスト用に「DealListPreference」（`deals`アプリ）、パーソンリスト用に「PersonListPreference」（`persons`アプリ）、見積リスト用に「QuotationListPreference」（`quotations`アプリ。v1.8で追加）に加え、キャンペーンリスト用に「CampaignListPreference」（`mailings`アプリ）、活動リスト用に「ActivityListPreference」（`activities`アプリ）の、計5モデルを別々に作る（コーディング名は仮）。共通設計のGenericForeignKeyにしない理由は、ACLEntryで孤児化対策が必要になった経緯（第4.2節）を繰り返さないため、およびFK・CASCADE・一意制約を素直に張れるため。フィールドは5つのモデルで同じ構造とする（v1.17で、3つから直した）。

| フィールド名 | 型 | 説明 |
|---|---|---|
| ID | UUIDField (PK) | |
| ユーザー | FK(CustomUser, CASCADE) | 設定の持ち主 |
| 案件リスト（PersonListPreferenceでは「パーソンリスト」、QuotationListPreferenceでは「見積リスト」、CampaignListPreferenceでは「キャンペーンリスト」、ActivityListPreferenceでは「活動リスト」） | FK(DealList／PersonList／QuotationList／CampaignList／ActivityList, CASCADE) | 設定の対象。リストの削除（所属レコードが空のときだけ可能）を妨げない |
| 背景色 | CharField(7, blank) | `#RRGGBB`形式。空は既定色 |
| 文字色 | CharField(7, blank) | 同上。空は既定色 |
| 非表示 | BooleanField（デフォルトFalse） | Trueなら、本人の一覧・検索から外す（第4.11.4節） |
| 作成日時 | DateTimeField (auto_now_add) | |
| 更新日時 | DateTimeField (auto_now) | |

**制約・索引**：`UniqueConstraint(ユーザー, リスト)`（同じ組み合わせの重複行を許さない。旧FGに一意制約がなく重複行が生じ得たことへの対策、「履歴と経緯」の第12.2節）。ユーザーとリストの2つのFKには、Djangoが自動で付ける索引がそれぞれ付く（ユーザー起点＝本人の設定一覧、リスト起点＝リスト削除時・逆引き）。

### 4.11.3 行の作り方（遅延作成）

- **行が無ければ「表示・既定色」として動く。** 読み出し側は、行が無いことを前提に書くこと。
- 行は、ユーザーが画面で初めて設定を保存したときに作る（`get_or_create`相当）。同時操作で2行できそうになっても、一意制約が守り、後から来た側はIntegrityErrorを受けて更新に切り替える。
- **全ユーザー分の事前生成はしない。** 旧FGはリスト作成時に全ユーザー分を作っていたが、FG2では、ユーザーやリストが増えるたびに行を増やす処理が必要になり、シグナル非発火経路（第6.4節）での取りこぼしの温床にもなるため。
- 一覧画面で色を引くときは、本人の設定をまとめて1回で引いて辞書にし、行ごとのクエリ（N+1）を避ける。

### 4.11.4 「非表示」の意味と適用範囲

- **適用する**：**5種類（案件・パーソン・帳票・キャンペーン・活動）の一覧と検索**、**会社詳細の中の一覧**、**ホームの集計**、各リストの管理一覧（No.17・21・35・39・43）。非表示のリストに属するレコードを、本人の画面から既定で外す（**自分が担当のものも**）。**連動する帳票・活動は、連動先のリストの設定に従う**（帳票・活動がリストを選んでいれば、そのリストの設定。第4.12.3節）。
- **適用しない画面**：**CSVの書き出し、選択欄、詳細画面**。
- **解除**：各画面の「非表示のリストも含める」で、その画面だけ一時的に解除できる。解除の操作は、**一覧・検索と、会社詳細の中の一覧**に置く。ホームの集計には置かない。
- **適用しない**：
  - すべての権限判定（`visible_for()`、`accessible_*_list_ids()`、`editable_*_list_ids()`、`can_edit_*()`、第8.3.3節の元画像の判定（ACLは使わない）、第10.2節・第10.3節）
  - 詳細画面の直リンク、活動履歴・通知からのアクセス
  - 入力フォームの選択肢（新規作成の選択肢から外すのは「非表示」ではなく「無効」、第4.10節）
- **実装位置**：`visible_for()`の中には入れない。一覧・検索のViewが、`visible_for()`の結果に「本人が非表示にしたリストを除く」処理を**後段で別メソッドとして**重ねる（`hidden_deal_list_ids(user)` / `hidden_person_list_ids(user)` / `hidden_quotation_list_ids(user)` / `hidden_campaign_list_ids(user)` / `hidden_activity_list_ids(user)`のようなヘルパー。第6.2節）。見た目の設定が権限判定に紛れ込むと、設定を変えただけで権限判定の結果が変わる事故になるため（第6.2節の特権バイパス集約と同じ考え方）。
- 本人がownerの案件など、別の経路（DealUser、owner）で見えているレコードも、そのリストが非表示なら**一律に外れる**。
- **非表示の警告（最小案）**：色・非表示の設定で、**自分が編集できるリストを、同じ種類のすべてについて非表示にしようとしたとき**（例：編集できる案件リストを全部非表示にする）**だけ**、警告を出す（「編集できるリストをすべて非表示にすると、自分が扱う案件が一覧に出なくなります。『非表示のリストも含める』で見られます」）。それ以外の設定では、警告を出さない。

### 4.11.5 色

- 色は`#RRGGBB`形式だけを受け付ける（スタイルに直接埋め込むため、形式の検証は必須）。
- 色だけで区別させず、リスト名の文字を必ず併記する（HIGの方針）。
- 適用先は、リスト名のバッジ・見出し、一覧のリスト名欄。具体的なデザインはHIG・app.css準拠で別途。

### 4.11.6 書き込みの条件と検証

- 本人の行だけを作成・更新できる。他人の設定は見られず、変更もできない。
- 保存時に、そのリストが本人の`accessible_*_list_ids(user)`に含まれることを検証する。含まれないリストの設定は受け付けない（リストの存在確認に使われないようにするため。「見えてはいけないものを見せない」方針）。
- 機能レベル権限は要らない（ログインしていれば誰でも自分の設定を変えられる）。

### 4.11.7 将来対応・扱わないもの

- **表示名**（ユーザーごとにリストへ付ける別名）：旧FGにあったが後回し。入れるときは同じモデルに項目を足す。
- **個人の変更権限初期値**：入れない（DealListの編集範囲と二重になる）。
- **個人別の「新規作成に使わない」**：入れない（項目を最小に絞るため。リスト全体で退けたい場合は「無効」、第4.10節）。「履歴と経緯」の第15章に記録する。

### 4.11.8 退職・権限喪失

行は残してよい。権限を失ったリストは本人の一覧に出ないため、設定は効かない。権限が戻れば設定も戻る。AccessListUserRoleの再計算は不要（第6.1節）。

## 4.12 見積書・請求書（帳票）のACL対象化と、見積リスト

### 4.12.1 方針（たんたんの決定）

見積書・請求書（以下「帳票」）も、データレベル権限（ACL）の対象にする。帳票のアクセス権は、次の2通りのどちらかである。

| 帳票のアクセス権 | 帳票の見積リスト欄 | 判定に使うACL |
|---|---|---|
| **案件に連動**（既定。案件がある帳票だけ） | 空 | **案件の判定そのまま**（案件リストのACLと、案件のowner・DealUser。閲覧は`can_view_deal()`、編集は`can_edit_deal()`と同じ。第8.5節。v1.20で、早見表と書き方をそろえた） |
| **見積リストを選んだ帳票**（案件の有無を問わない） | 値あり | 選んだ見積リストのACL |

- **案件がある帳票**：既定は「案件に連動」。案件の案件リストを付け替えると、帳票も追従する。**案件のACLと分けたいときは、帳票の作成・編集画面で、自分に編集権限のある見積リストを選び直せる**。選び直した帳票は、案件の案件リストを付け替えても追従せず、選んだ見積リストのままになる。「案件に連動」へ戻す操作を用意する。
- **選び直せる人**：**案件を編集できる人（案件の編集者以上）**。ただし、選び直す画面で「案件を見られる人のうち、この帳票を見られなくなる人」を一覧で見せ、確認してから実行する。選び直した帳票の詳細画面には「案件と別のアクセス権です」の帯を出す。**案件のACLと帳票のACLがずれている状態を、見える形にする**（案件は見えるのに帳票は見えない人、またはその逆が生じ得るため。詳細は第4.12.4節・第8.6節）。
- **案件がない帳票**：作成するユーザーが、**自分に編集権限のある見積リストを選ぶ**（必須）。旧FGの日報リスト・タスクリストなどと同じ方式。編集権限のある見積リストが0件のユーザーは、案件がない帳票を作れない（案件・パーソンと同じ。第9.1節）。
- **選択欄**：案件がある帳票では、初期値が「案件と同じアクセス権（案件に連動）」で、そのほかの選択肢が、自分が編集者以上の見積リスト。案件がない帳票では、「案件に連動」の選択肢はなく、初期値も置かない（第4.5節と同じ）。

**既定を「連動」にする理由**：見積書DB仕様書v0.6.32 §13.1の現行ルール「案件がある帳票は案件の権限に従う」と同じ結果になり、導入しても案件がある帳票の見え方は変わらない。作成時にコピーする方式だと、案件の案件リストを付け替えたとき、帳票だけ古いまま残り、案件を見られない人が帳票を見られる（または逆）食い違いが生じる。連動は、ACLを分ける必要がないときの食い違いを防ぐ。

**案件リストを流用せず見積リストを新設する理由**：帳票を扱う人の集合（経理・事務など）は、案件を扱う人の集合と一致するとは限らない。また、案件リストの編集範囲（案件のオーナー・参加者）は帳票に当てはまらない。案件がない帳票を案件リストに混ぜると、案件リストの管理も分かりにくくなる。

見積書DB仕様書の暫定ルール「案件がない帳票は作成者本人と帳票管理者グループ」（§13.1・§19・§20）は、これで置き換える。作成者の特例は閲覧だけとし、帳票管理者グループの全件バイパスもやめ、データの閲覧・編集はACLで統一すると決めた（v1.10。機能の権限はロールで別に判定する。第8.5節・「履歴と経緯」の第15章）。

### 4.12.2 見積リスト（QuotationList、`quotations`アプリ）

DealList（第4.5節）と同じ構造とする。請求書も同じ見積リストを使う（帳票ごとに分けない）。

| フィールド名 | 型 | 説明 |
|---|---|---|
| ID | UUIDField (PK) | |
| 名前 | CharField(100) | |
| 説明 | TextField (blank) | |
| アクセスリスト | FK(AccessList, PROTECT) | 複数の見積リストが同じAccessListを参照できる（多対1） |
| 編集範囲 | CharField(choices) | `creator_only`（作成者のみ。**判定はowner**。ACL管理者も編集できる）／`all_editors`（リスト編集者全員）の**2段階**。帳票には「参加者」にあたる概念がないため、PersonList（第4.6節）と同じ。モデルの既定値は`all_editors`（初期設定で作るデフォルトのリストは`creator_only`、第9.1節） |
| 無効 | BooleanField（デフォルトFalse） | 第4.10節 |
| デフォルト（`is_default`） | BooleanField（デフォルトFalse） | 第4.10節。Trueのリストは、種類ごとに1件だけ（部分一意制約）。無効化・削除は拒否 |
| 作成者 | FK(CustomUser, PROTECT) | |
| 作成日時／更新日時 | DateTimeField | |

- ユーザー別の表示設定（色・非表示）は、QuotationListPreferenceで持つ（第4.11節、v1.8）。
- 見積リストの新設・変更・無効化に必要な権限は、第3.4節のとおり。画面は第2.3.7節（無効化・有効化は第2.3.5節）。
- Django Adminからの付け替え迂回防止（第4.5節）も、同じ考え方で適用する。

### 4.12.3 帳票側のフィールドと実効のリスト

| 日本語名 | 型 | 説明 |
|---|---|---|
| 見積リスト | FK(QuotationList, PROTECT, **null=True**) | **空は「案件に連動」、値ありは「見積リストを選んだ帳票」**。related_nameは`quotations`／`invoices`（第4.7節） |

- **判定用の担当者**：`Quotation.owner`・`Invoice.owner`（仮。FK(CustomUser, PROTECT, NOT NULL)。初期値は作成者）を持たせる。見積リストの編集範囲`creator_only`の「作成者」は、**ownerで判定する**。`created_by`は履歴として残し、退職時にも付け替えない。退職時はownerを引継者へ付け替える（第4.14節）。
- **制約**：「**案件が空なら、見積リストは空でない**」（案件がない帳票は、必ず見積リストを持つ）。DBの`CheckConstraint`、モデルの検証、サービス関数の検証の3か所で守る（見積書DB仕様書の「会社か相手先担当者のどちらかは必須」と同じ作り）。案件があって見積リストもある帳票（ACLを分けた帳票）は許す。
- **案件を削除したとき**：連動中の帳票が案件の削除で見積リストも案件も持たなくなると、上記の制約に違反する。しかし見積書・請求書の「案件」への参照は**削除禁止（PROTECT）**であり（見積書DB仕様書§6.1・§10.1）、帳票がぶら下がっている案件は削除できないため、この状態は起きない。この参照を将来PROTECT以外に変える場合は、削除の前に見積リストの選択を必須にすること（見積書DB仕様書の定義との突合は「履歴と経緯」の第15章）。
- **実効のアクセスリスト**：見積リストがあれば見積リストのAccessList、なければ案件の案件リストのAccessListを指す。**判定ロジックは、帳票の見積リストや案件のリストを直接読まず、必ず「どちらのACLを見るか」を1か所で決める取得口（仮：`effective_access_list`）を経由する**。表示設定の「非表示」（第4.11節）や色が参照する**実効のリスト**（連動なら案件の案件リスト、見積リストを選んでいればその見積リスト）も、同じ取得口から得る。

### 4.12.4 操作ごとの扱い

| 操作 | 帳票の見積リストの扱い |
|---|---|
| 案件がある帳票を作る | 既定は空（案件に連動）。作成画面で、自分が編集者以上の見積リストを選ぶこともできる（選び直しと同じ確認画面を通す） |
| 案件がない帳票を作る | **選択必須**。選択肢は`editable_quotation_list_ids(user)`（編集者以上、無効を除く）。自動の既定値は置かない |
| 見積書から請求書を作る | **見積書の設定を初期値としてコピー**する（見積書が連動なら請求書も連動、見積リストを選んでいれば同じ見積リストが初期値）。作成画面で変更できる。作成後は見積書と連動しない（請求書は経理が別に扱うことがあるため） |
| 複製 | 複製先が案件あり→初期値は「案件に連動」。案件なし→選択必須（複製元が見積リストを持っていれば、それを初期値にする） |
| 改訂（枝番） | 改訂元と同じ（連動なら連動、見積リストを選んでいれば同じ見積リスト） |
| **見積リストの選び直し・「案件に連動」へ戻す**（案件がある帳票） | 帳票の編集画面で行う。選び先は、自分が編集者以上の見積リスト。連動へ戻すと、帳票の見積リストを空にする。**確認画面を必ず通す**（下記）。操作ログの種別は第4.9節 |
| 見積リストの選び直し（案件がない帳票） | 自分が編集者以上の別の見積リストへ付け替えられる。連動へ戻す選択肢はない。確認画面を通す |
| 案件の付け替え（案件ありのまま） | 連動中の帳票は、新しい案件の案件リストに追従する（閲覧範囲が変わる旨を警告）。見積リストを選んだ帳票は、見積リストのまま変わらない |
| 「案件なしにする」 | 連動中の帳票は、**見積リストの選択必須**（初期値は置かない）。見積リストを選んだ帳票は、そのまま見積リストを保つ |
| 案件の紐づけ（案件なし→案件あり） | 紐づけの画面で「案件に連動する」か「いまの見積リストのまま」を選ぶ（**初期値は「案件に連動」**）。確定後・発行済でも紐づけられるため、閲覧範囲が変わる旨を警告する |
| 案件側の案件リストの付け替え（管理者） | 連動中の帳票は追従する。見積リストを選んだ帳票は影響を受けない。付け替え画面に、「案件に連動していない帳票がN件ある」ことを件数で示す（現案） |
| アーカイブ・解除 | リストや権限判定は変わらない |

- **選び直し・連動へ戻す操作ができる人**：
  - **案件がある帳票**：**案件を編集できる人**（`can_edit_deal()`、つまり案件の案件リストで編集者以上など）であり、かつ、その帳票を編集できる人（現行の帳票の編集判定。確定後は見積書DB仕様書の「案件の紐づけ」と同じく「確定」権限も要る）。選び先の見積リストは、自分が編集者以上のもの（連動へ戻す場合は不要）。
  - **案件がない帳票**：その帳票を編集できる人。選び先の見積リストは、自分が編集者以上のもの。
  - **アーカイブ済みの帳票は拒否**（見積書DB仕様書§16.4の方針どおり、サービス層で拒否する）。
  - 検討した案：(1) 案件の案件リストのACLで「管理者」レベルの人だけ（最も厳しい）、(2) **案件を編集できる人＋確認画面＋帯（採用）**、(3) 帳票を編集できる人なら誰でも（警告のみ）。(2)は、ずれを作れる人を案件の編集者に限りつつ、確認画面と帯でずれを見える形にする、という中間案である。
- **確認画面**：実行前に「**案件を見られる人のうち、この帳票を見られなくなる人**」を、氏名・所属・案件リストでの権限レベルつきで一覧する（人数が多いときはページ分割）。あわせて、「**案件を見られないが、この帳票を新たに見られるようになる人**」も同じ形式で一覧する（広がる側の事故防止。v1.10で、人数だけの案から変更）。一覧は、案件を閲覧できる人（案件リストのAccessListUserRole、案件のowner・DealUser）と、選び先のACLで閲覧できる人（AccessListUserRole）との**差**で作る。特権で常に見られる人（スーパーユーザー等）は差に含めない。機能レベル権限は考慮せず、データレベルだけの差とする。「連動へ戻す」では向きを逆にする（いまこの帳票を見られる人のうち、戻した後に見られなくなる人）。確認してから実行する。
- **選び直す画面の注意**：選び直す画面（確認画面の前の選択画面）の先頭にも、帯と同じ注意を出す（「案件と別のアクセス権になります。案件を見られる人と、この帳票を見られる人が違ってきます」）。
- **確認済みの印は、実行時に差分を計算し直す**：確認画面を出した時点の「見られなくなる人」「新たに見られるようになる人」の組から、**印**（確認した内容を表す、有効時間つきのもの）を作り、画面に持たせる。**実行時**に、Service層が、(1)印があること、(2)**実行時点で差分を計算し直し**、印の内容と同じであること、(3)対象の帳票・選び先の見積リストが、印を作った時点と同じであること、を確かめる。**1つでも違えば、実行せず**、最新の差分で**確認画面に戻す**（人の追加・異動・ACLの変更が、確認と実行の間に起きたときの事故を防ぐ）。Personのマージの確認画面（第10.1節）も、同じ作りである。
- **帯**：見積リストを選んだ案件ありの帳票の詳細画面に、「案件と別のアクセス権です（見積リスト：名前）。案件に連動へ戻す」の帯を出す（第8.6節）。一覧には小さな印を付ける。
- **操作者自身が編集できなくなる操作は拒否する**（例：連動へ戻した結果、自分がその案件を編集できなくなる場合。見積リストの選び先は編集者以上に限るため、これは主に連動へ戻す場合に起きる）。
- 見積リストの選び直し・連動へ戻す操作は、すべて操作ログに記録する（第4.9節）。

**v1.23での補足（再選択の確認画面）**：①確認画面の「見えなくなる人」の差分には、**作成者の閲覧特例（作成者`created_by`は、リストの権限を失っても閲覧だけできる。第8.5節）で見え続ける人は、差分から除く**と、画面に注記する。②確認済みの印（差分を再計算して照合する仕組み）は、**新規作成時**は、**「作成対象（案件）＋選び先の見積リスト＋差分」を一緒に印のキーにする**。キーが違えば、確認画面へ戻す。


### 4.12.5 見積リスト用のヘルパーと、帳票管理者の扱い

`accessible_quotation_list_ids(user)`と`editable_quotation_list_ids(user)`の引数・戻り値・特権バイパスは、第6.2節の表のとおり。置き場所は`quotations`アプリ（`quotations/permissions.py`）とし、`permissions`アプリのAccessListServiceは`quotations`を参照しない（循環importを避ける）。

**データの権限はACLで統一し、機能の権限はロールで別に判定する（たんたんの決定、C）**：

- 帳票のデータの閲覧・編集は、**ACL（案件に連動の帳票は案件の案件リスト、見積リストを選んだ帳票は見積リスト）だけ**で決める。機能レベルの権限（ロール、第3章）は別に判定し、両方を満たしたときだけ操作できる（AND）。
- **帳票管理者グループ（`document_admin`）の全件バイパスは、やめる**。見積書DB仕様書v0.6.32では、帳票管理者は案件の判定を省略してすべての帳票を閲覧・編集できたが、この「データの判定の省略」を廃止する。帳票管理者グループは、機能レベルの権限（自社設定・品目の管理など）を配るグループとして残る。
- **特権バイパスは、スーパーユーザーだけ**（障害時・設定ミスの救済。v1.11で、案件・パーソンの`view_all_*`・`edit_all_*`も廃止し、ACLの対象すべてで同じ扱いに統一した。第6.2節）。見積リスト用ヘルパーの特権バイパスも、スーパーユーザーのみ（専用の`*_all_*`権限は作らない）。
- **経理の扱い（v1.25で整理。編集の例外は設けない）**：経理は、請求書を作ったり直したりしないため、**帳票管理者・経理への編集の例外は設けない**。帳票の編集は、他の人と同じく、**ACL（編集者以上）と機能権限（ロール）のAND**で決める。経理が全帳票を**見る**必要があるときは、ユーザー管理者が経理用のUserGroup（または部署）を使い、全社用の見積リスト・案件リストのACLに**閲覧者**の行を足す（経理専用のひな形は置かない）。あわせて、帳票の閲覧の機能権限を持つロールを割り当てる。これで、経理は全帳票を確認でき、帳票や案件は変更できない（デフォルトの全社公開のままなら、行を足さなくても見られる）。
- 並び順は先勝ち（第5.1節）。経理の行（閲覧者）を、**自部署などの編集者の行より後ろ**に置く（閲覧者の行を先に置くと、同じ人の編集者の行が効かなくなる。第5.4節）。
- 見積書DB仕様書の改訂が必要（「履歴と経緯」の第15章）。
- **帳票の作成者の閲覧特例との関係**：帳票の作成者`created_by`は、リストの権限を失っても**閲覧だけ**できる（編集は不可。第8.5節）。この特例は、判定用のownerとは別（履歴の`created_by`に基づく）。編集の「作成者」判定（`creator_only`）にはownerを使う。

### 4.12.6 削除・管理一覧

見積リストは、帳票から参照されている間は削除できない（PROTECT）。管理一覧には、リストごとの帳票数を出す（任意）。

### 4.12.7 マイグレーション

`quotations`アプリのマイグレーションは、`permissions`（AccessList）に依存する。既存データの移行は第9.2節を参照。

## 4.13 キャンペーンと活動のACL対象化

**方針（たんたんの決定）**：キャンペーン（配信キャンペーン）と活動（活動履歴）も、案件・パーソン・帳票と同じく、ACLだけで判定する。上長や管理者が他人のキャンペーン・活動を見る運用は、ACLのリストに入れて実現する。v1.12の暫定（キャンペーンは所有者だけ、社内活動は当事者だけ）は廃止する。例外はスーパーユーザーだけ（第6.2節）。機能レベルの権限（ロール、`view_campaign`・`change_activity`・`send_campaign`など）は別に判定し、ACLとANDにする。

### 4.13.1 キャンペーンリスト（CampaignList、`mailings`アプリ）

DealList（第4.5節）と同じ構造とする。

| フィールド名 | 型 | 説明 |
|---|---|---|
| ID | UUIDField (PK) | |
| 名前 | CharField(100) | |
| 説明 | TextField (blank) | |
| アクセスリスト | FK(AccessList, PROTECT) | 複数のキャンペーンリストが同じAccessListを参照できる |
| 編集範囲 | CharField(choices) | `creator_only`（作成者のみ。**判定はowner**。ACL管理者も編集できる）／`all_editors`（リスト編集者全員）の**2段階**。キャンペーンには「参加者」にあたる概念がないため（案件の参加者に相当するものを持たない）。デフォルトは`creator_only`（配信は誤操作の影響が大きいため。**v1.21で決定**） |
| 無効 | BooleanField（デフォルトFalse） | 第4.10節 |
| デフォルト（`is_default`） | BooleanField（デフォルトFalse） | 第4.10節。Trueのリストは、種類ごとに1件だけ（部分一意制約）。無効化・削除は拒否 |
| 作成者 | FK(CustomUser, PROTECT) | |
| 作成日時／更新日時 | DateTimeField | |

- **キャンペーン側**：`Campaign.キャンペーンリスト`をFK(CampaignList, PROTECT, NOT NULL)で持つ。作成時に、**自分に編集権限のあるキャンペーンリスト**（`editable_campaign_list_ids(user)`）から必ず選ぶ。**0件なら作成できない**（案件・パーソンと同じ）。選び直しは、キャンペーンを編集できる人が、自分が編集できる別のキャンペーンリストへ、確認画面（見られなくなる人・新たに見られるようになる人の一覧）を経て行う（第4.12.4節の帳票と同じ作り）。
- **操作ごとの判定**：閲覧＝リストの閲覧者以上、かつ機能権限`mailings.view_campaign`。編集（配信前の内容変更）＝リストの編集者以上、かつ編集範囲、かつ`change_campaign`。**配信の実行**＝編集と同じ判定、かつ`send_campaign`。配信レポートの閲覧＝閲覧と同じ。作成者特例は設けない（帳票・案件と同じ）。
- **退職者・所有者の変更**：キャンペーンには判定用の`owner`（担当者）を持たせる（v1.15。初期値は作成者。`creator_only`の「作成者」はownerで判定する）。作成者が退職したときは、**第4.14節の引継ぎ（引継者を指定して退職）を前提**に、ownerを引継者へ付け替える。第8.6節のずれの通知を、キャンペーンにも適用する。

### 4.13.2 活動リスト（ActivityList、`activities`アプリ）

| フィールド名 | 型 | 説明 |
|---|---|---|
| ID | UUIDField (PK) | |
| 名前 | CharField(100) | |
| 説明 | TextField (blank) | |
| アクセスリスト | FK(AccessList, PROTECT) | |
| 編集範囲 | CharField(choices) | `creator_only`（作成者のみ。**判定はowner**。ACL管理者も編集できる）／`creator_and_participants`（作成者と参加者＝ownerと同席者）／`all_editors`（リスト編集者全員）の**3段階**。旧FGの日報リストの`default_permission`の3択を参考にした（「履歴と経緯」の第12.6節）。デフォルトは`creator_and_participants`（**v1.21で決定**） |
| 無効 | BooleanField（デフォルトFalse） | 第4.10節 |
| デフォルト（`is_default`） | BooleanField（デフォルトFalse） | 第4.10節。Trueのリストは、種類ごとに1件だけ（部分一意制約）。無効化・削除は拒否 |
| 作成者 | FK(CustomUser, PROTECT) | |
| 作成日時／更新日時 | DateTimeField | |

- **活動側**：`Activity.活動リスト`をFK(ActivityList, PROTECT, **null=True**)で持つ。**空は「案件・キャンペーンのACLに連動」、値ありは「活動リストを選んだ活動」**。
- **判定用の担当者**：`Activity.owner`（仮。FK(CustomUser, PROTECT, NOT NULL)。初期値は「**作成者`created_by`、なければ実施者`user`、なければ案件のowner**」。3段目まで空なら、移行前の一覧で管理者が手で決める（第9.2.2節）。理由：旧仕様の自動作成データ、ユーザーの削除（`created_by`・実施者はSET_NULL）、管理画面での作成では、作成者・実施者が欠けうるため。参考：調査した開発DBは、活動25件中、作成者が空なのは1件だった）を持たせる。活動の編集範囲の「作成者」は、**ownerで判定する**。実施者`user`・作成者`created_by`・同席者は**事実の記録**なので、退職時にも付け替えない（第4.14節）。
- **制約**：「**案件もキャンペーンも空なら、活動リストは空でない**」（社内活動は必ず活動リストを持つ）。DBの`CheckConstraint`、モデルの検証、サービス関数の検証の3か所で守る。案件を削除するとき、連動中の活動が案件を失うと、この制約に違反する。そのため、**案件の削除は、確認画面で、関連データ（活動など）も一緒に消すかを聞いてから行う**（第8.1.1節。決定）。`Activity`の案件FK・キャンペーンFKは、取りこぼしを防ぐ安全網として**PROTECT**にする（案件管理機能仕様書v1.16の現行はSET_NULLのため、改訂が必要。「履歴と経緯」の第15章）。
- **実効のアクセスリスト**：活動リストがあればそのAccessList、なければ案件の案件リスト、案件がなければキャンペーンのキャンペーンリストのAccessListを指す。判定ロジックは、必ず取得口（仮：`effective_activity_access_list`）を経由する。

### 4.13.3 活動の操作ごとの扱い

| 操作 | 連動中（案件またはキャンペーンのACL） | 活動リストを選んだ活動 |
|---|---|---|
| 閲覧 | 案件の`can_view_deal`／キャンペーンの閲覧判定。**または当事者（実施者・作成者・同席者。閲覧のみの特例。見えるのは活動の内容と添付だけ、第8.2節）** | 活動リストの閲覧者以上。**または当事者（同左）** |
| 編集 | 連動先のACLで編集者以上、かつ担当者（`owner`）または同席者（編集範囲`creator_and_participants`相当）。**または連動先のACL管理者**。かつ`change_activity` | 活動リストの編集者以上、かつ編集範囲、かつ`change_activity` |
| アーカイブ・解除 | 担当者（`owner`。今も編集者以上のとき）、または連動先のACLの管理者、スーパーユーザー。かつ`change_activity` | 担当者（`owner`。今も編集者以上のとき）、または活動リストのACL管理者、スーパーユーザー。かつ`change_activity` |
| 作成 | 案件・キャンペーンを選べる人（`editable_*`の判定）。連動で作る | 自分に編集権限のある活動リスト（`editable_activity_list_ids`）から必ず選ぶ。0件なら、案件・キャンペーンに紐づかない活動は作成できない |
| 選び直し | 活動を編集できる人が、自分が編集できる活動リストへ分けられる（確認画面、第4.12.4節と同じ作り）。「連動に戻す」もできる | 同左 |

- **キャンペーンに紐づく活動の扱い**：**案件に紐づく帳票（第4.12.1節）と同じ形**にする。(1)**既定は「キャンペーンのACLに連動」**（キャンペーンリストの閲覧者以上が、そのキャンペーンのフォロー記録も見られる。上長が配信レポートを見られる人は、フォロー記録も見られるのが自然なため）。(2)**活動リストも選べる**（選び直しで、自分が編集できる活動リストへ分けられる。「連動に戻す」もできる。確認画面は第4.12.4節と同じ作り）。(3)**案件とキャンペーンの両方に紐づく活動は、案件が優先**（下の項目。案件管理機能仕様書v1.16 §7.3の現行の判定順と同じ）。検討した他の案（活動リストを必ず選ぶ、キャンペーンの作成者だけ）は採らなかった。（v1.23以降：DBの制約で、案件とキャンペーンの両方は設定できない）
- **連動中の活動の編集範囲が、常に「担当者（owner）・同席者」になる理由**：連動中の活動は、活動リストを持たないため、**活動自身の編集範囲の設定がない**。案件リストの編集範囲（`creator_only`／`creator_and_participants`／`all_editors`）は、**案件の編集範囲**であり、活動には**引き継がない**。連動中の活動の編集範囲は、**活動側の固定ルール**（担当者`owner`と同席者。`creator_and_participants`相当）である。**連動先のACL管理者は、これに加えて編集できる**（v1.23の決定）。理由：活動は個人の記録（日報など）であり、案件の編集範囲が`all_editors`でも、案件の編集者全員が他人の活動を書き換えられるのは望ましくないため。他の範囲にしたい活動は、活動リストを選ぶ（編集範囲を持てる）。
- **案件とキャンペーンの両方に紐づく活動**：**DBの制約で、両方は設定できない**（v1.23。どちらか一方だけ。現行の判定順の案件優先は、制約より前の旧データの保険として残す。移行前に、両方を持つ活動がないかを検査する）。
- 活動リストの新設・変更・無効化に必要な権限は、第3.4節のとおり。画面は第2.3.8節。

**v1.24での補足（第4.13.3節）**：①**活動のアーカイブ・解除は、活動のownerと、そのリスト（連動中は、案件・キャンペーンのACL）の管理者、スーパーユーザーだけ**（上の表。第4.15節）。②**案件とキャンペーンの両方に紐づく活動は、DB制約で作れない**（`Activity`の`CheckConstraint`は、`deal`・`campaign`の排他と、両方が空のときは`activity_list`が必須、の1つの式にする。ほかのフィールド名は混ぜない）。**`main`には、すでにこの制約がある**。③**活動の閲覧特例（実施者・作成者・同席者）で見えるときは、「内容」に加えて、添付も見える**（現行のコードでも、添付が見える）。④**添付の削除は、元のレコード（案件・活動・帳票）を直せる人**（第4.15節の表に追加）。

**v1.24での補足（キャンペーンの複製）**：キャンペーンを複製したときは、**複製した人が、新しいキャンペーンのowner**になる。**リストは、複製した人が選び直す**（編集者以上のリストだけ。第4.13.1節）。


### 4.13.4 表示設定（CampaignListPreference・ActivityListPreference）

第4.11節と同じ形（ユーザー・リスト・背景色・文字色・非表示、`UniqueConstraint(ユーザー, リスト)`、遅延作成、CASCADE）で、キャンペーンリスト用に`mailings`アプリ、活動リスト用に`activities`アプリへ、別々のモデルとして追加する。「非表示」は権限ではなく、`visible_for()`の後段で、一覧・検索に対してだけかける（第4.11.4節）。

### 4.13.5 マイグレーション

`mailings`・`activities`のマイグレーションは、`permissions`（AccessList）に依存する。既存データの移行は第9.2.1節を参照。

## 4.14 退職時の引継ぎ（v1.15で改訂。機能の仕様は別に作る）

**方針（たんたんの決定）**：作成者が退職したときに`creator_only`のレコードが詰まる問題に、「**退職者のレコードだけ`all_editors`にする**」という特例は設けない。代わりに、**退職は「引継者を指定して退職」とし、そのユーザーが担当しているレコードの「判定用の担当者（owner）」を、引継者へ一括で付け替える**。

**付け替えるのは「判定用の担当者」だけ**：活動の実施者のような**事実の記録は付け替えない**。権限の判定に使う項目と、事実・履歴の項目を、分けて持つ。

| 対象 | 付け替える（判定用の担当者） | 付け替えない（事実・履歴） |
|---|---|---|
| 案件（Deal） | `owner`（既存） | `created_by` |
| 活動（Activity） | `owner`（第4.13.2節） | 実施者`user`、作成者`created_by`、同席者（ActivityUser） |
| 帳票（見積書・請求書） | `owner`（第4.12.3節） | `created_by` |
| キャンペーン | `owner`（第4.13.1節） | `created_by` |
| 元画像（OriginalImage） | `owner`（第8.3.3節。最初の値はアップロード者） | アップロード者`user`（事実の記録。付け替えない。アップロード者は、owner変更後も元画像を見られる） |
| Contact | **ownerを持たない**（付け替える項目はない） | `created_by`（**作成者特例だけで判定する**。第8.3.4節。退職しても付け替えない） |
| リストの`created_by`、DealUser（参加者）、ACL管理者 | 付け替えない。ACL管理者は、最後の管理者ガード（第4.2.1節）で扱う | — |

- **ownerの意味**：`creator_only`・`creator_and_participants`の「作成者」は、**ownerで判定する**。ownerの初期値は、案件は担当者、活動は「作成者、なければ実施者、なければ案件のowner」、帳票・キャンペーンは**作成者**。退職・異動のときだけ、付け替える。
- **閲覧特例との関係**：帳票の作成者・活動の当事者の**閲覧特例**（第8.5節・第8.2節）は、事実の記録（`created_by`・実施者・同席者）に基づくため、付け替えない。

**退職の処理の流れ（案。別の仕様書で確定する）**：①引継者を指定（必須）②残件の一覧を表示（担当の未了の案件・下書きの帳票・予約配信中のキャンペーン・最近の活動、**唯一の管理者になっているACL**）③**引継者の権限の確認**（付け替える先のリストで、引継者が編集者以上か）④確認画面を経て**一括実行（1つのtransaction）**⑤ActionLogに記録（**1件に集約**し、引継者・対象種別ごとの件数を`data`に入れる。レコードごとには記録しない）。

- **引継者の権限が足りないとき**：引継者が、付け替え先のリストで**編集者未満**（閲覧者・権限なし）なら、確認画面に警告を出し、その行に「**引継者をそのリストのACLに編集者として追加する**」ボタンを置く。**1操作**で追加できる（追加は、操作者がそのACLの管理者のときだけ。そうでなければ、警告だけを出し、管理者へ依頼する）。追加する行は、先勝ち（第5.1節）を壊さないよう、管理者の行の次に置く。**追加後に再計算して、引継者が編集者以上になったかを確認する**。効かない場合（先に閲覧者・未設定の行が当たっているなど）は、行をさらに前（管理者の行の次）へ入れ直すか、管理者に依頼する案内を出す。
- **退職者が唯一の管理者のACLがあれば、退職を止める**（第4.2.1節。先に別の管理者を追加させる）。

**v1.24での補足（退職処理と元画像）**：①**既存の退職処理（`accounts/services.py`の`retire_user`）は、今は`managed_by`だけを引継ぎ先へ付け替える**。v1.24で、**退職処理が、判定用のowner（案件・活動・帳票・キャンペーン・元画像）も、引継者へ一括で付け替える**ように、接続する（第4.14節の画面の引継ぎと、同じtransaction）。`managed_by`の付け替えは残す（表示用の担当者。権限の判定には使わない）。②**元画像（リストを持たない）のownerの手動変更**は、**現owner本人とスーパーユーザーだけ**（第8.3.3節）。


### 4.14.1 ownerの手動変更（退職以外）

退職以外のとき（担当の交代、誤入力の訂正など）の、ownerの手動変更は、次のとおり。

| 項目 | 内容 |
|---|---|
| 変更できる人（v1.18で条件を追加） | **現ownerの本人（ただし、現ownerが、そのレコードの実効のリストで、まだ実効の編集者以上であること。編集者未満になったレコードは、本人は変更できず、管理者かスーパーユーザーが付け替える）**、そのレコードの**実効のリストの管理者レベルの人**、**スーパーユーザー**の3者だけ（現ownerが退職済みで本人が不在のときは、管理者とスーパーユーザーだけ。案件は案件リスト、活動は実効のリスト〔案件・キャンペーンに連動なら、そのリスト。活動リストを選んでいれば活動リスト〕、帳票は実効の見積リストまたは案件リスト、キャンペーンはキャンペーンリスト）。現owner以外の編集者であるだけでは、変更できない |
| 変更先（移譲先） | **そのリストの実効の編集者以上**（AccessListUserRoleを**再計算した後の判定**。`editable_*_list_ids()`と同じ基準）の、有効な（退職していない）ユーザー。選択肢に、権限のない人・退職済みの人は出さない。変更直前に判定し直す |
| 記録 | ActionLogに記録する（旧owner・新owner・対象種別・件数）。定数は`OWNER_CHANGED`（仮） |
| 画面 | 各レコードの詳細画面（第2.3.4節）。変更後は、第8.6節の帯（ownerがリストで編集者以上でない）で、ずれを確認できる |
| 元画像（リストを持たない） | 上の表の例外。ownerを変えられるのは、現owner本人とスーパーユーザーだけ。変更先は有効なユーザー（第8.3.3節） |

- 案件管理機能仕様書v1.16にある既存の案件の担当者の変更の権限は、この表に合わせて改訂する（「履歴と経緯」の第15章）。
- 退職の引継ぎ（第4.14節）は、この手動変更とは別の経路で、一括で行う（権限は、退職の処理の権限による）。

**ガード・即時再計算の先後と、別仕様書との境界**：①画面・サービス層のガード（引継者の指定、最後の管理者、引継者の権限の確認）→②付け替えと退職の保存（同じtransaction）→③`user_post_save`シグナルによる即時再計算（退職者のアクセスの即時剥奪。第6.1節）→④保存が確定した後にセッションの削除、の順に動く。**画面を通らない無効化（管理コマンドや直接の操作など）は、画面のガードを通らない**ため、③と④だけが働く（引継ぎはされない）。その漏れは、夜間の検出（第6.3節）で拾う。**別仕様書に委ねる範囲**：退職画面のUI、残件一覧の作り方、引継者の選び方、引継ぎ対象の最終的な洗い出し、通知。**本書で定める範囲**：owner項目の定義と判定への影響、付け替える・付け替えない項目、最後の管理者のガード、夜間の検出。

**退職の処理の順番**：**新しい仕組みは作らない**。今の`retire_user`の流れに、ownerの付け替えを足す。(1)引継者を指定して検証する（必須。退職者が唯一の管理者のACLがないかも見る）→(2)残件の一覧を出し、引継者の権限を確認する→(3)1つのtransactionの中で、ownerを付け替え、ユーザーを無効化し、ActionLogを1件に集約して記録する→(4)保存が確定した後に、セッションを切る。退職は`is_active=False`で表す（退職用の項目は足さない）。

**無効化した人のセッションを切る**：今の部品（django-auth-ldap 5.3.0）は、ログイン中の人の`is_active`を確認しないため、LDAPでログイン中の人は、無効化しても使い続けられる。`is_active`がTrueからFalseになったとき（退職の処理・管理画面など、保存を通る経路すべて）は、**保存が確定した後（コミット後）に、その人のセッションをすべて削除する**（既存の`revoke_user_sessions`を使う）。`QuerySet.update()`などシグナルを通らない経路では、明示的に呼ぶ。


## 4.15 削除・アーカイブの権限（全モデル共通の表）

**決定（たんたん）**：**削除できるのは、そのレコードのowner、そのリストのACL管理者、スーパーユーザーだけ**（**ownerは、今もそのリストの編集者以上のときだけ**。v1.23。下の表の「owner」はすべてこの条件つき）。**アーカイブと解除は、そのレコードを編集できる人**（`can_edit_*`。**活動は例外**で、ownerとそのリストのACL管理者、スーパーユーザーだけ）。**機能権限（`delete_*`・`change_*`）とのAND**は、これまでどおり（第3章。**UserGroupの編集・削除だけは、機能権限を使わない**。v1.25、第4.4節）。「そのリストのACL管理者」は、レコードの**実効のリスト**が参照するACLの管理者である（連動中の帳票は案件リスト、連動中の活動は案件・キャンペーンのリスト）。

| 対象 | 削除できる人（データ権限） | モデルごとの例外・注意 |
|---|---|---|
| 案件（Deal） | 案件のowner、案件リストのACL管理者、スーパーユーザー | 誤登録の取り消し用（第8.1.1節）。**帳票がある案件は、スーパーユーザーでも削除できない**（PROTECT）。**削除権限のない活動が含まれると、案件ごと止まる**（活動の削除権限は、この表の「活動」の行）。強制削除はスーパーユーザーだけ |
| パーソン（Person） | パーソンリストのACL管理者、スーパーユーザー（**ownerを持たない**） | 他のレコードから参照されているときは、現行の削除ルール（本編仕様書）に従う |
| Contact・名刺 | パーソンリストのACL管理者、スーパーユーザー（**ownerを持たない**） | **作成者`created_by`の特例は、閲覧・編集のみで、削除には及ばない**（現案） |
| 元画像（OriginalImage） | 元画像のowner、スーパーユーザー（リストを持たない） | 名刺・Contactが残っている間は、現行の削除ルールに従う |
| 帳票（見積書・請求書） | 帳票のowner、実効のリスト（連動なら案件リスト、見積リストを選んでいれば見積リスト）のACL管理者、スーパーユーザー | 状態による制限（確定・発行済みの削除など）は、見積書DB仕様書のとおり（本書は状態を見ない。第8.5節）。作成者`created_by`は、閲覧だけ |
| キャンペーン | キャンペーンのowner、キャンペーンリストのACL管理者、スーパーユーザー | 配信中・配信済みの制限は、配信機能の仕様のとおり。キャンペーンの削除は、案件と同じ作りで、活動の扱いを聞く（第8.1.1節） |
| 活動（Activity） | 活動のowner、実効のリストのACL管理者、スーパーユーザー | **同席者は削除できない**。活動の当事者の閲覧特例は、削除に及ばない |
| UserGroup | グループのACLの管理者、スーパーユーザー（**機能権限は要らない**） | **どれかのACLの行で使われている間は、削除できない**（第4.4節）。グループ自身のACLは、グループを消しても消えない（別のリストが使っていることがある。専用のACLは、不要なら管理者が別に消す） |
| 部署（Department） | 今の管理画面の権限のとおり | **どれかのACLの行で使われている間は、削除できない**（第4.2.1節） |
| ACL（AccessList） | そのACLの管理者かつ`permissions.change_accesslist`、スーパーユーザー（`delete_accesslist`は使わない） | リストが参照している間は削除できない（PROTECT。第4.19節） |
| リスト（案件・パーソン・見積・キャンペーン・活動） | そのリストのACL管理者（かつ`delete_*list`の機能権限。`list_admin`、第3.4節）、スーパーユーザー | 所属するレコードがある間は削除できない（PROTECT）。**無効化が出口**（第4.19節） |

- **アーカイブ・解除**：そのレコードを編集できる人（`can_edit_*`）かつ機能権限（**活動を除く**。活動は下の②）。**アーカイブ済みのレコードへの変更は拒否する**（サービス層。各仕様書の方針どおり）が、解除だけは編集できる人ならできる。
- 削除の操作は、すべてActionLogに記録する（第4.9節の`RECORD_DELETED`）。確認画面は、HIG（最終実行だけ赤）に従い、関連データの件数を出す。
- **添付ファイル**：**添付の削除は、その添付がつく元のレコード（案件・活動・帳票など）を直せる人**（`can_edit_*`の人）。旧来の専用の権限は使わない。
- **v1.23での整理（削除・アーカイブ）**：①**ownerは、そのリストの編集権限（編集者以上）を失ったら、削除もできない**（削除できる3者のうち、ownerは「今も編集者以上のとき」だけ。ACL管理者・スーパーユーザーはそのまま）。②**活動のアーカイブ・解除は、活動のownerと、そのリストのACL管理者（とスーパーユーザー）だけ**（編集範囲に関わらず。同席者は不可。ownerを基準にし、`created_by`では判定しない。第4.13.3節の表も同じ）。**活動の削除は、この表のとおり（owner・ACL管理者・スーパーユーザー）**で、アーカイブ権限とは別。③**帳票のある案件は、削除できない**（スーパーユーザーでも。DBのPROTECT）。**止まったときは、アーカイブだけ**（第8.1.1節）。④**Personは、ownerを持たない**。Person本体の編集は、**そのリストのACL管理者とスーパーユーザーだけ**（`creator_only`のとき）。自分が作ったContact1件だけは、作成者の特例で編集できる（第8.3.4節）。⑤**同席者（ActivityUser）は、編集範囲が`creator_and_participants`または`all_editors`のときだけ、編集できる。`creator_only`では、編集できない**（v1.24。同席者に、閲覧専用の区分は持たせない。第4.16節）。

## 4.16 参加者（DealUser・ActivityUser）の追加

**対象**：案件の参加者（`DealUser`）と、活動の同席者（`ActivityUser`）。**社内のログインユーザーだけ**が対象である（パーソン・社外参加者（`ActivityPerson`など）は、この節の対象外）。

- **追加できる相手**：**そのリストで閲覧者以上のユーザー**。案件は案件リスト、活動は実効のリスト（連動なら案件リスト・キャンペーンリスト、活動リストを選んでいればそれ）。閲覧者未満のユーザーは、画面の選択肢に出さず、サービス層でも拒否する（参加者になると閲覧の特例で見えてしまい、ACLを回避できてしまうため）。
- **追加する人が、そのリストのACL管理者のとき**：同じ画面で、**相手を、ACLへ閲覧者として追加すること**もできる（確認画面つき。第4.2.1節の検証・先勝ちの順序に従う）。確認画面で、**追加後に、その人が実際に閲覧者以上になるか**（上の行の「未設定」で打ち消されないか）を試算して見せ、**ならない場合は追加を止める**。ActionLogに`PARTICIPANT_ADDED_WITH_ACL`を残す。
- **追加する人が、ACL管理者でないとき**：追加はできず、「**リストの管理者にACLへの追加を依頼してください**」と案内する（管理者の氏名を一覧で見せる）。
- **部署をまたぐプロジェクト**：参加者を個別に足して回るのではなく、**専用の案件リストを作り、各部署のメンバー（または部署・UserGroup）をそのACLに入れる**運用とする（第9.3節の「リストの粒度は粗く」の例外。少数の、部署をまたぐ案件だけに使う）。
- **後からリストが変わったとき**：案件・活動のリストを付け替えて、参加者が閲覧者未満になっても、**参加者は自動では外さない**（閲覧特例で見える状態が残る）。詳細画面の参加者欄に、「このリストの閲覧権限がありません」の印を出す（現案）。
- **連動中の帳票の書き方（A2の整理）**：連動中の帳票は、**案件の判定そのまま**（第4.12.1節の表と、早見表を、この書き方にそろえた）。したがって、案件のDealUserは、連動中の帳票も見られる。**見積リストを選んだ帳票は、案件のowner・DealUserであっても効かない**（第8.5節）。
- **DealUserの「編集可」**：`creator_and_participants`の案件で編集できる参加者は、**「編集可」が付いたDealUserだけ**（第4.5節・第8.4節・第6.2節）。

## 4.17 Django Adminの絞り込み

**決定（たんたん）**：Django Adminの**一覧・編集画面・autocomplete**も、`get_queryset()`で、各モデルの`visible_*_for()`を通して絞る。**全件を見られるのは、スーパーユーザーだけ**。

- **対象**：ACLの対象のすべてのモデル（案件・パーソン・Contact・名刺・元画像・見積書・請求書とその明細・添付・キャンペーン・活動・各リスト・AccessList・UserGroup）。**共通のMixin**（仮）に1か所でまとめ、`ModelAdmin`ごとに手で書かない。
- **UserGroupの例外**：Django AdminでのUserGroupの編集・削除も、`accounts.change_usergroup`・`delete_usergroup`を要求せず、**そのグループのACLの管理者かどうか**で判定する（`is_staff`は必要）。Adminの一覧に到達できるよう、`UserGroupAdmin`の`has_module_permission`・`has_view_permission`も、同じ考えで調整する。使われているグループの削除拒否（第4.4節）も同じ。
- **autocomplete・関連項目の選択肢**（`get_search_results`、`formfield_for_foreignkey`など）も、同じ`visible_*_for()`で絞る。`list_filter`の選択肢に、見えないレコードの名前が出ないようにする。
- **編集・削除**：`can_edit_*`・第4.15節の判定を通す（`has_change_permission`・`has_delete_permission`）。第4.5節・第4.6節の「付け替えの迂回防止」は、そのまま残す。
- **テスト**：「**登録されているすべての`ModelAdmin`を列挙して、ACLの対象のモデルが、すべて共通のMixinを使っている**」ことを確かめるテストを置く（第14章）。新しいモデルを足したときの絞り忘れを防ぐ。

**v1.24での補足（Django Adminの共通Mixin）**：第4.17節のMixinは、モデルごとに異なる絞り込み（`OriginalImage`＝アップロード者・owner、`UserGroup`＝グループのACL、`AccessList`＝閲覧権限のあるACL、Contactなしの`BusinessCard`＝元画像と同じ、など）を、**モデルごとのヘルパーへ委譲する構成**にする。**Contactなしの名刺（`BusinessCard`）は、`OriginalImage.user`・`owner`・スーパーユーザーだけ**（第8.3.2節・第8.3.3節にそろえる）。


## 4.18 一覧・検索・CSVの書き出しと取り込み

**原則（1行）**：**一覧・検索は、同じ`visible_*_for()`を使う（CSVの書き出しは、v1.24で、ACLのみの別メソッド。下記）**（個別のクエリを手書きしない。第8.1節・第8.5節と同じ）。

- **書き出し**：検索・絞り込みの条件に合う、**ACLで見える全件**（**ページ送りで隠れている分も含む**）。**見えないレコードは含めない**。ActionLogに、条件と件数を記録する（`CSV_EXPORTED`）。
- **取り込み**：**取り込み先のリストで編集者以上の人だけ**が実行できる。**取り込んだレコードのowner（判定用の担当者）は、実行者**にする（**ownerを持つ案件・活動・帳票・キャンペーンの場合**。v1.24：Person・Contactはownerを持たないため、Contactは`created_by`を実行者にする）。リストの選び方は第8.3.6節のとおり。
- **件数が多いときのバックグラウンド生成**は、**実装の指示書の段階で決める**（本書では決めない）。
- **インポート仕様書との細かい突き合わせ**は、第11章に残す。

**v1.23での補足（CSVの書き出し）**：CSVの書き出しは、**ACLで見える全件**を対象とする。**作成者・当事者の特例（閲覧特例）だけで見える行は、含めない**（画面の一覧には出るが、CSVには出ない）。**v1.24：そのため、CSV用に、「ACLのみ（閲覧特例を除く）」のQuerySetを別のメソッドとして用意する**。一覧・検索は、従来の`visible_*_for()`と同じ集合、CSVの書き出しだけが「ACLのみ」の集合になる（第14章のテスト観点も、この2つに分けて書く）。


## 4.19 空のACL・空のリスト・削除禁止の扱い

- **空のACL**（エントリが0行）、**管理者が0人のACL**は、**保存できない**（第4.2.1節）。
- **空のリスト**（所属するレコードが0件のリスト）：削除できる（第4.15節の表の人が、確認画面を通して）。
- **使用中のリスト**（レコードが1件でもある）：削除禁止（PROTECT）。**出口は、無効化**（第4.10節。新規作成の選択肢から外れ、中身は読める）。
- **使用中のACL**（リストが参照している）：削除禁止（PROTECT）。**無効化はACLの参照を手放さない**ため、無効なリストが参照している間も、ACLは削除できない。ACLを消したいときは、(a)リストを別のACLへ**差し替える**（第4.10節）、(b)空のリストは**削除する**、のいずれかを先に行う。
- **使用中のUserGroup**（ACLの行で使われている）：削除禁止（第4.4節）。
- **使用中の部署**（ACLの行で使われている）：削除禁止（第4.2.1節）。
- **デフォルトのリスト**（第9.1節。「デフォルト」フラグ付き）：**無効化も削除もできない**（第4.10節）。使用中かどうか、空かどうかに関わらず拒否する。
- **空の部署・メンバー0人のUserGroup**：管理者として数えない（第4.2.1節）。UserGroupを削除したとき、ACLEntryの孤児化は、シグナルで掃除する（第4.2.1節）。


## 4.20 ユーザーの削除と、LDAPから消えたユーザーの扱い

- **通常は無効化だけ**：ユーザーは、**管理画面でも、LDAP同期でも、削除しない**。退職・異動で使わなくなったユーザーは、無効化（`is_active=False`）で残す。
- **削除できるのは、誤って作ったユーザーだけ**：**`is_staff`かつ機能権限`accounts.delete_customuser`を持つ人**。削除のときは、確認画面を通す（HIG：最終実行だけ赤）。ActionLogに記録する（第4.9節）。
- **参照が1つでもあれば、削除禁止（PROTECT）**：活動・案件・元画像・帳票・ActionLog・ownerの項目など、そのユーザーを参照するレコードがあれば、削除できない。ownerの項目は、削除禁止で保護する。
- **LDAPに今もいるユーザーを消しても、次の同期で作り直される**。そのため、**先にLDAP側で消してから**、FG2で削除する（画面に注記する）。
- **LDAPから消えたユーザー（v1.23の「同期で無効化」を変更）**：**自動では無効化せず、所属（部署）も変えない**。夜間の確認（第6.6節）で見つけて、管理者へ通知する（そのユーザーがownerのレコードがあれば、件数も）。管理者が、退職の処理（引継者の指定。第4.14節）で無効化する。無効化するまでは`is_active=True`のままで、**新しいログインはできない**が（ログイン中のセッションは、無効化するまで残る）、ACLの展開結果やownerには残る。
- **同じ人がLDAPに戻ったとき**：無効化していた場合は、**管理者が、元のアカウントを再有効化する**。同じ人かどうかは、**LDAPの識別子**で判断する（ユーザー名では判断しない）。再有効化は、ACLの再計算（第6.1節）とActionLogに記録する。
- **個人情報の消去**（退職者のデータを法令・社内規程に従って消す扱い）は、**本書の設計の範囲外とし、利用する会社の運用に任せる**。

---

# 第5章 評価ロジック

## 5.1 順序評価の原則

旧FG（PHP版）の`ListOfUsersInTheAccessList::make_all_list_first()` / `create_user_lists_by_roles()`をそのまま踏襲する。

1. ACLEntryを`並び順`昇順に並べる（**タイブレーク規則（v0.3で確定）**：並び順が同値の場合は`作成日時`昇順、さらに同値なら`ID`昇順で決定論的に確定する。クエリは`order_by('order', 'created_at', 'id')`とする）
2. 各エントリの対象（個人／Department／UserGroup／全ユーザー）を実ユーザーに展開する
   - CustomUser → そのユーザー1人
   - Department → 階層継承を含めた所属ユーザー全員（第5.2節）
   - UserGroup → メンバー全員
   - 全ユーザー → 有効な全ユーザー（部署のない人を含む。第4.2節）
3. 並び順の昇順に走査し、**初出のユーザーIDだけ**を該当権限レベルで採用する（同一ユーザーが後続行に再出現してもスキップ＝先勝ち）
4. 退職者（`is_active=False`）は除外する
5. 権限レベルが「未設定」と確定したユーザーについては、AccessListUserRoleにレコードを作成しない（第4.2節）
6. `AccessListUserRole`をこの結果で全削除→全挿入する

**優先順位は対象の種別（個人／部署／グループ）では決まらない**。旧FGの実装調査で確認済みの通り、優先順位はあくまで管理者が並べた`並び順`の値のみで決まる。「Dept経由で閲覧者、個人指定で管理者」のように矛盾する設定があっても、並び順が早い方が機械的に勝つ。

**注意（原点回帰）**：NTFSやAWS IAM等、業界で広く使われるACL実装の多くは「明示的な拒否は順序に関係なく常に優先する」という設計を採る。本書は意図的にそれとは異なる「並び順が唯一の正義（先勝ち）」という旧FG踏襲方式を採用している。これはたんたんとの議論で明示的に確定した設計判断であり、変更の必要はない。ただし並び順を誤ると「拒否したつもりが拒否されない」という直感に反する事故が起きやすい方式であるため、次フェーズのUI設計（順序入れ替え画面）では、並び順ミスを防ぐ導線（保存前の確認表示等）を検討すること。

## 5.2 Department階層継承

- AccessListEntryの対象にDepartmentを指定した場合、**配下部署も自動的に対象に含む（継承あり固定）**
- 部署ごとに継承のON/OFFを切り替える機能は持たない（複雑化を避けるため）
- 配下部署の展開には`Department.descendants()`を使用する（第7章参照）

## 5.3 例外処理の作法

配下部署の一部だけ除外したい場合、**新しい部署を切ってはならない**（LDAPディレクトリとの不整合を生むため）。代わりに以下の手順を取る。

1. 除外したい対象をUserGroupとして作成する
2. そのUserGroupに対して権限レベル「未設定」のACLEntryを作成する
3. 継承元のDepartmentのエントリより**上位の並び順**に置く

これにより、grant/revokeという別軸のフラグを持たずに、順序評価だけで例外処理を実現できる。運用上の注意点は第4.4節を参照。

**除外用のグループは消せない**：このグループは、ACLで使われている間は削除できない。メンバーを外すときは警告が出る（第4.4節）。
**除外用の部署も同じ**。ACLで使われている部署は削除できない（第4.2.1節）。

**v1.2での確認**：この仕組みにより、特定のユーザーがデフォルトAccessList（第9.1節）からの権限すら失うケースが起こり得る。これは意図的な設計として許容し、当該ユーザーが他のいかなるPersonList／DealListへの編集者以上の権限も持たない場合、新規Person／Deal作成ができなくなる（第9.1節）。これはバグではなく、管理者が明示的に選んだ設定の帰結として受容する。

## 5.4 「全員は閲覧、一部は編集」の表現と、全社公開の種別を採用しない理由

旧FGには、全社員に公開する種別（type=company-wide）があった。FG2では**この種別を採用しない**。理由は、1つのACLで同じことが既に実現できるため、新しい種別を足す必要がないからである。

**表現のしかた（ひな形「自部署は編集、全社は閲覧」）**

| 並び順 | 対象 | 権限レベル |
|---|---|---|
| 1 | 自部署（配下部署を含む、第5.2節） | 編集者 |
| 2 | 全ユーザー（全社。v1.24：ルート部署から変更） | 閲覧者 |

先勝ち評価（第5.1節）により、自部署の所属者は1行目で編集者に確定し、2行目で閲覧者に降格されることはない。自部署以外の全社員は2行目で閲覧者になる。つまり「閲覧は全員、編集は一部」が、1つのACLで表せる。

**全社公開の表し方**：全社を対象にする行は、**「全ユーザー」**（第4.2節）を使う。**どのひな形でも、全社の行は、一番下に置く**（先勝ちで、個別の行が先に効く）。ルート部署では、LDAP同期の部署に親がなく全部署が最上位になるため、全社を表せない。


**ひな形（ACL作成画面、第2.3.1節No.2）**

- ACL作成画面に「ひな形」の選択を設け、選ぶとACLEntryが事前入力された状態でACLが作られる。「自部署」は、作成時に部署を選ばせて固定の対象にする。
- 作成後は通常のACLと同じで、行の追加・並び替え・削除は自由にできる（ひな形との紐づきは持たない）。
- 最初に用意する案：(a)「自部署は編集、全社は閲覧」、(b)「全社は編集」（第9.1節のデフォルトACLと同じ）、**(c)「本人のみ管理者＋自部署は閲覧」**（1行目：作成者本人を管理者、2行目：自部署を閲覧者。個人専用に近いリストを必要なときだけ作る用。**ユーザー作成時の自動生成はしない**、第9.1節）。
- **全社グループのオプション**：v1.11で`view_all_*`・`edit_all_*`による全件バイパスを廃止したため、全社を見たい人・編集したい人（監査担当、管理職など）は、全社のリストの閲覧者・編集者にする。そのために、どのひな形にも「全社グループを入れる」オプションを付ける。**全社の編集者のUserGroup**（例：「全社編集」）は**管理者の行の次**に（管理者の行は先頭にまとめるため。第5.1節）、**全社の閲覧者のUserGroup**（例：「全社閲覧」）は**末尾**（自部署などの編集者の行より後ろ）に入れる。閲覧者のグループを先頭に置くと、先勝ち（第5.1節）により、自部署の編集者が閲覧者に降格されてしまうため。UserGroupの作成と、リストのACLへの追加は、管理者が行う（第4.4節）。**特別な仕組みは要らない**：全社を見たい人は全社リストの閲覧者にすればよく、必要になったときに、スーパーユーザーや、そのACLの管理者レベルの人が、ACLにその人を追加する。スーパーユーザー自身が見えなくてもよいが、必要なら、スーパーユーザー相当の運用をしたい人をACLに入れて見えるようにしてもよい。**「スーパーユーザー」と「権限をたくさん持つだけの人」は別**：スーパーユーザー（`is_superuser`）は、Djangoがすべての権限チェックを通すので、ACLの判定も飛ばす。権限（Permission）をたくさん持つだけの人（管理者グループなど）は、機能権限は通るが、データ（案件・パーソン・帳票・活動など）を見られるかどうかはACLだけで決まる。
- ひな形は、**(a)(b)(c)の3種**とする。**経理用のひな形は置かない**（v1.24の(d)は廃止）。経理などのグループが必要なときは、ユーザー管理者がUserGroupを作り、通常の行として追加する。

**注意点**

- 閲覧者は、データレベルの権限が閲覧者というだけで、閲覧に必要な機能レベル権限との**AND**である（第3章）。機能レベル権限がなければ、閲覧者でも見られない。
- 部署に属していないユーザーも、「全ユーザー」の行があれば、その権限で見られる（v1.24。部署の行だけのACLは、見られない）。
- ひな形の「全社」は、**「全ユーザー」の行**で作る（第4.2節・第7.4節。最上位部署の数には依存しない）。
- 「自部署」は固定の対象である。ユーザーが別部署に異動しても、ACLEntryの対象部署は変わらず、権限は第6.1節の再計算で正しく入れ替わる。

**運用上の注記（部署ごとにリストを持つ場合）**

このひな形は、「部署ごとにACLを1つ（ひな形から作る）、DealList／PersonListも部署ごとに持つ」運用を想定している。ただし第9.3節は「リストは粗く保つ」を原則としており、どちらの運用を採るかは**会社ごとの運用次第**である。部署ごとに分ける場合は、次の副作用に注意する。

- リストをまたぐ重複候補が増える（第9.3節、第10.2節）。重複候補の**レビュー画面の表示**は閲覧権限があれば可能だが、**マージの実行**は両方のPersonListで編集者以上が必要（第10.3節）。そのため、他部署のPersonとの統合は、両方を編集できる人に集まり、滞留しやすい。

---

# 第6章 再計算トリガと実装方式

## 6.1 イベント駆動の原則

旧FG（PHP版）の`AccessListUserRoleUpdate`はイベント駆動であり、cron処理ではない（第7.1節で詳述）。この設計をDjangoのシグナルで再現する。

再計算トリガ一覧：

| トリガ | 再計算対象 |
|---|---|
| AccessList作成・更新・削除 | そのAccessListについて`rebuild_for_access_list()`を1回呼べば足りる。参照元のリストやUserGroupの数に関わらず、`AccessListUserRole`は`(access_list, user)`だけで決まるキャッシュであり、参照元ごとに個別のキャッシュを持つわけではない（v0.5で明記） |
| ACLEntry変更 | 所属するAccessList分 |
| CustomUserの部署異動 | **旧所属Departmentと新所属Department、両方に関連する全AccessList分**（v0.5で修正、後述） |
| CustomUserのUserGroup所属変更 | **脱退したUserGroupと加入したUserGroup、両方に関連する全AccessList分**（v0.5で修正、後述） |
| UserGroupのメンバー変更 | そのUserGroupを参照する全AccessList分 |
| Departmentの親変更 | **旧親の祖先チェーン（旧親自身とその上位）、新親の祖先チェーン（新親自身とその上位）を対象とするACLEntryを持つAccessList分**（v0.6で方向を訂正、後述） |
| LDAPのouの読み込みで、部署の追加・親子の変更があったとき、および夜間のLDAPユーザーの所属の更新があったとき | 影響するAccessList分。**取り込みの終わりに1回**まとめて行う（第6.6節） |
| 部署の削除・無効化 | **その部署（とその祖先チェーン）を対象とするACLEntryを持つAccessList分**。ACLで使われている部署は削除できない（第4.2.1節）。配下の部署が使われている場合などに備え、削除では、所属者の変更（`department`がNULLになる）はシグナルが出ないため、**削除の前に所属者を移す**か、削除のハンドラで再計算する |
| 「全ユーザー」の行の追加・削除、ユーザーの作成・退職・復職 | **「全ユーザー」の行を持つ全AccessList分**（全社公開のACLが増えるほど、再計算が増える。第7.2節） |
| CustomUser作成（LDAP自動生成含む） | `rebuild_for_user_status_change(user)`を呼ぶ（v0.8で統合メソッド化、後述） |
| CustomUserのis_active変更（退職・復職） | `rebuild_for_user_status_change(user)`を呼ぶ（v0.8で統合メソッド化、後述） |
| 5つのリストの無効化・有効化、ユーザー別表示設定の変更（v1.7） | **再計算は不要**（AccessListUserRoleに影響しない。第4.10節・第4.11節） |

**v0.5での変更：Person統合（マージ）関連トリガの削除**：`AccessListUserRole`は「AccessList × CustomUser」の権限キャッシュであり、Person／Dealが「どのList（PersonList／DealList）に属するか」とは無関係である。マージ・マージ取り消しで、`Person.person_list`は変わらない（v1.18で、マージでPersonListを変えない方針に改めた。第10.1節）。仮に変わっても、それは単純なFK参照であり、クエリ実行時に`person_list__access_list__user_roles__user=user`で都度動的に解決される。マージ・マージ取り消しの際に`AccessListUserRole`を再計算する必要は一切ない（呼んでも結果が変わらないまま全削除→全挿入が走るだけの無駄になる）。したがって「PersonMergeLog作成」「PersonMergeLog復元」の2行は再計算トリガ一覧から削除した。（v1.18：第10.1節のとおり、マージ処理に`person_list`の更新自体がない。）

**v0.5での修正：異動・脱退・親変更は「変更前」も再計算対象に含める**：CustomUserの部署異動・UserGroup所属変更、Departmentの親変更は、いずれも「異動後・変更後」の状態だけでなく「異動前・変更前」の状態についても再計算が必要である。シグナルの発火時点では、対象フィールドの値が既に新しい値に更新済みであることが多いため、素朴に「現在の所属から逆引き」すると、**異動元・変更前の側にユーザーの古いAccessListUserRole行が残り続ける**（退職者の即時剥奪と同じ理由で即時性が損なわれる）。詳細な実装方針は第6.2節参照。

**v0.6での訂正：「Departmentの親変更」で辿るべき方向は祖先、配下ではない**：Department Dの親が変わっても、**Dの配下（子孫）の木構造自体は変化しない**ため、Dの子孫を対象とするACLEntryは影響を受けない。影響を受けるのは「Dがどの上位Departmentの継承範囲に入るか」という**祖先側**である。したがって再計算すべきAccessListは、旧親・新親それぞれの祖先チェーン（旧親自身とその上位、新親自身とその上位）を対象とするACLEntryを持つものであり、「Dの配下全体」という表現はv0.5時点の誤りだったため訂正する。実装方針は第6.2節の`rebuild_for_department()`の再定義を参照。

**v0.7での訂正：退職・復職・新規作成時は`rebuild_for_user()`だけでは不十分**：v0.6で`rebuild_for_user(user)`の役割を「ユーザー個人が直接指定されたACLEntryのみ」に縮小したことに伴い、Department／UserGroup経由の権限は`rebuild_for_department()` / `rebuild_for_user_group()`が別途担当する設計とした（第6.2節）。この役割分担は部署異動・UserGroup脱退では正しく手当てされている（新旧両方を明示的に呼ぶため）が、**「退職・復職（is_active変更）」と「CustomUser作成」の2つのトリガでは、`rebuild_for_user(user)`しか呼ばない実装になっていると、Department／UserGroup経由でしか権限を持たないユーザーが一切処理対象から漏れる**。

具体例：個人名を直接指定したACLEntryを一切持たず、「営業部：編集者」というDepartment経由のACLEntryだけで権限を得ているユーザーが退職した場合、`rebuild_for_user(user)`だけを呼ぶ実装では該当AccessListが再評価されず、この退職者の編集者権限は翌晩のcronが走るまで生き残ってしまう。これは本書が繰り返し強調している「退職者の即時剥奪」という、最も重要視されているシナリオそのものが機能しなくなることを意味する。同じ理由で、LDAP同期時点で既にDepartment／UserGroupが割り当てられている新規ユーザーの初期権限付与にも、同様の漏れが生じ得る。

したがって、退職・復職・新規作成のシグナルハンドラでは、`rebuild_for_user(user)`に加えて、`rebuild_for_department(user.department)`（所属していれば）と、所属する全UserGroupについて`rebuild_for_user_group()`を呼ぶこと。**v0.8で追記**：ただし個別に3種類のメソッドを呼ぶと、部署とUserGroupが同じAccessListを参照している場合に同一AccessListへの再計算が重複するため、実装は第6.2節の`rebuild_for_user_status_change(user)`という統合メソッド（対象AccessList IDをsetで集約してから重複排除して1回ずつ再計算）を使うこと。

## 6.2 一元化サービスクラス方針

すべての再計算ロジック、および**v1.2で新設した編集可否判定ロジック**を`AccessListService`に集中させる（PHP版`AccessListUserRoleUpdate`に相当）。シグナルからはこのクラスのメソッドを呼ぶだけとする。

**本節のコード例の読み方**：本節の`accessible_*`・`editable_*`・`can_edit_*`のコード例は、**v1.19で、現行の仕様（無効リストの除外、特権バイパスはスーパーユーザーのみ、`edit_scope`の英語値、ownerの判定）に合わせて直した**。それでも、**構造を示す参考**であり、import・型・テストは実装で足す。キャンペーン・活動・帳票のヘルパーは、第6.2.1節・第4.12.5節にあり、ここにはコード例がない。他の判定との対応は、冒頭の「確定ルール早見表」を見る。

```python
class AccessListService:
    @staticmethod
    def rebuild_for_access_list(access_list):
        """1つのAccessListについてAccessListUserRoleを全再計算する。

        常に「現在の生きたデータ」（各ACLEntryの対象を現時点のDepartment階層・
        UserGroupメンバーシップで展開した結果）に基づいて全削除→全挿入する。
        """
        pass

    @staticmethod
    def rebuild_for_user(user):
        """特定ユーザーが直接指定されたACLEntryを持つ全AccessListを再計算する。

        ここでの「関与する」はユーザー個人が対象として直接指定されたACLEntryに限る。
        Department／UserGroup経由の間接的な影響範囲は、下記rebuild_for_department() /
        rebuild_for_user_group()が別途担当する（役割を分離することで、
        「現在の所属から数え上げる」設計に起因するバグを避ける、後述）。
        """
        pass

    @staticmethod
    def rebuild_for_department(department):
        """指定Department、またはその祖先（親・祖父…）を対象とするACLEntryを
        1つでも持つAccessListを特定し、それらのAccessListについて
        rebuild_for_access_list()を呼ぶ。

        【v0.6で明確化・最重要】本メソッドは「departmentの現在の所属ユーザーを
        数え上げてから、そのユーザーたちの権限を再計算する」という実装にしては
        ならない。異動済みで既にdepartmentのメンバーでなくなったユーザーは、
        その数え上げから漏れてしまい、古いAccessListUserRole行が削除されずに
        残留する（v0.5で修正したはずの即時剥奪が機能しなくなる）。

        正しい実装は「departmentまたはその祖先を対象とするACLEntryを持つ
        AccessListを（ACLEntry.targetから）特定する」→「特定したAccessListに
        ついてrebuild_for_access_list()を呼ぶ」の2段階。rebuild_for_access_list()
        自体が現在の生きたデータで全評価をやり直すため、異動済みユーザーは
        評価の結果として自動的に除外される。departmentの「現在のメンバー」を
        起点に考える必要はない。

        【v1.0で追記】内部で祖先チェーンのIDリストを組み立てる際（例：
        get_ancestor_ids(department)のような自作ヘルパー）、親を辿るループに
        気を取られて「department自身のID」をリストに含め忘れるミスが起きやすい。
        検索対象のIDリストには、必ず[str(department.pk)]（自分自身）を含めた上で
        親階層を辿ること。これを忘れると、departmentそのものを対象とした
        ACLEntryがヒットしなくなる。
        """
        pass

    @staticmethod
    def rebuild_for_user_group(user_group):
        """指定UserGroupを対象とするACLEntryを持つAccessListを特定し、
        rebuild_for_access_list()を呼ぶ。rebuild_for_department()と同じ理由で、
        「UserGroupの現在のメンバーを数え上げる」実装にしないこと。
        """
        pass
```

**異動・脱退・親変更時の「変更前」の捕捉について**：上記`rebuild_for_department()` / `rebuild_for_user_group()`は「指定したDepartment／UserGroupを対象とするACLEntry」を特定する処理であり、departmentやuser_group自体は変化しない（部署異動やUserGroup脱退で変わるのはユーザー側の所属であって、Department／UserGroupというレコード自体は変わらない）。したがって部署異動・UserGroup脱退・Department親変更のシグナルハンドラは、**変更前の値を保存前に捕捉し、変更前・変更後の両方のDepartment／UserGroupについて`rebuild_for_department()` / `rebuild_for_user_group()`を呼ぶ**必要がある。

具体的には以下の実装パターンとする。

- **CustomUserのUserGroup脱退・加入**：`m2m_changed`シグナルの`pre_remove` / `pre_clear`で脱退前のUserGroup集合を捕捉し、`post_remove` / `post_add`で脱退元・加入先の両方について`rebuild_for_user_group()`を呼ぶ
- **Departmentの親変更**：`pre_save`で変更前の`parent`（旧親）を取得する。保存後、`rebuild_for_department(旧親)`と`rebuild_for_department(新親)`を両方呼ぶ（D自身やD配下ではなく、旧親・新親それぞれを起点に、その祖先チェーンを対象とするACLEntryを特定して全再評価する。第6.1節参照。**v1.23：親部署の付け替えの前に行う「管理者が0人にならないか」の検査（第4.2.1節）も、旧親の祖先チェーンを含めて試算する**。範囲は`rebuild_for_department`と同じ）。旧親・新親がルート部署で親を持たない場合は、そのDepartment自身のみを起点として扱う
- **CustomUserのis_active変更（退職・復職）・CustomUser作成（v0.7で追加、v0.8で重複排除方式に修正）**：`rebuild_for_user(user)` / `rebuild_for_department(user.department)` / 所属UserGroupごとの`rebuild_for_user_group()`を個別に呼ぶと、退職者の所属部署とUserGroupが同じAccessList（「全社AccessList」等）を参照しているケースで、同一AccessListに対する`rebuild_for_access_list()`（全削除→全挿入）が重複して連続実行され、不要なDBロック・遅延を招く。これを避けるため、対象となるAccessListのIDを`set`で集約してから、重複を排除して1回ずつ再計算する専用メソッドを設ける（退職・復職ではDepartment／UserGroup自体は変化しないため、pre_save等での事前捕捉は不要で、現在の所属をそのまま使ってよい）。

```python
class AccessListService:
    @classmethod
    def get_acl_ids_for_user_status_change(cls, user):
        """退職・復職・新規作成で影響するAccessListのIDを、setで返す。"""
        target_acl_ids = set()
        target_acl_ids.update(cls.get_acl_ids_for_user(user))
        if user.department:
            target_acl_ids.update(cls.get_acl_ids_for_department(user.department))
        for user_group in user.usergroup_set.all():  # UserGroupは新設。related_nameは実装の指示書で決める
            target_acl_ids.update(cls.get_acl_ids_for_user_group(user_group))

        target_acl_ids.update(cls.get_acl_ids_for_all_users())  # 「全ユーザー」の行を持つACL
        return target_acl_ids

    @classmethod
    def rebuild_for_user_status_change(cls, user):
        """退職・復職・新規作成時に呼ぶ統合エントリポイント。重複を除いて1回ずつ再計算する。"""
        for acl_id in sorted(cls.get_acl_ids_for_user_status_change(user)):
            cls.rebuild_for_access_list_id(acl_id)
```

`get_acl_ids_for_*()`は対象AccessListのID集合を返すだけの補助メソッド（実際の再計算は行わない）とし、`rebuild_for_access_list_id()`が実際の全削除→全挿入を担う。退職・復職・新規作成のシグナルハンドラは、`rebuild_for_user()` / `rebuild_for_department()` / `rebuild_for_user_group()`を個別に呼ぶのではなく、この`rebuild_for_user_status_change(user)`を1回呼ぶこと。

**シグナル発火ガード（v0.9で追加・最重要、v1.0で部署異動と統合）**：`CustomUser`の`post_save`シグナルは、ログインのたびに更新される`last_login`のような無関係なフィールド変更でも無条件に発火する。ガードなしで`post_save`から再計算処理を呼ぶと、**ユーザーがログインするたびに、その人が関与する全AccessListの全削除→全挿入がバックグラウンドで走る**という致命的な負荷（DBロック・高CPU）を引き起こす。`pre_save`で変更前の`is_active`と`department_id`をキャッシュし、**実際に値が変化した場合のみ**（または新規作成時のみ）再計算を実行するガードを設けること。

**v1.0での統合**：部署異動（第6.1節）と退職・復職（is_active変更）は、どちらも`CustomUser`の`pre_save` / `post_save`を監視する点で共通するため、別々のハンドラに分けると`CustomUser.objects.filter(pk=instance.pk)`が重複発行され、シグナルの接続漏れも起きやすい。**1つの`user_pre_save` / `user_post_save`で`is_active`と`department_id`の両方の差分を監視する**ことに統合する。

```python
# permissions/signals.py（イメージ。シグナルは各アプリの直下。`apps/`は付かない）
def user_pre_save(sender, instance, **kwargs):
    if instance.pk:
        orig = CustomUser.objects.filter(pk=instance.pk).only('is_active', 'department_id').first()
        instance._orig_is_active = orig.is_active if orig else None
        instance._orig_department_id = orig.department_id if orig else None

def user_post_save(sender, instance, created, **kwargs):
    if created:
        AccessListService.rebuild_for_user_status_change(instance)
        return

    # 1. is_active変更時（退職・復職）：対象のACLをsetに集める
    acl_ids = set()
    if getattr(instance, '_orig_is_active', None) != instance.is_active:
        acl_ids |= AccessListService.get_acl_ids_for_user_status_change(instance)

    # 2. 部署異動時（旧部署・新部署の両方）：同じsetに集める
    orig_dept_id = getattr(instance, '_orig_department_id', None)
    if orig_dept_id != instance.department_id:
        if orig_dept_id:
            old_dept = Department.objects.filter(pk=orig_dept_id).first()
            if old_dept:
                acl_ids |= AccessListService.get_acl_ids_for_department(old_dept)
        if instance.department:
            acl_ids |= AccessListService.get_acl_ids_for_department(instance.department)

    # 1と2をまとめて、IDの昇順で、1回ずつだけ再計算する（第6.5節のロック順）
    for acl_id in sorted(acl_ids):
        AccessListService.rebuild_for_access_list_id(acl_id)
```

**無効化した人のセッション**：`is_active`がTrueからFalseになったときは、`user_post_save`から、**保存が確定した後（コミット後）**に`revoke_user_sessions`を呼ぶ（第4.14節）。保存が取り消されたのに、セッションだけが切れることがないようにするためである。

**PostgreSQL型キャストの徹底（v0.9で追加、v1.18で訂正）**：`ACLEntry.target_object_id`は`CharField(64)`（第4.2節）だが、**CustomUserとDepartmentのPKは整数、UserGroupのPKだけがUUID**である（v1.17までの「Department／UserGroupのPKはUUID」は誤りだった）。`get_acl_ids_for_department()`等の内部で`ACLEntry.objects.filter(target_object_id__in=ancestor_ids)`のように、整数やUUIDオブジェクトのリストをそのまま`__in`に渡すと、PostgreSQLでは`character varying = integer`・`character varying = uuid`の演算子が存在せず`operator does not exist`エラーでクエリが落ちる。`target_object_id__in`に渡すIDリストは、必ず`[str(pk) for pk in ids]`のように明示的に文字列へキャストすること。**サブクエリ（`Subquery`・`OuterRef`・`Exists`）で、`target_object_id`（文字列）と`CustomUser.id`・`Department.id`（整数）やUserGroupの`id`（UUID）を比べるときも、型に注意し、`Cast(..., CharField())`で文字列にそろえる**。

**特権バイパスの集約（v0.9で新設・最重要）**：第8.1節・第8.3.1節の`visible_for()`にスーパーユーザー・全社閲覧権限保持者の特権バイパスを追加したが（v0.8。**v1.11で、全社閲覧権限`view_all_*`によるバイパスは廃止し、スーパーユーザーだけを残した**）、第10.2節（DuplicateCandidateレビュー可否判定）は、素の`...access_list__user_roles__user=user`条件のままで特権バイパスを経由していなかった。個別の判定箇所ごとに`is_superuser`チェックを都度書き足す方式では、新しい判定箇所が増えるたびに同じ伝播漏れが再発するため、`AccessListService`に特権バイパスを内包した共通ヘルパーを1箇所定義し、AccessListUserRoleを直接参照するすべての箇所（`visible_for()`2つ、第10.2節）がこれを経由する設計に変更する。

```python
class AccessListService:
    @staticmethod
    def accessible_person_list_ids(user):
        """閲覧できるPersonListのID（権限レベルは問わない。一覧・閲覧判定用）。
        特権バイパスはスーパーユーザーのみ。無効リストも含める（第4.10節：読める）。
        """
        if not user or not user.is_authenticated:
            return PersonList.objects.none().values_list('id', flat=True)
        if user.is_superuser:
            return PersonList.objects.values_list('id', flat=True)
        return PersonList.objects.filter(
            access_list__user_roles__user=user
        ).values_list('id', flat=True)

    @staticmethod
    def accessible_deal_list_ids(user):
        """閲覧できるDealListのID（権限レベルは問わない）。同上。"""
        if not user or not user.is_authenticated:
            return DealList.objects.none().values_list('id', flat=True)
        if user.is_superuser:
            return DealList.objects.values_list('id', flat=True)
        return DealList.objects.filter(
            access_list__user_roles__user=user
        ).values_list('id', flat=True)

    @staticmethod
    def accessible_access_list_ids(user):
        """閲覧できるAccessListのID。ACLの閲覧・一覧に使う（見てはいけないACLの名前を見せない）。
        リストやUserGroupに設定するACLの選択肢には、administrable_access_list_idsを使う。
        特権バイパスはスーパーユーザーのみ（`view_all_access_lists`は廃止、第6.2節）。
        """
        if not user or not user.is_authenticated:
            return AccessList.objects.none().values_list('id', flat=True)
        if user.is_superuser:
            return AccessList.objects.values_list('id', flat=True)
        return AccessList.objects.filter(
            user_roles__user=user
        ).distinct().values_list('id', flat=True)

    @staticmethod
    def editable_person_list_ids(user):
        """編集者以上のPersonListのID。新規Person作成・元画像アップロード・CSVインポートの
        選択肢に使う（第4.6節・第8.3.5節・第8.3.6節）。閲覧者だけのリストは含めない。
        無効リスト（is_disabled=True）は、スーパーユーザーにも出さない（第4.10節）。
        特権バイパスはスーパーユーザーのみ。
        """
        active = PersonList.objects.filter(is_disabled=False)
        if not user or not user.is_authenticated:
            return PersonList.objects.none().values_list('id', flat=True)
        if user.is_superuser:
            return active.values_list('id', flat=True)
        return active.filter(
            access_list__user_roles__user=user,
            access_list__user_roles__role__in=['editor', 'admin'],
        ).values_list('id', flat=True)

    @staticmethod
    def editable_deal_list_ids(user):
        """編集者以上のDealListのID。新規Deal作成の選択肢に使う（第4.5節）。
        無効リストの除外・特権バイパスは、editable_person_list_idsと同じ。
        """
        active = DealList.objects.filter(is_disabled=False)
        if not user or not user.is_authenticated:
            return DealList.objects.none().values_list('id', flat=True)
        if user.is_superuser:
            return active.values_list('id', flat=True)
        return active.filter(
            access_list__user_roles__user=user,
            access_list__user_roles__role__in=['editor', 'admin'],
        ).values_list('id', flat=True)
```

**v1.7での追記、v1.19で更新（無効リストの除外と、表示設定用ヘルパー）**：上のコード例は、v1.19で、無効リストの除外を含む現行の形に直した。実装では、コード例に加えて、次を守ること。

- `editable_person_list_ids()` / `editable_deal_list_ids()`は、**特権バイパスの分岐を含むすべての分岐**で、無効のリスト（第4.10節）を除く（**上のコード例に反映済み**）。
- `accessible_person_list_ids()` / `accessible_deal_list_ids()` / `accessible_access_list_ids()`、および`can_edit_deal()` / `can_edit_person()` / `can_edit_contact()`は、無効リストの影響を**受けない**（無効リストの中身は、読むことも編集することもできる。新規登録の選択肢には出ない）。
- 表示設定（第4.11節）用に、`hidden_deal_list_ids(user)` / `hidden_person_list_ids(user)` / `hidden_quotation_list_ids(user)` / `hidden_campaign_list_ids(user)` / `hidden_activity_list_ids(user)`を新設する（名前は仮）。本人が「非表示」にしたリストのID集合を返す。未認証ユーザーには空を返す。特権バイパスは持たない（見た目の設定は、権限の強さに関わらず本人のものだから）。**権限判定の関数（上記）からは呼ばない。**
- 見積リスト用の`accessible_quotation_list_ids(user)` / `editable_quotation_list_ids(user)`と、表示設定用の`hidden_*_list_ids(user)`の仕様は、下の表のとおり。
- 上の`can_edit_deal()` / `can_edit_person()` / `can_edit_contact()`のコード例は、**v1.15で、日本語名`編集範囲`の参考表記をやめ、フィールドのコーディング名`edit_scope`（別表F。値は`creator_only`／`creator_and_participants`／`all_editors`の英語値）に直した**。判定の構造は変更しない。
- ACL詳細画面の展開結果・使用先一覧（第2.3.1.1節）用のメソッドも、AccessListService（または専用のQueryロジック）に置く。使用先の名前表示は`accessible_*_list_ids()`で絞る。

| 関数（名前は仮） | 引数 | 戻り値 | 特権バイパス | 未認証 | 無効リスト |
|---|---|---|---|---|---|
| `accessible_quotation_list_ids(user)` | `user` | 見積リストのIDの`values_list('id', flat=True)`（遅延評価のQuerySet）。ユーザーが、見積リストのアクセスリストで管理者・編集者・閲覧者のいずれかである見積リスト（`access_list__user_roles__user=user`） | **あり**：**スーパーユーザーのみ**（全見積リスト。帳票管理者グループは含めない。v1.10で確定、第4.12.5節） | 空の`values_list` | **含む** |
| `editable_quotation_list_ids(user)` | `user` | 同上。ただし権限レベルが編集者・管理者のもの（`role__in=['editor', 'admin']`） | **スーパーユーザーのみ**（帳票管理者グループは含めない。v1.10で確定、第4.12.5節） | 空の`values_list` | **除く**（バイパスの分岐でも除く） |
| `hidden_deal_list_ids(user)` / `hidden_person_list_ids(user)` / `hidden_quotation_list_ids(user)` / `hidden_campaign_list_ids(user)` / `hidden_activity_list_ids(user)`（v1.15で、キャンペーン・活動を追記） | `user` | 本人の表示設定で「非表示」がTrueのリストのIDの`values_list('id', flat=True)` | **なし** | 空の`values_list` | 無効かどうかに関係なく返す |

`hidden_*`は、本人が閲覧権限を失ったリストのIDを含み得るが、一覧のViewが`visible_for()`の後段で除外するだけなので害はない（権限判定には使わない）。一覧のViewの中で、結果を1回だけ`set`にして使う。

**`is_document_admin(user)`の位置づけ（v1.10で追記・変更）**：帳票管理者グループ**`document_admin`**（見積書DB仕様書§13.3・付録A.9）の所属者**または**スーパーユーザーなら真、という判定関数が`quotations/permissions.py`にある（見積書DB仕様書§13.1「帳票管理者の判定」、実装済み）。**v1.10では、帳票のデータ（閲覧・編集）の判定にも、見積リスト用ヘルパーにも使わない**（全件バイパスの廃止、第4.12.5節）。機能レベルの権限の判定など、データの判定以外の用途に残す場合は、見積書DB仕様書側で定める。`permissions`アプリのAccessListServiceは`quotations`を参照しない。

**`can_edit_deal()` / `can_edit_person()` / `can_edit_contact()`の未認証ガード**：実装では各関数の冒頭に`if not user or not user.is_authenticated: return False`を置く（`accessible_*_list_ids()`と同じ。未認証が渡されると、後続の`user.is_superuser`や`AccessListUserRole`の検索で例外になるため）。見積リスト用の判定関数にも同じガードを置く。

**戻り値の型統一**：未認証時の`.none()`にも`.values_list('id', flat=True)`を付けること。他の分岐がすべて`values_list`（ID値のみのQuerySet）を返す中、未認証時だけモデルインスタンスのQuerySetを返すと、呼び出し側（例：第10.2節の`set(accessible_person_list_ids(user))`）で要素の型が不揃いになる。上のコード例のすべてのメソッドに同じ統一を適用する。

**特権バイパスの方針（v1.11で変更・最重要）**：ACLの対象（案件・パーソン・帳票）の閲覧・編集は、**ACLだけで判定する**（たんたんの決定、案A）。**例外は、スーパーユーザーだけ**（障害時・設定ミスの救済）とする。

経緯：v1.3で、`editable_*_list_ids()` / `can_edit_*()`が、閲覧用の`view_all_persons` / `view_all_deals`と同じ権限を特権バイパスに使っていた権限昇格バグが指摘され、閲覧用（`view_all_*`）と編集用（`edit_all_*`）の特権バイパス権限を分離した。v1.11では、その分離を保つのではなく、**機能権限による全件バイパスそのものを廃止**する。理由は、データの権限はACLに一本化し、機能の権限はロールで別に判定するほうが責務が分かれて分かりやすいこと、および、機能権限で全件バイパスを持つと、リストの権限・編集範囲で絞った意味が薄れる（v1.3で指摘された昇格バグと同じ型の問題が再発しやすい）ことである。

| 用途 | 使用するメソッド | 特権バイパス |
|---|---|---|
| 閲覧（一覧表示、10.2節のレビュー可否） | `accessible_person_list_ids()` / `accessible_deal_list_ids()` | **スーパーユーザーのみ** |
| 編集（新規作成時の選択肢、`can_edit_*()`） | `editable_person_list_ids()` / `editable_deal_list_ids()` / `can_edit_deal()` / `can_edit_person()` / `can_edit_contact()` | **スーパーユーザーのみ** |
| 帳票（第8.5節） | `accessible_quotation_list_ids()` / `editable_quotation_list_ids()` ほか | **スーパーユーザーのみ** |

- **廃止した権限**：`persons.view_all_persons`、`deals.view_all_deals`、`persons.edit_all_persons`、`deals.edit_all_deals`（別表I）。`Meta.permissions`への宣言は不要（すでに宣言されている場合は削除し、配布Groupから外す）。
- **全社を見たい人・編集したい人**（監査担当、管理職など）は、**全社のリストの閲覧者・編集者にする**。そのために、ひな形に全社用のUserGroupを入れるオプションを用意する（第5.4節）。
- **データ権限（ACL）と機能権限（ロール）は別に判定し、ANDのまま**（第3章）。全社のリストの編集者になっても、機能レベルの権限（例：案件の編集）を持たなければ、操作はできない。
- 導入時の既存保持者の移行は、第9.2節。他の仕様書で改訂が必要な箇所は、「履歴と経緯」の第15章。

**未認証ガードの位置について**：第8.1節・第8.3.1節の`visible_for(user)`には`if not user.is_authenticated: return self.none()`が入っているが、第10.2節はこの`accessible_*_list_ids()`ヘルパーを直接呼ぶため、`visible_for()`のガードを経由しない。未認証（`AnonymousUser`）が渡されると`access_list__user_roles__user=user`が`ValueError`を起こし即500エラーになるため、**ガードはヘルパー自体の冒頭に持たせる**（上記コードの通り）。呼び出し側で個別にガードを書く必要はない。

**廃止した権限名についての確認事項**：`persons.view_all_persons` / `deals.view_all_deals` / `persons.edit_all_persons` / `deals.edit_all_deals`は、v1.11で廃止した。案件管理機能仕様書v1.16には、`deals.view_all_deals` / `deals.edit_all_deals`がすでに定義・使用されている（`persons.*`は本書だけに登場する）。実装時には、現物のコードで、これらの権限を参照している判定関数・`Meta.permissions`・Groupの配布を洗い出し、ACL経由の判定に置き換えること（「履歴と経緯」の第15章に、改訂が必要な仕様書の箇所を列挙した）。

**編集範囲判定**：第4.5節・第4.6節の「編集範囲」設定を評価する。第3.3節の権限レベル判定（`accessible_*_list_ids()` / `editable_*_list_ids()`）とは独立した、AND条件で作用する追加の判定である。

```python
class AccessListService:
    @staticmethod
    def can_edit_deal(user, deal):
        """データレベル権限として、この案件を編集できるか（編集範囲を含む）。
        機能権限（deals.change_deal等）とのANDは、呼び出し側で行う。

        判定は、(1)案件リストのACLで編集者以上、かつ(2)編集範囲（edit_scope）。
        特権バイパスはスーパーユーザーのみ。
        編集範囲の「作成者」は、起票者created_byではなく、現在の担当者ownerを指す
        （第4.14節。退職時はownerを引継者へ付け替える）。
        """
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        deal_list = deal.deal_list
        # (1) 大前提：案件リストの編集者以上
        is_list_editor = AccessListUserRole.objects.filter(
            access_list=deal_list.access_list, user=user, role__in=['editor', 'admin']
        ).exists()
        if not is_list_editor:
            return False
        # (1b) リストのACL管理者は、編集範囲に関わらず編集できる
        if AccessListUserRole.objects.filter(
            access_list=deal_list.access_list, user=user, role='admin'
        ).exists():
            return True
        # (2) 編集範囲によるAND
        scope = deal_list.edit_scope
        if scope == 'creator_only':
            return deal.owner_id == user.id
        if scope == 'creator_and_participants':
            # 参加者は、「編集可」が付いたDealUser（can_edit。項目名は現物で確認）だけ
            return deal.owner_id == user.id or deal.deal_users.filter(user=user, can_edit=True).exists()
        return True  # all_editors

    @staticmethod
    def can_edit_person(user, person):
        """データレベル権限として、このPersonを編集できるか（編集範囲を含む）。
        creator_onlyのときは、そのリストのACL管理者だけが編集できる（v1.24で修正）。
        自分が作ったContact1件の編集は、can_edit_contact()が判定する（第8.3.4節）。
        特権バイパスはスーパーユーザーのみ。
        """
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        person_list = person.person_list
        if person_list.edit_scope == 'all_editors':
            return AccessListUserRole.objects.filter(
                access_list=person_list.access_list, user=user, role__in=['editor', 'admin']
            ).exists()
        # creator_only：Person全体は、そのリストのACL管理者だけが編集できる
        return AccessListUserRole.objects.filter(
            access_list=person_list.access_list, user=user, role='admin'
        ).exists()

    @staticmethod
    def can_edit_contact(user, contact):
        """Contact単位の編集可否。
        (1)自分が作ったContact（created_by）は、編集範囲に関わらず編集できる
           （入力責任のための特例。範囲はこの1件だけ。第8.3.4節）。
        (2)それ以外は、can_edit_person()と同じ（creator_onlyならACL管理者だけ）。
        機能権限（contacts.change_contact）とのANDは、呼び出し側で行う。
        特権バイパスはスーパーユーザーのみ。
        """
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        if contact.created_by_id == user.id:
            return True
        # creator_onlyの扱い（ACL管理者だけ編集可）も、can_edit_person()が判定する
        return AccessListService.can_edit_person(user, contact.person)
```

**Dealにおける「作成者」の扱いについて（v1.3で新設・重要）**：旧FGの日報リスト設定名「作成者のみ（creator）」をそのまま移植した経緯から、字面だけを見ると`Deal.created_by`（起票者）で判定したくなるが、これは誤りである。FG2のDealには`created_by`（起票者、監査用、変更不可）と`owner`（現在の案件オーナー、付け替え可能）の2つのフィールドが存在し、`FreeGroup2_案件管理機能_仕様書_v1_16` §7.1では「案件を引き継いだ元作成者（created_by）には編集権を残さず、現在のownerが正」という設計方針が既に確定している。したがって、編集範囲`creator_only` / `creator_and_participants`における「作成者」は**常に`Deal.owner`を指し、`Deal.created_by`で判定してはならない**。上記コード例の通り`deal.owner_id == user.id`を用いること。

**呼び出し箇所**：第10.3節の`can_merge_person`と同じ位置づけで、View層の編集ボタン表示制御とService層（更新系処理の入口）の両方に組み込む（`_最終版_FreeGroup2_v1_5_0_認証_認可_LDAP_設計方針v1_5_3`が定める View層／Service層の二重防衛原則に従う）。

以降、第8.1節・第8.3.1節・第10.2節はすべてこのヘルパーを経由する形に統一する（詳細は各節参照）。特権バイパスの判定条件（`is_superuser`のみ）を変更する必要が生じた場合も、この判定用のメソッド群だけを直せば全箇所に反映される。

**`m2m_changed`シグナルの型分岐トラップ（v0.6で追加）**：UserGroupのメンバー変更を監視する`m2m_changed`シグナル（`sender=UserGroup.members.through`）は、操作の経路によって`instance`引数の型が変わる。`user_group.members.add(user)`のように順方向で呼ばれた場合は`instance`がUserGroup、`pk_set`がユーザーIDの集合になる。一方`user.usergroup_set.add(user_group)`のように逆参照経由で呼ばれた場合は`instance`がCustomUser、`pk_set`がUserGroup IDの集合になる。ハンドラ内で`isinstance(instance, UserGroup)`により分岐し、どちらの経路から呼ばれても脱退・加入の対象を正しく抽出できるようにすること。

**v1.23での補足（第6.2節）**：①**`administrable_access_list_ids(user)`を新設する**。戻り値は、`AccessListUserRole`で**管理者**のACLのID（スーパーユーザーは全件）。リストの作成・差し替えと、UserGroupのACLの選択肢に使う（`accessible_access_list_ids()`は、ACLの閲覧・一覧用に残す）。②**編集範囲`creator_only`でも、そのリストのACL管理者は編集できる**（上のコード例の(1b)と、`can_edit_person()`の末尾）。**この例外は、5リスト（案件・パーソン・見積・キャンペーン・活動）に共通で適用する**（本書の拡張。「履歴と経緯」の第15章）。③**部署異動のコード例は、対象のACLをsetにまとめ、IDの昇順で1回ずつ再計算する**（`user_post_save`の二重の再計算もsetで1回にする。第6.5節）。④**`list_admin`が`change_accesslist`を持たない場合**：リストのACLの選択肢は管理者のACLだけなので、ACLの変更権限（`change_accesslist`）は別に配る（運用注記）。


### 6.2.1 キャンペーン・活動のヘルパー（コードは書かない）

見積リスト（第4.12.5節）と同じ形で、次を追加する。置き場所は、`mailings/permissions.py`（キャンペーン）と`activities/permissions.py`（活動）とし、`permissions`アプリへの循環importを避ける。特権バイパスは、すべてスーパーユーザーだけ。

| ヘルパー | 戻り値・内容 |
|---|---|
| `accessible_campaign_list_ids(user)`／`editable_campaign_list_ids(user)` | 閲覧できる／編集者以上のキャンペーンリストのID。新規作成の選択肢、一覧の絞り込みに使う |
| `accessible_activity_list_ids(user)`／`editable_activity_list_ids(user)` | 同上（活動リスト） |
| `can_view_campaign(user, campaign)`／`can_edit_campaign(user, campaign)` | キャンペーンの閲覧・編集（編集範囲を含む）。配信の実行は、これに`send_campaign`を足す |
| `can_view_activity(user, activity)`／`can_edit_activity(user, activity)`／`can_archive_activity(user, activity)` | 第4.13.3節の表のとおり。連動なら案件・キャンペーンのACLへ、活動リストならそのACLへ。取得口`effective_activity_access_list`を経由する。**閲覧は、ACLで見える、または閲覧特例（上の4つ目の条件）で見える**ときに真。特例だけで見える場合は、画面に出す項目を**活動の内容と添付だけ**に絞る（第8.2節）。編集の「作成者」は`owner`（第4.14節） |
| `visible_campaigns_for(user)`／`visible_activities_for(user)` | 一覧・検索のQuerySet。活動は、連動中の活動（案件の案件リスト、キャンペーンのキャンペーンリスト）、活動リストを選んだ活動の3つの条件に、**閲覧特例（実施者`user`・作成者`created_by`・同席者`ActivityUser`のどれかが本人）の条件を4つ目としてORで加え**、1つのQuerySetにまとめる（末尾に`.distinct()`を付ける）。**詳細の判定（`can_view_activity`）と同じ集合**を返すこと（案件管理機能仕様書v1.16の「一覧・詳細の権限集合を一致させる」原則を維持） |

N+1に注意し、一覧では`select_related`で案件・キャンペーン・リストを引く。非表示（第4.13.4節）は、これらの後段でかける。

## 6.3 cronによる整合性検証・自己修復

イベント駆動の実装漏れ（特にDjangoの`QuerySet.update()` / `bulk_create()`はシグナルを発火しない点）に備え、以下を用意する。

- `python manage.py rebuild_all_access_lists`：全AccessListUserRoleを強制再構築する管理コマンド
- 夜間cronでの定期実行を推奨（既存のPermissionSet側の`rebuild_all_permissions`と同じ役割分担）

- **管理者のいないACLの検出と通知**：夜間の再計算で、**実効の管理者（AccessListUserRoleで管理者のユーザー）が0人のACL**を検出し、スーパーユーザーと管理者グループへ通知する。管理者のいないACLは、保存時の検証（第4.2.1節）で作れないため、これは**検証をすり抜けた場合の保険**（退職・異動・UserGroupのメンバー変更、対象の削除による孤児化など）という位置づけである。
- **引継者なしで退職になったレコードの検出**：夜間の再計算で、`owner`が、**退職した（または無効の）ユーザー**のままになっている案件・活動・帳票・キャンペーンを検出し、管理者へ通知する。画面の引継ぎ（第4.14節）を通らない退職（ログイン時のLDAP側の無効化、Django Adminや直接の操作での無効化）は、画面のガードに掛からないため、この検出が受け皿になる。
- **同種の「保存時ガード＋夜間検出」の方針**：「ガードで止める」と「すり抜けたものを夜間に検出する」を、組にして入れる。適用先の案（実装時に洗い出す）：(1)**編集者以上が1人もいないリスト**（案件リスト・パーソンリスト・見積リスト・キャンペーンリスト・活動リスト。作成の選択肢が空になる）。(2)**メンバーが0人のUserGroup**（ACLEntryの対象になっている場合）。(3)**無効のリストにだけ属する新規作成の経路**（作成先の選択肢が0件になるユーザー）。(4)**デフォルトリスト**の無効化・削除（導入時に作るデフォルトリストは、無効化・削除を**拒否**する。「デフォルト」フラグで判別。第4.10節。v1.23で表記を統一）。(5)**担当者（owner）が退職・無効のレコード**（第4.14節の引継ぎ漏れ）。
- 夜間に、**LDAP同期のあとで再計算に失敗したACL**と、**手動の再計算の結果**も確認して、管理者へ通知する。
- **LDAPで見つからない人の通知**：夜間の確認（第6.6節）で見つからなかった人を通知する。無効化はしない。

イベント駆動は即時性（退職者のアクセス即時剥奪等）を担保し、cronはトリガ漏れに対する保険として機能する、という二段構えとする。

## 6.4 シグナル非発火経路への注意喚起

コード君向けの実装ルールとして、以下を明記する。

- `bulk_create()` / `bulk_update()` / `QuerySet.update()`でCustomUser・Department・UserGroup関連のレコードを一括変更する処理を書く場合、対応するシグナルが発火しないため、**必ず`AccessListService`の該当メソッドを明示的に呼ぶこと**
- シグナル定義は、各アプリの直下の`signals.py`に置き、`AppConfig.ready()`で読み込む。抜け漏れは、第14章のテスト観点で確認する
- **LDAPの夜間の読み込み**：取り込みと所属の確認の間は、**シグナルによる再計算を止める**。変更したDepartment・ユーザーから影響するACLのIDを集め、**最後に、IDの昇順で1回ずつ**再計算する。そのあとで、夜間の全ACLの再計算が走る（第6.6節の順番）。



## 6.5 再計算の同時実行

部署異動・UserGroupのメンバー変更・LDAP同期・夜間の再計算が、**同じACLについて同時に走る**と、後から終わった再計算が、古い所属を読んだまま上書きする恐れがある。次を守る。
- **再計算は、ACL単位で、1つのtransactionの中で行う**。transactionの最初に、**対象のAccessListの行を`select_for_update`でロック**し、ロックを取ったあとで**最新の所属を読み直して**から、`AccessListUserRole`を全削除→全挿入する。
- **複数のACLを再計算するときは、ACLのIDの昇順にロックを取る**（順番を固定して、デッドロックを防ぐ）。1ユーザー単位の再計算（異動・退職）も同じ順番に従う。
- 第4.2.1節の「検証と保存」のロックと、**同じ行のロック**を使う（保存と再計算が互いに待つ）。
- 夜間の再計算と、随時の再計算が重なったときは、**後から取ったロックが、先の結果を読み直して**計算するため、結果は同じになる（冪等）。
- **`select_for_update(of=("self",))`の注意**：ロックは、AccessListの行だけにかける（`of=("self",)`）。結合したテーブルの行までロックしない。
- **再計算の失敗の扱い**：①**画面の操作（ACLの保存、メンバーの追加・除外、部署の変更など）**で失敗したら、**同じtransactionの中で、操作ごと取り消す**（保存前の状態に戻る。画面に失敗を出す）。②**LDAP同期の中の再計算**は、**同期を止めず、失敗したACLだけを夜間に作り直す**。**ログイン時の所属の変更**で走る再計算は、②と同じ扱いにする（ログインは通し、夜間に作り直す）。③**どちらの場合も、管理者へ通知し、ログ（ActionLog。第4.9節）に残す**。
- **手動の再計算ボタン（v1.23。推奨として決定済み）**：**1件のACLは、そのACLの管理者**、**全件は、スーパーユーザー**が押せる。押したら、失敗・成功とも、ログに残す。
- **再計算の所要時間の記録**：1回ごとの所要時間を記録し、置き換えの判断（第7.2節）の材料にする。
- **テスト**：PostgreSQLの並行テストで、同じACLの再計算を同時に走らせても、最終的な`AccessListUserRole`が、逐次実行と同じになることを確かめる（第14章）。

## 6.6 LDAPのouの読み込みと、部署への反映

**決定（たんたん）**：**LDAPの組織（ou）を全部読み込んで部署に反映する仕組みを、ACL実装の最初の段階で作る**。v1.24までの「一括の同期は別途決める」は、これで置き換える。**ローカルユーザー・手動の部署も併存する**ことを前提にする。

**決定した内容**

| 項目 | 内容 |
|---|---|
| 取り込むもの | **部署と、すでにFG2にいるLDAPユーザーの所属**。ユーザーの一括取り込みと、自動の退職処理はしない |
| 親子 | **ouの木から入れる**。手で親を設定する画面は作らない（LDAP由来の部署は、管理画面でも直せないまま） |
| 実行 | 初回はコマンド、以後は夜間 |
| 消えたou | 部署を**自動では消さず**、管理者へ通知する |
| 部署でないou | 設定で除外する |
| 手動の部署 | LDAPの環境でも作れる。名前や番号が同じ手動の部署は、**同期で書き換えず**、重複を管理者へ通知する |
| 所属 | **ユーザーがいるou**で決める。ouで決まらない作りのディレクトリは、設定で「属性で決める」（`departmentNumber`等）にする。**自動では切り替えない** |
| 部署が決まらない人 | **所属を空欄にする**（今までいる人も、新しく作る人も。前の所属は残さない） |
| LDAPに接続できない・検索に失敗 | **誰の所属も変えない** |
| LDAPユーザーの所属 | **ログインのときと、夜間の確認で、LDAPの内容に上書きする**（決まらなければ空欄。管理画面で変えても戻る） |
| LDAPから消えた人 | 無効化せず、所属も変えず、管理者へ通知する（第4.20節） |

**今の実装と、足りないもの（`main`の7b5aa47で確認）**

- LDAPの読み込みは、**ログインのときの本人分だけ**（`accounts/ldap_sync.py`）。部署を一括で検索する処理と、そのコマンドはない。**コマンドと、部署を検索する起点の設定（ユーザー検索の`LDAP_USER_SEARCH_BASE`とは別）、除外するouの設定**が新しく要る。
- ログイン時の部署は、`department`・`departmentNumber`の属性から作り、**親は設定しない**。
- `Department`には、**ouの改名・移動を追いかける固定のIDがない**（`ldap_dn`は、改名・移動で変わる）。`ldap_uid`（`entryUUID`／`objectGUID`）を足す（別表G）。
- `Department.name`は一意ではない。ログイン時の「名前で更新または作成」は、**別の親の下に同じ名前のouがあると、エラーでログインできなくなる**。
- ログイン時の「番号で更新または作成」は、**同じ番号の手動の部署を、LDAP由来に書き換える**。

**実装の方針（案。指示書を作るときに現物で確認する）**

1. **同じ部署の見分け方**：まず`ldap_uid`、次に`ldap_dn`。すでにある番号・名前だけのLDAP由来の部署（`ldap_dn`が空）は、初回に**対応の候補を一覧に出し、確認してから結び付ける**（二重登録を防ぐ）。候補が2つ以上なら、自動では結び付けない。
2. **所属の決め方は、設定で明示する**（ouで決める／属性で決める。自動では切り替えない）。①ouで決める環境では、ログイン時に部署を作らない。ユーザーのDNから、取り込み済みの部署を引く。そのouが除外されていれば、上のouへたどる。②属性で決める環境では、今まで通りログイン時に属性から部署を作る。③どちらでも、**部署が決まらなければ所属を空欄にする**。同じ名前・番号の部署が複数あって決められないときも空欄にし、管理者へ通知する。番号で当たった手動の部署は、書き換えない。
3. **再計算**：取り込みの中で部署の親子が変わっても、**部署ごとに何度も再計算せず、終わりに1回**まとめて行う（第6.5節）。取り込みの間は、シグナルによる再計算を止める（第6.4節）。
4. **失敗の扱い**：LDAPに接続できない、結果が0件、などのときは、**何も変えずに**中止して通知する。結果には、追加・改名・移動・消えたou・重複の件数を出し、初回は**変更せずに結果だけ見る実行**も用意する。
5. **ローカル認証だけの環境**では、何も動かない。`both`の環境のローカルユーザーの部署は、管理画面で付けたままで、同期は触らない。
6. **LDAPユーザーの夜間の確認**：**すでにFG2にいるLDAPユーザーだけ**を、LDAPで探す。探すのはログイン名（`LDAP_USER_USERNAME_ATTR`）で、固定ID（`CustomUser`に`ldap_uid`を足す。別表G）を記録済みなら、そちらを優先する（同じログイン名を別の人が使う場合に備える）。見つかれば所属を更新する（決まらなければ空欄）。見つからなければ、**無効化せず、所属も変えず**に通知する。LDAP側で無効になっている人も通知する（ログイン時に無効化する今の動きは変えない）。接続できない、検索に失敗した、ディレクトリが空に見える、などのときは、誰の所属も変えない。**固定ID（`ldap_uid`）は、LDAPのログイン時と、夜間の確認でログイン名が一致したときに、空なら保存する**。
7. **夜間の処理の順番**：「**LDAPの読み込み→全ACLの再計算→検出と通知**」の順に固定する。読み込みが失敗・中断しても、**再計算は必ず走らせる**。所属の更新で、実効の管理者が0人になったACLも、この検出の対象にする（第4.2.1節）。ログイン時にLDAP側の無効で`is_active=False`になった人は、引継ぎを通らないので、担当レコードを夜間に検出する（第6.3節）。

**ディレクトリの作りによる限界**：全員が`ou=People`のような1つのouにいる環境（OpenLDAPに多い）は、ouから所属が決まらないため、設定で「属性で決める」にする（部署は平らになり、配下の継承は効かない）。Active Directoryでも、ouが組織図と一致しない会社がある。**導入前に、顧客のディレクトリのouの作りを確認する**。

**1人1部署のまま**とする（`CustomUser.department`は1つ）。兼務は、UserGroupか、個人を対象にした行で対応する。

---

# 第7章 Department.descendants()の使用方針

## 7.1 現時点での使用継続の根拠

`_最終版_FreeGroup2_v1_5_0_認証_認可_LDAP_設計方針v1_5_3`では、`Department.descendants()`（再帰実装、N+1問題あり）について「LDAP同期内、認証フロー、cron処理では使用禁止」と定めていた。

今回のAccessList再計算処理は、この禁止対象には該当しないと判断する。理由：

- 旧FG（PHP版）の調査結果で、`AccessListUserRoleUpdate`の再計算トリガ（`Dept($dept)` / `Depts($array)`等）が**完全にイベント駆動**であり、cron処理ではないことを確認済み（第6.1節）
- 禁止事項の「cron処理」は、LDAP同期のような「全社員・全部署を毎晩ループする」全件バッチ処理を指しており、「特定のDepartmentが変更されたときだけ、その周辺だけを再計算する」というピンポイントな処理とは性質が異なる
- **夜間のLDAPユーザーの確認（第6.6節）は、全件を回るバッチ**である。対象は、FG2にいるLDAPユーザーと部署で、`descendants()`は使わない。
- 対象顧客規模（中小企業、部署数は数十件・階層2〜4段程度が現実的）を踏まえると、再帰呼び出しによるクエリ数は許容範囲内

## 7.2 将来的な置き換え判断基準

以下のいずれかに該当した場合、`django-mptt` / `django-treebeard` / 再帰CTEへの置き換えを検討する。

- 部署数・階層が想定を大きく超えて増加した場合
- AccessList再計算処理のレスポンスタイムに実運用上の問題が生じた場合
- **（v1.26で更新）「全ユーザー」の行を持つACLが増え**、1回の再計算が全ユーザーの展開になる回数が増えた場合（第9.1節の既定ACLなど）

**数値の基準は決めない**。代わりに、**再計算の所要時間を記録**し（第6.5節）、問題が出たら置き換えを検討する。「全ユーザー」の行を持つACLも、ユーザーの作成・退職のたびに再計算の対象になる。

## 7.3 再計算でのN+1と部署ツリーの扱い

`Department.descendants()`のN+1は、第7.1節の根拠により使用継続の判断を変えない。そのうえで、再計算経路では次の実装方針とする。

- 1回の`rebuild_for_access_list()`の中では、部署ツリー（IDと親ID）を**1クエリで全件取得**し、メモリ内の親子の辞書で子孫を展開する。部署ごとに`descendants()`を繰り返し呼ばない。
- 夜間cronの`rebuild_all_access_lists`（第6.3節）は、部署ツリーの取得を全体で1回にして、全ACLで使い回す。
- `descendants()`自体は変更しない。LDAP同期・認証フローでの使用禁止（第7.1節冒頭）も変えない。

## 7.4 「全社」は部署で表さない（v1.10の「最上位部署が1つ」の前提は、v1.24で廃止）

**「全社」は、ACLの「全ユーザー」の行で表す**（第4.2節）。ひな形も、第9.1節の既定ACLも同じ。v1.10の「最上位部署は1つが前提」と、v1.23の「全社はルート部署で表す」は、廃止した。

部署の階層に依存するのは、**自部署・配下**の判定だけである。現行のLDAP同期は`parent`を設定しないため、**親子は、ouの読み込み（第6.6節）で入れる**。

---

# 第8章 各機能への適用

## 8.1 案件（Deal）

`DealList`を導入する（第4.5節）。`Deal.案件リスト`（FK, NOT NULL）→`DealList.アクセスリスト`（FK）経由でAccessListを適用する。

**統一QuerySetメソッド（v0.7で新設）**：`deals/models.py`のカスタムQuerySetに`DealQuerySet.visible_for(user)`を実装する。自身が`owner`、`DealUser`に含まれる、または`案件リスト`経由の閲覧権限を持つDealを返す統一メソッドとし、View層・API層の一覧取得は必ずこのメソッドを経由すること。Viewごとに`filter(deal_list__access_list__user_roles__user=user)`のようなクエリを個別に書くと、条件の綻びが生まれやすく認可漏れの温床になるため、手書きを禁止する。

**特権バイパス（v0.8で追加、v0.9で共通ヘルパー経由に変更）**：`visible_for(user)`は第6.2節の`AccessListService.accessible_deal_list_ids(user)`（特権バイパスを内包）を使い、`deal_list_id__in=`で絞り込む。個別に`is_superuser`判定を書かないこと（特権バイパスはスーパーユーザーのみ）。

**未認証・重複行対策（v0.9で追加）**：`visible_for(user)`の冒頭に`if not user.is_authenticated: return self.none()`を入れる。また、`owner` / `DealUser`（M2M） / `案件リスト`の3条件をORで結合するため、複数の関与者が登録された案件や、自分がownerかつDealUserにもなっている案件が複数行として重複しうる。**必ず末尾に`.distinct()`を付与すること**。

```python
# deals/models.py（イメージ）
class DealQuerySet(models.QuerySet):
    def visible_for(self, user):
        if not user or not user.is_authenticated or not user.has_perm('deals.view_deal'):
            return self.none()
        accessible_ids = AccessListService.accessible_deal_list_ids(user)
        return self.filter(
            Q(owner=user) | Q(deal_users__user=user) | Q(deal_list_id__in=accessible_ids)
        ).distinct()
```

**編集可否**：閲覧（`visible_for`）とは別に、編集可否は`AccessListService.can_edit_deal(user, deal)`（第6.2節）で判定する。View層のボタン表示制御・Service層の更新処理入口の両方でこれを経由すること。DealUserは閲覧（本節）に加えて、編集範囲設定が`creator_and_participants`の場合に編集可否にも影響する（第4.5節・第6.2節）。

**表示設定・無効との関係（v1.7）**：`visible_for()`は変更しない。ユーザー別の「非表示」（第4.11節）は、一覧・検索などのViewが`visible_for()`の後段で別途かける絞り込み（対象は第4.11.4節）であり、`visible_for()`の中には入れない。DealListが無効（第4.10節）でも、`visible_for()`の結果は変わらない。

**閲覧の機能権限**：`visible_*_for()`と`can_view_*`は、冒頭で**閲覧の機能権限**を確認し、なければ何も返さない（owner・参加者・閲覧特例も同じ）。案件・活動・パーソン・Contactの一覧・詳細、会社詳細の中の一覧、ホームの集計、CSV、選択欄のすべてに効く。会社そのものの基本情報は、全員が見られるままとする（第8.9節）。管理者・営業・閲覧者の3ロールには、案件・活動・パーソン・Contact・キャンペーン・帳票の閲覧権限が配られている（初期データで確認。本番でロールやグループを手で変えている場合だけ確認する）。

### 8.1.1 案件の削除と関連データ

**位置づけ**：案件の削除は、**誤登録の取り消し用**である。日常の整理は、**アーカイブ（論理削除）**で行う。削除が止まったときは、画面に「**アーカイブしてください**」と案内する。**強制削除は、スーパーユーザーだけ**ができる。

**語の整理**：本書の「削除」は**物理削除**（レコードを消す）を指し、「アーカイブ」は論理削除（`is_archived`。消さずに退ける）を指す。案件詳細で「活動を一緒に消す」と書くのは、**活動の物理削除**である。
- **案件を削除できる人**：案件のowner（今も編集者以上のとき）、案件リストのACL管理者、スーパーユーザーだけ（第4.15節）。
- **v1.23で決定（帳票のある案件）**：帳票（見積書・請求書）は、見積書DB側で**物理削除できず、取消だけ**である。そのため、**帳票のある案件は、削除せず、アーカイブだけ**にする（スーパーユーザーでも削除しない）。

- 案件を削除するときは、**関連データ（活動など）も一緒に消すかを、確認画面で聞く**。確認画面には、**種類別の件数**（活動、添付、案件に紐づく人・会社の行など）を出す。
- **削除権限のない活動が含まれるとき**は、**案件ごと削除を止める**（一部の活動だけを残して案件を消すことも、権限のない活動を巻き込んで消すこともしない）。活動の削除権限は、**第4.15節の共通の表のとおり**（活動のowner〔今も編集者以上のとき〕、実効のリストのACL管理者、スーパーユーザー。かつ機能権限）。v1.20で、アーカイブ権限との同一条件をやめた。止めたときは、権限のない活動が何件あるかだけを出し（内容は出さない）、「**アーカイブしてください**」と案内する。
- **帳票（見積書・請求書）がある案件は、削除できない**（見積書DB仕様書の案件FKはPROTECT。第4.12.3節）。確認画面にも、帳票の件数と、削除できない旨を出し、「**アーカイブしてください**」と案内する（v1.24で一本化。帳票は物理削除できず、取消だけのため、「帳票を先に削除する」「別の案件へ付け替えてから削除する」という手順は、案内しない）。
- **「一緒に消さない」を選んだとき**：連動中の活動は、案件を失うと制約（第4.13.2節）に違反するため、**移し先の活動リストを選ばせて**、案件との紐づけを外して残す。活動リストを選んでいた活動は、そのまま残る。**キャンペーンの削除も、同じ作りにする**。削除権限のない活動が1件でもあれば、「一緒に消さない」を選んでも、削除を止める。**実装の前提**：「紐づけを外して残す」は、**サービス層が、同じtransactionの中で、(1)活動に移し先の活動リストを設定し、(2)`Activity.deal`・`Activity.campaign`を明示的に`None`へ更新し、(3)そのあとで案件・キャンペーンを削除する**順で行う。`Activity.deal`・`Activity.campaign`を`PROTECT`にする方針（下記）のため、DBが自動で`None`にすることはない。(1)(2)を忘れると、削除が`ProtectedError`で止まる（安全網として働く）。
- **強制削除（スーパーユーザーのみ）**：削除権限のない活動が含まれていても、スーパーユーザーは、件数を確認画面で確認して実行できる。**帳票がある案件は、スーパーユーザーでも削除できない**（DBのPROTECTで保護。v1.16で決定。v1.24：帳票のある案件は、アーカイブだけ）。
- `Activity`の案件FK・キャンペーンFKは、サービス層の取りこぼしに備えた安全網として、**PROTECT**にする（案件管理機能仕様書v1.16はSET_NULLのため、改訂が必要）。
- 削除の操作は、ActionLogに記録する（件数つき）。

## 8.2 活動履歴（Activity）（v1.13で全面改訂）

独立した`ActivityList`を、v1.13で新設した（第4.13.2節。v1.12までは作らない方針だった）。Dealに紐づく活動はDealへの委譲を維持し（`FreeGroup2_案件管理機能_仕様書_v1_16` §7.3の設計を踏襲）、Dealに紐づかない活動は、活動リストで判定する。活動の横断権限（`activities.view_all_activities`・`activities.edit_all_activities`）は、v1.12で廃止済み。例外はスーパーユーザーだけ。

判定は第4.13.3節の表のとおり、分岐する：

- **Dealに紐づく活動**：既定は案件のACLに連動する（案件の案件リストのAccessListが適用される。閲覧は`can_view_deal`）。選び直しで、自分が編集できる活動リストへ分けられる。
- **Campaignに紐づく活動**（キャンペーンフォロー活動）：既定はキャンペーンのACLに連動する（第4.13.3節）。選び直しで活動リストへ分けられる。
- **どちらにも紐づかない活動**（社内会議等の純粋な社内活動）：活動リストを必ず選ぶ。

**活動の当事者の閲覧特例は、残す。閲覧のみ（v1.15で範囲を確定）**：活動の**実施者`user`・作成者`created_by`・同席者（ActivityUser）**は、ACL上の権限がなくなっても、**自分が関わる活動を閲覧できる**。**編集の特例は設けない**。帳票の作成者特例（閲覧だけ可、編集は不可。第8.5節）と同じ形である。

- **特例で見えるのは、活動の内容だけ**：特例**だけ**で見えている人（ACLでは見えない人）には、活動の種別・日時・場所・内容メモなど、**活動自身の項目と添付だけ**を見せる。**案件名・金額・案件へのリンク**（キャンペーンの場合は、キャンペーン名・リンク）は**出さない**（案件のACLで守られた情報を、活動経由で漏らさないため）。ACLでも見える人には、通常どおり出す。
- **社外参加者は、特例の対象外**：社外参加者（`ActivityPerson`。社外のパーソンで、ログインしない人）は、ユーザーではないため、特例の対象にならない。社内の同席者（`ActivityUser`）だけが対象。
- **理由**：自分が記録した（または同席した）活動が、異動や案件の付け替えで突然見えなくなるのを防ぐ。編集・アーカイブは、ACLで編集者以上でなければできない。
- **範囲**：特例で見えるのは、その人が当事者になっている活動だけ。案件・キャンペーンの詳細や、ほかの活動は見えない。
- 見えているが編集できない場合は、第8.6節のずれの通知で見える形にする。
- **編集の条件**：判定用の担当者`owner`（初期値は作成者。第4.13.2節）で判定する。連動中の活動の編集は、**連動先のACLで編集者以上、かつ担当者（`owner`）または同席者（編集範囲`creator_and_participants`相当）。**または連動先のACL管理者**。かつ`change_activity`**（第4.13.3節と同じ書き方）。活動リストを選んだ活動の編集は、活動リストのACLで編集者以上、かつそのリストの編集範囲、かつ`change_activity`。退職時は、ownerだけを引継者へ付け替える（実施者は付け替えない。第4.14節）。
- **案件詳細での活動の注記**：案件詳細の活動の一覧では、**その人が閲覧できる活動だけ**を出す。見えない活動がある場合は、「**ほかに見えない活動がN件あります**」と**件数だけ**注記する（内容・実施者・日時は出さない）。
- **活動が紐づく先**：現行の案件管理機能仕様書v1.16では、`Activity`が紐づくのは**案件（`deal`）とキャンペーン（`campaign`）だけ**である（パーソンは、`ActivityPerson`で「接触した相手」として持つが、活動の判定の根拠にはしない。将来の`project`・`schedule`・`task`は未実装）。したがって、第4.13.2節の「どちらにも紐づかない活動」は、案件にもキャンペーンにも紐づかない活動を指す。

## 8.3 パーソン階層（Person／Contact／BusinessCard／OriginalImage）

### 8.3.1 継承できる範囲

| モデル | 判定方法 |
|---|---|
| Person | PersonListから直接判定 |
| Contact | Person経由でPersonListに委譲（`person`はNOT NULL FKであり、マージ時もサバイブ側へ付け替えられる＝第1章の前提確認の通り、常に現在の生存Personを指すため迷いなく継承できる） |
| BusinessCard（Contactあり、`ocr_result=business_card`） | Contact経由でPersonListに委譲 |

**Contactの編集の判定**：Contactの編集も、**パーソンリストのACL（編集者以上、第4.6節の編集範囲）と、作成者`created_by`の特例（第8.3.4節）だけ**で判定する（`can_edit_contact()`、第6.2節）。**(1)`contacts.edit_all_contacts`は廃止する**（全件編集の例外を認めない。v1.11の全件バイパス廃止と同じ考え。例外はスーパーユーザーだけ。別表I）。`contact_admin`Groupから、この権限を外す。全件を編集したい人は、全社のパーソンリストの編集者にする（第6.2節の方針）。**(2)現行の「担当者（`managed_by`）本人だけが編集できる」制限も、ACLの判定に置き換える**。`managed_by`は、担当者の表示・検索のための項目として残してよいが、**編集の権限判定には使わない**（現案。項目を残すかは、本編仕様書側で確認）。機能権限（`contacts.change_contact`）とのANDは、これまでどおり（第3章）。

**統一QuerySetメソッド（v0.7で新設）**：`persons/models.py`のカスタムQuerySetに`PersonQuerySet.visible_for(user)`を実装する。`status='active'`かつ`パーソンリスト`経由の閲覧権限を持つPersonを返す統一メソッドとする（created_by特例は第8.3.4節の通り一覧には含めない）。View層・API層の一覧取得は必ずこのメソッドを経由し、Viewごとの個別クエリ手書きは禁止する（第8.1節のDealQuerySet.visible_for()と同じ理由）。

**特権バイパス（v0.8で追加、v0.9で共通ヘルパー経由に変更）**：`visible_for(user)`は第6.2節の`AccessListService.accessible_person_list_ids(user)`（特権バイパスを内包）を使い、`person_list_id__in=`で絞り込む。個別に`is_superuser`判定を書かないこと（特権バイパスはスーパーユーザーのみ）。第8.1節のDealQuerySet.visible_for()と同じく、未認証ユーザーには`self.none()`を返す。

```python
# persons/models.py（イメージ）
class PersonQuerySet(models.QuerySet):
    def visible_for(self, user):
        if not user or not user.is_authenticated or not user.has_perm('persons.view_person'):
            return self.none()
        accessible_ids = AccessListService.accessible_person_list_ids(user)
        return self.filter(status='active', person_list_id__in=accessible_ids)
```

**編集可否**：閲覧（`visible_for`）とは別に、Person全体の編集可否は`AccessListService.can_edit_person(user, person)`、Contact単位の編集可否は`can_edit_contact(user, contact)`（いずれも第6.2節）で判定する。View層・Service層の両方でこれを経由すること。

**表示設定・無効との関係（v1.7）**：`PersonQuerySet.visible_for()`も変更しない。ユーザー別の「非表示」（第4.11節）は一覧・検索のViewが後段でかけ、PersonListの無効（第4.10節）は閲覧可否に影響しない。

### 8.3.2 継承できない範囲

| モデル | 判定方法 |
|---|---|
| BusinessCard（Contactなし。`not_business_card`／`insufficient_info`／`ocr_failed`／`others`） | Personへの経路が存在しないため、PersonListは適用外。**元画像のアップロード者またはowner**（`OriginalImage.user`・`OriginalImage.owner`経由。第8.3.3節。v1.20でownerを加えた）と**スーパーユーザー**＋機能レベル権限（`cards.view_businesscard`。元画像は`cards.view_originalimage`）で判定する |
| OriginalImage | 第8.3.3節参照 |

**実装前の確認事項**：上記のBusinessCard状態区分（`not_business_card`／`insufficient_info`／`ocr_failed`／`others`）が、実装時点のモデルの`choices`定義と一致しているか、コード君側で現物のコードを確認すること。

### 8.3.3 OriginalImage（元画像）の閲覧：アップロード者・owner・スーパーユーザーだけ（v1.20で全面改訂）

**決定（たんたん）**：**元画像（`OriginalImage.image_file`。複数名刺を含み得る）を見られるのは、アップロード者・owner・スーパーユーザーだけ**とする。**v1.19までの「その画像の全名刺について、対応するPersonを見られる人だけ（積集合）」の判定は、廃止する**。理由：1枚の元画像に複数の名刺（複数のPerson）が写るため、PersonListの単一継承は成り立たず、積集合の判定は、SQLも、マージ確認画面での公開範囲の計算（旧M2）も、複雑になっていたため。元画像は、名刺をスキャンした作業用の素材であり、見せる相手を、取り込んだ本人とその引継者に絞るのが、最も安全で単純である。

- **見える人**：(1)**アップロード者**（`OriginalImage.user`）、(2)**owner**（判定用の担当者。下記）、(3)**スーパーユーザー**。**機能レベル権限**（`cards.view_originalimage`）との**AND**は、これまでどおり。ACL・PersonListは、元画像の判定に使わない。
- **ownerの新設**：`OriginalImage.owner`（仮。FK(CustomUser, PROTECT, NOT NULL)）。**最初の値はアップロード者**。**退職時は、引継者を指定して付け替える**（第4.14節。「退職済みownerのレコードを作らない」原則）。**アップロード者`user`は、事実の記録として付け替えない**ため、owner変更後も、アップロード者は自分の元画像を見られる。
- **ownerを変えられる人**：現owner本人、スーパーユーザー（現案。元画像はリストを持たないので、ACL管理者はいない）。移譲先は、有効なユーザー。ActionLogに`OWNER_CHANGED`（対象種別＝元画像）を記録する（第4.9節）。
- **名刺の切り抜き画像（`BusinessCard.card_image`）**：**今までどおり、Contactの見え方に従う**（PersonListのACL、およびContactの作成者`created_by`の特例。第8.3.4節）。**Contactを持たない名刺**（第8.3.2節）は、元画像と同じく、アップロード者・owner・スーパーユーザーで判定する。機能権限は`cards.view_businesscard`。
- **一覧・詳細・ダウンロード**：元画像のURLは、上の判定を通ったときだけ返す（静的URLで配らない）。他人の元画像は、画面上でマスキング（非表示）にする（第8.3.4節）。
- **マージ確認画面との関係**：元画像は、PersonListの公開範囲と無関係になったため、**Personのマージ確認画面（第10.1節）の計算から、元画像を外す**（旧M2は不要）。
- **移行**（第9.2.2節と同じ3段階）：`OriginalImage.owner`を`null=True`で追加→**アップロード者をownerへコピー**→`null=False`。アップロード者が退職済み・不明の元画像は、移行前の一覧に出して、管理者かスーパーユーザーが決める。
- **本編仕様書側との調整**：`OriginalImage`へのowner追加は、本書のスコープを超え、`FreeGroup2本編仕様書_v1_6_3`のモデル定義の変更を伴う（「履歴と経緯」の第15章）。

### 8.3.4 Contact.created_by本人の閲覧・編集特例（v1.2で編集を追加、範囲は変更なし）

`Contact.created_by`本人は、PersonListの設定に関わらず、**自身が作成した当該Contactレコード**を閲覧・編集できる。

この特例の本来の目的は「自分が入力した情報の正確性に自分が責任を持つ以上、その情報は常に見られる（そして訂正できる）べき」という点にある。マージによって合流してきた、自分とは無関係な他人作成のContact情報まで見せる・触らせる根拠にはならないため、Person全体ではなく作成した当該Contact単体に対象を限定する。

**v1.2での追加：編集可否**：v1.1までは閲覧の可否のみを定めていたが、第4.6節でPersonListに「編集範囲」設定（`creator_only` / `all_editors`）を新設したことに伴い、編集可否も明記する。

- **自分が作成したContactは、PersonListの権限（第3.3節）・編集範囲設定（第4.6節）に関わらず、常に編集可能**とする。これは「自分の入力ミスを訂正できないのは趣旨に反する」という理由による。判定は`AccessListService.can_edit_contact(user, contact)`（第6.2節）に一元化する
- **【v1.3で明記】この特例がバイパスするのはあくまでデータレベル権限（PersonListの権限・編集範囲設定）のみである。機能レベル権限（閲覧は`contacts.view_contact`、編集は`contacts.change_contact`）は本特例によって不要にはならず、通常通りAND条件として必要**。コード君が「created_by特例＝機能レベル権限すら不要」と拡大解釈しないよう、実装指示書には両者を混同しない旨を明記すること
- 他人が作成したContactの編集可否は、通常通り第3.3節の権限レベルおよび第4.6節の編集範囲設定に従う（`creator_only`設定のPersonListでは、作成者以外は編集者権限を持っていても編集不可。そのリストのACL管理者は編集できる）
- この特例は、作成時点でPersonListへの編集権限を保持していたユーザーが、その後の異動・退職・第5.3節の例外処理等で権限を失った場合に主に機能する（第1章の前提通り、作成自体は編集者以上の権限を持つPersonListからしか選べないため、「最初から無権限で作成された」ケースは発生しない）

**画像への適用範囲（v0.4で修正）**：created_by特例が及ぶのは、**名刺の切り抜き画像だけ**である（v0.4からの方針）。**元画像は、v1.20で、ACLとも特例とも別の、アップロード者・owner・スーパーユーザーだけの判定になった**（第8.3.3節）。

- **BusinessCard.card_image**（トリミング済みの1名刺単体の画像）：created_by本人は常に閲覧可能。1名刺分の情報しか含まないため、元画像のような複数名刺の問題が発生せず、**Contactの見え方に従う**（PersonListの判定、または自分が作ったContactの特例）。
- **OriginalImage.image_file**（複数名刺を含み得る元画像そのもの）：created_by特例は**及ばない**。見られるのは、アップロード者・owner・スーパーユーザーだけ（第8.3.3節）。

**画面制御ルール**：PersonListの権限を持たないユーザーが、created_by特例によりアクセス可能なContactを持つ場合の画面挙動を以下の通り定める。

- **自身が作成したContactの詳細画面、および当該Contactが紐づくPersonの詳細画面**は403で弾かない。表示自体は許可する（200 OK）（v0.5で範囲を明確化：これはあくまで「自作Contactおよびその親Person」に限った話であり、**自身が作成していない他人のContactの詳細画面は、PersonListの閲覧権限がなければ従来通り403 Forbidden（または404）で弾く**。created_by特例が既存の403判定を全面的に無効化するものではない）
- Person詳細画面上で閲覧できるのは、**Personの基本属性（氏名等、個人が特定できる最小限の情報）**、**自身が作成したContact履歴**、および**自身が作成したContactに紐づくBusinessCard.card_image（トリミング済み画像）のみ**
- 他人が作成したContact履歴・OriginalImage（元画像）は、画面上でマスキング（非表示）する
- **Deal履歴について（v0.4で訂正）**：当該Personに紐づくDealの閲覧可否は、本特例による一律マスキングの対象としない。Dealの閲覧可否はDeal自身のAccessList（DealList経由）で独立に判定する。PersonListの権限がないことを理由に、Deal側で正当な閲覧権限を持つユーザーの表示まで奪ってはならない。**実装上の注意（v0.6で追加）**：`PersonDetailView`の`get_context_data`でテンプレートに渡すDeal一覧は、`person.deals.all()`のような素朴なクエリを渡してはならない。必ず第8.1節で定義した`DealQuerySet.visible_for(request.user)`を経由したQuerySetを渡すこと。素朴な全件取得を渡すと、DealListの権限を持たないDealまで画面に露出する

**既知の軽微な妥協点（v0.5で追記）**：Personの基本属性（氏名等）は、自身が作成したContact以外の情報（他人が後から訂正した氏名等）で上書きされている場合がある。created_by特例は「自分が作成したContactの内容」に限定する設計だが、Personの基本属性表示だけは例外的に最新値をそのまま見せる（自分のContact作成時点の値に固定しない）。実害は氏名程度の軽微なものであり、意図的に許容する妥協点として扱う。

**一覧画面（ListView）での扱い**：`PersonListView` / `ContactListView`等の一覧画面は、**PersonList経由の正規の権限のみで絞り込む**（created_by特例は一覧のフィルタ条件に含めない）。created_by特例は、**活動履歴・通知等、created_by本人に紐づく別画面からの直リンクアクセス時のみ**適用する（v0.5で明確化：通常のPerson／Contact検索画面はPersonList経由の権限だけで絞り込まれるため、権限のないPersonはそもそも検索結果に出てこない。「検索結果からの直リンク」という表現は誤解を招くため削除し、活動履歴・通知経由の直リンクに限定する）。理由：一覧クエリに`created_by`による結合条件を加えると、大量データ時の`distinct()`コストで一覧画面全体が重くなるため。

**実装上の要件**：Person詳細画面でContact履歴を列挙する箇所すべてで、「このContactは自分が作成したものか」による行単位の表示可否フィルタ、および編集ボタンの表示可否フィルタ（`can_edit_contact()`、v1.2）が必要になる（PersonListの範囲外にあるPersonでも、created_by本人であれば当該Contact行と、それに紐づくBusinessCard.card_imageだけは表示・編集可能とする）。この行単位フィルタと上記マスキングルールの実装をコード君向けの実装ルールとして明記すること。

**既存ルーティングとの整合（v0.9で追加）**：FG2の既存仕様では、Person詳細画面（`persons:person_detail`）は`Person.status == 'active'`の場合、専用画面を持たず代表コンタクト（`primary_contact`）の`ContactDetailView`へ302リダイレクトするアーキテクチャになっている。created_by特例のユーザーがこのURLを開いた際、代表コンタクトが他人の作成したものであれば、リダイレクト先の`ContactDetailView`で通常の403（8.3.4の「他人のContactは403で弾く」原則）に引っかかってしまい、「特例でPersonは見られるはずなのに何も見えない」という矛盾した挙動になる。`PersonDetailView`（または`persons:person_detail`のルーティング処理）は、**PersonListの正規権限を持たず、created_by特例のみでアクセスしているユーザーの場合、代表コンタクトへの302リダイレクトをバイパスし、当該ユーザー自身が作成したContactの詳細画面へリダイレクトする（または、代表コンタクトに依存しないマスキング専用のPerson画面を描画する）**よう分岐を追加すること。**タイブレーク規則**：当該ユーザーが作成したContactが同一Person配下に複数存在する場合（役職変更等で複数回登録しているケース）、`created_at`降順で最新のものの詳細画面へリダイレクトする。

**Contactの作成者特例を残す理由**：案件・活動の編集には、作成者の特例を設けない（ACLだけで判定する）。帳票と活動は、作成者（・当事者）に**閲覧だけ**の特例を残す（第8.5節・第8.2節）。**Contactだけは、入力責任のため、閲覧と編集の両方の特例を残す**。理由：権限を失った入力者が、自分の入力した1件を訂正できないのは、入力責任に反する。特例の範囲は、**自分が作ったContact1件と、その名刺の切り抜き画像に限られる**（Person全体や、他人作成のContactには及ばない）。**退職時**は、第4.14節の引継ぎでレコードの担当を付け替えるため、この特例が主に効くのは、**異動などで権限を失ったとき**である。

**Contactは、判定用のownerを持たない**：帳票・活動・キャンペーン・案件と違い、Contactには付け替える担当者の項目がない。Contactの閲覧・編集は、**PersonListのACLと、`created_by`の作成者特例だけ**で判定する。退職しても、`created_by`は付け替えない（第4.14節）。

**v1.24での補足（リスト未指定の元画像）**：**パーソンリストが未指定の元画像（移行前にアップロードされ、OCR待ちのもの）は、OCRでのPerson作成が失敗しないよう、デフォルトのパーソンリストを使う**。

**v1.23での補足（OCRのContactの作成者）**：OCRで作るContactは、**アップロードした人（`original_image.user`）を`created_by`にする**（新規実装）。現行コード（`cards/tasks/ocr_pipeline.py`のContact作成）は、`created_by`・`managed_by`を設定していない。これで、作成者の特例（第8.3.4節）と、重複検出の担当者の決め方（アップロード者）がそろう。**`managed_by`は、ACL判定に使わない**（第8.3.1節）。**Personは`owner`を持たず**、`creator_only`は、**Person本体はACL管理者・スーパーユーザーだけが編集**、**自分が作ったContact1件は作成者の特例**で編集できる意味とする（第4.15節）。


### 8.3.5 OriginalImageアップロード時のPersonList選択

**背景**：新規Person作成方式を「作成時に編集者以上のPersonListから必ず選択させる」に統一した（第4.6節）ことに伴い、OCR経由での新規Person生成（OriginalImage→BusinessCard→Contact→Person）についても同様の選択が必要になる。ただしOCRは非同期処理（`process_pending`）であり、アップロード時点ではPerson／Contactがまだ存在しないため、Person／Contact作成フォームと同じ方式は使えない。

**フロー**：

1. OriginalImageアップロード画面で、`editable_person_list_ids(user)`（第6.2節）を選択肢としたPersonList選択を必須項目とする
2. 選択されたPersonListを`OriginalImage`モデルの新設フィールド「アップロード時指定パーソンリスト」（FK(PersonList, PROTECT, null=True)、related_name='+'、第4.7節参照）に保持する
3. OCR完了後、当該OriginalImageから新規に生成されるPerson（重複検出でどの既存Personともマージされなかったもの）に、このPersonListを適用する
4. 重複検出（DuplicateCandidate）により既存Personとマージされた場合は、このPersonListは適用しない（第10.1節。マージでPersonListは変わらない）
5. 1枚のOriginalImageに複数名刺（＝複数の新規Person）が含まれる場合（第8.3.3節参照）、新規生成される全Personに同一のPersonListが一律適用される

**本編仕様書側との調整が必要な点**：上記2の`OriginalImage`モデルへのフィールド追加は、本書（AccessList設計方針）のスコープを超え、`FreeGroup2本編仕様書_v1_6_3`側のOriginalImageモデル定義への変更を伴う。実装前に本編仕様書側の担当ラインとの整合確認が必要である。

### 8.3.6 CSVインポート（v1.7）とのPersonList整合

`FreeGroup2_インポートエクスポート機能_仕様書_v1_6`で仕様策定中のCSVインポート機能は、1回の操作で複数のPersonを一括生成する。第4.6節の「作成時に編集者以上のPersonListから選択」ルールを、以下の方式で適用する。

- インポート実行前の画面で、`editable_person_list_ids(user)`を選択肢としたPersonList選択を1回だけ行わせる
- 選択されたPersonListを、当該インポート回で新規生成される全Personに一括適用する（行ごとの個別選択は行わない）
- 既存Personとのマッチング（重複検出）によって新規作成されずに更新扱いとなる行については、このPersonList指定は適用しない（第10.1節に準ずる）

**確認が必要な点**：`FreeGroup2_インポートエクスポート機能_仕様書_v1_6`は既にレビュー完了・承認済みであり、PersonList関連の記述の有無、および画面フロー（インポート設定画面の項目構成）との整合を、インポート仕様書側の担当ラインと突合する必要がある。本書はインポート機能側の詳細フローまでは規定しない。

### 8.3.7 画像の保護：元画像・切り抜き・OCRのJSON

**現状（`main`の`nginx/nginx.conf`）**：`/media/`を、そのまま静的に配信している。画面も、このURLを直接使っている。**URLを知っていれば、ログインしていなくても取得できる**。ACLを入れる前の今も、同じ状態である。

**決定**：**ACLの実装と同時に、直す**。①元画像・名刺の切り抜き・OCRのJSONは、**認証と権限の判定を通した配信**にする（Djangoのビューが判定し、nginxの内部転送で返す方式を推奨。添付ファイルの既存の保護の方式があれば、それに合わせる。**現物で確認**）。②判定は、**元画像・OCRのJSON＝第8.3.3節（アップロード者・owner・スーパーユーザー）**、**切り抜き＝Contactの見え方**（第8.3.1節）。**Contactのない名刺の切り抜きは、元画像と同じ**。③**`/media/`の直接の公開は止め**、画像は、直接配信されない保護ディレクトリに移す。移すのは、`/media/`にある画像とJSON（元画像、切り抜き、OCRのJSON、OpenCVのマスク画像`debug_masks`、開発用の`debug`・`corrected`）。マスク画像と開発用の画像は、元画像と同じ判定にする。添付ファイル・自社ロゴ・角印は、すでに保護ディレクトリ側なので対象外。④**既存のファイルの移行**：移行コマンドで移し、DBのパスを更新する。旧URLは404にする。⑤テスト：未ログイン・権限のない人が、画像のURLを直接開けないこと、権限のある人が開けること。

**画像を移す前の前提条件**：**保護ディレクトリ（`protected_media`）を永続の保存領域にし、バックアップの対象に入れる**。`protected_media`の永続化は、PR #41で`main`（bdba5c6）に入った（**webとcron**に割り当て。cronのOCR処理からも読める）。**nginxには割り当てていない**。画像をnginxの内部転送で返す方式にするときは、nginxにも読み取り専用で割り当て、READMEの「`nginx`には割り当てません」という記述も直す。


## 8.4 既存DealUser／ActivityUserとの共存

`FreeGroup2_案件管理機能_仕様書_v1_16` §5.3の通り、DealUser／ActivityUserはAccessList導入後も消えず、「ACL上は見えない設定でも、関与者として登録されていれば個別に見える」というOR条件の恒久的な仕組みとして残り続ける（閲覧について）。**v1.2で追加**：編集可否についても、第4.5節の編集範囲設定が`creator_and_participants`の場合、DealUserであることが編集可否判定（`can_edit_deal`、第6.2節）に加算的に作用する（**v1.20で明確化：加算の対象は、「編集可」が付いたDealUser〔`DealUser.can_edit`。項目名は現物で確認〕だけ。閲覧だけのDealUserは、編集可否に作用しない**）。ただし編集範囲設定が`creator_only`または`all_editors`の場合、DealUserであることは編集可否に影響しない（`creator_only`はownerとリストのACL管理者、`all_editors`はリスト編集者全員であり、いずれの場合もDealUser該当性は判定条件に含まれない）。

## 8.5 見積書・請求書（quotations）

見積書DB仕様書v0.6.32は、閲覧・編集の判定を帳票の判定関数1か所（`quotations/permissions.py`の`visible_quotations_for` / `visible_invoices_for` / `can_view_*` / `can_edit_*`）にまとめ、「AccessListを入れるときは、この関数の中だけを差し替える」と設計済みである（同仕様書§13.1・§19）。本書では、その中身を次のとおりに差し替える。画面・サービス層・PDF・添付ファイル・原価・メール送付・活動の関連は、すべてこの関数を通るため、呼び出し側は直さない（判定関数の外にある帳票管理者の判定は別。下の補足）。

帳票のアクセス権（第4.12.1節）が「案件に連動」か「見積リストを選んだ帳票」かで、判定の根拠が変わる。

| 判定 | 案件に連動（案件がある・見積リストが空） | 見積リストを選んだ帳票（案件の有無を問わない） |
|---|---|---|
| 閲覧 | 帳票の閲覧権限（機能レベル） **AND** その案件を閲覧できる（`can_view_deal()`、第8.1節の`visible_for()`の範囲。**現行と同じ**） | 帳票の閲覧権限（機能レベル） **AND** 見積リストが`accessible_quotation_list_ids(user)`に含まれる（AccessListUserRoleに行がある） |
| 編集・確定・取消 | 帳票の編集（確定）権限 **AND** その案件を編集できる（`can_edit_deal()`。**現行と同じ**） | 帳票の編集（確定）権限 **AND**（下記の2段階の判定） |
| 一覧（`visible_*_for()`） | 閲覧できる案件に属し、見積リストが空の帳票 | 閲覧できる見積リストを選んだ帳票 |

- **見積リストを選んだ帳票の編集判定は2段階（v1.9で明示）**：(1) **見積リストのAccessListのAccessListUserRoleで、そのユーザーが編集者以上であること**（第6.2節の`can_edit_deal()`の「大前提」と同じ考え方）。(2) そのうえで、**見積リストの編集範囲（`edit_scope`）**で絞る（`all_editors`：(1)を満たせば誰でも／`creator_only`：帳票のowner（判定用の担当者。第4.12.3節・第4.14節）と、そのリストのACL管理者。**v1.18で、作成者`created_by`からowner基準に統一**）。両方を満たして初めて編集できる。
- **見積リストを選んだ帳票は、案件の権限を使わない**。案件がある帳票でも、見積リストのACLだけで判定する（案件のオーナー・DealUserであることは、その帳票の閲覧・編集に影響しない。ACLを分けるという意図どおり）。
- **帳票の作成者は、閲覧だけ常に可、編集は不可（v1.10の「特例なし」を変更）**：帳票の作成者本人（`created_by`）は、リストの権限を失っても、**自分が作った帳票を閲覧できる**（一覧・詳細）。**編集・確定・取消はできない**（リストの権限だけで判定する）。権限を失った後の作り直しは、後任（編集できる人）が、その帳票を**「複製」**して行う。案件の編集には作成者特例を設けない（案件ではowner〔現在の担当者〕が`visible_for()`に常に含まれる）。見積リストの編集範囲`creator_only`の「作成者」は、**判定用のowner**で判定する（第4.12.3節）。作成者とACLのずれ（編集できない・見られない相手が出る）は、第8.6節の帯で気づける。
- **帳票の作成者の閲覧特例の運用**：(1)**管理側の集計**：特例でしか見えていない帳票（ACLでは見えず、作成者`created_by`の特例だけで見える帳票）を、ユーザーごとに一覧・集計できる**管理コマンド**（`report_creator_visible_documents`、仮。管理画面は作らない）を用意する。**出力には、帳票ごとに、案件・リスト（連動なら案件リスト、見積リストを選んでいれば見積リスト）・作成者・見えている理由**（作成者の閲覧特例だけで見えている／ACLでも見える）を入れ、ユーザーごとの件数と金額の合計も出す（異動した人が、前の部署の帳票を見続けていないかを、管理者が確認できる）。(2)**利用者向けの説明**：異動・権限の変更の後も、**自分が作った帳票は、前の部署のものでも、金額を含めて見え続ける**（編集はできない。後任が「複製」して作り直す）。この点を、帳票の詳細画面の帯と、利用者向けの説明に書く。
- **閲覧の判定への追加**：上の表の「閲覧」は、帳票の閲覧権限（機能レベル）**AND**（連動なら案件の閲覧、見積リストを選んでいれば見積リストの閲覧、**または作成者本人**）となる。`visible_quotations_for()`・`visible_invoices_for()`は、作成者本人の帳票を、OR条件の3つ目として加える（`.distinct()`は付ける）。
- **帳票管理者グループの全件バイパスはやめる**：データの閲覧・編集は、**ACLで統一**する（連動の帳票は案件のACL、見積リストを選んだ帳票は見積リストのACL）。機能の権限（ロール）は別に判定し、両方を満たしたときだけ操作できる（AND、第3章）。見積書DB仕様書§13.1（帳票管理者グループの所属者は、案件の判定を省略して全帳票を閲覧・編集できる）の、この**データの判定の省略を廃止**する。**スーパーユーザーのバイパスは、v1.6の既存のまま変えない**。経理には特別な扱いをしない。全帳票を見る必要があれば、ACLの閲覧者に入れる（第4.12.5節）。**見積書DB仕様書の改訂が必要**（「履歴と経緯」の第15章）。
- **案件を見られるが、帳票を見られない人**（案件に連動していない帳票がある場合）：案件詳細の帳票の一覧・集計（見積書DB仕様書§11.3・§11.4）は、**その人が閲覧できる帳票だけ**で作り、見られない帳票の金額は集計に含めない。「閲覧できない帳票がN件あります（集計に含まれていません）」と件数だけ注記する（現案、「履歴と経緯」の第15章）。
- **帳票を見られるが、案件を見られない人**（見積リストを選んだ帳票の閲覧者など）：案件名は表示するが案件詳細へのリンクは外す。関連活動は、活動の閲覧判定を通ったものだけ出す（見積書DB仕様書§13.1「案件を見られない帳票管理者の画面」の扱いを、この人全般に広げる）。
- **状態は見ない**：見積書DB仕様書§13.1のとおり、ACLの判定は状態（下書き・確定等）を見ない。状態の確認とアーカイブ済みの拒否は、従来どおりサービス層で行う。
- **`visible_*_for()`の作り方**：連動側・見積リスト側の2条件のORになるため、末尾に`.distinct()`を付ける（第8.1節と同じ理由）。リストの絞り込みは、案件側は案件の`visible_for()`、見積リスト側は`accessible_quotation_list_ids()`を使い、View側で個別のクエリを書かない（手書きの禁止、第8.1節）。
- **適用しないもの**：お客様向けの公開ページ（`/q/<token>/`）とWeb発注は、ログイン不要のトークン方式でありACLの対象外。
- **ユーザー別の「非表示」**（第4.11節）は、帳票の一覧では実効のリストの非表示で判断する（権限判定には使わない）。
- **機能レベル権限とのAND**は、第3章のとおり変わらない（閲覧者でも、帳票の閲覧権限がなければ見られない）。

**v1.23での補足（判定関数の外にある判定）**：「呼び出し側は直さない」は、**判定関数の中**だけの話である。**判定関数の外にある帳票管理者の判定（案件詳細・添付・見積サービスなど）は、別に直す必要がある**。見積書DB仕様書側の改訂箇所として「履歴と経緯」の第15章に挙げた。

**Web受注の通知**：案件のない見積の通知先は、**見積のowner**（引継ぎ後は新しいowner）。

## 8.6 ACLと担当者・作成者のずれの通知（実装は仮）

**目的**：ACLと、案件のowner・帳票の作成者が食い違っているとき、判定の結果は変えずに、**見える形で知らせる**。自動では直さない。

| ずれ | 表示する場所 | 文言の例（仮） |
|---|---|---|
| **【owner基準】** 案件のownerが、案件の案件リストで編集者以上でない（ownerは案件を見られるが、編集できない。第6.2節の`can_edit_deal()`） | 案件の詳細画面の帯 | 「担当者（owner）が、この案件のアクセスリストの編集権限を持っていません。ownerは案件を見られますが、編集はできません」 |
| **【owner基準】** 帳票のowner（担当者）が、その帳票の実効のアクセスリストで、編集者以上でない（見積リストの編集範囲`creator_only`でownerが判定されるため、編集できない） | 帳票の詳細画面の帯 | 「担当者（owner）が、この帳票のアクセス権（見積リスト：名前）の編集権限を持っていません」 |
| **【created_by基準】** 帳票の作成者`created_by`が、その帳票の実効のアクセスリストで閲覧権限を持たない（作成者の閲覧特例だけで見えている。第8.5節） | 帳票の詳細画面の帯 | 「作成者の閲覧特例で見えています。この帳票のアクセス権の権限はありません」 |
| **【案件のowner基準】** 見積リストを選んだ案件ありの帳票で、案件のownerがその帳票を見られない | 帳票の詳細画面の帯 | 「案件の担当者（owner）が、この帳票を見られません」 |
| 見積リストを選んだ案件ありの帳票（案件と別のアクセス権） | 帳票の詳細画面の帯、一覧の印 | 「案件と別のアクセス権です（見積リスト：名前）。案件に連動へ戻す」 |
| **【owner基準】** 活動のowner（担当者）が、その活動の実効のアクセスリストで、編集者以上でない | 活動の詳細画面の帯 | 「担当者（owner）が、この活動のアクセス権（案件／キャンペーン／活動リスト：名前）の編集権限を持っていません」 |
| **【created_by・実施者・同席者基準】** 活動の作成者`created_by`・実施者・同席者が、その活動の実効のアクセスリストで閲覧権限を持たない（閲覧特例だけで見えている。第8.2節。v1.13） | 活動の詳細画面の帯 | 「閲覧特例で見えています（活動の内容と添付だけ）。この活動のアクセス権の権限はありません」 |
| **【owner基準】** キャンペーンのowner（担当者）が、そのキャンペーンリストで編集者以上でない（v1.13、v1.16でowner基準に明記） | キャンペーンの詳細画面の帯 | 「担当者（owner）が、このキャンペーンのアクセス権（キャンペーンリスト：名前）の編集権限を持っていません」 |
| 活動リストを選んだ活動（案件・キャンペーンと別のアクセス権） | 活動の詳細画面の帯、一覧の印 | 「案件（キャンペーン）と別のアクセス権です（活動リスト：名前）。連動に戻す」 |

- 計算は**詳細画面を開いたときだけ**行う（一覧では計算せず、「案件と別のアクセス権」の印だけ出す）。判定（`can_view_*`・`can_edit_*`）には使わない。
- 帯は「注意」の見た目にし、色だけでなく文字で伝える（HIG）。文言・配置・色は実装時にHIG v1.6.3に沿って確定する。
- 将来対応：管理者向けに、ずれている案件・帳票の一覧（ずれレポート）を出す。

## 8.7 キャンペーン（Campaign）

キャンペーンは、`Campaign.キャンペーンリスト`で判定する（第4.13.1節）。`Campaign.has_view_permission`は、`mailings.view_all_campaigns`の条件（v1.12で廃止）を外し、**機能権限`view_campaign`とキャンペーンリストの閲覧権限のAND**にする。一覧・配信レポートの一覧は`visible_campaigns_for(user)`で絞る。配信の実行は、キャンペーンの編集判定と`send_campaign`のAND。メール配信仕様書側の画面（キャンペーン作成のフォームにキャンペーンリストの選択を足す）は、「履歴と経緯」の第15章の改訂箇所とする。

**配信の宛先**：送信する宛先は、**キャンペーンの担当者（owner）が見られるパーソンだけ**（今すぐの配信も予約配信も同じ。第8.8節）。
**画面に出す宛先の氏名とメールアドレス**：キャンペーン詳細の宛先の一部表示、配信レポートの一覧（クリック・バウンス・配信停止）、レポートのCSVは、**件数は全体を出し、個人の行は、開いた人が見られるパーソンだけ**にする。テスト送信とプレビューの差し込みに使うパーソンも、操作している人が見られる人から選ぶ。配信リストの画面も同じ（第8.8節）。


## 8.8 配信リスト（宛先名簿）と、案件の相手方の氏名

- **配信リストに追加できるのは、自分が見られるPersonだけ**。**送るときの宛先の抽出は、キャンペーンの担当者（owner）が見られるパーソンだけ**を対象にする（今すぐの配信も予約配信も同じ。予約配信は自動で送るため、操作している人がいない）。**宛先は、送信を始めるときに、その時点の担当者で確定する**（送信開始後に担当者を替えても、宛先は作り直さない）。
- **予約するとき**：**送れる相手が0件なら、エラーにして予約させない**（担当者が無効な場合も同じ）。
- **予約の後に送れなくなったとき**：送信を始める時点で、**宛先が0件、または担当者が無効**なら、**送らずに下書きへ戻す**。理由は、項目を足さず**ActionLogに記録**し、キャンペーンの画面にその内容を出す。次に予約したら出さない。通知は足さない。下書きに戻したものは、予約し直すまで送らない。今のコードは、0件だと「配信中」のまま止まる（`main`の7b5aa47で確認）。
- **見られない宛先には、送らない**。**送信前の確認画面には「担当者が見られない宛先が○件」**と表示する。配信リストの画面（キャンペーンがない画面）は、**一覧に、開いた人が見られる人だけを出し**、見ている本人を基準に「あなたが見られない宛先が○件あります」と表示する。**追加した人の表示、送信時の選択肢、通知は入れない**（過剰になるため）。
- **案件の相手方など、権限外のPersonの氏名**は、**氏名だけを出し、リンクは外す**。
- **配信リスト自体は、ACLの対象外**。今まで通り、**機能権限（パーミッション）だけ**で、だれが見られ、直せるかを決める（全社で共有する）。

## 8.9 一覧を出す画面の棚卸し

**決定**：**案件・パーソン・活動・帳票などの一覧を出す画面は、すべてACLで絞る**。**会社そのものは、全員が見られる**（会社の基本情報は、絞らない）。**現状**：`CompanyDetailView`は、ログインだけで開け、その会社の**コンタクト・案件（アーカイブ以外）・活動を、権限の絞り込みなしに全件出している**（`main`で確認）。

| 画面（候補） | 絞り方 |
|---|---|
| 会社詳細 | 会社の基本情報は全員。**コンタクト・案件・活動は、ACLで見えるものだけ**（`visible_*_for()`） |
| 会社一覧・検索 | 会社は全員。件数などに、見えない案件・コンタクトを含めない |
| 案件・パーソン・活動・帳票の一覧と検索 | `visible_*_for()`（第8章） |
| タグ・カテゴリーの画面 | タグの名前は全員。タグが付いたレコードの一覧は、ACLで絞る |
| 配信（キャンペーン・配信リスト） | 第8.7節・第8.8節。宛先の氏名・メールアドレスは、開いた人が見られる人だけ。件数は全体 |
| 重複候補のレビュー | 第10.2節 |
| 選択・検索の部品（autocomplete、宛先の検索など） | `visible_*_for()` |
| ホーム・ダッシュボード・集計 | 見えるものだけで集計する |
| CSV・Django Admin | 第4.17節・第4.18節 |

上の表は**候補**で、**実装時に、全画面とビューを洗い出して**、抜けがないかを確認する（第14章）。
**非表示との関係**：本人が「非表示」にしたリストのレコードは、**5種類の一覧と検索、会社詳細の中の一覧、ホームの集計**から外す（自分が担当のものも）。**CSVの書き出し、選択欄、詳細画面では外さない**（第4.11.4節）。

---

# 第9章 デフォルトリストと導入時の移行

## 9.1 デフォルトPersonList／デフォルトDealListの新設

**初期設定の処理（下記「立ち上げの手順」）で、以下を作成する**。処理は1つで、**まっさらな環境ではコマンドから、既存のデータがあるDBへ導入するときは、データマイグレーション（第9.2節）から同じ処理を呼ぶ**（**移すデータがあるのにスーパーユーザーがいないときは、作り方を案内してエラーで止まる**。データのないDBでは、何もせず正常に終わる。管理者が0人のACLは作らない）。

- 「デフォルトAccessList」を1件作成し、ACLEntryを**3行**設定する（第4.2.1節の「管理者のいないACLは作れない」と、第4.4節の循環を避ける）。**1行目：`createsuperuser`の個人：管理者**。**2行目：管理者用のUserGroup：管理者**（このUserGroupの`access_list`は、専用の「管理者用グループのACL」）。**3行目：全ユーザー：編集者**（全社公開）
- 「デフォルトPersonList」「デフォルトDealList」を1件ずつ作成し、それぞれの`アクセスリスト`FKに上記デフォルトAccessListを設定する。**編集範囲：デフォルト案件リスト＝`creator_and_participants`（作成者と参加者。今の動きとほぼ同じ）、デフォルトパーソンリスト＝`all_editors`（編集者全員）**とする。**編集者は、全社員のまま**

**「全ユーザー」の行（第4.2節）により、部署のない人も含む全社員がカバーされる**（部署の階層に依存しない）。

**立ち上げの手順**：まっさらにFG2を立ち上げるときは、次の順で行う。

1. `createsuperuser`で、最初のユーザーを作る。
2. **初期設定のコマンド**（名称は実装時に決める）を実行する。コマンドは、(a)「管理者用グループのACL」を作り、`createsuperuser`の個人を管理者に入れる、(b)管理者用のUserGroupを作り（`access_list`＝(a)）、その個人をメンバーにする、(c)既定のACLを作る（1行目：個人＝管理者、2行目：管理者用のUserGroup＝管理者、3行目：全ユーザー＝編集者）、(d)デフォルトのリスト5種（案件・パーソン・見積・キャンペーン・活動）を作り、「デフォルト」フラグを付ける（第4.10節。無効化・削除は拒否）。最初の管理者は個人で入れる（第4.4節の循環の避け方）。**何度実行しても同じ結果になる**（冪等）。部署がまだなくても実行できる。
3. LDAPを使う環境では、**ouの読み込み**を実行して部署を作る（第6.6節）。

編集範囲の初期値は、案件＝作成者と参加者、パーソン＝編集者全員、見積＝作成者のみ、キャンペーン＝作成者のみ、活動＝作成者と参加者（第4.13節）。デフォルトのリストは、すべて全社公開（既定のACLを共有）。

**導入直後の公開範囲**：**全アプリ（案件・パーソン・見積・キャンペーン・活動）を、導入直後は全社公開**とする。**案件も、部署分けはしない**。「全社」は、**ACLの「全ユーザー」の行で表す**（v1.24：v1.23の「最上位部署を指定する」を取り下げた。第4.2節・第7.4節）。管理者が、段階的に絞る。

**公開範囲を絞るときの手順**：5種類のデフォルトのリストは、**同じ既定ACLを共有**している。案件だけを絞るつもりで既定ACLを直すと、5種類すべてが絞られる。**絞るときは、別のACLを作って、そのリストのアクセスリストを付け替える**。

**ユーザー作成時の「本人用ACL・リスト」の自動生成は採用しない**：ユーザーを作るたびに、その人専用のACLとリストを自動で作る方式は採らない。ユーザー数だけ本人用リストが並び、一覧が埋まるうえ、共有の役に立たないため。上記の既定ACL（全ユーザー＝編集者）で足りる。特定の個人だけに絞ったリストが必要なときは、管理者が個人を対象にしたACLEntryで、必要な分だけ作る。あわせて、旧FGの「全社公開」の種別も採用せず、第5.4節の表現で足りる。

**デフォルト見積リスト**：第9.1節の初期設定の処理で「デフォルト見積リスト」も作り、アクセスリストにはデフォルトAccessListを共有して設定する（**編集範囲は`creator_only`**。v1.24で、`all_editors`から変更）。新規作成時に自動で割り当てるものではなく、第9.2節の既存データの移行先と、選択肢の1つとして使う。

権限レベルは`編集者`とする。実際に編集できるかは機能レベル権限（`contacts.change_contact`等）との**AND判定**で最終的に決まるため、データレベル権限を`編集者`にしておいても、機能レベル権限を持たないユーザーが新たに編集できるようになるわけではない。ただし、これは導入前の「制限なし」を**そのまま再現するものではない**（全件バイパス権限の廃止、活動・キャンペーン・帳票のACL化、無効リストなど、本書のルールが加わるため）。**v1.20の決定：導入直後は全社公開で始め、管理者が段階的に絞る**。導入前後で何がどう変わったかは、第9.2.1節の**導入前後の件数差分**（ユーザーごとの見える件数の比較）で確認できる。

**v1.2での役割変更**：v1.1までは「新規レコード作成時、未指定ならこのデフォルトリストを自動的に採用する」という自動補完先としての役割を持っていたが、v1.2で新規作成時は必ずユーザーが選択する方式に変更したため（第4.5節・第4.6節）、デフォルトPersonList／デフォルトDealListの役割は「①第9.2節で述べる既存データの一括移行先」「②`editable_*_list_ids()`の選択肢の1つとして通常は全社員に提示される候補」の2つに変わる。自動的に何かへ割り当てられる特別な存在ではなくなった。

**部署未所属ユーザーの扱い**：部署に割り当てられていないユーザーは、部署の行（階層継承を含む）の対象にならない。ただし、**「全ユーザー」の行があるACL（デフォルトのリストを含む）では、その権限を持つ**。「全ユーザー」の行がないACLだけを使うように絞ったあとは、部署・UserGroup・個人の行のどれにも当たらない人は見られない（ホワイトリスト方式の帰結で、バグではない）。「新入社員が何も見えない」という問い合わせに備えて、運用担当者向けのヘルプにこの挙動を書くこと。

**編集可能なリストが0件のユーザーの扱い（v1.2で新設・重要）**：第5.3節の例外処理（配下部署の一部除外）を使うと、特定のユーザーだけがデフォルトPersonList／デフォルトDealListへの編集者権限を含む、あらゆるリストへの編集権限を失うケースが起こり得る。この場合、当該ユーザーは新規Person／Deal作成画面を開いても選択肢が0件になり、**新規作成自体ができない**。

この挙動は**意図した仕様として許容する**。特別な救済ロジック（デフォルトリストだけは強制的に選択肢に残す等）は設けない。編集可能なリストを1件も持たないユーザーが存在することは正常な状態であり、そのようなユーザーが新規レコードを作成しようとした場合は、「選択可能なリストがありません」等のエラーメッセージで案内し、必要であれば管理者に個別のリストへの編集権限付与を依頼する運用とする。

**空のDB・CIでの実行**：新規の開発環境、Dockerの立ち上げ、CIなど、データもユーザーもないDBでは、マイグレーションはACLもリストも作らず、正常に終わる。**部署（`Department`）の有無には依存しない**（全社公開は「全ユーザー」の行で表すため、v0.9の「ルート部署がない場合の防御」は不要になった）。

## 9.2 既存レコードの一括登録

導入時のデータマイグレーションで、既存の全Person・全Dealを、それぞれデフォルトPersonList・デフォルトDealListに一括登録する（デフォルトのリストがまだなければ、第9.1節の初期設定の処理を先に呼んで作る）。これにより導入初日に業務が止まることを防ぐ。第4.5節・第4.6節の通り`案件リスト`／`パーソンリスト`はNOT NULLであるため、このマイグレーションはスキーマ変更と同一トランザクション内、またはスキーマ変更直後に必ず実行すること。

**マイグレーション手順の注記（v0.4で追加）**：既存レコードが存在するDeal・Personに対して、いきなりNOT NULLのFKを追加すると、通常の`makemigrations`は既定値の入力を求める対話型プロンプトで停止し、CI・自動デプロイが失敗する。コード君は以下の3段階でマイグレーションを組むこと。

1. `null=True`でカラムを追加するマイグレーション
2. データマイグレーションで、既存の全レコードにデフォルトPersonList／デフォルトDealListを設定する
3. `null=False`に変更するマイグレーション

**v1.2での確認**：上記手順はモデル定義自体の`null`制約（DB制約）の話であり、v1.2で変更した`blank`（フォームバリデーション）とは独立している。この3段階手順自体に変更はない。

**既存の`view_all_*`・`edit_all_*`の保持者の移行**：導入時に、`deals.view_all_deals`・`deals.edit_all_deals`（案件管理機能仕様書v1.16で定義・配布済み）などの保持者がいる場合は、保持者を、全社のDealList（デフォルトDealListなど）のACLの**閲覧者**・**編集者**として入れる（全社閲覧・全社編集のUserGroupを作って入れるとよい。第5.4節）。入れ忘れると、導入前に全件を見られた人が、導入後に見られなくなる。導入前に、保持者の一覧を取り、移行漏れがないか確認する。

**見積書・請求書の既存データ**：本番に既存の帳票がある場合は、次の手順で移行する（`permissions`が先、`quotations`のマイグレーションが後）。

1. 見積リスト（`null=True`）の列を追加する
2. データマイグレーションで、**案件がない既存の帳票すべて**（状態、取消・失注、アーカイブ済みを問わない）に、デフォルト見積リスト（第9.1節）を設定する。**案件がある帳票は、何もしない**（案件に連動するため、見積リストは空のまま。v1.8の既定どおり）
3. 「案件が空なら見積リストが空でない」の`CheckConstraint`（第4.12.3節）を追加する

アーカイブ済みの帳票も、上記の一括設定に含める。データマイグレーションはモデルの直接代入であり、サービス層のアーカイブ済み拒否（見積書DB仕様書§16.4）の対象外である。見積機能は`main`にマージ済みのため、帳票の既存データがあるDBでは、この移行が必要である。

### 9.2.1 キャンペーン・活動の既存データ

導入時のデータマイグレーションで、次を行う（`permissions`が先、`mailings`・`activities`のマイグレーションは後。第9.2節の「列の追加→一括登録→NOT NULL化」の手順と同じ）。

1. **デフォルトのキャンペーンリスト**を使い（第9.1節。全社公開の既定ACLを共有）、**既存の全キャンペーン**（アーカイブ済み・終了済みも含める）を登録する。管理者がキャンペーンごとに決める必要はない。
2. **デフォルトの活動リスト**（第9.1節。全社公開）を使う。**案件に紐づく既存の活動**は、活動リストを空にして**案件のACLに連動**させる。**キャンペーンに紐づく既存の活動**も、空にして**キャンペーンのACLに連動**させる。**どちらにも紐づかない既存の活動**（社内活動）だけ、デフォルトの活動リストへ入れる（アーカイブ済みも含める）。`view_all_activities`・`edit_all_activities`の保持者だった人は、全社公開（「全ユーザー」の行）で足りる。あとでリストを絞るときに、個別の行を加える。
3. **導入前後の「見える件数の差分」を、移行前に一覧で確認できるようにする（v1.14、必須の手順）**：ユーザーごとに、現行の見えている案件・パーソン・帳票・活動・キャンペーンの件数と、**ACLを設定した後に見える件数（移行前の試算）**を比べて、**人ごとの差分を一覧にする**（本番に反映する前に、試算だけを出す確認用の管理コマンドを用意する）。差分が大きい人（見えなくなる件数が多い人）は、ACLの設定漏れとして、管理者が確認する。差分が説明できるまで、本番に切り替えない。**この集計には、ownerの移行前の確認（作成者が退職済み・不明のレコード、実施者も作成者も欠けている旧活動。第9.2.2節）も入れる**。
4. **導入手順の確認項目**：**絞り込みが終わるまで、一般の利用者には公開しない**。具体的には、(a)全社公開で始めたあと、機密にすべきリスト（役員限定など）を、管理者が先にACLで絞る、(b)絞ったあとの件数を、上の差分の一覧で、人ごとに確認する、(c)承認待ちになる人が出ないように、ロールのない有効なユーザーがいないかを確認する、(d)(a)〜(c)が終わるまで、本番は管理者だけで運用し、一般の利用者へ公開しない（公開日の確認項目に入れる）。

**v1.23での補足（見える件数の差分）**：導入前後の**差分の集計**には、「見えなくなる件数」に加えて、**「新しく見える件数」も必須**で出す（全社公開から絞るとき、逆に絞りを広げたときの両方を確認するため）。

### 9.2.2 ownerの初期値と、移行時の付け替え

帳票（見積書・請求書）・キャンペーン・活動に、判定用の`owner`列を追加する（第4.12.3節・第4.13節、別表G）。`Quotation`と`Invoice`は、**それぞれ別のモデルなので、それぞれに列を追加するマイグレーションが要る**。第9.2節・第9.2.1節と同じく、「`null=True`で列を追加→データ移行→`null=False`」の3段階で行う。

1. **ownerの初期値**：帳票・キャンペーンは**作成者**（`created_by`）。活動は「**作成者、なければ実施者、なければ案件のowner**」。3段目まで空の活動は、ownerを決められないため、**移行前の一覧に出し、管理者が手で決める**（旧データ前提ではなく、旧仕様の自動作成データ、ユーザーの削除、管理画面での作成で欠けうるため。調査した開発DBは、活動25件中、作成者が空なのは1件）。
2. **移行前に一覧で出すレコード（v1.17で、案件を追加）**：(a)**作成者が退職済み・不明の帳票・キャンペーン・活動**、(b)**3段目まで空の活動**、(c)**現ownerが退職済み（または無効）の案件**（案件は現行のownerを使うが、退職済みのownerのままのものも、付け替えの対象に含める）。**(d)担当者が空の案件**（ownerが空のまま残っているもの）。**(e)アップロード者が退職済み・不明の元画像**（リストを持たないため、決められるのはスーパーユーザーだけ）。
3. **付け替えは、レコードごとに選べる画面で行う**：上の一覧から、**付け替えるレコードを複数選び、移行先を1人選ぶ**（案件・帳票・キャンペーン・活動を、まとめて選べる）。選んだレコードのうち、**移行先が、そのレコードの実効のリストで編集者以上でないもの**は、**警告して、対象から外す**（外した件数と理由を画面に出す）。実行は、確認画面を経て、**1つのtransaction**で行い、ActionLogは**1件に集約**する（件数と対象種別。第4.9節）。この画面は、退職以外のownerの手動変更（第4.14.1節）と**共通**とする。
4. **作業できる人**：**管理者**（そのレコードの実効のリストの管理者）、**スーパーユーザー**、**owner本人**。**退職済みownerのレコードは、管理者かスーパーユーザーだけ**が行う。
5. **前提とガード**：移行先は**編集者以上**で、**ACLは先に作ってある前提**とする（ACLの設定→ownerの付け替え、の順）。付け替え先のリストに**編集者が1人もいない**ときは、**先に進めない**（画面に「先にACLに編集者を追加してください」と出し、実行ボタンを出さない）。
6. **基本原則：「退職済みの人がownerのレコードを作らない」**。そのために、(a)ownerの選択肢と初期値に、退職済み（無効）のユーザーを出さない、(b)退職時は、引継者の指定を必須とする（第4.14節）、(c)引継者なしの退職（画面を通らない無効化）は、夜間に検出して通知する（第6.3節）。
7. 上の一覧（a〜e）は、第9.2.1節の「見える件数の差分」の集計に入れる。

## 9.3 運用方針

PersonList／DealListの粒度は**粗く**保ち、個別リストへの分割は本当に機密性の高い一部の対象に限定する（例外は少数に留める）。理由は第10.2節（重複候補レビューの詰まり）参照。部署ごとに細かくリストを作りすぎると、リストをまたぐ重複候補が頻発し、レビューできる人が限られて滞留しやすくなる。（v1.7注記：部署ごとにリストを持つ運用を採るかは会社ごとの運用次第であり、第5.4節のひな形はその場合にも使える。副作用は第5.4節を参照。）

---

# 第10章 Person統合（マージ）時の考慮事項

## 10.1 PersonListが異なるPerson同士のマージ

重複検出によるマージは、PersonList=X（例：営業部限定）のPersonと、PersonList=Y（例：役員限定）のPersonの間でも起こり得る。

**決定（たんたん）**：**Personのマージでは、生存側も被統合側も、`person_list`を変えない**。マージで、PersonListを選ぶ操作も、書き換える処理も、持たない。

- 重複候補レビュー画面で、両Personの`PersonList`が異なる場合に警告を表示する（**残す**）。
- 両Personの`PersonList`の**編集範囲設定**（第4.6節）が異なる場合も、同様に警告を表示する（**残す**）。
- **削除したもの**：統合後のPersonListを選ぶ操作、`PersonMergeLog.person_list_before_merge`（別表Gの行も削除）、取り消し（Undo）時のPersonList復元、NULLフォールバック。
- **公開範囲への影響**：Contactは、マージで、被統合側から生存側へFKが付け替わる（`FreeGroup2本編仕様書_v1_6_3` §9.4.2）。そのため、**付け替えられたContactは、生存側のPersonListのACLで見える**ようになる（被統合側のPersonListでは見えなくなる）。この変化は、上の警告で、レビューする人が気づく。

**適用範囲の明確化**：本節が扱うのは、PersonList経由の閲覧範囲・編集範囲の変化への警告だけである。第8.3.4節のContact.created_by特例はPersonList判定をバイパスする別経路であり、本節の対象外である。

**リストが異なるときの確認画面**：両PersonのPersonListが**異なる**ときは、マージの**実行の前**に、**「見えるようになる人・見えなくなる人」の確認画面**を挟む。**帳票の選び直しの確認画面（第4.12.4節）と同じ仕組み**（一覧の列：氏名・所属・権限レベル。人数が多いときはページ分割）を使う。

- **計算**：マージで被統合側から生存側へ付け替えられるContact（と、その名刺の切り抜き画像。**元画像は、アップロード者・owner・スーパーユーザーだけが見るため、この計算に入れない**。第8.3.3節）について、(a)**新たに見られるようになる人**＝生存側のPersonListで閲覧者以上で、被統合側のPersonListでは閲覧できなかった人。(b)**見られなくなる人**＝被統合側のPersonListで閲覧できたが、生存側のPersonListでは閲覧できない人。編集の権限が変わる人（編集者から閲覧者になるなど）は、備考で示す。
- **実行者は一覧に含めない**：実行者は、第10.3節の`can_merge_person`により、両方のPersonListで編集者以上であり、両側のContactを見られる。確認画面は、「**実行者以外の人に起きる変化**」を知らせるためのものである。
- **同じPersonListのとき**は、公開範囲が変わらないので、確認画面は出さない。
- 実行者は、内容を確認して「実行」を押す（HIG。最終実行だけ赤）。**確認を経ずに実行できない**（Service層でも、**確認済みの印**を必須にする。印の扱いは下の「確認済みの印」、第10.3節）。
- **レビュー画面の既存の警告**（リスト・編集範囲が異なる）は**残す**。レビューの段階で気づくための警告であり、確認画面は、実行の直前の最終確認である。
- **確認済みの印は、実行時に差分を計算し直す**：確認画面を出した時点の差分（見えるようになる人・見えなくなる人の組）から、**確認済みの印**（有効時間つき）を作り、画面に持たせる。**実行時**に、Service層が、(1)印があること、(2)**実行時点で差分を計算し直し**、印の内容と同じであること、(3)両Personと、そのPersonListが、印を作った時点と同じであること、を確かめる。**違えば、実行せず、最新の差分で確認画面に戻す**（確認と実行の間に、ACLの変更・異動・別のマージが起きたときの事故を防ぐ）。**確認済みの印が必要なのは、リストが異なるときだけ**。**同じリストなら、印も確認画面も要らない**。帳票の選び直し（第4.12.4節）も、同じ作りである。
- **マージの取り消し（Undo）も、実行前に、逆向きの確認画面を出す**：取り消しで、Contactなどは、被統合側のPersonへ戻る（`previous_person`。上の表）。そのため、**取り消しで新たに見られるようになる人・見られなくなる人**（生存側から被統合側へ戻る向きの差分）を、同じ作りで一覧し、確認済みの印を、**実行時に差分を計算し直して**検証する。両Personのリストが同じなら、確認画面は出さない。実行者は、一覧に含めない。取り消しの権限は、`can_merge_person`（第10.3節）と同じ考え方で、両方のリストで編集者以上の人に限る（現案）。

**マージ取り消し（Undo）は、案件管理機能仕様書v1.16の`previous_person`方式に従う**：Personのマージ取り消しは、既存の仕組み（`Execute_Merge_Undo`、`duplicates/services/merge_executor.py`。1段階前まで復元できる）に乗せ、次の「元のパーソン」で復元する。本書は、PersonListについて何も足さない。`previous_person`を持つモデルは、次のとおり（現物の仕様書で確認した）。

| モデル | 項目 | 出典 | 現物の状況（2026-12-20に確認） |
|---|---|---|---|
| DealPerson | `previous_person`（FK(Person, SET_NULL, null=True, `related_name="+"`)。マージで付け替えた行の元のパーソン） | 案件管理機能仕様書v1.16 §1.4（関連名）・§5.1・§8.1・§8.3 | `main`（d0f9034）の`deals/models.py`に**実装済み** |
| ActivityPerson | `previous_person`（同上） | 案件管理機能仕様書v1.16 §3.4・§8.3 | `main`の`activities/models.py`に**実装済み** |
| Contact（中心のコンタクト＝主コンタクトを含む、Personに紐づくすべてのContact） | `Contact.previous_person`（FK(Person, SET_NULL, null=True)。マージ復元用、1段階前を保持。マージのたびに上書きされる）。あわせて`previous_status`にマージ前のステータスを持つ | `FreeGroup2本編仕様書_v1_6_3` §4.4（Contact）・§9.3（マージ実行時の処理フロー）・§9.4（マージ前後のステータス遷移）。主コンタクトの同期は§9.3.2 | `main`の`contacts/models.py`に**実装済み** |
| 見積書・請求書 | 「元のパーソン」（コーディング名`previous_person`。パーソンへの参照、空可、削除時は空にする、`related_name="+"`）。相手先担当者を付け替えたときの元の値 | 見積書DB仕様書v0.6.32 §6（見積書）・§10（請求書）（節番号は、v0.6.32で確認） | **見積機能は`main`にマージ済み**（PR #40、2026-12-28）。`quotations/models/quotation.py`・`invoice.py`に**実装あり**（v1.24：**`main`（7b5aa47）の`quotations`に、`previous_person`があることを確認済み**） |

- **会社のマージ**（`execute_company_merge()`）には、**復元の機能がない**。Personのマージ取り消しだけが、復元の対象である。
- **`previous_person`は、人の付け替えの履歴であり、ACLの差分を復元するものではない**。取り消し（Undo）で戻るのは、Contact・DealPerson・ActivityPerson・帳票の相手先担当者が指す**人**だけである。PersonListやACLの設定は、マージで変えていないので、復元の対象でもない。Contactの見え方は、付け替え先のPersonListのACLに従って、自動で変わる。`AccessListUserRole`の再計算も要らない（第6.1節）。

**v1.24での補足（Personのマージ）**：①**確認画面の「見えなくなる人」の差分には、`Contact.created_by`の特例で見え続ける人を除く**と、注記する（帳票と同じ。第4.12.4節）。②**被統合側のPersonにContactが0件のときは、確認画面を出さずに進める**。③**退職者本人のPersonのマージ可否の判定（`can_merge_person`）は、今の「担当者（`managed_by`）の現職者が代行する」判定を残し、第10.3節の条件（両方のリストで編集者以上）と**両方を満たす（AND）**ことを条件にする**（第8.3.1節の「権限判定に使わない」の唯一の例外で、条件を足すだけ。ACLの判定は省かない）。

## 10.2 重複候補（DuplicateCandidate）レビュー可否の判定

`DuplicateCandidate`（PersonA vs PersonB）をレビューできるのは、**PersonAとPersonB両方のPersonListに閲覧権限を持つユーザーのみ**とする。第6.2節の`AccessListService.accessible_person_list_ids(user)`を経由し、特権バイパス（スーパーユーザーのみ）を反映する。

**v1.0での訂正**：`accessible_person_list_ids(user)`は遅延評価のQuerySetを返すため、これを`person_a`・`person_b`の2箇所でそのまま使い回しても、コンパイルされたSQL上は同じサブクエリが2回埋め込まれるだけで、実行結果は正しいが「1回の計算結果を使い回す」という性能上の最適化にはならない。本当に1回だけ評価して使い回したい場合は、`set(...)`等で先に具体化してから両条件に渡すこと。

```python
accessible_ids = set(AccessListService.accessible_person_list_ids(user))

candidates_in_group.filter(
    Q(person_a__person_list_id__in=accessible_ids) &
    Q(person_b__person_list_id__in=accessible_ids)
)
```

権限を持たない候補は、その人のレビュー画面には最初から表示されない（自動スキップ）。これにより、通常の営業担当は自分のPersonListの範囲内で完結する候補だけをレビューでき、PersonListをまたぐ候補は両方を見られる人（多くの場合デフォルトPersonListを見られる管理者等）に自然に絞り込まれる。

## 10.3 マージ実行時のデータレベル権限チェック（v0.6で新設）

第10.2節はレビュー**画面の表示可否**（閲覧権限）を定めたものであり、実際にマージを**実行**するService層（`can_merge_person` / `Execute_Merge_Only`）の認可チェックとは別に明記する必要がある。マージはPersonの一方を`status='merged'`にし、Contactを付け替える重大なデータ変更操作であり、View層とService層の二重防衛というFG2の既存原則（`_最終版_FreeGroup2_v1_5_0_認証_認可_LDAP_設計方針v1_5_3`）に従い、Service層でも単なる閲覧権限以上のチェックを行う。

`can_merge_person(user, person_a, person_b)`は、既存の機能レベル権限（`persons.merge_person`）のチェックに加えて、**ユーザーがperson_aとperson_bの両方のPersonListに対して「編集者」以上の権限を持つこと**を必須条件とする。閲覧権限（閲覧者）だけではマージを実行できない。**退職者本人のPersonは、これに加えて、担当者（`managed_by`）による代行の判定も満たすこと**（AND。第10.1節）。**v1.18で整合**：マージでは**どちらのPersonListも変えない**（第10.1節）ため、条件の意味は、「Contactを被統合側のリストから失う側」と「生存側のリストでContactを受け取る側」の**両方のデータを、実際に書き換える権限があること**である。リストを選ぶ・変える権限のチェックは、もう要らない。**確認画面との関係**：リストが異なるときの確認画面（第10.1節）は、実行者**以外**の人に起きる公開範囲の変化を知らせるものであり、実行者自身の権限チェック（上の条件）とは別である。Service層は、**権限チェック（両方のリストで編集者以上）と、確認画面の確認済みの印**の**両方**を、実行の条件にする。**確認済みの印は、実行時に差分を計算し直して検証し、確認時と違えば、確認画面に戻す**（v1.20。取り消し〔Undo〕も同じ）。

**v1.2での確認**：この`can_merge_person`の権限レベル判定（第3.3節）は、第4.6節の「編集範囲」設定とは独立している。編集範囲が`creator_only`のPersonListであっても、マージ実行という操作自体はPerson個々の`created_by`とは無関係な管理的操作であるため、`can_merge_person`の判定基準（権限レベルのみ）を変更する必要はない。

---

# 第11章 未確定事項（次フェーズ持ち越し）

本章には、**本文で決定・確定していない論点**だけを載せる。内容は、**現案のまま確定を待つもの、実装時に確定するもの、将来対応のメモ**である。**決定済みの論点と、他の仕様書の改訂箇所は、「履歴と経緯」の第15章**にある（本文中の「「履歴と経緯」の第15章」は、この意味）。

| 論点 | 内容 |
|---|---|
| 制限閲覧者（freeBusyReader。一覧でタイトルだけ見える） | **今回は入れない**。理由：旧FGでも判定ロジックに組み込まれておらず、権限レベルを増やすと、全画面の一覧・詳細・出力の判定が増える。将来入れるときは、**主な一覧6つ（案件・パーソン・見積書・請求書・キャンペーン・活動）だけ**を対象にする（第2.2節） |
| UI設計 | ACLEntryの順序入れ替え画面、PersonList/DealList管理画面等の具体的な画面設計。並び順ミスを防ぐ導線（第5.1節）もあわせて検討 |
| `Department.descendants()`の置き換え時期 | 第7.2節の基準に該当した時点で再検討 |
| CSVインポート仕様書側との突合（v1.20で更新） | 第8.3.6節と第4.18節（取り込みは、リストで編集者以上の人だけ・ownerを持つものは実行者がowner、Contactは実行者が`created_by`。書き出しは、ACLだけで見える全件）を、`FreeGroup2_インポートエクスポート機能_仕様書_v1_6`側の担当ラインと突合する必要がある。件数が多いときのバックグラウンド生成は、実装の指示書の段階で決める |
| OriginalImageモデルへのフィールド追加（v1.20で更新） | 第8.3.5節の「アップロード時指定パーソンリスト」と、第8.3.3節の**owner**は、いずれも本編仕様書側（`FreeGroup2本編仕様書_v1_6_3`）のモデル定義変更を伴うため、担当ラインとの調整が必要 |
| 見積リストの名称・範囲 | 「見積リスト」と呼び、請求書も同じリストを使う。請求書専用のリストを分けるかは、必要になれば検討 |
| 案件側の付け替えと、連動していない帳票 | 見積リストを選んだ帳票は案件の付け替えに追従しない。付け替え画面に「連動していない帳票N件」と件数を示す案（任意） |
| ずれの通知の実装 | 第8.6節の帯・印の文言・配置・色、ずれレポートの要否 |
| 案件アーカイブとの突き合わせ | 案件のアーカイブ（`is_archived`）は、**既に存在する機能**である。案件管理機能仕様書v1.16・見積書DB仕様書v0.6.32（1327行目）との**突き合わせが必要**：(1)アーカイブ・解除できる人（現行は「所有者か`edit_all_deals`」。`edit_all_deals`廃止後は、案件を編集できる人など）。(2)削除との使い分け（第8.1.1節。削除は誤登録用、アーカイブが通常）。(3)アーカイブ済み案件の活動・帳票・ownerの扱い。(4)案件の担当者の変更の既存の権限（第4.14.1節に合わせる） |
| ユーザー別表示設定の「表示名」 | 将来対応。入れるときは第4.11節のモデルに項目を足す |
| 個人別の「新規作成に使わない」 | 旧FGにあったが、v1.7では入れない（最小項目のため）。必要なら将来対応。リスト全体で退けるなら「無効」（第4.10節）で足りる |
| ひな形の種類・数（v1.25で更新） | (a)自部署は編集・全社は閲覧、(b)全社は編集、(c)本人のみ管理者＋自部署は閲覧、の3種（第5.4節）。追加の要否 |
| 展開結果に「決定元の行」を出すか | 将来対応。AccessListUserRoleに決定元を持たないため、出す場合は再評価ロジックの追加が必要 |
| 旧FGデータ移行の細部（v1.9で更新） | `created_by`の埋め方、旧Group等の対応先、旧部署の取り込み方（親なし・所属部署がNOT NULL）、role・対象種別の変換表、移行前の実データの集計（「履歴と経緯」の第13章） |
| LDAPのouの読み込みの細部 | コマンド・設定の名称、ログイン時の部署の引き方、ユーザーの固定IDと夜間の確認の探し方、既存のLDAP由来の部署の結び付け方（第6.6節の「実装の方針（案）」）。顧客のディレクトリのouの作りは、導入前に確認する |

---

# 第14章 テスト観点

実装後に、少なくとも次の観点でテストを書く（実装の詳細・テスト名は、コード君が決める）。「一覧と詳細の一致」「シグナルを通らない経路」は、見落としやすいので、特に重視する。

| 観点 | 確認すること | 参照 |
|---|---|---|
| 先勝ちと「未設定」 | 同じユーザーに複数の行が当たるとき、最初の行で決まる。「未設定」の行で、上位部署からの権限が打ち消される。同順位のタイブレーク（`order`、`created_at`、`id`）。部署の階層継承 | 第5.1節・第5.2節・第5.3節 |
| 異動・退職の即時剥奪 | 部署の異動、UserGroupのメンバー変更、ユーザーの無効化の直後に、`AccessListUserRole`が再計算され、権限が即時に外れる（`user_post_save`など）。全削除→全挿入が、`transaction.atomic()`の中で行われる | 第6.1節 |
| 最後の管理者の同時操作 | 2人が同時に、別々の管理者を外して、管理者が0人にならない（`select_for_update`、PostgreSQLの並行テスト）。空の部署・空のUserGroupを管理者として数えない。最後の管理者の削除・降格・退職・無効化が拒否される。管理者を先頭にまとめる検証 | 第4.2.1節 |
| 一覧と詳細の一致 | 案件・パーソン・帳票・キャンペーン・活動で、一覧（`visible_*_for()`）に出るものと、詳細（`can_view_*()`）で見られるものが、**同じ集合**になる。活動は、連動（案件・キャンペーン）、活動リスト、閲覧特例の4条件のOR。`.distinct()`で重複しない | 第6.2.1節・第8章 |
| 管理画面（Django Admin） | Django Adminからの保存・削除でも、管理者のいないACLが作れない。リストの付け替えの迂回ができない。確定済みの明細を管理画面で編集できない点（見積書DB側）の確認 | 第4.2.1節・第4.5節 |
| 帳票の連動の切り替え | 連動→見積リスト→連動の切り替え。案件の付け替え（連動中は追従、見積リストを選んだ帳票は変わらない）。「案件なしにする」。`CheckConstraint`（案件が空なら見積リストが空でない）。確認画面の「見られなくなる人」の一覧 | 第4.12.3節・第4.12.4節 |
| シグナルを通らない経路 | `bulk_create()`・`bulk_update()`・`QuerySet.update()`、LDAP同期による所属変更、画面を通らない無効化でも、夜間の再計算（`rebuild_all_access_lists`）で権限が正しくなる。管理者のいないACL、引継者なしで退職になったレコードを、夜間に検出して通知する | 第6.3節・第6.4節 |
| 閲覧特例 | 帳票の作成者（閲覧のみ）、活動の当事者（閲覧のみ、内容と添付だけ）、Contactの作成者（閲覧・編集）の特例が、範囲どおりに効く。特例だけで見える場合に、案件名・金額・案件へのリンクが出ない。社外参加者には効かない | 第8.2節・第8.3.4節・第8.5節 |
| ownerの付け替え | 手動変更の権限（現owner本人で、まだ実効の編集者以上／管理者／スーパーユーザー）、移譲先の条件。退職の引継ぎ（引継者必須、1 transaction、ActionLog 1件）。移行時の画面（条件を満たさないデータを警告して外す、編集者がいなければ進めない） | 第4.14節・第9.2.2節 |
| 案件の削除 | 関連データを一緒に消す／消さない（移し先の活動リスト）。削除権限のない活動があると止まる。帳票がある案件は、スーパーユーザーでも削除できない。`Activity.deal`・`campaign`を明示的に`None`にする順序 | 第8.1.1節 |
| Personのマージ | 生存側も被統合側も`person_list`が変わらない。リスト・編集範囲が異なるときの警告。**リストが異なるときは、実行前に「見えるようになる人・見えなくなる人」の確認画面が出る（実行者は一覧に含まれない）。同じリストなら出ない。確認済みの印がないと、Service層が実行しない**。取り消し（`previous_person`）で、Contact・DealPerson・ActivityPerson・帳票の相手先担当者が指す**人**だけが戻る。**ACLの設定（リストやエントリ）は、マージでも取り消しでも変わらない（`previous_person`は、ACLの差分を復元しない）**。`can_merge_person`が両方のリストで編集者以上を要求する | 第10.1節・第10.3節 |
| 無効リスト・表示設定 | 無効リストが新規作成の選択肢に出ない（スーパーユーザーにも）。中身は読める。非表示は権限判定に影響せず、一覧・検索・集計の後段だけで効く（CSVには効かない）。編集できるリストをすべて非表示にしようとしたときだけ警告が出る | 第4.10節・第4.11節 |
| 再計算の同時実行 | 同じACLの再計算（異動・UserGroupのメンバー変更・LDAP同期・夜間）を同時に走らせても、最終的な`AccessListUserRole`が、逐次実行と同じになる。複数ACLのロックが、IDの昇順で、デッドロックしない（PostgreSQLの並行テスト） | 第6.5節 |
| 部署の削除前の検査 | **ACLの行で使われている部署は、権限レベルを問わず削除できない**。部署の削除・統合・親の付け替えで、管理者が0人になるACLがあるとき、手動の操作が止まる（削除は件数だけ、統合・親の付け替え・無効化はACL名が出る）。LDAPのouの読み込みやログイン時の所属変更で0人になったACLは、直後の検査か夜間の検出で通知される | 第4.2.1節 |
| Personのマージの確認済みの印 | リストが異なるとき、印がなければ実行できない。**確認と実行の間に、ACL・異動・別のマージで差分が変わったら、実行せず確認画面に戻る**。同じリストなら、印も確認画面も出ない。**取り消し（Undo）も、逆向きの確認画面と、実行時の計算し直しがある**。帳票の選び直しも、同じ | 第10.1節・第4.12.4節 |
| 元画像の閲覧 | 見えるのは、アップロード者・owner・スーパーユーザーだけ（他の人は、PersonListで見えても、見えない）。owner変更後も、アップロード者は見える。退職時の引継ぎで、ownerが付け替わる。名刺の切り抜き画像は、Contactの見え方に従う。Contactなしの名刺は、アップロード者・ownerで判定する。マージ確認画面の計算に、元画像が入らない | 第8.3.3節 |
| ACLを変えられる人 | **ACLの管理者かつ`change_accesslist`の両方**が必要で、片方が欠けると変更できない。スーパーユーザーは変更できる。ACLの閲覧は別の権限 | 第4.2.1節 |
| UserGroupのACL | 編集・メンバー変更・削除は、**そのグループのACLの管理者**とスーパーユーザーだけ（機能権限は要らない）。ACLの閲覧者・編集者は、一覧を見るだけ。ACLで使われているグループは、詳細・編集・メンバー除外の確認の画面に、N件のACL名と権限レベルの警告が出る（管理者の行で使われていれば、メンバー追加の確認にも出る）。削除は拒否される（グループのACLの管理者・スーパーユーザーにだけ）。**自分が管理者から外れる操作は、実行前に警告が出る**。メンバーの変更がActionLogに残り、夜間に差分が通知される | 第4.4節 |
| リストの無効化・変更の権限 | 機能権限だけでは、無効化・有効化・変更ができない。**そのリストのACL管理者**（またはスーパーユーザー）であることも必要 | 第4.10節 |
| 参加者の追加 | 社内のログインユーザーだけ。閲覧者未満の人は、選択肢にも出ず、サービス層でも拒否される。ACL管理者は、同じ画面でACLへ閲覧者として追加でき、打ち消される場合は止まる。管理者でない人には、依頼の案内が出る。**DealUserの「編集可」がない参加者は、`creator_and_participants`でも、案件を編集できない** | 第4.16節・第6.2節 |
| Django Adminの絞り込み | **登録されているすべての`ModelAdmin`を列挙し、ACLの対象のモデルが、共通のMixinを使っている**ことを確かめる。一覧・編集・autocompleteで、見えないレコードが出ない。スーパーユーザーだけが全件を見る | 第4.17節 |
| 削除の権限 | 全モデルの表（第4.15節）のとおり、owner・ACL管理者・スーパーユーザーだけが削除できる。owner は今も編集者以上のときだけ。ownerを持たないモデル（Person・Contact）は、ACL管理者・スーパーユーザーだけ。アーカイブ・解除は、編集できる人（**活動は、ownerとACL管理者だけ**） | 第4.15節 |
| 一覧・検索・CSV | 一覧・検索は同じ集合になる。CSVの書き出しは「ACLのみ」（閲覧特例を除く）の集合で、ページ送りで隠れている分も含む全件。見えないレコードを含まない。取り込みは、リストで編集者以上の人だけ。取り込んだレコードのowner（Contactは`created_by`）が実行者になる | 第4.18節 |
| 空・削除禁止 | 空のACL・管理者0人のACLは保存できない。使用中のリスト・ACLは削除できない（無効化が出口）。空のリストは削除できる | 第4.19節 |
| ActionLogの網羅 | 第4.9節の表の操作が、すべて記録される（owner変更・メンバー変更・リストの変更・マージの実行と取り消し・削除・CSV・参加者の追加） | 第4.9節 |
| 導入前後の件数差分 | 全社公開で始めたときと、絞り込み後の、ユーザーごとの見える件数の差分が、一覧で確認できる | 第9.2.1節 |
| Contactの編集の判定 | **`edit_all_contacts`を持っていても、ACLで編集できないContactは編集できない**（権限自体が廃止）。`managed_by`が本人でなくても、パーソンリストの編集者以上（と編集範囲）なら編集できる。`managed_by`が本人でも、ACLで編集者未満なら編集できない。作成者の特例は残る（自分が作ったContact1件） | 第8.3.1節・第8.3.4節 |
| v1.23で追加する観点 | (1)**`creator_only`でも、そのリストのACL管理者は編集できる**（5リスト）。(2)**デフォルトのリストは、無効化・削除が拒否される**。(3)**リストに設定できるACLは、自分が管理者のものだけ**（作成・差し替え・UserGroupのACL）。(4)**再計算の失敗**：画面の操作は取り消され、LDAP同期は止まらず夜間に作り直され、どちらも管理者へ通知とログ。手動の再計算ボタンの権限（1件＝ACL管理者、全件＝スーパーユーザー）。(5)**ユーザーの削除**：参照があれば禁止、`is_staff`＋`delete_customuser`だけ、LDAPから消えたユーザーの再有効化。(6)**OCRのContactの`created_by`＝アップロード者**。(7)**部署異動で、対象ACLのsetが昇順に1回ずつ再計算される**。(8)**帳票のある案件は削除できず、アーカイブだけ**。(9)**配信リストで、見られないメンバーは人数だけ**。(10)**案件と活動：キャンペーンの両方を設定できない**（DB制約） | 第6.5節・第4.10節・第4.20節ほか |
| v1.24で追加する観点 | (1)**「全ユーザー」の行**：部署のない人も含み、退職者は含まない。管理者レベルは選べない。(2)**画像の保護**：未ログイン・権限のない人が、元画像・切り抜き・OCRのJSONのURLを直接開けない。(3)**会社詳細などの一覧画面**：会社は全員が見られ、コンタクト・案件・活動は、ACLで絞られる。(4)**活動のアーカイブ**：ownerとリストのACL管理者だけ。同席者は不可。(5)**CSVは「ACLのみ」の集合、一覧・検索は`visible_*_for()`の集合**。(6)**デフォルトのリストの初期値**（案件＝作成者と参加者、パーソン＝編集者全員、見積＝作成者のみ）。(7)**退職処理で、判定用のownerも引継者へ**付け替わる。(8)**部署の削除・無効化で再計算**される。(9)**被統合側にContactがなければ、マージの確認画面を出さない**。(10)**配信リストで、見られない宛先には送らず、件数だけ表示**。(11)ブランチ`feature/v1.8-accesslist`は使わず、最新の`main`から作り直す。 | 第4.2節・第8.3.7節・第8.9節ほか |
| v1.25で追加する観点 | (1)**UserGroup**：`add_usergroup`がなければ作れない。編集・メンバー変更・削除は、グループのACLの管理者とスーパーユーザーだけ（`change_usergroup`がなくてもできる。あっても、管理者でなければできない）。(2)**非表示**：5種類の一覧・検索、会社詳細の中の一覧、ホームの集計から外れる（自分が担当のものも）。連動する帳票・活動は連動先のリストに従う。CSV・選択欄・詳細は外れない。(3)**LDAPのouの読み込み**：親子がouの木のとおり。除外したouは部署にならない。2回実行しても同じ結果。移動・改名で同じ部署のまま。消えたouは残り、管理者へ通知。(4)**ログイン時の所属**：設定どおり（ouか属性）に決まる。決まらなければ空欄で、自動では切り替えない。同名の部署が複数あってもエラーにならない。(5)**手動の部署**：同じ名前・番号のouがあっても書き換えず、通知。(6)ローカルユーザーは、LDAPの処理の影響を受けない。 | 第4.4節・第4.11節・第6.6節 |
| v1.26で追加する観点 | (1)**閲覧の機能権限**：ロールのないユーザーには、案件・活動・パーソン・会社詳細の中の一覧・ホームに何も出ない。(2)**LDAPの夜間の確認**：所属が更新され、消えた人は無効化されず通知だけ。接続失敗では何も変わらない。(3)**UserGroup**：どの権限レベルで使われていても削除が拒否される（Adminの一括削除も）。メンバー除外で警告。(4)**配信**：担当者が見られない宛先には送らず、件数は担当者基準。(5)連動中の活動を、ACL管理者が編集できる。(6)退職者のPersonのマージは、担当者とACLの両方が要る。(7)リストの変更画面は、管理者でない人に403。(8)「全ユーザー」の行の重複・管理者レベルがDBと検証で拒否される | 第3章・第4.4節・第6.6節・第8.8節 |
| v1.27で追加する観点 | (1)ロールのない人は、承認待ち画面と許可した画面だけ（公開ページとログアウトは通る。ロールのないスーパーユーザーは止まらない）。(2)ACLで使われている部署・グループは削除できない。(3)無効化すると、保存の確定後に、LDAPのセッションも切れる。(4)宛先0件・担当者無効は下書きに戻り理由が出る。(5)配信の画面・レポート・CSVに、見られない人の行が出ない（件数は全体）。(6)ロールの3種で名刺・元画像が開ける | 第3章・第4.2.1節・第4.14節・第8.8節 |
| v1.28で追加する観点 | (1)送れる相手が0件の予約はエラーになる。予約後に下書きへ戻ったものは、cronが再び拾わず、理由がActionLogに残って画面に出る。次に予約すると消える。(2)部署が決まらないLDAPユーザーは所属が空欄。接続・検索の失敗では誰も変わらず、LDAPから消えた人は所属も変わらない。(3)部署・UserGroupの削除を断る画面は件数だけ。(4)承認待ち画面に「管理者に連絡してください」が出る | 第3章・第4.2.1節・第6.6節・第8.8節 |
| 型・性能 | 整数PK（CustomUser・Department）とUUID（UserGroup）を、文字列の`target_object_id`と比べるときのキャスト。一覧のN+1 | 第6.2節 |

---

# 巻末別表　モデル名・フィールド名対照表

## 別表A モデル名

| 日本語名 | コーディング名 |
|---|---|
| アクセスリスト | AccessList |
| アクセスリストエントリ | ACLEntry |
| アクセスリストユーザー権限 | AccessListUserRole |
| ユーザーグループ | UserGroup |
| 案件リスト | DealList |
| パーソンリスト | PersonList |
| 見積リスト（v1.7） | QuotationList（`quotations`アプリ。仮） |
| 見積リスト表示設定 | QuotationListPreference（仮） |
| キャンペーンリスト | CampaignList（`mailings`アプリ。仮） |
| キャンペーンリスト表示設定 | CampaignListPreference（仮） |
| 活動リスト | ActivityList（`activities`アプリ。仮） |
| 活動リスト表示設定 | ActivityListPreference（仮） |
| 案件リスト表示設定（v1.7。v1.8でUserPrefから改名） | DealListPreference（仮） |
| パーソンリスト表示設定（v1.7。v1.8でUserPrefから改名） | PersonListPreference（仮） |

## 別表B AccessListのフィールド

| 日本語名 | コーディング名 |
|---|---|
| 名前 | name |
| 説明 | description |
| 作成者 | created_by |
| 作成日時 | created_at |
| 更新日時 | updated_at |

## 別表C ACLEntryのフィールド

| 日本語名 | コーディング名 |
|---|---|
| アクセスリスト | access_list |
| 並び順 | order |
| 権限レベル | permission_level（生の設定値。未設定を含む。AccessListUserRoleの`role`とは意図的に別名、第4.3節参照） |
| 対象種別 | target_content_type |
| 対象ID | target_object_id（CharField(64)） |
| 全ユーザー | is_all_users（仮） |
| 対象 | target |

## 別表D AccessListUserRoleのフィールド

| 日本語名 | コーディング名 |
|---|---|
| アクセスリスト | access_list |
| ユーザー | user |
| 権限レベル | role（確定値。管理者／編集者／閲覧者のみ、第4.3節参照） |

## 別表E UserGroupのフィールド

| 日本語名 | コーディング名 |
|---|---|
| 名前 | name |
| 説明 | description |
| メンバー | members |
| 作成者 | created_by |
| アクセスリスト（v1.20のownerを置き換え） | access_list（FK(AccessList, PROTECT, NOT NULL)。第4.4節） |

## 別表F DealList／PersonList／見積リスト／キャンペーンリスト／活動リストのフィールド（共通構造、v1.13でキャンペーンリスト・活動リストを追加。v0.3で変更、v1.2で編集範囲を追加、v1.7で無効を追加。見積リストはv1.7で新設で、編集範囲はPersonListと同じ2段階）

**v1.23で追加**：5リストに「**デフォルト**」フラグ（コーディング名`is_default`、BooleanField、デフォルトFalse）を追加する（第4.10節）。デフォルトのリストの無効化・削除は拒否する。

| 日本語名 | コーディング名 |
|---|---|
| 名前 | name |
| 説明 | description |
| アクセスリスト | access_list（v0.3でaccess_listsから変更。FK、単数） |
| 編集範囲 | edit_scope（DealList: `creator_only`/`creator_and_participants`/`all_editors`、PersonList・見積リスト・キャンペーンリスト: `creator_only`/`all_editors`、活動リスト: `creator_only`/`creator_and_participants`/`all_editors`。実際のコーディング名はコード君が実装時に確定） |
| 無効 | is_disabled（BooleanField、デフォルトFalse。仮、コード君が実装時に確定、第4.10節） |
| デフォルト | is_default（BooleanField、デフォルトFalse。第4.10節） |
| 作成者 | created_by |

## 別表G 既存モデルへの追加フィールド

| モデル | 日本語名 | コーディング名 | 備考 |
|---|---|---|---|
| Deal | 案件リスト | deal_list | FK, PROTECT, NOT NULL(null=False, blank=False。v1.2で`blank=True`から変更) |
| Person | パーソンリスト | person_list | FK, PROTECT, NOT NULL(null=False, blank=False。v1.2で`blank=True`から変更) |
| Quotation | 見積リスト | quotation_list（仮） | FK(QuotationList, PROTECT, null=True, related_name='quotations')。**空は「案件に連動」、値ありは見積リストを選んだ帳票**（第4.12節）。CheckConstraint「案件が空なら見積リストが空でない」 |
| Invoice | 見積リスト | quotation_list（仮） | FK(QuotationList, PROTECT, null=True, related_name='invoices')。Quotationと同じ（第4.12節） |
| OriginalImage | アップロード時指定パーソンリスト | uploaded_person_list（仮、コード君が実装時に確定） | FK(PersonList, PROTECT, null=True, related_name='+')。v1.2で新設（第8.3.5節）。本編仕様書側との調整が必要 |
| OriginalImage | 判定用の担当者 | owner（仮） | FK(CustomUser, PROTECT, NOT NULL)。**最初の値はアップロード者**。元画像の閲覧は、アップロード者・owner・スーパーユーザーだけ（第8.3.3節）。退職時は引継者へ付け替える（第4.14節）。**移行**：`null=True`で追加→アップロード者をコピー→`null=False`。本編仕様書側との調整が必要 |
| Campaign | キャンペーンリスト | campaign_list（仮） | FK(CampaignList, PROTECT, NOT NULL, related_name='campaigns')（第4.13.1節） |
| Activity | 活動リスト | activity_list（仮） | FK(ActivityList, PROTECT, null=True, related_name='activities')。空は「案件・キャンペーンに連動」。CheckConstraint「案件もキャンペーンも空なら活動リストは空でない」「案件とキャンペーンは同時に設定できない」（第4.13.2節・第4.13.3節）。**移行は3段階**：①列を追加（null=True）②案件・キャンペーンのない既存の活動だけ、デフォルト活動リストへ一括登録③CheckConstraintを追加（第9.2.1節）。あわせて、`Activity.deal`・`Activity.campaign`のon_deleteをSET_NULLからPROTECTへ変更（案件管理機能仕様書v1.16の改訂が必要） |
| Activity | 判定用の担当者 | owner（仮） | FK(CustomUser, PROTECT, NOT NULL)。初期値は「作成者、なければ実施者、なければ案件のowner」。退職時に引継者へ付け替える（第4.13.2節・第4.14節）。**移行**：既存の活動は、作成者（なければ実施者、なければ案件のowner）をownerへコピーする。3段目まで空の活動、作成者が退職済み・不明の活動は、移行前に一覧で確認し、管理者が手で決める（第9.2.2節） |
| Quotation | 判定用の担当者 | owner（仮） | FK(CustomUser, PROTECT, NOT NULL)。初期値は作成者。見積リストの編集範囲`creator_only`の「作成者」の判定に使う（第4.12.3節）。**既存の`Quotation`モデルへのマイグレーション対象**（`null=True`で追加→データ移行→`null=False`。第9.2.2節） |
| Invoice | 判定用の担当者 | owner（仮） | 同上。**既存の`Invoice`モデルへの、`Quotation`とは別のマイグレーション対象**（第9.2.2節） |
| Campaign | 判定用の担当者 | owner（仮） | FK(CustomUser, PROTECT, NOT NULL)。初期値は作成者（第4.13.1節）。**移行**：既存のキャンペーンは、作成者をownerへコピーする |
| Department | LDAPの固定の識別子 | ldap_uid（仮） | CharField, null=True, unique。OpenLDAPの`entryUUID`、ADの`objectGUID`。ouの移動・改名でDNが変わっても、同じ部署として扱う（第6.6節） |
| CustomUser | LDAPの固定の識別子 | ldap_uid（仮） | CharField, null=True, unique。ログイン時・夜間の確認で記録し、同じ人かどうかの判断に使う（第4.20節・第6.6節） |

## 別表H DealListPreference／PersonListPreference／QuotationListPreference／CampaignListPreference／ActivityListPreferenceのフィールド（v1.8で見積リスト用を追加、すべて仮）

| 日本語名 | コーディング名 | 備考 |
|---|---|---|
| ユーザー | user | FK(CustomUser, CASCADE)。related_nameは`deal_list_prefs`／`person_list_prefs`／`quotation_list_prefs`／`campaign_list_prefs`／`activity_list_prefs` |
| 案件リスト／パーソンリスト／見積リスト／キャンペーンリスト／活動リスト | deal_list／person_list／quotation_list／campaign_list／activity_list | FK(DealList／PersonList／QuotationList／CampaignList／ActivityList, CASCADE)。related_nameは`user_prefs` |
| 背景色 | background_color | CharField(7, blank)。`#RRGGBB`。空は既定色 |
| 文字色 | text_color | CharField(7, blank)。同上 |
| 非表示 | is_hidden | BooleanField、デフォルトFalse |
| （制約） | — | `UniqueConstraint(user, 各リスト)` |

## 別表I 権限名の一覧

データレベル権限（ACL）の判定・管理に関わる機能レベルの権限名の、現状と変更を示す。

| 権限名 | 区分 | 備考 |
|---|---|---|
| `persons.view_all_persons` | **廃止** | v1.6までの閲覧用の全件バイパス。ACLだけで判定する（第6.2節） |
| `deals.view_all_deals` | **廃止** | 同上。案件管理機能仕様書v1.16に定義あり（改訂が必要、「履歴と経緯」の第15章） |
| `persons.edit_all_persons` | **廃止** | v1.3で新設した編集用の全件バイパス |
| `deals.edit_all_deals` | **廃止** | 同上。案件管理機能仕様書v1.16に定義あり（改訂が必要、「履歴と経緯」の第15章） |
| `permissions.view_all_access_lists` | **廃止** | ACL自体の閲覧のバイパス。スーパーユーザーだけにした（第6.2節、「履歴と経緯」の第15章） |
| `activities.view_all_activities` | **廃止** | 活動の全件閲覧。v1.13で、活動もACL（案件・キャンペーンへの連動、または活動リスト）だけで判定（第8.2節）。案件管理機能仕様書v1.16に定義あり（改訂が必要、「履歴と経緯」の第15章） |
| `activities.edit_all_activities` | **廃止** | 活動の全件編集・アーカイブ。同上 |
| `mailings.view_all_campaigns` | **廃止** | 他人のキャンペーン・配信レポートの閲覧。v1.13で、キャンペーンリストのACLで判定（第8.7節）。メール配信仕様書v1.6に定義あり（改訂が必要、「履歴と経緯」の第15章） |
| `contacts.edit_all_contacts` | **廃止** | Contactの全件編集。`contact_admin`Groupから外す。Contactも、パーソンリストのACLと作成者の特例だけで判定する（第8.3.1節）。本編仕様書に定義がある場合は、改訂が必要（「履歴と経緯」の第15章） |
| `permissions.add_accesslist` / `permissions.change_accesslist` | **新設**（v1.21で表記を直した。AccessListは本書で作るモデルで、Djangoの標準権限もこれから作る） | AccessListの新設・変更（第3.4節）。従来どおり`user_admin`または`permission_admin`に配る。`delete_accesslist`は使わない（第3.4節） |
| `accounts.add_usergroup` | **新設** | UserGroupの新設（第3.4節）。**編集・メンバー変更・削除に、機能権限は要らない**：そのグループのACLの管理者（とスーパーユーザー）だけ（第4.4節）。`change_usergroup`・`delete_usergroup`は、判定に使わない |
| `deals.add_deallist` / `deals.change_deallist` / `deals.delete_deallist` | **新設**（v1.21で表記を直した。`delete`を追加） | DealListの新設・変更・無効化・削除（第3.4節）。`list_admin`に配る |
| `persons.add_personlist` / `persons.change_personlist` / `persons.delete_personlist` | **新設**（v1.21で表記を直した。`delete`を追加） | PersonListの新設・変更・無効化・削除（第3.4節）。`list_admin`に配る |
| `quotations.add_quotationlist` / `quotations.change_quotationlist` / `quotations.delete_quotationlist` | 新設（v1.7。v1.21で`delete`を追加） | 見積リストの新設・変更・無効化・削除（第3.4節）。`list_admin`に配る |
| `mailings.add_campaignlist` / `mailings.change_campaignlist` / `mailings.delete_campaignlist` | 新設（v1.13。v1.21で`delete`を追加） | キャンペーンリストの新設・変更・無効化・削除（第3.4節）。`list_admin`に配る |
| `activities.add_activitylist` / `activities.change_activitylist` / `activities.delete_activitylist` | 新設（v1.13。v1.21で`delete`を追加） | 活動リストの新設・変更・無効化・削除（第3.4節）。`list_admin`に配る |


**`list_admin`Group**：上の表の、5つのリストの`add`・`change`・`delete`（**計15権限**）をまとめて持つGroupで、adminロールの`default_groups`に付ける。`deal_admin`・`document_admin`・`campaign_admin`・`activity_admin`・`person_admin`などの業務のGroupには、リストの権限を配らない。ACL・UserGroupの権限（`permissions.add_accesslist`・`change_accesslist`、`accounts.add_usergroup`）は、`list_admin`に含めない（第3.4節）。**変更・無効化・有効化・削除は、機能権限に加えて、そのリストのACL管理者であること（またはスーパーユーザー）が必要**（第4.10節）。
