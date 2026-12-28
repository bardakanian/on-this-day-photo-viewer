"""Show in Finder: the command for each system, and the viewer button and gallery menu item."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests  # noqa: F401  keeps the real app data out of reach
from onthisday.core import media


class RevealCommandTests(unittest.TestCase):
    def test_macos_selects_the_file_in_finder(self):
        path = Path("/Photos/2020/a b.jpg")
        self.assertEqual(media.reveal_command(path, "darwin"), ["open", "-R", str(path)])
        self.assertEqual(media.reveal_label("darwin"), "Show in Finder")

    def test_windows_selects_the_file_in_explorer(self):
        path = Path("/Photos/2020/a b.jpg")
        self.assertEqual(media.reveal_command(path, "win32"), f'explorer /select,"{path}"')
        self.assertEqual(media.reveal_label("win32"), "Show in File Explorer")

    def test_linux_opens_the_folder(self):
        path = Path("/Photos/2020/a.jpg")
        self.assertEqual(media.reveal_command(path, "linux"), ["xdg-open", str(path.parent)])
        self.assertEqual(media.reveal_label("linux"), "Show in Folder")

    def test_missing_file_is_reported_without_running_anything(self):
        with patch.object(media.subprocess, "Popen") as popen:
            success, detail = media.reveal_in_file_manager(Path("/no/such/file.jpg"))
        self.assertFalse(success)
        self.assertIn("can't be found", detail)
        popen.assert_not_called()

    def test_opening_a_missing_file_is_reported_too(self):
        # `open` fails on its own later, where nobody sees it.
        with patch.object(media.subprocess, "Popen") as popen:
            success, detail = media.open_in_default_app(Path("/no/such/file.jpg"))
        self.assertFalse(success)
        self.assertIn("can't be found", detail)
        popen.assert_not_called()

    def test_existing_file_runs_the_command(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.jpg"
            path.write_bytes(b"x")
            with patch.object(media.subprocess, "Popen") as popen:
                self.assertEqual(media.reveal_in_file_manager(path), (True, None))
            popen.assert_called_once()
            self.assertEqual(popen.call_args.args[0], media.reveal_command(path))


if __name__ == "__main__":
    unittest.main()
