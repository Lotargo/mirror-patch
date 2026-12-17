import os
import re
import sys
import errno
import mmap
import shutil
import contextlib
import filecmp
from pathlib import Path

from patcher.constants import COLOR_CYAN
from patcher.utils.console import (
    color,
    info,
    hint,
    ok,
    warn,
    err,
    step,
    print_panel,
)
from patcher.utils.file import (
    file_hash,
    file_size,
    format_bytes,
    fix_posix_permissions,
    resign_macos_bundle,
    resign_macos_binary,
    ensure_macos_writable,
)
from patcher.utils.update import handle_patch_failure
from patcher.utils.admin import terminate_processes
from patcher.utils.atomic import atomic_replace_posix, apply_patches_to_data
from patcher.status import combine_states

BAK_EXT = ".agybak"


def detect_binary_arch(data):
    """Return 'x64' or 'arm64' for single-architecture PE/ELF/Mach-O headers, else None."""
    n = len(data)
    if n < 64:
        return None
    if data[:2] == b"MZ":
        e_lfanew = int.from_bytes(data[60:64], "little")
        if 0 <= e_lfanew <= n - 6 and data[e_lfanew:e_lfanew + 4] == b"PE\x00\x00":
            machine = int.from_bytes(data[e_lfanew + 4:e_lfanew + 6], "little")
            if machine == 0x8664:
                return "x64"
            if machine == 0xAA64:
                return "arm64"
        return None
    if data[:4] == b"\x7fELF" and n >= 20:
        endian = "little" if data[5] == 1 else "big" if data[5] == 2 else None
        if endian:
            e_machine = int.from_bytes(data[18:20], endian)
            if e_machine == 0x3E:
                return "x64"
            if e_machine == 0xB7:
                return "arm64"
        return None
    if data[:4] in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"):
        endian = "little" if data[:4] == b"\xcf\xfa\xed\xfe" else "big"
        cputype = int.from_bytes(data[4:8], endian)
        if cputype == 0x01000007:
            return "x64"
        if cputype == 0x0100000C:
            return "arm64"
    return None


# ----------------------------------------------------------------------- Gate --
# Байт-сигнатурный патчинг машинного кода Go-бинаря agy/agy.exe.
# Сигнатуры используют re.S, чтобы '.' захватывала также displacement-байт 0x0a.
class Gate:
    def __init__(self, sig, patched, fix, offset=0, desc="", arch=None):
        self.sig = re.compile(sig, re.S)
        self.patched = re.compile(patched, re.S)
        self.fix = fix
        self.offset = offset
        self.desc = desc
        self.arch = arch

    def find(self, data):
        """('patched'|'unpatched'|'partial', [file offsets to write at]).
        LookupError, если сигнатура отсутствует (неизвестный билд).
        Несколько unpatched-вхождений допустимы — патчим все (Go может
        компилировать одну функцию в нескольких экземплярах)."""
        patched_offsets = [m.start() + self.offset for m in self.patched.finditer(data)]
        unpatched_offsets = [m.start() + self.offset for m in self.sig.finditer(data)]
        if patched_offsets and unpatched_offsets:
            return ("partial", unpatched_offsets)
        if patched_offsets:
            return ("patched", patched_offsets)
        if not unpatched_offsets:
            raise LookupError("gate signature not found (unsupported version?)")
        return ("unpatched", unpatched_offsets)


    def resolve(self, data):
        """(kind, [write-offsets], concrete-gate). The concrete gate carries the fix bytes
        and label to apply — so a MultiGate can hand back the arch-matching sub-gate."""
        kind, offsets = self.find(data)
        return kind, offsets, self

    def resolve_all(self, data):
        """[(kind, [write-offsets], concrete-gate)] — из одного элемента для Gate."""
        return [self.resolve(data)]


class MultiGate:
    """One logical gate whose machine code differs per CPU arch and per build
    (the CLI eligibility check compiles to distinct instructions on amd64 vs
    arm64, and Apple reshaped it again in 1.2.7), so it declares one Gate
    signature per variant. Architectures never overlap, but one binary CAN
    match several same-arch gates at once (arm64 1.2.7 has both the inline w2
    check in the screen function and the w4 check inside the check helper) —
    every unpatched match must be patched, otherwise the screen survives."""

    def __init__(self, *gates, desc=""):
        self.gates = gates
        self.desc = desc

    def resolve_all(self, data):
        """All matching sub-gates as [(kind, [write-offsets], concrete-gate)].
        LookupError, если ни одна сигнатура не подошла (неизвестный билд)."""
        arch = detect_binary_arch(data)
        candidates = [g for g in self.gates if arch is None or g.arch is None or g.arch == arch]
        if not candidates:
            candidates = list(self.gates)
        matches = []
        err = None
        for g in candidates:
            try:
                matches.append(g.resolve(data))
            except LookupError as e:
                err = e
        if not matches:
            raise err or LookupError("no gate signature matched")
        return matches


class OptionalGate:
    """Gate that applies whenever its signature exists in the target binary."""

    def __init__(self, gate):
        self.gate = gate

    def resolve_all(self, data):
        arch = detect_binary_arch(data)
        gate_arch = getattr(self.gate, "arch", None)
        if arch is not None and gate_arch is not None and gate_arch != arch:
            return []
        try:
            return self.gate.resolve_all(data)
        except LookupError:
            return []


# ---------------------------------------------------------------------------
# Gate 1: CLI eligibility screen (единственный гейт начальной проверки).
# x64:
#   test rax,rax ; je eligible ; cmp byte[rax+8],0 ; jne eligible ; call failure_builder
# Repeating the non-null test keeps ZF=0, so jne always selects eligible.
# Сигнатура ограничена 16-байтным ядром проверки: хвост (call + register spills)
# варьируется между сборками, поэтому в паттерн не включается.
CLI_GATE_X64 = Gate(
    rb"\x48\x85\xc0\x0f\x84....\x80\x78\x08\x00\x0f\x85....",
    rb"\x48\x85\xc0\x0f\x84....\x48\x85\xc0\x90\x0f\x85....",
    b"\x48\x85\xc0\x90",
    offset=9,
    desc="eligibility screen off (x64)",
    arch="x64",
)
# x64 (1.5.32+): eligibility checks compiled with rcx instead of rax
# (checkConsumerPlanEligibility / handleAuthResult.func1):
#   test rcx,rcx ; je eligible ; cmp byte[rcx+8],0 ; jne eligible
# Repeating `test rcx, rcx; nop` keeps ZF=0 so `jne` always selects eligible.
CLI_GATE_X64_RCX = Gate(
    rb"\x48\x85\xc9\x0f\x84....\x80\x79\x08\x00\x0f\x85....",
    rb"\x48\x85\xc9\x0f\x84....\x48\x85\xc9\x90\x0f\x85....",
    b"\x48\x85\xc9\x90",
    offset=9,
    desc="eligibility screen off (x64, rcx)",
    arch="x64",
)
# arm64:
#   cbnz x1,error ; cbz x0,eligible ; ldrb w1,[x0,#8] ; tbnz w1,#0,eligible
#   bl failure_builder + spills.
# Loading 1 instead makes tbnz always select eligible.
# Единый строгий гейт покрывает оба известных хвоста:
#   - классика: x0/x1/x2 -> [sp,#0x90]/[sp,#0x60]/[sp,#0x80]
#   - macOS-билд: x0/x1/x2/x3 -> [sp,#0x98]/[sp,#0x60]/[sp,#0x88]/[sp,#0x58]
CLI_GATE_ARM64 = Gate(
    rb"...\xb5...\xb4\x01\x20\x40\x39[\x01\x21\x41\x61\x81\xa1\xc1\xe1].[\x00-\x07]\x37"
    rb"...[\x94-\x97](?:\xe0\x4b\x00\xf9\xe1\x33\x00\xf9\xe2\x43\x00\xf9"
    rb"|\xe0\x4f\x00\xf9\xe1\x33\x00\xf9\xe2\x47\x00\xf9\xe3\x2f\x00\xf9)",
    rb"...\xb5...\xb4\x21\x00\x80\x52[\x01\x21\x41\x61\x81\xa1\xc1\xe1].[\x00-\x07]\x37"
    rb"...[\x94-\x97](?:\xe0\x4b\x00\xf9\xe1\x33\x00\xf9\xe2\x43\x00\xf9"
    rb"|\xe0\x4f\x00\xf9\xe1\x33\x00\xf9\xe2\x47\x00\xf9\xe3\x2f\x00\xf9)",
    b"\x21\x00\x80\x52",
    offset=8,
    desc="eligibility screen off (arm64)",
    arch="arm64",
)
# arm64 (CLI 1.2.7+): проверка перекомпилирована — внешний cbnz исчез,
# флаг читается в w4, а за tbnz идёт ldp вместо bl+spills:
#   cbz x0,eligible ; ldrb w4,[x0,#8] ; tbnz w4,#0,eligible
#   ldp x4,x5,[x0,#0x48] ...
# mov w4,#1 заставляет существующий tbnz всегда выбирать ветку eligible.
# Отдельный гейт: фикс зависит от регистра (w4, не w1), в один паттерн
# со старым не объединяется. Сигнатура строгая: ровно одно вхождение
# в linux/mac/windows arm64-билдрах 1.2.7 (проверено тестом test_cli_releases).
CLI_GATE_ARM64_W4 = Gate(
    rb"[\x00\x20\x40\x60\x80\xa0\xc0\xe0]..\xb4\x04\x20\x40\x39"
    rb"[\x04\x24\x44\x64\x84\xa4\xc4\xe4].[\x00-\x07]\x37\x04\x94\x44\xa9",
    rb"[\x00\x20\x40\x60\x80\xa0\xc0\xe0]..\xb4\x24\x00\x80\x52"
    rb"[\x04\x24\x44\x64\x84\xa4\xc4\xe4].[\x00-\x07]\x37\x04\x94\x44\xa9",
    b"\x24\x00\x80\x52",
    offset=4,
    desc="eligibility screen off (arm64, w4)",
    arch="arm64",
)
# arm64 (CLI 1.2.7+, инлайн-проверка в функции экрана) — главный гейт экрана,
# без него экран "Eligibility check failed:" выживает даже с пропатченным w4:
#   cbnz x1,? ; cbz x0,eligible ; ldrb w2,[x0,#8] ; tbnz w2,#0,eligible
#   bl check_helper ...
# mov w2,#1 заставляет tbnz сразу уходить в eligible, не вызывая хелпер.
# Сигнатура строгая: ровно одно вхождение в linux/mac/windows arm64 1.2.7.
CLI_GATE_ARM64_W2 = Gate(
    rb"[\x01\x21\x41\x61\x81\xa1\xc1\xe1]..\xb5[\x00\x20\x40\x60\x80\xa0\xc0\xe0]..\xb4"
    rb"\x02\x20\x40\x39[\x02\x22\x42\x62\x82\xa2\xc2\xe2].[\x00-\x07]\x37...[\x94-\x97]",
    rb"[\x01\x21\x41\x61\x81\xa1\xc1\xe1]..\xb5[\x00\x20\x40\x60\x80\xa0\xc0\xe0]..\xb4"
    rb"\x22\x00\x80\x52[\x02\x22\x42\x62\x82\xa2\xc2\xe2].[\x00-\x07]\x37...[\x94-\x97]",
    b"\x22\x00\x80\x52",
    offset=8,
    desc="eligibility screen off (arm64, w2)",
    arch="arm64",
)

CLI_GATE = MultiGate(
    CLI_GATE_X64,
    CLI_GATE_X64_RCX,
    CLI_GATE_ARM64,
    CLI_GATE_ARM64_W2,
    CLI_GATE_ARM64_W4,
    desc="eligibility screen off",
)

# x64 (1.4.5+ / 1.5.9+): CLI printmode.run -> waitForEligibility check.
# Replacing `test rax, rax` (48 85 c0) with `xor rax, rax` (48 31 c0) makes
# `je resume` always take the eligible path regardless of jump displacement.
CLI_PRINTMODE_GATE_X64 = Gate(
    rb"\x48\x8b\x84\x24....\x48\x8b\x9c\x24....\x48\x8b\x8c\x24...."
    rb"\xe8....\x48\x85\xc0\x0f\x84...."
    rb"\x48\x89\x9c\x24....\x48\x89\x84\x24....\xb8\x10\x00\x00\x00\x48\x8d\x1d",
    rb"\x48\x8b\x84\x24....\x48\x8b\x9c\x24....\x48\x8b\x8c\x24...."
    rb"\xe8....\x48\x31\xc0\x0f\x84...."
    rb"\x48\x89\x9c\x24....\x48\x89\x84\x24....\xb8\x10\x00\x00\x00\x48\x8d\x1d",
    b"\x48\x31\xc0",
    offset=29,
    desc="printmode eligibility check off (x64)",
    arch="x64",
)
# x64 (1.5.32+): Go alignment nop (0x90) before `call waitForEligibility`.
CLI_PRINTMODE_GATE_X64_NOP = Gate(
    rb"\x48\x8b\x84\x24....\x48\x8b\x9c\x24....\x48\x8b\x8c\x24...."
    rb"\x90\xe8....\x48\x85\xc0\x0f\x84...."
    rb"\x48\x89\x9c\x24....\x48\x89\x84\x24....\xb8\x10\x00\x00\x00\x48\x8d\x1d",
    rb"\x48\x8b\x84\x24....\x48\x8b\x9c\x24....\x48\x8b\x8c\x24...."
    rb"\x90\xe8....\x48\x31\xc0\x0f\x84...."
    rb"\x48\x89\x9c\x24....\x48\x89\x84\x24....\xb8\x10\x00\x00\x00\x48\x8d\x1d",
    b"\x48\x31\xc0",
    offset=30,
    desc="printmode eligibility check off (x64, nop)",
    arch="x64",
)

# x64 (1.4.5+ / 1.5.9+): store.(*Manager).SendUserMessage -> waitForEligibility check.
# Replacing `test rax, rax` (48 85 c0) with `xor rax, rax` (48 31 c0) prevents
# `jne` from taking the eligibility error return.
CLI_SENDMSG_GATE_X64 = Gate(
    rb"\x48\xc7\x40\x08\x16\x00\x00\x00\x48\x8d\x15...."
    rb"\x48\x89\x10\x48\x89\xc3\x48\x8d\x05....\xc9\xc3\xe8....\x48\x85\xc0\x75.",
    rb"\x48\xc7\x40\x08\x16\x00\x00\x00\x48\x8d\x15...."
    rb"\x48\x89\x10\x48\x89\xc3\x48\x8d\x05....\xc9\xc3\xe8....\x48\x31\xc0\x75.",
    b"\x48\x31\xc0",
    offset=35,
    desc="send message eligibility check off (x64)",
    arch="x64",
)

# x64 (1.5.9+): ServerBackend background eligibility check (rcx instead of rax).
# Repeating `test rcx, rcx; nop` keeps ZF=0 so `jne` always takes the eligible
# branch before `IneligibilityFromResult` is called or EligibilityError is stored.
CLI_BACKEND_ELIGIBILITY_GATE_X64 = Gate(
    rb"\x48\x85\xc9\x0f\x84....\x80\x79\x08\x00\x0f\x85....\x48\x89\xc8\x90?\xe8",
    rb"\x48\x85\xc9\x0f\x84....\x48\x85\xc9\x90\x0f\x85....\x48\x89\xc8\x90?\xe8",
    b"\x48\x85\xc9\x90",
    offset=9,
    desc="backend eligibility check off (x64)",
    arch="x64",
)

ALL_GATES = [
    (CLI_GATE, "eligibility screen off"),
    (
        OptionalGate(
            MultiGate(
                CLI_PRINTMODE_GATE_X64,
                CLI_PRINTMODE_GATE_X64_NOP,
                desc="printmode eligibility check off",
            )
        ),
        "printmode eligibility check off",
    ),
    (OptionalGate(CLI_SENDMSG_GATE_X64), "send message eligibility check off"),
    (OptionalGate(CLI_BACKEND_ELIGIBILITY_GATE_X64), "backend eligibility check off"),
]


@contextlib.contextmanager
def _scan_data(f):
    # Reading a modified signed Mach-O through mmap can cause an uncatchable
    # CODESIGNING SIGKILL on macOS, including during post-write verification.
    if sys.platform == "darwin":
        f.seek(0)
        yield f.read()
        return
    if os.fstat(f.fileno()).st_size == 0:
        yield b""
        return
    mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    try:
        yield mm
    finally:
        mm.close()


@contextlib.contextmanager
def _mapped(path):
    """Read-only bytes-view для сканирования сигнатур.

    На macOS не маппит страницы подписанного файла (SIGKILL-риск),
    а читает через _scan_data; на остальных ОС — zero-copy mmap."""
    with open(path, "rb") as f:
        with _scan_data(f) as data:
            yield data


def is_locked(path):
    """
    True, если файл занят (приложение запущено).

    На POSIX замена файла через os.replace возможна даже при работающем процессе,
    поэтому блокирующим считаем только Windows.

    Примечание: на POSIX это не гарантирует, что файл не используется.
    Если нужна проверка на занятость, требуется более сложная логика
    (например, проверка процессов или файловые блокировки).
    """
    if os.name != "nt":
        return False

    try:
        with open(path, "r+b"):
            return False
    except OSError:
        return True


def get_status(path, *, strict=False):
    """Состояние всех гейтов. strict сохраняет причину ошибки чтения для диагностики."""
    if not path:
        return ("missing", None)
    try:
        from patcher.agy import aicode
        if Path(path).with_name(aicode.MANIFEST_NAME).is_file():
            try:
                state = aicode.status(Path(path))["state"]
                return ("patched" if state == "installed" else "unknown", None)
            except (ValueError, KeyError):
                return ("unknown", None)
        with _mapped(path) as d:
            states = []
            for gate, _ in ALL_GATES:
                try:
                    for state, _offsets, _g in gate.resolve_all(d):
                        states.append(state)
                except LookupError:
                    return ("unknown", None)
            return (combine_states(states), None)
    except FileNotFoundError:
        return ("missing", None)
    except OSError:
        if strict:
            raise
        return ("error", None)


def is_already_patched(path):
    """Совместимый с IDE/asar интерфейс: True только если патч уже применён."""
    return get_status(path)[0] == "patched"


def _make_backup(path):
    """Снимок чистого файла как <path>.agybak.
    Вызывается только когда файл unpatched — живые байты это pristine-оригинал.
    Бэкап, не совпадающий с файлом, устарел (приложение автообновилось) —
    обновляем его, а не храним."""
    bak = path + BAK_EXT
    if os.path.exists(bak):
        if filecmp.cmp(path, bak, shallow=False):
            return  # бэкап уже соответствует этому билду
        info(f"Backup is stale (app updated) — refreshing {os.path.basename(path)}{BAK_EXT}")
    else:
        info(f"Creating backup -> {os.path.basename(path)}{BAK_EXT}")
    if sys.platform == "darwin":
        ensure_macos_writable(path)
    try:
        shutil.copy2(path, bak)
    except (PermissionError, OSError) as e:
        need_retry = (
            sys.platform == "darwin"
            and isinstance(e, OSError)
            and e.errno in (errno.EPERM, errno.EACCES)
        )
        if need_retry:
            warn("Backup blocked by macOS flags, retrying after removing flags...")
            ensure_macos_writable(path)
            shutil.copy2(path, bak)
        else:
            raise
    fix_posix_permissions(bak)
    ok(f"Backup: {os.path.basename(bak)} ({format_bytes(file_size(bak))})")


def _copy_to_user_bin(path):
    from patcher.utils.file import get_posix_invoking_user_home
    user_home = get_posix_invoking_user_home()
    dest_dir = os.path.join(user_home, ".local", "bin") if user_home else os.path.expanduser("~/.local/bin")
    dest_path = os.path.join(dest_dir, "agy")
    if os.path.abspath(path) == os.path.abspath(dest_path):
        return
    info(f"Storing file in user system folder -> {dest_path}")
    try:
        os.makedirs(dest_dir, exist_ok=True)
        if os.path.exists(dest_path):
            try:
                os.remove(dest_path)
            except Exception:
                pass
        shutil.copy2(path, dest_path)
        os.chmod(dest_path, 0o755)
        ok(f"File successfully copied to: {dest_path}")
    except Exception as e:
        warn(f"Could not copy file to {dest_path}: {e}")


def do_patch_agy(path):
    from patcher.cli import confirmed
    from patcher.utils.captcha import confirm_with_captcha

    from patcher.agy import aicode
    if path and Path(path).with_name(aicode.MANIFEST_NAME).is_file():
        if get_status(path)[0] == "patched":
            hint("AICode compatibility patch is installed; legacy eligibility gates are not needed.")
        else:
            err("AICode compatibility files differ; review or restore them before patching.")
        return

    if not path or not os.path.isfile(path):
        from patcher.cli import offer_download_and_block
        offer_download_and_block("Antigravity CLI")
        return

    hash_before = file_hash(path)
    info(f"Target: {color(path, COLOR_CYAN)}")
    hint(f"Size: {color(format_bytes(file_size(path)), COLOR_CYAN)}")
    print()

    write_success = False
    patches = []  # [(offset, gate), ...] — гейты, требующие записи
    for attempt in range(2):
        if is_locked(path):
            if attempt == 0:
                warn("Binary is locked (Antigravity CLI is running).")
                if confirmed("Would you like to automatically close running agy processes and retry?"):
                    terminate_processes(["agy"])
                    import time
                    time.sleep(1.5)
                    continue
            err("File is locked — close Antigravity CLI first.")
            return

        # Сканируем в mmap, закрываем ДО записи (zero-copy scan)
        patches = []
        seen_offsets = set()
        try:
            with _mapped(path) as d:
                all_patched = True
                for gate_obj, gate_label in ALL_GATES:
                    try:
                        matches = gate_obj.resolve_all(d)
                    except LookupError as e:
                        err(f"{gate_label}: {e}")
                        handle_patch_failure()
                        return
                    for kind, offsets, g in matches:
                        if kind == "partial":
                            err("Partially patched binary: restore a backup for this build before patching.")
                            return False
                        if kind == "unpatched":
                            all_patched = False
                            for off in offsets:
                                if off not in seen_offsets:
                                    seen_offsets.add(off)
                                    patches.append((off, g))
                if all_patched:
                    hint("agy already patched (all gates).")
                    if not confirm_with_captcha("Apply patch anyway?"):
                        return
                    # re-patch: перезаписываем все гейты
                    patches = []
                    seen_offsets = set()
                    for gate_obj, _ in ALL_GATES:
                        for _kind, offsets, g in gate_obj.resolve_all(d):
                            for off in offsets:
                                if off not in seen_offsets:
                                    seen_offsets.add(off)
                                    patches.append((off, g))
        except OSError as e:
            err(f"Read error: {e}")
            return

        if not patches:
            return

        try:
            _make_backup(path)
        except (PermissionError, OSError) as e:
            err(f"Backup error: {e}")
            if sys.platform == "darwin":
                hint("macOS blocked writing (Errno 1 Operation not permitted).")
                hint("Close Antigravity, then re-run the patcher with sudo:")
                hint("  sudo python main.py   (or sudo ./Open_AG_Patcher)")
            else:
                hint("No write access — re-run as admin/root and close agy first.")
            handle_patch_failure()
            return

        try:
            if os.name == "nt":
                # Windows: прямая запись с проверкой блокировки
                with open(path, "r+b") as f:
                    bdata = bytearray(f.read())
                    bdata = apply_patches_to_data(bdata, patches)
                    f.seek(0)
                    f.write(bdata)
                    f.flush()
                    os.fsync(f.fileno())
            else:
                # POSIX: атомарная замена через временный файл
                with open(path, "rb") as f:
                    bdata = bytearray(f.read())

                bdata = apply_patches_to_data(bdata, patches)

                # Атомарная замена с безопасным временным файлом
                if sys.platform == "darwin":
                    ensure_macos_writable(path)
                atomic_replace_posix(path, bytes(bdata))

            write_success = True
            break
        except PermissionError as e:
            if attempt == 0:
                if sys.platform == "darwin":
                    warn(f"Write blocked by macOS (flags/owner): {e}")
                    ensure_macos_writable(path)
                    import time
                    time.sleep(0.5)
                    continue
                warn(f"Permission denied (file locked): {e}")
                if confirmed("Would you like to automatically close running agy processes and retry?"):
                    terminate_processes(["agy"])
                    import time
                    time.sleep(1.5)
                    continue
            err(f"Write error (Permission denied): {e}")
            if sys.platform == "darwin":
                hint("Close Antigravity and re-run with sudo: sudo python main.py")
            handle_patch_failure()
            return
        except OSError as e:
            if e.errno in (errno.EPERM, errno.EACCES) and attempt == 0 and sys.platform == "darwin":
                warn(f"Write blocked by macOS (flags/owner): {e}")
                ensure_macos_writable(path)
                import time
                time.sleep(0.5)
                continue
            err(f"Write error: {e}")
            handle_patch_failure()
            return
        except Exception as e:
            err(f"Write error: {e}")
            handle_patch_failure()
            return

    if not write_success:
        handle_patch_failure()
        return

    hash_after = file_hash(path)
    from patcher.agy import official
    policy = official.inspect(path)
    if policy is not None and policy.get("profile") in ("manager", "hub", "cli"):
        official.record(path, policy["profile"])
    resign_macos_bundle(path)
    resign_macos_binary(path)
    if os.name == "posix":
        _copy_to_user_bin(path)
    print()
    step("Patch agy binary", True, f"{len(patches)} gate(s)")
    print()
    panel_rows = [
        ("Target", os.path.basename(path)),
    ]
    for off, g in patches:
        panel_rows.append(("Gate", f"{g.desc} @ 0x{off:x}"))
    if hash_before and hash_after:
        panel_rows.append(("Before", f"{hash_before[:8]}...{hash_before[56:]}"))
        panel_rows.append(("After", f"{hash_after[:8]}...{hash_after[56:]}"))
    print_panel("PATCH COMPLETE", panel_rows)
    hint("Restart Antigravity CLI for the change to take effect.")


def do_restore_agy(path):
    from patcher.cli import confirmed

    from patcher.agy import aicode
    if path and Path(path).with_name(aicode.MANIFEST_NAME).is_file():
        if confirmed("Restore the executable saved before AICode compatibility installation?"):
            try:
                aicode.restore(Path(path))
                ok("Previous agy executable restored.")
            except (ValueError, OSError, KeyError) as exc:
                err(f"Compatibility restore failed: {exc}")
        return

    if not os.path.isfile(path):
        err(f"Target is not a file: {path}")
        return

    bak = path + BAK_EXT
    if not os.path.exists(bak):
        warn(f"No backup for {os.path.basename(path)} (nothing to restore).")
        return

    status, _ = get_status(path)
    if status != "patched":
        warn("agy is not patched — skipping restore (backup may be a different build).")
        if not confirmed("Restore from backup anyway?"):
            hint("Restore cancelled.")
            return

    if is_locked(path):
        err("Binary is locked — close Antigravity CLI first.")
        return

    if not confirmed("Restore agy from backup?"):
        hint("Restore cancelled.")
        return

    hash_before = file_hash(path)
    try:
        if os.name == "nt":
            shutil.copy2(bak, path)
        else:
            # Читаем бэкап в память
            with open(bak, "rb") as f:
                bak_data = f.read()

            # Атомарная замена с метаданными из бэкапа
            atomic_replace_posix(path, bak_data, meta_source=bak)

        fix_posix_permissions(path)
    except Exception as e:
        err(f"Restore error: {e}")
        return

    hash_after = file_hash(path)
    from patcher.agy import official
    policy = official.inspect(path)
    if policy is not None and policy.get("profile") in ("manager", "hub", "cli"):
        official.record(path, policy["profile"])
    resign_macos_bundle(path)
    resign_macos_binary(path)
    if os.name == "posix":
        _copy_to_user_bin(path)
    print()
    panel_rows = [("Target", os.path.basename(path))]
    if hash_before and hash_after and hash_before != hash_after:
        panel_rows.append(("Before", f"{hash_before[:8]}...{hash_before[56:]}"))
        panel_rows.append(("After", f"{hash_after[:8]}...{hash_after[56:]}"))
    print_panel("RESTORE COMPLETE", panel_rows)
