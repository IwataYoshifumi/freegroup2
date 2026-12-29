"""初期設定コマンド（FreeGroup2_AccessList設計方針 v1.29 §9.1 (a)〜(d)）。"""

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from permissions.services import AccessListService


class Command(BaseCommand):
    help = "管理者用UserGroup・管理者用ACL・既定ACL・5種のデフォルトリスト（§9.1 (a)〜(d)）を冪等に作成する。"

    def handle(self, *args, **options):
        try:
            result = AccessListService.setup_initial_acls()
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc

        status_group_acl = "作成" if result.created_group_acl else "既存維持"
        status_group = "作成" if result.created_group else "既存維持"
        status_default_acl = "作成" if result.created_default_acl else "既存維持"
        list_parts = [
            f"{info['spec'].kind_label}({'作成' if info['created'] else '既存維持'})"
            for info in result.default_lists.values()
        ]
        list_summary = "、".join(list_parts)

        self.stdout.write(
            self.style.SUCCESS(
                "初期 ACL 設定が完了しました: "
                f"管理者グループACL({status_group_acl}, id={result.admin_group_acl.pk}), "
                f"管理者グループ({status_group}, id={result.admin_group.pk}), "
                f"既定ACL({status_default_acl}, id={result.default_acl.pk}), "
                f"デフォルトリスト[{list_summary}]"
            )
        )
