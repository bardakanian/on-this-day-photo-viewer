from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QLabel, QPushButton, QStackedWidget, QTableView, QVBoxLayout, QWidget,
)

from ...core.media import reveal_label
from ...core.models import VideoRecord
from ...core.timeformat import DEFAULT_TIME_FORMAT, format_time
from ..share import SHARE_LABEL, share_available
from ..widgets.common import EmptyState, PageHeader, SearchBox


SORT_ROLE = Qt.ItemDataRole.UserRole + 1
CAPTURED_COLUMN = 2


class VideoTableModel(QAbstractTableModel):
    headers = ("Name", "Type", "Captured", "Location")

    def __init__(self, rows: list[VideoRecord] | None = None, parent=None):
        super().__init__(parent)
        self.rows = rows or []
        self.time_format = DEFAULT_TIME_FORMAT

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.headers[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.rows):
            return None
        record = self.rows[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            values = (
                record.path.name,
                record.path.suffix.lstrip(".").upper(),
                self._captured_text(record),
                str(record.path.parent),
            )
            return values[index.column()]
        if role == Qt.ItemDataRole.UserRole:
            return str(record.path)
        if role == SORT_ROLE:
            # Sort on the stored timestamp: "10:00 AM" must not come before "2:00 AM".
            if index.column() == CAPTURED_COLUMN:
                return record.capture_ts or ""
            return self.data(index)
        if role == Qt.ItemDataRole.TextAlignmentRole and index.column() == 1:
            return int(Qt.AlignmentFlag.AlignCenter)
        return None

    def _captured_text(self, record: VideoRecord) -> str:
        if not record.capture_ts:
            return "Date unavailable"
        try:
            captured = datetime.fromisoformat(record.capture_ts)
        except ValueError:
            return record.capture_ts.replace("T", "  ")
        return f"{captured:%Y-%m-%d}  {format_time(captured, self.time_format, seconds=True)}"

    def set_time_format(self, time_format: str) -> None:
        self.time_format = time_format
        if self.rows:
            self.dataChanged.emit(self.index(0, CAPTURED_COLUMN), self.index(len(self.rows) - 1, CAPTURED_COLUMN))

    def replace(self, rows: list[VideoRecord]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()


class VideoFilterModel(QSortFilterProxyModel):
    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        expression = self.filterRegularExpression()
        if not expression.pattern():
            return True
        model = self.sourceModel()
        return any(expression.match(str(model.data(model.index(source_row, column)))).hasMatch()
                   for column in range(model.columnCount()))


class VideosPage(QWidget):
    back_requested = Signal()
    open_requested = Signal(object, int)  # rows as currently sorted and filtered, index to open
    refresh_requested = Signal()
    reveal_requested = Signal(object)  # VideoRecord
    share_requested = Signal(object)   # VideoRecord

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(18)
        self.header = PageHeader("Video Library", "Browse every indexed video in the current media folder")
        back = QPushButton("Back")
        back.setProperty("variant", "ghost")
        back.clicked.connect(self.back_requested)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_requested)
        self.header.actions.addWidget(back)
        self.header.actions.addWidget(refresh)
        layout.addWidget(self.header)
        controls = QHBoxLayout()
        self.count = QLabel()
        self.count.setProperty("muted", True)
        self.search = SearchBox("Search videos")
        self.search.setAccessibleName("Search indexed videos")
        controls.addWidget(self.count)
        controls.addStretch()
        controls.addWidget(self.search)
        layout.addLayout(controls)
        self.model = VideoTableModel(parent=self)
        self.proxy = VideoFilterModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.proxy.setSortRole(SORT_ROLE)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(42)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(True)
        header.resizeSection(0, 250)
        header.resizeSection(1, 80)
        header.resizeSection(2, 190)
        self.table.doubleClicked.connect(self._open_index)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        open_action = self.table.addAction("Open Video")
        open_action.triggered.connect(self.open_selected)
        reveal_action = self.table.addAction(reveal_label())
        reveal_action.triggered.connect(self.reveal_selected)
        self.file_actions = [reveal_action]  # these need the file itself, not just the index
        if share_available():
            share_action = self.table.addAction(SHARE_LABEL)
            share_action.triggered.connect(self.share_selected)
            self.file_actions.append(share_action)
        self.results = QStackedWidget()
        self.empty = EmptyState("No videos indexed", "Rescan your media library to discover supported video files.")
        self.results.addWidget(self.table)
        self.results.addWidget(self.empty)
        layout.addWidget(self.results, 1)
        self.search.textChanged.connect(self._filter)

    def set_time_format(self, time_format: str) -> None:
        self.model.set_time_format(time_format)

    def set_offline(self, offline: bool) -> None:
        """While the library's drive is disconnected, files can't be shown in their folder or shared."""
        for action in self.file_actions:
            action.setEnabled(not offline)

    def set_records(self, rows: list[VideoRecord]) -> None:
        self.model.replace(rows)
        self.results.setCurrentWidget(self.table if rows else self.empty)
        self._update_count()

    def _filter(self, text: str) -> None:
        self.proxy.setFilterFixedString(text)
        self._update_count()

    def _update_count(self) -> None:
        # Counts what the table shows, so a search that is still active after Refresh is respected.
        total = self.model.rowCount()
        if not total:
            self.count.setText("No indexed videos")
        elif self.search.text():
            self.count.setText(f"{self.proxy.rowCount():,} of {total:,} videos")
        else:
            self.count.setText(f"{total:,} indexed {'video' if total == 1 else 'videos'}")

    def _open_index(self, index: QModelIndex) -> None:
        rows = [self.model.rows[self.proxy.mapToSource(self.proxy.index(row, 0)).row()]
                for row in range(self.proxy.rowCount())]
        self.open_requested.emit(rows, index.row())

    def selected_record(self) -> VideoRecord | None:
        indexes = self.table.selectionModel().selectedRows()
        return self.model.rows[self.proxy.mapToSource(indexes[0]).row()] if indexes else None

    def reveal_selected(self) -> None:
        if (row := self.selected_record()) is not None:
            self.reveal_requested.emit(row)

    def share_selected(self) -> None:
        if (row := self.selected_record()) is not None:
            self.share_requested.emit(row)

    def open_selected(self) -> None:
        indexes = self.table.selectionModel().selectedRows()
        if indexes:
            self._open_index(indexes[0])
