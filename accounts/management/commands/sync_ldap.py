"""管理コマンド: 部署の読み込み（1-2）および LDAP ユーザーの所属・存在確認（1-3b）を実行する。"""

from django.core.management.base import BaseCommand, CommandError

from accounts.ldap_nightly_sync import (
    LdapNightlySyncError,
    NightlyLdapSyncResult,
    run_nightly_ldap_sync,
)
from accounts.ldap_ou_sync import DEFAULT_OU_PAGE_SIZE


class Command(BaseCommand):
    help = "LDAP の組織（ou）を部署へ読み込み、有効な LDAP ユーザーの所属・状態を確認します。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="部署・ユーザー・ActionLog の更新やメール送信を行わず、結果のみ出力します。",
        )
        parser.add_argument(
            "--page-size",
            type=int,
            default=DEFAULT_OU_PAGE_SIZE,
            help=f"LDAP ページング取得の 1 ページあたりの件数（既定: {DEFAULT_OU_PAGE_SIZE}）。",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        page_size = int(options["page_size"])

        try:
            result = run_nightly_ldap_sync(dry_run=dry_run, page_size=page_size)
        except LdapNightlySyncError as exc:
            raise CommandError(str(exc)) from exc

        if result.skipped_local:
            self.stdout.write(
                "認証バックエンドがローカル認証のみ（AUTH_BACKEND が ldap / both 以外）のため、"
                "LDAP 同期を実行せずに終了しました。"
            )
            return

        self._write_report(result)

        if result.status == "failed":
            raise CommandError(
                result.ou_import_error
                or result.user_sync_error
                or "LDAP 同期で一部エラーが発生しました。出力および ActionLog を確認してください。"
            )

    def _write_report(self, result: NightlyLdapSyncResult) -> None:
        mode = "[DRY-RUN（DB変更・メール送信なし）]" if result.dry_run else "[本実行]"
        self.stdout.write(f"{mode} 所属決定方式={result.department_source}")

        # 1. 部署読み込みセクション
        if result.ou_import_skipped:
            self.stdout.write("部署読み込み: スキップ（LDAP_OU_SEARCH_BASE 未設定・属性モード）")
        elif result.ou_import_error:
            self.stdout.write(self.style.ERROR(f"部署読み込み: 失敗 ({result.ou_import_error})"))
        elif result.ou_result:
            ou_res = result.ou_result
            self.stdout.write(
                f"部署読み込み: 対象={ou_res.target_count}件, 追加={len(ou_res.added)}件, "
                f"改名={len(ou_res.renamed)}件, 移動={len(ou_res.moved)}件, "
                f"結び付け={len(ou_res.linked)}件, 消えたou={len(ou_res.missing)}件, "
                f"重複={len(ou_res.duplicates)}件"
            )
            self._write_section(
                "手動の部署との重複（全体）",
                ou_res.duplicates,
                lambda item: f"  - {item['name']} (LDAP DN={item['dn']})",
            )

        # 2. ユーザー確認セクション
        if result.user_sync_skipped_reason == "ou_import_failed":
            self.stdout.write("ユーザー確認: スキップ（今回の部署読み込みが失敗したため所属不変）")
        elif result.user_sync_skipped_reason == "no_successful_ou_import":
            self.stdout.write("ユーザー確認: スキップ（部署読み込み成功記録が1件もないため所属不変）")
        elif result.user_sync_skipped_reason == "no_target_users":
            self.stdout.write("ユーザー確認: 有効な LDAP ユーザー 0 名")
        elif result.user_sync_error:
            self.stdout.write(self.style.ERROR(f"ユーザー確認エラー: {result.user_sync_error}"))

        self.stdout.write(
            f"対象ユーザー: {result.user_target_count}名 "
            f"(一致={result.user_found_count}名, 初回UID記録={len(result.uid_linked_users)}名)"
        )

        # 所属が変わる人（空欄以外と空欄を分けて出力）
        non_clear_changes = [item for item in result.department_changed if not item["cleared"]]
        self.stdout.write(
            f"所属が変わる人: 合計 {len(result.department_changed)}名 "
            f"（他部署へ変更: {len(non_clear_changes)}名 / 空欄になる: {len(result.department_cleared)}名）"
        )
        for item in non_clear_changes:
            self.stdout.write(
                f"  - {item['username']} ({item['display_name']}): "
                f"{item['old_department_name'] or '（空欄）'} -> {item['new_department_name']}"
            )

        self._write_section(
            "そのうち空欄になる人",
            result.department_cleared,
            lambda item: (
                f"  - {item['username']} ({item['display_name']}): "
                f"{item['old_department_name']} -> （空欄）"
            ),
        )
        self._write_section(
            "見つからない人（無効化せず所属維持）",
            result.missing_users,
            lambda item: (
                f"  - {item['username']} ({item['display_name']}): "
                f"所属={item['department_name'] or 'なし'}, "
                f"担当パーソン={item['persons_managed_count']}件, "
                f"担当コンタクト={item['contacts_managed_count']}件"
            ),
        )
        self._write_section(
            "ログイン名は同じで固定IDが違う人（変更なし）",
            result.uid_mismatch_users,
            lambda item: (
                f"  - {item['username']}: 記録ID={item['recorded_uid']} / "
                f"LDAP側ID={item['incoming_uid']}"
            ),
        )
        self._write_section(
            "LDAP 側で無効の人（FG2 の有効状態は維持）",
            result.ldap_disabled_users,
            lambda item: f"  - {item['username']} ({item['display_name']})",
        )
        self._write_section(
            "手動の部署に所属する LDAP ユーザー",
            result.manual_dept_users,
            lambda item: (
                f"  - {item['username']} ({item['display_name']}): {item['department_name']}"
            ),
        )
        self._write_section(
            "個別処理に失敗したユーザー",
            result.user_errors,
            lambda item: f"  - {item['username']}: {item['error']}",
        )

        if result.dry_run:
            self.stdout.write(self.style.WARNING("dry-run のため DB・ActionLog・メール送信は行っていません。"))
        elif result.status == "success":
            mail_note = "（管理者通知メール送信予約済み）" if result.mail_sent else ""
            self.stdout.write(self.style.SUCCESS(f"夜間 LDAP 同期が完了しました。{mail_note}"))

    def _write_section(self, label: str, items: list[dict], formatter) -> None:
        self.stdout.write(f"{label}: {len(items)}件")
        for item in items:
            self.stdout.write(formatter(item))
