"""Touch calibration math: recover mirrored / rotated / offset matrices from 4 taps."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

import calibration as cal  # noqa: E402

TARGETS = cal.CalibrationWizard.TARGETS


def simulate(true_raw_to_screen, current=cal.IDENTITY):
    """The panel's real behaviour maps raw -> screen; taps arrive through `current` too."""
    touches = []
    for tx, ty in TARGETS:
        # the user physically taps the target; the device reports raw coords such that
        # screen = true(raw). Model a device whose raw coordinates equal the physical position.
        rx, ry = tx, ty
        sx, sy = cal.apply_matrix(true_raw_to_screen, rx, ry)   # what libinput currently does to it
        touches.append((sx, sy))
    return touches


class Matrix(unittest.TestCase):
    def test_identity_is_detected(self):
        m = cal.solve_matrix(TARGETS, simulate(cal.IDENTITY))
        self.assertTrue(cal.is_near_identity(m))
        self.assertEqual(cal.describe_matrix(m), "no correction needed")

    def test_mirrored_x(self):
        mirror = (-1.0, 0.0, 1.0, 0.0, 1.0, 0.0)
        touches = simulate(mirror)
        m = cal.solve_matrix(TARGETS, touches)
        # applying m to the raw coords must land on the targets
        self.assertLess(cal.residual(TARGETS, touches, m), 1e-4)
        # and m should itself be the mirror (its own inverse)
        self.assertAlmostEqual(m[0], -1.0, places=4)
        self.assertAlmostEqual(m[2], 1.0, places=4)
        self.assertIn("mirrored left-right", cal.describe_matrix(m))

    def test_rotated_180(self):
        rot = (-1.0, 0.0, 1.0, 0.0, -1.0, 1.0)
        touches = simulate(rot)
        m = cal.solve_matrix(TARGETS, touches)
        self.assertLess(cal.residual(TARGETS, touches, m), 1e-4)
        self.assertIn("mirrored", cal.describe_matrix(m))

    def test_swapped_axes(self):
        swap = (0.0, 1.0, 0.0, 1.0, 0.0, 0.0)
        touches = simulate(swap)
        m = cal.solve_matrix(TARGETS, touches)
        self.assertLess(cal.residual(TARGETS, touches, m), 1e-4)
        self.assertIn("axes swapped", cal.describe_matrix(m))

    def test_offset_and_scale(self):
        skew = (0.95, 0.0, 0.03, 0.0, 1.04, -0.02)
        touches = simulate(skew)
        m = cal.solve_matrix(TARGETS, touches)
        self.assertLess(cal.residual(TARGETS, touches, m), 1e-4)

    def test_existing_calibration_is_taken_into_account(self):
        # device needs a mirror; the system currently applies a wrong offset-only matrix
        true = (-1.0, 0.0, 1.0, 0.0, 1.0, 0.0)
        current = (1.0, 0.0, 0.05, 0.0, 1.0, 0.0)
        touches = []
        for tx, ty in TARGETS:
            raw = cal.apply_matrix(cal.invert_matrix(true), tx, ty)  # raw coords the panel emits for the target
            touches.append(cal.apply_matrix(current, *raw))         # what the app sees with the wrong matrix
        m = cal.solve_matrix(TARGETS, touches, current)
        for (tx, ty) in TARGETS:
            raw = cal.apply_matrix(cal.invert_matrix(true), tx, ty)
            px, py = cal.apply_matrix(m, *raw)
            self.assertAlmostEqual(px, tx, places=4)
            self.assertAlmostEqual(py, ty, places=4)

    def test_degenerate_points_raise(self):
        with self.assertRaises(ValueError):
            cal.solve_matrix(TARGETS, [(0.5, 0.5)] * 4)

    def test_wizard_flow_with_fake_apply(self):
        applied = []
        host = QApplication.activeWindow() or __import__("PySide6.QtWidgets", fromlist=["QWidget"]).QWidget()
        host.resize(800, 480)
        results = []
        wiz = cal.CalibrationWizard(host, apply_fn=lambda m: (applied.append(m) or (True, "ok")))
        wiz.finished.connect(results.append)
        wiz.resize(800, 480)
        # taps arrive mirrored left-right
        for tx, ty in TARGETS:
            wiz._last_tap_t = 0
            wiz._tap((1 - tx) * 800, ty * 480)
        self.assertEqual(wiz.step, 4)
        self.assertEqual(len(applied), 1)
        self.assertAlmostEqual(applied[0][0], -1.0, places=3)
        wiz._last_tap_t = 0
        r = wiz._keep_rect()
        wiz._tap(r.center().x(), r.center().y())
        self.assertEqual(len(results), 1)
        self.assertIsNotNone(results[0])


if __name__ == "__main__":
    unittest.main()
