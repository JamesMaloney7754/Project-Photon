"""Main application window — Cockpit dashboard layout."""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
from PySide6.QtCore import (
    Q_ARG,
    QMetaObject,
    QObject,
    QPoint,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QKeySequence,
    QPainter,
    QPen,
    QPolygon,
)
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QShortcut,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from photon.core.coordinates import parse_radec, snap_radius, star_at
from photon.core.fits_loader import read_observation_times
from photon.core.session import PhotonSession
from photon.core.settings_manager import get_settings_manager
from photon.core.star_detector import estimate_fwhm, select_comparison_stars
from photon.core.tracking import (
    count_saturated_frames,
    locate_star,
    recentre,
    saturation_level,
)
from photon.ui.background_widget import BackgroundWidget
from photon.ui.bottom_bar import BottomBarWidget
from photon.ui.cockpit_pane import CockpitPane
from photon.ui.coordinate_dialog import PIXEL, RADEC, CoordinateDialog
from photon.ui.fits_canvas import FitsCanvas
from photon.ui.inspector_panel import InspectorPanel
from photon.ui.light_curve_panel import LightCurvePanel
from photon.ui.metrics_pane import MetricsPane
from photon.ui.photometry_panel import PhotometryPanel
from photon.ui.pipeline_badge_bar import PipelineBadgeBar
from photon.ui.session_sidebar import SessionSidebar
from photon.ui.star_table_widget import StarTableWidget
from photon.ui.theme import Colors, Typography, make_transparent
from photon.ui.variability_dialog import VariabilityDialog
from photon.workers.alignment_worker import AlignmentWorker
from photon.workers.comparison_worker import ComparisonWorker
from photon.workers.fits_worker import FitsLoaderWorker
from photon.workers.photometry_worker import PhotometryWorker
from photon.workers.resolve_worker import ResolveNameWorker
from photon.workers.star_detection_worker import StarDetectionWorker
from photon.workers.variability_worker import VariabilityWorker

logger = logging.getLogger(__name__)


# ── Diagnostics log handler + dialog ──────────────────────────────────────────


class QtLogHandler(logging.Handler):
    """A logging.Handler that appends formatted records to a QPlainTextEdit."""

    def __init__(self, widget: QPlainTextEdit) -> None:
        super().__init__()
        self.widget = widget

    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record)
        QMetaObject.invokeMethod(
            self.widget,
            "appendPlainText",
            Qt.ConnectionType.QueuedConnection,
            Q_ARG(str, msg),
        )


class _DiagnosticsDialog(QDialog):
    """A floating window showing the application log stream."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Photon Diagnostics")
        self.resize(700, 400)
        self.setWindowFlag(Qt.WindowType.Window)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        self.text_widget = QPlainTextEdit()
        self.text_widget.setReadOnly(True)
        self.text_widget.setMaximumBlockCount(2000)
        self.text_widget.setStyleSheet(
            f"QPlainTextEdit {{"
            f"  background-color: {Colors.CANVAS_BG};"
            f"  color: {Colors.FG};"
            f"  font-family: {Typography.FONT_MONO};"
            f"  font-size: {Typography.SIZE_SM}px;"
            f"  border: 1px solid {Colors.BORDER};"
            f"  border-radius: 6px;"
            f"}}"
        )
        layout.addWidget(self.text_widget)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        copy_btn = QPushButton("Copy to Clipboard")
        copy_btn.clicked.connect(self._copy_to_clipboard)
        btn_row.addWidget(copy_btn)
        save_btn = QPushButton("Save Log…")
        save_btn.clicked.connect(self._save_log)
        btn_row.addWidget(save_btn)
        btn_row.addStretch()
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self.text_widget.clear)
        btn_row.addWidget(clear_btn)
        layout.addLayout(btn_row)

    def _copy_to_clipboard(self) -> None:
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(self.text_widget.toPlainText())

    def _save_log(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Log", str(Path.home() / "photon_debug.log"),
            "Text Files (*.log *.txt)"
        )
        if path:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(self.text_widget.toPlainText())
            except OSError as exc:
                logger.error("Failed to save log: %s", exc)


class _StatusSignals(QObject):
    message = Signal(str)


class _StatusBarHandler(logging.Handler):
    """Forward every warning and error from ``photon.*`` to the status bar.

    Emitting a Qt signal makes this safe to trigger from worker threads.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.signals = _StatusSignals()

    def emit(self, record: logging.LogRecord) -> None:
        lines = record.getMessage().strip().splitlines()
        if not lines:
            return
        # Messages carrying a traceback end with the line that names the cause.
        text = lines[0] if len(lines) == 1 else f"{lines[0]} {lines[-1]}"
        try:
            self.signals.message.emit(f"{record.levelname.title()}: {text}")
        except RuntimeError:
            pass  # the window has already been destroyed


def _unflagged_scatter(light_curve: object) -> float:
    """Standard deviation of the magnitudes that are not flagged."""
    mags = np.asarray(light_curve["mag"], dtype=float)
    good = ~np.asarray(light_curve["flagged"], dtype=bool) & np.isfinite(mags)
    return float(np.std(mags[good])) if good.sum() > 1 else 0.0


def _first_finite(values: object) -> float | None:
    """First finite element of *values*, or ``None``."""
    if values is None:
        return None
    array = np.asarray(values, dtype=float).ravel()
    finite = array[np.isfinite(array)]
    return float(finite[0]) if finite.size else None


# ── Logo widget ────────────────────────────────────────────────────────────────


class _LogoWidget(QWidget):
    """Paints a red hexagon followed by the \"PHOTON\" wordmark."""

    _SIZE = 14

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        text_w = 80
        self.setFixedSize(self._SIZE * 2 + 8 + text_w, 40)
        make_transparent(self)

    def paintEvent(self, _event: object) -> None:  # type: ignore[override]
        import math
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        cx, cy = self._SIZE + 2, self.height() // 2
        r = self._SIZE
        points = [
            QPoint(int(cx + r * math.cos(math.radians(60 * k - 30))),
                   int(cy + r * math.sin(math.radians(60 * k - 30))))
            for k in range(6)
        ]
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(Colors.ACCENT))
        painter.drawPolygon(QPolygon(points))

        font = QFont("Inter")
        font.setPixelSize(Typography.SIZE_LG)
        font.setWeight(QFont.Weight(Typography.WEIGHT_BOLD))
        painter.setFont(font)
        painter.setPen(QColor(Colors.FG))
        text_x = cx + r + 8
        painter.drawText(text_x, 0, self.width() - text_x, self.height(), 0, "PHOTON")
        painter.end()


# ── Settings gear button ───────────────────────────────────────────────────────


class _GearButton(QToolButton):
    """A 32×32 flat button that paints a gear icon."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(32, 32)
        self.setStyleSheet(
            "QToolButton { background-color: transparent; border: none; }"
            "QToolButton:hover { background-color: rgba(255,255,255,10);"
            " border-radius: 6px; }"
        )

    def paintEvent(self, _event: object) -> None:  # type: ignore[override]
        import math
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() // 2, self.height() // 2
        painter.setPen(QPen(QColor(Colors.FG_3), 1.5))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(cx - 4, cy - 4, 8, 8)
        for k in range(8):
            angle = math.radians(45 * k)
            x0 = cx + int(7 * math.cos(angle))
            y0 = cy + int(7 * math.sin(angle))
            x1 = cx + int(10 * math.cos(angle))
            y1 = cy + int(10 * math.sin(angle))
            painter.drawLine(x0, y0, x1, y1)
        painter.drawEllipse(cx - 6, cy - 6, 12, 12)
        painter.end()


# ── MainWindow ─────────────────────────────────────────────────────────────────


class MainWindow(QMainWindow):
    """Top-level application window for Photon — cockpit dashboard layout.

    Parameters
    ----------
    parent : QWidget | None
        Optional parent widget.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.session = PhotonSession()
        self._pending_paths: list[Path] = []
        self._current_frame: int = 0
        self._current_step: int = 0
        self._load_generation: int = 0

        self._play_timer = QTimer(self)
        self._play_timer.setInterval(100)
        self._play_timer.timeout.connect(self._advance_frame)

        self.setWindowTitle("Photon")
        self.setMinimumSize(960, 600)
        self.resize(1280, 800)
        self.setMenuBar(None)  # type: ignore[arg-type]

        self._build_components()
        self._build_layout()
        self._connect_signals()
        self._register_shortcuts()

        self._time_note = ""
        self._metric_strings = ("—", "—")
        self._status_handler = _StatusBarHandler()
        self._status_handler.signals.message.connect(self._bottom.set_status)
        logging.getLogger("photon").addHandler(self._status_handler)

        self._diag_dialog = _DiagnosticsDialog(self)
        self.log_widget = self._diag_dialog.text_widget

        QTimer.singleShot(500, self._check_solver_installation)
        logger.info("MainWindow initialised (cockpit layout).")

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _build_components(self) -> None:
        # Cockpit dashboard widgets
        self._badge_bar    = PipelineBadgeBar()
        self._metrics_pane = MetricsPane()
        self._star_table   = StarTableWidget()
        self._sidebar      = SessionSidebar()
        self._canvas       = FitsCanvas()
        self._lc_panel     = LightCurvePanel()
        self._bottom       = BottomBarWidget()

        # Keep InspectorPanel as a non-visible logic component for solve dispatch
        self._inspector = InspectorPanel()

        # Keep PhotometryPanel as a non-visible logic component for photometry_complete signal
        self._phot_panel = PhotometryPanel()

        self._settings_window: object | None = None
        self._coordinate_dialog = CoordinateDialog(self)
        self._coordinate_dialog.submitted.connect(self._on_coordinates_submitted)
        self._variability_dialog = VariabilityDialog(self)
        self._variability_dialog.star_chosen.connect(self._on_candidate_chosen)
        self._search_anchor = 0

    def _build_layout(self) -> None:
        bg = BackgroundWidget()
        root_layout = QVBoxLayout(bg)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        root_layout.addWidget(self._build_top_bar())

        # ── Main area (8px margins so gradient shows) ─────────────────────
        wrapper = QWidget()
        make_transparent(wrapper)
        wl = QVBoxLayout(wrapper)
        wl.setContentsMargins(8, 8, 8, 8)
        wl.setSpacing(0)

        # Horizontal splitter: left sidebar | center | right column
        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setStyleSheet("QSplitter { background-color: transparent; }")

        # Left: session sidebar wrapped in a CockpitPane
        self._left_pane = CockpitPane(title="Sequence")
        self._left_pane.set_content_widget(self._sidebar)
        self._left_pane.setMinimumWidth(200)
        self._left_pane.setMaximumWidth(280)
        left_pane = self._left_pane  # alias for splitter.addWidget below

        # Center: vertical splitter — canvas / light curve
        self._v_splitter = QSplitter(Qt.Orientation.Vertical)
        self._v_splitter.setChildrenCollapsible(False)
        self._v_splitter.setStyleSheet("QSplitter { background-color: transparent; }")
        self._v_splitter.addWidget(self._canvas)
        self._v_splitter.addWidget(self._lc_panel)
        self._v_splitter.setStretchFactor(0, 3)
        self._v_splitter.setStretchFactor(1, 2)
        self._lc_panel.setVisible(False)

        # Right: vertical splitter — MetricsPane (top) / star table pane (bottom)
        right_splitter = QSplitter(Qt.Orientation.Vertical)
        right_splitter.setChildrenCollapsible(False)
        right_splitter.setStyleSheet("QSplitter { background-color: transparent; }")

        # Star table wrapped in a CockpitPane
        self._star_pane = CockpitPane(title="Stars")
        self._star_pane.set_content_widget(self._star_table)
        star_pane = self._star_pane  # alias for splitter.addWidget below

        right_splitter.addWidget(self._metrics_pane)
        right_splitter.addWidget(star_pane)
        right_splitter.setStretchFactor(0, 1)
        right_splitter.setStretchFactor(1, 2)
        # On a short window the column scrolls instead of squashing the table.
        right_column = QScrollArea()
        right_column.setObjectName("rightColumn")
        right_column.setWidgetResizable(True)
        right_column.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        right_column.setWidget(right_splitter)
        right_column.setMinimumWidth(300)
        right_column.setMaximumWidth(380)

        right_panel = QWidget()
        make_transparent(right_panel)
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)
        right_layout.addWidget(right_column, 1)
        right_layout.addWidget(self._star_table.action_bar)

        self._splitter.addWidget(left_pane)
        self._splitter.addWidget(self._v_splitter)
        self._splitter.addWidget(right_panel)
        self._splitter.setCollapsible(0, False)
        self._splitter.setCollapsible(2, False)
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setStretchFactor(2, 0)

        wl.addWidget(self._splitter)
        root_layout.addWidget(wrapper, 1)
        root_layout.addWidget(self._bottom)

        self.setCentralWidget(bg)

    def _build_top_bar(self) -> QWidget:
        bar = QWidget()
        bar.setFixedHeight(52)
        bar.setStyleSheet(
            f"background-color: {Colors.BG_TITLEBAR};"
            f"border-bottom: 1px solid {Colors.BORDER};"
        )

        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 0, 16, 0)
        layout.setSpacing(0)

        logo = _LogoWidget()
        layout.addWidget(logo, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addSpacing(16)

        # Catalog overlay toggle
        self._catalog_toggle_btn = QPushButton("Catalog")
        self._catalog_toggle_btn.setCheckable(True)
        self._catalog_toggle_btn.setChecked(True)
        self._catalog_toggle_btn.setFixedHeight(26)
        self._catalog_toggle_btn.setStyleSheet(
            f"QPushButton {{"
            f"  background-color: transparent;"
            f"  color: {Colors.FG_3};"
            f"  border: 1px solid {Colors.BORDER};"
            f"  border-radius: 5px;"
            f"  padding: 0 10px;"
            f"  font-size: {Typography.SIZE_XS}px;"
            f"}}"
            f"QPushButton:checked {{"
            f"  background-color: rgba(220,38,38,20);"
            f"  color: {Colors.ACCENT};"
            f"  border-color: {Colors.ACCENT};"
            f"}}"
            f"QPushButton:hover:!checked {{"
            f"  background-color: {Colors.BG_PANEL_2};"
            f"  color: {Colors.FG};"
            f"}}"
        )
        self._catalog_toggle_btn.toggled.connect(self._canvas.toggle_catalog_overlay)
        layout.addWidget(self._catalog_toggle_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        # Pipeline badge bar — centered
        layout.addStretch(1)
        layout.addWidget(self._badge_bar, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)

        # Gear / settings menu
        self._gear_btn = _GearButton()
        self._gear_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._gear_btn.setToolTip("Application menu")

        gear_menu = QMenu(self._gear_btn)
        gear_menu.addAction("Open Sequence…",    self._open_sequence,    "Ctrl+O")
        gear_menu.addAction("Settings…",          self._open_settings,    "Ctrl+,")
        gear_menu.addAction("View Diagnostics…",  self._open_diagnostics)
        gear_menu.addSeparator()
        gear_menu.addAction("Quit", self.close, "Ctrl+Q")
        self._gear_btn.setMenu(gear_menu)
        layout.addWidget(self._gear_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        return bar

    def _connect_signals(self) -> None:
        # Sidebar / canvas / bottom bar
        self._sidebar.open_requested.connect(self._open_sequence)
        self._canvas.files_dropped.connect(self._load_paths)
        self._sidebar.frame_selected.connect(self._show_frame)
        self._bottom.frame_scrubbed.connect(self._show_frame)

        # Inspector (hidden) — handles solve dispatch and emits solve_complete / solve_error
        self._inspector.wire_solve_button(self)
        self._inspector.solve_complete.connect(self._on_solve_complete)
        self._inspector.solve_error.connect(self._on_solve_error)

        # MetricsPane — "Solve Field" button
        self._metrics_pane.solve_requested.connect(self._on_solve_requested)

        # Badge bar — clicking a badge flashes the corresponding pane
        self._badge_bar.badge_clicked.connect(self._on_badge_clicked)

        # StarTableWidget signals
        self._star_table.select_target_clicked.connect(
            lambda: self._set_picking("select_target")
        )
        self._star_table.add_comparison_clicked.connect(
            lambda: self._set_picking("select_comparison")
        )
        self._star_table.coordinates_clicked.connect(self._open_coordinates)
        self._star_table.search_clicked.connect(self._start_search)
        self._star_table.auto_select_clicked.connect(self._auto_select_comparisons)
        self._star_table.run_photometry_clicked.connect(self._run_photometry)
        self._star_table.target_clear_requested.connect(self._on_target_cleared)
        self._star_table.comparisons_clear_requested.connect(self._on_comparisons_cleared)
        self._star_table.aperture_changed.connect(self._on_aperture_changed)

        # PhotometryPanel (hidden) — photometry result processing
        self._phot_panel.select_target_requested.connect(
            lambda: self._set_picking("select_target")
        )
        self._phot_panel.select_comparison_requested.connect(
            lambda: self._set_picking("select_comparison")
        )
        self._phot_panel.auto_select_requested.connect(self._auto_select_comparisons)
        self._phot_panel.run_photometry_requested.connect(self._run_photometry)
        self._phot_panel.aperture_changed.connect(self._on_aperture_changed)
        self._phot_panel.photometry_complete.connect(self._on_photometry_complete)

        # Canvas star interaction
        self._canvas.star_clicked.connect(self._on_star_clicked)
        self._lc_panel.frame_flagged.connect(self._on_frame_flagged)

    def _register_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+O"), self).activated.connect(self._open_sequence)
        QShortcut(QKeySequence("Ctrl+,"), self).activated.connect(self._open_settings)
        QShortcut(QKeySequence("Left"),   self).activated.connect(self._prev_frame)
        QShortcut(QKeySequence("Right"),  self).activated.connect(self._next_frame)
        QShortcut(QKeySequence("Space"),  self).activated.connect(self._toggle_play)
        QShortcut(QKeySequence("Ctrl+Q"), self).activated.connect(self.close)
        QShortcut(QKeySequence("Escape"), self).activated.connect(self._cancel_picking)

    def closeEvent(self, event: object) -> None:  # type: ignore[override]
        logging.getLogger("photon").removeHandler(self._status_handler)
        super().closeEvent(event)  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Settings / diagnostics
    # ------------------------------------------------------------------

    def _check_solver_installation(self) -> None:
        sm = get_settings_manager()
        backend = sm.get("platesolve/backend")
        show_warning = False

        if backend == "astap":
            binary = sm.get("platesolve/astap_binary_path")
            from photon.core.plate_solver import ASTAPSolver
            found, _ = ASTAPSolver.detect_installation(binary) if binary else ASTAPSolver.detect_installation()
            show_warning = not found
        elif backend == "local":
            if sm.get("platesolve/local_binary_path"):
                return
            from photon.core.plate_solver import LocalAstrometrySolver
            show_warning = LocalAstrometrySolver.detect_installation() is None

        if not show_warning:
            return

        msg = QMessageBox(self)
        msg.setWindowTitle("Plate Solving")
        msg.setIcon(QMessageBox.Icon.Information)
        msg.setText(
            "Local plate solving requires the astrometry.net solver to be installed.\n\n"
            "You can configure this in Settings → Plate Solving, "
            "or use the Astrometry.net cloud API instead."
        )
        msg.setStandardButtons(QMessageBox.StandardButton.Ok)
        msg.setWindowModality(Qt.WindowModality.NonModal)
        msg.show()

    def _open_settings(self) -> None:
        if self._settings_window is None:
            from photon.ui.settings_window import SettingsWindow
            self._settings_window = SettingsWindow(self)
        self._settings_window.exec()  # type: ignore[union-attr]

    def _open_diagnostics(self) -> None:
        self._diag_dialog.show()
        self._diag_dialog.raise_()

    # ------------------------------------------------------------------
    # Loading flow
    # ------------------------------------------------------------------

    def _open_sequence(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Open FITS Sequence", "",
            "FITS Files (*.fits *.fit);;All Files (*)",
        )
        if paths:
            self._load_paths([Path(p) for p in paths])

    def _load_paths(self, paths: list[Path]) -> None:
        self._pending_paths = list(paths)
        self._bottom.set_status("Loading…")
        self._bottom.show_progress(True)
        self._bottom.set_progress(0, 0)

        worker = FitsLoaderWorker(paths)
        worker.signals.result.connect(self._on_loaded)
        worker.signals.error.connect(self._on_error)
        worker.signals.finished.connect(lambda: self._bottom.show_progress(False))
        QThreadPool.globalInstance().start(worker)

    # ------------------------------------------------------------------
    # Slots — loading
    # ------------------------------------------------------------------

    def _on_loaded(self, payload: object) -> None:
        stack, headers = payload  # type: ignore[misc]

        # A new sequence starts clean: old selections and results do not apply.
        self.session.clear()
        self._load_generation += 1
        self._star_table.clear_target()
        self._star_table.clear_comparisons()
        self._star_table.hide_cutout()
        self._phot_panel.clear_target()
        self._phot_panel.clear_comparison_stars()
        self._canvas.clear()
        self._set_picking("none")
        self._variability_dialog.hide()
        self._star_table.set_searching(False)

        self.session.image_stack = stack
        self.session.headers     = headers
        self.session.fits_paths  = list(self._pending_paths)

        n = stack.shape[0]
        self._current_frame = 0

        self._bottom.configure_scrubber(n)
        self._sidebar.populate(self.session, headers)
        self._show_frame(0)

        # Badge bar: mark LOADED complete, set SOLVED active
        self._badge_bar.set_stage_complete(0)
        self._badge_bar.set_stage_active(1)

        self._inspector.set_step(0)

        self._bottom.set_status(f"Loaded {n} frame{'s' if n != 1 else ''}")
        logger.info("Stack loaded: shape %s", stack.shape)

        self._dispatch_star_detection(stack[0])
        self._dispatch_alignment()

    def _dispatch_star_detection(self, frame: object) -> None:
        sm = get_settings_manager()
        worker = StarDetectionWorker(
            frame,  # type: ignore[arg-type]
            fwhm=sm.get("photometry/fwhm_override_px"),
            threshold_sigma=sm.get("photometry/detection_threshold_sigma"),
        )
        worker.signals.result.connect(self._on_stars_detected)
        worker.signals.error.connect(self._on_star_detection_error)
        QThreadPool.globalInstance().start(worker)

    def _dispatch_alignment(self) -> None:
        sm = get_settings_manager()
        worker = AlignmentWorker(
            self.session.image_stack,
            fwhm=sm.get("photometry/fwhm_override_px"),
            threshold_sigma=sm.get("photometry/detection_threshold_sigma"),
        )
        generation = self._load_generation
        worker.progress.changed.connect(
            lambda done, total: self._on_alignment_progress(generation, done, total)
        )
        worker.signals.result.connect(
            lambda result: self._on_aligned(generation, result)
        )
        worker.signals.error.connect(
            lambda tb: logger.error("Frame matching failed. %s", tb)
        )
        QThreadPool.globalInstance().start(worker)

    def _on_alignment_progress(self, generation: int, done: int, total: int) -> None:
        if generation == self._load_generation:
            self._bottom.set_status(f"Matching stars across frames… {done}/{total}")

    def _on_aligned(self, generation: int, alignment: object) -> None:
        if generation != self._load_generation:
            return  # a different sequence has been loaded since
        self.session.alignment = alignment
        total = len(alignment.frames)
        failed = alignment.unmatched()
        self._refresh_overlays()
        if failed:
            shown = ", ".join(str(i) for i in failed[:8]) + ("…" if len(failed) > 8 else "")
            logger.warning(
                "%d of %d frames could not be matched and will be skipped (frames %s)",
                len(failed), total, shown,
            )
        else:
            self._bottom.set_status(f"Matched all {total} frames")

    def _on_stars_detected(self, stars: object) -> None:
        self.session.detected_stars = stars
        self._refresh_overlays()
        n_stars = len(stars) if stars is not None else 0
        self._star_table.populate_detected(n_stars)
        self._bottom.set_status(f"Detected {n_stars} stars")
        logger.info("Star detection complete: %d sources", n_stars)

    def _on_star_detection_error(self, tb: str) -> None:
        logger.warning("Star detection failed:\n%s", tb)
        self._bottom.set_status("Star detection failed — check diagnostics")
        self._bottom.set_dot_warning(True)

    def _on_error(self, traceback_str: str) -> None:
        last_line = traceback_str.strip().splitlines()[-1]
        self._bottom.set_status(f"Error: {last_line}")
        logger.error("Worker error:\n%s", traceback_str)
        QMessageBox.critical(self, "Error", last_line)

    # ------------------------------------------------------------------
    # Frame navigation
    # ------------------------------------------------------------------

    def _show_frame(self, index: int) -> None:
        if self.session.image_stack is None:
            return
        n = self.session.image_stack.shape[0]
        index = max(0, min(index, n - 1))
        self._current_frame = index

        header = (
            self.session.headers[index]
            if index < len(self.session.headers)
            else None
        )
        self._canvas.display_frame(self.session.image_stack[index], header)
        self._inspector.update_file_info(header)
        if index < len(self.session.fits_paths):
            self._inspector.set_current_frame_path(self.session.fits_paths[index])

        self._sidebar.set_selected_frame(index)
        self._bottom.set_frame(index)
        self._refresh_overlays()
        self._refresh_catalog_overlay()

    # ------------------------------------------------------------------
    # Overlays that follow the stars
    # ------------------------------------------------------------------

    def _frame_stars(self, index: int) -> object | None:
        """Stars detected on *index*, if known yet."""
        if self.session.alignment is not None:
            return self.session.alignment.frames[index].stars
        return self.session.detected_stars if index == 0 else None

    def _selection(self) -> list[tuple[float, float]]:
        target = [] if self.session.target_xy is None else [self.session.target_xy]
        return target + list(self.session.comparison_xys)

    def _positions_on_frame(self, index: int) -> list[tuple[float, float]] | None:
        """Selected positions carried to frame *index*, or ``None`` if unknown."""
        selection = self._selection()
        reference = self.session.reference_frame
        if not selection or index == reference:
            return selection
        alignment = self.session.alignment
        if alignment is None:
            return None
        moved = alignment.transform(selection, reference, index)
        if moved is None:
            return None
        result = []
        for x, y in moved:
            cx, cy, found = recentre(self.session.image_stack[index], (x, y), alignment.fwhm)
            close = found and abs(cx - x) + abs(cy - y) <= max(2.0, 1.5 * alignment.fwhm)
            result.append((cx, cy) if close else (float(x), float(y)))
        return result

    def _refresh_overlays(self) -> None:
        if self.session.image_stack is None:
            return
        index = self._current_frame
        positions = self._positions_on_frame(index)
        if positions is None:
            alignment = self.session.alignment
            if alignment is not None:
                reason = alignment.frames[index].reason or "the reference frame is unmatched"
                self._bottom.set_status(f"Frame {index} is not matched: {reason}")
            positions = []
        has_target = bool(positions) and self.session.target_xy is not None
        self._canvas.display_stars(
            self._frame_stars(index),
            target_xy=positions[0] if has_target else None,
            comparison_xys=positions[1:] if has_target else positions,
        )

    def _refresh_catalog_overlay(self) -> None:
        session = self.session
        if session.wcs is None or not session.catalog_matches:
            return
        index, solved = self._current_frame, session.wcs_frame
        pixel_map = None
        if index != solved:
            alignment = session.alignment
            if alignment is None or alignment.transform([(0, 0)], solved, index) is None:
                self._canvas.clear_catalog_overlay()
                return

            def pixel_map(xy):
                return alignment.transform(xy, solved, index)

        self._canvas.display_catalog_overlay(session.wcs, session.catalog_matches, pixel_map)
        self._canvas.toggle_catalog_overlay(self._catalog_toggle_btn.isChecked())

    def _prev_frame(self) -> None:
        self._show_frame(self._current_frame - 1)

    def _next_frame(self) -> None:
        self._show_frame(self._current_frame + 1)

    def _advance_frame(self) -> None:
        if self.session.image_stack is None:
            return
        n = self.session.image_stack.shape[0]
        self._show_frame((self._current_frame + 1) % n)

    def _toggle_play(self) -> None:
        if self._play_timer.isActive():
            self._play_timer.stop()
            self._bottom.set_status("Paused")
        else:
            if self.session.image_stack is not None:
                self._play_timer.start()
                self._bottom.set_status("Playing…")

    # ------------------------------------------------------------------
    # Star interaction
    # ------------------------------------------------------------------

    def _on_star_clicked(self, x: float, y: float) -> None:
        mode = self._canvas._interaction_mode
        if mode not in ("select_target", "select_comparison"):
            return
        located = self._locate_click(x, y, self._current_frame)
        if located is not None and self._apply_pick(located, mode):
            self._set_picking("none")
        # Otherwise stay in picking mode so another click can be tried.

    def _apply_pick(self, located: tuple[float, float], mode: str) -> bool:
        """Record a star found on the current frame as target or comparison."""
        index = self._current_frame
        if not self._selection():
            self.session.reference_frame = index
        picked = self._to_reference(located, index)
        if picked is None:
            return False

        if mode == "select_target":
            self.session.target_xy = picked
            self._star_table.set_target(picked)
            self._phot_panel.set_target(picked)
        else:
            near = any(
                abs(picked[0] - cx) + abs(picked[1] - cy) < 3.0
                for cx, cy in self.session.comparison_xys
            )
            if not near:
                self.session.comparison_xys.append(picked)
            self._star_table.set_comparisons(self.session.comparison_xys)
            self._phot_panel.set_comparisons(self.session.comparison_xys)
        self._refresh_overlays()
        self._show_cutout(picked, "Target" if mode == "select_target" else "Comparison")
        self._warn_if_saturated(picked)
        return True

    # ------------------------------------------------------------------
    # Candidate search
    # ------------------------------------------------------------------

    def _start_search(self) -> None:
        session = self.session
        if session.alignment is None:
            self._bottom.set_status(
                "Load images and wait for frame matching before searching."
            )
            return
        sm = get_settings_manager()
        worker = VariabilityWorker(
            session.image_stack,
            session.alignment,
            session.headers,
            saturation_level(session.image_stack, session.headers),
            float(sm.get("photometry/annulus_inner_px")),
            float(sm.get("photometry/annulus_outer_px")),
            wcs=session.wcs,
            wcs_frame=session.wcs_frame,
        )
        generation = self._load_generation
        worker.progress.changed.connect(
            lambda done, total: self._on_search_progress(generation, done, total)
        )
        worker.signals.result.connect(
            lambda result: self._on_search_done(generation, result)
        )
        worker.signals.error.connect(
            lambda tb: self._on_search_failed(generation, tb)
        )
        self._star_table.set_searching(True)
        self._bottom.set_status("Searching for variables and transits…")
        QThreadPool.globalInstance().start(worker)

    def _on_search_progress(self, generation: int, done: int, total: int) -> None:
        if generation == self._load_generation and done < total:
            self._bottom.set_status(f"Measuring every star… frame {done}/{total}")

    def _on_search_done(self, generation: int, result: object) -> None:
        if generation != self._load_generation:
            return
        self._star_table.set_searching(False)
        self._search_anchor = result.anchor
        self._variability_dialog.show_result(result)
        self._variability_dialog.show()
        self._variability_dialog.raise_()
        self._bottom.set_status(f"Search finished: {len(result.candidates)} stars ranked")

    def _on_search_failed(self, generation: int, tb: str) -> None:
        if generation != self._load_generation:
            return
        self._star_table.set_searching(False)
        logger.error("Candidate search failed. %s", tb)

    def _on_candidate_chosen(self, x: float, y: float) -> None:
        """Select a ranked star, given in anchor-frame pixels, as the target."""
        alignment = self.session.alignment
        moved = None if alignment is None else alignment.transform(
            [(x, y)], self._search_anchor, self._current_frame
        )
        if moved is None:
            logger.warning(
                "Frame %d is not matched; show another frame to select the star.",
                self._current_frame,
            )
            return
        index = self._current_frame
        xy = (float(moved[0][0]), float(moved[0][1]))
        found = star_at(
            self.session.image_stack[index], xy, alignment.fwhm, self._frame_stars(index)
        )
        self._apply_pick(found or xy, "select_target")

    # ------------------------------------------------------------------
    # Selection by coordinates
    # ------------------------------------------------------------------

    def _open_coordinates(self) -> None:
        if self.session.image_stack is None:
            self._bottom.set_status("Load images before selecting a star.")
            return
        self._set_picking("none")
        self._coordinate_dialog.message.clear()
        self._coordinate_dialog.show()
        self._coordinate_dialog.raise_()

    def _report_coordinates(self, message: str) -> None:
        """Show a problem in the dialog and in the status bar."""
        self._coordinate_dialog.message.setText(message)
        logger.warning(message)

    def _on_coordinates_submitted(
        self, kind: str, first: str, second: str, mode: str
    ) -> None:
        if self.session.image_stack is None:
            return
        if kind == PIXEL:
            try:
                xy = (float(first), float(second))
            except ValueError:
                self._report_coordinates("Pixel X and Y must both be numbers.")
                return
            self._select_at_pixel(xy, mode)
            return

        if self.session.wcs is None:
            self._report_coordinates(
                "RA/Dec and object names need a plate solution. Click Solve Field first."
            )
            return
        if kind == RADEC:
            try:
                position = parse_radec(first, second)
            except ValueError as exc:
                self._report_coordinates(str(exc))
                return
            self._select_at_sky(position, mode)
            return

        worker = ResolveNameWorker(first)
        generation = self._load_generation
        worker.signals.result.connect(
            lambda result: self._on_name_resolved(generation, mode, result)
        )
        worker.signals.error.connect(self._on_name_failed)
        self._coordinate_dialog.set_busy(True)
        QThreadPool.globalInstance().start(worker)

    def _on_name_resolved(self, generation: int, mode: str, result: object) -> None:
        self._coordinate_dialog.set_busy(False)
        if generation != self._load_generation or self.session.wcs is None:
            return
        position, label = result  # type: ignore[misc]
        self._coordinate_dialog.message.clear()
        self._bottom.set_status(f"SIMBAD: {label}")
        self._select_at_sky(position, mode)

    def _on_name_failed(self, tb: str) -> None:
        self._coordinate_dialog.set_busy(False)
        # The traceback ends with "SomeError: what happened".
        last = [line for line in tb.strip().splitlines() if "Error:" in line]
        self._report_coordinates(
            last[-1].split("Error: ", 1)[1] if last else "The name lookup failed."
        )

    def _select_at_sky(self, position: object, mode: str) -> None:
        solved, index = self.session.wcs_frame, self._current_frame
        try:
            x, y = self.session.wcs.world_to_pixel(position)
            xy = (float(x), float(y))
        except ValueError as exc:
            self._report_coordinates(f"The plate solution could not place that position: {exc}")
            return
        if index != solved:
            alignment = self.session.alignment
            moved = None if alignment is None else alignment.transform([xy], solved, index)
            if moved is None:
                self._report_coordinates(
                    f"Frame {index} is not matched to the solved frame {solved}."
                )
                return
            xy = (float(moved[0][0]), float(moved[0][1]))
        self._select_at_pixel(xy, mode)

    def _select_at_pixel(self, xy: tuple[float, float], mode: str) -> None:
        index = self._current_frame
        image = self.session.image_stack[index]
        height, width = image.shape
        if not (0 <= xy[0] <= width - 1 and 0 <= xy[1] <= height - 1):
            self._report_coordinates(
                f"({xy[0]:.0f}, {xy[1]:.0f}) is outside the {width}×{height} image."
            )
            return
        fwhm = self._fwhm(index)
        found = star_at(image, xy, fwhm, self._frame_stars(index))
        if found is None:
            self._report_coordinates(
                f"No star within {snap_radius(fwhm):.0f} px of ({xy[0]:.1f}, {xy[1]:.1f})."
            )
            return
        if self._apply_pick(found, mode):
            self._coordinate_dialog.accept()

    def _set_picking(self, mode: str) -> None:
        if mode != "none" and self.session.image_stack is None:
            self._bottom.set_status("Load images before picking a star.")
            mode = "none"
        self._canvas.set_interaction_mode(mode)
        self._star_table.set_picking(mode)
        if mode != "none":
            self._bottom.set_status("Click a star on the image — Esc cancels")

    def _cancel_picking(self) -> None:
        if self._canvas._interaction_mode != "none":
            self._set_picking("none")
            self._bottom.set_status("Selection cancelled")

    def _show_cutout(self, xy: tuple[float, float], title: str) -> None:
        """Show the zoomed view of a reference-frame position on the current frame."""
        index = self._current_frame
        if index != self.session.reference_frame:
            moved = self.session.alignment.transform([xy], self.session.reference_frame, index)
            if moved is None:
                return
            xy = (float(moved[0][0]), float(moved[0][1]))
        self._star_table.show_cutout(self.session.image_stack[index], xy, title)

    def _fwhm(self, index: int) -> float:
        if self.session.alignment is not None:
            return self.session.alignment.fwhm
        stars = self._frame_stars(index)
        if stars is not None:
            return float(stars.meta["fwhm"])
        return estimate_fwhm(self.session.image_stack[index])

    def _locate_click(
        self, x: float, y: float, index: int
    ) -> tuple[float, float] | None:
        """Turn a click on frame *index* into a star position."""
        found = locate_star(
            self.session.image_stack[index], (x, y), self._fwhm(index), self._frame_stars(index)
        )
        if found is None:
            logger.warning("No star at (%.0f, %.0f) on this frame.", x, y)
        return found

    def _warn_if_saturated(self, xy: tuple[float, float]) -> None:
        session = self.session
        if session.alignment is None:
            return
        frames = count_saturated_frames(
            session.image_stack, session.alignment, xy, session.reference_frame,
            saturation_level(session.image_stack, session.headers),
        )
        if frames:
            logger.warning(
                "The star at (%.0f, %.0f) is saturated on %d of %d frames; "
                "it will distort the light curve.",
                xy[0], xy[1], frames, session.image_stack.shape[0],
            )

    def _to_reference(
        self, xy: tuple[float, float], index: int
    ) -> tuple[float, float] | None:
        """Express a position picked on frame *index* in reference-frame pixels."""
        reference = self.session.reference_frame
        if index == reference:
            return xy
        alignment = self.session.alignment
        moved = None if alignment is None else alignment.transform([xy], index, reference)
        if moved is None:
            logger.warning(
                "Cannot select on frame %d: it is not matched to frame %d yet.",
                index, reference,
            )
            return None
        return (float(moved[0][0]), float(moved[0][1]))

    # ------------------------------------------------------------------
    # Clear handlers
    # ------------------------------------------------------------------

    def _on_target_cleared(self) -> None:
        self._star_table.hide_cutout()
        self.session.target_xy = None
        self.session.comparison_xys = []
        self._star_table.clear_target()
        self._star_table.clear_comparisons()
        self._phot_panel.clear_target()
        self._phot_panel.clear_comparison_stars()
        self._refresh_overlays()

    def _on_comparisons_cleared(self) -> None:
        self.session.comparison_xys = []
        self._star_table.clear_comparisons()
        self._phot_panel.clear_comparison_stars()
        self._refresh_overlays()

    def _on_aperture_changed(self, radius: float, inner: float, outer: float) -> None:
        self._canvas.set_aperture_params(radius, inner, outer)

    # ------------------------------------------------------------------
    # Plate solve
    # ------------------------------------------------------------------

    def _on_badge_clicked(self, index: int) -> None:
        """Flash the pane associated with the clicked badge index."""
        pane_map = {
            0: self._left_pane,      # LOADED  → Sequence pane
            1: self._metrics_pane,   # SOLVED  → Metrics pane
            2: self._star_pane,      # PHOTOMETRY → Stars pane
        }
        pane = pane_map.get(index)
        if pane is not None and hasattr(pane, "flash_highlight"):
            pane.flash_highlight()

    def _on_solve_requested(self) -> None:
        """Triggered by MetricsPane 'Solve Field' button."""
        self._metrics_pane.set_solving_state(True)
        self._badge_bar.set_stage_active(1)
        self._bottom.set_status("Plate solving…")
        self.session.wcs_frame = self._current_frame
        # Delegate to the inspector's internal solve slot
        self._inspector._on_solve_clicked()  # type: ignore[attr-defined]

    def _on_solve_complete(self, wcs: object) -> None:
        logger.info("Plate solve worker finished, result received")
        logger.info("WCS result type: %s", type(wcs))
        self._metrics_pane.set_solving_state(False)
        self._badge_bar.set_stage_complete(1)
        self._badge_bar.set_stage_active(2)
        self._bottom.set_status("Plate solved — querying catalogs…")
        logger.info("Plate solve complete; dispatching catalog queries.")

        # Update MetricsPane with WCS info
        self._update_metrics_wcs(wcs)

        self._dispatch_catalog_query(wcs)

    def _on_solve_error(self, tb: str) -> None:
        """Handle a plate-solve worker failure — always unblock the UI."""
        last_line = tb.strip().splitlines()[-1] if tb.strip() else "Unknown error"
        logger.error("Plate solve failed: %s", last_line)
        self._metrics_pane.set_solving_state(False)
        self._metrics_pane.set_solve_error(last_line)
        self._bottom.set_status(f"Plate solve failed: {last_line}")

    def _update_metrics_wcs(self, wcs: object) -> None:
        """Extract RA/Dec/scale from WCS and push to MetricsPane."""
        logger.info("update_wcs called with wcs=%s", wcs)
        try:
            from astropy.wcs.utils import proj_plane_pixel_scales
            import astropy.units as u
            import numpy as np

            h = getattr(wcs, "array_shape", None) or (0, 0)
            cy, cx = (h[0] / 2, h[1] / 2) if h[0] else (0, 0)
            sky = wcs.pixel_to_world(cx, cy)  # type: ignore[attr-defined]
            ra_str  = sky.ra.to_string(unit=u.hour, sep="hms", precision=2)   # type: ignore[attr-defined]
            dec_str = sky.dec.to_string(sep="°'\"", precision=1, alwayssign=True)  # type: ignore[attr-defined]

            scales = proj_plane_pixel_scales(wcs)  # type: ignore[arg-type]
            scale_arcsec = float(np.mean(scales) * 3600)
            scale_str = f"{scale_arcsec:.3f} ″/px"

            rotation = getattr(wcs.wcs, "crota", None)  # type: ignore[attr-defined]
            rot_str = f"PA {float(rotation[1]):.1f}°" if rotation is not None else ""

            self._metrics_pane.update_wcs(ra_str, dec_str, scale_str, rot_str)
            self._metrics_pane.set_subtitle(f"ASTAP · WCS loaded  {rot_str}".strip())
        except Exception as exc:
            logger.warning("Plate solution could not be displayed: %s", exc)

    def _dispatch_catalog_query(self, wcs: object) -> None:
        from photon.workers.catalog_worker import CatalogWorker
        sm = get_settings_manager()
        radius = float(sm.get("catalog/search_radius_arcmin"))
        worker = CatalogWorker(wcs=wcs, radius_arcmin=radius)
        worker.signals.result.connect(self._on_catalog_results)
        worker.signals.error.connect(
            lambda tb: logger.warning("Catalog query failed. %s", tb)
        )
        QThreadPool.globalInstance().start(worker)

    def _on_catalog_results(self, results: dict) -> None:
        import math
        self.session.catalog_matches = results

        n_simbad = len(results.get("simbad") or [])
        n_gaia   = len(results.get("gaia")   or [])
        n_vsx    = len(results.get("vsx")    or [])
        self._bottom.set_status(
            f"Catalogs loaded — SIMBAD {n_simbad}, Gaia {n_gaia}, VSX {n_vsx}"
        )
        logger.info("Catalog results: SIMBAD=%d, Gaia=%d, VSX=%d", n_simbad, n_gaia, n_vsx)

        self._refresh_catalog_overlay()

        self._update_comparison_catalog_names(results)

    def _update_comparison_catalog_names(self, results: dict) -> None:
        import numpy as np
        from astropy.coordinates import SkyCoord
        import astropy.units as u

        wcs      = self.session.wcs
        comp_xys = self.session.comparison_xys
        if wcs is None or not comp_xys:
            return
        if self.session.reference_frame != self.session.wcs_frame:
            alignment = self.session.alignment
            moved = None if alignment is None else alignment.transform(
                comp_xys, self.session.reference_frame, self.session.wcs_frame
            )
            if moved is None:
                return
            comp_xys = [(float(x), float(y)) for x, y in moved]

        name_map: dict[int, str] = {}
        cat_ra:   list[float] = []
        cat_dec:  list[float] = []
        cat_name: list[str]   = []

        for cat_key in ("simbad", "vsx"):
            tbl = results.get(cat_key)
            if tbl is None or len(tbl) == 0 or "name" not in tbl.colnames:
                continue
            ra_col  = tbl["ra"]
            dec_col = tbl["dec"]
            names   = tbl["name"]

            for i in range(len(tbl)):
                try:
                    ra_v  = ra_col[i]
                    dec_v = dec_col[i]
                    if isinstance(ra_v, (bytes, str)):
                        sc = SkyCoord(str(ra_v), str(dec_v), unit=(u.hourangle, u.deg))
                        cat_ra.append(float(sc.ra.deg))
                        cat_dec.append(float(sc.dec.deg))
                    else:
                        cat_ra.append(float(ra_v))
                        cat_dec.append(float(dec_v))
                    cat_name.append(str(names[i]).strip())
                except Exception as exc:
                    logger.warning("Skipped a %s catalog entry: %s", cat_key, exc)

        if not cat_ra:
            return

        cat_ra_arr  = np.array(cat_ra,  dtype=float)
        cat_dec_arr = np.array(cat_dec, dtype=float)

        try:
            cat_coords = SkyCoord(cat_ra_arr, cat_dec_arr, unit=u.deg)
            cat_xs, cat_ys = wcs.world_to_pixel(cat_coords)
            cat_xs = np.asarray(cat_xs, dtype=float)
            cat_ys = np.asarray(cat_ys, dtype=float)
        except Exception as exc:
            logger.warning("Could not match catalog names to stars: %s", exc)
            return

        MATCH_RADIUS_PX = 5.0
        for c_idx, (cx, cy) in enumerate(comp_xys):
            dx   = cat_xs - cx
            dy   = cat_ys - cy
            dist = np.sqrt(dx * dx + dy * dy)
            best = int(np.argmin(dist))
            if dist[best] < MATCH_RADIUS_PX:
                name_map[c_idx] = cat_name[best]

        if name_map:
            self._star_table.update_comparison_catalog_names(name_map)
            self._phot_panel.update_comparison_catalog_names(name_map)

    def _auto_select_comparisons(self) -> None:
        session = self.session
        if session.target_xy is None:
            self._bottom.set_status("Select a target star first.")
            return
        if session.alignment is None:
            self._bottom.set_status("Still matching stars across frames — try again shortly.")
            return
        stars = self._frame_stars(session.reference_frame)
        sm = get_settings_manager()
        margin = float(sm.get("photometry/annulus_outer_px"))
        candidates = select_comparison_stars(
            stars,
            session.target_xy[0],
            session.target_xy[1],
            min_snr=sm.get("photometry/min_comparison_snr"),
            max_stars=200,
            image_shape=session.image_stack.shape[1:],
            edge_margin_px=margin,
            saturation_fraction=None,
        )
        positions = [
            (float(r["x_centroid"]), float(r["y_centroid"])) for r in candidates
        ]
        self._bottom.set_status("Checking comparison stars on every frame…")
        worker = ComparisonWorker(
            session.image_stack,
            session.alignment,
            positions,
            reference_frame=session.reference_frame,
            margin=margin,
            saturation=saturation_level(session.image_stack, session.headers),
            max_stars=sm.get("photometry/max_comparison_stars"),
        )
        generation = self._load_generation
        worker.signals.result.connect(
            lambda result: self._on_comparisons_screened(generation, result)
        )
        worker.signals.error.connect(
            lambda tb: logger.error("Comparison selection failed. %s", tb)
        )
        QThreadPool.globalInstance().start(worker)

    def _on_comparisons_screened(self, generation: int, result: object) -> None:
        if generation != self._load_generation or self.session.target_xy is None:
            return
        xys, rejections = result  # type: ignore[misc]
        if not xys:
            logger.warning(
                "No suitable comparison star: every candidate was saturated, "
                "left the image or was not visible on some frame."
            )
            return
        self.session.comparison_xys = xys
        self._star_table.set_comparisons(xys)
        self._phot_panel.set_comparisons(xys)
        self._refresh_overlays()
        rejected = sum(bool(r) for r in rejections)
        self._bottom.set_status(
            f"Selected {len(xys)} comparison stars ({rejected} rejected as unusable)"
        )

    # ------------------------------------------------------------------

    def _run_photometry(self) -> None:
        if (
            self.session.image_stack is None
            or self.session.target_xy is None
            or not self.session.comparison_xys
        ):
            return
        if self.session.alignment is None:
            self._bottom.set_status("Still matching stars across frames — try again shortly.")
            return

        self._star_table.set_running(True)
        self._phot_panel.set_running(True)
        self._badge_bar.set_stage_active(2)
        self._bottom.set_status("Running photometry…")

        ap_r, ann_in, ann_out = self._star_table.get_aperture_params()

        obs_times = self._read_times()

        # Keeping a hot-pixel frame was a judgement about these particular stars.
        stars = (tuple(self.session.target_xy), tuple(map(tuple, self.session.comparison_xys)))
        if stars != self.session.unflagged_for:
            self.session.unflagged_frames.clear()
            self.session.unflagged_for = stars

        worker = PhotometryWorker(
            self.session.image_stack,
            self.session.target_xy,
            self.session.comparison_xys,
            aperture_radius=ap_r,
            annulus_inner=ann_in,
            annulus_outer=ann_out,
            observation_times=obs_times,
            frame_flags=self.session.frame_flags,
            alignment=self.session.alignment,
            reference_frame=self.session.reference_frame,
            unflagged=self.session.unflagged_frames,
        )
        worker.signals.result.connect(self._on_phot_worker_done)
        worker.signals.error.connect(self._on_phot_error)
        # Safety net: always re-enable run button when worker finishes
        worker.signals.finished.connect(
            lambda: self._star_table.set_running(False)
        )
        QThreadPool.globalInstance().start(worker)

    def _read_times(self) -> object | None:
        """Return mid-exposure times, or ``None`` after telling the user why not."""
        self._time_note = ""
        try:
            info = read_observation_times(self.session.headers)
        except ValueError as exc:
            self._time_note = f"Times unreadable, plotting against frame number: {exc}"
            logger.warning(self._time_note)
            return None
        for message in info.warnings:
            logger.warning(message)
        self._time_note = " ".join(info.warnings)
        return info.times

    def _on_phot_worker_done(self, payload: object) -> None:
        logger.info("Photometry worker finished, result received")
        try:
            self._phot_panel.on_photometry_done(payload)  # type: ignore[arg-type]
        except Exception as exc:
            logger.error("on_photometry_done raised: %s", exc)
            self._star_table.set_running(False)
            self._bottom.set_status(f"Photometry result error: {exc}")

    def _on_phot_error(self, traceback_str: str) -> None:
        last_line = traceback_str.strip().splitlines()[-1] if traceback_str.strip() else "Unknown error"
        logger.error("Photometry failed: %s\n%s", last_line, traceback_str)
        self._star_table.set_running(False)
        self._phot_panel.set_running(False)
        self._bottom.set_status(f"Photometry error: {last_line}")
        QMessageBox.warning(self, "Photometry Error", last_line)

    def _on_photometry_complete(self, result: dict) -> None:
        self.session.photometry_result = result.get("photometry")
        lc = result.get("light_curve")
        self.session.light_curve = lc

        # Update MetricsPane — extract scalar values from numpy arrays
        try:
            phot = result.get("photometry") or {}
            scatter = float(phot.get("scatter", 0.0))

            flux_arr = phot.get("target_flux", None)
            flux_val = _first_finite(flux_arr)
            flux_str = f"{flux_val:.0f}" if flux_val is not None else "—"

            mag_arr = phot.get("differential_mag", None)
            mag_val = _first_finite(mag_arr)
            mag_str = f"{mag_val:.4f}" if mag_val is not None else "—"

            if lc is not None:
                scatter = _unflagged_scatter(lc)
            scatter_str = f"{scatter:.4f}"
            self._metric_strings = (flux_str, mag_str)
            self._metrics_pane.update_photometry(flux_str, mag_str, scatter_str)
        except Exception as exc:
            logger.error("MetricsPane photometry update failed: %s", exc)
            scatter = 0.0

        if lc is not None:
            try:
                self._lc_panel.update_light_curve(lc, self._time_note)
                self._lc_panel.setVisible(True)
            except Exception as exc:
                logger.error("Light curve update failed: %s", exc)

        self._star_table.set_running(False)
        self._badge_bar.set_stage_complete(2)
        self._badge_bar.set_stage_active(3)
        note = f"  —  {self._time_note}" if self._time_note else ""
        reasons = (result.get("photometry") or {}).get("frame_reasons", [])
        skipped = [(i, r) for i, r in enumerate(reasons) if r]
        if skipped:
            note = f"  —  skipped {len(skipped)} frame(s), first: #{skipped[0][0]} {skipped[0][1]}" + note
        hot = 0
        if lc is not None and "hot_pixel" in lc.colnames:
            hot = sum(bool(str(r)) and bool(f) for r, f in zip(lc["hot_pixel"], lc["flagged"]))
        if hot:
            note = f"  —  {hot} frame(s) flagged for hot pixels (click a point to unflag)" + note
        self._bottom.set_status(f"Photometry complete — scatter {scatter:.4f} mag{note}")

    def _on_frame_flagged(self, frame_index: int, flagged: bool) -> None:
        import numpy as np
        if self.session.image_stack is None:
            return
        n = self.session.image_stack.shape[0]
        if self.session.frame_flags is None:
            self.session.frame_flags = np.zeros(n, dtype=bool)
        if 0 <= frame_index < n:
            self.session.frame_flags[frame_index] = flagged
        if flagged:
            self.session.unflagged_frames.discard(frame_index)
        else:
            self.session.unflagged_frames.add(frame_index)
        lc = self.session.light_curve
        if lc is None:
            return
        scatter = _unflagged_scatter(lc)
        self._metrics_pane.update_photometry(*self._metric_strings, f"{scatter:.4f}")
        self._bottom.set_status(
            f"Frame {frame_index} {'flagged' if flagged else 'unflagged'} — "
            f"scatter {scatter:.4f} mag"
        )
