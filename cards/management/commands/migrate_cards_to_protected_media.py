"""既存の MEDIA_ROOT 配下（元画像・名刺切り抜き・OCR JSON・デバッグ画像）を PROTECTED_MEDIA_ROOT へ移行するコマンド。"""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from cards.models import BusinessCard, DebugMask, OriginalImage

MIGRATE_SUBDIRS = (
    "originals",
    "cards",
    "ocr_json",
    "debug_masks",
    "debug",
    "corrected",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class MigrationSummary:
    moved: int = 0
    already_synced: int = 0
    conflicts: int = 0
    db_normalized: int = 0
    by_subdir: dict[str, int] | None = None

    def __post_init__(self):
        if self.by_subdir is None:
            self.by_subdir = {s: 0 for s in MIGRATE_SUBDIRS}


def normalize_card_db_paths(*, dry_run: bool = False) -> int:
    """DB 上の ImageField に誤って media/ 等の先頭プレフィックスが残っていれば正規化する。"""
    updated = 0
    targets = [
        (OriginalImage, "image_file"),
        (BusinessCard, "card_image"),
        (DebugMask, "mask_image"),
    ]
    for model, field_name in targets:
        qs = model.objects.exclude(**{field_name: ""}).exclude(
            **{f"{field_name}__isnull": True}
        )
        for obj in qs.only("pk", field_name).iterator():
            raw = str(getattr(obj, field_name) or "")
            cleaned = raw.replace("\\", "/").lstrip("/")
            if cleaned.startswith("media/"):
                cleaned = cleaned[len("media/"):]
            if cleaned != raw:
                updated += 1
                if not dry_run:
                    setattr(obj, field_name, cleaned)
                    obj.save(update_fields=[field_name])
    return updated


def migrate_media_subdirs(
    *,
    media_root: Path,
    protected_root: Path,
    dry_run: bool = False,
    stdout=None,
) -> MigrationSummary:
    """media_root 配下の対象サブディレクトリを protected_root へべき等に移行する。"""
    summary = MigrationSummary()
    media_root = Path(media_root).resolve()
    protected_root = Path(protected_root).resolve()

    if media_root == protected_root:
        summary.db_normalized = normalize_card_db_paths(dry_run=dry_run)
        return summary

    if not dry_run:
        protected_root.mkdir(parents=True, exist_ok=True)

    for subdir in MIGRATE_SUBDIRS:
        src_dir = media_root / subdir
        if not src_dir.is_dir():
            continue

        for root, _dirs, files in os.walk(src_dir, topdown=False):
            root_path = Path(root)
            for fname in files:
                src_file = root_path / fname
                rel = src_file.relative_to(media_root)
                dst_file = protected_root / rel
                summary.by_subdir[subdir] = summary.by_subdir.get(subdir, 0) + 1

                if dst_file.exists():
                    if _sha256_file(src_file) == _sha256_file(dst_file):
                        summary.already_synced += 1
                        if not dry_run:
                            src_file.unlink()
                    else:
                        summary.conflicts += 1
                        if stdout is not None:
                            stdout.write(f"[競合・スキップ] {rel}")
                    continue

                summary.moved += 1
                if not dry_run:
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    tmp_dst = dst_file.with_name(dst_file.name + ".migrating.tmp")
                    shutil.copy2(src_file, tmp_dst)
                    if _sha256_file(src_file) != _sha256_file(tmp_dst):
                        tmp_dst.unlink(missing_ok=True)
                        raise OSError(f"コピー検証に失敗しました: {rel}")
                    os.replace(tmp_dst, dst_file)
                    src_file.unlink()

        if not dry_run:
            # 空になったサブディレクトリのみ掃除（media_root 自体は残す）
            for root, _dirs, _files in os.walk(src_dir, topdown=False):
                rp = Path(root)
                try:
                    if not any(rp.iterdir()):
                        rp.rmdir()
                except OSError:
                    pass

    summary.db_normalized = normalize_card_db_paths(dry_run=dry_run)
    return summary


class Command(BaseCommand):
    help = (
        "MEDIA_ROOT 配下の名刺関連ファイル（originals / cards / ocr_json / debug_masks / "
        "debug / corrected）を PROTECTED_MEDIA_ROOT へ安全・べき等に移行します。"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="ファイルの移動や DB 更新を行わず、対象件数と内訳のみを表示します。",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        media_root = Path(settings.MEDIA_ROOT)
        protected_root = Path(settings.PROTECTED_MEDIA_ROOT)

        mode_label = "[DRY-RUN] " if dry_run else ""
        self.stdout.write(f"{mode_label}移行元: {media_root}")
        self.stdout.write(f"{mode_label}移行先: {protected_root}")

        summary = migrate_media_subdirs(
            media_root=media_root,
            protected_root=protected_root,
            dry_run=dry_run,
            stdout=self.stdout,
        )

        for subdir in MIGRATE_SUBDIRS:
            self.stdout.write(
                f"  - {subdir}: 検出 {summary.by_subdir.get(subdir, 0)} 件"
            )
        self.stdout.write(
            f"{mode_label}新規移行: {summary.moved} 件 / "
            f"移行済み重複整理: {summary.already_synced} 件 / "
            f"競合スキップ: {summary.conflicts} 件 / "
            f"DB パス正規化: {summary.db_normalized} 件"
        )
        if dry_run:
            self.stdout.write(
                self.style.NOTICE("DRY-RUN のためファイル・DB は変更していません。")
            )
        elif summary.conflicts > 0:
            self.stdout.write(
                self.style.WARNING(
                    f"競合が {summary.conflicts} 件あります。内容を個別に確認してください。"
                )
            )
        else:
            self.stdout.write(self.style.SUCCESS("保護領域へのファイル移行が完了しました。"))
