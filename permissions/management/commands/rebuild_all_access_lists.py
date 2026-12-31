"""管理コマンド: すべての AccessList について AccessListUserRole を再計算する（§6.3）。"""

from django.core.management.base import BaseCommand, CommandError

from permissions.services import AccessListService


class Command(BaseCommand):
    help = "すべての AccessList について権限展開キャッシュ（AccessListUserRole）を再構築します。"

    def handle(self, *args, **options):
        result = AccessListService.rebuild_all_access_lists()
        self.stdout.write(
            f"AccessList 再計算完了: 対象={result.total}件, "
            f"成功={result.succeeded_count}件, 失敗={len(result.failed)}件"
        )
        if result.failed:
            for item in result.failed:
                self.stderr.write(
                    f"  [失敗] {item['name']} (ID={item['id']}): {item['error']}"
                )
            raise CommandError(
                f"{len(result.failed)} 件の AccessList 再計算に失敗しました。"
            )
        self.stdout.write(self.style.SUCCESS("すべての AccessList の再計算が正常に完了しました。"))
