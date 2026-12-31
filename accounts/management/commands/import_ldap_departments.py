"""管理コマンド: LDAP の組織（ou）を部署（Department）として読み込む（ACL設計方針 v1.28 §6.6）。"""

from django.core.management.base import BaseCommand, CommandError

from accounts.ldap_ou_sync import (
    DEFAULT_OU_PAGE_SIZE,
    LdapOuImportError,
    OuImportResult,
    run_ldap_ou_import,
)


class Command(BaseCommand):
    help = "LDAP の組織（ou）をすべて読み込み、部署（Department）へ反映します。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="DB および操作ログを一切変更せず、反映結果のみ表示します。",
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
            result = run_ldap_ou_import(dry_run=dry_run, page_size=page_size)
        except LdapOuImportError as exc:
            raise CommandError(str(exc)) from exc

        if result.skipped_local:
            self.stdout.write(
                "認証バックエンドがローカル認証のみ（AUTH_BACKEND が ldap / both 以外）のため、"
                "LDAP の部署読み込みを実行せずに終了しました。"
            )
            return

        self._write_report(result)

    def _write_report(self, result: OuImportResult) -> None:
        mode_label = "[DRY-RUN（DB変更なし）]" if result.dry_run else "[本実行]"
        self.stdout.write(
            f"{mode_label} 検索起点={result.search_base} "
            f"(取得={result.total_fetched}件, 除外={result.excluded_count}件, "
            f"対象={result.target_count}件, 変化なし={result.unchanged_count}件)"
        )

        self._write_section(
            "追加",
            result.added,
            lambda item: (
                f"  - {item['name']} (DN={item['dn']}"
                + (f", 親={item['parent_name']}" if item.get("parent_name") else ", 親=なし")
                + ")"
            ),
        )
        self._write_section(
            "改名",
            result.renamed,
            lambda item: f"  - {item['old_name']} -> {item['new_name']} (DN={item['dn']})",
        )
        self._write_section(
            "移動",
            result.moved,
            lambda item: (
                f"  - {item['name']}: 親 {item['old_parent_name'] or 'なし'}"
                f" -> {item['new_parent_name'] or 'なし'} (DN={item['new_dn']})"
            ),
        )
        self._write_section(
            "結び付け",
            result.linked,
            lambda item: (
                f"  - {item['name']} (部署ID={item['department_id']}) <- DN={item['dn']}"
            ),
        )
        self._write_section(
            "結び付け候補複数（保留）",
            result.ambiguous,
            lambda item: (
                f"  - {item['name']} (既存候補ID={item['db_department_ids']}, "
                f"OU候補DN={item['ou_dns']})"
            ),
        )
        self._write_section(
            "消えた ou（維持）",
            result.missing,
            lambda item: (
                f"  - {item['name']} (部署ID={item['department_id']}, DN={item['dn'] or '空'})"
            ),
        )
        self._write_section(
            "重複（手動部署と同名）",
            result.duplicates,
            lambda item: (
                f"  - {item['name']} (LDAP DN={item['dn']}, "
                f"手動部署ID={item['manual_department_ids']})"
            ),
        )

        if result.dry_run:
            self.stdout.write(self.style.WARNING("dry-run のため DB・操作ログは変更していません。"))
        else:
            self.stdout.write(self.style.SUCCESS("LDAP 部署読み込みが完了しました。"))

    def _write_section(self, label: str, items: list[dict], formatter) -> None:
        self.stdout.write(f"{label}: {len(items)}件")
        for item in items:
            self.stdout.write(formatter(item))
