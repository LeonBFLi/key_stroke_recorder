import tkinter as tk
import unittest
from unittest.mock import Mock, call, patch

from PIL import Image

from app import RedMonitorPanel, Region


class RedRegionTests(unittest.TestCase):
    def setUp(self):
        self.interpreter = tk.Tcl()
        with patch.object(RedMonitorPanel, "_build_ui"), \
                patch("app.tk._default_root", self.interpreter):
            self.panel = RedMonitorPanel(Mock(), on_presence_change=Mock(), on_stop=Mock(),
                                         validate_start=Mock(return_value=(0, 0)), on_close_trigger=Mock(),
                                         on_before_close=Mock(), on_periodic_capture=Mock())
        p = self.panel
        p._log = Mock()
        p._monitor_failed = Mock()
        p.region_list = Mock()
        p.region_actions = [Mock() for _ in range(3)]
        p.start_button, p.stop_button, p.status = Mock(), Mock(), Mock()
        p.sound_on_detection.set(False)
        p.post = lambda callback: callback()
        self.regions = tuple(Region(i * 50, 10, i * 50 + 10, 20) for i in range(4))
        p.regions = list(self.regions)

    def test_repeated_selection_replacement_removal_and_clear(self):
        p = self.panel
        p.clear_regions()
        self.assertIsNone(p.region)
        for region in self.regions:
            p._region_selected(region)
        p._region_selected(self.regions[0])
        self.assertEqual(p.regions, list(self.regions))
        p.region_list.current.return_value = 1
        replacement = Region(400, 100, 450, 110)
        with patch("app.RegionSelector", side_effect=lambda root, callback: callback(replacement)):
            p.replace_region()
        self.assertEqual(p.regions[1], replacement)
        p.region_list.current.return_value = 0
        p.remove_region()
        self.assertEqual(p.region, replacement)
        self.assertEqual(len(p.regions), 3)
        p.clear_regions()
        for button in p.region_actions:
            button.configure.assert_called_with(state="disabled")

    def monitor(self, frames, delay=60, times=None):
        """Each frame maps area indices to widths of solid red rectangles, 2 pixels high."""
        p = self.panel
        p.running = True
        p.settings["close_delay"].set(delay)
        p.settings["min_red_pixels"].set(8)
        step = 0
        self.now = times[0] if times else 0

        def grab(bbox):
            index = self.regions.index(Region(*bbox))
            image = Image.new("RGB", (10, 10))
            if index in frames[step]:
                image.paste("red", (0, 0, frames[step][index], 2))
            return image

        def wait(_seconds):
            nonlocal step
            step += 1
            if step == len(frames):
                p.stop_event.set()
                return True
            self.now = times[step] if times else step

        with patch("app.ImageGrab.grab", side_effect=grab), patch.object(p.stop_event, "wait", side_effect=wait), \
                patch("app.time.monotonic", side_effect=lambda: self.now):
            p._monitor(self.regions, p._validated_settings(), p.stop_event)
        p._monitor_failed.assert_not_called()

    def test_areas_are_not_summed_and_only_confirmed_union_changes_notify(self):
        # Two areas with six pixels each are insufficient. A short drop between
        # two separate areas must not interrupt the special macro either.
        self.monitor([{0: 3, 1: 3}] * 2 + [{}] * 5 + [{3: 5}] * 2 + [{}] * 4 + [{1: 5}] * 2 + [{}] * 5)
        self.assertEqual(self.panel.on_presence_change.call_args_list, [call(True), call(False)])
        self.panel.on_close_trigger.assert_not_called()

    def test_area_change_keeps_deadline_and_uses_latest_hit_for_screenshot(self):
        user32 = Mock()
        user32.GetForegroundWindow.return_value = 123
        with patch("ctypes.windll", Mock(user32=user32), create=True), patch("app.play_notification_sound"):
            self.monitor([{0: 5}, {0: 5}, {3: 5}, {}], delay=2)
        self.panel.on_presence_change.assert_called_once_with(True)
        self.panel.on_stop.assert_called_once_with()
        self.panel.on_close_trigger.assert_called_once_with()
        self.panel.on_before_close.assert_called_once_with("red_dot_detection", self.regions[3])
        user32.PostMessageW.assert_called_once_with(123, 0x0010, 0, 0)

    def test_periodic_capture_follows_latest_hit_and_resets_after_confirmed_loss(self):
        # Confirm at 1, then miss one frame at 9. Switching regions and a brief
        # miss must not restart the 8-second schedule. A confirmed loss does.
        frames = [{0: 5}, {0: 5}, {2: 5}, {}, {3: 5}, {3: 5}] + [{}] * 5 + [{1: 5}] * 4
        times = [0, 1, 8.8, 9, 16.8, 17, 18, 19, 20, 21, 22, 23, 24, 31.8, 32]
        shots = []
        self.panel.on_periodic_capture.side_effect = lambda source, region: shots.append((source, region, self.now))
        self.monitor(frames, times=times)
        self.assertEqual(shots, [("red_dot_periodic", self.regions[2], 9),
                                 ("red_dot_periodic", self.regions[3], 17),
                                 ("red_dot_periodic", self.regions[1], 32)])
        self.panel.on_before_close.assert_not_called()

    def test_close_takes_fresh_shot_even_after_periodic_failure_and_wins_tied_deadline(self):
        p = self.panel
        p.on_periodic_capture.side_effect = [OSError("disk full"), "second.png"]
        user32 = Mock()
        user32.GetForegroundWindow.return_value = 123
        with patch("ctypes.windll", Mock(user32=user32), create=True), patch("app.play_notification_sound"):
            self.monitor([{0: 5}] * 5, times=[0, 1, 9, 17, 25], delay=24)
        self.assertEqual(p.on_periodic_capture.call_count, 2)
        self.assertIn("disk full", str(p._log.call_args_list))
        p.on_before_close.assert_called_once_with("red_dot_detection", self.regions[0])
        user32.PostMessageW.assert_called_once_with(123, 0x0010, 0, 0)

    def test_periodic_capture_skips_missed_intervals_without_drifting(self):
        self.monitor([{0: 5}] * 3 + [{1: 5}] * 2, times=[0, 1, 20, 24.8, 25])
        self.assertEqual(self.panel.on_periodic_capture.call_args_list, [
            call("red_dot_periodic", self.regions[0]), call("red_dot_periodic", self.regions[1])])

    def test_capture_between_slow_scans_does_not_change_detection_interval(self):
        p = self.panel
        p.running = True
        p.settings["check_interval"].set(18000)
        p.settings["close_delay"].set(60)
        now = 0
        scans, shots = [], []

        def wait(seconds):
            nonlocal now
            now += seconds
            if now >= 54:
                p.stop_event.set()
                return True

        def grab(bbox):
            scans.append(now)
            return Image.new("RGB", (10, 10), "red")

        p.on_periodic_capture.side_effect = lambda *_: shots.append(now)
        with patch("app.ImageGrab.grab", side_effect=grab), patch.object(p.stop_event, "wait", side_effect=wait), \
                patch("app.time.monotonic", side_effect=lambda: now):
            p._monitor(self.regions, p._validated_settings(), p.stop_event)
        p._monitor_failed.assert_not_called()
        self.assertEqual(scans, [0, 18, 36])
        self.assertEqual(shots, [26, 34, 42, 50])

    def test_queued_periodic_screenshot_is_cancelled_by_stop(self):
        pending = []
        self.panel.post = pending.append
        self.monitor([{0: 5}] * 3, times=[0, 1, 9])
        self.panel.stop()
        for callback in pending:
            callback()
        self.panel.on_periodic_capture.assert_not_called()

    def test_third_confirmed_trigger_closes_before_starting_another_round(self):
        p = self.panel
        p.validate_start.return_value = (6, 3)
        # Moving across regions and four missing frames are still the first trigger.
        frames = [{0: 5}, {1: 5}] + [{}] * 4 + [{2: 5}] + [{}] * 5 + [{0: 5}] * 2 + [{}] * 5 + [{3: 5}] * 2
        user32 = Mock()
        user32.GetForegroundWindow.return_value = 123
        with patch("ctypes.windll", Mock(user32=user32), create=True), patch("app.play_notification_sound"):
            self.monitor(frames, times=list(range(len(frames) - 2)) + [360, 361])
        self.assertEqual(p.on_presence_change.call_args_list, [call(True), call(False), call(True), call(False)])
        p.on_close_trigger.assert_called_once_with()
        p.on_before_close.assert_called_once_with("red_dot_detection", self.regions[3])
        user32.PostMessageW.assert_called_once_with(123, 0x0010, 0, 0)
        self.assertIn("6 分钟内触发 3 次", p.status.set.call_args.args[0])

    def test_rolling_window_drops_only_expired_triggers(self):
        p = self.panel
        p.validate_start.return_value = (0.25, 3)
        p._close_foreground_window = Mock()
        # First detection at t=1 expires before t=18. The next three at
        # t=11, 18, 25 fit in the same rolling 15-second window.
        frames = [{0: 5}] * 2 + [{}] * 8 + ([{1: 5}] * 2 + [{}] * 5) * 2 + [{2: 5}] * 2
        self.monitor(frames)
        p._close_foreground_window.assert_called_once_with(
            trigger_region=self.regions[2], reason="红点专属回放在 0.25 分钟内触发 3 次")
        self.assertEqual(p.on_presence_change.call_args_list.count(call(True)), 3)

    def test_disabled_limit_does_not_close_on_repeated_triggers(self):
        self.monitor(([{0: 5}] * 2 + [{}] * 5) * 4)
        self.panel.on_close_trigger.assert_not_called()
        self.assertEqual(self.panel.on_presence_change.call_args_list.count(call(True)), 4)

    def test_zero_delay_closes_without_starting_a_macro(self):
        self.panel._close_foreground_window = Mock()
        self.monitor([{1: 4}] * 2, delay=0)
        self.panel.on_presence_change.assert_not_called()
        self.panel._close_foreground_window.assert_called_once_with(trigger_region=self.regions[1])

    def test_queued_callbacks_cannot_act_on_restarted_session(self):
        p = self.panel
        pending = []
        p.post = lambda callback: pending.append(callback)
        p._close_foreground_window = Mock()
        self.monitor([{2: 4}] * 3, delay=1)
        self.assertTrue(pending)
        old_event = p.stop_event
        p.stop()
        self.assertTrue(old_event.is_set())
        with patch("app.threading.Thread") as worker:
            self.assertTrue(p.start())
            snapshot, _, new_event = worker.call_args.kwargs["args"]
        p.clear_regions()
        self.assertEqual(snapshot, self.regions)
        self.assertIsNot(new_event, old_event)
        for callback in pending:
            callback()
        p.on_presence_change.assert_not_called()
        p._close_foreground_window.assert_not_called()

    def test_validation_rejects_nonfinite_timing_and_invalid_macro(self):
        p = self.panel
        for key in ("check_interval", "close_delay"):
            variable = p.settings[key]
            original = variable.get()
            variable.set(float("inf"))
            with self.assertRaises(ValueError):
                p._validated_settings()
            variable.set(original)
        p.validate_start.side_effect = ValueError("专属录制未设置")
        with patch("app.messagebox.showwarning") as warning:
            self.assertFalse(p.start())
        warning.assert_called_once_with("监控设置无效", "专属录制未设置")
