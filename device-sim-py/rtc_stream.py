#!/usr/bin/env python3
from __future__ import annotations
"""rtc_stream.py — TiRTC 音视频推流（被动接受连接模式）

接口约定：
  runtime_callbacks()
  start_service(media_factory)
  stop_service()
  is_active() -> bool
  get_state() -> str   # "IDLE" | "IN_CALL"

对讲功能（H5 按住说话 → stream 14 → 设备端接收）：
  configure_talkback(enabled=True, recv_dir="./received", device_id="xxx",
                     playback=True)
  在 start_service() 之前调用；音频保存到 received_audio.raw，playback=True
  时同时解码并送入 Windows 扬声器。
"""

import ctypes
import os
import sys
import threading
import time

from dataclasses import dataclass
from typing import Callable
from callback_work_queue import CallbackWorkQueue
from hardware_control import HardwareControlManager
import media_diag
from media_source import MediaSource, VIDEO_FRAME_MS
from sdk_callback_guard import SdkCallbackGuard, join_worker_before_uninit
import tirtc_sdk as sdk
from tirtc_sdk import (
    TIRTCFRAMEINFO, TIRTCCALLBACKS,
    OnEventCB, OnConnAcceptCB, OnConnErrCB, OnDisconnCB,
    OnAudioCB, OnVideoCB, OnMsgCB, OnCmdCB, OnKeyFrameCB,
    OnSubVideoCB, OnUnsubVideoCB, OnSubAudioCB, OnUnsubAudioCB,
    OnUpdateBitrateCB,
    TIRTC_EVENT_SYS_STARTED, TIRTC_EVENT_SYS_STOPPED,
    TIRTC_OPT_SERVICE_ENDPOINT, TIRTC_OPT_MAX_SEND_BUFFER,
    TIRTC_OPT_DEVICE_SECRET_KEY,
    AUDIO_STREAM_ID, VIDEO_STREAM_ID,
    TIRTC_CMD_HARDWARE_CONTROL, TIRTC_CMD_HARDWARE_CONTROL_RECEIPT,
    TIRTC_AUDIO_ALAW, TIRTC_AUDIO_PCM,
    TIRTC_AUDIOSAMPLE_8K16B1C, TIRTC_AUDIOSAMPLE_16K16B1C,
    TIRTC_AUDIOSAMPLE_8K16B2C, TIRTC_AUDIOSAMPLE_16K16B2C,
    TIRTC_FRAME_FLAG_KEY_FRAME,
    CONN_FATAL_ERRORS,
    TIRTC_E_BUSY, TIRTC_E_INVALID_HANDLE, TIRTC_E_CONN_CLOSED,
)

# H5 对讲 stream_id（与 Web SDK TiRtcAudioInput streamId 一致）
TALKBACK_STREAM_ID = 14
TALKBACK_VIDEO_STREAM_ID = 15
MAX_STREAM_CONNECTIONS = sdk.TIRTC_REFERENCE_MAX_CONNECTIONS
_BUSY_KEYFRAME_BACKOFF_MS = 250
_AUDIO_MAX_CONSECUTIVE_ERRORS = 10
_MIC_IDLE_RELEASE_SEC = 1.5
_VIEWER_IDLE_RELEASE_SEC = 3.0
_TALKBACK_WARN_INTERVAL_SEC = 5.0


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


@dataclass
class _StreamConnection:
    pending: bool = True
    send_audio_subscribed: bool = False
    send_video_subscribed: bool = False
    talkback_subscribed: bool = False
    talkback_video_subscribed: bool = False
    video_waiting_for_key_frame: bool = False
    busy_recovery_pending: bool = False
    busy_until_ms: int = 0
    received_video_subscription: bool = False
    consecutive_send_failures: int = 0
    bitrate_params_configured: bool = False
    estimated_bitrate_bps: int = 0
    closed: bool = False

# ── 模块状态 ──────────────────────────────────────────────────────────────────
_state_lock   = threading.Lock()
_activation_lock = threading.Lock()
_send_lock = threading.Lock()
_stop_event   = threading.Event()
_connections: dict[int, _StreamConnection] = {}
_active_thread: threading.Thread | None = None
_active_source: MediaSource | None = None
_force_key_frame = threading.Event()
_live_video = False
_force_key_lock = threading.Lock()
_media_factory: "Callable[[], MediaSource] | None" = None

# 保持对回调对象的引用，防止 GC
_cbs_ref: TIRTCCALLBACKS | None = None
_service_active = False
_callback_guard = SdkCallbackGuard()

# 对讲录音
from audio_recorder import AudioRecorder
_talkback_recorder: AudioRecorder | None = None
_talkback_work: CallbackWorkQueue | None = None
_talkback_speaker = None
_talkback_warn_last: dict[tuple[str, int], float] = {}

# P2P 硬件控制（0x00018004 / 0x00018005）
_control_work: CallbackWorkQueue | None = None

_LOG_LEVEL = 10  # debug=10 info=20 warn=30 error=40

def set_log_level(level: str) -> None:
    global _LOG_LEVEL
    _LOG_LEVEL = {"debug": 10, "info": 20, "warn": 30, "error": 40, "off": 100}.get(level.lower(), 10)


def configure_talkback(enabled: bool = False, recv_dir: str = "",
                       device_id: str = "", playback: bool = False):
    """配置 H5 录音和播放，返回可共享给麦克风采集的 AEC。"""
    global _talkback_recorder, _talkback_speaker
    _close_talkback_playback()
    _talkback_warn_last.clear()
    if enabled:
        _talkback_recorder = AudioRecorder(
            recv_dir, device_id, "received_audio.raw", _info, _warn)
        _info(f"对讲录音已启用: stream={TALKBACK_STREAM_ID} dir={recv_dir} device={device_id}")
    else:
        _talkback_recorder = None
    if playback:
        try:
            from audio_device import SpeakerPlayback, select_speaker
            from rtc_aec import create_desktop_aec
            speaker_device = select_speaker()
            _talkback_speaker = SpeakerPlayback(speaker_device)
            _talkback_speaker.echo = create_desktop_aec(_info, _warn)
            _info(f"Web 对讲扬声器播放已启用: device={speaker_device}")
            return _talkback_speaker.echo
        except Exception as exc:
            _talkback_speaker = None
            _warn(f"Web 对讲扬声器不可用，将仅保存录音: {exc}")


def _close_talkback_playback() -> None:
    global _talkback_speaker
    if _talkback_speaker is None:
        return
    speaker = _talkback_speaker
    _talkback_speaker = None
    speaker.close()
    echo = getattr(speaker, "echo", None)
    if echo is not None:
        echo.close()


def _open_talkback_file() -> None:
    _talkback_warn_last.clear()
    if _talkback_recorder is None or _talkback_recorder.is_open:
        return
    path = _talkback_recorder.open()
    _info(f"对讲录音文件已创建: {path}")


def _close_talkback_file() -> None:
    if _talkback_work is not None:
        _talkback_work.drain()
    if _talkback_recorder is None or not _talkback_recorder.is_open:
        return
    _talkback_recorder.close()
    _info(f"对讲录音已保存，共 {_talkback_recorder.frame_count} 帧")


def _flush_talkback_playback_if_unused() -> None:
    """Drop stale playback only when no viewer can still send talkback."""
    with _state_lock:
        in_use = any(
            not connection.pending and connection.talkback_subscribed
            for connection in _connections.values()
        )
        if in_use:
            return
        speaker = _talkback_speaker
        if speaker is not None:
            flush = getattr(speaker, "flush", None)
            if callable(flush):
                flush()


def _schedule_flush_talkback_if_unused() -> None:
    try:
        _callback_guard.defer(
            _flush_talkback_playback_if_unused,
            name="stream-talkback-idle",
        )
    except RuntimeError:
        pass

import datetime as _dt

def _ts() -> str:
    return _dt.datetime.now().strftime("%H:%M:%S.%f")[:-3]

def _log(msg):
    if _LOG_LEVEL <= 10:
        print(f"{_ts()} \033[0;36m[rtc_stream]\033[0m {msg}", flush=True)
def _info(msg):
    if _LOG_LEVEL <= 20:
        print(f"{_ts()} \033[0;32m[rtc_stream]\033[0m {msg}", flush=True)
def _warn(msg):
    if _LOG_LEVEL <= 30:
        print(f"{_ts()} \033[1;33m[rtc_stream]\033[0m {msg}", flush=True)
def _err(msg):
    if _LOG_LEVEL <= 40:
        print(f"{_ts()} \033[0;31m[rtc_stream]\033[0m {msg}", file=sys.stderr, flush=True)

def _sdk_err(fn_name, rc):
    _err(f"{fn_name} failed: rc={rc} ({sdk.TiRtcGetErrorStr(rc).decode()})")


def _send_hardware_control_receipt(hconn_val: int, payload: bytes) -> int:
    with _send_lock:
        with _state_lock:
            connection = _connections.get(hconn_val)
            if not _service_active or connection is None or connection.closed:
                return TIRTC_E_INVALID_HANDLE
        return int(
            sdk.TiRtcSendCommand(
                ctypes.c_void_p(hconn_val),
                TIRTC_CMD_HARDWARE_CONTROL_RECEIPT,
                payload,
                len(payload),
            )
        )


_hardware_control = HardwareControlManager(
    send_receipt=_send_hardware_control_receipt,
    log_info=lambda msg: _info(msg),
    log_warn=lambda msg: _warn(msg),
    log_debug=lambda msg: _log(msg),
)


def _process_hardware_control_item(item) -> None:
    hconn_val, expected_connection, raw = item
    with _state_lock:
        current = (
            _service_active
            and _connections.get(hconn_val) is expected_connection
            and not expected_connection.closed
        )
    if not current:
        return
    _hardware_control.handle_command(
        hconn_val,
        raw,
        is_closed=lambda: expected_connection.closed or not _service_active,
    )


def _request_key_frame() -> None:
    with _force_key_lock:
        _force_key_frame.set()
    media_diag.record_keyframe_request()


def _stream_diag_live() -> tuple[int, int]:
    """Return (active_viewer_count, max_send_buffer_used_bytes) for media-diag."""
    with _state_lock:
        active_conns = tuple(
            hconn_val for hconn_val, conn in _connections.items()
            if not conn.pending
        )
    fn = getattr(sdk, "TiRtcGetSendBufferUsed", None)
    max_used = 0
    if callable(fn):
        for hconn_val in active_conns:
            try:
                used = int(fn(ctypes.c_void_p(hconn_val)))
                if used > max_used:
                    max_used = used
            except Exception:
                pass
    return len(active_conns), max_used


media_diag.register_stream_live_provider(_stream_diag_live)


def _take_key_frame_request() -> bool:
    with _force_key_lock:
        requested = _force_key_frame.is_set()
        _force_key_frame.clear()
        return requested


def _schedule_disconnect_after_callback(hconn_val: int) -> None:
    """避免从 SDK 回调内部重入 Disconnect。"""
    def disconnect():
        with _send_lock:
            rc = sdk.TiRtcDisconnect(ctypes.c_void_p(hconn_val))
        if rc != 0:
            _sdk_err("TiRtcDisconnect", rc)

    _callback_guard.defer(
        disconnect, name="stream-callback-disconnect")


def _configure_connection_video_bitrate(hconn_val: int, source: MediaSource | None) -> None:
    """Apply TiRTC SDK video bitrate params for live video streams (off SDK callback thread)."""
    if source is None:
        return
    bounds_fn = getattr(source, "video_bitrate_bounds", None)
    bounds = bounds_fn() if callable(bounds_fn) else None
    if not (isinstance(bounds, tuple) and len(bounds) == 3):
        return
    with _state_lock:
        connection = _connections.get(hconn_val)
        if connection is None or connection.pending or connection.bitrate_params_configured:
            return
        connection.bitrate_params_configured = True
    min_bps, max_bps, start_bps = bounds
    from tirtc_runtime import process_tirtc_runtime
    process_tirtc_runtime.configure_video_bitrate(
        ctypes.c_void_p(hconn_val),
        VIDEO_STREAM_ID,
        min_bps,
        max_bps,
        start_bps,
    )


def _apply_effective_bitrate_unlocked() -> None:
    """Forward the bottleneck viewer's BWE target to the active live video source."""
    with _state_lock:
        source = _active_source
        estimates = [
            conn.estimated_bitrate_bps
            for conn in _connections.values()
            if not conn.pending and conn.estimated_bitrate_bps > 0
        ]
    if source is None:
        return
    updater = getattr(source, "update_video_bitrate", None)
    if not callable(updater):
        return
    if estimates:
        updater(min(estimates))
        return
    bounds_fn = getattr(source, "video_bitrate_bounds", None)
    bounds = bounds_fn() if callable(bounds_fn) else None
    if isinstance(bounds, tuple) and len(bounds) == 3 and bounds[2] > 0:
        updater(int(bounds[2]))


def _activate_connection_after_callback(hconn_val: int) -> None:
    """Activate one bounded viewer without replacing existing viewers."""
    global _active_thread, _active_source
    with _activation_lock:
        with _state_lock:
            connection = _connections.get(hconn_val)
            valid = (_service_active and _media_factory is not None and
                     connection is not None and connection.pending)
            need_worker = _active_thread is None
        if not valid:
            return

        source = None
        if need_worker:
            try:
                source = _media_factory()
            except BaseException as exc:
                _err(f"创建媒体源失败 hconn={hconn_val:#x}: {exc}")
                with _state_lock:
                    connection = _connections.pop(hconn_val, None)
                    if connection is not None:
                        connection.closed = True
                if connection is not None:
                    _hardware_control.on_disconnect(hconn_val)
                    with _send_lock:
                        sdk.TiRtcDisconnect(ctypes.c_void_p(hconn_val))
                return

        with _state_lock:
            connection = _connections.get(hconn_val)
            if not _service_active or connection is None or not connection.pending:
                current = False
            else:
                connection.pending = False
                current = True
                if need_worker:
                    _stop_event.clear()
                    _active_source = source
                    thread = threading.Thread(
                        target=_stream_worker,
                        args=(source,),
                        daemon=True,
                        name="tirtc-stream",
                    )
                    # Start while holding the state lock so stop_service cannot
                    # observe an unstarted Thread object.
                    thread.start()
                    _active_thread = thread
            active_source = _active_source
        if not current:
            if source is not None:
                source.close()
            return

        hconn = ctypes.c_void_p(hconn_val)
        audio_rc = sdk.TiRtcSubscribeAudio(hconn, TALKBACK_STREAM_ID)
        video_rc = sdk.TiRtcSubscribeVideo(hconn, TALKBACK_VIDEO_STREAM_ID)
        audio_subscribed = audio_rc >= 0
        video_subscribed = video_rc >= 0
        with _state_lock:
            connection = _connections.get(hconn_val)
            current = (_service_active and connection is not None and
                       not connection.pending)
            already_receiving_audio = any(
                item.talkback_subscribed
                for key, item in _connections.items() if key != hconn_val)
            if current:
                if audio_subscribed and not already_receiving_audio:
                    speaker = _talkback_speaker
                    flush = getattr(speaker, "flush", None)
                    if callable(flush):
                        flush()
                connection.talkback_subscribed = audio_subscribed
                connection.talkback_video_subscribed = video_subscribed
            active_count = sum(not item.pending for item in _connections.values())
        if not current:
            return
        if audio_subscribed and not already_receiving_audio:
            _open_talkback_file()
        if not audio_subscribed:
            _warn(f"订阅客户端对讲音频失败 rc={audio_rc}")
        if not video_subscribed:
            _warn(f"订阅客户端下行视频失败 rc={video_rc}")
        _configure_connection_video_bitrate(hconn_val, active_source)
        _info(
            f"实时流连接已建立 hconn={hconn_val:#x} "
            f"viewers={active_count}/{MAX_STREAM_CONNECTIONS}"
        )


def runtime_callbacks() -> TIRTCCALLBACKS:
    global _cbs_ref
    if _cbs_ref is None:
        _cbs_ref = _build_callbacks()
    return _cbs_ref


def callback_guard() -> SdkCallbackGuard:
    return _callback_guard


def start_service(
    media_factory: "Callable[[], MediaSource]",
) -> None:
    global _media_factory, _service_active, _talkback_work, _control_work

    if _service_active:
        return

    _media_factory = media_factory
    if _talkback_work is None:
        _talkback_work = CallbackWorkQueue(
            "stream-talkback",
            _process_talkback_item,
            _warn,
        )
    _talkback_work.start()
    if _control_work is None:
        _control_work = CallbackWorkQueue(
            "stream-hw-control",
            _process_hardware_control_item,
            _warn,
        )
    _control_work.start()
    _stop_event.clear()
    media_diag.register_stream_live_provider(_stream_diag_live)
    _service_active = True
    _info("实时流业务已就绪，等待客户端连接")


def stop_service() -> None:
    global _service_active, _active_thread, _talkback_work, _control_work
    with _activation_lock:
        if not _service_active:
            _hardware_control.close()
            _close_talkback_playback()
            return
        _service_active = False
        with _state_lock:
            _stop_event.set()
            connections = tuple(_connections)
            for conn in _connections.values():
                conn.closed = True
            _connections.clear()
            _active_thread_local = _active_thread
            _active_thread = None

    join_worker_before_uninit(_active_thread_local, _warn, "实时音视频推流")
    for hconn_val in connections:
        sdk.TiRtcDisconnect(ctypes.c_void_p(hconn_val))

    _callback_guard.wait_for_all()
    if _control_work is not None:
        _control_work.stop(discard_pending=True)
    _hardware_control.close()
    _close_talkback_file()
    if _talkback_work is not None:
        _talkback_work.stop()
    _close_talkback_playback()
    _talkback_warn_last.clear()
    _info("实时流业务已停止")


def is_active() -> bool:
    return _service_active


def get_state() -> str:
    with _state_lock:
        return "IN_CALL" if any(
            not connection.pending for connection in _connections.values()
        ) else "IDLE"


# ── 推流线程 ──────────────────────────────────────────────────────────────────
def _now_ms() -> int:
    return int(time.monotonic() * 1000)


def _video_frame_ms(source: MediaSource) -> float:
    getter = getattr(source, "video_fps", None)
    fps = getter() if callable(getter) else getter
    if isinstance(fps, (int, float)) and not isinstance(fps, bool) and fps > 0:
        return 1000.0 / float(fps)
    return VIDEO_FRAME_MS


def _video_catchup_limit_ms(frame_ms: float) -> float:
    return max(200.0, 4.0 * frame_ms)


def _stream_worker(source: MediaSource) -> None:
    global _active_thread, _active_source, _live_video
    with _state_lock:
        _active_source = source
    _live_video = getattr(source, "live_video", False) is True
    live_audio = getattr(source, "live_audio", False) is True
    _log("共享推流线程启动")

    has_video = source.has_video()
    video_frame_ms = _video_frame_ms(source)
    video_catchup_limit_ms = _video_catchup_limit_ms(video_frame_ms)
    decoupled_audio = live_audio and has_video
    audio_pts_ms  = 0.0
    video_pts_ms  = 0.0 if has_video else float("inf")
    first_video   = True
    wall_start_ms = _now_ms()
    audio_was_enabled = False
    video_was_enabled = False
    audio_stop = threading.Event()
    audio_thread: threading.Thread | None = None

    def _send_to_targets(targets, fi, buf, is_video: bool,
                         is_key_frame: bool = False,
                         elapsed_ms: int = 0) -> int:
        sent_ok = 0
        for hconn_val in targets:
            with _send_lock:
                with _state_lock:
                    connection = _connections.get(hconn_val)
                    unavailable = connection is None or connection.pending
                    if is_video:
                        unavailable = (
                            unavailable or
                            not connection.send_video_subscribed or
                            (connection.video_waiting_for_key_frame and
                             not is_key_frame)
                        )
                    else:
                        unavailable = (
                            unavailable or
                            not connection.send_audio_subscribed
                        )
                if unavailable:
                    continue
                hconn = ctypes.c_void_p(hconn_val)
                rc = (sdk.TiRtcSendVideoStream(hconn, ctypes.byref(fi), buf)
                      if is_video else
                      sdk.TiRtcSendAudioStream(hconn, ctypes.byref(fi), buf))
            disconnect = rc in CONN_FATAL_ERRORS
            with _state_lock:
                connection = _connections.get(hconn_val)
                if connection is None or connection.pending:
                    continue
                if rc >= 0:
                    sent_ok += 1
                    connection.consecutive_send_failures = 0
                    if is_video and is_key_frame:
                        if connection.video_waiting_for_key_frame:
                            _info(f"H5 关键帧已发送 hconn={hconn_val:#x} stream={fi.stream_id} bytes={fi.length}")
                        connection.video_waiting_for_key_frame = False
                        connection.busy_recovery_pending = False
                        connection.busy_until_ms = 0
                elif rc not in (
                        TIRTC_E_BUSY, TIRTC_E_INVALID_HANDLE,
                        TIRTC_E_CONN_CLOSED) and not disconnect:
                    connection.consecutive_send_failures += 1
                    disconnect = connection.consecutive_send_failures >= 3
            if rc == TIRTC_E_BUSY:
                media_diag.record_send_busy()
            if rc == TIRTC_E_BUSY and is_video:
                with _state_lock:
                    connection = _connections.get(hconn_val)
                    if connection is not None:
                        connection.video_waiting_for_key_frame = True
                        connection.busy_recovery_pending = True
                        connection.busy_until_ms = elapsed_ms + _BUSY_KEYFRAME_BACKOFF_MS
            elif rc < 0 and rc not in (
                    TIRTC_E_BUSY, TIRTC_E_INVALID_HANDLE,
                    TIRTC_E_CONN_CLOSED) and not disconnect:
                _err(
                    f"Send{'Video' if is_video else 'Audio'}Stream "
                    f"hconn={hconn_val:#x} rc={rc}: "
                    f"{sdk.TiRtcGetErrorStr(rc).decode()}"
                )
            if disconnect:
                _warn(f"单个实时流连接发送失败，断开 hconn={hconn_val:#x}")
                with _state_lock:
                    connection = _connections.pop(hconn_val, None)
                    if connection is not None:
                        connection.closed = True
                if connection is not None:
                    _hardware_control.on_disconnect(hconn_val)
                    if connection.estimated_bitrate_bps > 0:
                        _apply_effective_bitrate_unlocked()
                    _schedule_flush_talkback_if_unused()
                    with _send_lock:
                        sdk.TiRtcDisconnect(hconn)
        return sent_ok

    def _maybe_request_busy_key_frame(targets, elapsed_ms: int) -> None:
        candidates = []
        with _state_lock:
            video_subscribers = sum(
                not item.pending and item.send_video_subscribed
                for item in _connections.values()
            )
            if not (video_subscribers == 1 or _live_video):
                return
            for hconn_val in targets:
                connection = _connections.get(hconn_val)
                if (connection is not None and not connection.pending
                        and connection.busy_recovery_pending
                        and elapsed_ms >= connection.busy_until_ms):
                    candidates.append(hconn_val)
        ready = [hconn_val for hconn_val in candidates if _send_buffer_ready(hconn_val)]
        if not ready:
            return
        should_request = False
        with _state_lock:
            for hconn_val in ready:
                connection = _connections.get(hconn_val)
                if connection is not None and connection.busy_recovery_pending:
                    connection.busy_recovery_pending = False
                    should_request = True
        if should_request:
            _request_key_frame()

    def _send_audio(targets, pts_ms: float | None = None, *,
                    live_clock: bool = False) -> "tuple[bool, float]":
        nonlocal audio_pts_ms
        packet = source.next_audio_packet()
        if packet is None:
            return False, (audio_pts_ms if pts_ms is None else pts_ms)
        if _stop_event.is_set() or audio_stop.is_set():
            return False, (audio_pts_ms if pts_ms is None else pts_ms)
        pkt, duration_ms = packet
        audio_format = source.get_audio_format()
        if live_clock:
            elapsed = max(0, _now_ms() - wall_start_ms)
            prev_pts = audio_pts_ms if pts_ms is None else pts_ms
            current_pts = float(elapsed) if prev_pts < 0 or elapsed > prev_pts else prev_pts + duration_ms
        else:
            current_pts = audio_pts_ms if pts_ms is None else pts_ms

        fi = TIRTCFRAMEINFO()
        fi.stream_id = AUDIO_STREAM_ID
        fi.media     = audio_format.media
        fi.flags     = audio_format.flags
        fi.reserved  = 0
        fi.ts        = int(current_pts) & 0xFFFFFFFF
        fi.length    = len(pkt)

        buf = (ctypes.c_uint8 * len(pkt)).from_buffer_copy(pkt)
        _send_to_targets(targets, fi, buf, False)
        next_pts = current_pts if live_clock else current_pts + duration_ms
        if pts_ms is None:
            audio_pts_ms = next_pts
        return True, next_pts

    def _release_source_mic() -> None:
        release_fn = getattr(source, "release_mic", None)
        if callable(release_fn):
            try:
                release_fn()
            except Exception as exc:
                _warn(f"空闲释放麦克风失败: {exc}")

    def _audio_worker() -> None:
        last_audio_pts_ms = -1.0
        consecutive_errors = 0
        mic_active = False
        mic_idle_since: float | None = None
        while not (_stop_event.is_set() or audio_stop.is_set()):
            with _state_lock:
                audio_targets = tuple(
                    hconn_val for hconn_val, connection in _connections.items()
                    if not connection.pending and
                    connection.send_audio_subscribed
                )
            if not audio_targets:
                if mic_active:
                    now = time.monotonic()
                    if mic_idle_since is None:
                        mic_idle_since = now
                    elif now - mic_idle_since >= _MIC_IDLE_RELEASE_SEC:
                        _release_source_mic()
                        mic_active = False
                        mic_idle_since = None
                poll_sec = min(0.01, max(0.002, _MIC_IDLE_RELEASE_SEC / 4.0))
                audio_stop.wait(poll_sec)
                continue
            mic_idle_since = None
            mic_active = True
            try:
                ok, last_audio_pts_ms = _send_audio(
                    audio_targets, last_audio_pts_ms, live_clock=True
                )
                if not ok:
                    break
                consecutive_errors = 0
            except Exception as exc:
                consecutive_errors += 1
                _err(f"上行音频采集发送异常 ({consecutive_errors}): {exc}")
                if _stop_event.is_set() or audio_stop.is_set():
                    break
                if consecutive_errors >= _AUDIO_MAX_CONSECUTIVE_ERRORS:
                    _err(f"上行音频连续异常 {_AUDIO_MAX_CONSECUTIVE_ERRORS} 次，停止音频采集线程")
                    break
                audio_stop.wait(0.05)

    def _send_video(targets, elapsed_ms: int = 0) -> bool:
        nonlocal video_pts_ms, first_video
        for hconn_val in targets:
            _configure_connection_video_bitrate(hconn_val, source)
        _maybe_request_busy_key_frame(targets, elapsed_ms)
        key_requested = _take_key_frame_request()
        force_key = first_video or key_requested

        result = source.next_video(force_key=force_key)
        if result is None:
            _err("视频源无法读取帧，停止推流")
            return False
        frame_data, is_key = result
        video_format = source.get_video_format()

        fi = TIRTCFRAMEINFO()
        fi.stream_id = VIDEO_STREAM_ID
        fi.media     = video_format.media
        fi.flags     = TIRTC_FRAME_FLAG_KEY_FRAME if is_key else 0
        fi.reserved  = 0
        fi.ts        = int(video_pts_ms) & 0xFFFFFFFF
        fi.length    = len(frame_data)

        buf = (ctypes.c_uint8 * len(frame_data)).from_buffer_copy(frame_data)
        sent_ok = _send_to_targets(targets, fi, buf, True, is_key, elapsed_ms=elapsed_ms)
        if sent_ok > 0:
            media_diag.record_video_send(len(frame_data))
        first_video = False
        video_pts_ms += video_frame_ms
        return True

    source_closed = False
    viewer_idle_since: float | None = None
    main_mic_active = False
    main_mic_idle_since: float | None = None
    try:
        if decoupled_audio:
            audio_thread = threading.Thread(
                target=_audio_worker,
                daemon=True,
                name="tirtc-stream-audio",
            )
            audio_thread.start()
        while not _stop_event.is_set():
            with _state_lock:
                has_connections = bool(_connections)
                audio_targets = tuple(
                    hconn_val for hconn_val, connection in _connections.items()
                    if not connection.pending and
                    connection.send_audio_subscribed
                )
                video_targets = tuple(
                    hconn_val for hconn_val, connection in _connections.items()
                    if not connection.pending and has_video and
                    connection.send_video_subscribed
                )
            if has_connections:
                viewer_idle_since = None
            else:
                now = time.monotonic()
                if viewer_idle_since is None:
                    viewer_idle_since = now
                elif now - viewer_idle_since >= _VIEWER_IDLE_RELEASE_SEC:
                    with _activation_lock:
                        with _state_lock:
                            stopped = _stop_event.is_set()
                            reconnected = bool(_connections)
                            idle_release = not stopped and not reconnected
                        if idle_release:
                            audio_stop.set()
                            if audio_thread is not None and audio_thread.is_alive():
                                audio_thread.join(timeout=2.0)
                                if audio_thread.is_alive():
                                    _warn("上行音频采集线程未在 2 秒内退出")
                            try:
                                source.close()
                            finally:
                                source_closed = True
                                _close_talkback_file()
                                with _state_lock:
                                    if _active_thread is threading.current_thread():
                                        _active_thread = None
                                    if _active_source is source:
                                        _active_source = None
                                    _live_video = False
                            _info("所有实时流观看者已断开，已释放媒体采集资源")
                            break
                        if stopped:
                            break
                        viewer_idle_since = None
                    continue

            audio_enabled = bool(audio_targets)
            video_enabled = bool(video_targets)
            if live_audio and not decoupled_audio:
                if audio_enabled:
                    main_mic_idle_since = None
                    main_mic_active = True
                elif main_mic_active:
                    now = time.monotonic()
                    if main_mic_idle_since is None:
                        main_mic_idle_since = now
                    elif now - main_mic_idle_since >= _MIC_IDLE_RELEASE_SEC:
                        _release_source_mic()
                        main_mic_active = False
                        main_mic_idle_since = None
            media_active = audio_enabled or video_enabled
            if not media_active:
                # Preserve transition detection across a zero-subscriber gap.
                # Otherwise a later viewer inherits stale PTS and the worker
                # tries to catch up the whole idle interval at full speed.
                audio_was_enabled = False
                video_was_enabled = False
                idle_poll = (
                    min(0.01, max(0.002, _VIEWER_IDLE_RELEASE_SEC / 4.0))
                    if not has_connections
                    else 0.01
                )
                time.sleep(idle_poll)
                continue
            # Keep both source read positions on one media clock while either
            # track is being viewed.  H5 commonly subscribes video first and
            # audio later; pausing the unrequested reader would make its
            # content start behind the already-playing track even if PTS match.
            audio_clock_enabled = (not decoupled_audio) and (audio_enabled or not live_audio)
            video_clock_enabled = has_video and (video_enabled or not _live_video)
            if not audio_clock_enabled and not video_clock_enabled:
                video_was_enabled = False
                time.sleep(0.01)
                continue
            if audio_clock_enabled and live_audio and not video_clock_enabled:
                ok, _ = _send_audio(audio_targets, live_clock=True)
                if not ok:
                    break
                continue
            elapsed = _now_ms() - wall_start_ms
            if audio_clock_enabled and not audio_was_enabled:
                audio_pts_ms = max(audio_pts_ms, float(elapsed))
            if video_clock_enabled and not video_was_enabled:
                video_pts_ms = max(video_pts_ms, float(elapsed))
                first_video = True
                _request_key_frame()
            elif video_clock_enabled and elapsed - video_pts_ms > video_catchup_limit_ms:
                video_pts_ms = float(elapsed)
            audio_was_enabled = audio_clock_enabled
            video_was_enabled = video_clock_enabled
            target_pts = (
                min(audio_pts_ms if audio_clock_enabled else float("inf"),
                    video_pts_ms if video_clock_enabled else float("inf"))
            )
            wait_ms    = target_pts - elapsed
            if wait_ms > 2:
                time.sleep(wait_ms / 1000.0)
                continue

            if audio_clock_enabled and (not video_clock_enabled or audio_pts_ms <= video_pts_ms):
                ok, _ = _send_audio(audio_targets)
                if not ok:
                    break
            else:
                if not _send_video(video_targets, elapsed_ms=elapsed):
                    break
    finally:
        audio_stop.set()
        if audio_thread is not None and audio_thread.is_alive():
            audio_thread.join(timeout=2.0)
            if audio_thread.is_alive():
                _warn("上行音频采集线程未在 2 秒内退出")
        if not source_closed:
            source.close()
        with _state_lock:
            if _active_thread is threading.current_thread():
                _active_thread = None
            if _active_source is source:
                _active_source = None
            _live_video = False
        _log("共享推流线程退出")


def _decode_talkback_audio_flags(flags: int) -> tuple[int, int, bool]:
    """Decode TiRTC TIRTCAUDIOSAMPLE flags into (sample_rate, channels, known)."""
    if flags == TIRTC_AUDIOSAMPLE_8K16B1C:
        return 8000, 1, True
    if flags == TIRTC_AUDIOSAMPLE_16K16B1C:
        return 16000, 1, True
    if flags == TIRTC_AUDIOSAMPLE_8K16B2C:
        return 8000, 2, True
    if flags == TIRTC_AUDIOSAMPLE_16K16B2C:
        return 16000, 2, True
    return 8000, 1, False


def _warn_talkback_rate_limited(kind: str, code: int, msg: str) -> None:
    now = time.monotonic()
    key = (kind, int(code))
    last = _talkback_warn_last.get(key)
    if last is not None and now - last < _TALKBACK_WARN_INTERVAL_SEC:
        return
    _talkback_warn_last[key] = now
    _warn(msg)


def _process_talkback_item(item) -> None:
    frame, buf = item
    sample_rate, channels, flags_known = _decode_talkback_audio_flags(frame.flags)
    recorder = _talkback_recorder
    if recorder is not None and recorder.is_open:
        recorder.write_frame(frame, buf)
    if frame.media not in (TIRTC_AUDIO_ALAW, TIRTC_AUDIO_PCM):
        _warn_talkback_rate_limited(
            "media",
            frame.media,
            f"H5 对讲收到不支持的音频编码，已跳过播放: stream={frame.stream_id} "
            f"media={frame.media} flags={frame.flags} bytes={len(buf)}",
        )
    elif channels > 1:
        _warn_talkback_rate_limited(
            "stereo_flags",
            frame.flags,
            f"H5 对讲收到双声道音频帧，已降混单声道播放: stream={frame.stream_id} "
            f"media={frame.media} flags={frame.flags} rate={sample_rate}",
        )
    elif not flags_known:
        _warn_talkback_rate_limited(
            "unknown_flags",
            frame.flags,
            f"H5 对讲收到未知音频采样标志，按 {sample_rate}Hz 单声道处理: "
            f"stream={frame.stream_id} media={frame.media} flags={frame.flags}",
        )

    speaker = _talkback_speaker
    if speaker is not None:
        if frame.media == TIRTC_AUDIO_ALAW:
            from alaw import alaw_decode
            pcm = alaw_decode(buf)
        elif frame.media == TIRTC_AUDIO_PCM:
            pcm = buf
        else:
            pcm = None
        if pcm is not None:
            if channels > 1:
                from audio_device import downmix_to_mono
                pcm = downmix_to_mono(pcm, channels)
            speaker.play(pcm, source_rate=sample_rate)
    if recorder is not None and recorder.frame_count == 1:
        _info(
            f"H5 对讲音频流检测到: stream={frame.stream_id} "
            f"media={frame.media} flags={frame.flags} rate={sample_rate} "
            f"{frame.length}bytes/帧"
        )


# ── SDK 回调 ──────────────────────────────────────────────────────────────────
def _build_callbacks() -> TIRTCCALLBACKS:

    def on_conn_accepted(hconn):
        _log(f"on_conn_accepted: 连接已接受 hconn={ctypes.cast(hconn, ctypes.c_void_p).value:#x}")
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            duplicate = hconn_val in _connections
            added = (_service_active and not duplicate and
                     len(_connections) < MAX_STREAM_CONNECTIONS)
            if added:
                _connections[hconn_val] = _StreamConnection()
        if duplicate:
            _log(f"忽略重复连接回调 hconn={hconn_val:#x}")
            return
        try:
            queued = added and _callback_guard.defer(
                _activate_connection_after_callback,
                hconn_val,
                name="stream-accept",
            )
        except RuntimeError:
            queued = False
        if not queued:
            with _state_lock:
                connection = _connections.get(hconn_val)
                if added and connection is not None and connection.pending:
                    connection.closed = True
                    _connections.pop(hconn_val, None)
            if added:
                _hardware_control.on_disconnect(hconn_val)
            _schedule_disconnect_after_callback(hconn_val)


    def remove_viewer(hconn_val):
        with _state_lock:
            connection = _connections.pop(hconn_val, None)
            if connection is not None:
                connection.closed = True
        if connection is not None:
            _hardware_control.on_disconnect(hconn_val)
        if connection is not None and not connection.received_video_subscription:
            _info(f"H5 连接结束前未收到视频订阅 hconn={hconn_val:#x} stream={VIDEO_STREAM_ID}")
        if connection is not None and connection.estimated_bitrate_bps > 0:
            _apply_effective_bitrate_unlocked()
        _schedule_flush_talkback_if_unused()
        return connection

    def on_conn_error(hconn, error):
        _log(f"on_conn_error: 连接错误 hconn={ctypes.cast(hconn, ctypes.c_void_p).value:#x} error={error}")
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        _err(f"连接错误 hconn={hconn_val:#x}: {sdk.TiRtcGetErrorStr(error).decode()}")
        if remove_viewer(hconn_val) is not None:
            _schedule_disconnect_after_callback(hconn_val)

    def on_disconnected(hconn):
        _log(f"on_disconnected: 连接已断开 hconn={ctypes.cast(hconn, ctypes.c_void_p).value:#x}")
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        remove_viewer(hconn_val)

    def on_audio(hconn, pFi, data):
        if not data:
            return
        try:
            fi = ctypes.cast(pFi, ctypes.POINTER(TIRTCFRAMEINFO)).contents
        except Exception:
            return
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            connection = _connections.get(hconn_val)
            accepted = (
                connection is not None
                and not connection.pending
                and connection.talkback_subscribed
                and fi.stream_id == TALKBACK_STREAM_ID
            )
        if not accepted:
            return
        buf = ctypes.string_at(data, fi.length)
        frame = TIRTCFRAMEINFO()
        frame.stream_id = fi.stream_id
        frame.media = fi.media
        frame.flags = fi.flags
        frame.reserved = fi.reserved
        frame.ts = fi.ts
        frame.length = len(buf)
        if _talkback_work is not None:
            _talkback_work.submit((frame, buf))

    def on_video(hconn, pFi, data):
        if not data:
            return
        try:
            fi = ctypes.cast(pFi, ctypes.POINTER(TIRTCFRAMEINFO)).contents
        except Exception:
            return
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            connection = _connections.get(hconn_val)
            accepted = (
                connection is not None
                and not connection.pending
                and connection.talkback_video_subscribed
                and fi.stream_id == TALKBACK_VIDEO_STREAM_ID
            )
        if accepted:
            _log(
                "收到已订阅的客户端视频帧 "
                f"stream={fi.stream_id} length={fi.length}"
            )

    def on_message(hconn, pFi, data):
        pass

    def on_command(hconn, cmdw, data, length):
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        if not hconn_val:
            return
        if cmdw != TIRTC_CMD_HARDWARE_CONTROL:
            _log(f"忽略未知命令 cmdw={cmdw:#x} hconn={hconn_val:#x} length={length}")
            return
        with _state_lock:
            connection = _connections.get(hconn_val)
            accepted = _service_active and connection is not None and not connection.closed
        if not accepted:
            return
        raw = ctypes.string_at(data, length) if (data and length > 0) else b""
        work = _control_work
        if work is not None:
            work.submit((hconn_val, connection, raw))

    def on_request_key_frame(hconn, stream_id):
        _log(f"on_request_key_frame: 收到关键帧请求 hconn={ctypes.cast(hconn, ctypes.c_void_p).value:#x} stream_id={stream_id}")
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            connection = _connections.get(hconn_val)
            accepted = connection is not None and not connection.pending
            if accepted and stream_id == VIDEO_STREAM_ID:
                connection.video_waiting_for_key_frame = True
            video_subscribers = sum(
                not item.pending and item.send_video_subscribed
                for item in _connections.values()
            )
        if (accepted and stream_id == VIDEO_STREAM_ID and
                (video_subscribers == 1 or _live_video)):
            _request_key_frame()

    def on_subscribe_video(hconn, stream_id):
        _log(f"on_subscribe_video: 视频订阅 hconn={ctypes.cast(hconn, ctypes.c_void_p).value:#x} stream_id={stream_id}")
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            connection = _connections.get(hconn_val)
            accepted = stream_id == VIDEO_STREAM_ID and connection is not None
            media_was_active = any(
                item.send_audio_subscribed or item.send_video_subscribed
                for item in _connections.values()
            )
            if accepted:
                connection.received_video_subscription = True
                connection.send_video_subscribed = True
                connection.video_waiting_for_key_frame = True
        if accepted and (_live_video or not media_was_active):
            # H5 attaches/subscribes only after connect() resolves, so the
            # IDR sent at connection acceptance may already be gone.
            _request_key_frame()
        return 0 if accepted else -1

    def on_unsubscribe_video(hconn, stream_id):
        _log(f"on_unsubscribe_video: 视频取消订阅 hconn={ctypes.cast(hconn, ctypes.c_void_p).value:#x} stream_id={stream_id}")
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            connection = _connections.get(hconn_val)
            if connection is not None and stream_id == VIDEO_STREAM_ID:
                connection.send_video_subscribed = False

    def on_subscribe_audio(hconn, stream_id):
        _log(f"on_subscribe_audio: 音频订阅 hconn={ctypes.cast(hconn, ctypes.c_void_p).value:#x} stream_id={stream_id}")
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            connection = _connections.get(hconn_val)
            accepted = stream_id == AUDIO_STREAM_ID and connection is not None
            if accepted:
                connection.send_audio_subscribed = True
        return 0 if accepted else -1

    def on_unsubscribe_audio(hconn, stream_id):
        _log(f"on_unsubscribe_audio: 音频取消订阅 hconn={ctypes.cast(hconn, ctypes.c_void_p).value:#x} stream_id={stream_id}")
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            connection = _connections.get(hconn_val)
            if connection is not None and stream_id == AUDIO_STREAM_ID:
                connection.send_audio_subscribed = False

    def on_update_bitrate(hconn, stream_id, target_bitrate_bps):
        if stream_id != VIDEO_STREAM_ID or target_bitrate_bps <= 0:
            return
        hconn_val = ctypes.cast(hconn, ctypes.c_void_p).value
        with _state_lock:
            connection = _connections.get(hconn_val)
            accepted = connection is not None and not connection.pending
            if accepted:
                connection.estimated_bitrate_bps = int(target_bitrate_bps)
        if accepted:
            _log(
                f"on_update_bitrate: hconn={hconn_val:#x} stream={stream_id} "
                f"target={int(target_bitrate_bps) // 1000}kbps"
            )
            _apply_effective_bitrate_unlocked()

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
    cbs.on_update_bitrate    = OnUpdateBitrateCB(_callback_guard.wrap(on_update_bitrate))
    cbs._cb_refs = [
        cbs.on_event, cbs.on_conn_accepted, cbs.on_conn_error,
        cbs.on_disconnected, cbs.on_audio, cbs.on_video,
        cbs.on_message, cbs.on_command, cbs.on_request_key_frame,
        cbs.on_subscribe_video, cbs.on_unsubscribe_video,
        cbs.on_subscribe_audio, cbs.on_unsubscribe_audio,
        cbs.on_update_bitrate,
    ]
    return cbs
