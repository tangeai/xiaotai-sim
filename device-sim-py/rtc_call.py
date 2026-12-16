#!/usr/bin/env python3
from __future__ import annotations
"""rtc_call.py — TiRTC 设备间 P2P 通话（业务会话 + 连接状态机）

跟 rtc_voip.py 的关键区别：
  - rtc_voip.py 用 TiRtcWhipConnect（WHIP client 模式，接到微信 VoIP 中转）
  - 这里用 TiRtcConnect（真正的设备↔设备 P2P），进程级 runtime 常驻监听

角色区分（同一份代码，看谁先调 TiRtcConnect）：
  - 被叫（接听来电的一方）：拿到 call-server 签发的 token 后，
    主动 TiRtcConnect(caller_device_id, token) —— 走 connect_cb，成功后发 0x2000 接通确认
  - 主叫（发起呼叫的一方）：不调用任何 P2P 函数，由常驻 runtime 接收入站连接，
    被叫连过来时走 on_conn_accepted —— 被动收到入站连接

媒体处理（音频格式、文件推流、硬件采集/播放）委托给 rtc_call_media.py。
"""

import ctypes
import json
import sys
import threading

import tirtc_sdk as sdk
from desktop_events import emit
from sdk_callback_guard import SdkCallbackGuard
from tirtc_runtime import ServiceKind, process_tirtc_runtime
from tirtc_sdk import (
    TIRTCCALLBACKS, TIRTCFRAMEINFO,
    OnEventCB, OnConnAcceptCB, OnConnErrCB, OnDisconnCB,
    OnAudioCB, OnVideoCB, OnMsgCB, OnCmdCB, OnKeyFrameCB,
    OnSubVideoCB, OnUnsubVideoCB, OnSubAudioCB, OnUnsubAudioCB,
    ConnectCB,
    TIRTC_EVENT_SYS_STARTED, TIRTC_EVENT_SYS_STOPPED,
    TIRTC_OPT_SERVICE_ENDPOINT, TIRTC_OPT_DEVICE_SECRET_KEY,
    TIRTC_E_BUSY, TIRTC_E_INVALID_HANDLE, TIRTC_E_CONN_CLOSED,
)

import rtc_call_media as _media


# ── 面向业务状态机导出的媒体接口 ──────────────────────────────────────────
AUDIO_FORMATS          = _media.AUDIO_FORMATS
configure_media        = _media.configure
configure_hardware_audio = _media.configure_hardware_audio

AQUA_SCRIPT_COMMAND = 0x18001
AQUA_SCRIPT_WIRE_SIZE = 14


def _process_script_wire_after_callback(hconn_val: int, raw: bytes) -> None:
    if len(raw) != AQUA_SCRIPT_WIRE_SIZE or raw[:4] != b"XAM1":
        return
    with _state_lock:
        if _session_state != "IN_CALL" or _active_hconn != hconn_val:
            return
    app_id = raw[4:10].decode("ascii", errors="ignore").rstrip("\x00")
    value = int.from_bytes(raw[10:14], "little", signed=True)
    emit(lua_wire={"app_id": app_id, "value": value})


def send_script_message(app_id: str, value: int) -> bool:
    """Send a 14-byte XAM1 Lua app word over the active device call."""
    with _state_lock:
        hconn_val = _active_hconn if _session_state == "IN_CALL" else None
    if hconn_val is None:
        return False
    encoded_id = app_id.encode("ascii", errors="ignore")[:6].ljust(6, b"\x00")
    payload = b"XAM1" + encoded_id + int(value).to_bytes(4, "little", signed=True)
    buf = ctypes.create_string_buffer(payload, AQUA_SCRIPT_WIRE_SIZE)
    return sdk.TiRtcSendCommand(
        ctypes.c_void_p(hconn_val), AQUA_SCRIPT_COMMAND, buf, AQUA_SCRIPT_WIRE_SIZE
    ) == 0


# ── 日志 ──────────────────────────────────────────────────────────────────────
# 注：rtc_call_session.py 直接读取 _LOG_LEVEL，因此必须保留为模块变量
_LOG_LEVEL = 10

def set_log_level(level: str) -> None:
    global _LOG_LEVEL
    _LOG_LEVEL = {"debug": 10, "info": 20, "warn": 30, "error": 40, "off": 100}.get(level.lower(), 10)
    _media.set_log_level(level)

def _log(msg):
    if _LOG_LEVEL <= 10:
        print(f"\033[0;36m[rtc_call]\033[0m {msg}", flush=True)
def _info(msg):
    if _LOG_LEVEL <= 20:
        print(f"\033[0;32m[rtc_call]\033[0m {msg}", flush=True)
def _warn(msg):
    if _LOG_LEVEL <= 30:
        print(f"\033[1;33m[rtc_call]\033[0m {msg}", flush=True)
def _err(msg):
    if _LOG_LEVEL <= 40:
        print(f"\033[0;31m[rtc_call]\033[0m {msg}", file=sys.stderr, flush=True)


# ── 模块状态 ──────────────────────────────────────────────────────────────────
_service_active = False
_service_generation = 0
_cbs_ref: "TIRTCCALLBACKS | None" = None
_callback_guard = SdkCallbackGuard()

_state_lock    = threading.Lock()
_session_state = "IDLE"          # IDLE | CONNECTING | IN_CALL | DISCONNECTING
_active_hconn: "int | None" = None
_pending_hconn: "int | None" = None
_local_audio_subscribed = False
_local_video_subscribed = False
_pending_send_audio_subscribed = False
_pending_send_video_subscribed = False
_connect_cb_ref: "ConnectCB | None" = None  # 防止 GC
_connect_cb_refs: "list[ConnectCB]" = []    # runtime 退出前保活超时重试的回调

_expected_room_id: "str | None" = None
_session_call_type = "video"
_on_p2p_connected_cb: "Callable[[str], None] | None" = None
_on_connect_failed_cb: "Callable[[], None] | None" = None
_session_end_callback = None


# ── Process-runtime integration ──────────────────────────────────────────────

def runtime_callbacks() -> TIRTCCALLBACKS:
    global _cbs_ref
    if _cbs_ref is None:
        _cbs_ref = _build_callbacks()
    return _cbs_ref


def callback_guard() -> SdkCallbackGuard:
    return _callback_guard


def start_service() -> None:
    global _service_active, _service_generation
    if _service_active:
        return
    _service_generation += 1
    _service_active = True
    _info("设备互呼业务已就绪")


def stop_service() -> None:
    global _service_active, _service_generation
    if not _service_active:
        return
    _service_active = False
    _service_generation += 1
    hangup()
    _callback_guard.wait_for_all()
    _media.shutdown()
    _info("设备互呼业务已停止")


# ── 状态访问 ──────────────────────────────────────────────────────────────────

def get_state() -> str:
    with _state_lock:
        return _session_state

def is_active() -> bool:
    with _state_lock:
        return _session_state in ("CONNECTING", "IN_CALL")

def set_expected_room(room_id: str) -> None:
    global _expected_room_id
    with _state_lock:
        _expected_room_id = room_id

def clear_expected_room() -> None:
    global _expected_room_id
    with _state_lock:
        _expected_room_id = None

def set_call_type(call_type: str) -> None:
    """Set media policy before either side can establish the P2P connection."""
    global _session_call_type
    normalized = (call_type or "video").lower()
    if normalized not in ("audio", "video"):
        raise ValueError("call_type must be audio or video")
    with _state_lock:
        _session_call_type = normalized
    _media.prepare_session(normalized == "video")

def clear_call_type() -> None:
    global _session_call_type
    with _state_lock:
        _session_call_type = "video"
    _media.reset_session()

def register_p2p_connected_cb(cb) -> None:
    global _on_p2p_connected_cb
    _on_p2p_connected_cb = cb

def register_connect_failed_cb(cb) -> None:
    global _on_connect_failed_cb
    _on_connect_failed_cb = cb

def set_session_end_callback(callback) -> None:
    global _session_end_callback
    _session_end_callback = callback


# ── 内部辅助 ──────────────────────────────────────────────────────────────────

def _handle_disconnect(hconn_val: int):
    global _session_state, _active_hconn, _pending_hconn
    global _local_audio_subscribed, _local_video_subscribed
    global _pending_send_audio_subscribed, _pending_send_video_subscribed
    with _state_lock:
        if _active_hconn != hconn_val:
            if _pending_hconn == hconn_val:
                _pending_hconn = None
                _pending_send_audio_subscribed = False
                _pending_send_video_subscribed = False
            return
        _session_state = "DISCONNECTING"
        _active_hconn  = None
        _local_audio_subscribed = False
        _local_video_subscribed = False
    _media.stop()
    _media.set_hconn(None)
    clear_call_type()
    with _state_lock:
        if _session_state == "DISCONNECTING":
            _session_state = "IDLE"
    _info("P2P 连接已断开，回到 IDLE")
    if _session_end_callback:
        _session_end_callback()


def _schedule_disconnect_after_callback(hconn_val: int) -> None:
    """SDK 回调返回后再断开，避免在 ctypes 回调栈中重入 SDK。"""
    with _state_lock:
        generation = _service_generation

    def disconnect():
        if _hangup(expected_hconn=hconn_val, expected_generation=generation):
            if _session_end_callback:
                _session_end_callback()

    _callback_guard.defer(disconnect, name="call-remote-disconnect")


def _disconnect_stale_handle_after_callback(hconn_val: int) -> None:
    """断开超时后才成功的旧连接，但不触碰当前会话状态。"""
    def disconnect():
        sdk.TiRtcDisconnect(ctypes.c_void_p(hconn_val))

    _callback_guard.defer(
        disconnect, name="call-stale-disconnect")

def _is_audio_call() -> bool:
    with _state_lock:
        return _session_call_type == "audio"


def _subscribe_peer_media(hconn_val: int) -> bool:
    global _local_audio_subscribed, _local_video_subscribed
    hconn = ctypes.c_void_p(hconn_val)
    video_call = not _is_audio_call()
    audio_rc = sdk.TiRtcSubscribeAudio(hconn, sdk.AUDIO_STREAM_ID)
    video_rc = (
        sdk.TiRtcSubscribeVideo(hconn, sdk.VIDEO_STREAM_ID)
        if video_call else 0
    )
    if audio_rc < 0 or video_rc < 0:
        if audio_rc >= 0:
            sdk.TiRtcUnsubscribeAudio(hconn, sdk.AUDIO_STREAM_ID)
        if video_call and video_rc >= 0:
            sdk.TiRtcUnsubscribeVideo(hconn, sdk.VIDEO_STREAM_ID)
        return False
    with _state_lock:
        current = _active_hconn == hconn_val
        if current:
            _local_audio_subscribed = True
            _local_video_subscribed = video_call
    if not current:
        sdk.TiRtcUnsubscribeAudio(hconn, sdk.AUDIO_STREAM_ID)
        if video_call:
            sdk.TiRtcUnsubscribeVideo(hconn, sdk.VIDEO_STREAM_ID)
    return current


def _accept_inbound_connection_after_callback(hconn_val: int) -> None:
    global _session_state
    global _local_audio_subscribed, _local_video_subscribed
    with _state_lock:
        if not _service_active or _pending_hconn != hconn_val:
            accept = False
        else:
            accept = True
            _session_state = "CONNECTING"
            _local_audio_subscribed = False
            _local_video_subscribed = False
            _promote_pending_connection(hconn_val)
    if not accept:
        sdk.TiRtcDisconnect(ctypes.c_void_p(hconn_val))
        return
    _info(
        f"收到入站 P2P 连接 hconn={hconn_val:#x}"
        "（等待 0x2000 接通确认）"
    )


def _promote_pending_connection(handle: int) -> None:
    """Preserve early subscriptions in the same lock as connection promotion."""
    global _active_hconn, _pending_hconn
    global _pending_send_audio_subscribed, _pending_send_video_subscribed
    _active_hconn = handle
    _media.set_hconn(handle)
    if _pending_send_audio_subscribed:
        _media.subscribe_audio(sdk.AUDIO_STREAM_ID)
    if _pending_send_video_subscribed:
        _media.subscribe_video(sdk.VIDEO_STREAM_ID)
    _pending_hconn = None
    _pending_send_audio_subscribed = False
    _pending_send_video_subscribed = False


def _complete_inbound_connection_after_callback(
    hconn_val: int, room_id: str
) -> None:
    global _session_state
    with _state_lock:
        active = (
            _service_active
            and _active_hconn == hconn_val
            and _session_state == "CONNECTING"
        )
        if active:
            _session_state = "IN_CALL"
    if not active:
        return
    if not _subscribe_peer_media(hconn_val):
        _warn("订阅对端设备通话媒体失败")
        _schedule_disconnect_after_callback(hconn_val)
        return
    _media.start()
    if _on_p2p_connected_cb:
        _on_p2p_connected_cb(room_id)


def _process_command_after_callback(hconn_val: int, raw: bytes) -> None:
    try:
        body = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        body = {}
    received_room = body.get("room_id", "")
    _info(f"收到 0x2000 room_id={received_room}")
    with _state_lock:
        expected = _expected_room_id
    if expected and received_room != expected:
        _warn(
            f"0x2000 room_id 不匹配"
            f"（期望 {expected}，收到 {received_room}），断开"
        )
        _schedule_disconnect_after_callback(hconn_val)
        return
    _complete_inbound_connection_after_callback(
        hconn_val, received_room)


# ── SDK 回调构建 ──────────────────────────────────────────────────────────────

def _build_callbacks() -> TIRTCCALLBACKS:
    def on_conn_accepted(hconn):
        hval = ctypes.cast(hconn, ctypes.c_void_p).value
        global _pending_hconn
        global _pending_send_audio_subscribed, _pending_send_video_subscribed
        with _state_lock:
            accept = _service_active
            if accept:
                _pending_hconn = hval
                _pending_send_audio_subscribed = False
                _pending_send_video_subscribed = False
        try:
            queued = accept and _callback_guard.defer(
                _accept_inbound_connection_after_callback,
                hval,
                name="call-accept",
            )
        except RuntimeError:
            queued = False
        if not queued:
            with _state_lock:
                if _pending_hconn == hval:
                    _pending_hconn = None
                    _pending_send_audio_subscribed = False
                    _pending_send_video_subscribed = False
            _disconnect_stale_handle_after_callback(hval)

    def on_conn_error(hconn, error):
        hval = ctypes.cast(hconn, ctypes.c_void_p).value
        _err(f"on_conn_error hconn={hval:#x} error={sdk.TiRtcGetErrorStr(error).decode()}")
        _schedule_disconnect_after_callback(hval)

    def on_disconnected(hconn):
        hval = ctypes.cast(hconn, ctypes.c_void_p).value
        _log(f"on_disconnected hconn={hval:#x}")
        _callback_guard.defer(
            _handle_disconnect,
            hval,
            name="call-disconnected-cleanup",
        )

    # ── 媒体回调：委托给 rtc_call_media ────────────────────────────────

    def on_audio(hconn, pFi, data):
        if not data:
            return
        try:
            fi = ctypes.cast(pFi, ctypes.POINTER(TIRTCFRAMEINFO)).contents
            hval = ctypes.cast(hconn, ctypes.c_void_p).value
            with _state_lock:
                accepted = (
                    _active_hconn == hval
                    and _local_audio_subscribed
                    and fi.stream_id == sdk.AUDIO_STREAM_ID
                )
            if not accepted:
                return
            buf = ctypes.string_at(data, fi.length)
            _media.on_audio_frame(fi, buf)
        except Exception:
            pass

    def on_video(hconn, pFi, data):
        if not data:
            return
        try:
            fi = ctypes.cast(pFi, ctypes.POINTER(TIRTCFRAMEINFO)).contents
            hval = ctypes.cast(hconn, ctypes.c_void_p).value
            with _state_lock:
                accepted = (
                    _active_hconn == hval
                    and _local_video_subscribed
                    and fi.stream_id == sdk.VIDEO_STREAM_ID
                )
            if not accepted:
                return
            buf = ctypes.string_at(data, fi.length)
            _media.on_video_frame(buf)
        except Exception:
            pass

    def on_message(hconn, pFi, data):
        pass

    def on_command(hconn, cmdw, data, length):
        if cmdw == 0x2000:
            raw = ctypes.string_at(data, length) if data else b"{}"
            _callback_guard.defer(
                _process_command_after_callback,
                ctypes.cast(hconn, ctypes.c_void_p).value,
                raw,
                name="call-command",
            )
        elif cmdw == AQUA_SCRIPT_COMMAND and data and length == AQUA_SCRIPT_WIRE_SIZE:
            raw = ctypes.string_at(data, AQUA_SCRIPT_WIRE_SIZE)
            _callback_guard.defer(
                _process_script_wire_after_callback,
                ctypes.cast(hconn, ctypes.c_void_p).value,
                raw,
                name="call-lua-wire",
            )

    def on_request_key_frame(hconn, stream_id):
        hval = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            active = _active_hconn == hval
        if active:
            _media.request_video_key_frame(stream_id)

    def on_subscribe_video(hconn, stream_id):
        global _pending_send_video_subscribed
        hval = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            active = _active_hconn == hval
            pending = _pending_hconn == hval
            pending_capable = _session_call_type == "video"
            if pending and pending_capable and stream_id == sdk.VIDEO_STREAM_ID:
                _pending_send_video_subscribed = True
        accepted = (
            _media.subscribe_video(stream_id) if active
            else pending and pending_capable and stream_id == sdk.VIDEO_STREAM_ID
        )
        _info(
            f"设备通话视频订阅 stream={stream_id} "
            f"{'已接受' if accepted else '已拒绝'}"
        )
        return 0 if accepted else -1

    def on_unsubscribe_video(hconn, stream_id):
        global _pending_send_video_subscribed
        hval = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            active = _active_hconn == hval
            if _pending_hconn == hval and stream_id == sdk.VIDEO_STREAM_ID:
                _pending_send_video_subscribed = False
        if active and _media.unsubscribe_video(stream_id):
            _info(f"对端已退订设备通话视频 stream={stream_id}；音频继续发送")

    def on_subscribe_audio(hconn, stream_id):
        global _pending_send_audio_subscribed
        hval = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            if _active_hconn == hval:
                accepted = _media.subscribe_audio(stream_id)
            elif _pending_hconn == hval and stream_id == sdk.AUDIO_STREAM_ID:
                _pending_send_audio_subscribed = True
                accepted = True
            else:
                accepted = False
        _log(f"对端音频订阅 stream={stream_id} {'已接受' if accepted else '已拒绝'}")
        return 0 if accepted else -1

    def on_unsubscribe_audio(hconn, stream_id):
        global _pending_send_audio_subscribed
        hval = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            if _pending_hconn == hval and stream_id == sdk.AUDIO_STREAM_ID:
                _pending_send_audio_subscribed = False
            if _active_hconn == hval:
                _media.unsubscribe_audio(stream_id)

    cbs = TIRTCCALLBACKS()
    cbs.on_conn_accepted     = OnConnAcceptCB(_callback_guard.wrap(on_conn_accepted))
    cbs.on_conn_error        = OnConnErrCB(_callback_guard.wrap(on_conn_error))
    cbs.on_disconnected      = OnDisconnCB(_callback_guard.wrap(on_disconnected))
    cbs.on_audio             = OnAudioCB(_callback_guard.wrap(on_audio))
    cbs.on_video             = OnVideoCB(_callback_guard.wrap(on_video))
    cbs.on_message           = OnMsgCB(_callback_guard.wrap(on_message))
    cbs.on_command           = OnCmdCB(_callback_guard.wrap(on_command))
    cbs.on_request_key_frame = OnKeyFrameCB(_callback_guard.wrap(on_request_key_frame))
    cbs.on_subscribe_video   = OnSubVideoCB(_callback_guard.wrap(on_subscribe_video))
    cbs.on_unsubscribe_video = OnUnsubVideoCB(_callback_guard.wrap(on_unsubscribe_video))
    cbs.on_subscribe_audio   = OnSubAudioCB(_callback_guard.wrap(on_subscribe_audio))
    cbs.on_unsubscribe_audio = OnUnsubAudioCB(_callback_guard.wrap(on_unsubscribe_audio))

    cbs._cb_refs = [
        cbs.on_event, cbs.on_conn_accepted, cbs.on_conn_error,
        cbs.on_disconnected, cbs.on_audio, cbs.on_video,
        cbs.on_message, cbs.on_command, cbs.on_request_key_frame,
        cbs.on_subscribe_video, cbs.on_unsubscribe_video,
        cbs.on_subscribe_audio, cbs.on_unsubscribe_audio,
    ]
    return cbs


# ── 连接管理 ──────────────────────────────────────────────────────────────────

def connect_to(remote_device_id: str, token: str, room_id: str,
               max_retries: int = 3, timeout_s: float = 10.0,
               call_type: "str | None" = None) -> None:
    """被叫侧：重试连接主叫，全部失败后触发 _on_connect_failed_cb。"""
    global _session_state, _active_hconn, _connect_cb_ref
    global _local_audio_subscribed, _local_video_subscribed

    if call_type is not None:
        set_call_type(call_type)

    with _state_lock:
        if not _service_active:
            _err("connect_to: 设备互呼业务未激活")
            return
        if _session_state != "IDLE":
            _err(f"connect_to: 当前状态 {_session_state}，不能发起新连接")
            return
        service_generation = _service_generation
        _session_state = "CONNECTING"

    for attempt in range(1, max_retries + 1):
        _info(f"connect_to 尝试 {attempt}/{max_retries} remote={remote_device_id}")
        done = threading.Event()
        result_lock = threading.Lock()
        result: dict = {"error": None, "hconn": None, "expired": False}

        def connect_cb(error, hconn, user_data):
            global _pending_hconn, _pending_send_audio_subscribed, _pending_send_video_subscribed
            hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value if hconn else None
            with result_lock:
                expired = result["expired"]
                with _state_lock:
                    expired = expired or not (
                        _service_active and _service_generation == service_generation
                        and _session_state == "CONNECTING")
                    if not expired and error == 0 and hconn_val is not None:
                        _pending_hconn = hconn_val
                        _pending_send_audio_subscribed = False
                        _pending_send_video_subscribed = False
                if not expired and error == 0 and (
                        hconn_val is None or not process_tirtc_runtime.bind_active_connection(
                            ServiceKind.CALL, hconn_val)):
                    if hconn_val is not None:
                        with _state_lock:
                            if _pending_hconn == hconn_val:
                                _pending_hconn = None
                        _disconnect_stale_handle_after_callback(hconn_val)
                    error = sdk.TIRTC_E_INVALID_HANDLE
                if not expired:
                    result["error"] = error
                    result["hconn"] = hconn
                    done.set()
            if expired and error == 0 and hconn_val is not None:
                _warn(f"忽略超时后到达的旧连接 hconn={hconn_val:#x}，主动断开")
                _disconnect_stale_handle_after_callback(hconn_val)

        _connect_cb_ref = ConnectCB(_callback_guard.wrap(connect_cb))
        _connect_cb_refs.append(_connect_cb_ref)
        tk = token.encode() if attempt == 1 else None
        rc = sdk.TiRtcConnect(remote_device_id.encode(), tk, _connect_cb_ref, None)
        if rc == -40011:
            with result_lock:
                result["expired"] = True
            _err("TiRtcConnect 缓存已过期，停止重试")
            break
        if rc != 0:
            with result_lock:
                result["expired"] = True
            _err(f"TiRtcConnect 调用失败: rc={rc} ({sdk.TiRtcGetErrorStr(rc).decode()})")
            continue

        fired = done.wait(timeout=timeout_s)
        if not fired:
            with result_lock:
                # 处理超时边界上回调刚好完成的竞态。
                fired = done.is_set()
                if not fired:
                    result["expired"] = True
        if not fired:
            _err(f"connect_to 超时（{timeout_s}s），尝试 {attempt}/{max_retries}")
            continue

        if result["error"] != 0:
            _err(f"connect_to 回调失败: rc={result['error']} "
                 f"({sdk.TiRtcGetErrorStr(result['error']).decode()})")
            with _state_lock:
                if (
                    not _service_active
                    or _service_generation != service_generation
                ):
                    return
            continue

        hconn = result["hconn"]
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            if (not _service_active or _service_generation != service_generation
                    or _session_state != "CONNECTING"):
                return
            if _pending_hconn != hconn_val:
                continue
            _session_state = "IN_CALL"
            _local_audio_subscribed = False
            _local_video_subscribed = False
            _promote_pending_connection(hconn_val)
        if not _subscribe_peer_media(hconn_val):
            _err("订阅对端设备通话媒体失败")
            _handle_disconnect(hconn_val)
            sdk.TiRtcDisconnect(hconn)
            return
        _info(f"P2P 连接成功 hconn={hconn_val:#x}，发送 0x2000 room_id={room_id}")
        body = json.dumps({"room_id": room_id}).encode()
        sdk.TiRtcSendCommand(hconn, 0x2000, body, len(body))
        _media.start()
        if _on_p2p_connected_cb:
            _on_p2p_connected_cb(room_id)
        return

    with _state_lock:
        service_current = (
            _service_active
            and _service_generation == service_generation
        )
        if not service_current:
            return
        _session_state = "IDLE"
        _active_hconn  = None
    _err(f"connect_to 全部 {max_retries} 次失败")
    _media.set_hconn(None)
    clear_call_type()
    if _on_connect_failed_cb:
        _on_connect_failed_cb()


def hangup() -> None:
    _hangup()


def _hangup(*, expected_hconn: int | None = None,
            expected_generation: int | None = None) -> bool:
    global _session_state, _active_hconn, _pending_hconn
    global _local_audio_subscribed, _local_video_subscribed
    global _pending_send_audio_subscribed, _pending_send_video_subscribed

    with _state_lock:
        state     = _session_state
        hconn_val = _active_hconn
        pending_hconn_val = _pending_hconn
        if (state == "DISCONNECTING"
                or (expected_hconn is not None and hconn_val != expected_hconn)
                or (expected_generation is not None and _service_generation != expected_generation)):
            return False
        if state != "IDLE":
            # 本地主动停止取得清理权，让同步到达的 on_disconnected 失效。
            _session_state = "DISCONNECTING"
            _active_hconn = None
            _local_audio_subscribed = False
            _local_video_subscribed = False
        _pending_hconn = None
        _pending_send_audio_subscribed = False
        _pending_send_video_subscribed = False

    if state == "IDLE" and pending_hconn_val is None:
        clear_call_type()
        _log("hangup: 已是 IDLE，忽略")
        return False

    _media.stop()
    _media.set_hconn(None)
    clear_call_type()

    if hconn_val is not None:
        sdk.TiRtcDisconnect(ctypes.c_void_p(hconn_val))
    if pending_hconn_val is not None and pending_hconn_val != hconn_val:
        sdk.TiRtcDisconnect(ctypes.c_void_p(pending_hconn_val))

    with _state_lock:
        if _session_state == "DISCONNECTING":
            _session_state = "IDLE"
    _info("hangup 完成")
    return True
