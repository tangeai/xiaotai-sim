#!/usr/bin/env python3
from __future__ import annotations
"""rtc_voip.py — TiRTC VoIP WHIP 对讲会话管理（主动发起连接模式）

接口约定：
  runtime_callbacks()
  start_service()
  stop_service()
  start_session(peer_id, token, audio_file)
  stop_session()
  is_active() -> bool
  get_state() -> str   # "IDLE" | "CONNECTING" | "IN_CALL"
  refresh_contacts(voip_server, mqtt_token) -> list
  reject_session(wx_app_id, wx_model_id, wx_session_token, wx_room_id, wx_payload, hangup_reason)
"""

from audio_resampler import AudioResampler
import ctypes
import json
import math
import os
import requests
import http_trace
from itertools import count
import sys
import threading
import time

from callback_work_queue import CallbackWorkQueue
from camera_video_source import (
    close_video_source,
    describe_video_source,
    is_camera_source,
    WECHAT_CAMERA,
    open_video_source,
)
from alaw import alaw_decode, alaw_encode
from desktop_events import emit
from media_source import VIDEO_FRAME_MS
from media_postprocess import convert_audio_to_wav, convert_video_to_mp4
from sdk_callback_guard import SdkCallbackGuard, join_worker_before_uninit

import tirtc_sdk as sdk
from tirtc_runtime import ServiceKind, process_tirtc_runtime
from media_file_reader import AudioFileReader, h264_nal_types, strip_leading_h264_aud
from media_formats import (
    AUDIO_FORMATS,
    VIDEO_FORMATS,
    normalize_audio_format,
    supports_live_audio_capture,
    video_file_extension,
)
from tirtc_sdk import (
    TIRTCFRAMEINFO, TIRTCCALLBACKS,
    OnEventCB, OnConnAcceptCB, OnConnErrCB, OnDisconnCB,
    OnAudioCB, OnVideoCB, OnMsgCB, OnCmdCB, OnKeyFrameCB,
    OnSubVideoCB, OnUnsubVideoCB, OnSubAudioCB, OnUnsubAudioCB,
    ConnectCB, ServiceReqCB,
    TIRTC_EVENT_SYS_STARTED, TIRTC_EVENT_SYS_STOPPED,
    TIRTC_OPT_SERVICE_ENDPOINT, TIRTC_OPT_MAX_SEND_BUFFER,
    TIRTC_OPT_DEVICE_SECRET_KEY,
    TIRTC_AUDIO_ALAW, TIRTC_AUDIO_PCM,
    TIRTC_FRAME_FLAG_KEY_FRAME,
    CONN_FATAL_ERRORS,
    TIRTC_E_BUSY,
)

# ── 常量 ──────────────────────────────────────────────────────────────────────
from desktop_video import FRAME_ENV, RemoteVideo

# 微信 VoIP 和 H5 实时查看使用各自的媒体流号。
VOIP_AUDIO_STREAM_ID = 0
VOIP_VIDEO_STREAM_ID = 1
_remote_video = None
_video_request_sequence = count(1)
AUDIO_PKT_MS    = 40
WHIP_CONNECT_TIMEOUT_SEC = 10
CONNECT_ACK_TIMEOUT_SEC = 10
_BUSY_KEYFRAME_BACKOFF_MS = 250


def _send_buffer_ready(hconn_val: int) -> bool:
    """Return True when the connection send buffer is below 50% capacity."""
    fn = getattr(sdk, "TiRtcGetSendBufferUsed", None)
    if not callable(fn):
        return True
    try:
        used = int(fn(ctypes.c_void_p(hconn_val)))
    except Exception:
        return True
    return used < (sdk.TIRTC_MAX_SEND_BUFFER_BYTES // 2)

# ── 日志 ──────────────────────────────────────────────────────────────────────
_LOG_LEVEL = 10  # debug=10 info=20 warn=30 error=40

def set_log_level(level: str) -> None:
    global _LOG_LEVEL
    _LOG_LEVEL = {"debug": 10, "info": 20, "warn": 30, "error": 40, "off": 100}.get(level.lower(), 10)

import datetime as _dt

def _ts() -> str:
    return _dt.datetime.now().strftime("%H:%M:%S.%f")[:-3]

def _log(msg):   # debug
    if _LOG_LEVEL <= 10:
        print(f"{_ts()} \033[0;36m[rtc_voip]\033[0m {msg}", flush=True)
def _info(msg):  # info
    if _LOG_LEVEL <= 20:
        print(f"{_ts()} \033[0;32m[rtc_voip]\033[0m {msg}", flush=True)
def _warn(msg):  # warn
    if _LOG_LEVEL <= 30:
        print(f"{_ts()} \033[1;33m[rtc_voip]\033[0m {msg}", flush=True)
def _err(msg):   # error
    if _LOG_LEVEL <= 40:
        print(f"{_ts()} \033[0;31m[rtc_voip]\033[0m {msg}", file=sys.stderr, flush=True)


def _log_whip_connect_params(peer_id: str, token: str) -> None:
    scheme = peer_id.split("?", 1)[0] if peer_id else ""
    _log(
        "TiRtcWhipConnect 参数 "
        f"peer_scheme={scheme or '<none>'} "
        f"description_length={len(peer_id)} token_length={len(token)} "
        "(敏感内容已隐藏)"
    )

# ── 模块状态 ──────────────────────────────────────────────────────────────────
_service_active = False
_cbs_ref: "TIRTCCALLBACKS | None" = None
_device_id = ""
_session_end_callback = None
_callback_guard = SdkCallbackGuard()

# ── 会话状态 ──────────────────────────────────────────────────────────────────
_state_lock    = threading.Lock()
_media_control_lock = threading.Lock()
_media_ready = threading.Condition(_state_lock)
_media_start_ms = 0
_session_state = "IDLE"          # IDLE | CONNECTING | IN_CALL | DISCONNECTING
_active_hconn: "int | None" = None   # hconn_val (c_void_p 的整数值)
_audio_file_path: "str | None" = None
_recv_file: "object | None" = None   # 接收音频文件句柄
_recv_video_file: "object | None" = None
_recv_audio_path = ""
_received_audio = False
_recv_video_path = ""
_recv_root = ""
_stream_thread: "threading.Thread | None" = None
_stream_stop   = threading.Event()
_connect_cb_ref: "ConnectCB | None" = None  # 防止 GC
_connect_cb_refs: "dict[int, ConnectCB]" = {}  # 取消连接后仍需保活旧回调
_whip_connect_timer: "threading.Timer | None" = None
_connect_timer: "threading.Timer | None" = None
_session_generation = 0
_playback_enabled = False
_speaker: "object | None" = None
_mic_capture: "object | None" = None
_hardware_audio_enabled = False
_mic_device: "int | None" = None
_audio_echo = None
_video_file_path = ""
_session_video_file = ""
_video_thread: "threading.Thread | None" = None
_force_key_frame = threading.Event()
_up_audio_format = "alaw_8khz"
_down_audio_format = "alaw_8khz"
_up_video_format = "h264"
_input_video_format = None
_down_video_format = "h264"
_session_role = "unknown"
_cancel_on_connect = False
_receive_work: "CallbackWorkQueue | None" = None
_media_end = None


class VoipMediaEnd:
    """Completion of local media teardown and the corresponding SDK handle."""

    def __init__(self):
        self.media_stopped = threading.Event()
        self.handle_closed = threading.Event()
        self._lock = threading.Lock()
        self._callbacks = []

    def is_set(self) -> bool:
        return self.media_stopped.is_set() and self.handle_closed.is_set()

    def when_closed(self, callback) -> None:
        with self._lock:
            if not self.is_set():
                self._callbacks.append(callback)
                return
        callback()

    def mark_media_stopped(self) -> None:
        self._mark(self.media_stopped)

    def mark_handle_closed(self) -> None:
        self._mark(self.handle_closed)

    def _mark(self, event) -> None:
        with self._lock:
            event.set()
            if not self.is_set():
                return
            callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback()


def _tracked_callback(callback):
    """记录仍在执行的 SDK 回调，供业务切换和进程退出等待。"""
    return _callback_guard.wrap(callback)


def _wait_for_callbacks_idle() -> None:
    """等待所有 SDK 回调返回；只能从非 SDK 回调线程调用。"""
    _callback_guard.wait_for_idle()


def _schedule_disconnect_after_callback(hconn_val: int) -> None:
    """在当前 SDK 回调返回后断开，避免从命令回调中重入 Disconnect。"""
    with _state_lock:
        if _active_hconn != hconn_val or _session_state == "DISCONNECTING":
            return
        generation = _session_generation
        _stream_stop.set()

    def disconnect():
        if _stop_session(send_hangup=False, expected_hconn=hconn_val,
                         expected_generation=generation) and _session_end_callback:
            _session_end_callback()

    _callback_guard.defer(
        disconnect, name="voip-remote-disconnect")


def _disconnect_stale_after_callback(hconn_val: int, media_end: VoipMediaEnd) -> None:
    """Disconnect an unowned connection after leaving the SDK callback."""
    def disconnect():
        rc = process_tirtc_runtime.disconnect_with_release(
            hconn_val, media_end.mark_handle_closed)
        if rc != 0:
            _err(f"迟到的 VoIP 连接断开失败 hconn={hconn_val:#x} rc={rc}，未确认房间结束")

    _callback_guard.defer(
        disconnect, name="voip-stale-disconnect")


def configure_media_formats(up_audio: str, down_audio: str,
                            up_video: str, down_video: str, *, input_video_format=None) -> None:
    global _up_audio_format, _down_audio_format, _up_video_format, _down_video_format
    global _input_video_format
    _up_audio_format = normalize_audio_format(up_audio)
    _down_audio_format = normalize_audio_format(down_audio)
    _up_video_format, _down_video_format = up_video, down_video
    _input_video_format = input_video_format


def configure_video(video_file: str = "") -> None:
    """配置 VoIP 上行编码视频源；空字符串表示纯音频设备。"""
    global _video_file_path
    _video_file_path = video_file


def configure_receive_dir(recv_dir: str = "") -> None:
    """设置 VoIP 接收音视频目录，实际文件放在 recv_dir/device_id/ 下。"""
    global _recv_root
    _recv_root = recv_dir


def has_video() -> bool:
    return bool(_video_file_path)


def configure_playback(enable: bool) -> None:
    """启用/关闭 VoIP 下行 G.711 A-law 扬声器播放。"""
    global _playback_enabled, _speaker
    _playback_enabled = enable
    if not enable:
        if _speaker is not None:
            _speaker.close()
            _speaker = None
        return

    try:
        from audio_device import SpeakerPlayback, select_speaker
        device = select_speaker()
        if device is None:
            import sounddevice as sd
            default_output = sd.default.device[1]
            if default_output is None or int(default_output) < 0:
                raise RuntimeError("系统没有可用的音频输出设备")
            device = int(default_output)
        info = sd.query_devices(device) if 'sd' in locals() else None
        if info is not None and info.get("max_output_channels", 0) < 1:
            raise RuntimeError(f"设备 [{device}] 不支持音频输出")
        _speaker = SpeakerPlayback(device)
        _info(f"VoIP 扬声器播放已启用 device={device}")
    except Exception as e:
        _playback_enabled = False
        _speaker = None
        raise RuntimeError(f"无法启用 VoIP 扬声器: {e}") from e


def configure_hardware_audio(enable: bool, fmt: str = "alaw_8khz") -> None:
    """VoIP 使用本机麦克风上行、扬声器下行（麦克风推迟至 0x2000 接通后打开）。"""
    global _mic_capture, _audio_echo, _hardware_audio_enabled, _mic_device
    if not enable:
        _hardware_audio_enabled = False
        _mic_device = None
        if _mic_capture is not None:
            _mic_capture.close()
            _mic_capture = None
        configure_playback(False)
        if _audio_echo is not None:
            _audio_echo.close()
            _audio_echo = None
        return
    fmt = normalize_audio_format(fmt)
    if not supports_live_audio_capture(fmt):
        raise RuntimeError(f"VoIP 实时麦克风不支持 {fmt}，仅支持 pcm/alaw")
    try:
        from audio_device import select_mic
        configure_playback(True)
        mic_device = select_mic()
        if mic_device is None:
            raise RuntimeError("系统没有可用的麦克风输入设备")
        from rtc_aec import create_desktop_aec
        _audio_echo = create_desktop_aec(_info, _warn)
        _speaker.echo = _audio_echo
        _mic_device = mic_device
        _hardware_audio_enabled = True
        _info(f"VoIP PC 音频已启用 mic={mic_device}（将在接通后开启麦克风）")
    except Exception as e:
        _hardware_audio_enabled = False
        _mic_device = None
        if _mic_capture is not None:
            _mic_capture.close()
            _mic_capture = None
        configure_playback(False)
        raise RuntimeError(f"无法启用 VoIP PC 音频: {e}") from e


def runtime_callbacks() -> TIRTCCALLBACKS:
    global _cbs_ref
    if _cbs_ref is None:
        _cbs_ref = _build_callbacks()
    return _cbs_ref


def callback_guard() -> SdkCallbackGuard:
    return _callback_guard


def start_service(device_id: str) -> None:
    global _service_active, _device_id, _receive_work
    if _service_active:
        return
    _device_id = device_id
    if _receive_work is None:
        _receive_work = CallbackWorkQueue(
            "voip-downlink",
            _process_receive_item,
            _warn,
        )
    _receive_work.start()
    _service_active = True
    _info("VoIP 业务已就绪")


def stop_service() -> None:
    global _service_active
    if not _service_active:
        return
    _service_active = False
    stop_session()
    _cancel_connect_timer()
    _callback_guard.wait_for_all()
    if _receive_work is not None:
        _receive_work.stop()
    configure_hardware_audio(False)
    _info("VoIP 业务已停止")


def is_service_active() -> bool:
    return _service_active


def _build_callbacks() -> TIRTCCALLBACKS:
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
            name="voip-disconnected-cleanup",
        )

    def on_audio(hconn, pFi, data):
        if not data:
            return
        fi = ctypes.cast(pFi, ctypes.POINTER(TIRTCFRAMEINFO)).contents
        payload = ctypes.string_at(data, fi.length)
        _submit_received(hconn, "audio", payload)

    def on_video(hconn, pFi, data):
        if not data:
            return
        fi = ctypes.cast(pFi, ctypes.POINTER(TIRTCFRAMEINFO)).contents
        payload = ctypes.string_at(data, fi.length)
        _submit_received(hconn, "video", payload)
    def on_message(hconn, pFi, data): pass
    def on_command(hconn, cmdw, data, length):
        if cmdw == 0x2000:
            hval = ctypes.cast(hconn, ctypes.c_void_p).value
            _info(f"收到接通命令 0x2000 hconn={hval:#x}")
            _callback_guard.defer(
                _start_media_threads,
                hval,
                name="voip-media-start",
            )
        elif cmdw == 0x2001:
            hval = ctypes.cast(hconn, ctypes.c_void_p).value
            _log(f"收到对端挂断命令 0x2001 hconn={hval:#x}，回调返回后主动断开")
            _schedule_disconnect_after_callback(hval)
    def on_request_key_frame(hconn, stream_id):
        if stream_id == VOIP_VIDEO_STREAM_ID:
            _force_key_frame.set()
    def on_subscribe_video(hconn, stream_id):
        if stream_id != VOIP_VIDEO_STREAM_ID:
            return -1
        _force_key_frame.set()
        return 0
    def on_unsubscribe_video(hconn, stream_id): pass
    def on_subscribe_audio(hconn, stream_id): return 0
    def on_unsubscribe_audio(hconn, stream_id): pass

    cbs = TIRTCCALLBACKS()
    cbs.on_conn_error        = OnConnErrCB(_tracked_callback(on_conn_error))
    cbs.on_disconnected      = OnDisconnCB(_tracked_callback(on_disconnected))
    cbs.on_audio             = OnAudioCB(_tracked_callback(on_audio))
    cbs.on_video             = OnVideoCB(_tracked_callback(on_video))
    cbs.on_message           = OnMsgCB(_tracked_callback(on_message))
    cbs.on_command           = OnCmdCB(_tracked_callback(on_command))
    cbs.on_request_key_frame = OnKeyFrameCB(_tracked_callback(on_request_key_frame))
    cbs.on_subscribe_video   = OnSubVideoCB(_tracked_callback(on_subscribe_video))
    cbs.on_unsubscribe_video = OnUnsubVideoCB(_tracked_callback(on_unsubscribe_video))
    cbs.on_subscribe_audio   = OnSubAudioCB(_tracked_callback(on_subscribe_audio))
    cbs.on_unsubscribe_audio = OnUnsubAudioCB(_tracked_callback(on_unsubscribe_audio))

    # Keep callback wrapper objects alive to prevent GC of Python ctypes CFUNCTYPE wrappers.
    # ctypes Structure fields hold C function pointers, not Python references, so the Python
    # wrapper objects can be GC'd. Storing them here keeps reference counts alive.
    cbs._cb_refs = [
        cbs.on_event, cbs.on_conn_accepted, cbs.on_conn_error,
        cbs.on_disconnected, cbs.on_audio, cbs.on_video,
        cbs.on_message, cbs.on_command, cbs.on_request_key_frame,
        cbs.on_subscribe_video, cbs.on_unsubscribe_video,
        cbs.on_subscribe_audio, cbs.on_unsubscribe_audio,
    ]
    return cbs


def get_state() -> str:
    with _state_lock:
        return _session_state


def is_active() -> bool:
    with _state_lock:
        return _session_state in ("CONNECTING", "IN_CALL")


def set_session_end_callback(callback) -> None:
    global _session_end_callback
    _session_end_callback = callback


def _cancel_connect_timer() -> None:
    global _connect_timer, _whip_connect_timer
    timer, _connect_timer = _connect_timer, None
    whip_timer, _whip_connect_timer = _whip_connect_timer, None
    for item in (timer, whip_timer):
        if item is not None:
            item.cancel()


def _reset_session_state_locked() -> None:
    global _session_state, _active_hconn, _audio_file_path, _session_video_file
    global _stream_thread, _video_thread, _session_role, _cancel_on_connect
    global _session_generation, _received_audio, _media_end
    _media_end = None
    _session_generation += 1
    _session_state = "IDLE"
    _media_ready.notify_all()
    _active_hconn = None
    _audio_file_path = None
    _stream_thread = None
    _video_thread = None
    _session_video_file = ""
    _session_role = "unknown"
    _cancel_on_connect = False
    _received_audio = False


def _prepare_receive_files(selected_video_file: str) -> tuple[object, object | None, str, str]:
    base_dir = _recv_root or os.path.join(os.path.dirname(os.path.abspath(__file__)), "received")
    recv_dir = os.path.join(base_dir, _device_id)
    os.makedirs(recv_dir, exist_ok=True)
    audio_recv_path = os.path.join(recv_dir, "received_audio.raw")
    video_recv_path = os.path.join(
        recv_dir, f"received_video.{video_file_extension(_down_video_format)}")
    af = None
    vf = None
    try:
        af = open(audio_recv_path, "wb")
        vf = open(video_recv_path, "wb") if selected_video_file else None
    except OSError:
        for f in (af, vf):
            if f is not None:
                f.close()
        raise
    return af, vf, audio_recv_path, (video_recv_path if vf is not None else "")


def _on_connect_ack_timeout(hconn_val: int) -> None:
    with _state_lock:
        if _active_hconn != hconn_val or _session_state != "CONNECTING":
            return
        generation = _session_generation
        outgoing = _session_role == "device_caller" and not _cancel_on_connect
    if not _stop_session(send_hangup=False, expected_hconn=hconn_val,
                         expected_generation=generation, expected_state="CONNECTING"):
        return
    if outgoing:
        emit(call_error="timeout")
    _warn(f"等待 0x2000 超时（{CONNECT_ACK_TIMEOUT_SEC}s）hconn={hconn_val:#x}，已断开")
    if _session_end_callback:
        _session_end_callback()


def _on_whip_connect_timeout(generation: int) -> None:
    global _whip_connect_timer
    with _state_lock:
        if (_session_generation != generation
                or _session_state != "CONNECTING"
                or _active_hconn is not None):
            return
        _whip_connect_timer = None
        outgoing = _session_role == "device_caller" and not _cancel_on_connect
        media_end = _media_end
        _reset_session_state_locked()
    if outgoing:
        emit(call_error="failed")
    _close_receive_files()
    if media_end is not None:
        media_end.mark_media_stopped()
    _warn(
        f"等待 WHIP 连接回调超时（{WHIP_CONNECT_TIMEOUT_SEC}s），"
        "已结束 VoIP 会话"
    )
    if _session_end_callback:
        _session_end_callback()


def _handle_disconnect(hconn_val: int):
    global _session_state, _active_hconn
    with _state_lock:
        if _active_hconn != hconn_val:
            return
        # 先进入 DISCONNECTING，阻止新的同类会话复用尚未退出的媒体线程。
        # 线程引用必须在 reset 前保存，否则上层立即 Uninit 时可能仍有
        # TiRtcSendAudioStream/TiRtcSendVideoStream 正在底层 SDK 内执行。
        _session_state = "DISCONNECTING"
        _media_ready.notify_all()
        _active_hconn = None
        media_end = _media_end
        t = _stream_thread
        vt = _video_thread
    _cancel_connect_timer()
    _stream_stop.set()

    join_worker_before_uninit(t, _warn, "VoIP 音频推流")
    join_worker_before_uninit(vt, _warn, "VoIP 视频推流")

    _close_receive_files()
    with _state_lock:
        if _session_state == "DISCONNECTING":
            _reset_session_state_locked()
    if media_end is not None:
        media_end.mark_handle_closed()
        media_end.mark_media_stopped()
    _info("连接已断开，回到 IDLE")
    if _session_end_callback:
        _session_end_callback()


def _handle_audio(data: bytes):
    global _received_audio
    with _state_lock:
        f = _recv_file
        first = bool(data) and not _received_audio
        _received_audio = _received_audio or first
    if first:
        _info(f"收到微信下行首个音频帧 bytes={len(data)}")
    if f is not None:
        try:
            f.write(data)
            f.flush()
        except (OSError, ValueError) as e:
            _err(f"写接收音频失败: {e}")
    if _playback_enabled and _speaker is not None:
        try:
            audio_format = AUDIO_FORMATS[_down_audio_format]
            if audio_format.media == TIRTC_AUDIO_ALAW:
                _speaker.play(alaw_decode(data), source_rate=audio_format.sample_rate)
            elif audio_format.media == TIRTC_AUDIO_PCM:
                _speaker.play(data, source_rate=audio_format.sample_rate)
        except Exception as e:
            _err(f"播放接收音频失败: {e}")


def _handle_video(data: bytes) -> None:
    if _remote_video is not None:
        _remote_video.receive(data)
    with _state_lock:
        f = _recv_video_file
    if f is not None:
        try:
            f.write(data)
            f.flush()
        except (OSError, ValueError) as e:
            _err(f"写接收视频失败: {e}")


def _process_receive_item(item) -> None:
    kind, data = item
    if kind == "audio":
        _handle_audio(data)
    else:
        _handle_video(data)


def _submit_received(hconn, kind: str, payload: bytes) -> None:
    handle = ctypes.cast(hconn, ctypes.c_void_p).value
    with _state_lock:
        if _receive_work is not None and handle is not None and _active_hconn == handle:
            _receive_work.submit((kind, payload))


def _close_receive_files() -> None:
    global _recv_file, _recv_video_file, _recv_audio_path, _recv_video_path
    if _receive_work is not None:
        _receive_work.drain()
    if _speaker is not None:
        _speaker.flush()
    with _state_lock:
        af, _recv_file = _recv_file, None
        vf, _recv_video_file = _recv_video_file, None
        audio_path, _recv_audio_path = _recv_audio_path, ""
        video_path, _recv_video_path = _recv_video_path, ""
    for f in (af, vf):
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
    global _remote_video
    if _remote_video is not None:
        _remote_video.close()
        _remote_video = None
    if audio_path:
        spec = AUDIO_FORMATS[_down_audio_format]
        fmt_info = {
            "encoding": "s16le" if spec.codec == "pcm" else spec.codec,
            "sample_rate": spec.sample_rate,
        }
        convert_audio_to_wav(audio_path, fmt_info, _info, _warn)
    if video_path:
        convert_video_to_mp4(video_path, _down_video_format, _info, _warn)


def _start_media_threads(hconn_val: int) -> None:
    with _media_control_lock:
        _start_media(hconn_val)


def _start_media(hconn_val: int) -> None:
    global _session_state, _stream_thread, _video_thread, _media_start_ms

    with _state_lock:
        if _active_hconn != hconn_val or _session_state != "CONNECTING" or _cancel_on_connect:
            _log(f"忽略媒体启动：连接已切换、接通或取消 hconn={hconn_val:#x}")
            return
        generation = _session_generation

    conn = ctypes.c_void_p(hconn_val)
    rc = sdk.TiRtcSubscribeAudio(conn, VOIP_AUDIO_STREAM_ID)
    with _state_lock:
        if (_session_generation != generation or _active_hconn != hconn_val
                or _session_state != "CONNECTING"):
            return
        _cancel_connect_timer()
        if rc >= 0:
            video_file = _session_video_file
            media_start_ms = _media_start_ms = int(time.monotonic() * 1000)
            _session_state = "IN_CALL"
            _stream_thread = threading.Thread(
                target=_audio_stream_worker,
                args=(hconn_val, _audio_file_path, media_start_ms),
                daemon=True,
                name="voip-audio-stream",
            )
            _stream_thread.start()
            _media_ready.notify_all()
    _info(f"微信下行音频订阅 stream={VOIP_AUDIO_STREAM_ID} rc={rc}")
    if rc < 0:
        _warn("微信下行音频订阅失败，结束通话")
        _schedule_disconnect_after_callback(hconn_val)
        return

    if video_file:
        rc = sdk.TiRtcSubscribeVideo(conn, VOIP_VIDEO_STREAM_ID)
        _info(f"微信下行视频订阅 stream={VOIP_VIDEO_STREAM_ID} rc={rc}")
        if rc >= 0:
            # 小钛微信桥使用 0x1105 开启对端视频生产。
            command = ((next(_video_request_sequence) & 0xffff) << 16) | 0x1105
            enabled = ctypes.c_uint8(1)
            result = sdk.TiRtcSendCommand(conn, command, ctypes.byref(enabled), 1)
            _info(f"请求微信开启下行视频 cmd=0x1105 rc={result}")
        with _state_lock:
            if (_active_hconn == hconn_val and
                    (_video_thread is None or not _video_thread.is_alive())):
                _video_thread = threading.Thread(
                    target=_video_stream_worker, args=(hconn_val, video_file, media_start_ms),
                    daemon=True, name="voip-video-stream")
                _video_thread.start()
        _info("收到 0x2000，视频对讲建立，开始发送本地音频和视频")
    else:
        _info("收到 0x2000，音频对讲建立，开始收发音频")


def _audio_stream_worker(hconn_val: int, audio_file: str, media_start_ms: int | None = None) -> None:
    hconn = ctypes.c_void_p(hconn_val)
    audio_format = AUDIO_FORMATS[_up_audio_format]
    mic = _mic_capture
    opened_local_mic = False
    if mic is None and _hardware_audio_enabled:
        try:
            from audio_device import MicCapture
            mic = MicCapture(_mic_device)
            opened_local_mic = True
        except Exception as e:
            _err(f"VoIP 接通后打开麦克风失败: {e}")
            return
    using_mic = mic is not None
    source_kind = "mic" if using_mic else "file"
    _info(
        "音频推流线程启动"
        f" role={_session_role}"
        f" source={source_kind}"
        f" format={audio_format.name}"
        f" codec={audio_format.codec}"
        f" sample_rate={audio_format.sample_rate}"
        f" media={audio_format.media}"
        f" flags={audio_format.flags}"
        f" file={audio_file}"
    )

    reader = None
    if not using_mic:
        try:
            reader = AudioFileReader(audio_file, _up_audio_format, AUDIO_PKT_MS)
        except (OSError, ValueError) as e:
            _err(f"无法打开音频文件 {audio_file}: {e}")
            return

    now_ms = int(time.monotonic() * 1000)
    wall_start_ms = now_ms if media_start_ms is None else media_start_ms
    audio_pts_ms = float(now_ms - wall_start_ms)
    sent_packets = 0
    sent_bytes = 0
    up_resampler = None
    last_target_rate = None

    try:
        while not _stream_stop.is_set():
            if using_mic:
                pcm16 = mic.read()
                if _stream_stop.is_set():
                    break
                echo = _audio_echo
                if echo is not None:
                    delay_fn = getattr(mic, "input_delay_ms", None)
                    input_delay_ms = delay_fn() if callable(delay_fn) else None
                    if input_delay_ms is not None and hasattr(echo, "set_input_delay_ms"):
                        pcm16 = echo.process(pcm16, input_delay_ms=input_delay_ms)
                    else:
                        pcm16 = echo.process(pcm16)
                audio_format = AUDIO_FORMATS[_up_audio_format]
                target_rate = audio_format.sample_rate
                pcm_target = pcm16
                if target_rate != 16000:
                    if up_resampler is None or last_target_rate != target_rate:
                        if up_resampler is not None:
                            up_resampler.close()
                        up_resampler = AudioResampler(16000, target_rate, channels=1)
                        last_target_rate = target_rate
                    pcm_target = up_resampler.process(pcm16)
                else:
                    if up_resampler is not None:
                        up_resampler.close()
                        up_resampler = None
                    last_target_rate = None
                if audio_format.codec == "alaw":
                    pkt = alaw_encode(pcm_target)
                elif audio_format.codec == "pcm":
                    pkt = pcm_target
                else:
                    raise RuntimeError(f"VoIP 实时麦克风不支持编码 {audio_format.name}")
                duration_ms = float(AUDIO_PKT_MS)
                elapsed_ms = max(0, int(time.monotonic() * 1000) - wall_start_ms)
                send_pts_ms = float(elapsed_ms) if sent_packets == 0 else max(audio_pts_ms, float(elapsed_ms))
            else:
                packet = reader.next_packet()
                if packet is None:
                    break
                pkt, duration_ms = packet.payload, packet.duration_ms
                # pacing (file mode only; live mic follows hardware clock)
                elapsed = int(time.monotonic() * 1000) - wall_start_ms
                wait_ms = audio_pts_ms - elapsed
                if wait_ms > 2:
                    time.sleep(wait_ms / 1000.0)
                if _stream_stop.is_set():
                    break
                send_pts_ms = audio_pts_ms

            fi = TIRTCFRAMEINFO()
            fi.stream_id = VOIP_AUDIO_STREAM_ID
            fi.media     = audio_format.media
            fi.flags     = audio_format.flags
            fi.reserved  = 0
            fi.ts        = int(send_pts_ms) & 0xFFFFFFFF
            fi.length    = len(pkt)

            buf = (ctypes.c_uint8 * len(pkt)).from_buffer_copy(pkt)
            rc = sdk.TiRtcSendAudioStream(hconn, ctypes.byref(fi), buf)
            if rc in CONN_FATAL_ERRORS:
                _log("连接已关闭，退出推流")
                break
            if rc < 0:
                _err(
                    f"TiRtcSendAudioStream 失败 rc={rc} "
                    f"({sdk.TiRtcGetErrorStr(rc).decode()})"
                )
                break
            sent_packets += 1
            sent_bytes += len(pkt)
            audio_pts_ms = send_pts_ms + duration_ms
            if sent_packets == 1 or sent_packets % 100 == 0:
                wall_elapsed_ms = int(time.monotonic() * 1000) - wall_start_ms
                drift_ms = int(audio_pts_ms - wall_elapsed_ms)
                _info(
                    "VoIP 音频发送统计"
                    f" role={_session_role}"
                    f" packets={sent_packets}"
                    f" bytes={sent_bytes}"
                    f" last_pkt={len(pkt)}"
                    f" last_dur={duration_ms:.1f}ms"
                    f" audio_ts={int(audio_pts_ms)}ms"
                    f" wall={wall_elapsed_ms}ms"
                    f" drift={drift_ms}ms"
                )
    finally:
        if up_resampler is not None:
            up_resampler.close()
        if opened_local_mic and mic is not None:
            mic.close()
        _log("音频推流线程退出")


def _check_first_h264_frame(data: bytes) -> None:
    """Inspect the exact access unit submitted to the SDK without saving video."""
    types = h264_nal_types(data)
    headers = f"NAL={types} SPS={7 in types} PPS={8 in types} IDR={5 in types}"
    try:
        import av
        decoder = av.CodecContext.create("h264", "r")
        frames = decoder.decode(av.Packet(data)) + decoder.decode(None)
    except Exception as exc:
        _warn(f"微信上行首帧本地解码失败 {headers} error={exc}")
        return
    if frames:
        _info(f"微信上行首帧本地解码成功 {headers} {frames[0].width}x{frames[0].height} profile={decoder.profile}")
    else:
        _warn(f"微信上行首帧未解出图像 {headers}")


def _video_stream_worker(hconn_val: int, video_file: str, media_start_ms: int | None = None,
                         *, prewarm=False) -> None:
    """发送文件或摄像头视频源，固定按 15fps 节奏。"""
    hconn = ctypes.c_void_p(hconn_val)
    camera = is_camera_source(video_file)
    rotation = _uplink_pixel_rotation() if camera else 0
    source_label = describe_video_source(video_file, _up_video_format, profile=WECHAT_CAMERA, rotation=rotation)
    input_video_format = _input_video_format or _up_video_format
    source_options = {}
    if not camera and (_up_video_format == "h264" or input_video_format != _up_video_format):
        source_options["input_format"] = input_video_format
        source_label = (f"{video_file} ({input_video_format} → {_up_video_format}，转码 "
                        f"{WECHAT_CAMERA.width}x{WECHAT_CAMERA.height} {WECHAT_CAMERA.fps}fps)")
    _log(f"视频推流线程启动 source={source_label} 上行像素顺时针旋转={rotation}°")
    reader = None
    try:
        reader = open_video_source(
            video_file, _up_video_format, profile=WECHAT_CAMERA, rotation=rotation, **source_options)
    except (ImportError, OSError, RuntimeError, ValueError) as e:
        _err(f"无法打开视频源 {source_label}: {e}")
        return

    sent_frames = 0
    try:
        prepared = None
        if prewarm:
            prepared = reader.next_frame(force_key=True)
            if not prepared or not prepared[1]:
                _err("微信摄像头未生成首个关键帧")
                return
            _info(f"微信上行关键帧已准备 bytes={len(prepared[0])}")
            with _media_ready:
                _media_ready.wait_for(lambda: _session_state != "CONNECTING" or _active_hconn != hconn_val)
                if _session_state != "IN_CALL" or _active_hconn != hconn_val:
                    return
                media_start_ms = _media_start_ms

        now_ms = int(time.monotonic() * 1000)
        wall_start_ms = now_ms if media_start_ms is None else media_start_ms
        video_pts_ms = float(now_ms - wall_start_ms)
        first_video = True
        reported_predicted_frame = False
        consecutive_errors = 0
        waiting_for_key_frame = False
        busy_until_ms = 0
        busy_warned = False
        while not _stream_stop.is_set():
            elapsed = int(time.monotonic() * 1000) - wall_start_ms
            if waiting_for_key_frame:
                if elapsed < busy_until_ms or not _send_buffer_ready(hconn_val):
                    wait_ms = video_pts_ms - elapsed
                    if wait_ms > 2:
                        time.sleep(wait_ms / 1000.0)
                    else:
                        time.sleep(VIDEO_FRAME_MS / 1000.0)
                    video_pts_ms += VIDEO_FRAME_MS
                    continue
                force_key = True
                _force_key_frame.clear()
            else:
                force_key = first_video or _force_key_frame.is_set()
                _force_key_frame.clear()
            result = prepared or reader.next_frame(force_key=force_key)
            prepared = None
            if result is None:
                _err("视频源不包含可发送帧")
                break
            frame_data, is_key = result

            elapsed = int(time.monotonic() * 1000) - wall_start_ms
            wait_ms = video_pts_ms - elapsed
            if wait_ms > 2:
                time.sleep(wait_ms / 1000.0)
            if _stream_stop.is_set():
                break

            if _up_video_format == "h264":
                frame_data = strip_leading_h264_aud(frame_data)
                if not frame_data:
                    video_pts_ms += VIDEO_FRAME_MS
                    continue

            fi = TIRTCFRAMEINFO()
            fi.stream_id = VOIP_VIDEO_STREAM_ID
            fi.media = VIDEO_FORMATS[_up_video_format].media
            fi.flags = TIRTC_FRAME_FLAG_KEY_FRAME if is_key else 0
            fi.reserved = 0
            fi.ts = int(video_pts_ms) & 0xFFFFFFFF
            fi.length = len(frame_data)
            buf = (ctypes.c_uint8 * len(frame_data)).from_buffer_copy(frame_data)
            rc = sdk.TiRtcSendVideoStream(hconn, ctypes.byref(fi), buf)
            if rc in CONN_FATAL_ERRORS:
                _err(f"视频发送连接已关闭 rc={rc} ({sdk.TiRtcGetErrorStr(rc).decode()})")
                break
            if rc == TIRTC_E_BUSY:
                consecutive_errors = 0
                waiting_for_key_frame = True
                busy_until_ms = (int(time.monotonic() * 1000) - wall_start_ms) + _BUSY_KEYFRAME_BACKOFF_MS
                if not busy_warned:
                    _warn(f"VoIP 视频发送缓冲区繁忙 rc={rc}，退避等待关键帧恢复")
                    busy_warned = True
            elif rc <= 0:
                consecutive_errors += 1
                detail = sdk.TiRtcGetErrorStr(rc).decode() if rc < 0 else "SDK 接收字节数为零"
                _err(f"TiRtcSendVideoStream 失败 rc={rc} ({detail}) frame={sent_frames}")
                _force_key_frame.set()
                if consecutive_errors >= 10:
                    _err("视频连续发送失败 10 次，停止视频线程")
                    break
            else:
                consecutive_errors = 0
                if is_key:
                    waiting_for_key_frame = False
                    busy_warned = False
                sent_frames += 1
                if sent_frames == 1:
                    _info(f"VoIP 首个 {VIDEO_FORMATS[_up_video_format].name} 视频帧发送成功 stream={fi.stream_id} bytes={len(frame_data)} key={is_key} pts={fi.ts}ms sdk_rc={rc}")
                    if _up_video_format == "h264":
                        _check_first_h264_frame(frame_data)
                elif sent_frames % 150 == 0:
                    _log(f"VoIP 视频已发送 {sent_frames} 帧")
                if _up_video_format == "h264" and not is_key and not reported_predicted_frame:
                    _info(f"微信上行首个非关键帧 NAL={h264_nal_types(frame_data)} bytes={len(frame_data)}")
                    reported_predicted_frame = True
            first_video = first_video and rc <= 0
            video_pts_ms += VIDEO_FRAME_MS
    except (OSError, RuntimeError, ValueError) as exc:
        _err(f"微信视频采集或编码失败：{exc}")
    finally:
        close_video_source(reader)
        _log(f"视频推流线程退出，SDK 已接收 {sent_frames} 帧")


def start_session(peer_id: str, token: str, audio_file: str,
                  with_video: bool | None = None,
                  session_role: str = "unknown",
                  cancel_on_connect: bool = False) -> VoipMediaEnd:
    global _session_state, _audio_file_path, _session_role, _session_video_file
    global _recv_file, _recv_video_file, _connect_cb_ref, _connect_timer
    global _whip_connect_timer
    global _recv_audio_path, _recv_video_path
    global _stream_stop, _cancel_on_connect, _session_generation, _media_end
    if not peer_id or not token:
        raise ValueError("peer_id 和 token 不能为空")
    _cancel_connect_timer()
    selected_video_file = _video_file_path if (with_video is not False and _video_file_path) else ""
    selected_audio = AUDIO_FORMATS[_up_audio_format]
    selected_down_audio = AUDIO_FORMATS[_down_audio_format]

    with _state_lock:
        if _session_state != "IDLE":
            raise RuntimeError(f"start_session: 当前状态 {_session_state}，不能发起新会话")
        _session_generation += 1
        generation = _session_generation
        media_end = _media_end = VoipMediaEnd()
        _session_state = "CONNECTING"
        _audio_file_path = audio_file
        _session_video_file = selected_video_file
        _session_role = session_role or "unknown"
        _cancel_on_connect = bool(cancel_on_connect)

    _info(
        "启动 VoIP 会话"
        f" role={_session_role}"
        f" up_audio={selected_audio.name}"
        f" down_audio={selected_down_audio.name}"
        f" with_video={'yes' if bool(selected_video_file) else 'no'}"
        f" cancel_on_connect={'yes' if cancel_on_connect else 'no'}"
        f" audio_file={audio_file}"
        f" video_file={selected_video_file or '-'}"
    )

    try:
        af, vf, audio_recv_path, video_recv_path = _prepare_receive_files(selected_video_file)
    except OSError as e:
        _err(f"无法创建接收文件: {e}")
        with _state_lock:
            _reset_session_state_locked()
        raise RuntimeError(f"无法创建 VoIP 接收文件: {e}") from e
    with _state_lock:
        _recv_file = af
        _recv_video_file = vf
        _recv_audio_path = audio_recv_path
        _recv_video_path = video_recv_path
    _info(f"接收音频 → {audio_recv_path}")
    if vf is not None:
        global _remote_video
        if os.environ.get(FRAME_ENV):
            try:
                preview_rotation = _video_rotation("VOIP_PREVIEW_ROTATION", 90)
                _remote_video = RemoteVideo(os.environ[FRAME_ENV], _down_video_format, _warn,
                                            rotation=preview_rotation)
            except Exception as exc:
                _warn(f"无法启动微信视频显示：{exc}")
        _info(f"接收视频 → {video_recv_path}")

    _stream_stop.clear()

    def connect_cb(error, hconn, user_data):
        global _video_thread
        global _active_hconn, _connect_timer, _whip_connect_timer
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value if hconn else None
        with _state_lock:
            is_current = (
                _session_generation == generation
                and _session_state == "CONNECTING"
            )
            _connect_cb_refs.pop(generation, None)
            whip_timer = None
            if is_current:
                whip_timer, _whip_connect_timer = _whip_connect_timer, None
        if whip_timer is not None:
            whip_timer.cancel()
        if not is_current:
            if error == 0 and hconn_val is not None:
                _log(f"忽略过期 WHIP 连接回调 hconn={hconn_val:#x}，主动断开")
                _disconnect_stale_after_callback(hconn_val, media_end)
            else:
                media_end.mark_handle_closed()
            return

        if error != 0 or hconn_val is None:
            media_end.mark_handle_closed()
            detail = (
                f"rc={error} ({sdk.TiRtcGetErrorStr(error).decode()})"
                if error != 0
                else "连接成功回调未返回 hconn"
            )
            _err(f"TiRtcWhipConnect 连接回调失败: {detail}")
            with _state_lock:
                if (
                    _session_generation != generation
                    or _session_state != "CONNECTING"
                ):
                    return
                _reset_session_state_locked()
            _close_receive_files()
            media_end.mark_media_stopped()
            if _session_end_callback:
                _session_end_callback()
            return

        if not process_tirtc_runtime.bind_active_connection(
            ServiceKind.VOIP, hconn_val
        ):
            _warn(
                f"WHIP 连接完成时 VoIP 会话已切换 "
                f"hconn={hconn_val:#x}，丢弃连接")
            with _state_lock:
                owns_media = (
                    _session_generation == generation
                    and _session_state == "CONNECTING"
                )
                if owns_media:
                    _reset_session_state_locked()
            if owns_media:
                _close_receive_files()
                media_end.mark_media_stopped()
            _disconnect_stale_after_callback(hconn_val, media_end)
            return

        with _state_lock:
            if (
                _session_generation != generation
                or _session_state != "CONNECTING"
            ):
                stale_success = True
                cancel_after_connect = False
            else:
                stale_success = False
                cancel_after_connect = _cancel_on_connect
                _active_hconn = hconn_val
                if is_camera_source(selected_video_file) and not cancel_after_connect:
                    _video_thread = threading.Thread(
                        target=_video_stream_worker, args=(hconn_val, selected_video_file),
                        kwargs={"prewarm": True}, daemon=True, name="voip-camera-prewarm")
                    _video_thread.start()
            if not stale_success and not cancel_after_connect:
                _connect_timer = threading.Timer(
                    CONNECT_ACK_TIMEOUT_SEC, _on_connect_ack_timeout, args=(hconn_val,)
                )
                _connect_timer.daemon = True
                _connect_timer.start()
        if stale_success:
            _log(f"WHIP 连接完成时会话已结束 hconn={hconn_val:#x}，主动断开")
            _disconnect_stale_after_callback(hconn_val, media_end)
            return

        if cancel_after_connect:
            _info(f"WHIP 连接成功 hconn={hconn_val:#x}，本次会话用于取消外呼，立即发送 0x2001 挂断")
        else:
            _info(f"WHIP 连接成功 hconn={hconn_val:#x}，等待平台下发 cmdw=0x2000 后再启动音视频线程")

        if cancel_after_connect:
            def stop_cancelled_session():
                # 显式取消会先把低层状态置为 IDLE，随后到达的 disconnected
                # 回调不会再触发生命周期通知，因此这里负责让协调器恢复推流。
                if _stop_session(
                    send_hangup=True, expected_generation=generation,
                    expected_hconn=hconn_val,
                ) and _session_end_callback:
                    _session_end_callback()

            _callback_guard.defer(
                stop_cancelled_session,
                name="voip-cancel-on-connect",
            )

    _connect_cb_ref = ConnectCB(_tracked_callback(connect_cb))
    with _state_lock:
        _connect_cb_refs[generation] = _connect_cb_ref
    _log_whip_connect_params(peer_id, token)
    rc = sdk.TiRtcWhipConnect(peer_id.encode(), token.encode(), _connect_cb_ref, None)
    if rc != 0:
        _err(f"TiRtcWhipConnect 调用失败: rc={rc} ({sdk.TiRtcGetErrorStr(rc).decode()})")
        with _state_lock:
            _connect_cb_refs.pop(generation, None)
            still_current = (
                _session_generation == generation
                and _session_state == "CONNECTING"
            )
            if still_current:
                _reset_session_state_locked()
        if still_current:
            _cancel_connect_timer()
            _close_receive_files()
        raise RuntimeError(
            f"TiRtcWhipConnect 调用失败: rc={rc} "
            f"({sdk.TiRtcGetErrorStr(rc).decode()})"
        )
    with _state_lock:
        if (_session_generation == generation
                and _session_state == "CONNECTING"
                and _active_hconn is None):
            _whip_connect_timer = threading.Timer(
                WHIP_CONNECT_TIMEOUT_SEC,
                _on_whip_connect_timeout,
                args=(generation,),
            )
            _whip_connect_timer.daemon = True
            whip_timer = _whip_connect_timer
        else:
            whip_timer = None
    if whip_timer is not None:
        whip_timer.start()
    return media_end


def stop_session() -> None:
    _stop_session(send_hangup=True)


def _stop_session(*, send_hangup: bool, expected_hconn: int | None = None,
                  expected_generation: int | None = None,
                  expected_state: str | None = None) -> bool:
    global _session_state, _active_hconn
    with _state_lock:
        if (_session_state in ("IDLE", "DISCONNECTING")
                or (expected_hconn is not None and _active_hconn != expected_hconn)
                or (expected_generation is not None and _session_generation != expected_generation)
                or (expected_state is not None and _session_state != expected_state)):
            return False
        # Claim teardown before an SDK callback can repeat it.
        hconn_val = _active_hconn
        media_end = _media_end
        _active_hconn = None
        _session_state = "DISCONNECTING"
        audio_thread, video_thread = _stream_thread, _video_thread
        _stream_stop.set()
        _media_ready.notify_all()

    _cancel_connect_timer()
    # Disconnect invalidates the handle before the SDK notifies on_disconnected.
    join_worker_before_uninit(audio_thread, _warn, "VoIP 音频推流")
    join_worker_before_uninit(video_thread, _warn, "VoIP 视频推流")

    with _media_control_lock:
        if hconn_val is not None:
            conn = ctypes.c_void_p(hconn_val)
            if send_hangup:
                _log(f"发送挂断信令 0x2001 hconn={hconn_val:#x}")
                command = b'{"reason":0}'
                sdk.TiRtcSendCommand(conn, 0x2001, command, len(command))
            if media_end is None:
                rc = sdk.TiRtcDisconnect(conn)
            else:
                rc = process_tirtc_runtime.disconnect_with_release(
                    hconn_val, media_end.mark_handle_closed)
            if rc != 0:
                _err(f"TiRtcDisconnect 失败 hconn={hconn_val:#x} rc={rc} ({sdk.TiRtcGetErrorStr(rc).decode()})，未确认房间结束")

    _close_receive_files()
    with _state_lock:
        _reset_session_state_locked()
    if media_end is not None:
        media_end.mark_media_stopped()
    _info("stop_session 完成")
    return True


def _on_reject_response(body, _user_data):
    # Keep one process-lifetime callback alive for every SDK request.
    if body:
        _log("微信拒接请求已返回")


_reject_response_cb = ServiceReqCB(_tracked_callback(_on_reject_response))


def reject_session(
    wx_app_id: str,
    wx_model_id: str,
    wx_session_token: str,
    wx_room_id: str,
    wx_payload: str,
    hangup_reason: int,
) -> None:
    body = json.dumps({
        "wx_app_id":        wx_app_id,
        "wx_model_id":      wx_model_id,
        "wx_session_token": wx_session_token,
        "wx_room_id":       wx_room_id,
        "wx_payload":       wx_payload or "",
        "hangup_reason":    hangup_reason,
    })
    _info(f"拒接微信来电 reason={hangup_reason}")

    rc = sdk.TiRtcServiceRequest(
        b"/v1/wxvoip/reject",
        body.encode(),
        None,
        _reject_response_cb,
        None,
    )
    if rc != 0:
        _err(f"TiRtcServiceRequest(reject) 返回 {rc}")


def _video_rotation(name: str, default: int) -> int:
    value = os.getenv(name, str(default)).strip()
    if value in ("0", "90", "180", "270"):
        return int(value)
    _warn(f"{name} 仅支持 0/90/180/270，已回退为 {default}")
    return default


def _uplink_pixel_rotation() -> int:
    return _video_rotation("VOIP_UPLINK_PIXEL_ROTATION", 0)


def build_profile(with_video: bool | None = None, *, up_video_format: str | None = None,
                  down_video_format: str | None = None,
                  down_audio_format: str | None = None,
                  video_source: str | None = None) -> dict:
    """生成 /v1/device/profile 中的 voip 场景快照。"""
    camera_rotation = _video_rotation("VOIP_CAMERA_ROTATION", 270)
    try:
        down_video_rotation = int(os.getenv("VOIP_DOWN_VIDEO_ROTATION", "0"))
    except ValueError:
        down_video_rotation = 0
    if down_video_rotation not in (0, 1, 2):
        _warn("VOIP_DOWN_VIDEO_ROTATION 仅支持 0/1/2，已回退为 0")
        down_video_rotation = 0
    selected_source = _video_file_path if video_source is None else video_source
    selected_has_video = bool(selected_source) if with_video is None else bool(with_video)
    camera = selected_has_video and is_camera_source(selected_source)
    width, height = WECHAT_CAMERA.frame_size(_uplink_pixel_rotation() if camera else 0)
    aspect_ratio = width / height
    if not camera:
        try:
            override = float(os.getenv("VOIP_ASPECT_RATIO", str(aspect_ratio)))
        except ValueError:
            override = aspect_ratio
        if math.isfinite(override) and override > 0:
            aspect_ratio = override
        else:
            _warn("VOIP_ASPECT_RATIO 必须大于 0，已回退为 4/3")
    object_fit = os.getenv("VOIP_OBJECT_FIT", "").strip().lower() or "contain"
    if object_fit not in ("fill", "contain"):
        _warn("VOIP_OBJECT_FIT 仅支持 fill/contain，已回退为 contain")
        object_fit = "contain"

    def env_dimension(name: str, default: int) -> int:
        try:
            value = int(os.getenv(name, str(default)))
        except ValueError:
            value = default
        if value <= 0:
            _warn(f"{name} 必须是正整数，已回退为 {default}")
            return default
        return value

    def env_bool(name: str) -> bool:
        value = os.getenv(name, "false").strip().lower()
        if value in ("1", "true", "yes", "on"):
            return True
        if value not in ("0", "false", "no", "off"):
            _warn(f"{name} 必须是 true/false，已回退为 false")
        return False

    selected_up_video = up_video_format or _up_video_format
    selected_down_video = down_video_format or _down_video_format
    selected_down_audio = down_audio_format or _down_audio_format
    profile = {
        "screen_width": env_dimension("VOIP_SCREEN_WIDTH", 1280) if selected_has_video else 1,
        "screen_height": env_dimension("VOIP_SCREEN_HEIGHT", 720) if selected_has_video else 1,
        "camera_rotation": camera_rotation,
        "aspect_ratio": aspect_ratio,
        "object_fit": object_fit,
        "hor_mirror": env_bool("VOIP_HOR_MIRROR"),
        "vert_mirror": env_bool("VOIP_VERT_MIRROR"),
        "audio_rate": AUDIO_FORMATS[selected_down_audio].sample_rate,
        "audio_channels": 1,
        "up_video_mt": VIDEO_FORMATS[selected_up_video].codec if selected_has_video else "none",
        "down_video_mt": VIDEO_FORMATS[selected_down_video].codec if selected_has_video else "none",
        "down_audio_mt": AUDIO_FORMATS[selected_down_audio].codec,
        "video_res_mode": os.getenv("VOIP_VIDEO_RES_MODE", "auto").strip().lower(),
        "calling_timeout_sec": 30,
    }
    if profile["video_res_mode"] not in ("auto", "fit_screen", "fill_screen"):
        _warn("VOIP_VIDEO_RES_MODE 仅支持 auto/fit_screen/fill_screen，已回退为 auto")
        profile["video_res_mode"] = "auto"
    if selected_has_video and down_video_rotation != 0:
        profile["down_video_rotation"] = down_video_rotation
    return profile


def refresh_contacts(voip_server: str, mqtt_token: str,
                   with_video: bool | None = None,
                   contacts_error_none: bool = False) -> list | None:
    """兼容函数：Profile 已统一上报，此处只刷新微信 VoIP 联系人。"""
    del with_video
    headers = {"Authorization": f"Bearer {mqtt_token}",
               "Content-Type": "application/json"}
    try:
        r = http_trace.request("GET", f"{voip_server}/v1/voip/device/contacts",
                               headers=headers, timeout=10)
        resp = r.json() if r.headers.get("Content-Type", "").startswith("application/json") else {}
        if r.status_code == 200 and resp.get("code", -1) == 0:
            auth_list = resp.get("data", {}).get("contacts", [])
            _info(f"授权用户列表（共 {len(auth_list)} 条）")
            return auth_list
        message = resp.get("msg") or "<响应体已省略>"
        _warn(f"拉取授权列表失败（code={resp.get('code', r.status_code)}）: {message}")
    except requests.RequestException as e:
        _warn(f"拉取授权列表异常: {e}")
    return None if contacts_error_none else []
