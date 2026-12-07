import sys
import os

from patcher.utils.admin import is_admin, run_as_admin
from patcher.utils.console import setup_console
from patcher.cli import run_cli, confirmed


if __name__ == "__main__":
    if "--desktop-patcher" in sys.argv:
        from patcher.desktop_helper import main as desktop_main
        sys.exit(desktop_main(sys.argv[sys.argv.index("--desktop-patcher")+1:]))
    if "--version" in sys.argv:
        from patcher.constants import PROJECT_NAME, VERSION
        print(f"{PROJECT_NAME} {VERSION}")
        sys.exit(0)
    if "--help" in sys.argv and "--agy-aicode" not in sys.argv:
        print("MirrorPatch: Antigravity personal AICode compatibility and diagnostics")
        print("  --version                         Print patcher version")
        print("  --check --json                    Inspect installed components")
        print("  --watch                           Run background watcher for auto-repatch after updates")
        print("  --hub-auth-status --json          Read running Hub authentication status")
        print("  --agy-aicode install|status|restore --profile cli|hub|manager|ide --target PATH")
        print("  --source PATH                     Optional audited native source executable")
        print("Run without arguments for the interactive menu; choose 13 for AICode.")
        sys.exit(0)
    if "--agy-aicode" in sys.argv:
        from patcher.agy.aicode import main as aicode_main
        sys.exit(aicode_main(sys.argv[1:]))

    if any(flag in sys.argv for flag in ("--check", "--status", "--check-and-patch", "--auto", "--watch", "--hub-auth-status")):
        from autopatch import run_command
        sys.exit(run_command(sys.argv[1:]))

    setup_console()
    if (os.name == "nt" and os.environ.get("MIRRORPATCH_ELEVATE") == "1"
            and os.environ.get("SKIP_ELEVATION") != "1" and not is_admin()):
        if run_as_admin():
            sys.exit(0)
        else:
            print("  [!] Could not elevate privileges. The script may fail to modify files.")
    elif os.name == "posix" and not is_admin():
        print("  [!] Root access is required to patch files in the root directory.")
        if confirmed("Re-launch with sudo?"):
            try:
                if getattr(sys, "frozen", False):
                    args = ["sudo", sys.executable] + sys.argv[1:]
                else:
                    args = ["sudo", sys.executable] + sys.argv
                os.execvp("sudo", args)
            except Exception as e:
                print(f"  [!] Failed to re-launch with sudo: {e}")
                sys.exit(1)
        else:
            from patcher.constants import COLOR_YELLOW
            from patcher.utils.console import color
            print(color("  [!] Proceeding without root. Write errors are possible.", COLOR_YELLOW))
            print()

    try:
        run_cli()
    except KeyboardInterrupt:
        print("\n  [i] Exiting...")
        sys.exit(0)
    except (PermissionError, OSError) as e:
        # Страховка от необработанного traceback как на скриншоте
        # (бэкап language_server.agybak -> Errno 1 Operation not permitted):
        # вместо "Failed to execute script 'main'" показываем понятную подсказку.
        print(f"\n  [!] Filesystem error: {e}")
        import sys as _sys

        if _sys.platform == "darwin":
            print("  [i] macOS blocked writing inside Antigravity.app.")
            print("  [i] Close Antigravity and re-run with sudo:")
            print("        sudo python main.py   (or sudo ./Open_AG_Patcher)")
            print("  [i] If it still says 'Operation not permitted', check flags:")
            print("        ls -lO /Applications/Antigravity.app/Contents/resources/bin/language_server")
        else:
            print("  [i] No write access — re-run as admin/root and close Antigravity first.")
        sys.exit(1)
    except Exception as e:
        print(f"\n  [!] Unexpected error: {e}")
        print("  [i] Please report it: https://github.com/Lotargo/mirror-patch/issues")
        sys.exit(1)
