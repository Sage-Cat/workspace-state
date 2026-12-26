import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "integration"))
from placement import placement_frame_matches, placement_matches


class PlacementFrameTests(unittest.TestCase):
    def setUp(self):
        self.monitor = {"x": 1920, "y": 0, "width": 1920, "height": 1080}
        self.area = dict(self.monitor, y=30, height=1050)
        self.target = {"workspace": 2, "monitor": 1, "state": "maximized",
                       "monitor_geometry": self.monitor,
                       "geometry": {"x": 2000, "y": 80, "width": 600, "height": 400}}
        self.window = dict(self.target, geometry=self.area, monitor_work_area=self.area)

    def test_maximized_frame_uses_current_work_area_not_saved_normal_rectangle(self):
        self.assertTrue(placement_frame_matches(self.window, self.target))
        self.assertFalse(placement_frame_matches(dict(self.window, geometry=self.target["geometry"]), self.target))
        self.assertFalse(placement_frame_matches(dict(self.window, geometry=dict(self.area, height=2030)), self.target))

    def test_older_companion_allows_panels_but_rejects_frames_outside_monitor(self):
        self.window.pop("monitor_work_area")
        self.assertTrue(placement_frame_matches(self.window, self.target))
        for geometry in (dict(self.area, width=3840), dict(self.area, x=-1920), dict(self.area, height=2030)):
            with self.subTest(geometry=geometry):
                self.assertFalse(placement_frame_matches(dict(self.window, geometry=geometry), self.target))

    def test_fullscreen_frame_uses_physical_monitor_instead_of_work_area(self):
        target = dict(self.target, state="fullscreen")
        window = dict(self.window, state="fullscreen")
        self.assertFalse(placement_frame_matches(window, target))
        self.assertTrue(placement_frame_matches(dict(window, geometry=self.monitor), target))

    def test_missing_invalid_or_nonfinite_frame_never_verifies(self):
        for geometry in ({}, dict(self.area, width=0), dict(self.area, x=float("nan")), dict(self.area, height="1080")):
            with self.subTest(geometry=geometry):
                self.assertFalse(placement_frame_matches(dict(self.window, geometry=geometry), self.target))
        self.assertFalse(placement_frame_matches(
            {"workspace": 2, "monitor": 1, "state": "maximized", "geometry": self.area},
            {"workspace": 2, "monitor": 1, "state": "maximized"},
        ))

    def test_normal_frame_still_uses_saved_monitor_relative_geometry(self):
        target = dict(self.target, state="normal", coordinate_space="monitor",
                      geometry={"x": 10, "y": 20, "width": 600, "height": 400})
        window = dict(self.window, state="normal", geometry_relative=target["geometry"])
        self.assertTrue(placement_frame_matches(window, target))
        self.assertFalse(placement_frame_matches(dict(window, monitor=2), target))

    def test_normal_offscreen_saved_frame_accepts_only_native_clamped_work_area(self):
        monitor = {"x": 0, "y": 0, "width": 2954, "height": 1589}
        area = {"x": 66, "y": 32, "width": 2888, "height": 1557}
        saved = {"x": 963, "y": 225, "width": 2100, "height": 1200}
        expected = dict(saved, x=854)
        target = {"workspace": 0, "monitor": 0, "state": "normal", "geometry": saved,
                  "monitor_geometry": monitor}
        window = dict(target, monitor_work_area=area, geometry=expected)
        self.assertTrue(placement_matches(window, target))
        self.assertTrue(placement_frame_matches(window, target))
        self.assertFalse(placement_frame_matches(dict(window, geometry=dict(expected, x=848)), target))
        self.assertFalse(placement_frame_matches(dict(window, geometry=dict(expected, width=2000)), target))
        for changed in ({"workspace": 1}, {"monitor": 1}, {"state": "maximized"}):
            self.assertFalse(placement_frame_matches(dict(window, **changed), target))

    def test_clamp_resolves_monitor_relative_coordinates_and_limits_frame_size(self):
        target = dict(self.target, state="normal", coordinate_space="monitor",
                      geometry={"x": 1600, "y": -20, "width": 600, "height": 1200})
        global_frame = {"x": 3240, "y": 30, "width": 600, "height": 1050}
        window = dict(self.window, state="normal", geometry=global_frame,
                      geometry_relative=dict(global_frame, x=1320))
        self.assertTrue(placement_frame_matches(window, target))
        self.assertFalse(placement_frame_matches(dict(window, geometry=dict(global_frame, y=0)), target))

    def test_global_saved_monitor_origin_is_projected_before_clamping(self):
        saved_monitor = dict(self.monitor, x=0)
        target = dict(self.target, state="normal", coordinate_space="global", monitor_geometry=saved_monitor,
                      geometry={"x": 1600, "y": 80, "width": 600, "height": 400})
        window = dict(self.window, state="normal", geometry={"x": 3240, "y": 80, "width": 600, "height": 400})
        self.assertTrue(placement_frame_matches(window, target))

    def test_clamp_requires_valid_current_work_area_and_respects_explicit_disable(self):
        target = dict(self.target, state="normal", geometry={"x": 3500, "y": 80, "width": 600, "height": 400})
        window = dict(self.window, state="normal", geometry=dict(target["geometry"], x=3240))
        self.assertTrue(placement_frame_matches(window, target))
        self.assertFalse(placement_frame_matches(window, dict(target, clamp=False)))
        self.assertFalse(placement_frame_matches(dict(window, monitor_work_area=None), target))
        self.assertFalse(placement_frame_matches(dict(window, monitor_work_area=dict(self.area, width=0)), target))
        self.assertFalse(placement_frame_matches(dict(window, monitor_work_area=dict(self.area, x=-1920)), target))
        self.assertTrue(placement_frame_matches(dict(window, geometry=target["geometry"], monitor_work_area=None), target))
        self.assertFalse(placement_frame_matches(dict(window, state="minimized"), dict(target, state="minimized")))

    def test_normal_in_bounds_frame_cannot_pass_by_work_area_alone(self):
        target = dict(self.target, state="normal")
        window = dict(self.window, state="normal", geometry=target["geometry"])
        self.assertTrue(placement_frame_matches(window, target))
        self.assertFalse(placement_frame_matches(dict(window, geometry=dict(target["geometry"], x=2020)), target))


if __name__ == "__main__":
    unittest.main()
