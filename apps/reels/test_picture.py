"""Run in the Studio media environment alongside the Django integration suite."""

from importlib.util import find_spec
from unittest import TestCase, skipUnless


@skipUnless(
    find_spec("cv2") and find_spec("numpy"), "Requires the Studio media environment"
)
class PicturePlanTests(TestCase):
    def plan(self, rows, begin, end):
        from .picture import measure_passage, frame_passage

        return frame_passage(measure_passage(rows, begin, end), (1920, 1080), 1360, 100)

    def rows(self, level, *, with_portrait=False, competing=False):
        import numpy as np

        rows = []
        for i in range(10):
            patch = np.tile([i % 2 * 8, -(i % 2) * 8], (8, 8))
            faces = [(0.28, 0.34, 0.08, level, patch, 0.09, 0.16)]
            if with_portrait or competing:
                faces += [
                    (
                        0.81,
                        0.4,
                        0.1,
                        65,
                        patch if competing else np.zeros_like(patch),
                        0.10,
                        0.18,
                    )
                ]
            rows.append((i == 0, faces, [85, 197]))
        return rows

    def test_brightness_uses_face_reading_and_keeps_well_lit_shots(self):
        dark = self.plan(self.rows(52), 1000, 6000)
        bright = self.plan(self.rows(160), 1000, 6000)
        self.assertGreater(dark[0]["lift"], 0)
        self.assertEqual(bright[0]["lift"], 0)

    def test_track_moving_speaker_beside_a_static_portrait(self):
        plan = self.plan(self.rows(90, with_portrait=True), 1000, 6000)
        self.assertAlmostEqual(plan[0]["points"][0][1], 0.28)
        group = self.plan(self.rows(90, competing=True), 1000, 6000)
        self.assertEqual(group[0]["points"], [])

    def test_hold_during_a_flash_and_fit_the_page_after_speaker_leaves(self):
        rows = self.rows(70)
        rows[3] = (True, [], [192, 244])
        rows[4] = (True, *rows[4][1:])
        rows += [(False, [], [153, 205])] * 6
        shots = self.plan(rows, 0, 8000)
        self.assertEqual(
            [(s["start"], s["end"]) for s in shots], [(0, 5000), (5000, 8000)]
        )
        self.assertTrue(shots[0]["points"])
        self.assertFalse(shots[1]["points"])

    def camera_path(self, centers, *, zoom=100, height=1360):
        from .picture import frame_passage

        samples = [[i * 500, x, y, 0.09, 0.16] for i, (x, y) in enumerate(centers)]
        shot = dict(start=0, end=len(samples) * 500, lift=1.25, faces=samples)
        return frame_passage([shot], (1920, 1080), height, zoom)[0]

    def test_steady_crop_handles_lean_nod_and_brief_excursion(self):
        centers = [(0.40, 0.38), (0.48, 0.41), (0.53, 0.35), (0.46, 0.43)] * 18
        centers[30:32] = [(0.79, 0.36)] * 2
        result = self.camera_path(centers)
        self.assertEqual(len(result["points"]), 1)
        self.assertEqual(result["scale"], 1.0)
        self.assertEqual(result["lift"], 1.25)

    def test_widens_once_for_the_movement_envelope_and_respects_manual_zoom(self):
        positions = [(0.32, 0.4)] * 12 + [(0.51, 0.38)] * 5 + [(0.585, 0.4)] * 16
        result = self.camera_path(positions)
        self.assertEqual(len(result["points"]), 1)
        self.assertGreaterEqual(result["scale"], 0.88)
        self.assertLess(result["scale"], 1.0)
        self.assertEqual(self.camera_path(positions, zoom=140)["scale"], 1.0)
        self.assertNotEqual(
            self.camera_path(positions, height=1920)["points"], result["points"]
        )

    def test_persistent_relocation_eases_once_then_holds(self):
        positions = (
            [(0.2, 0.4)] * 12
            + [(0.3, 0.4), (0.4, 0.4), (0.50, 0.4), (0.60, 0.4), (0.7, 0.4)]
            + [(0.78, 0.4)] * 32
        )
        result = self.camera_path(positions)
        first, departure, arrival = result["points"]
        self.assertEqual(first[1:], departure[1:])
        self.assertGreaterEqual(departure[0], 9000)
        self.assertEqual(arrival[0] - departure[0], 2000)
        self.assertGreater(arrival[1], first[1] + 0.4)
