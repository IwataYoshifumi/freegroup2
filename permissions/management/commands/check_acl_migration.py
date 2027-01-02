"""ACL 導入前後の見える件数差分試算・移行ブロッカー検査・ロール未設定ユーザー確認コマンド（§9.2〜§9.2.2）。

データの変更・DB 書き込みは一切行わない。
"""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from permissions.migration_audit import (
    ENTITY_KINDS,
    collect_pre_migration_audit,
    compare_with_pre_migration_snapshot,
    load_pre_migration_snapshot,
    save_pre_migration_snapshot,
)


class Command(BaseCommand):
    help = (
        "ACL 導入前後の件数差分試算・問題レコード検査・ロール未設定ユーザー確認を行う"
        "（--pre-migrate で移行前スナップショット保存、通常実行で --snapshot と比較）。"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--pre-migrate",
            action="store_true",
            help=(
                "移行前（main の DB）に対して実行し、今の件数・移行停止要因・"
                "ロール未設定ユーザーを出力します。"
            ),
        )
        parser.add_argument(
            "--output",
            dest="output_path",
            default="",
            help="--pre-migrate 時に今の件数スナップショットを保存する JSON ファイルパス。",
        )
        parser.add_argument(
            "--snapshot",
            dest="snapshot_path",
            default="",
            help="移行後比較モードで参照する移行前スナップショット JSON ファイルパス（必須）。",
        )

    def handle(self, *args, **options):
        pre_migrate = bool(options.get("pre_migrate"))
        output_path = (options.get("output_path") or "").strip()
        snapshot_path = (options.get("snapshot_path") or "").strip()

        if pre_migrate and snapshot_path:
            raise CommandError("--pre-migrate と --snapshot は同時に指定できません。")

        if pre_migrate:
            self._run_pre_migrate(output_path=output_path)
            return

        if not snapshot_path:
            raise CommandError(
                "移行前スナップショットが必要です。先に main の DB で "
                "`--pre-migrate --output <file.json>` を実行し、そのファイルを "
                "`--snapshot <file.json>` で指定してください。"
            )

        self._run_post_migrate(snapshot_path=snapshot_path)

    def _run_pre_migrate(self, *, output_path: str) -> None:
        result = collect_pre_migration_audit()

        self.stdout.write("=== ACL 移行前検査（main DB 読み取り専用） ===")
        self.stdout.write(f"有効スーパーユーザー数: {result.active_superuser_count} 名")

        if result.blockers:
            self.stdout.write(self.style.ERROR("\n[移行が止まる原因（要事前解消）]"))
            for item in result.blockers:
                id_preview = ", ".join(item["ids"][:10])
                suffix = " ..." if len(item["ids"]) > 10 else ""
                id_part = f" / ID例: {id_preview}{suffix}" if id_preview else ""
                self.stdout.write(
                    self.style.ERROR(
                        f"  - {item['title']}: {item['count']} 件 ({item['detail']}{id_part})"
                    )
                )
        else:
            self.stdout.write(self.style.SUCCESS("\n[移行が止まる原因] なし"))

        if result.warnings:
            self.stdout.write(self.style.WARNING("\n[移行時の確認事項]"))
            for item in result.warnings:
                self.stdout.write(
                    self.style.WARNING(f"  - {item['title']}: {item['detail']}")
                )

        self._print_roleless_users(result.roleless_active_users)

        self.stdout.write("\n[問題のある担当者候補（移行前集計）]")
        labels = {
            "deal_empty_owner": "担当者(owner)が空の案件",
            "deal_retired_owner": "現担当者が退職/無効の案件",
            "quotation_null_or_retired_creator": "作成者が空または退職/無効の見積書",
            "invoice_null_or_retired_creator": "作成者が空または退職/無効の請求書",
            "campaign_null_or_retired_creator": "作成者が空または退職/無効のキャンペーン",
            "activity_missing_or_retired_owner": "担当者を決められない/退職済みの活動",
            "original_image_retired_or_missing_user": "アップロード者が退職/無効/不明の元画像",
        }
        for key, label in labels.items():
            self.stdout.write(f"  - {label}: {result.problematic_owner_summary.get(key, 0)} 件")

        self.stdout.write("\n[旧全件バイパス権限の保持者]")
        for key, holders in result.legacy_bypass_holders.items():
            names = ", ".join(h["username"] for h in holders) if holders else "なし"
            self.stdout.write(f"  - {key} ({len(holders)} 名): {names}")

        self.stdout.write("\n[ユーザーごとの今の件数（導入前）]")
        header_kinds = " | ".join(label for _, label in ENTITY_KINDS)
        self.stdout.write(f"  ユーザー | {header_kinds}")
        for row in result.user_rows:
            su_mark = " [SU]" if row["is_superuser"] else ""
            counts_str = " | ".join(
                f"{label}:{row['counts'][key]}" for key, label in ENTITY_KINDS
            )
            self.stdout.write(f"  {row['username']}({row['display_name']}){su_mark} | {counts_str}")

        if output_path:
            saved = save_pre_migration_snapshot(result, output_path)
            self.stdout.write(
                self.style.SUCCESS(f"\nスナップショットを保存しました: {saved}")
            )

    def _run_post_migrate(self, *, snapshot_path: str) -> None:
        try:
            snapshot_data = load_pre_migration_snapshot(snapshot_path)
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc

        diff_result = compare_with_pre_migration_snapshot(snapshot_data)

        self.stdout.write("=== ACL 導入前後の見える件数差分（読み取り専用） ===")
        self.stdout.write(f"比較元スナップショット: {diff_result.snapshot_generated_at}")

        self.stdout.write(
            "\n[ユーザー別差分] 凡例: 種別=今->後(-減/+増)"
        )
        for row in diff_result.user_diffs:
            flags = []
            if not row["is_active"]:
                flags.append("無効")
            if row["is_superuser"]:
                flags.append("SU")
            if not row["in_snapshot"]:
                flags.append("新規")
            flag_str = f" [{' / '.join(flags)}]" if flags else ""
            parts = []
            for key, label in ENTITY_KINDS:
                m = row["metrics"][key]
                parts.append(
                    f"{label}={m['before']}->{m['after']}(-{m['lost']}/+{m['gained']})"
                )
            self.stdout.write(
                f"  {row['username']}({row['display_name']} / {row['role_name']}){flag_str}: "
                + ", ".join(parts)
            )

        self._print_roleless_users(diff_result.roleless_active_users)

        self.stdout.write("\n[担当者に問題があるレコード件数（§9.2.2 a〜e）]")
        post_labels = {
            "deal": "案件（担当者空または退職/無効）",
            "quotation": "見積書（担当者退職/無効または作成者不明の仮設定）",
            "invoice": "請求書（担当者退職/無効または作成者不明の仮設定）",
            "campaign": "キャンペーン（担当者退職/無効）",
            "activity": "活動（担当者退職/無効）",
            "original_image": "元画像（担当者退職/無効）",
            "event": "予定（担当者退職/無効）",
            "reservation": "予約（予約者退職/無効）",
            "task": "タスク（担当者退職/無効）",
        }
        total_issues = 0
        for key, label in post_labels.items():
            cnt = diff_result.problematic_owner_summary.get(key, 0)
            total_issues += cnt
            self.stdout.write(f"  - {label}: {cnt} 件")
        self.stdout.write(f"  合計: {total_issues} 件")

    def _print_roleless_users(self, roleless: list[dict]) -> None:
        if roleless:
            self.stdout.write(
                self.style.WARNING(
                    f"\n[ロールのない有効ユーザー（承認待ちになる対象）: {len(roleless)} 名]"
                )
            )
            for u in roleless:
                self.stdout.write(
                    f"  - id={u['user_id']} {u['username']} ({u['display_name']})"
                )
        else:
            self.stdout.write(
                self.style.SUCCESS("\n[ロールのない有効ユーザー（承認待ちになる対象）] 0 名")
            )
