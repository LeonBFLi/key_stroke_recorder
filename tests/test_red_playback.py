import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pynput import keyboard, mouse

from app import KeyEvent, MacroApp, MacroOutput, MouseEvent, PlaybackClock, load_events, ui_dispatcher


def key(delay, action, char):
    return KeyEvent(delay, action, "char", char)


class RedPlaybackTests(unittest.TestCase):
    def setUp(self):
        app = self.app = MacroApp.__new__(MacroApp)
        app.clock = PlaybackClock()
        app.normal_output = app.red_output = app.resume_position = None
        app.stop_red, app.stop_playback, app.stop_clicking = (threading.Event() for _ in range(3))
        app.playing = app.clicking = app.recording = app.recording_red = False
        app.red_present = app.red_playing = app.f8_down = app.capturing_hotkey = False
        app.capturing_auto_key = None
        app.auto_key_slots = []
        app.capture_lock = threading.Lock()
        app.record_stop_timer = app.record_deadline = None
        app.red_trigger_minutes = Mock(get=Mock(return_value="6"))
        app.red_trigger_count = Mock(get=Mock(return_value="3"))
        app.red_enabled = Mock()
        app.red_enabled.get.return_value = True
        app.red_monitor = Mock(running=True)
        app.yellow_monitor = Mock(running=False)
        app.root = Mock()
        app.post = lambda callback: callback()
        app.status = Mock()
        app.red_event_label = Mock()
        app._refresh_macro_controls = Mock()
        app._play_finished = Mock()
        app.events = [key(0, "press", "a"), key(4, "release", "a")]
        app.red_events = [key(1, "press", "x"), MouseEvent(0.5, "move", 100, 200), key(0.5, "release", "x")]

        self.elapsed = 0
        self.sent = []
        self.kb = Mock()
        self.kb.press.side_effect = lambda k: self.sent.append((self.elapsed, "+", k.char))
        self.kb.release.side_effect = lambda k: self.sent.append((self.elapsed, "-", k.char))
        self.mouse = Mock(position=(10, 20))
        # Advance deadlines deterministically. Never inject real clicks or keys.
        for target, kwargs in (("app.keyboard.Controller", {"return_value": self.kb}),
                               ("app.mouse.Controller", {"return_value": self.mouse}),
                               ("app.time.perf_counter", {"side_effect": lambda: self.elapsed}),
                               ("app.threading.Thread", {})):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        app.clock.changed.wait = self.advance

    def advance(self, seconds):
        self.elapsed += seconds

    def test_red_loops_then_finishes_round_and_resumes_exact_remaining_delay(self):
        app = self.app
        app.playing = True

        def wait(seconds):
            if self.elapsed == 0:
                # Red appears one second into the first four-second hold.
                self.advance(1)
                app._red_presence_changed(True)
                app._red_worker()
            else:
                if self.elapsed == 4:
                    # The second red round is already in progress.
                    app._red_presence_changed(False)
                self.advance(seconds)

        app.clock.changed.wait = wait
        app._play_worker(2)
        app._play_finished.assert_called_once_with(2, None)
        self.assertEqual(self.sent, [(0, "+", "a"), (1, "-", "a"),
                                     (2, "+", "x"), (3, "-", "x"), (4, "+", "x"), (5, "-", "x"),
                                     (5, "+", "a"), (8, "-", "a"), (8, "+", "a"), (12, "-", "a")])
        self.assertEqual(self.mouse.position, (10, 20))
        self.assertFalse(app.red_playing)

    def test_red_returns_before_completion_callback_keeps_original_drag(self):
        app = self.app
        app.playing = True
        app.normal_output = MacroOutput()
        app.normal_output.send(MouseEvent(0, "press", 7, 8, "left"))
        callbacks = []
        app.post = lambda callback: callbacks.append(callback)
        app._red_presence_changed(True)
        app._red_presence_changed(False)
        app._red_worker()
        app._red_presence_changed(True)
        callbacks.pop()()
        self.assertEqual(app.clock.now(), 0)
        self.mouse.release.assert_called_once_with(mouse.Button.left)
        self.mouse.press.assert_called_once_with(mouse.Button.left)
        app._red_presence_changed(False)
        app._red_worker()
        callbacks.pop()()
        self.assertEqual(self.mouse.position, (7, 8))
        self.assertEqual(self.mouse.press.call_count, 2)
        self.assertIsNone(app.clock.paused_at)

    def test_f8_stops_both_macros_mid_round_without_restoring_held_keys(self):
        app = self.app
        app.playing = True
        app.normal_output = MacroOutput()
        app.normal_output.send(app.events[0])
        app._red_presence_changed(True)

        def wait(seconds):
            if self.elapsed == 1:
                app._global_key_press(keyboard.Key.f8)
            self.advance(seconds)

        app.clock.changed.wait = wait
        app._red_worker()
        self.assertEqual(self.sent, [(0, "+", "a"), (0, "-", "a"), (1, "+", "x"), (1, "-", "x")])
        self.assertTrue(app.stop_red.is_set() and app.stop_playback.is_set())
        app.red_monitor.stop.assert_called_once_with(silent=True)
        self.assertFalse(app.red_playing)
        # OS auto-repeat must not restart the macro while F8 is still held.
        app.playing = app.red_monitor.running = False
        app.toggle_playback = Mock()
        app._global_key_press(keyboard.Key.f8)
        app.toggle_playback.assert_not_called()
        app._global_key_release(keyboard.Key.f8)
        app._global_key_press(keyboard.Key.f8)
        app.toggle_playback.assert_called_once()

    def test_manual_monitor_stop_resumes_automation_and_cancels_red_immediately(self):
        app = self.app
        app.playing = True
        app.normal_output = MacroOutput()
        app.normal_output.send(app.events[0])
        app._red_presence_changed(True)
        app._stop_red_playback()
        app._red_worker()
        self.assertEqual(self.sent, [(0, "+", "a"), (0, "-", "a"), (0, "+", "a")])
        self.assertFalse(app.stop_playback.is_set())
        self.assertIsNone(app.clock.paused_at)

    def test_failed_red_input_stops_automation_but_leaves_timeout_active(self):
        app = self.app
        self.kb.press.side_effect = OSError("controller failed")
        app._red_presence_changed(True)
        app._red_worker()
        self.assertTrue(app.stop_playback.is_set())
        app.red_monitor.stop.assert_not_called()
        self.assertIn("controller failed", app.red_event_label.configure.call_args.kwargs["text"])

    def test_timers_and_clicks_retain_remaining_wait_without_catching_up(self):
        app = self.app

        def wait(seconds):
            if self.elapsed == 0:
                self.advance(0.25)
                app.clock.pause()
                self.advance(20)
                app.clock.resume()
            else:
                self.advance(seconds)

        app.clock.changed.wait = wait
        stop = threading.Event()
        app.auto_key_slots = [{"stop_event": stop, "running": True}]
        app._auto_key_finished = Mock()
        self.kb.release.side_effect = lambda k: app.clock.cancel(stop)
        app._auto_key_worker(0, keyboard.KeyCode.from_char("t"), 1)
        self.assertEqual(self.sent, [(21, "+", "t")])
        self.elapsed = 0
        app.clock = PlaybackClock()
        app.clock.changed.wait = wait
        app._click_finished = Mock()
        clicks = []

        def click(button):
            clicks.append(self.elapsed)
            if len(clicks) == 2:
                app.clock.cancel(app.stop_clicking)

        self.mouse.click.side_effect = click
        app._click_worker(1)
        self.assertEqual(clicks, [0, 21])

    def test_disabled_missing_and_preview(self):
        app = self.app
        events, app.red_events = app.red_events, []
        app.red_enabled.get.return_value = False
        app._validate_red_start()
        app._red_presence_changed(True)
        self.assertIsNone(app.clock.paused_at)
        app.red_enabled.get.return_value = True
        with self.assertRaises(ValueError):
            app._validate_red_start()
        app.red_events = events
        app.red_monitor.running = False
        app._preview_red()
        app._red_worker()
        self.assertEqual(self.sent, [(1, "+", "x"), (2, "-", "x")])
        self.assertFalse(app.red_playing)

    def test_trigger_limits_require_positive_minutes_and_whole_counts_only_when_enabled(self):
        app = self.app
        self.assertEqual(app._validate_red_start(), (6.0, 3))
        for minutes, count in (("0", "2"), ("-1", "1"), ("nan", "1"), ("inf", "1"),
                               ("1", "-2"), ("1", "2.5"), ("", "1"), ("1", "")):
            with self.subTest(minutes=minutes, count=count):
                app.red_trigger_minutes.get.return_value = minutes
                app.red_trigger_count.get.return_value = count
                with self.assertRaises(ValueError):
                    app._validate_red_start()
        app.red_enabled.get.return_value = False
        self.assertEqual(app._validate_red_start(), (0, 0))
        app.red_enabled.get.return_value = True
        app.red_trigger_count.get.return_value = "0"
        app.red_trigger_minutes.get.return_value = ""
        self.assertEqual(app._validate_red_start(), (0, 0))

    def test_red_stop_button_records_two_more_seconds_even_if_timer_runs_late(self):
        app = self.app
        app.red_monitor.running = False
        app.red_record_button, app.red_path_label, app.progress = Mock(), Mock(), Mock()
        with patch("app.keyboard.Listener"), patch("app.mouse.Listener"):
            app.toggle_recording(red=True)
            self.advance(1)
            app.toggle_recording(red=True)
            self.assertTrue(app.recording and app.recording_red)
            self.advance(0.5)
            app._capture("press", keyboard.KeyCode.from_char("x"))
            app.toggle_recording(red=True)
            self.advance(1.25)
            app._capture_mouse_move(25, 45)
            self.advance(0.5)
            app._capture_mouse_move(70, 80)
            app.root.after.assert_called_once_with(2000, app.stop_recording)
            app.root.after.call_args.args[1]()
        self.assertFalse(app.recording or app.recording_red)
        self.assertIsNone(app.record_stop_timer)
        self.assertEqual(app.red_events, [key(1.5, "press", "x"), MouseEvent(1.25, "move", 25, 45)])

    def test_f8_cancels_recording_tail_and_normal_stop_is_immediate(self):
        app = self.app
        app.red_monitor.running = False
        app.red_record_button, app.red_path_label, app.progress = Mock(), Mock(), Mock()
        app.record_button, app.path_label, app.event_label = Mock(), Mock(), Mock()
        with patch("app.keyboard.Listener"), patch("app.mouse.Listener"):
            app.toggle_recording(red=True)
            app.toggle_recording(red=True)
            app._global_key_press(keyboard.Key.f8)
            app.root.after_cancel.assert_called_once_with(app.root.after.return_value)
            self.assertFalse(app.recording or app.recording_red)
            app.toggle_recording()
            app.toggle_recording()
        self.assertFalse(app.recording)
        self.assertEqual(app.root.after.call_count, 1)

    def test_record_save_reload_do_not_replace_the_normal_macro(self):
        app = self.app
        app.red_monitor.running = False
        app.red_record_button, app.red_path_label, app.progress = Mock(), Mock(), Mock()
        normal = list(app.events)
        app.file_path = Path("normal.ksr.json")
        with patch("app.keyboard.Listener"), patch("app.mouse.Listener"):
            app.toggle_recording(red=True)
            self.advance(0.5)
            app._capture("press", keyboard.KeyCode.from_char("x"))
            self.advance(0.25)
            app._capture_mouse_move(8, 15)
            app._capture_mouse_click(8, 15, mouse.Button.right, True)
            app._capture("press", keyboard.Key.f8)
            app.stop_recording()
        expected = [key(0.5, "press", "x"), MouseEvent(0.25, "move", 8, 15), MouseEvent(0, "press", 8, 15, "right")]
        self.assertEqual(app.red_events, expected)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "red.ksr.json"
            with patch("app.filedialog.asksaveasfilename", return_value=str(path)):
                app.save(red=True)
            self.assertEqual(load_events(path), expected)
            app.red_events = []
            with patch("app.filedialog.askopenfilename", return_value=str(path)):
                app.open_file(red=True)
            self.assertEqual(app.red_events, expected)
            self.assertEqual(app.red_file_path, path)
        self.assertEqual(app.events, normal)
        self.assertEqual(app.file_path, Path("normal.ksr.json"))


class DispatchTests(unittest.TestCase):
    def test_worker_submits_callbacks_without_calling_tk(self):
        root = Mock()
        post = ui_dispatcher(root)
        drain = root.after.call_args.args[1]
        root.after.reset_mock()
        seen = []

        def worker():
            post(lambda: seen.append((1, threading.get_ident())))
            post(lambda: seen.append((2, threading.get_ident())))

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        root.after.assert_not_called()
        self.assertEqual(seen, [])
        drain()
        self.assertEqual(seen, [(1, threading.get_ident()), (2, threading.get_ident())])


class PlaybackClockTests(unittest.TestCase):
    def test_cancel_wakes_a_paused_worker_without_sending_an_event(self):
        clock = PlaybackClock()
        stop = threading.Event()
        sent = Mock()
        clock.pause()
        worker = threading.Thread(target=clock.run_at, args=(clock.now(), stop, sent), daemon=True)
        worker.start()
        clock.cancel(stop)
        worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        sent.assert_not_called()
