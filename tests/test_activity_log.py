"""Status lines reach the window and the log file, with the time and version."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

import tests  # noqa: F401  keeps the real app data out of reach
from onthisday.core import activity_log
from onthisday.core.constants import VERSION
from onthisday.core.settings import AppSettings, SettingsStore
from onthisday.ui.main_window import MainWindow

APP = QApplication.instance() or QApplication([])
STAMP = r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d "


class ActivityLogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "On This Day.log"
        self.log = activity_log.ActivityLog(self.path).start()
        self.addCleanup(self.log.stop)
        level = logging.getLogger().level
        self.addCleanup(logging.getLogger().setLevel, level)

    def lines(self):
        self.log.stop()
        return self.path.read_text(encoding="utf-8").splitlines()

    def test_status_line_reaches_the_window_and_the_log(self):
        with patch.object(SettingsStore, "load", return_value=AppSettings()):
            window = MainWindow(APP)
        try:
            window.set_status("Indexing cancelled")
            self.assertEqual(window.status.text(), "Indexing cancelled")
        finally:
            window.close()
        line = [line for line in self.lines() if "Indexing cancelled" in line][-1]
        self.assertRegex(line, STAMP)
        self.assertTrue(line.endswith(f" {VERSION}: Indexing cancelled"), line)

    def test_errors_name_their_source_on_every_line(self):
        try:
            raise ValueError("bad file")
        except ValueError:
            logging.getLogger("onthisday.test").exception("Could not read")
        lines = self.lines()
        self.assertIn(f" {VERSION}: ERROR onthisday.test: Could not read", lines[0])
        self.assertTrue(all(line.split(" ")[2] == f"{VERSION}:" for line in lines))
        self.assertIn("ValueError: bad file", lines[-1])

    def test_rolls_over_to_old_log(self):
        self.log.handler.maxBytes = 10
        activity_log.STATUS.info("first line, long enough")
        activity_log.STATUS.info("second")
        self.assertNotIn("first", "\n".join(self.lines()))
        self.assertIn("first", (self.path.parent / "On This Day.old.log").read_text(encoding="utf-8"))

    def test_unwritable_log_is_skipped(self):
        self.log.stop()
        blocker = self.path.parent / "blocker"
        blocker.write_text("")
        log = activity_log.ActivityLog(blocker / "x.log").start()
        try:
            activity_log.STATUS.info("dropped")  # no exception, nothing printed
        finally:
            log.stop()
        self.assertTrue(blocker.is_file())


if __name__ == "__main__":
    unittest.main()
