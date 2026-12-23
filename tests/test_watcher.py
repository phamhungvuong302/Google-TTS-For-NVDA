"""Unit tests for watcher.DirectoryChangeWatcher.

The watcher depends on Win32 kernel32 APIs (FindFirstChangeNotificationW,
WaitForMultipleObjects, …).  All kernel32 calls are mocked so the tests
can run on any platform.
"""

from __future__ import annotations

import ctypes
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from tests.test_support import load_driver_module, load_fresh_driver_module

# Use a real existing directory so _watch_path's is_dir() check passes.
_REAL_DIR = Path(__file__).resolve().parent
watcher_mod = load_driver_module("watcher")


def _make_mock_kernel32(*, wait_side_effect: object = None) -> MagicMock:
    """Return a MagicMock that behaves like a kernel32 WinDLL instance.

    Parameters
    ----------
    wait_side_effect:
        Side-effect for ``WaitForMultipleObjects``.  When ``None`` the
        default returns index 0 (stop) which breaks the loop immediately.
    """

    kernel32 = MagicMock(name="kernel32")

    _INVALID = ctypes.c_void_p(-1).value
    _HANDLE_BASE = 0x1000
    _find_count = [0]

    def _create_event(*_args, **_kwargs):
        return 0x2000

    def _find_first(*_args, **_kwargs):
        _find_count[0] += 1
        if _find_count[0] <= 5:
            return _HANDLE_BASE + _find_count[0]
        return _INVALID

    def _find_next(*_args, **_kwargs):
        return True

    def _find_close(*_args, **_kwargs):
        return True

    def _close_handle(*_args, **_kwargs):
        return True

    def _set_event(*_args, **_kwargs):
        return True

    def _default_wait(*_args, **_kwargs):
        return 0  # stop handle → loop breaks immediately

    kernel32.CreateEventW.side_effect = _create_event
    kernel32.FindFirstChangeNotificationW.side_effect = _find_first
    kernel32.FindNextChangeNotification.side_effect = _find_next
    kernel32.FindCloseChangeNotification.side_effect = _find_close
    kernel32.CloseHandle.side_effect = _close_handle
    kernel32.SetEvent.side_effect = _set_event
    kernel32.WaitForMultipleObjects.side_effect = wait_side_effect if wait_side_effect is not None else _default_wait

    return kernel32


def _patch_windll(kernel32: MagicMock | None = None):
    return patch.object(
        ctypes,
        "WinDLL",
        return_value=kernel32 if kernel32 is not None else _make_mock_kernel32(),
        create=True,
    )


def _make_blocking_wait_kernel32() -> tuple[MagicMock, threading.Event]:
    """Return a mock kernel32 whose WaitForMultipleObjects blocks until SetEvent is called."""
    wait_entered = threading.Event()
    release_wait = threading.Event()

    def _wait(*_args, **_kwargs):
        wait_entered.set()
        release_wait.wait(timeout=2.0)
        return 0

    def _set_event(_h: object) -> int:
        release_wait.set()
        return 1

    kernel32 = _make_mock_kernel32(wait_side_effect=_wait)
    kernel32.SetEvent.side_effect = _set_event
    return kernel32, wait_entered


class DirectoryChangeWatcherLifecycleTests(unittest.TestCase):
    """Verify start / stop lifecycle and basic callback invocation."""

    def test_start_stop_cycle(self) -> None:
        """start() launches the thread, enters wait loop, and stop() joins it."""
        kernel32, wait_entered = _make_blocking_wait_kernel32()
        w = watcher_mod.DirectoryChangeWatcher(
            lambda: (_REAL_DIR,),
            MagicMock(),
        )
        with _patch_windll(kernel32):
            w.start()
            try:
                self.assertTrue(wait_entered.wait(timeout=2.0))
            finally:
                w.stop()
        self.assertIsNone(w._thread)

    def test_start_is_idempotent(self) -> None:
        """Calling start() twice does not spawn a second thread."""

        # Block WaitForMultipleObjects on an Event so we can observe
        # the thread while it is alive.
        block = threading.Event()

        def _wait(*_args, **_kwargs):
            block.wait()  # blocks until test signals
            return 0

        kernel32 = _make_mock_kernel32(wait_side_effect=_wait)

        with _patch_windll(kernel32):
            w = watcher_mod.DirectoryChangeWatcher(
                lambda: (_REAL_DIR,),
                MagicMock(),
            )
            w.start()
            try:
                first_thread = w._thread
                self.assertIsNotNone(first_thread)
                self.assertTrue(first_thread.is_alive())
                w.start()  # should be a no-op
                self.assertIs(w._thread, first_thread)
            finally:
                block.set()
                w.stop()
            self.assertIsNone(w._thread)

    def test_stop_is_idempotent(self) -> None:
        """Calling stop() twice does not raise and leaves watcher stopped."""
        with _patch_windll():
            w = watcher_mod.DirectoryChangeWatcher(
                MagicMock(return_value=()),
                MagicMock(),
            )
            w.start()
            try:
                w.stop()
                w.stop()  # should not raise
                self.assertIsNone(w._thread)
                self.assertIsNone(w._stopHandle)
            finally:
                w.stop()

    def test_stop_before_start(self) -> None:
        """stop() without start() is a no-op."""
        w = watcher_mod.DirectoryChangeWatcher(
            MagicMock(return_value=()),
            MagicMock(),
        )
        w.stop()  # should not raise
        self.assertIsNone(w._thread)
        self.assertIsNone(w._stopHandle)

    def test_rapid_restart_does_not_clobber_new_stop_handle(self) -> None:
        """If stop(timeout=0) returns while the old thread's finally block has not run yet,
        a subsequent start() must not have its _stopHandle cleared by the old thread."""
        handle_seq = [0x2000]
        wait_started_1 = threading.Event()
        release_thread_1 = threading.Event()
        wait_started_2 = threading.Event()
        release_thread_2 = threading.Event()
        first_handle_closed = threading.Event()
        wait_calls = [0]

        kernel32 = _make_mock_kernel32()
        default_close_handle = kernel32.CloseHandle.side_effect

        def _create_event(*_args, **_kwargs):
            handle_seq[0] += 1
            return handle_seq[0]

        def _close_handle(handle, *args, **kwargs):
            if handle == 0x2001:
                first_handle_closed.set()
            return default_close_handle(handle, *args, **kwargs)

        def _wait(*_args, **_kwargs):
            wait_calls[0] += 1
            if wait_calls[0] == 1:
                wait_started_1.set()
                release_thread_1.wait(timeout=2)
                return 0
            wait_started_2.set()
            release_thread_2.wait(timeout=2)
            return 0

        kernel32.CreateEventW.side_effect = _create_event
        kernel32.CloseHandle.side_effect = _close_handle
        kernel32.WaitForMultipleObjects.side_effect = _wait

        with _patch_windll(kernel32):
            w = watcher_mod.DirectoryChangeWatcher(
                lambda: (_REAL_DIR,),
                MagicMock(),
            )
            first_thread = None
            w.start()
            try:
                first_thread = w._thread
                self.assertTrue(wait_started_1.wait(timeout=2))
                first_handle = w._stopHandle
                self.assertEqual(0x2001, first_handle)

                # Stop with timeout=0 so thread 1 is still inside WaitForMultipleObjects.
                with self.assertLogs(watcher_mod.log, level="WARNING"):
                    w.stop(timeout=0.0)
                # Immediately start thread 2 before thread 1 exits.
                w.start()
                self.assertTrue(wait_started_2.wait(timeout=2))
                second_handle = w._stopHandle
                self.assertEqual(0x2002, second_handle)

                # Now let thread 1 exit and run its finally block.
                release_thread_1.set()
                self.assertTrue(first_handle_closed.wait(timeout=2))
                if first_thread is not None:
                    first_thread.join(timeout=2)
                    self.assertFalse(first_thread.is_alive())

                # Thread 1's finally block must NOT have cleared thread 2's _stopHandle!
                self.assertEqual(second_handle, w._stopHandle)
                self.assertIsNotNone(w._kernel32)
            finally:
                release_thread_1.set()
                release_thread_2.set()
                w.stop()
                if first_thread is not None:
                    first_thread.join(timeout=2)
            self.assertIsNone(w._stopHandle)


def _make_signal_wait(
    signalCount: int = 1,
    *,
    signalEvents: list[threading.Event] | None = None,
    onStop: threading.Event | None = None,
):
    """Build a WaitForMultipleObjects side_effect returning notification `signalCount` times then stop."""
    calls = 0

    def _wait(*_args, **_kwargs):
        nonlocal calls
        idx = calls
        calls += 1
        if idx < signalCount:
            if signalEvents is not None and idx < len(signalEvents):
                signalEvents[idx].set()
            return 1
        if onStop is not None:
            onStop.set()
        return 0

    return _wait


class DirectoryChangeWatcherCallbackTests(unittest.TestCase):
    """Verify that the user callback is invoked with the correct reason."""

    def test_callback_receives_correct_reason(self) -> None:
        cb = MagicMock()
        done = threading.Event()
        kernel32 = _make_mock_kernel32(wait_side_effect=_make_signal_wait(1, onStop=done))

        with _patch_windll(kernel32):
            w = watcher_mod.DirectoryChangeWatcher(
                lambda: (_REAL_DIR,),
                cb,
            )
            w.start()
            try:
                self.assertTrue(done.wait(timeout=2))
            finally:
                w.stop()

        cb.assert_called_once()
        reason = cb.call_args[0][0]
        self.assertIn("watched directory changed", reason)
        self.assertIn(str(_REAL_DIR), reason)

    def test_callback_not_invoked_on_immediate_stop(self) -> None:
        """When WaitForMultipleObjects returns stop immediately, callback is not called."""
        cb = MagicMock()

        with _patch_windll():
            w = watcher_mod.DirectoryChangeWatcher(
                lambda: (_REAL_DIR,),
                cb,
            )
            w.start()
            w.stop()

        cb.assert_not_called()

    def test_multiple_signals_invoke_callback_each_time(self) -> None:
        """Each notification signal invokes the callback independently."""
        cb = MagicMock()
        signal_events = [threading.Event() for _ in range(3)]
        done = threading.Event()
        kernel32 = _make_mock_kernel32(wait_side_effect=_make_signal_wait(3, signalEvents=signal_events, onStop=done))

        with _patch_windll(kernel32):
            w = watcher_mod.DirectoryChangeWatcher(
                lambda: (_REAL_DIR,),
                cb,
            )
            w.start()
            try:
                for evt in signal_events:
                    self.assertTrue(evt.wait(timeout=2))
                self.assertTrue(done.wait(timeout=2))
            finally:
                w.stop()

        self.assertEqual(cb.call_count, 3)

    def test_paths_called_each_iteration(self) -> None:
        """The paths callable is re-invoked on every wait cycle."""
        paths = MagicMock(return_value=(_REAL_DIR,))
        cb = MagicMock()
        ready = threading.Event()
        kernel32 = _make_mock_kernel32(wait_side_effect=_make_signal_wait(2, onStop=ready))

        with _patch_windll(kernel32):
            w = watcher_mod.DirectoryChangeWatcher(paths, cb)
            w.start()
            try:
                self.assertTrue(ready.wait(timeout=2))
            finally:
                w.stop()

        self.assertGreaterEqual(paths.call_count, 3)


class DirectoryChangeWatcherEdgeCaseTests(unittest.TestCase):
    """Edge cases: no valid paths, empty callback, etc."""

    def test_nothing_to_watch_exits_thread(self) -> None:
        """When no paths are directories the watcher thread exits promptly."""
        cb = MagicMock()
        kernel32 = _make_mock_kernel32()

        # All paths return invalid handles (clear side_effect set by helper first).
        kernel32.FindFirstChangeNotificationW.side_effect = None
        kernel32.FindFirstChangeNotificationW.return_value = ctypes.c_void_p(-1).value

        with _patch_windll(kernel32):
            w = watcher_mod.DirectoryChangeWatcher(
                lambda: (_REAL_DIR,),
                cb,
            )
            w.start()
            w.stop()

        cb.assert_not_called()
        kernel32.WaitForMultipleObjects.assert_not_called()
        self.assertIsNone(w._thread)

    def test_empty_paths_tuple_exits_thread(self) -> None:
        """An empty paths tuple causes immediate exit."""
        cb = MagicMock()

        with _patch_windll():
            w = watcher_mod.DirectoryChangeWatcher(
                MagicMock(return_value=()),
                cb,
            )
            w.start()
            w.stop()

        cb.assert_not_called()

    def test_all_notification_handles_closed(self) -> None:
        """Every FindFirstChangeNotification handle is closed in the finally block."""
        cb = MagicMock()
        done = threading.Event()
        kernel32 = _make_mock_kernel32(wait_side_effect=_make_signal_wait(1, onStop=done))

        with _patch_windll(kernel32):
            w = watcher_mod.DirectoryChangeWatcher(
                lambda: (_REAL_DIR,),
                cb,
            )
            w.start()
            try:
                self.assertTrue(done.wait(timeout=2))
            finally:
                w.stop()

        self.assertEqual(
            kernel32.FindCloseChangeNotification.call_count,
            1,
        )

    def test_find_next_failure_closes_handle_and_re_registers_instead_of_spinning(self) -> None:
        """If FindNextChangeNotification returns False, the loop closes handles instead of tight-looping."""
        cb = MagicMock()
        re_registered = threading.Event()
        kernel32 = _make_mock_kernel32(wait_side_effect=_make_signal_wait(1, onStop=re_registered))
        kernel32.FindNextChangeNotification.side_effect = None
        kernel32.FindNextChangeNotification.return_value = False

        with _patch_windll(kernel32):
            w = watcher_mod.DirectoryChangeWatcher(
                lambda: (_REAL_DIR,),
                cb,
            )
            w.start()
            try:
                self.assertTrue(re_registered.wait(timeout=2))
            finally:
                w.stop()

        self.assertEqual(2, kernel32.FindFirstChangeNotificationW.call_count)
        self.assertEqual(2, kernel32.FindCloseChangeNotification.call_count)

    def test_close_handle_called_on_exit(self) -> None:
        """CloseHandle is called for the stop event when _run exits."""
        kernel32, wait_entered = _make_blocking_wait_kernel32()

        with _patch_windll(kernel32):
            w = watcher_mod.DirectoryChangeWatcher(
                lambda: (_REAL_DIR,),
                MagicMock(),
            )
            w.start()
            try:
                self.assertTrue(wait_entered.wait(timeout=2.0))
            finally:
                w.stop()

        kernel32.CloseHandle.assert_called_with(0x2000)


@unittest.skipUnless(
    hasattr(ctypes, "WinDLL"),
    "Integration tests require Win32 kernel32",
)
class DirectoryChangeWatcherIntegrationTests(unittest.TestCase):
    """Integration tests using real Win32 kernel32 and temp directories."""

    def setUp(self) -> None:
        self._tmpdir = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="watcher_test_")))

    def _load_real_watcher(self) -> object:
        """Load the watcher module fresh (not cached) to bypass mocks."""
        return load_fresh_driver_module("watcher")

    @staticmethod
    def _wait_until_watching(watcher: Any, expected_dirs: int) -> threading.Event:
        """Wrap ``watcher._watch_path`` to signal once *expected_dirs* handles are open."""
        ready = threading.Event()
        watched = 0
        orig_watch_path = watcher._watch_path

        def _tracking_watch_path(kernel32: Any, path: Path) -> int | None:
            nonlocal watched
            handle = orig_watch_path(kernel32, path)
            if handle:
                watched += 1
                if watched >= expected_dirs:
                    ready.set()
            return handle

        watcher._watch_path = _tracking_watch_path
        return ready

    def _run_integration_watch(self, trigger_action: Any) -> tuple[bool, MagicMock]:
        watcher_mod = self._load_real_watcher()
        cb = MagicMock()
        callback_fired = threading.Event()

        def _on_change(reason: str) -> None:
            cb(reason)
            callback_fired.set()

        w = watcher_mod.DirectoryChangeWatcher(lambda: (self._tmpdir,), _on_change)
        watch_ready = self._wait_until_watching(w, 1)
        w.start()
        try:
            self.assertTrue(watch_ready.wait(timeout=3), "Watcher did not open notification handle in time")
            trigger_action()
            fired = callback_fired.wait(timeout=3)
        finally:
            w.stop()
        return fired, cb

    def test_detects_file_creation(self) -> None:
        """Creating a file in a watched directory triggers the callback."""
        test_file = self._tmpdir / "trigger.txt"
        fired, cb = self._run_integration_watch(lambda: test_file.write_text("hello", encoding="utf-8"))
        self.assertTrue(fired, "Callback was not triggered by file creation")
        reason = cb.call_args[0][0]
        self.assertIn("watched directory changed", reason)
        self.assertIn(str(self._tmpdir), reason)

    def test_detects_file_deletion(self) -> None:
        """Deleting a file in a watched directory triggers the callback."""
        test_file = self._tmpdir / "to_delete.txt"
        test_file.write_text("delete me", encoding="utf-8")
        fired, _cb = self._run_integration_watch(test_file.unlink)
        self.assertTrue(fired, "Callback was not triggered by file deletion")

    def test_multiple_dirs_watched(self) -> None:
        """Changes in multiple directories are both detected."""
        watcher_mod = self._load_real_watcher()
        dir_a = self._tmpdir / "a"
        dir_b = self._tmpdir / "b"
        dir_a.mkdir()
        dir_b.mkdir()

        reasons: list[str] = []
        dir_a_fired = threading.Event()
        dir_b_fired = threading.Event()

        def _on_change(reason: str) -> None:
            reasons.append(reason)
            if str(dir_a) in reason:
                dir_a_fired.set()
            if str(dir_b) in reason:
                dir_b_fired.set()

        w = watcher_mod.DirectoryChangeWatcher(
            lambda: (dir_a, dir_b),
            _on_change,
        )
        watch_ready = self._wait_until_watching(w, 2)
        w.start()
        try:
            self.assertTrue(watch_ready.wait(timeout=3), "Watcher did not open handles for both dirs in time")

            (dir_a / "file_a.txt").write_text("a", encoding="utf-8")
            fired_a = dir_a_fired.wait(timeout=3)

            (dir_b / "file_b.txt").write_text("b", encoding="utf-8")
            fired_b = dir_b_fired.wait(timeout=3)
        finally:
            w.stop()

        self.assertTrue(fired_a, f"Callback was not triggered for dir_a; reasons={reasons!r}")
        self.assertTrue(fired_b, f"Callback was not triggered for dir_b; reasons={reasons!r}")

    def test_stop_prevents_further_callbacks(self) -> None:
        """After stop(), no more callbacks fire."""
        watcher_mod = self._load_real_watcher()
        cb = MagicMock()

        w = watcher_mod.DirectoryChangeWatcher(
            lambda: (self._tmpdir,),
            cb,
        )
        watch_ready = self._wait_until_watching(w, 1)
        w.start()
        try:
            self.assertTrue(watch_ready.wait(timeout=3), "Watcher did not open notification handle in time")
        finally:
            w.stop()

        self.assertIsNone(w._thread)
        # Now create a file — callback should NOT fire because watcher thread has exited.
        (self._tmpdir / "late.txt").write_text("late", encoding="utf-8")

        cb.assert_not_called()


class DirectoryChangeWatcherLoggingTests(unittest.TestCase):
    """Verify watcher logs use NVDA logger compatibility including DEBUGWARNING."""

    def test_wait_failure_logs_debug_warning(self) -> None:
        fresh_watcher = load_fresh_driver_module("watcher")
        kernel32 = _make_mock_kernel32(
            wait_side_effect=lambda *_a, **_k: fresh_watcher.DirectoryChangeWatcher._WAIT_FAILED
        )
        w = fresh_watcher.DirectoryChangeWatcher(lambda: (_REAL_DIR,), lambda _r: None)
        with (
            patch.object(w, "_ensure_kernel32", return_value=kernel32),
            self.assertLogs(fresh_watcher.log, level=15) as logs,
        ):
            w._run()
        self.assertTrue(any("DEBUGWARNING" in entry and "wait failed" in entry for entry in logs.output))


if __name__ == "__main__":
    unittest.main()
