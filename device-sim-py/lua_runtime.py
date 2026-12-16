"""Build, locate, and call the shared xiaotai Lua host."""

import ctypes as c
import hashlib
import importlib.util
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile


DESKTOP_ABI_VERSION = 3
WIDTH = 304
HEIGHT = 192
CONTACTS_MAX = 8
CONTACT_NAME_MAX = 32

# Capability & permission bits (xiaotai_script_host.h)
SCRIPT_HOST_RTC = 1
SCRIPT_HOST_AUDIO = 2
SCRIPT_HOST_VIDEO = 4
SCRIPT_HOST_AI = 8
SCRIPT_HOST_EVENTS = 16
SCRIPT_HOST_KEYS = 32
SCRIPT_HOST_PERMISSION_MASK = 63

# Host return codes
SCRIPT_HOST_OK = 0
SCRIPT_HOST_DENIED = -1
SCRIPT_HOST_STALE = -2
SCRIPT_HOST_BUSY = -3
SCRIPT_HOST_UNSUPPORTED = -4
SCRIPT_HOST_INVALID = -5
SCRIPT_HOST_DRAW_LIMIT = -6
SCRIPT_HOST_SUBMITTED = -7
SCRIPT_HOST_OUTCOME_UNKNOWN = -8

# Touch gestures
SCRIPT_TOUCH_NONE = 0
SCRIPT_TOUCH_DOWN = 1
SCRIPT_TOUCH_MOVE = 2
SCRIPT_TOUCH_UP = 3
SCRIPT_TOUCH_CANCEL = 4

# Lifecycle phases
SCRIPT_START = 0
SCRIPT_RESUME = 1
SCRIPT_PAUSE = 2
SCRIPT_EXIT = 3

# Platform event bits
SCRIPT_EVENT_CONTACTS = 1
SCRIPT_EVENT_INVITE = 2
SCRIPT_EVENT_SESSION = 4
SCRIPT_EVENT_AI = 8
SCRIPT_EVENT_LAYOUT = 16

# Session / aquarium phases (xiaotai_aquarium.h)
PHASE_HOME = 0
PHASE_REQUESTING = 1
PHASE_PENDING = 2
PHASE_CONNECTING = 3
PHASE_ACTIVE = 4

# Standard call roles (xiaotai_aquarium.h)
STANDARD_ROLE_NONE = 0
STANDARD_ROLE_HOST = 1
STANDARD_ROLE_GUEST = 2

# AI states
AI_STATE_IDLE = 0
AI_STATE_CONNECTING = 1
AI_STATE_ACTIVE = 2

# Trusted host actions (xiaotai_lua_app.h)
ACTION_NONE = 0
ACTION_ACCEPT = 1
ACTION_REJECT = 2
ACTION_MUTE = 3
ACTION_UNMUTE = 4
ACTION_LEAVE = 5
ACTION_INVITE = 6
ACTION_CANCEL = 7
ACTION_VIDEO_OFF = 8
ACTION_VIDEO_ON = 9
ACTION_TONE = 10
ACTION_AI_START = 11
ACTION_AI_STOP = 12


class ScriptError(RuntimeError):
    pass


_ContactRow = c.c_char * CONTACT_NAME_MAX
_ContactTable = _ContactRow * CONTACTS_MAX


class _Input(c.Structure):
    _fields_ = [
        ("ms", c.c_int32),
        ("x", c.c_int32),
        ("y", c.c_int32),
        ("gesture", c.c_int32),
        ("pointer", c.c_int32),
        ("key", c.c_int32),
        ("lifecycle", c.c_int32),
        ("generation", c.c_int32),
        ("guest", c.c_int32),
        ("remote", c.c_int32),
        ("has_remote", c.c_int32),
        ("can_send", c.c_int32),
        ("phase", c.c_int32),
        ("invite", c.c_int32),
        ("session", c.c_int32),
        ("mic", c.c_int32),
        ("authorized", c.c_int32),
        ("intent", c.c_int32),
        ("consent", c.c_int32),
        ("receipt", c.c_int32),
        ("receipt_status", c.c_int32),
        ("capabilities", c.c_int32),
        ("layout_epoch", c.c_int32),
        ("rotation", c.c_int32),
        ("platform_event", c.c_int32),
        ("event_value", c.c_int32),
        ("ai_state", c.c_int32),
        ("local_audio", c.c_int32),
        ("peer_audio", c.c_int32),
        ("scene_seed", c.c_int32),
        ("standard_call_role", c.c_int32),
        ("contacts_count", c.c_int32),
        ("contacts", _ContactTable),
    ]


class _Rect(c.Structure):
    _fields_ = [(name, c.c_int32) for name in ("x", "y", "w", "h", "rgb", "rounded")]


class _Text(c.Structure):
    _fields_ = [("x", c.c_int32), ("y", c.c_int32), ("rgb", c.c_int32),
                ("value", c.c_char * 33)]


_SaveWords = c.c_int32 * 4


class _Frame(c.Structure):
    _fields_ = [
        ("saved", _SaveWords),
        ("send", c.c_int32),
        ("message", c.c_int32),
        ("request_action", c.c_int32),
        ("request_handle", c.c_int32),
        ("request_ticket", c.c_int32),
        ("recomputable_save", c.c_int32),
        ("rect_count", c.c_int32),
        ("text_count", c.c_int32),
        ("rects", _Rect * 64),
        ("texts", _Text * 8),
    ]


def shared_library_extension() -> str:
    if sys.platform == "win32":
        return ".dll"
    return ".dylib" if sys.platform == "darwin" else ".so"


def bundled_lua_dir() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / "lua"


def bundled_host_library() -> Path | None:
    candidate = bundled_lua_dir() / f"lua-host{shared_library_extension()}"
    return candidate if candidate.is_file() else None


def bundled_aquarium_assets() -> tuple[Path, Path] | None:
    lua_dir = bundled_lua_dir()
    business = lua_dir / "aquarium_business.lua"
    spk1 = lua_dir / "aquarium.spk1"
    if business.is_file() and spk1.is_file():
        return business, spk1
    return None


def prepare_aquarium_assets(root: Path, output_dir: Path) -> tuple[Path, Path]:
    """Export pixel-art Scene2D aquarium business script and SPK1 sprite pack from xiaotai."""
    root = Path(root)
    output_dir = Path(output_dir)
    checkpoint_src = root / "product" / "lua_apps" / "aquarium_checkpoint.lua"
    pack_tool = root / "tools" / "firmware" / "aquarium_checkpoint_package.py"
    sprite_tool = root / "product" / "lua_apps" / "aquarium_sprite_pack.py"
    for required in (checkpoint_src, pack_tool, sprite_tool):
        if not required.is_file():
            raise ScriptError(f"找不到像素风鱼缸源码或打包工具：{required}")

    digest = hashlib.sha256()
    for required in (checkpoint_src, pack_tool, sprite_tool):
        digest.update(required.name.encode())
        digest.update(required.read_bytes())
    tag = digest.hexdigest()[:16]
    output_dir.mkdir(parents=True, exist_ok=True)
    business = output_dir / f"aquarium-business-{tag}.lua"
    spk1 = output_dir / f"aquarium-{tag}.spk1"
    utf8_env = {**os.environ, "PYTHONUTF8": "1"}
    if not business.is_file():
        with tempfile.TemporaryDirectory(dir=output_dir) as tmp:
            tmp_dir = Path(tmp)
            staged_business = tmp_dir / "business.lua"
            staged_render = tmp_dir / "render.lua"
            staged_xsa = tmp_dir / "aquarium.xsa"
            try:
                subprocess.run(
                    [sys.executable, "-X", "utf8", "-B", str(pack_tool), str(checkpoint_src),
                     str(staged_xsa), "--business", str(staged_business), "--render", str(staged_render)],
                    check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    env=utf8_env,
                )
            except subprocess.CalledProcessError as exc:
                raise ScriptError(f"导出像素风鱼缸业务脚本失败：\n{exc.stderr}") from exc
            staged_business.replace(business)
    if not spk1.is_file():
        with tempfile.TemporaryDirectory(dir=output_dir) as tmp:
            staged_spk1 = Path(tmp) / "aquarium.spk1"
            try:
                subprocess.run(
                    [sys.executable, "-X", "utf8", "-B", str(sprite_tool), "--raw", str(staged_spk1)],
                    check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    env=utf8_env,
                )
            except subprocess.CalledProcessError as exc:
                raise ScriptError(f"生成像素风鱼缸贴图包失败：\n{exc.stderr}") from exc
            staged_spk1.replace(spk1)
    return business, spk1


def resolve_aquarium_assets(cache: Path, xiaotai_root: Path | None = None) -> tuple[Path, Path]:
    bundled = bundled_aquarium_assets()
    if bundled is not None:
        return bundled
    if xiaotai_root is None:
        raise ScriptError("未找到内置像素风鱼缸资源，且未指定 xiaotai 源码目录。")
    return prepare_aquarium_assets(Path(xiaotai_root).resolve(), Path(cache))


def _compiler():
    override = os.getenv("CC")
    if override:
        if Path(override).is_file():
            return [override]
        if sys.platform == "win32":
            return [arg.strip('"') for arg in shlex.split(override, posix=False)]
        return shlex.split(override)
    if sys.platform != "win32":
        return ["cc"]

    if importlib.util.find_spec("ziglang") is not None:
        # Match the Python process architecture, including x64 Python under Windows ARM emulation.
        target = {"win-amd64": "x86_64-windows-gnu", "win-arm64": "aarch64-windows-gnu"}.get(
            sysconfig.get_platform())
        if target:
            return [sys.executable, "-m", "ziglang", "cc", "-target", target]
    gcc = shutil.which("gcc")
    if gcc:
        return [gcc]
    raise ScriptError("找不到 Windows C 编译器。请用当前 Python 运行 "
                      "python -m pip install -r requirements.txt，或通过 CC 指定编译器。")


def compile_host_library(root: Path, output: Path) -> Path:
    """Compile the shared xiaotai Lua host C library to the exact target path."""
    bridge = Path(__file__).with_name("lua_preview_native.c")
    product = root / "product"
    include = product / "include"
    vendor = product / "third_party" / "lua"
    sources = [bridge, product / "src" / "xiaotai_lua_app.c",
               product / "src" / "xiaotai_script_host.c",
               product / "src" / "xiaotai_scene2d.c", *sorted(vendor.glob("*.c"))]
    if not (vendor / "lua.h").is_file() or not sources[1].is_file():
        raise ScriptError(f"找不到 xiaotai Lua 宿主，请检查 --xiaotai-root：{root}")

    compiler = _compiler()
    flags = ["-std=c11", "-O2", "-DLUAI_MAXCCALLS=24", "-DXIAOTAI_SCRIPT_LUA_ONLY",
             "-I", str(include), "-I", str(vendor)]
    if sys.platform == "win32":
        flags += ["-shared"]
    else:
        flags += ["-dynamiclib" if sys.platform == "darwin" else "-shared",
                  "-fPIC", "-fvisibility=hidden", "-D_POSIX_C_SOURCE=200809L"]

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / output.name
        try:
            subprocess.run([*compiler, *flags, *map(str, sources), "-lm", "-o", str(staged)],
                           check=True, capture_output=True, text=True, errors="replace")
        except subprocess.CalledProcessError as exc:
            raise ScriptError(f"构建 xiaotai Lua 宿主失败：\n{exc.stderr}") from exc
        except FileNotFoundError as exc:
            raise ScriptError("找不到 C 编译器，请安装编译器或设置 CC") from exc
        try:
            staged.replace(output)
        except PermissionError:
            if not output.is_file():
                raise
    return output


def build_host(root, cache):
    root = Path(root)
    cache = Path(cache)
    bridge = Path(__file__).with_name("lua_preview_native.c")
    product = root / "product"
    include = product / "include"
    vendor = product / "third_party" / "lua"
    sources = [bridge, product / "src" / "xiaotai_lua_app.c",
               product / "src" / "xiaotai_script_host.c",
               product / "src" / "xiaotai_scene2d.c", *sorted(vendor.glob("*.c"))]
    if not (vendor / "lua.h").is_file() or not sources[1].is_file():
        raise ScriptError(f"找不到 xiaotai Lua 宿主，请检查 --xiaotai-root：{root}")

    compiler = _compiler()
    extension = shared_library_extension()
    flags = ["-std=c11", "-O2", "-DLUAI_MAXCCALLS=24", "-DXIAOTAI_SCRIPT_LUA_ONLY",
             "-I", str(include), "-I", str(vendor)]
    if sys.platform == "win32":
        flags += ["-shared"]
    else:
        flags += ["-dynamiclib" if sys.platform == "darwin" else "-shared",
                  "-fPIC", "-fvisibility=hidden", "-D_POSIX_C_SOURCE=200809L"]

    digest = hashlib.sha256(repr((compiler, flags, sys.platform, platform.machine(),
                                  c.sizeof(c.c_void_p))).encode())
    for path in [*sources, *sorted(include.glob("*.h")), *sorted(vendor.glob("*.h"))]:
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    cache.mkdir(parents=True, exist_ok=True)
    library = cache / f"lua-host-{digest.hexdigest()}{extension}"
    if not library.is_file():
        compile_host_library(root, library)
    return LuaHost(library)


def load_host(cache, xiaotai_root=None):
    """Load the bundled Lua host when present, or build from a xiaotai source checkout."""
    bundled = bundled_host_library()
    if bundled is not None:
        return LuaHost(bundled)
    if xiaotai_root is None:
        raise ScriptError("未找到内置 Lua 宿主运行时，且未指定 xiaotai 源码目录。")
    return build_host(Path(xiaotai_root).resolve(), Path(cache))


class LuaHost:
    def __init__(self, path):
        self.path = Path(path)
        self.lib = c.CDLL(str(path))
        self.lib.desktop_abi_version.argtypes = []
        self.lib.desktop_abi_version.restype = c.c_int
        abi = self.lib.desktop_abi_version()
        if abi != DESKTOP_ABI_VERSION:
            raise ScriptError(f"Lua 宿主 ABI 版本不匹配：期望 {DESKTOP_ABI_VERSION}，实际 {abi}")
        self.lib.desktop_open.argtypes = [c.c_char_p, c.c_size_t, c.c_bool, c.c_char_p,
                                          c.c_size_t, c.c_bool, c.POINTER(c.c_char), c.POINTER(c.c_int)]
        self.lib.desktop_open.restype = c.c_void_p
        self.lib.desktop_open_scene2d.argtypes = [
            c.c_char_p, c.c_size_t, c.c_bool,
            c.c_char_p, c.c_size_t, c.c_uint32,
            c.POINTER(c.c_char), c.POINTER(c.c_int),
        ]
        self.lib.desktop_open_scene2d.restype = c.c_void_p
        self.lib.desktop_close.argtypes = [c.c_void_p]
        self.lib.desktop_close.restype = None
        self.lib.desktop_error.argtypes = [c.c_int]
        self.lib.desktop_error.restype = c.c_char_p
        self.lib.desktop_step.argtypes = [c.c_void_p, c.POINTER(_Input), _SaveWords, c.POINTER(_Frame)]
        self.lib.desktop_step.restype = c.c_int
        self.lib.desktop_step_scene2d.argtypes = [
            c.c_void_p, c.POINTER(_Input), _SaveWords, c.POINTER(_Frame), c.POINTER(c.c_uint16),
        ]
        self.lib.desktop_step_scene2d.restype = c.c_int

    def open(self, path, *, render_path=None):
        def read(script_path):
            script_path = Path(script_path)
            with script_path.open("rb") as script:
                return script.read(8193), script_path.suffix.lower() == ".lua"

        data, source = read(path)
        render, render_source = read(render_path) if render_path else (None, False)
        return LuaApp(self.lib, data, source, render, render_source)

    def open_scene2d(self, business_path, spk1_path, *, scene_seed=1):
        business_path = Path(business_path)
        with business_path.open("rb") as script:
            data = script.read(8193)
        source = business_path.suffix.lower() == ".lua"
        spk1 = Path(spk1_path).read_bytes()
        return LuaApp(self.lib, data, source, None, False, spk1=spk1, scene_seed=scene_seed)


def _encode_contacts(contacts):
    table = _ContactTable()
    if not contacts:
        return 0, table
    count = min(len(contacts), CONTACTS_MAX)
    for index in range(count):
        raw = str(contacts[index]).encode("utf-8", errors="ignore")[:CONTACT_NAME_MAX - 1]
        table[index].value = raw
    return count, table


class LuaApp:
    def __init__(self, lib, data, source, render, render_source, *, spk1=None, scene_seed=1):
        self._lib = lib
        self.is_scene2d = spk1 is not None
        app_id, result = c.create_string_buffer(6), c.c_int()
        if spk1 is not None:
            self._handle = lib.desktop_open_scene2d(
                data, len(data), source, spk1, len(spk1),
                int(scene_seed) & 0xffffffff, app_id, c.byref(result),
            )
            self._rgb565 = (c.c_uint16 * (WIDTH * HEIGHT))()
        else:
            self._handle = lib.desktop_open(
                data, len(data), source, render, len(render or b""),
                render_source, app_id, c.byref(result),
            )
            self._rgb565 = None
        if not self._handle:
            raise ScriptError(f"加载脚本失败（{self._result_name(result.value)}）")
        self.app_id = app_id.value.decode("ascii", errors="replace").rstrip("\x00")
        self._frame = _Frame()
        self.saved = _SaveWords()

    def rgb565_bytes(self) -> bytes:
        return bytes(self._rgb565) if self._rgb565 is not None else b""

    def _result_name(self, result):
        return self._lib.desktop_error(result).decode("ascii")

    def step(self, elapsed, event=(0, -1, -1), *, generation=0, guest=False,
             remote=-1, has_remote=None, can_send=False,
             pointer=1, key=0, lifecycle=SCRIPT_RESUME,
             phase=PHASE_HOME, invite=0, session=0, mic=True, authorized=False,
             intent=ACTION_NONE, consent=0, receipt=0, receipt_status=0,
             capabilities=0, layout_epoch=1, rotation=0,
             platform_event=0, event_value=0,
             ai_state=AI_STATE_IDLE, local_audio=0, peer_audio=0,
             scene_seed=0, standard_call_role=STANDARD_ROLE_NONE,
             contacts=()):
        if not self._handle:
            raise ScriptError("脚本已经关闭")
        gesture, x, y = event
        contacts_count, contacts_table = _encode_contacts(contacts)
        has_remote_val = -1 if has_remote is None else (1 if has_remote else 0)
        snapshot = _Input(
            ms=min(max(int(elapsed), 0), 0x7fffffff),
            x=int(x),
            y=int(y),
            gesture=int(gesture),
            pointer=int(pointer),
            key=int(key),
            lifecycle=int(lifecycle),
            generation=int(generation) & 0x7fffffff,
            guest=1 if guest else 0,
            remote=int(remote),
            has_remote=has_remote_val,
            can_send=1 if can_send else 0,
            phase=int(phase),
            invite=int(invite) & 0x7fffffff,
            session=int(session) & 0x7fffffff,
            mic=1 if mic else 0,
            authorized=1 if authorized else 0,
            intent=int(intent),
            consent=int(consent) & 0x7fffffff,
            receipt=int(receipt) & 0x7fffffff,
            receipt_status=int(receipt_status),
            capabilities=int(capabilities),
            layout_epoch=int(layout_epoch),
            rotation=int(rotation),
            platform_event=int(platform_event),
            event_value=int(event_value),
            ai_state=int(ai_state),
            local_audio=int(local_audio),
            peer_audio=int(peer_audio),
            scene_seed=int(scene_seed) & 0x7fffffff,
            standard_call_role=int(standard_call_role),
            contacts_count=contacts_count,
            contacts=contacts_table,
        )
        if self._rgb565 is not None:
            result = self._lib.desktop_step_scene2d(
                self._handle, c.byref(snapshot), self.saved, c.byref(self._frame), self._rgb565
            )
        else:
            result = self._lib.desktop_step(
                self._handle, c.byref(snapshot), self.saved, c.byref(self._frame)
            )
        if result:
            raise ScriptError(f"执行脚本失败（{self._result_name(result)}）")
        if lifecycle not in (SCRIPT_PAUSE, SCRIPT_EXIT):
            self.saved[:] = self._frame.saved[:]
        return self._frame

    def close(self):
        if self._handle:
            self._lib.desktop_close(self._handle)
            self._handle = None
