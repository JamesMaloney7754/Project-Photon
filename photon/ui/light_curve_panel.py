"""Light curve display panel — interactive matplotlib plot of differential flux."""

from __future__ import annotations

import logging
import textwrap
from pathlib import Path
from typing import Any, Optional

import numpy as np
from astropy.time import Time
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.dates import AutoDateLocator, DateFormatter, date2num
from matplotlib.figure import Figure
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from photon.ui.glass_panel import GlassPanel
from photon.ui.theme import Colors, Typography

logger = logging.getLogger(__name__)


class LightCurvePanel(GlassPanel):
    """Interactive light curve plot embedded in a glass panel.

    Displays differential magnitudes vs. time.  Left-clicking a point
    flags/unflags that frame.

    Signals
    -------
    frame_flagged : Signal(int, bool)
        Emitted when the user flags or unflags a point.  Carries
        ``(frame_index, is_flagged)``.
    """

    frame_flagged: Signal = Signal(int, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )

        self._light_curve: Any = None  # astropy Table
        self._hover_annotation: Any = None
        self._sc_good: Any = None
        self._sc_flag: Any = None
        self._median_line: Any = None
        self._fade_anim: Any = None   # FuncAnimation kept alive until complete

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(6)

        # ── Header row ────────────────────────────────────────────────────
        hdr = QHBoxLayout()
        title_lbl = QLabel("Light Curve")
        title_lbl.setStyleSheet(
            f"color: {Colors.TEXT_PRIMARY};"
            f"font-size: {Typography.SIZE_MD}px;"
            f"font-weight: {Typography.WEIGHT_SEMIBOLD};"
            f"background-color: transparent;"
        )
        hdr.addWidget(title_lbl)

        self._note_lbl = QLabel("")
        self._note_lbl.setStyleSheet(
            f"color: {Colors.WARNING};"
            f"font-size: {Typography.SIZE_SM}px;"
            f"background-color: transparent;"
        )
        self._note_lbl.setWordWrap(True)
        hdr.addWidget(self._note_lbl, 1)

        self._rms_lbl = QLabel("RMS: —")
        self._rms_lbl.setStyleSheet(
            f"color: {Colors.TEXT_GOLD};"
            f"font-family: {Typography.FONT_MONO};"
            f"font-size: {Typography.SIZE_SM}px;"
            f"background-color: transparent;"
        )
        hdr.addWidget(self._rms_lbl)

        self._export_btn = QPushButton("Export CSV")
        self._export_btn.setFlat(True)
        self._export_btn.setFixedHeight(26)
        self._export_btn.clicked.connect(self._on_export)
        hdr.addWidget(self._export_btn)

        root.addLayout(hdr)

        # ── Matplotlib canvas ─────────────────────────────────────────────
        bg = Colors.CANVAS_BG
        self._fig = Figure(facecolor=bg, tight_layout=True)
        self._ax = self._fig.add_subplot(111)
        self._setup_axes()
        self._mpl_canvas = FigureCanvas(self._fig)
        self._mpl_canvas.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._mpl_canvas.mpl_connect("button_press_event", self._on_click)
        self._mpl_canvas.mpl_connect("motion_notify_event", self._on_hover)
        root.addWidget(self._mpl_canvas, 1)

        # ── Toolbar row ───────────────────────────────────────────────────
        tb = QHBoxLayout()
        self._reset_zoom_btn = QPushButton("Reset Zoom")
        self._reset_zoom_btn.setFlat(True)
        self._reset_zoom_btn.setFixedHeight(24)
        self._reset_zoom_btn.clicked.connect(self._reset_zoom)
        tb.addWidget(self._reset_zoom_btn)

        self._unflag_all_btn = QPushButton("Unflag all")
        self._unflag_all_btn.setFlat(True)
        self._unflag_all_btn.setFixedHeight(24)
        self._unflag_all_btn.clicked.connect(self._unflag_all)
        tb.addWidget(self._unflag_all_btn)

        self._show_flagged_cb = QCheckBox("Show flagged")
        self._show_flagged_cb.setChecked(True)
        self._show_flagged_cb.stateChanged.connect(self._replot)
        self._show_flagged_cb.setStyleSheet(f"color: {Colors.TEXT_SECONDARY}; background-color: transparent;")
        tb.addWidget(self._show_flagged_cb)
        self._hot_lbl = QLabel("")
        self._hot_lbl.setStyleSheet(
            f"color: {Colors.WARNING}; font-size: {Typography.SIZE_SM}px;"
            f"background-color: transparent;"
        )
        self._hot_lbl.setWordWrap(True)
        tb.addWidget(self._hot_lbl, 1)
        tb.addStretch()

        root.addLayout(tb)

        # Connect scroll wheel for zoom
        self._mpl_canvas.mpl_connect("scroll_event", self._on_scroll)

    # ------------------------------------------------------------------
    # Axes setup
    # ------------------------------------------------------------------

    def _setup_axes(self) -> None:
        ax = self._ax
        ax.set_facecolor("#080c10")
        ax.tick_params(
            colors=Colors.TEXT_SECONDARY,
            labelsize=Typography.SIZE_XS,
            which="both",
        )
        for spine in ax.spines.values():
            spine.set_edgecolor(Colors.BORDER)
        ax.set_xlabel("Frame number", color=Colors.TEXT_SECONDARY, fontsize=Typography.SIZE_XS)
        ax.set_ylabel("Differential Magnitude", color=Colors.TEXT_SECONDARY,
                      fontsize=Typography.SIZE_XS)
        ax.yaxis.set_inverted(True)
        ax.grid(True, color="white", alpha=0.05, linewidth=0.5, linestyle="--")
        ax.set_title("", color=Colors.TEXT_SECONDARY)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def update_light_curve(self, light_curve: Any, note: str = "") -> None:
        """Render a new light curve with a 200 ms fade-in animation.

        Parameters
        ----------
        light_curve : astropy.table.Table
            Table with columns ``time``, ``mag``, ``mag_err``, ``flagged``,
            ``frame_index``.
        note : str
            Caveat to show beside the title, e.g. why times are unavailable.
        """
        from matplotlib.animation import FuncAnimation

        self._light_curve = light_curve
        self._note_lbl.setText(note)

        # Stop any previous fade animation so it doesn't fight the new one.
        if self._fade_anim is not None:
            try:
                self._fade_anim.event_source.stop()
            except Exception as exc:
                logger.debug("No running fade to stop: %s", exc)
            self._fade_anim = None

        self._replot()

        # Start scatter artists at alpha=0 then animate to final alpha.
        sc_good = self._sc_good
        sc_flag = self._sc_flag
        if sc_good is not None:
            sc_good.set_alpha(0.0)
        if sc_flag is not None:
            sc_flag.set_alpha(0.0)

        def _step(frame_num: int) -> None:
            progress = (frame_num + 1) / 10
            if sc_good is not None:
                sc_good.set_alpha(progress * 0.85)
            if sc_flag is not None:
                sc_flag.set_alpha(progress * 0.5)

        self._fade_anim = FuncAnimation(
            self._fig,
            _step,
            frames=10,
            interval=20,   # 20 ms × 10 frames = 200 ms total
            blit=False,
            repeat=False,
        )

    def export_csv(self, path: Path) -> None:
        """Write the current light curve to a CSV file.

        Parameters
        ----------
        path : Path
            Destination CSV file path.
        """
        if self._light_curve is None:
            return
        self._light_curve.write(str(path), format="ascii.csv", overwrite=True)
        logger.info("Light curve exported to %s", path)

    # ------------------------------------------------------------------
    # Private plotting
    # ------------------------------------------------------------------

    def _x_axis(self) -> tuple[np.ndarray, str]:
        """Return the x values and axis label: UTC when times exist, else frame number."""
        times = self._light_curve["time"]
        if isinstance(times, Time):
            return np.asarray(date2num(times.utc.datetime), dtype=float), "Time (UTC)"
        return np.asarray(self._light_curve["frame_index"], dtype=float), "Frame number"

    def _replot(self) -> None:
        """Replot the light curve from the stored table."""
        if self._light_curve is None:
            return

        ax = self._ax
        ax.cla()
        self._setup_axes()
        # cla() removed the old artists.
        self._sc_good = self._sc_flag = self._hover_annotation = None

        lc = self._light_curve
        times, x_label = self._x_axis()
        ax.set_xlabel(x_label, color=Colors.TEXT_SECONDARY, fontsize=Typography.SIZE_XS)
        if x_label.startswith("Time"):
            locator = AutoDateLocator()
            ax.xaxis.set_major_locator(locator)
            ax.xaxis.set_major_formatter(DateFormatter("%H:%M"))
        mags    = np.asarray(lc["mag"], dtype=float)
        flags   = np.asarray(lc["flagged"], dtype=bool)
        good    = ~flags & np.isfinite(mags)

        # Unflagged points
        if good.any():
            self._sc_good = ax.scatter(
                times[good], mags[good],
                color="#7c3aed",   # Colors.VIOLET
                s=20, alpha=0.85, zorder=3, picker=5,
            )

        # Flagged points: hot-pixel frames are diamonds, others crosses.
        hot = self._hot_mask()
        if self._show_flagged_cb.isChecked():
            if (flags & ~hot).any():
                self._sc_flag = ax.scatter(
                    times[flags & ~hot], mags[flags & ~hot],
                    color=Colors.DANGER, s=20, alpha=0.5, marker="x", zorder=2, picker=5,
                )
            if (flags & hot).any():
                ax.scatter(
                    times[flags & hot], mags[flags & hot],
                    color=Colors.WARNING, s=26, marker="D", zorder=2, picker=5,
                )
        # A ring marks a hot-pixel frame the user kept.
        if (good & hot).any():
            ax.scatter(
                times[good & hot], mags[good & hot],
                facecolors="none", edgecolors=Colors.WARNING, s=60, zorder=4,
            )

        # Median line
        if good.any():
            med = float(np.median(mags[good]))
            ax.axhline(med, color=Colors.TEXT_SECONDARY, linewidth=0.8,
                       alpha=0.5, linestyle="--")

        # Error bars
        if "mag_err" in lc.colnames and good.any():
            errs = np.asarray(lc["mag_err"], dtype=float)
            ax.errorbar(
                times[good], mags[good], yerr=errs[good],
                fmt="none", ecolor="#7c3aed", alpha=0.4, capsize=0,
            )

        self._update_labels(good, hot)
        self._mpl_canvas.draw_idle()

    def _hot_mask(self) -> np.ndarray:
        lc = self._light_curve
        if "hot_pixel" not in lc.colnames:
            return np.zeros(len(lc), dtype=bool)
        return np.array([bool(str(r)) for r in lc["hot_pixel"]])

    def _update_labels(self, good: np.ndarray, hot: np.ndarray) -> None:
        mags = np.asarray(self._light_curve["mag"], dtype=float)
        if good.sum() > 1:
            self._rms_lbl.setText(f"RMS: {float(np.std(mags[good])):.4f} mag")
        else:
            self._rms_lbl.setText("RMS: —")
        if hot.any():
            self._hot_lbl.setText(
                f"◆ hot pixels: {int((hot & ~good).sum())} left out, "
                f"{int((hot & good).sum())} kept. Click a point to change."
            )
        else:
            self._hot_lbl.setText("")

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def _on_click(self, event: Any) -> None:
        """Flag/unflag a point on left-click."""
        if event.button != 1 or self._light_curve is None:
            return
        if event.xdata is None or event.ydata is None:
            return

        lc = self._light_curve
        times, _ = self._x_axis()
        mags  = np.asarray(lc["mag"], dtype=float)
        flags = np.asarray(lc["flagged"], dtype=bool)

        # Find nearest point in data coordinates
        try:
            ax = self._ax
            xlim = ax.get_xlim()
            ylim = ax.get_ylim()
            x_range = max(xlim[1] - xlim[0], 1e-6)
            y_range = max(abs(ylim[1] - ylim[0]), 1e-6)
            dx = (times - event.xdata) / x_range
            dy = (mags  - event.ydata) / y_range
            dist = np.nan_to_num(np.sqrt(dx**2 + dy**2), nan=np.inf)
            if not self._show_flagged_cb.isChecked():
                dist = np.where(flags, np.inf, dist)
            idx = int(np.argmin(dist))
            if dist[idx] > 0.05:
                return
        except Exception:
            return

        # Toggle flag
        self._set_flag(idx, not bool(flags[idx]))
        self._replot()
        self.frame_flagged.emit(int(lc["frame_index"][idx]), bool(lc["flagged"][idx]))

    def _set_flag(self, row: int, flagged: bool) -> None:
        lc = self._light_curve
        lc["flagged"][row] = flagged
        if "reason" in lc.colnames:
            hot = str(lc["hot_pixel"][row]) if "hot_pixel" in lc.colnames else ""
            lc["reason"][row] = hot or ("flagged by you" if flagged else "")

    def _on_hover(self, event: Any) -> None:
        """Show an annotation tooltip on hover."""
        if event.xdata is None or self._light_curve is None:
            if self._hover_annotation is not None:
                self._hover_annotation.set_visible(False)
                self._mpl_canvas.draw_idle()
            return

        lc = self._light_curve
        times, _ = self._x_axis()
        mags  = np.asarray(lc["mag"], dtype=float)

        ax = self._ax
        xlim = ax.get_xlim()
        ylim = ax.get_ylim()
        x_range = max(xlim[1] - xlim[0], 1e-6)
        y_range = max(abs(ylim[1] - ylim[0]), 1e-6)
        dx = (times - event.xdata) / x_range
        dy = (mags  - event.ydata) / y_range
        dist = np.nan_to_num(np.sqrt(dx**2 + dy**2), nan=np.inf)
        idx = int(np.argmin(dist))

        if dist[idx] > 0.04:
            if self._hover_annotation is not None:
                self._hover_annotation.set_visible(False)
                self._mpl_canvas.draw_idle()
            return

        mag_val  = float(mags[idx])
        frame_no = int(lc["frame_index"][idx])
        snr_val  = ""

        when = lc["time"][idx]
        clock = f"\n{when.utc.strftime('%H:%M:%S')} UT" if isinstance(when, Time) else ""
        ann_text = f"Frame {frame_no}{clock}\nMag: {mag_val:.4f}"
        if "reason" in lc.colnames and str(lc["reason"][idx]):
            state = "Left out" if lc["flagged"][idx] else "Kept"
            why = textwrap.fill(str(lc["reason"][idx]), 36)
            ann_text += f"\n{state}: {why}"
        if self._hover_annotation is None:
            self._hover_annotation = ax.annotate(
                ann_text,
                xy=(times[idx], mags[idx]),
                xytext=(12, -20),
                textcoords="offset points",
                fontsize=Typography.SIZE_XS,
                color=Colors.TEXT_PRIMARY,
                bbox=dict(boxstyle="round,pad=0.4", fc=Colors.SURFACE_RAISED,
                          ec=Colors.VIOLET, alpha=0.9),
            )
        else:
            self._hover_annotation.set_text(ann_text)
            self._hover_annotation.xy = (times[idx], mags[idx])
            self._hover_annotation.set_visible(True)

        self._mpl_canvas.draw_idle()

    def _on_scroll(self, event: Any) -> None:
        """Zoom X axis on scroll wheel."""
        if event.xdata is None:
            return
        ax = self._ax
        xlim = ax.get_xlim()
        xrange = xlim[1] - xlim[0]
        factor = 0.9 if event.button == "up" else 1.1
        cx = event.xdata
        ax.set_xlim(cx - (cx - xlim[0]) * factor, cx + (xlim[1] - cx) * factor)
        self._mpl_canvas.draw_idle()

    def _reset_zoom(self) -> None:
        self._ax.autoscale()
        self._mpl_canvas.draw_idle()

    def _unflag_all(self) -> None:
        lc = self._light_curve
        if lc is None:
            return
        mags = np.asarray(lc["mag"], dtype=float)
        rows = np.nonzero(np.asarray(lc["flagged"], dtype=bool) & np.isfinite(mags))[0]
        for row in rows:
            self._set_flag(int(row), False)
        self._replot()
        for row in rows:
            self.frame_flagged.emit(int(lc["frame_index"][row]), False)

    def _on_export(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Light Curve", "", "CSV Files (*.csv)"
        )
        if path:
            self.export_csv(Path(path))
