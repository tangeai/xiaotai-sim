"""Embedded Qt Quick Lua device host integrated with DeviceScreen."""

from collections import deque
import hashlib
import os
from pathlib import Path
import threading
import time

from PySide6.QtCore import QObject, QPointF, QRectF, QSettings, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtQuick import QQuickImageProvider

import lua_runtime as lr


def _read_save(settings: QSettings, key: str) -> list[int]:
    words = settings.value(key, [0, 0, 0, 0])
    if isinstance(words, list) and len(words) == 4:
        try:
            words = [int(word) for word in words]
        except (TypeError, ValueError):
            pass
        else:
            if all(-0x80000000 <= word <= 0x7fffffff for word in words):
                return words
    return [0, 0, 0, 0]


def render_rgb565_image(raw_bytes: bytes) -> QImage:
    """Wrap a 304x192 native-endian RGB565 framebuffer into an owned QImage."""
    if len(raw_bytes) != lr.WIDTH * lr.HEIGHT * 2:
        return render_frame_image(None)
    return QImage(raw_bytes, lr.WIDTH, lr.HEIGHT, lr.WIDTH * 2, QImage.Format.Format_RGB16).copy()


def render_frame_image(frame) -> QImage:
    """Render a Lua frame's rects and texts into a 304x192 QImage."""
    image = QImage(lr.WIDTH, lr.HEIGHT, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.black)
    if frame is None:
        return image
    painter = QPainter(image)
    painter.setClipRect(QRectF(0, 0, lr.WIDTH, lr.HEIGHT))
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    for rect in frame.rects[:frame.rect_count]:
        painter.setBrush(QColor.fromRgb(rect.rgb))
        bounds = QRectF(rect.x, rect.y, rect.w, rect.h)
        if rect.rounded:
            radius = min(rect.w, rect.h) / 2
            painter.drawRoundedRect(bounds, radius, radius)
        else:
            painter.drawRect(bounds)
    for entry in frame.texts[:frame.text_count]:
        painter.setPen(QColor.fromRgb(entry.rgb))
        painter.drawText(
            QPointF(entry.x, entry.y + painter.fontMetrics().ascent()),
            entry.value.decode("utf-8", errors="replace"),
        )
    painter.end()
    return image


class LuaFrameProvider(QQuickImageProvider):
    """Serve the latest rendered Lua frame to QML via image://lua/..."""

    def __init__(self):
        super().__init__(QQuickImageProvider.ImageType.Image)
        self._lock = threading.Lock()
        self._image = render_frame_image(None)

    def set_image(self, image: QImage) -> None:
        with self._lock:
            self._image = image

    def clear(self) -> None:
        self.set_image(render_frame_image(None))

    def requestImage(self, _id, size, _requested_size):
        with self._lock:
            frame = self._image.copy()
        if size is not None:
            size.setWidth(frame.width())
            size.setHeight(frame.height())
        return frame


class LuaScreenHost(QObject):
    """Lifecycle, input, save, and device-capability host for Lua apps inside DeviceScreen."""

    _hostReady = Signal(int, object, object, str)

    def __init__(self, *, frame_provider: LuaFrameProvider, on_state, on_log,
                 on_execute_action, on_send_wire, on_refresh_contacts,
                 settings: QSettings | None = None, cache_dir: Path | None = None,
                 scene_seed: int = 1, parent=None):
        super().__init__(parent)
        self._provider = frame_provider
        self._on_state = on_state
        self._on_log = on_log
        self._on_execute_action = on_execute_action
        self._on_send_wire = on_send_wire
        self._on_refresh_contacts = on_refresh_contacts
        self._settings = settings or QSettings("XiaoTai", "LuaPreview")
        self._cache_dir = cache_dir
        self._scene_seed = scene_seed & 0x7fffffff

        self._host: lr.LuaHost | None = None
        self._host_root: Path | None = None
        self._app: lr.LuaApp | None = None
        self._app_path: Path | None = None
        self._save_key: str = ""
        self._saved_snapshot: list[int] = [0, 0, 0, 0]
        self._last_save_sync_ns: int = 0
        self._started_ns: int = 0
        self._generation: int = 0
        self._frame_seq: int = 0
        self._loading: bool = False
        self._disposed: bool = False

        # Input & platform state
        self._events: deque[tuple[int, int, int]] = deque()
        self._pressed: bool = False
        self._pending_key: int = 0
        self._device_state: dict = {
            "online": False, "owner": "", "pending": "", "ringing": "",
            "call_role": "", "call_connected": False, "ai_state": 0,
            "muted": False, "has_video": False, "contacts": [],
        }

        # Monotonic handles & edge-detection matching firmware aqua_script_session
        self._phase: int = lr.PHASE_HOME
        self._invite_handle: int = 0
        self._session_handle: int = 0
        self._next_handle: int = 0
        self._prev_phase: int = -1
        self._prev_invite: int = -1
        self._prev_session: int = -1
        self._prev_ai_state: int = -1
        self._prev_contacts: tuple[str, ...] = ()
        self._first_frame: bool = True

        # Trusted consent & receipts
        self._pending_consent: tuple[int, int, str] | None = None  # (action, handle, target)
        self._last_receipt: int = 0
        self._last_receipt_status: int = 0

        # Active device-call XAM1 wire channel
        self._wire_value: int = -1
        self._wire_received_ns: int = 0
        self._next_send_ns: int = 0

        self._timer = QTimer(self, interval=33, timerType=Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        self._hostReady.connect(self._finish_open)

    @property
    def active(self) -> bool:
        return self._app is not None or self._loading

    def _cache_path(self) -> Path:
        if self._cache_dir is not None:
            return self._cache_dir
        base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)
        return Path(base) / "XiaoTaiLua"

    def _alloc_handle(self) -> int:
        self._next_handle = (self._next_handle + 1) & 0x7fffffff
        if not self._next_handle:
            self._next_handle = 1
        return self._next_handle

    def update_device_state(self, *, online: bool, owner: str, pending: str, ringing: str,
                            call_role: str, call_connected: bool, ai_state: int,
                            muted: bool, has_video: bool, contacts: list[dict]) -> None:
        self._device_state = {
            "online": bool(online),
            "owner": owner or "",
            "pending": pending or "",
            "ringing": ringing or "",
            "call_role": call_role or "",
            "call_connected": bool(call_connected),
            "ai_state": int(ai_state),
            "muted": bool(muted),
            "has_video": bool(has_video),
            "contacts": list(contacts or ()),
        }
        self._recompute_session_handles()

    def _recompute_session_handles(self) -> None:
        st = self._device_state
        if not st["online"]:
            phase = lr.PHASE_HOME
        elif st["ringing"] == "incoming" or st["pending"] in ("call", "voip"):
            phase = lr.PHASE_PENDING
        elif st["ringing"] == "outgoing":
            phase = lr.PHASE_REQUESTING
        elif st["owner"] in ("call", "voip"):
            if st["owner"] == "voip" or st["call_connected"]:
                phase = lr.PHASE_ACTIVE
            else:
                phase = lr.PHASE_CONNECTING
        else:
            phase = lr.PHASE_HOME

        if phase == lr.PHASE_PENDING:
            if self._phase != lr.PHASE_PENDING or self._invite_handle == 0:
                self._invite_handle = self._alloc_handle()
        else:
            self._invite_handle = 0

        if phase in (lr.PHASE_REQUESTING, lr.PHASE_CONNECTING, lr.PHASE_ACTIVE):
            if self._session_handle == 0:
                self._session_handle = self._alloc_handle()
        else:
            self._session_handle = 0
            self._wire_value = -1
            self._wire_received_ns = 0

        if phase not in (lr.PHASE_HOME, lr.PHASE_ACTIVE) and self._pressed:
            self._pressed = False
            self._events.clear()
            self._events.append((lr.SCRIPT_TOUCH_CANCEL, -1, -1))

        self._phase = phase

    def receive_wire(self, app_id: str, value: int) -> None:
        if self._app is None:
            return
        expected = self._app.app_id or "aquarm"
        if app_id and expected and app_id != expected:
            return
        self._wire_value = int(value)
        self._wire_received_ns = time.monotonic_ns()

    def open_aquarium(self, *, xiaotai_root: Path | None = None) -> None:
        """Open the built-in pixel-art Scene2D aquarium."""
        if self._disposed:
            return
        self._close_active(clear_error=True)
        self._generation += 1
        generation = self._generation
        self._loading = True
        self._on_state(
            luaRunning=True, luaLoading=True, luaAppName="鱼缸",
            luaError="", luaFrame="",
        )

        cache = self._cache_path()
        bundled_host = lr.bundled_host_library()
        resolved_root = Path(xiaotai_root).resolve() if xiaotai_root is not None else None

        def worker():
            try:
                if self._host is not None and (bundled_host is not None or self._host_root == resolved_root):
                    host = self._host
                else:
                    host = lr.load_host(cache, xiaotai_root=resolved_root)
                business, spk1 = lr.resolve_aquarium_assets(cache, xiaotai_root=resolved_root)
                self._hostReady.emit(generation, host, ("scene2d", business, spk1, resolved_root, "aquarm"), "")
            except (OSError, lr.ScriptError) as exc:
                self._hostReady.emit(generation, None, None, str(exc))

        if self._host is not None and lr.bundled_aquarium_assets() is not None:
            business, spk1 = lr.bundled_aquarium_assets()
            self._finish_open(generation, self._host, ("scene2d", business, spk1, resolved_root, "aquarm"), "")
            return

        threading.Thread(target=worker, daemon=True, name="lua-aquarium-loader").start()

    def open_app(self, path: Path, *, xiaotai_root: Path | None = None,
                 render_path: Path | None = None) -> None:
        if self._disposed:
            return
        path = Path(path)
        if not path.is_file():
            self._fail_open(f"找不到 Lua 应用：{path}")
            return

        self._close_active(clear_error=True)
        self._generation += 1
        generation = self._generation
        self._loading = True
        self._on_state(
            luaRunning=True, luaLoading=True, luaAppName=path.name,
            luaError="", luaFrame="",
        )

        # Reuse already loaded host when root matches (or when bundled).
        bundled = lr.bundled_host_library()
        resolved_root = Path(xiaotai_root).resolve() if xiaotai_root is not None else None
        if self._host is not None and (bundled is not None or self._host_root == resolved_root):
            self._finish_open(generation, self._host, ("standard", path, render_path, resolved_root, ""), "")
            return

        cache = self._cache_path()

        def worker():
            try:
                host = lr.load_host(cache, xiaotai_root=resolved_root)
                self._hostReady.emit(generation, host, ("standard", path, render_path, resolved_root, ""), "")
            except (OSError, lr.ScriptError) as exc:
                self._hostReady.emit(generation, None, None, str(exc))

        threading.Thread(target=worker, daemon=True, name="lua-host-loader").start()

    def _finish_open(self, generation: int, host, payload, error: str) -> None:
        if self._disposed or generation != self._generation:
            return
        self._loading = False
        if error or host is None or payload is None:
            self._fail_open(error or "无法加载 Lua 宿主")
            return
        mode, path, extra, resolved_root, save_id = payload
        self._host = host
        self._host_root = resolved_root
        try:
            if mode == "scene2d":
                app = host.open_scene2d(path, extra, scene_seed=self._scene_seed)
            else:
                app = host.open(path, render_path=extra)
        except (OSError, lr.ScriptError) as exc:
            self._fail_open(f"{path.name}：{exc}")
            return

        self._app = app
        self._app_path = path.resolve()
        identity = save_id or app.app_id or hashlib.sha256(os.fsencode(self._app_path)).hexdigest()
        self._save_key = f"scripts/{identity}/0"
        initial_saved = _read_save(self._settings, self._save_key)
        app.saved[:] = initial_saved
        self._saved_snapshot = list(initial_saved)
        self._started_ns = time.monotonic_ns()
        self._last_save_sync_ns = self._started_ns
        self._events.clear()
        self._pressed = False
        self._pending_key = 0
        self._pending_consent = None
        self._last_receipt = 0
        self._last_receipt_status = 0
        self._wire_value = -1
        self._wire_received_ns = 0
        self._next_send_ns = 0
        self._first_frame = True
        self._prev_phase = -1
        self._prev_invite = -1
        self._prev_session = -1
        self._prev_ai_state = -1
        self._prev_contacts = ()
        self._recompute_session_handles()
        if self._device_state["online"]:
            self._on_refresh_contacts()

        try:
            self._step_once(0)
        except lr.ScriptError as exc:
            self._close_active(clear_error=False)
            self._fail_open(f"{path.name}：{exc}")
            return

        self._timer.start()
        self._on_state(luaRunning=True, luaLoading=False, luaError="")

    def _fail_open(self, message: str) -> None:
        self._loading = False
        self._provider.clear()
        self._on_log(message)
        self._on_state(luaRunning=False, luaLoading=False, luaError=message, luaFrame="")

    def close_app(self) -> None:
        self._close_active(clear_error=True)

    def _close_active(self, *, clear_error: bool) -> None:
        self._timer.stop()
        self._loading = False
        self._events.clear()
        self._pressed = False
        self._pending_key = 0
        self._pending_consent = None
        self._wire_value = -1
        self._wire_received_ns = 0
        if self._app is not None:
            try:
                elapsed = (time.monotonic_ns() - self._started_ns) // 1_000_000
                self._app.step(elapsed, lifecycle=lr.SCRIPT_EXIT,
                               capabilities=self._capabilities(),
                               authorized=self._device_state["online"])
            except lr.ScriptError:
                pass
            self._flush_save(force=True)
            self._app.close()
            self._app = None
        self._app_path = None
        self._provider.clear()
        updates = dict(luaRunning=False, luaLoading=False, luaFrame="", luaAppName="")
        if clear_error:
            updates["luaError"] = ""
        self._on_state(**updates)

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._close_active(clear_error=True)

    def pointer_event(self, gesture: int, x: int, y: int) -> None:
        if self._app is None:
            return
        if gesture == lr.SCRIPT_TOUCH_DOWN:
            self._pressed = True
        elif gesture in (lr.SCRIPT_TOUCH_UP, lr.SCRIPT_TOUCH_CANCEL):
            self._pressed = False
        if (gesture == lr.SCRIPT_TOUCH_MOVE and self._events
                and self._events[-1][0] == lr.SCRIPT_TOUCH_MOVE):
            self._events[-1] = (gesture, x, y)
        elif len(self._events) >= 32:
            self._events.clear()
            self._events.append((lr.SCRIPT_TOUCH_CANCEL, -1, -1))
            self._pressed = False
        else:
            self._events.append((gesture, x, y))

    def key_event(self, key: int) -> None:
        if self._app is not None and key in (1, 2):
            self._pending_key = key

    def request_action(self, action: int, target: str = "") -> bool:
        """Issue a trusted user consent for a host.request() action."""
        if self._app is None:
            return False
        self._recompute_session_handles()
        if action in (lr.ACTION_ACCEPT, lr.ACTION_REJECT):
            handle = self._invite_handle
        elif action in (lr.ACTION_LEAVE, lr.ACTION_MUTE, lr.ACTION_UNMUTE,
                        lr.ACTION_CANCEL, lr.ACTION_VIDEO_OFF, lr.ACTION_VIDEO_ON):
            handle = self._session_handle
        elif action in (lr.ACTION_INVITE, lr.ACTION_AI_START, lr.ACTION_AI_STOP, lr.ACTION_TONE):
            handle = self._alloc_handle()
        else:
            return False
        if not handle:
            # No matching handle for script consent; still allow direct fallback for safe actions.
            self._on_execute_action(action, target)
            return True
        self._pending_consent = (action, handle, target)
        return True

    def _capabilities(self) -> int:
        caps = (lr.SCRIPT_HOST_RTC | lr.SCRIPT_HOST_AUDIO | lr.SCRIPT_HOST_AI
                | lr.SCRIPT_HOST_EVENTS | lr.SCRIPT_HOST_KEYS)
        if self._device_state["has_video"]:
            caps |= lr.SCRIPT_HOST_VIDEO
        return caps

    def _flush_save(self, *, force: bool = False) -> None:
        if self._app is None or not self._save_key:
            return
        current = list(self._app.saved)
        if not force and current == self._saved_snapshot:
            return
        self._settings.setValue(self._save_key, current)
        if force:
            self._settings.sync()
        self._saved_snapshot = current
        self._last_save_sync_ns = time.monotonic_ns()

    def _step_once(self, elapsed_ms: int) -> None:
        assert self._app is not None
        now_ns = time.monotonic_ns()
        self._recompute_session_handles()
        st = self._device_state

        event = self._events.popleft() if self._events else (lr.SCRIPT_TOUCH_NONE, -1, -1)
        key = self._pending_key
        self._pending_key = 0

        contact_names = tuple(
            str(item.get("name") or item.get("target") or "")
            for item in st["contacts"][:lr.CONTACTS_MAX]
        )

        # Compute platform_event edge mask matching starter_aquarium_ui.inc
        platform_event = 0
        init = self._first_frame
        if init or self._invite_handle != self._prev_invite:
            platform_event |= lr.SCRIPT_EVENT_INVITE
        if init or self._session_handle != self._prev_session or self._phase != self._prev_phase:
            platform_event |= lr.SCRIPT_EVENT_SESSION
        if init or st["ai_state"] != self._prev_ai_state:
            platform_event |= lr.SCRIPT_EVENT_AI
        if init or contact_names != self._prev_contacts:
            platform_event |= lr.SCRIPT_EVENT_CONTACTS
        self._prev_invite = self._invite_handle
        self._prev_session = self._session_handle
        self._prev_phase = self._phase
        self._prev_ai_state = st["ai_state"]
        self._prev_contacts = contact_names
        self._first_frame = False

        # Active device-call wire state (TTL 1000 ms, send rate limit 200 ms)
        call_wire_online = (st["online"] and st["owner"] == "call"
                            and self._phase == lr.PHASE_ACTIVE and self._session_handle > 0)
        wire_fresh = (call_wire_online and self._wire_received_ns > 0
                      and (now_ns - self._wire_received_ns) <= 1_000_000_000)
        remote_word = self._wire_value if wire_fresh else -1
        can_send = call_wire_online and now_ns >= self._next_send_ns
        standard_role = (
            lr.STANDARD_ROLE_GUEST if call_wire_online and st["call_role"] == "guest"
            else lr.STANDARD_ROLE_HOST if call_wire_online and st["call_role"] == "host"
            else lr.STANDARD_ROLE_NONE
        )
        # Standard device calls use standard_call_role (HOST/GUEST) with guest=False;
        # guest=True is only for legacy role==0 visits that wait for a kind==1 scene word.
        guest = False

        consent_entry = self._pending_consent
        self._pending_consent = None
        intent = consent_entry[0] if consent_entry else lr.ACTION_NONE
        consent = consent_entry[1] if consent_entry else 0
        target = consent_entry[2] if consent_entry else ""

        frame = self._app.step(
            elapsed_ms,
            event,
            generation=self._session_handle if call_wire_online else 0,
            guest=guest,
            remote=remote_word,
            has_remote=wire_fresh,
            can_send=can_send,
            key=key,
            lifecycle=lr.SCRIPT_START if init else lr.SCRIPT_RESUME,
            phase=self._phase,
            invite=self._invite_handle,
            session=self._session_handle,
            mic=not st["muted"],
            authorized=st["online"],
            intent=intent,
            consent=consent,
            receipt=self._last_receipt,
            receipt_status=self._last_receipt_status,
            capabilities=self._capabilities(),
            layout_epoch=1,
            platform_event=platform_event,
            event_value=self._phase,
            ai_state=st["ai_state"],
            local_audio=0,
            peer_audio=0,
            scene_seed=self._scene_seed,
            standard_call_role=standard_role,
            contacts=contact_names,
        )

        # Dispatch host.send() over active device call XAM1 channel
        if call_wire_online and frame.send and frame.message != -1 and now_ns >= self._next_send_ns:
            app_id = self._app.app_id or "aquarm"
            self._on_send_wire(app_id, int(frame.message))
            self._next_send_ns = now_ns + 200_000_000

        # Dispatch host.request() or fall back if user clicked a device button on a non-RTC script
        if frame.request_ticket > 0 and frame.request_action > 0:
            ok = self._on_execute_action(frame.request_action, target)
            self._last_receipt = frame.request_ticket
            self._last_receipt_status = lr.SCRIPT_HOST_OK if ok else lr.SCRIPT_HOST_DENIED
        elif consent_entry is not None:
            # Script did not consume the explicit user button press (e.g., blocks.lua);
            # execute the device action directly so device controls stay responsive.
            self._on_execute_action(intent, target)

        # Low-frequency save flush every 5s when non-recomputable words changed
        if (now_ns - self._last_save_sync_ns) >= 5_000_000_000:
            self._flush_save(force=False)

        if self._app.is_scene2d:
            self._provider.set_image(render_rgb565_image(self._app.rgb565_bytes()))
        else:
            self._provider.set_image(render_frame_image(frame))
        self._frame_seq += 1
        self._on_state(luaFrame=f"image://lua/{self._generation}/{self._frame_seq}")

    def _tick(self) -> None:
        if self._app is None:
            self._timer.stop()
            return
        try:
            elapsed = (time.monotonic_ns() - self._started_ns) // 1_000_000
            self._step_once(elapsed)
        except lr.ScriptError as exc:
            name = self._app_path.name if self._app_path else "Lua"
            self._close_active(clear_error=False)
            self._fail_open(f"{name}：{exc}")
