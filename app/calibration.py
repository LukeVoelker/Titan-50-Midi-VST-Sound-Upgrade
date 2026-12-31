"""
SoundJam - touch screen calibration.

Linux applies a 2x3 affine matrix to every touch (libinput's
LIBINPUT_CALIBRATION_MATRIX udev property, in normalised 0..1 coordinates).
We show four targets, record where the taps actually arrive, solve for the
matrix that would have put them on the targets, and hand it to the root helper
`soundjam-touchcal`, which writes the udev rule and re-adds the device.
A keep-or-revert countdown protects against a bad matrix.

Pure math lives in `solve_matrix` (unit-tested); the wizard is a QWidget overlay.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QWidget

log = logging.getLogger("soundjam.touch")

IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
HELPER = "/usr/local/bin/soundjam-touchcal"
RULE_FILE = "/etc/udev/rules.d/99-soundjam-touch.rules"


# --------------------------------------------------------------------------- #
# math
# --------------------------------------------------------------------------- #

def apply_matrix(m, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return a * x + b * y + c, d * x + e * y + f


def invert_matrix(m):
    a, b, c, d, e, f = m
    det = a * e - b * d
    if abs(det) < 1e-9:
        return IDENTITY
    ia, ib, id_, ie = e / det, -b / det, -d / det, a / det
    ic = -(ia * c + ib * f)
    if_ = -(id_ * c + ie * f)
    return (ia, ib, ic, id_, ie, if_)


def _lstsq3(rows: list[tuple[float, float, float]], rhs: list[float]) -> tuple[float, float, float]:
    """Least squares for 3 unknowns: minimise |A x - b| via normal equations (3x3 solve)."""
    ata = [[0.0] * 3 for _ in range(3)]
    atb = [0.0] * 3
    for r, bval in zip(rows, rhs):
        for i in range(3):
            atb[i] += r[i] * bval
            for j in range(3):
                ata[i][j] += r[i] * r[j]
    # Gaussian elimination with partial pivoting
    m = [ata[i] + [atb[i]] for i in range(3)]
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            raise ValueError("degenerate calibration points")
        m[col], m[piv] = m[piv], m[col]
        for r in range(3):
            if r != col:
                k = m[r][col] / m[col][col]
                for cc in range(col, 4):
                    m[r][cc] -= k * m[col][cc]
    return tuple(m[i][3] / m[i][i] for i in range(3))  # type: ignore[return-value]


def solve_matrix(targets: list[tuple[float, float]], touches: list[tuple[float, float]],
                 current=IDENTITY) -> tuple[float, ...]:
    """
    targets: where we asked the user to tap (normalised screen coords 0..1)
    touches: where the taps arrived (normalised, already transformed by `current`)
    Returns the libinput matrix (a b c d e f) that maps raw device coords onto the targets.
    """
    if len(targets) < 3 or len(targets) != len(touches):
        raise ValueError("need at least 3 point pairs")
    inv = invert_matrix(current)
    raw = [apply_matrix(inv, x, y) for x, y in touches]          # undo the current calibration
    rows = [(rx, ry, 1.0) for rx, ry in raw]
    a, b, c = _lstsq3(rows, [t[0] for t in targets])
    d, e, f = _lstsq3(rows, [t[1] for t in targets])
    return (round(a, 5), round(b, 5), round(c, 5), round(d, 5), round(e, 5), round(f, 5))


def is_near_identity(m, tol: float = 0.03) -> bool:
    return all(abs(mv - iv) < tol for mv, iv in zip(m, IDENTITY))


def describe_matrix(m) -> str:
    a, b, _c, d, e, _f = m
    if is_near_identity(m):
        return "no correction needed"
    swapped = abs(b) > 0.7 and abs(d) > 0.7
    if swapped:
        return "axes swapped (rotated 90°)" + (" and mirrored" if (b > 0) == (d > 0) else "")
    parts = []
    if a < 0:
        parts.append("mirrored left-right")
    if e < 0:
        parts.append("mirrored top-bottom")
    if not parts:
        parts.append("offset/scale corrected")
    return ", ".join(parts)


def residual(targets, touches, m, current=IDENTITY) -> float:
    """Largest error (normalised) after applying m: a sanity check on the solution."""
    inv = invert_matrix(current)
    worst = 0.0
    for (tx, ty), (sx, sy) in zip(targets, touches):
        rx, ry = apply_matrix(inv, sx, sy)
        px, py = apply_matrix(m, rx, ry)
        worst = max(worst, abs(px - tx), abs(py - ty))
    return worst


# --------------------------------------------------------------------------- #
# applying it on the device
# --------------------------------------------------------------------------- #

def helper_available() -> bool:
    return os.name == "posix" and os.path.exists(HELPER) and shutil.which("sudo") is not None


def apply_system_matrix(m) -> tuple[bool, str]:
    """Write the udev rule through the root helper and re-add the touch device."""
    if not helper_available():
        return False, "calibration helper not installed (run setup.sh)"
    args = ["sudo", "-n", HELPER, " ".join(f"{v:g}" for v in m)]
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"could not run helper: {exc}"
    if res.returncode != 0:
        return False, (res.stderr or res.stdout).strip()[:200] or f"helper exited {res.returncode}"
    return True, "applied"


def clear_system_matrix() -> tuple[bool, str]:
    return apply_system_matrix(IDENTITY)


# --------------------------------------------------------------------------- #
# wizard overlay
# --------------------------------------------------------------------------- #

class CalibrationWizard(QWidget):
    """
    Full-window overlay. Flow: 4 targets -> compute -> apply -> confirm within
    15 s (tap the green button) else revert. Emits finished(matrix or None).
    """
    finished = Signal(object)   # tuple matrix when kept, None when skipped/reverted

    TARGETS = [(0.12, 0.14), (0.88, 0.14), (0.88, 0.86), (0.12, 0.86)]

    def __init__(self, parent: QWidget, current=IDENTITY, apply_fn=apply_system_matrix, first_run: bool = True):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents, True)
        self.current = tuple(current)
        self.apply_fn = apply_fn
        self.first_run = first_run
        self.step = 0                      # 0..3 targets, 4 = applying/confirm, 5 = done
        self.touches: list[tuple[float, float]] = []
        self.matrix: tuple[float, ...] | None = None
        self.message = ""
        self.deadline = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._last_tap_t = 0.0
        self.setGeometry(parent.rect())
        self.raise_()
        self.show()

    # geometry helpers
    def _skip_rect(self) -> QRectF:
        w, h = self.width(), self.height()
        return QRectF(w / 2 - 110, h - 64, 220, 48)

    def _keep_rect(self) -> QRectF:
        w, h = self.width(), self.height()
        return QRectF(w / 2 - 150, h / 2 - 36, 300, 72)

    def mousePressEvent(self, ev) -> None:
        now = time.monotonic()
        if now - self._last_tap_t < 0.35:      # debounce double events
            return
        self._last_tap_t = now
        pos = ev.position() if hasattr(ev, "position") else QPointF(ev.pos())
        self._tap(pos.x(), pos.y())

    def _tap(self, x: float, y: float) -> None:
        if self.step < 4:
            if self._skip_rect().contains(QPointF(x, y)):
                self._finish(None)
                return
            self.touches.append((x / max(1, self.width()), y / max(1, self.height())))
            self.step += 1
            if self.step == 4:
                self._compute()
            self.update()
        elif self.step == 4:
            if self._keep_rect().contains(QPointF(x, y)):
                self._finish(self.matrix)
            elif self._skip_rect().contains(QPointF(x, y)):
                self._revert()

    def _compute(self) -> None:
        try:
            m = solve_matrix(self.TARGETS, self.touches, self.current)
        except ValueError as exc:
            self.message = f"could not compute: {exc}"
            self.step = 0
            self.touches = []
            return
        err = residual(self.TARGETS, self.touches, m, self.current)
        if err > 0.12:
            self.message = "taps too far off, let's try again"
            self.step = 0
            self.touches = []
            return
        if is_near_identity(m) and is_near_identity(self.current):
            self.message = "Touch is accurate - nothing to change"
            self.matrix = self.current
            self._finish(self.current)
            return
        # combine with the current matrix: the new matrix already includes it (solved on raw coords)
        self.matrix = m
        ok, note = self.apply_fn(m)
        if not ok:
            self.message = f"could not apply: {note}"
            self.step = 5
            QTimer.singleShot(2500, lambda: self._finish(None))
            return
        self.message = describe_matrix(m)
        self.deadline = time.monotonic() + 15
        self.update()

    def _revert(self) -> None:
        self.apply_fn(self.current)
        self.message = "reverted"
        self._finish(None)

    def _tick(self) -> None:
        if self.step == 4 and self.deadline and time.monotonic() > self.deadline:
            self._revert()
            return
        if self.step == 4:
            self.update()

    def _finish(self, result) -> None:
        self._timer.stop()
        self.finished.emit(result)
        self.hide()
        self.deleteLater()

    # painting
    def paintEvent(self, _e) -> None:
        w, h = self.width(), self.height()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), QColor("#060606"))
        green = QColor("#5ad85a")
        text = QColor("#f0f0e0")
        dim = QColor("#9a9a90")
        f = QFont()
        f.setFamilies(["DejaVu Sans Mono", "Consolas", "monospace"])
        f.setPixelSize(max(16, int(h / 20)))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(green))
        p.drawText(QRectF(0, h * 0.30, w, 40), Qt.AlignmentFlag.AlignCenter, "Touch calibration")
        f2 = QFont(f)
        f2.setPixelSize(max(13, int(h / 28)))
        f2.setBold(False)
        p.setFont(f2)
        p.setPen(QPen(text))
        if self.step < 4:
            p.drawText(QRectF(20, h * 0.30 + 46, w - 40, 60), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                       f"Tap the centre of the target  ({self.step + 1} of 4)\nEven if the touch feels off, tap where the target is.")
            if self.message:
                p.setPen(QPen(QColor("#ffd166")))
                p.drawText(QRectF(20, h * 0.30 + 110, w - 40, 30), Qt.AlignmentFlag.AlignCenter, self.message)
            tx, ty = self.TARGETS[self.step]
            cx, cy = tx * w, ty * h
            p.setPen(QPen(green, 3))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(cx, cy), 26, 26)
            p.drawEllipse(QPointF(cx, cy), 6, 6)
            p.drawLine(QPointF(cx - 40, cy), QPointF(cx + 40, cy))
            p.drawLine(QPointF(cx, cy - 40), QPointF(cx, cy + 40))
            # skip button
            r = self._skip_rect()
            p.setPen(QPen(QColor("#444444"), 2))
            p.setBrush(QColor("#161616"))
            p.drawRoundedRect(r, 10, 10)
            p.setPen(QPen(dim))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, "Skip - touch is fine" if self.first_run else "Cancel")
        elif self.step == 4:
            left = max(0, int(self.deadline - time.monotonic()))
            p.drawText(QRectF(20, h * 0.30 + 46, w - 40, 60), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                       f"Applied: {self.message}\nTap KEEP if the touch now lands where you expect. Reverting in {left} s.")
            r = self._keep_rect()
            p.setPen(QPen(green, 3))
            p.setBrush(QColor("#1d3d1d"))
            p.drawRoundedRect(r, 14, 14)
            p.setPen(QPen(green))
            f3 = QFont(f)
            f3.setPixelSize(max(18, int(h / 16)))
            p.setFont(f3)
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, "KEEP")
            p.setFont(f2)
            r2 = self._skip_rect()
            p.setPen(QPen(QColor("#444444"), 2))
            p.setBrush(QColor("#161616"))
            p.drawRoundedRect(r2, 10, 10)
            p.setPen(QPen(dim))
            p.drawText(r2, Qt.AlignmentFlag.AlignCenter, "Revert")
        else:
            p.setPen(QPen(QColor("#ffb4a2")))
            p.drawText(QRectF(20, h * 0.30 + 46, w - 40, 60), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.message)
        p.end()
