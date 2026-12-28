"""Previews belong to the file, not its folder, so a copy of the library on another drive reuses them."""

import os
import shutil
import threading
import unicodedata
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import tests  # noqa: F401  keeps the real app data out of reach
from onthisday.core import media
from onthisday.core.database import MediaRepository, open_database
from onthisday.core.indexer import MediaIndexer
from onthisday.core.preview_cache import discard_previews, previews_needed, rename_old_previews
from onthisday.core.thumbnail_warmer import in_preview_order, missing_previews, warm_thumbnails
from tests.test_offline import IsolatedAppData

SECOND = 1_000_000_000


class SharedPreviewTests(IsolatedAppData):
    def setUp(self):
        super().setUp()
        self.repository = MediaRepository()
        self.copy = self.root / "other-drive" / "Photos"

    def scan(self, folder: Path) -> list:
        events = []
        MediaIndexer(folder, threading.Event(), 1, events.append).run()
        self.assertEqual(events[-1]["type"], "scan_complete")
        return in_preview_order(self.repository.preview_items(folder), date.today())

    def add_photo(self, name: str, color: str = "orange", mtime_ns: int = 1_600_000_001 * SECOND + 123_456_789) -> Path:
        path = self.library / name
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 48), color).save(path)
        os.utime(path, ns=(mtime_ns, mtime_ns))
        return path

    def copy_library(self) -> None:
        """Copy it the way an exFAT drive does: times rounded up to the even second."""
        shutil.copytree(self.library, self.copy)
        for path in self.copy.rglob("*.*"):
            rounded = -(-path.stat().st_mtime_ns // (2 * SECOND)) * 2 * SECOND
            os.utime(path, ns=(rounded, rounded))

    def previews(self) -> list[str]:
        return sorted(path.name for path in self.thumbnails.glob("*.jpg"))

    def save_under_old_names(self, items: list) -> None:
        """Leave the previews as a version before 1.24.0 did."""
        for item in items:
            key = (item.path, item.file_size, item.modified_ns)
            os.replace(media.thumbnail_cache_path(*key), media.old_thumbnail_path(*key))
        connection = open_database()
        connection.execute("PRAGMA user_version = 0")
        connection.close()

    def test_a_copy_on_another_drive_makes_no_previews(self):
        self.add_photo("2020/a.jpg")
        self.add_photo("2020/b.jpg", "blue")
        warm_thumbnails(self.scan(self.library), self.library, threading.Event())
        saved = self.previews()
        self.assertEqual(len(saved), 2)
        self.copy_library()
        items = self.scan(self.copy)
        with patch.object(media, "_image_thumbnail") as generate:
            result = warm_thumbnails(items, self.copy, threading.Event())
            for item in items:
                self.assertIsNotNone(media.get_cached_thumbnail(
                    item.path, item.media_type, item.file_size, item.modified_ns))
            generate.assert_not_called()
        self.assertEqual((result.total, result.missing), (2, 0))
        self.assertEqual(self.previews(), saved)

    def test_previews_from_an_older_version_are_renamed_not_made_again(self):
        self.add_photo("a.jpg")
        items = self.scan(self.library)
        warm_thumbnails(items, self.library, threading.Event())
        self.save_under_old_names(items)
        self.copy_library()
        # The original drive is unplugged; scanning the copy renames its previews first.
        self.library.rename(self.root / "unplugged")
        self.assertEqual(missing_previews(self.scan(self.copy)), [])
        self.assertEqual(len(self.previews()), 1)
        self.assertEqual(rename_old_previews(), 0)

    def test_an_old_preview_is_found_before_the_renaming_has_run(self):
        self.add_photo("a.jpg")
        items = self.scan(self.library)
        warm_thumbnails(items, self.library, threading.Event())
        self.save_under_old_names(items)
        key = (items[0].path, items[0].file_size, items[0].modified_ns)
        self.assertEqual(media.saved_thumbnail(*key), media.thumbnail_cache_path(*key))
        self.assertEqual(rename_old_previews(), 0)

    def test_a_different_file_gets_its_own_preview(self):
        path = Path("/drive/IMG_0001.JPG")
        target = media.thumbnail_cache_path(path, 1000, 10 * SECOND)
        self.assertNotEqual(target, media.thumbnail_cache_path(path, 1001, 10 * SECOND))
        self.assertNotEqual(target, media.thumbnail_cache_path(path, 1000, 13 * SECOND))
        self.assertNotEqual(target, media.thumbnail_cache_path(path.with_name("IMG_0002.JPG"), 1000, 10 * SECOND))

    def test_names_match_however_the_drive_stores_accents(self):
        paths = [Path("/drive") / unicodedata.normalize(form, "Café.jpg") for form in ("NFC", "NFD")]
        self.assertEqual(*(media.thumbnail_cache_path(path, 1, 1) for path in paths))

    def test_an_unreadable_file_does_not_condemn_its_copy(self):
        path, copy = self.library / "a.jpg", self.root / "copy" / "a.jpg"
        self.assertNotEqual(media.failure_marker_path(path, 1, 1), media.failure_marker_path(copy, 1, 1))

    def test_removing_one_copy_keeps_the_preview_the_other_uses(self):
        first, second = self.add_photo("one/a.jpg"), self.add_photo("two/a.jpg")
        items = self.scan(self.library)
        warm_thumbnails(items, self.library, threading.Event())
        self.assertEqual((len(self.previews()), previews_needed(items)), (1, 1))
        for path, left in ((first, 1), (second, 0)):
            stat = path.stat()
            self.repository.remove(self.library, path)
            discard_previews(path.resolve(), stat.st_size, stat.st_mtime_ns)
            self.assertEqual(len(self.previews()), left)


if __name__ == "__main__":
    unittest.main()
