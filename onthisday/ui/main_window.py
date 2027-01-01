import logging
import threading
import time
from datetime import date, timedelta
from pathlib import Path

from PySide6.QtCore import QEvent, QFile, QObject, QRect, QRunnable, QSize, QThreadPool, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QCursor, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QMainWindow,
    QMessageBox, QProgressBar, QPushButton, QStackedWidget, QStyle, QVBoxLayout, QWidget,
)

from ..core import activity_log
from ..core.constants import APP_NAME, AUTO_RESCAN_SECONDS, VERSION
from ..core.database import MediaRepository
from ..core.indexer import MediaIndexer
from ..core.media import (FFMPEG_ENABLED, HEIC_ENABLED, is_read_only_folder, missing_file_reason, open_in_default_app,
                          reveal_in_file_manager)
from ..core.metadata import format_file_size
from ..core.models import MediaRecord, VideoRecord, ViewerItem
from ..core.preview_cache import (CacheUsage, cache_usage, delete_previews, discard_previews, previews_needed,
                                  rename_old_previews)
from ..core.progress import Eta, format_duration_words, time_left_text
from ..core.settings import SettingsStore
from ..core.stallwatch import StallWatchdog
from ..core.thumbnail_warmer import in_preview_order, warm_thumbnails
from .dialogs import PreferencesDialog
from .notifications import notify
from .share import show_share_menu
from .pages import GalleryPage, LibraryInsightsPage, VideosPage, ViewerPage
from .theme import ThemeManager
from .widgets.icons import gear_icon

LOGGER = logging.getLogger(__name__)
STATUS_LOG = activity_log.STATUS


class IndexEvents(QObject):
    received = Signal(object)


# Shorter jobs finish while you're still watching, so they don't get a notification.
ANNOUNCE_AFTER_SECONDS = 60


class PreviewEvents(QObject):
    received = Signal(object)


class AnalyticsEvents(QObject):
    received = Signal(object)


class CacheEvents(QObject):
    received = Signal(object)


class AnalyticsLoadTask(QRunnable):
    def __init__(self, repository: MediaRepository, folder: Path, request_id: int, emit):
        super().__init__()
        self.repository = repository
        self.folder = folder
        self.request_id = request_id
        self.emit = emit

    def run(self) -> None:
        try:
            result = self.repository.library_analytics(self.folder)
            event = {"request_id": self.request_id, "folder": self.folder, "result": result}
        except Exception as exc:
            event = {"request_id": self.request_id, "folder": self.folder, "error": exc}
        try:
            self.emit(event)
        except RuntimeError:
            # The window may close while this short database task is finishing.
            pass


class FileEvents(QObject):
    finished = Signal(object, object)  # callback, result


class FileTask(QRunnable):
    """Run `work` off the UI thread (it may wait for a sleeping drive), then `done(result)` on it."""

    def __init__(self, work, done, emit):
        super().__init__()
        self.work = work
        self.done = done
        self.emit = emit

    def run(self) -> None:
        try:
            result = self.work()
        except Exception as exc:
            LOGGER.exception("A file command failed")
            result = (False, str(exc))
        try:
            self.emit(self.done, result)
        except RuntimeError:
            pass


class GalleryEvents(QObject):
    received = Signal(object)


class GalleryLoadTask(QRunnable):
    """Run the date query off the UI thread; it checks every file exists, which is slow on network drives."""

    def __init__(self, repository: MediaRepository, folder: Path, selected_date: date, media_filter: str,
                 request_id: int, emit):
        super().__init__()
        self.repository = repository
        self.folder = folder
        self.selected_date = selected_date
        self.media_filter = media_filter
        self.request_id = request_id
        self.emit = emit

    def run(self) -> None:
        event = {"request_id": self.request_id, "folder": self.folder,
                 "date": self.selected_date, "filter": self.media_filter}
        try:
            # A drive that isn't connected: show what the index knows, with the previews saved earlier.
            event["unavailable"] = not self.folder.is_dir()
            event["read_only"] = is_read_only_folder(self.folder)
            event["records"] = self.repository.matches_for_date(
                self.folder, self.selected_date, self.media_filter, check_files=not event["unavailable"])
        except Exception as exc:
            event["error"] = exc
        try:
            self.emit(event)
        except RuntimeError:
            pass


class MainWindow(QMainWindow):
    def __init__(self, app: QApplication):
        super().__init__()
        self.settings_store = SettingsStore()
        self.settings = self.settings_store.load()
        self.repository = MediaRepository()
        self.theme = ThemeManager(app, self.settings.theme)
        self.current_date = date.today()
        self.media_filter = "All"
        self.index_thread: threading.Thread | None = None
        self.indexer: MediaIndexer | None = None
        self.stop_event = threading.Event()
        self.active_scan_id = 0
        self.pending_index_start = False
        # A scan that was replaced by another changed the index, and nothing has shown that yet.
        self.refresh_after_scan = False
        self.tile_actions = []  # the View menu's tile-size actions, built with the menus
        # Scans started by the app itself (on return) stay quiet about an unplugged drive.
        self.scan_is_automatic = False
        # Starts at launch, so returning to the app re-checks the library only after a real while.
        self.last_scan_finished = time.monotonic()
        self.library_unavailable = False
        self.library_read_only = False
        self.preview_events = PreviewEvents()
        self.preview_events.received.connect(self._handle_preview_event)
        self.preview_stop = threading.Event()
        self.preview_thread: threading.Thread | None = None
        # Counting and deleting saved previews, for Settings.
        self.cache_events = CacheEvents()
        self.cache_events.received.connect(self._handle_cache_event)
        self.cache_stop = threading.Event()
        self.cache_job: threading.Thread | None = None
        self.cache_job_deletes = False
        self.cache_usage: CacheUsage | None = None
        self.indexed_items: int | None = None  # how many items need a preview, counted with the cache
        self.preferences: PreferencesDialog | None = None
        self.restart_previews_after_dialog = False
        self.stall_watch: StallWatchdog | None = None
        self.ready_text = "Ready"  # the status line after a scan, which preview progress is added to
        self.scan_eta = Eta()
        self.scan_expected = 0
        self.preview_eta = Eta()
        self.index_events = IndexEvents()
        self.index_events.received.connect(self._handle_index_event)
        self.analytics_events = AnalyticsEvents()
        self.analytics_events.received.connect(self._handle_analytics_event)
        self.analytics_pool = QThreadPool(self)
        self.analytics_pool.setMaxThreadCount(1)
        self.analytics_request_id = 0
        self.gallery_events = GalleryEvents()
        self.gallery_events.received.connect(self._handle_gallery_event)
        self.gallery_pool = QThreadPool(self)
        self.gallery_pool.setMaxThreadCount(1)
        self.file_events = FileEvents()
        self.file_events.finished.connect(self._file_task_finished)
        self.file_pool = QThreadPool(self)
        self.file_pool.setMaxThreadCount(1)
        self.gallery_request_id = 0

        self.setWindowTitle(f"{APP_NAME} {VERSION}")
        self.setMinimumSize(900, 620)
        self.resize(1240, 840)
        self._build_ui()
        self._build_menus()
        self.closed = False
        QTimer.singleShot(0, self._startup)

    @property
    def root_folder(self) -> Path | None:
        return self.settings.photo_folder

    def _build_ui(self) -> None:
        root = QWidget()
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        self.setCentralWidget(root)

        toolbar = QFrame()
        toolbar.setProperty("role", "toolbar")
        self.toolbar = toolbar
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(18, 10, 18, 10)
        toolbar_layout.setSpacing(8)
        self.folder_button = QPushButton("Choose Folder")
        self.folder_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_DirOpenIcon))
        self.folder_button.clicked.connect(self.choose_folder)
        toolbar_layout.addWidget(self.folder_button)
        self.rescan_button = QPushButton("Rescan")
        self.rescan_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload))
        self.rescan_button.clicked.connect(self.start_indexing)
        toolbar_layout.addWidget(self.rescan_button)
        self.insights_button = QPushButton("Library Insights")
        self.insights_button.clicked.connect(self.show_insights)
        toolbar_layout.addWidget(self.insights_button)
        toolbar_layout.addStretch()
        self.date_navigation = QWidget()
        date_layout = QHBoxLayout(self.date_navigation)
        date_layout.setContentsMargins(0, 0, 0, 0)
        date_layout.setSpacing(8)
        previous = QPushButton()
        previous.setAccessibleName("Previous day")
        previous.setToolTip("Previous day")
        previous.setProperty("compact", True)
        previous.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowBack))
        previous.clicked.connect(lambda: self.change_day(-1))
        date_layout.addWidget(previous)
        today = QPushButton("Today")
        today.setProperty("variant", "ghost")
        today.clicked.connect(self.go_today)
        date_layout.addWidget(today)
        following = QPushButton()
        following.setAccessibleName("Next day")
        following.setToolTip("Next day")
        following.setProperty("compact", True)
        following.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowForward))
        following.clicked.connect(lambda: self.change_day(1))
        date_layout.addWidget(following)
        self.filter_box = QComboBox()
        self.filter_box.addItems(["All", "Photos", "Videos"])
        self.filter_box.setAccessibleName("Media type")
        self.filter_box.currentTextChanged.connect(self._filter_changed)
        date_layout.addSpacing(6)
        date_layout.addWidget(self.filter_box)
        toolbar_layout.addWidget(self.date_navigation)
        self.settings_button = QPushButton()
        self.settings_button.setAccessibleName("Settings")
        self.settings_button.setToolTip("Settings")
        self.settings_button.setProperty("compact", True)
        self.settings_button.setIcon(gear_icon(self.theme.colors.text))
        self.settings_button.clicked.connect(self.show_preferences)
        toolbar_layout.addSpacing(6)
        toolbar_layout.addWidget(self.settings_button)
        root_layout.addWidget(toolbar)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(3)
        self.progress.hide()
        root_layout.addWidget(self.progress)
        self.stack = QStackedWidget()
        self.gallery = GalleryPage()
        self.gallery.choose_folder_requested.connect(self.choose_folder)
        self.gallery.open_requested.connect(self._open_from_gallery)
        self.gallery.delete_requested.connect(self.delete_media)
        self.gallery.reveal_requested.connect(lambda record: self.reveal_media(record.path))
        self.gallery.share_requested.connect(lambda record: self.share_media(record.path, self.gallery.grid.viewport()))
        self.gallery.set_theme_colors(self.theme.colors)
        self.gallery.set_preview_quality(self.settings.preview_edge)
        self.gallery.set_tile_size(self.settings.tile_size)
        self.gallery.tile_size_changed.connect(self._tile_size_changed)
        self.videos = VideosPage()
        self.videos.back_requested.connect(lambda: self.stack.setCurrentWidget(self.gallery))
        self.videos.refresh_requested.connect(self._load_videos)
        self.videos.open_requested.connect(self._open_from_videos)
        self.videos.reveal_requested.connect(lambda row: self.reveal_media(row.path))
        self.videos.share_requested.connect(lambda row: self.share_media(row.path, self.videos.table.viewport()))
        self.insights = LibraryInsightsPage(self.theme.colors)
        self.insights.back_requested.connect(self.show_gallery)
        self.insights.choose_folder_requested.connect(self.choose_folder)
        self.insights.rescan_requested.connect(self.start_indexing)
        self.insights.retry_requested.connect(self._load_insights)
        self.theme.changed.connect(self._theme_changed)
        self.stack.addWidget(self.gallery)
        self.stack.addWidget(self.videos)
        self.stack.addWidget(self.insights)
        self.viewer = ViewerPage()
        self.viewer.preview_edge = self.settings.preview_edge
        self.viewer.closed.connect(self._close_viewer)
        self.viewer.open_externally_requested.connect(lambda item: self.open_media(item.path))
        self.viewer.trash_requested.connect(self._trash_from_viewer)
        self.viewer.reveal_requested.connect(lambda item: self.reveal_media(item.path))
        self.viewer.share_requested.connect(
            lambda item: self.share_media(item.path, self.viewer.share_button, self.viewer.share_button.rect()))
        self.stack.addWidget(self.viewer)
        self._viewer_return: QWidget | None = None
        self.stack.currentChanged.connect(self._page_changed)
        root_layout.addWidget(self.stack, 1)
        self.status = QLabel("Ready")
        self.status.setProperty("muted", True)
        self.statusBar().addWidget(self.status, 1)
        self.folder_status = QLabel("No folder selected")
        self.folder_status.setProperty("subtle", True)
        self.folder_status.setMaximumWidth(440)
        self.statusBar().addPermanentWidget(self.folder_status)
        self._apply_time_format()

    def _build_menus(self) -> None:
        file_menu = self.menuBar().addMenu("File")
        choose = QAction("Choose Media Folder…", self, shortcut=QKeySequence("Ctrl+O"))
        choose.triggered.connect(self.choose_folder)
        file_menu.addAction(choose)
        rescan = QAction("Rescan Library", self, shortcut=QKeySequence("Ctrl+R"))
        rescan.triggered.connect(self.start_indexing)
        file_menu.addAction(rescan)
        file_menu.addSeparator()
        close = QAction("Close Window", self, shortcut=QKeySequence.StandardKey.Close)
        close.triggered.connect(self.close)
        file_menu.addAction(close)

        view_menu = self.menuBar().addMenu("View")
        previous = QAction("Previous Day", self, shortcut=QKeySequence("Ctrl+Left"))
        previous.triggered.connect(lambda: self.change_day(-1))
        view_menu.addAction(previous)
        following = QAction("Next Day", self, shortcut=QKeySequence("Ctrl+Right"))
        following.triggered.connect(lambda: self.change_day(1))
        view_menu.addAction(following)
        today = QAction("Go to Today", self, shortcut=QKeySequence("Ctrl+T"))
        today.triggered.connect(self.go_today)
        view_menu.addAction(today)
        view_menu.addSeparator()
        videos = QAction("Video Library", self, shortcut=QKeySequence("Ctrl+Shift+V"))
        videos.triggered.connect(self.show_videos)
        view_menu.addAction(videos)
        insights = QAction("Library Insights", self, shortcut=QKeySequence("Ctrl+Shift+I"))
        insights.triggered.connect(self.show_insights)
        view_menu.addAction(insights)
        view_menu.addSeparator()
        # The viewer zooms the photo with the same keys, so these are turned off while it is open;
        # a disabled action leaves the shortcut to the viewer instead of both swallowing it.
        self.tile_actions = []
        for title, keys, slot in (("Larger Tiles", "Ctrl+=", self.gallery.grid.zoom_in),
                                  ("Smaller Tiles", "Ctrl+-", self.gallery.grid.zoom_out),
                                  ("Default Tile Size", "Ctrl+0", self.gallery.grid.reset_zoom)):
            action = QAction(title, self, shortcut=QKeySequence(keys))
            action.triggered.connect(slot)
            view_menu.addAction(action)
            self.tile_actions.append(action)
        view_menu.addSeparator()
        search = QAction("Search Videos", self, shortcut=QKeySequence.StandardKey.Find)
        search.triggered.connect(self.focus_search)
        view_menu.addAction(search)

        app_menu = self.menuBar().addMenu("Settings")
        preferences = QAction("Settings…", self, shortcut=QKeySequence("Ctrl+,"))
        preferences.triggered.connect(self.show_preferences)
        app_menu.addAction(preferences)

    def _startup(self) -> None:
        if self.closed:
            return  # closed before it got going: don't start work nothing would stop
        if self.root_folder:
            self.folder_status.setText(str(self.root_folder))
            self.folder_status.setToolTip(str(self.root_folder))
            self.folder_button.setText("Change Folder")
        self.refresh_gallery()
        if self.root_folder:
            self._load_insights()
            self.start_saving_previews()  # carry on from last time; there's no scan at launch to start it
        missing = []
        if not HEIC_ENABLED:
            missing.append("HEIC image support")
        if not FFMPEG_ENABLED:
            missing.append("video thumbnails and embedded dates")
        if missing:
            self.set_status("Optional support unavailable: " + ", ".join(missing))

    def choose_folder(self) -> None:
        initial = str(self.root_folder or Path.home())
        selected = QFileDialog.getExistingDirectory(self, "Choose Photo and Video Folder", initial)
        if not selected:
            return
        folder = Path(selected)
        if not folder.is_dir():
            self._error("Folder unavailable", "The selected folder could not be opened.")
            return
        self.stop_event.set()
        self.stop_saving_previews()
        self.settings.photo_folder = folder
        try:
            self.settings_store.save(self.settings)
        except OSError:
            LOGGER.exception("Could not save selected media folder")
            self._error("Settings could not be saved", "Your folder selection will work for this session but may not be remembered.")
        self.current_date = date.today()
        self.folder_status.setText(str(folder))
        self.folder_status.setToolTip(str(folder))
        self.folder_button.setText("Change Folder")
        # Nothing from the previous folder stays on screen: the scan below only reloads what it changes.
        if self.stack.currentWidget() is self.viewer:
            self.stack.setCurrentWidget(self.gallery)
        elif self.stack.currentWidget() is self.videos:
            self._load_videos()
        self.refresh_gallery()
        self._load_insights()
        self.start_indexing()

    def start_indexing(self, *_signal_args, automatic: bool = False) -> None:
        if self.root_folder is None:
            if not automatic:
                self.choose_folder()
            return
        if self.index_thread and self.index_thread.is_alive():
            if automatic:
                return  # the running scan will find the same changes
            self.pending_index_start = True
            self.stop_event.set()
            self.set_status("Stopping the current scan…")
            QTimer.singleShot(80, self.start_indexing)
            return
        self.pending_index_start = False
        self.scan_is_automatic = automatic
        self.stop_saving_previews()  # restarted when the scan finishes, with its results
        self.active_scan_id += 1
        self.stop_event = threading.Event()
        self.indexer = MediaIndexer(self.root_folder, self.stop_event, self.active_scan_id,
                                    self.index_events.received.emit, self.settings.preview_edge)
        self.index_thread = threading.Thread(target=self.indexer.run, daemon=True, name="media-indexer")
        self.index_thread.start()

    def _handle_index_event(self, event: dict) -> None:
        event_type = event.get("type")
        if event_type in {"scan_cancelled", "scan_error"}:
            self.refresh_after_scan = True  # it may have written some of what it read before it stopped
        elif event_type == "scan_complete" and (event["updated"] or event["deleted"] or event.get("pairs_changed")):
            self.refresh_after_scan = True
        if event.get("scan_id") != self.active_scan_id:
            return
        if event_type == "scan_started":
            self.scan_eta = Eta()
            self.scan_expected = event.get("expected", 0)
            self._show_progress(0, self.scan_expected)
            self.rescan_button.setEnabled(False)
            self.set_status("Scanning library…")
        elif event_type == "scan_progress":
            scanned = event["scanned"]
            # New files can push the count past the last scan's; then the total is unknown again.
            total = self.scan_expected if scanned <= self.scan_expected else 0
            self._show_progress(scanned, total)
            if total:
                position = f"{scanned:,} of about {total:,} checked  ·  {time_left_text(self.scan_eta.remaining(scanned, total))}"
            elif self.scan_expected:
                position = f"{scanned:,} checked  ·  more files than last time, so almost done"
            else:
                position = f"{scanned:,} checked  ·  first scan, so the total isn't known yet"
            self.set_status(f"Scanning  ·  {position}  ·  {event['updated']:,} new or changed", log=False)
        elif event_type in {"scan_complete", "scan_cancelled", "scan_error"}:
            self.progress.hide()
            self.last_scan_finished = time.monotonic()
            if self.pending_index_start:
                self.set_status("Starting requested scan…")
                return
            self.rescan_button.setEnabled(True)
            if event_type == "scan_complete":
                took = format_duration_words(self.scan_eta.elapsed())
                self.ready_text = (
                    f"Library ready  ·  {event['total_indexed']:,} items  ·  {event['updated']:,} updated  ·  "
                    f"{event['deleted']:,} removed  ·  scan finished in {took}"
                )
                self.set_status(self.ready_text)
                self._announce_if_long(self.scan_eta, "Scan finished",
                                       f"{event['total_indexed']:,} items checked in {took}  ·  "
                                       f"{event['updated']:,} new or changed, {event['deleted']:,} removed")
                self.start_saving_previews()
                if self.refresh_after_scan or self.library_unavailable:
                    # Rebuilding unchanged pages would only flicker and reload thumbnails. A change in
                    # which files are grouped as Live Photos does change what's shown.
                    self._show_index_changes()
            elif event_type == "scan_cancelled":
                self.set_status("Indexing cancelled")
            else:
                if not self.library_unavailable:
                    # Most likely the drive went away: the gallery finds out, and switches to saved previews.
                    self._show_index_changes()
                LOGGER.error("Indexing failed: %s", event.get("message", "Unknown error"))
                if self.scan_is_automatic:
                    self.set_status("Library drive not connected  ·  showing saved previews until it's back")
                else:
                    self.set_status("Indexing failed")
                    self._error("Unable to index the library", "The folder may be unavailable or contain files that cannot be read. Details were written to the application log.")

    def _show_index_changes(self) -> None:
        self.refresh_after_scan = False
        self.refresh_gallery()
        if self.stack.currentWidget() is self.videos:
            self._load_videos()
        self._load_insights()

    def refresh_gallery(self) -> None:
        self.gallery_request_id += 1
        folder = self.root_folder
        if folder is None:
            self.gallery.show_records([], self.current_date, self.media_filter, None)
            return
        # Only the latest request matters; drop any queued ones when clicking through days.
        self.gallery_pool.clear()
        self.gallery_pool.start(GalleryLoadTask(
            self.repository, folder, self.current_date, self.media_filter,
            self.gallery_request_id, self.gallery_events.received.emit,
        ))

    def _handle_gallery_event(self, event: dict) -> None:
        if event.get("request_id") != self.gallery_request_id or event.get("folder") != self.root_folder:
            return
        self.library_unavailable = bool(event.get("unavailable"))
        self.library_read_only = bool(event.get("read_only"))
        self.videos.set_offline(self.library_unavailable)
        self._tell_viewer_about_the_drive()
        records = event.get("records", [])
        if "error" in event:
            LOGGER.error("Could not query gallery records: %s", event["error"])
            self._error("Unable to load your library", "The media index could not be read. Try rescanning the library.")
        self.gallery.show_records(records, event["date"], event["filter"], event["folder"],
                                  offline=self.library_unavailable, read_only=self.library_read_only)

    def _tell_viewer_about_the_drive(self) -> None:
        """Keep an open viewer in step when the library's drive is disconnected or comes back."""
        viewer = self.viewer
        if self.stack.currentWidget() is not viewer:
            return  # it's told when it opens
        changed = viewer.offline != self.library_unavailable
        viewer.set_offline(self.library_unavailable, self.library_read_only)
        if changed:
            viewer.go_to(viewer.index)  # show the original again, or its saved preview

    def _filter_changed(self, value: str) -> None:
        self.media_filter = value
        self.refresh_gallery()

    def _apply_time_format(self) -> None:
        self.gallery.set_time_format(self.settings.time_format)
        self.videos.set_time_format(self.settings.time_format)
        self.viewer.set_time_format(self.settings.time_format)

    def _tile_size_changed(self, size: int) -> None:
        if size == self.settings.tile_size:
            return
        self.settings.tile_size = size
        try:
            self.settings_store.save(self.settings)
        except OSError:
            LOGGER.exception("Could not save the gallery tile size")

    def _theme_changed(self, _preference: str) -> None:
        self.insights.set_theme_colors(self.theme.colors)
        self.gallery.set_theme_colors(self.theme.colors)
        self.settings_button.setIcon(gear_icon(self.theme.colors.text))

    def _page_changed(self, index: int) -> None:
        page = self.stack.widget(index)
        for action in self.tile_actions:
            action.setEnabled(page is self.gallery)
        self.date_navigation.setVisible(page is self.gallery)
        self.toolbar.setVisible(page is not self.viewer)
        if page is not self.viewer:
            # However the viewer was left (Esc, a menu shortcut, a new folder), stop playback.
            self.viewer.stop()

    def _open_viewer(self, items: list[ViewerItem], index: int) -> None:
        if not items:
            return
        current = self.stack.currentWidget()
        if current is not self.viewer:
            self._viewer_return = current
        self.stack.setCurrentWidget(self.viewer)
        self.viewer.set_offline(self.library_unavailable, self.library_read_only)
        self.viewer.show_items(items, index)

    def _open_from_gallery(self, record: MediaRecord) -> None:
        records = self.gallery.records
        try:
            index = records.index(record)
        except ValueError:
            records, index = [record], 0
        self._open_viewer([ViewerItem.from_media(item) for item in records], index)

    def _open_from_videos(self, rows: list[VideoRecord], index: int) -> None:
        self._open_viewer([ViewerItem.from_video(row) for row in rows], index)

    def _close_viewer(self) -> None:
        # The page we came from was never rebuilt, so its scroll position is unchanged.
        self.stack.setCurrentWidget(self._viewer_return or self.gallery)

    def _trash_from_viewer(self, item: ViewerItem) -> None:
        if self.delete_media(item):
            self.viewer.remove_current()
            if self._viewer_return is self.videos:
                self._load_videos()
        else:
            # Cancelled or failed: the viewer stopped the video to release the file, so reload it.
            self.viewer.go_to(self.viewer.index)

    def change_day(self, amount: int) -> None:
        self.current_date += timedelta(days=amount)
        self.stack.setCurrentWidget(self.gallery)
        self.refresh_gallery()

    def go_today(self) -> None:
        self.current_date = date.today()
        self.stack.setCurrentWidget(self.gallery)
        self.refresh_gallery()

    def show_videos(self) -> None:
        if self.root_folder is None:
            QMessageBox.information(self, "Choose a media folder", "Choose a media folder before opening the video library.")
            return
        self._load_videos()
        self.stack.setCurrentWidget(self.videos)

    def show_gallery(self) -> None:
        self.stack.setCurrentWidget(self.gallery)

    def show_insights(self) -> None:
        self.stack.setCurrentWidget(self.insights)
        self._load_insights()

    def _load_insights(self) -> None:
        self.analytics_request_id += 1
        request_id = self.analytics_request_id
        folder = self.root_folder
        if folder is None:
            self.insights.show_no_folder()
            return
        self.insights.show_loading()
        self.analytics_pool.clear()
        self.analytics_pool.start(
            AnalyticsLoadTask(self.repository, folder, request_id, self.analytics_events.received.emit)
        )

    def _handle_analytics_event(self, event: dict) -> None:
        if event.get("request_id") != self.analytics_request_id or event.get("folder") != self.root_folder:
            return
        if "error" in event:
            LOGGER.error("Could not load Library Insights: %s", event["error"])
            self.insights.show_error()
            return
        self.insights.set_result(event["result"])

    def _load_videos(self) -> None:
        if not self.root_folder:
            self.videos.set_records([])
            return
        try:
            self.videos.set_records(self.repository.all_videos(self.root_folder))
        except Exception:
            LOGGER.exception("Could not query video records")
            self._error("Unable to load videos", "The video index could not be read. Try rescanning the library.")

    def focus_search(self) -> None:
        self.show_videos()
        if self.stack.currentWidget() is self.videos:
            self.videos.search.setFocus()
            self.videos.search.selectAll()

    def _file_task_finished(self, done, result) -> None:
        # A method, not a plain function: Qt then always runs it on this window's (the UI) thread.
        done(result)

    def _run_file_task(self, work, done) -> None:
        self.file_pool.start(FileTask(work, done, self.file_events.finished.emit))

    def _run_file_command(self, command, title: str) -> None:
        def done(result: tuple[bool, str | None]) -> None:
            success, detail = result
            if not success:
                self._error(title, "The file may have moved, its drive may be disconnected, or you may not have "
                            "permission to access it.\n\n" + (detail or ""))

        self._run_file_task(command, done)

    def open_media(self, path: Path) -> None:
        self._run_file_command(lambda: open_in_default_app(path), "Unable to open file")

    def reveal_media(self, path: Path) -> None:
        self._run_file_command(lambda: reveal_in_file_manager(path), "Unable to show file")

    def share_media(self, path: Path, anchor: QWidget, rect: QRect | None = None) -> None:
        """Show the macOS share menu at `rect` in `anchor`, or at the mouse pointer (after a right-click)."""
        if rect is None:
            rect = QRect(anchor.mapFromGlobal(QCursor.pos()), QSize(1, 1))

        def check() -> tuple[bool, str | None]:
            return (True, None) if path.exists() else (False, missing_file_reason(path))

        def done(result: tuple[bool, str | None]) -> None:
            # Checking can take a while on a sleeping drive: by now another page or photo may be showing.
            if not anchor.isVisible():
                return
            if self.stack.currentWidget() is self.viewer:
                item = self.viewer.current_item
                if item is None or item.path != path:
                    return
            success, detail = result
            if success:
                success, detail = show_share_menu([path], anchor, rect)
            if not success:
                self._error("Unable to share file",
                            "The file may have moved or its drive may be disconnected.\n\n" + (detail or ""))

        self._run_file_task(check, done)

    def delete_media(self, record: MediaRecord | ViewerItem) -> bool:
        """Ask, then move one item to Trash. Returns True if it was moved."""
        folder = self.root_folder
        if folder is None:
            return False
        try:
            record.path.resolve().relative_to(folder.resolve())
        except (OSError, ValueError):
            self._error("Unable to move file", "This file is outside the selected media folder.")
            return False

        kind = "video" if record.is_video else "Live Photo" if record.is_live else "photo"
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle(f"Move {kind} to Trash?")
        dialog.setText(f"Move “{record.path.name}” to Trash?")
        live_note = " Its Live Photo video is moved too." if record.is_live else ""
        dialog.setInformativeText("This removes the original file from your media library."
                                  f"{live_note} You can recover it from Trash.")
        move_button = dialog.addButton("Move to Trash", QMessageBox.ButtonRole.DestructiveRole)
        dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        dialog.exec()
        if dialog.clickedButton() is not move_button:
            return False

        if not QFile.moveToTrash(str(record.path)):
            self._error("Unable to move file", "The file could not be moved to Trash. Check that it still exists and that you have permission to change it.")
            return False
        clip = record.live_video if record.is_live else None
        clip_moved = clip is not None and QFile.moveToTrash(str(clip))
        try:
            # Removing the photo alone unpairs its clip, which then shows as a video of its own.
            self.repository.remove(folder, record.path)
            if clip_moved:
                self.repository.remove(folder, clip)
            self._run_file_task(lambda: discard_previews(record.path, record.file_size, record.modified_ns),
                                lambda _result: None)
        except Exception:
            LOGGER.exception("Media moved to Trash, but its index record could not be removed")
        if clip is not None and not clip_moved:
            self._error("Live Photo video not moved",
                        f"“{record.path.name}” was moved to Trash, but its Live Photo video “{clip.name}” "
                        "could not be. It now shows as a video of its own.")
        self.set_status(f"Moved {record.path.name} to Trash")
        self.refresh_gallery()
        self._load_insights()
        return True

    # Saved previews ------------------------------------------------------------

    def start_saving_previews(self) -> None:
        """Save a preview of every indexed item in the background, soonest calendar days first."""
        folder = self.root_folder
        if folder is None or not self.settings.save_previews:
            return
        self.stop_saving_previews()
        stop = self.preview_stop = threading.Event()
        self.preview_eta = Eta()
        repository, emit = self.repository, self.preview_events.received.emit
        edge = self.settings.preview_edge

        def run():
            try:
                rename_old_previews()
                items = in_preview_order(repository.preview_items(folder), date.today())
                result = warm_thumbnails(items, folder, stop,
                                         lambda done, missing: emit({"stop": stop, "done": done, "missing": missing}),
                                         edge=edge)
                emit({"stop": stop, "result": result})
            except Exception:  # includes the window closing while a progress event was being sent
                LOGGER.exception("Saving previews stopped")

        self.preview_thread = threading.Thread(target=run, daemon=True, name="preview-saver")
        self.preview_thread.start()

    def stop_saving_previews(self) -> None:
        self.preview_stop.set()

    def _handle_preview_event(self, event: dict) -> None:
        if event["stop"].is_set() or self.scan_running():
            return  # from a run that was stopped, or a scan is showing its own progress
        if "result" in event:
            result = event["result"]
            self.progress.hide()
            if result.created:
                LOGGER.info("Saved %d previews (%d unreadable)", result.created, result.failed)
            if result.missing and not result.stopped:
                took = format_duration_words(self.preview_eta.elapsed())
                self.ready_text = self.ready_text.split("  ·  all previews saved")[0]
                self.ready_text += f"  ·  all previews saved ({result.created:,} new, in {took})"
                self._announce_if_long(self.preview_eta, "Previews saved",
                                       f"{result.created:,} previews saved in {took}. The library can now be "
                                       "browsed while its drive is disconnected.")
            self.set_status(self.ready_text)
        elif event["missing"]:
            done, missing = event["done"], event["missing"]
            self._show_progress(done, missing)
            left = time_left_text(self.preview_eta.remaining(done, missing))
            self.set_status(f"{self.ready_text}  ·  saving previews {done:,} of {missing:,}  ·  {left}", log=False)

    def _show_progress(self, done: int, total: int) -> None:
        """The thin bar under the toolbar: filling up when the total is known, moving when it isn't."""
        self.progress.setRange(0, total)
        if total:
            self.progress.setValue(min(done, total))
        self.progress.show()

    def _announce_if_long(self, eta: Eta, title: str, message: str) -> None:
        """For jobs long enough that you've likely looked away: a system notification, and if you've
        switched to another app, a bounce of the Dock icon (a flash of the taskbar button on Windows)."""
        if eta.elapsed() < ANNOUNCE_AFTER_SECONDS:
            return
        notify(title, message)
        if not self.isActiveWindow():
            QApplication.alert(self)

    def scan_running(self) -> bool:
        return bool(self.index_thread and self.index_thread.is_alive())

    def saving_previews(self) -> bool:
        return bool(self.preview_thread and self.preview_thread.is_alive() and not self.preview_stop.is_set())

    # Slow-event logging --------------------------------------------------------

    def start_stall_watch(self) -> None:
        """Log (with where the window was stuck) every time it stops responding for a moment."""
        if self.stall_watch is not None:
            return
        self.stall_watch = StallWatchdog(threading.get_ident())
        self.stall_timer = QTimer(self)
        self.stall_timer.setInterval(50)
        self.stall_timer.timeout.connect(lambda: self.stall_watch.beat(self._activity()))
        self.stall_timer.start()
        self.stall_watch.start()

    def _activity(self) -> str:
        """What the app is doing right now, for the stall log. Cheap: it runs 20 times a second."""
        page = type(self.stack.currentWidget()).__name__
        return (f"page={page}  scan={'running' if self.scan_running() else 'idle'}"
                f"  previews={'saving' if self.saving_previews() else 'idle'}")

    def show_preferences(self) -> None:
        dialog = PreferencesDialog(self.settings.theme, self.settings.save_previews, self.settings.time_format, self,
                                   auto_rescan=self.settings.auto_rescan,
                                   preview_quality=self.settings.preview_quality)
        dialog.delete_previews_requested.connect(lambda: self._confirm_delete_previews(dialog))
        dialog.open_videos_requested.connect(self.show_videos)
        self.preferences = dialog
        if self.deleting_previews():
            dialog.set_cache_usage(None, deleting=True)
        else:
            self.cache_usage = None
            self._start_cache_job(count_only=True)
        try:
            accepted = dialog.exec()
        finally:
            self.preferences = None
        if accepted:
            self.settings.theme = dialog.selected_theme
            self.theme.apply(self.settings.theme)
            self.settings.time_format = dialog.selected_time_format
            self._apply_time_format()
            self.settings.auto_rescan = dialog.selected_auto_rescan
            if dialog.selected_preview_quality != self.settings.preview_quality:
                self.settings.preview_quality = dialog.selected_preview_quality
                self.gallery.set_preview_quality(self.settings.preview_edge)
                self.viewer.preview_edge = self.settings.preview_edge
                if self.indexer is not None:
                    self.indexer.preview_edge = self.settings.preview_edge  # a running scan tidies up by it
                self.start_saving_previews()  # the previews already saved are the other size
            if dialog.selected_save_previews != self.settings.save_previews:
                self.settings.save_previews = dialog.selected_save_previews
                if self.settings.save_previews:
                    self.start_saving_previews()
                else:
                    self.stop_saving_previews()
                    self.set_status(self.ready_text or self.status.text(), log=False)
                    self._offer_to_delete_previews()
            try:
                self.settings_store.save(self.settings)
            except OSError:
                LOGGER.exception("Could not save preferences")
                self._error("Settings could not be saved", "Your changes apply for this session but may not be remembered.")
        if self.restart_previews_after_dialog:  # previews were deleted while Settings was open
            self.restart_previews_after_dialog = False
            self.start_saving_previews()  # does nothing when saving previews is off

    # Freeing the space saved previews take ---------------------------------------

    def deleting_previews(self) -> bool:
        return bool(self.cache_job_deletes and self.cache_job and self.cache_job.is_alive())

    def _start_cache_job(self, count_only: bool) -> None:
        """Count (or delete) the saved previews off the UI thread; the result arrives as a cache event."""
        if self.deleting_previews():
            return
        stop = self.cache_stop = threading.Event()
        emit = self.cache_events.received.emit
        repository, folder = self.repository, self.root_folder

        def counted() -> dict:
            # How many previews the library needs, so Settings can say what they will grow to.
            indexed = previews_needed(repository.preview_items(folder)) if folder is not None else None
            return {"stop": stop, "usage": cache_usage(), "indexed": indexed}

        def run():
            try:
                if count_only:
                    emit(counted())
                else:
                    emit({"stop": stop, "freed": delete_previews(stop)})
                    emit(counted())
            except Exception:
                LOGGER.exception("Could not %s saved previews", "count" if count_only else "delete")
                emit({"stop": stop, "failed": not count_only})

        self.cache_job = threading.Thread(target=run, daemon=True, name="preview-cache")
        self.cache_job_deletes = not count_only
        self.cache_job.start()

    def _handle_cache_event(self, event: dict) -> None:
        if event["stop"].is_set():
            return  # an out-of-date count, or the window is closing
        if "usage" in event:
            self.cache_usage = event["usage"]
            self.indexed_items = event.get("indexed")
            if self.preferences is not None:
                self.preferences.set_cache_usage(self.cache_usage, indexed=self.indexed_items)
        elif "freed" in event:
            freed = event["freed"]
            LOGGER.info("Deleted %d saved previews (%d bytes)", freed.files, freed.size)
            self.set_status(f"{self.ready_text}  ·  deleted saved previews, {format_file_size(freed.size)} freed")
            # Remake them if they're still wanted, once Settings is closed (its checkbox may change that).
            if self.preferences is None:
                self.start_saving_previews()
            else:
                self.restart_previews_after_dialog = True
        elif event.get("failed"):
            if self.preferences is not None:
                self.preferences.set_cache_usage(self.cache_usage, indexed=self.indexed_items)
            self._error("Previews not deleted", "The saved previews could not be deleted. See the log for details.")

    def _delete_previews_text(self) -> str:
        if self.library_unavailable:
            return ("The library's drive isn't connected, so the gallery will show no pictures until it is. "
                    "Previews are saved again once the drive is back.")
        if self.settings.save_previews:
            return ("They're saved again in the background, which takes a while for a large library. Until "
                    "then, the gallery can't show the library while its drive is disconnected.")
        return ("Without them, the gallery can't show the library while its drive is disconnected, and "
                "photos load more slowly as you scroll.")

    def _confirm_delete_previews(self, parent: QWidget) -> None:
        usage = self.cache_usage
        if usage is None or not usage.files or self.deleting_previews():
            return
        dialog = QMessageBox(parent)
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle("Delete saved previews?")
        dialog.setText(f"Delete all saved previews ({format_file_size(usage.size)})?")
        dialog.setInformativeText(self._delete_previews_text() + " Your photos and videos aren't touched.")
        delete_button = dialog.addButton("Delete Previews", QMessageBox.ButtonRole.DestructiveRole)
        dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        dialog.exec()
        if dialog.clickedButton() is delete_button:
            self._delete_previews()

    def _offer_to_delete_previews(self) -> None:
        """Turning previews off only stops new ones; offer to free the space the saved ones take."""
        usage = self.cache_usage
        if usage is None or not usage.files or self.deleting_previews():
            return
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setWindowTitle("Delete saved previews?")
        dialog.setText(f"Also delete the previews already saved ({format_file_size(usage.size)})?")
        dialog.setInformativeText(self._delete_previews_text() + " Your photos and videos aren't touched.")
        delete_button = dialog.addButton("Delete Previews", QMessageBox.ButtonRole.DestructiveRole)
        keep_button = dialog.addButton("Keep Them", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(keep_button)
        dialog.exec()
        if dialog.clickedButton() is delete_button:
            self._delete_previews()

    def _delete_previews(self) -> None:
        # Stop saving first, so the saver isn't remaking what is being deleted.
        self.stop_saving_previews()
        self.cache_stop.set()  # a count still running is out of date
        if self.preferences is not None:
            self.preferences.set_cache_usage(None, deleting=True)
        self._start_cache_job(count_only=False)

    def set_status(self, text: str, log: bool = True) -> None:
        """Show text in the status bar and copy it to the application log.

        Progress ticks pass log=False: their stage and result are logged instead."""
        self.status.setText(text)
        if log:
            STATUS_LOG.info(text)

    def _error(self, title: str, message: str) -> None:
        STATUS_LOG.error("%s: %s", title, message)
        QMessageBox.critical(self, title, message)

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self.rescan_if_stale()
        super().changeEvent(event)

    def rescan_if_stale(self) -> None:
        """Re-check the library when returning to the app, at most every AUTO_RESCAN_SECONDS."""
        if not self.settings.auto_rescan:
            return  # turned off in Settings: only Rescan checks the library
        # While the library is unavailable, every return checks whether its drive is back. The check
        # runs on the scan's thread, since a disconnected network share can take a while to answer.
        if self.library_unavailable or time.monotonic() - self.last_scan_finished >= AUTO_RESCAN_SECONDS:
            self.start_indexing(automatic=True)

    def closeEvent(self, event: QCloseEvent) -> None:
        self.closed = True
        if self.stall_watch is not None:
            self.stall_timer.stop()
            self.stall_watch.stop()
        self.stop_event.set()
        self.stop_saving_previews()
        self.cache_stop.set()
        self.analytics_pool.clear()
        self.gallery_pool.clear()
        self.file_pool.clear()
        self.gallery.shutdown()
        self.viewer.shutdown()
        event.accept()
