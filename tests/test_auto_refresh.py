"""The library refreshes itself when you come back to the app, but not at launch."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from PySide6.QtWidgets import QApplication, QMessageBox

import tests  # noqa: F401  keeps the real app data out of reach
from onthisday.core import database, media, settings
from onthisday.core.constants import AUTO_RESCAN_SECONDS
from onthisday.core.settings import AppSettings, SettingsStore
from onthisday.ui.main_window import MainWindow

APP = QApplication.instance() or QApplication([])


class WindowTestCase(unittest.TestCase):
    """A main window on a temporary library holding one photo dated today."""

    unplugged_at_launch = False

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.temp.name)
        app_dir = root / "app-data"
        self.library = root / "library"
        self.library.mkdir()
        self.add_photo("first.jpg")  # dated by its file time: today
        self.unplugged = self.library.with_name("unplugged")
        if self.unplugged_at_launch:
            self.library.rename(self.unplugged)
        self.patches = [
            patch.object(database, "APP_DIR", app_dir),
            patch.object(database, "DB_FILE", app_dir / "photo_index.sqlite3"),
            patch.object(database, "THUMBNAIL_DIR", app_dir / "thumbnails"),
            patch.object(media, "THUMBNAIL_DIR", app_dir / "thumbnails"),
            patch.object(settings, "APP_DIR", app_dir),
            patch.object(settings, "CONFIG_FILE", app_dir / "config.json"),
            patch.object(settings, "THUMBNAIL_DIR", app_dir / "thumbnails"),
            patch.object(SettingsStore, "load", return_value=AppSettings(self.library)),
            patch.object(media, "parse_macos_metadata_date", return_value=None),
        ]
        for item in self.patches:
            item.start()
        self.errors = []
        self.patches.append(patch.object(QMessageBox, "critical", side_effect=lambda *args: self.errors.append(args)))
        self.patches[-1].start()
        self.window = MainWindow(APP)

    def tearDown(self):
        self.window.close()
        for thread in (self.window.index_thread, self.window.preview_thread):
            if thread:
                thread.join(10)
        # Queries still running would hold the temporary database open, which Windows won't delete.
        self.window.gallery_pool.waitForDone(10000)
        self.window.analytics_pool.waitForDone(10000)
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def add_photo(self, name: str) -> None:
        Image.new("RGB", (16, 12), "teal").save(self.library / name)

    def wait_until(self, condition, timeout: float = 15) -> None:
        end = time.time() + timeout
        while time.time() < end and not condition():
            APP.processEvents()
            time.sleep(0.01)
        self.assertTrue(condition(), "timed out")

    def shown(self) -> set[str]:
        return {record.path.name for record in self.window.gallery.records}


class AutoRefreshTests(WindowTestCase):
    def test_no_scan_at_launch_then_rescan_on_return(self):
        APP.processEvents()  # runs the startup step
        self.assertIsNone(self.window.index_thread)

        self.add_photo("second.jpg")
        self.window.rescan_if_stale()  # back in the app, but it only just opened
        self.assertIsNone(self.window.index_thread)
        self.window.last_scan_finished -= AUTO_RESCAN_SECONDS
        self.window.rescan_if_stale()
        self.wait_until(lambda: self.shown() == {"first.jpg", "second.jpg"})

    def test_unplugged_drive_does_not_interrupt_with_a_dialog(self):
        APP.processEvents()
        self.library.rename(self.unplugged)
        self.window.last_scan_finished -= AUTO_RESCAN_SECONDS
        finished = self.window.last_scan_finished
        self.window.rescan_if_stale()
        self.wait_until(lambda: self.window.last_scan_finished != finished)
        self.assertEqual(self.errors, [])
        self.assertIn("not connected", self.window.status.text())


class AutoRescanOffTests(WindowTestCase):
    """With "Check the library for changes when I return to the app" off, only Rescan scans."""

    def test_returning_does_not_scan(self):
        APP.processEvents()
        self.window.settings.auto_rescan = False
        self.window.last_scan_finished -= AUTO_RESCAN_SECONDS
        self.window.rescan_if_stale()
        self.window.library_unavailable = True  # not even to look for a reconnected drive
        self.window.rescan_if_stale()
        self.assertIsNone(self.window.index_thread)
        self.window.start_indexing()  # Rescan still works
        self.assertIsNotNone(self.window.index_thread)

    def test_setting_is_saved_from_the_dialog(self):
        from onthisday.ui.dialogs import PreferencesDialog

        def untick_and_save(dialog):
            self.assertTrue(dialog.auto_rescan.isChecked())
            dialog.auto_rescan.setChecked(False)
            return 1

        with patch.object(PreferencesDialog, "exec", untick_and_save), \
                patch.object(self.window.settings_store, "save") as save:
            self.window.show_preferences()
        self.assertFalse(self.window.settings.auto_rescan)
        self.assertFalse(save.call_args.args[0].auto_rescan)
        if self.window.cache_job:
            self.window.cache_job.join(10)


class SettingsButtonTests(WindowTestCase):
    def test_gear_opens_settings_and_follows_the_theme(self):
        from onthisday.ui.dialogs import PreferencesDialog

        button = self.window.settings_button
        self.assertEqual(button.accessibleName(), "Settings")
        self.assertFalse(button.icon().isNull())
        with patch.object(PreferencesDialog, "exec", return_value=0) as shown:
            button.click()
        shown.assert_called_once()
        if self.window.cache_job:
            self.window.cache_job.join(10)
        before = button.icon().cacheKey()
        self.window._theme_changed("dark")
        self.assertNotEqual(button.icon().cacheKey(), before)


class UnpluggedAtLaunchTests(WindowTestCase):
    """The library's drive is not connected when the app starts."""

    unplugged_at_launch = True

    def test_library_comes_back_when_the_drive_does(self):
        APP.processEvents()
        self.wait_until(lambda: self.window.gallery.empty.title_label.text() == "Library folder unavailable")
        self.assertEqual(self.window.root_folder, self.library, "the saved folder must not be forgotten")
        self.assertEqual(self.errors, [])
        self.unplugged.rename(self.library)  # plugged back in
        self.window.rescan_if_stale()  # returning to the app; no ten-minute wait
        self.wait_until(lambda: self.shown() == {"first.jpg"})


class StallLoggingTests(WindowTestCase):
    def pump(self, seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            APP.processEvents()
            time.sleep(0.005)

    def test_a_frozen_window_is_logged_with_what_it_was_doing(self):
        self.window.start_stall_watch()
        self.pump(0.3)  # heartbeats flow, so nothing is reported
        with self.assertLogs("onthisday.core.stallwatch", level="WARNING") as logged:
            time.sleep(0.5)  # the window can't respond
            self.pump(0.3)
        self.assertIn("UI stalled", logged.output[0])
        self.assertIn("page=GalleryPage", logged.output[0])
        self.assertIn("test_a_frozen_window_is_logged", logged.output[0])

    def test_starting_twice_keeps_one_watchdog(self):
        self.window.start_stall_watch()
        first = self.window.stall_watch
        self.window.start_stall_watch()
        self.assertIs(self.window.stall_watch, first)


class RefreshAfterScanTests(WindowTestCase):
    """After a scan the gallery is rebuilt only when something it shows may have changed."""

    def finish_scan(self, **overrides) -> int:
        """Send a finished scan to the window; returns how many times the gallery was refreshed."""
        window = self.window
        scan = {"scan_id": window.active_scan_id, "scanned": 3, "updated": 0, "unchanged": 3, "deleted": 0,
                "errors": 0, "total_indexed": 3, "total_videos": 0, "live_photos": 1}
        window._handle_index_event({"type": "scan_started", **scan})
        with patch.object(window, "refresh_gallery") as refresh, patch.object(window, "start_saving_previews"):
            window._handle_index_event({"type": "scan_complete", **scan, **overrides})
        return refresh.call_count

    def test_nothing_changed_leaves_the_gallery_alone(self):
        self.assertEqual(self.finish_scan(pairs_changed=False), 0)

    def test_a_changed_file_refreshes_the_gallery(self):
        self.assertEqual(self.finish_scan(updated=2, pairs_changed=False), 1)

    def test_a_removed_file_refreshes_the_gallery(self):
        self.assertEqual(self.finish_scan(deleted=1, pairs_changed=False), 1)

    def test_only_the_live_photo_grouping_changing_refreshes_the_gallery(self):
        # Before the fix this was skipped, so a Live Photo and its clip could show apart until a restart.
        self.assertEqual(self.finish_scan(pairs_changed=True), 1)


class SettingsTests(unittest.TestCase):
    def test_missing_folder_is_remembered(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            config = Path(temp) / "config.json"
            config.write_text('{"photo_folder": "/Volumes/Unplugged Drive/Photos"}')
            with patch.object(settings, "CONFIG_FILE", config):
                self.assertEqual(SettingsStore().load().photo_folder, Path("/Volumes/Unplugged Drive/Photos"))

    def test_auto_rescan_defaults_on_and_round_trips(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            app_dir = Path(temp)
            with patch.object(settings, "APP_DIR", app_dir), \
                    patch.object(settings, "CONFIG_FILE", app_dir / "config.json"), \
                    patch.object(settings, "THUMBNAIL_DIR", app_dir / "thumbnails"):
                self.assertTrue(SettingsStore().load().auto_rescan)  # no config yet
                SettingsStore().save(AppSettings(auto_rescan=False))
                self.assertFalse(SettingsStore().load().auto_rescan)


if __name__ == "__main__":
    unittest.main()
