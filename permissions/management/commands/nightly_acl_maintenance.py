"""夜間 ACL 保守バッチコマンド（§6.3 / §6.6）。

実行順:
1. LDAP 読み込み（run_nightly_ldap_sync: 部署読み込み → ユーザー同期）
2. 全 ACL 再計算（rebuild_all_access_lists）
3. 異常検出と通知（0人 / change_accesslist なし / 再計算失敗）
"""

from django.core.management.base import BaseCommand, CommandError

from accounts.ldap_ou_sync import DEFAULT_OU_PAGE_SIZE
from permissions.services import AccessListService


class Command(BaseCommand):
    help = "LDAP読み込み → 全ACL再計算 → 異常検出と通知を順に実行する。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="LDAP 同期のみドライランで実行し、DB 更新・全再計算・メール通知を行わない。",
        )
        parser.add_argument(
            "--page-size",
            type=int,
            default=DEFAULT_OU_PAGE_SIZE,
            help=f"LDAP ページング検索のサイズ（既定: {DEFAULT_OU_PAGE_SIZE}）。",
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run", False))
        page_size = int(options.get("page_size") or DEFAULT_OU_PAGE_SIZE)

        result = AccessListService.run_nightly_acl_maintenance(
            dry_run=dry_run,
            page_size=page_size,
        )

        self.stdout.write(
            "夜間 ACL 保守結果: "
            f"ldap_error={'あり' if result.ldap_error else 'なし'}, "
            f"再計算成功={result.rebuild_result.succeeded_count}件, "
            f"再計算失敗={len(result.rebuild_result.failed)}件, "
            f"実効管理者0人={len(result.anomaly_result.zero_effective_admins)}件, "
            f"権限変更可管理者なし={len(result.anomaly_result.no_changeable_admins)}件, "
            f"通知メール={'送信' if result.mail_sent else '不要/未送信'}"
        )

        errors: list[str] = []
        if result.ldap_error:
            errors.append(f"LDAP読み込みエラー: {result.ldap_error}")
        if result.rebuild_result.failed:
            errors.append(
                f"ACL再計算失敗: {len(result.rebuild_result.failed)}件"
            )
        if errors:
            raise CommandError(" / ".join(errors))
