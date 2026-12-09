"""Background watcher that monitors Antigravity binaries and auto-repatches after updates."""

import os
import signal
import subprocess
import sys
import time
from xml.sax.saxutils import escape as xml_escape

from autopatch import check_and_patch, log
from patcher.agy.discovery import find_agy_binary
from patcher.ide.discovery import find_install_root, find_main_js
from patcher.manager.discovery import find_manager_binary
from patcher.vscode.discovery import expected_hub_binary, find_gemini_antigravity_binary


MUTEX_NAME = "Local\\MirrorPatchAutoWatch"
ERROR_ALREADY_EXISTS = 183


class SingleInstanceLock:
    """Prevents multiple watcher instances from running in the same user session."""

    def __init__(self, name=MUTEX_NAME):
        self.name = name
        self._handle = None

    def acquire(self):
        if os.name != "nt":
            return True
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateMutexW(None, False, self.name)
        if not handle:
            return False
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def release(self):
        if self._handle and os.name == "nt":
            import ctypes

            ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(self._handle)
            self._handle = None


def discover_watch_targets():
    """Return deduplicated paths of Antigravity binaries/scripts to watch for updates."""
    candidates = []
    for finder in (find_agy_binary, expected_hub_binary, find_gemini_antigravity_binary, find_manager_binary):
        try:
            path = finder()
            if path:
                candidates.append(path)
        except Exception:
            pass
    try:
        root = find_install_root()
        if root:
            main_js = find_main_js(root)
            if main_js:
                candidates.append(main_js)
    except Exception:
        pass

    seen = set()
    targets = []
    for path in candidates:
        norm = os.path.normcase(os.path.abspath(path))
        if norm not in seen:
            seen.add(norm)
            targets.append(os.path.abspath(path))
    return targets


def stat_file(path):
    """Return (st_mtime_ns, st_size) for an existing file, or None if missing."""
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def snapshot_targets(paths, stat_fn=stat_file):
    return {path: stat_fn(path) for path in paths}


def diff_snapshots(before, after):
    changed = []
    for path in set(before) | set(after):
        if before.get(path) != after.get(path):
            changed.append(path)
    return sorted(changed)


def send_windows_notification(title, message):
    """Show a non-blocking Windows toast without flashing a console window."""
    if os.name != "nt":
        return
    safe_title = xml_escape(str(title))
    safe_message = xml_escape(str(message))
    ps_script = (
        "$t=[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime];"
        "$xml=New-Object Windows.Data.Xml.Dom.XmlDocument;"
        f"$xml.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text>{safe_title}</text><text>{safe_message}</text></binding></visual></toast>');"
        "$n=[Windows.UI.Notifications.ToastNotification]::new($xml);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('MirrorPatch').Show($n)"
    )
    try:
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                ps_script,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            timeout=5,
            check=False,
        )
    except Exception:
        pass


class WatcherLoop:
    def __init__(
        self,
        *,
        interval=3.0,
        debounce=3.0,
        retry_interval=20.0,
        recheck_interval=1800.0,
        notify=True,
        discover_fn=discover_watch_targets,
        stat_fn=stat_file,
        patch_fn=check_and_patch,
        notify_fn=send_windows_notification,
        sleep_fn=time.sleep,
        time_fn=time.monotonic,
        log_fn=log,
    ):
        self.interval = max(0.5, float(interval))
        self.debounce = max(0.0, float(debounce))
        self.retry_interval = max(1.0, float(retry_interval))
        self.recheck_interval = max(10.0, float(recheck_interval))
        self.notify = bool(notify)
        self.discover_fn = discover_fn
        self.stat_fn = stat_fn
        self.patch_fn = patch_fn
        self.notify_fn = notify_fn
        self.sleep_fn = sleep_fn
        self.time_fn = time_fn
        self.log_fn = log_fn

        self.targets = []
        self.snapshot = {}
        self.pending_retry = False
        self.last_retry_at = 0.0
        self.last_recheck_at = 0.0
        self._last_error_signature = None

    def _wait_for_stable(self, changed_paths, max_wait=60.0):
        if self.debounce <= 0:
            return
        deadline = self.time_fn() + max_wait
        step = min(self.debounce, 1.0)
        prev = {p: self.stat_fn(p) for p in changed_paths}
        stable_since = self.time_fn()
        while self.time_fn() < deadline:
            self.sleep_fn(step)
            curr = {p: self.stat_fn(p) for p in changed_paths}
            if curr != prev:
                prev = curr
                stable_since = self.time_fn()
            elif (self.time_fn() - stable_since) >= self.debounce:
                return

    def _refresh_targets(self):
        self.targets = self.discover_fn()
        self.snapshot = snapshot_targets(self.targets, self.stat_fn)

    def _apply_and_handle(self, reason):
        self.log_fn(f"[watch] Running autopatch ({reason})")
        try:
            result = self.patch_fn()
        except Exception as exc:
            self.log_fn(f"[watch] Autopatch raised error: {exc}")
            self.pending_retry = True
            self.last_retry_at = self.time_fn()
            return False

        self._refresh_targets()
        applied = result.get("applied_count", 0)
        attempted = result.get("attempted_count", 0)
        success = bool(result.get("success"))
        actions = result.get("actions", [])
        final_status = result.get("final_status") or {}
        actionable = final_status.get("actionable_count", 0)
        all_actions_applied = applied > 0 and all(a.get("status") == "applied" for a in actions)

        if applied > 0 and (success or (all_actions_applied and actionable == 0)):
            names = [os.path.basename(a["path"]) for a in actions if a.get("status") == "applied"]
            summary = ", ".join(names) or "Antigravity"
            suffix = "" if success else " (partial overall coverage)"
            self.log_fn(f"[watch] Auto-repatched successfully: {summary}{suffix}")
            self.pending_retry = False
            self._last_error_signature = None
            if self.notify:
                self.notify_fn("MirrorPatch: auto-repatched", f"Updated and repatched: {summary}")
            return True

        if not success and (actionable > 0 or any(a.get("status") != "applied" for a in actions)):
            errors = [a.get("error") or a.get("status") for a in actions if a.get("status") != "applied"]
            sig = "|".join(str(e) for e in errors) or "incomplete"
            if sig != self._last_error_signature:
                self.log_fn(f"[watch] Patch pending retry (file may be locked or updating): {sig}")
                self._last_error_signature = sig
            self.pending_retry = True
            self.last_retry_at = self.time_fn()
            return False

        self.pending_retry = False
        self._last_error_signature = None
        return success

    def startup(self):
        self._refresh_targets()
        self.log_fn(f"[watch] Started monitoring {len(self.targets)} target(s): {', '.join(self.targets) or 'none'}")
        self.last_recheck_at = self.time_fn()
        self._apply_and_handle("startup")

    def tick(self):
        now = self.time_fn()
        current = snapshot_targets(self.targets, self.stat_fn)
        changed = diff_snapshots(self.snapshot, current)

        if changed:
            names = ", ".join(os.path.basename(p) for p in changed)
            self.log_fn(f"[watch] Detected file change: {names}")
            self._wait_for_stable(changed)
            self._apply_and_handle(f"file changed: {names}")
            return "changed"

        if self.pending_retry and (now - self.last_retry_at) >= self.retry_interval:
            self._apply_and_handle("retry locked target")
            return "retried"

        if (now - self.last_recheck_at) >= self.recheck_interval:
            self.last_recheck_at = now
            new_targets = self.discover_fn()
            new_snapshot = snapshot_targets(new_targets, self.stat_fn)
            if diff_snapshots(self.snapshot, new_snapshot):
                self.targets = new_targets
                self._apply_and_handle("periodic recheck detected change")
                return "rechecked_changed"
            self.targets = new_targets
            self.snapshot = new_snapshot
            return "rechecked"

        return "idle"

    def run_forever(self, stop_flag=None):
        self.startup()
        while not (stop_flag and stop_flag()):
            self.sleep_fn(self.interval)
            if stop_flag and stop_flag():
                break
            self.tick()


def run_watcher(
    *,
    interval=3.0,
    debounce=3.0,
    retry_interval=20.0,
    recheck_interval=1800.0,
    notify=True,
):
    lock = SingleInstanceLock()
    if not lock.acquire():
        log("[watch] Another MirrorPatch watcher instance is already running; exiting.")
        return 0

    stopping = False

    def _handle_stop(signum, _frame):
        nonlocal stopping
        stopping = True
        log(f"[watch] Received stop signal ({signum}); shutting down.")

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_stop)
            except (ValueError, OSError):
                pass

    loop = WatcherLoop(
        interval=interval,
        debounce=debounce,
        retry_interval=retry_interval,
        recheck_interval=recheck_interval,
        notify=notify,
    )
    try:
        loop.run_forever(stop_flag=lambda: stopping)
    except KeyboardInterrupt:
        log("[watch] Interrupted; shutting down.")
    finally:
        lock.release()
    return 0
