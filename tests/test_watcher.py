import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "source"))

import autopatch
import watcher


class AutopatchVerificationTests(unittest.TestCase):
    def test_accepts_patched_status(self):
        comp = {"path": r"C:\agy\agy.exe", "status": "patched", "file_status": "patched"}
        self.assertTrue(autopatch._is_verified_after_patch(comp, r"C:\agy\agy.exe"))

    def test_accepts_official_routing_cli_after_repatch(self):
        comp = {
            "path": r"C:\agy\agy.exe",
            "status": "not_applicable",
            "file_status": "official",
            "prediction_route": "official",
        }
        self.assertTrue(autopatch._is_verified_after_patch(comp, r"C:\agy\agy.exe"))

    def test_rejects_unpatched_or_mismatched_path(self):
        comp = {"path": r"C:\agy\agy.exe", "status": "unpatched", "file_status": "unpatched"}
        self.assertFalse(autopatch._is_verified_after_patch(comp, r"C:\agy\agy.exe"))
        other = {"path": r"C:\other\agy.exe", "status": "patched", "file_status": "patched"}
        self.assertFalse(autopatch._is_verified_after_patch(other, r"C:\agy\agy.exe"))


class WatcherLoopTests(unittest.TestCase):
    def _make_loop(self, stats, patch_results):
        clock = [0.0]
        notifications = []
        logs = []
        calls = [0]

        def time_fn():
            return clock[0]

        def sleep_fn(sec):
            clock[0] += sec

        def patch_fn():
            idx = min(calls[0], len(patch_results) - 1)
            calls[0] += 1
            res = patch_results[idx]
            if callable(res):
                return res()
            return res

        loop = watcher.WatcherLoop(
            interval=3.0,
            debounce=1.0,
            retry_interval=10.0,
            recheck_interval=600.0,
            notify=True,
            discover_fn=lambda: [r"C:\agy\agy.exe"],
            stat_fn=lambda p: stats.get(p),
            patch_fn=patch_fn,
            notify_fn=lambda title, msg: notifications.append((title, msg)),
            sleep_fn=sleep_fn,
            time_fn=time_fn,
            log_fn=logs.append,
        )
        return loop, clock, notifications, logs, calls

    def test_detects_update_repatches_once_and_notifies(self):
        stats = {r"C:\agy\agy.exe": (100, 1000)}

        def repatch_and_bump_mtime():
            # Simulate patcher writing back to agy.exe (changes mtime)
            stats[r"C:\agy\agy.exe"] = (201, 2000)
            return {
                "success": True,
                "applied_count": 1,
                "attempted_count": 1,
                "actions": [{"path": r"C:\agy\agy.exe", "status": "applied", "error": None}],
                "final_status": {"actionable_count": 0},
            }

        loop, _clock, notifications, _logs, calls = self._make_loop(
            stats,
            [
                {"success": True, "applied_count": 0, "attempted_count": 0, "actions": [], "final_status": {"actionable_count": 0}},
                repatch_and_bump_mtime,
            ],
        )

        loop.startup()
        self.assertEqual(calls[0], 1)
        self.assertEqual(notifications, [])

        # Unchanged -> idle
        self.assertEqual(loop.tick(), "idle")
        self.assertEqual(calls[0], 1)

        # Auto-updater replaces agy.exe
        stats[r"C:\agy\agy.exe"] = (200, 2000)
        self.assertEqual(loop.tick(), "changed")
        self.assertEqual(calls[0], 2)
        self.assertEqual(len(notifications), 1)
        self.assertIn("agy.exe", notifications[0][1])

        # Next tick must NOT re-trigger on our own patch write (mtime 201)
        self.assertEqual(loop.tick(), "idle")
        self.assertEqual(calls[0], 2)

    def test_retries_when_file_locked_then_succeeds(self):
        stats = {r"C:\agy\agy.exe": (100, 1000)}
        locked_result = {
            "success": False,
            "applied_count": 0,
            "attempted_count": 1,
            "actions": [{"path": r"C:\agy\agy.exe", "status": "failed", "error": "PermissionError"}],
            "final_status": {"actionable_count": 1},
        }
        ok_result = {
            "success": True,
            "applied_count": 1,
            "attempted_count": 1,
            "actions": [{"path": r"C:\agy\agy.exe", "status": "applied", "error": None}],
            "final_status": {"actionable_count": 0},
        }
        loop, clock, notifications, _logs, calls = self._make_loop(stats, [locked_result, ok_result])

        loop.startup()
        self.assertTrue(loop.pending_retry)
        self.assertEqual(calls[0], 1)

        # Before retry_interval -> idle
        clock[0] += 5.0
        self.assertEqual(loop.tick(), "idle")
        self.assertEqual(calls[0], 1)

        # After retry_interval -> retries and succeeds
        clock[0] += 6.0
        self.assertEqual(loop.tick(), "retried")
        self.assertFalse(loop.pending_retry)
        self.assertEqual(calls[0], 2)
        self.assertEqual(len(notifications), 1)

    def test_notifies_and_does_not_retry_when_actionable_targets_applied_with_partial_coverage(self):
        stats = {r"C:\agy\agy.exe": (100, 1000)}

        def repatch_with_unsupported_hub():
            stats[r"C:\agy\agy.exe"] = (201, 2000)
            return {
                "success": False,
                "applied_count": 1,
                "attempted_count": 1,
                "actions": [{"path": r"C:\agy\agy.exe", "status": "applied", "error": None}],
                "final_status": {"actionable_count": 0},
            }

        loop, clock, notifications, logs, calls = self._make_loop(
            stats,
            [
                {"success": False, "applied_count": 0, "attempted_count": 0, "actions": [], "final_status": {"actionable_count": 0}},
                repatch_with_unsupported_hub,
            ],
        )

        loop.startup()
        self.assertFalse(loop.pending_retry)
        self.assertEqual(notifications, [])

        stats[r"C:\agy\agy.exe"] = (200, 2000)
        self.assertEqual(loop.tick(), "changed")
        self.assertFalse(loop.pending_retry)
        self.assertEqual(len(notifications), 1)
        self.assertIn("agy.exe", notifications[0][1])
        self.assertTrue(any("Auto-repatched successfully: agy.exe" in line for line in logs))

        clock[0] += 30.0
        self.assertEqual(loop.tick(), "idle")
        self.assertEqual(calls[0], 2)


if __name__ == "__main__":
    unittest.main()
