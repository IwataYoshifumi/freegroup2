"""pytest 全体の共通設定。"""

import shutil
import tempfile
from pathlib import Path

import pytest
from django.test import override_settings


@pytest.fixture(scope="session", autouse=True)
def _isolate_media_roots():
    """テスト中のファイル保存先を一時フォルダにし、開発用の media/・protected_media/ に書き込まない。

    pytest-xdist ではワーカーごとに別の一時フォルダになる。テスト個別の override_settings は
    この上に重ねて適用される。
    """
    root = Path(tempfile.mkdtemp(prefix="fg2_test_files_"))
    with override_settings(
        MEDIA_ROOT=root / "media",
        PROTECTED_MEDIA_ROOT=root / "protected_media",
    ):
        yield
    shutil.rmtree(root, ignore_errors=True)
