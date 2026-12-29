#!/usr/bin/env python3
from __future__ import annotations
"""rtc_ai_hw.py — TiRTC AI 对话会话管理（跨平台硬件音频版）

接口与 rtc_ai.py 一致，区别：
  - 上行音频：sounddevice 麦克风采集（替代读文件）
  - 下行音频：sounddevice 扬声器播放，同时保存接收录音
  - 跨平台：Windows / macOS / Linux 通用

start_session() 的 audio_file 参数保留但忽略。
"""

import desktop_sound
from rtc_ai_aec import WebRtcAiAudio, create_webrtc_ai_audio
from audio_resampler import AudioResampler
import ctypes
import json
import numpy as np
import os
import queue
import sys
import threading
import time
import urllib.parse
import uuid

import requests
import http_trace
from ai_audio_codec import AudioCodec, validate_live_codecs
from audio_recorder import AudioRecorder
from media_formats import (
    AUDIO_FORMATS,
    ai_audio_descriptor,
    validate_ai_audio_response,
    normalize_audio_format,
)
from sdk_callback_guard import SdkCallbackGuard, join_worker_before_uninit

try:
    import sounddevice as sd
except ImportError:
    print("\033[1;33m[warn] sounddevice 未安装，无法使用硬件音频。请安装:\033[0m")
    print("  python -m pip install -r requirements-audio.txt")
    raise

try:
    from rtc_echo_gate import EchoGate
    _ECHO_GATE_AVAILABLE = True
except ImportError:
    EchoGate = None
    _ECHO_GATE_AVAILABLE = False

# 半双工门控：远端有声时衰减近端麦克风（默认 30dB）
_ECHO_GATE_ACTIVE = True
_ECHO_GATE_ATTEN_DB = 24

import tirtc_sdk as sdk
from tirtc_runtime import ServiceKind, process_tirtc_runtime
from tirtc_sdk import (
    TIRTCFRAMEINFO, TIRTCCALLBACKS,
    OnEventCB, OnConnAcceptCB, OnConnErrCB, OnDisconnCB,
    OnAudioCB, OnVideoCB, OnMsgCB, OnCmdCB, OnKeyFrameCB,
    OnSubVideoCB, OnUnsubVideoCB, OnSubAudioCB, OnUnsubAudioCB,
    ConnectCB,
    TIRTC_EVENT_SYS_STARTED, TIRTC_EVENT_SYS_STOPPED,
    TIRTC_OPT_SERVICE_ENDPOINT, TIRTC_OPT_MAX_SEND_BUFFER,
    TIRTC_OPT_DEVICE_SECRET_KEY,
    TIRTC_AUDIO_ALAW, TIRTC_AUDIO_PCM,
    TIRTC_AUDIOSAMPLE_16K16B1C,
    CONN_FATAL_ERRORS,
)

SAMPLE_RATE       = 16000  # 本地声卡和回声门控固定使用 PCM 16k
CHANNELS          = 1
DTYPE             = "int16"
AUDIO_PKT_MS      = 20
AUDIO_PKT_SIZE    = SAMPLE_RATE * 2 * CHANNELS * AUDIO_PKT_MS // 1000   # 640 字节
AI_PLAYBACK_PKT_MS = 40
AI_PLAY_QUEUE_MAX_PACKETS = 1000  # ~20s @ 20ms/pkt，避免长 TTS 突发静默丢包
AI_CMD            = 0x2100
AI_AUDIO_STREAM_ID = 1
AI_CONNECT_TIMEOUT_SEC = 10.0
AI_START_RESPONSE_TIMEOUT_SEC = 10.0

# 下行播放队列：on_audio 回调只复制帧，播放线程负责日志、解码和声卡 I/O
_play_queue: "queue.Queue[tuple[bytes, int, int, int, threading.Event] | None]" = queue.Queue(maxsize=AI_PLAY_QUEUE_MAX_PACKETS)
# A packet keeps its cancellation token even while decoding or waiting for space.
_playback_round_lock = threading.Lock()
_playback_cancelled = threading.Event()

# 音频设备（由 _select_audio_devices 在 AI 业务激活时自动选定）
_mic_device: "int | None" = None
_spk_device: "int | None" = None

# 回声门控（远端有声时衰减近端麦克风）
_echo_gate = None

# 延迟计算：记录 round_end 时刻，收到本轮首帧下行时打印
_round_end_ts: "float | None" = None
_round_first_frame = False   # 每轮 round_end 后重置，收到首帧时打印延迟

_LOG_LEVEL = 10
_start_request_id = ""
_up_audio_format = "alaw_8khz"
_down_audio_format = "alaw_8khz"
_default_receive_dir = os.path.join(os.path.dirname(__file__), "received")
_receive_dir = _default_receive_dir
_device_id = ""


def configure_receive_dir(recv_dir: str = "") -> None:
    global _receive_dir
    _receive_dir = recv_dir or _default_receive_dir


def configure_audio_formats(up_format: str = "alaw_8khz",
                            down_format: str = "alaw_8khz") -> None:
    """Configure the AI wire format; sound devices remain PCM 16k locally."""
    global _up_audio_format, _down_audio_format
    up = normalize_audio_format(up_format)
    down = normalize_audio_format(down_format)
    validate_live_codecs(up, down)
    _up_audio_format = up
    _down_audio_format = down

def set_log_level(level: str) -> None:
    global _LOG_LEVEL
    _LOG_LEVEL = {"debug": 10, "info": 20, "warn": 30, "error": 40, "off": 100}.get(level.lower(), 10)

def _ts() -> str:
    import datetime
    return datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]

def _log(msg):
    if _LOG_LEVEL <= 10:
        print(f"{_ts()} \033[0;36m[rtc_ai_hw]\033[0m {msg}", flush=True)
def _info(msg):
    if _LOG_LEVEL <= 20:
        print(f"{_ts()} \033[0;32m[rtc_ai_hw]\033[0m {msg}", flush=True)
def _warn(msg):
    if _LOG_LEVEL <= 30:
        print(f"{_ts()} \033[1;33m[rtc_ai_hw]\033[0m {msg}", flush=True)
def _err(msg):
    if _LOG_LEVEL <= 40:
        print(f"{_ts()} \033[0;31m[rtc_ai_hw]\033[0m {msg}", file=sys.stderr, flush=True)

# ── 音频设备自动选择 ──────────────────────────────────────────────────────

def _select_audio_devices() -> None:
    """使用 audio_device 选择麦克风/扬声器，跨平台通用。"""
    global _mic_device, _spk_device

    from audio_device import select_mic, select_speaker
    _mic_device = select_mic()
    _spk_device = select_speaker()

    _info(f"麦克风: [{_mic_device}]" if _mic_device is not None else "麦克风: 系统默认")
    _info(f"扬声器: [{_spk_device}]" if _spk_device is not None else "扬声器: 系统默认")
    _info("音频模式: 全双工")


# ── 模块状态 ──────────────────────────────────────────────────────────────
_service_active = False
_cbs_ref: "TIRTCCALLBACKS | None" = None
_callback_guard = SdkCallbackGuard()

# ── 会话状态 ──────────────────────────────────────────────────────────────
_state_lock     = threading.Lock()
_session_state  = "IDLE"  # IDLE | CONNECTING | IN_CALL | DISCONNECTING
_active_hconn: "int | None" = None
_stream_thread: "threading.Thread | None" = None
_play_thread: "threading.Thread | None" = None
_stream_stop    = threading.Event()
_connect_cb_ref: "ConnectCB | None" = None
_connect_cb_refs: "dict[int, ConnectCB]" = {}
_connect_timer: "threading.Timer | None" = None
_start_response_timer: "threading.Timer | None" = None
_session_generation = 0
_terminal_notified_generation = 0
_msg_callback: "callable | None" = None
_session_end_callback = None
_audio_recv_count = 0


def _cancel_session_timers_locked() -> None:
    global _connect_timer, _start_response_timer
    timers = (_connect_timer, _start_response_timer)
    _connect_timer = None
    _start_response_timer = None
    for timer in timers:
        if timer is not None:
            timer.cancel()


def _notify_session_end_once(generation: int) -> None:
    global _terminal_notified_generation
    with _state_lock:
        if _terminal_notified_generation == generation:
            return
        _terminal_notified_generation = generation
        callback = _session_end_callback
    if callback:
        callback()


def _fail_current_session(generation: int, reason: str) -> bool:
    if not _stop_session(expected_generation=generation):
        return False
    _warn(reason)
    _notify_session_end_once(generation)
    return True


def _fail_after_callback(generation: int, reason: str) -> None:
    _callback_guard.defer(
        _fail_current_session,
        generation,
        reason,
        name="ai-hw-terminal-cleanup",
    )


def _arm_connect_timeout(generation: int) -> None:
    global _connect_timer

    def expire() -> None:
        _fail_current_session(
            generation,
            f"等待 WHIP 连接回调超时"
            f"（{AI_CONNECT_TIMEOUT_SEC:g}s），已结束 AI 会话",
        )

    with _state_lock:
        if (
            generation != _session_generation
            or _session_state != "CONNECTING"
            or _active_hconn is not None
        ):
            return
        timer = threading.Timer(AI_CONNECT_TIMEOUT_SEC, expire)
        timer.daemon = True
        _connect_timer = timer
    timer.start()


def _arm_start_response_timeout(
    generation: int, hconn_val: int
) -> None:
    global _start_response_timer

    def expire() -> None:
        _fail_current_session(
            generation,
            f"等待 AI start_session 响应超时"
            f"（{AI_START_RESPONSE_TIMEOUT_SEC:g}s），已结束 AI 会话",
        )

    with _state_lock:
        if (
            generation != _session_generation
            or _session_state != "CONNECTING"
            or _active_hconn != hconn_val
        ):
            return
        timer = threading.Timer(
            AI_START_RESPONSE_TIMEOUT_SEC, expire)
        timer.daemon = True
        _start_response_timer = timer
    timer.start()


def _schedule_disconnect_after_callback(hconn_val: int) -> None:
    """SDK 回调返回后再断开，避免在 ctypes 回调栈中重入 SDK。"""
    with _state_lock:
        if _active_hconn != hconn_val or _session_state == "DISCONNECTING":
            return
        generation = _session_generation
        _stream_stop.set()

    def disconnect():
        if _stop_session(expected_generation=generation, send_end=False):
            _notify_session_end_once(generation)

    _callback_guard.defer(disconnect, name="ai-hw-remote-disconnect")


def _disconnect_stale_after_callback(hconn_val: int) -> None:
    def disconnect():
        sdk.TiRtcDisconnect(ctypes.c_void_p(hconn_val))

    _callback_guard.defer(
        disconnect, name="ai-hw-stale-disconnect")


def set_message_callback(cb) -> None:
    global _msg_callback
    _msg_callback = cb


def set_session_end_callback(callback) -> None:
    global _session_end_callback
    _session_end_callback = callback


def runtime_callbacks() -> TIRTCCALLBACKS:
    global _cbs_ref
    if _cbs_ref is None:
        _cbs_ref = _build_callbacks()
    return _cbs_ref


def callback_guard() -> SdkCallbackGuard:
    return _callback_guard


def start_service() -> None:
    global _service_active
    if _service_active:
        return
    _select_audio_devices()
    _service_active = True
    _info("AI 硬件音频业务已就绪")


def stop_service() -> None:
    global _service_active
    if not _service_active:
        return
    _service_active = False
    stop_session()
    _callback_guard.wait_for_all()
    with _state_lock:
        _cancel_session_timers_locked()
    _info("AI 硬件音频业务已停止")


def _process_command_after_callback(hconn_val: int, raw: bytes) -> None:
    try:
        msg = json.loads(raw.decode())
    except Exception as exc:
        _err(f"AI cmd JSON 解析失败: {exc}")
        return
    _handle_ai_message(hconn_val, msg)


def _build_callbacks() -> TIRTCCALLBACKS:
    def on_conn_error(hconn, error):
        hval = ctypes.cast(hconn, ctypes.c_void_p).value
        _err(f"on_conn_error hconn={hval:#x} error={sdk.TiRtcGetErrorStr(error).decode()}")
        _schedule_disconnect_after_callback(hval)

    def on_disconnected(hconn):
        hval = ctypes.cast(hconn, ctypes.c_void_p).value
        _info(f"on_disconnected hconn={hval:#x}")
        _callback_guard.defer(
            _handle_disconnect,
            hval,
            name="ai-hw-disconnected-cleanup",
        )

    def on_audio(hconn, pFi, data):
        if not data:
            return
        fi = ctypes.cast(pFi, ctypes.POINTER(TIRTCFRAMEINFO)).contents
        if fi.stream_id != AI_AUDIO_STREAM_ID:
            return
        if not 0 < fi.length <= 61440:
            return
        raw = ctypes.string_at(data, fi.length)
        source_rate = 16000 if fi.flags == TIRTC_AUDIOSAMPLE_16K16B1C else 8000
        with _state_lock:
            if ctypes.cast(hconn, ctypes.c_void_p).value == _active_hconn and _session_state in ("CONNECTING", "IN_CALL"):
                _handle_audio(raw, fi.media, source_rate, fi.flags)

    def on_command(hconn, cmdw, data, length):
        if cmdw != AI_CMD or data is None or length == 0:
            return
        raw = ctypes.string_at(data, length)
        _callback_guard.defer(
            _process_command_after_callback,
            ctypes.cast(hconn, ctypes.c_void_p).value,
            raw,
            name="ai-hw-command",
        )

    def on_video(hconn, pFi, data): pass
    def on_message(hconn, pFi, data): pass
    def on_request_key_frame(hconn, stream_id): pass
    def on_subscribe_video(hconn, stream_id): return 0
    def on_unsubscribe_video(hconn, stream_id): pass
    def on_subscribe_audio(hconn, stream_id): return 0
    def on_unsubscribe_audio(hconn, stream_id): pass

    cbs = TIRTCCALLBACKS()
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


def _start_media_after_callback(generation: int, hconn_val: int) -> None:
    global _echo_gate, _session_state, _stream_thread, _play_thread

    with _state_lock:
        if (
            generation != _session_generation
            or _active_hconn != hconn_val
            or _session_state != "CONNECTING"
        ):
            return

    from rtc_aec import create_desktop_aec
    echo = create_webrtc_ai_audio(_info, _warn)
    if echo is None:
        echo = create_desktop_aec(_info, _warn)
    if echo is None and _ECHO_GATE_AVAILABLE and _ECHO_GATE_ACTIVE:
        echo = EchoGate.create(
            sample_rate=SAMPLE_RATE, frame_ms=AUDIO_PKT_MS, attenuation_db=_ECHO_GATE_ATTEN_DB,
        )
        _info(f"回声门控已启用 (衰减 {_ECHO_GATE_ATTEN_DB}dB)")

    with _state_lock:
        if (generation != _session_generation or _active_hconn != hconn_val
                or _session_state != "CONNECTING"):
            if echo is not None:
                echo.close()
            return
        _echo_gate = echo
        _session_state = "IN_CALL"
        _stream_stop.clear()
        stream_thread = threading.Thread(
            target=_mic_stream_worker,
            args=(hconn_val, generation),
            daemon=True,
            name="ai-mic-stream",
        )
        play_thread = threading.Thread(
            target=_speaker_play_worker,
            args=(generation,),
            daemon=True,
            name="ai-speaker-play",
        )
        try:
            stream_thread.start()
            _stream_thread = stream_thread
            play_thread.start()
            _play_thread = play_thread
        except RuntimeError as exc:
            startup_error = exc
        else:
            startup_error = None
    if startup_error is not None:
        _fail_current_session(generation, f"AI 音频线程启动失败：{startup_error}")
        return
    _info("AI 会话建立，开始麦克风采集 + 扬声器播放")


def _send_device_action_reply_after_callback(
    hconn_val: int, message: bytes
) -> None:
    with _state_lock:
        current = (
            _active_hconn == hconn_val
            and _session_state not in ("IDLE", "DISCONNECTING")
        )
    if current:
        sdk.TiRtcSendCommand(
            ctypes.c_void_p(hconn_val), AI_CMD, message, len(message))


def _handle_ai_message(hconn_val: int, msg: dict) -> None:
    with _state_lock:
        if (_active_hconn != hconn_val
                or _session_state in ("IDLE", "DISCONNECTING")):
            _log(f"忽略过期 AI 消息 hconn={hconn_val:#x}")
            return
    method  = msg.get("method", "")
    params  = msg.get("params") or {}
    msg_id  = msg.get("id")
    is_resp = ("result" in msg or "error" in msg) and "method" not in msg

    if is_resp:
        with _state_lock:
            if (_session_state != "CONNECTING" or not _start_request_id
                    or msg_id != _start_request_id):
                return
            generation = _session_generation
        if "error" in msg:
            _err(f"start_session 失败: {msg['error']}")
            _fail_after_callback(
                generation, "AI start_session 被服务端拒绝，已结束会话")
            return
        result = msg.get("result", {})
        if not isinstance(result, dict):
            _fail_after_callback(
                generation, "AI start_session 响应无效，已结束会话")
            return
        try:
            validate_ai_audio_response(result, _up_audio_format, _down_audio_format)
        except ValueError as exc:
            _fail_after_callback(generation, str(exc))
            return
        session_id = result.get("session_id", "")
        _info(f"start_session 成功 session_id={session_id}")
        _info(f"  服务端确认 input_audio={result.get('input_audio')} output_audio={result.get('output_audio')}")
        with _state_lock:
            if (
                _session_generation != generation or _active_hconn != hconn_val
                or _session_state != "CONNECTING"
            ):
                return
            if _start_response_timer is not None:
                _start_response_timer.cancel()
        _callback_guard.defer(
            _start_media_after_callback,
            generation,
            hconn_val,
            name="ai-hw-media-start",
        )
        return

    if method not in ("caption", "round_start", "round_end"):
        _log(f"AI 消息 method={method} id={msg_id} params={params}")

    if _msg_callback:
        try:
            _msg_callback(method, params, msg_id)
        except Exception as e:
            _err(f"msg_callback 异常: {e}")

    if method == "round_start":
        # AI 开始说话（AEC 全双工，无需暂停上行）
        _log("AI round_start")

    elif method == "round_end":
        # 用户开始说话 / 打断；立即清空待播残留队列并记录时刻用于计算 AI 延迟
        global _round_end_ts, _round_first_frame
        _flush_ai_playback()
        _round_end_ts    = time.monotonic()
        _round_first_frame = True

    elif method == "end_session":
        _info("收到 end_session，关闭连接")
        _schedule_disconnect_after_callback(hconn_val)

    elif method == "device_action" and msg_id is not None:
        reply = json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": {}}).encode()
        _callback_guard.defer(
            _send_device_action_reply_after_callback,
            hconn_val,
            reply,
            name="ai-hw-device-action-reply",
        )


def _flush_ai_playback() -> None:
    """Drain queued AI downlink audio immediately on user barge-in / round_end."""
    global _playback_cancelled
    with _playback_round_lock:
        saw_sentinel = False
        while True:
            try:
                item = _play_queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                saw_sentinel = True
                break
        if saw_sentinel:
            try:
                _play_queue.put_nowait(None)
            except queue.Full:
                pass
        _playback_cancelled.set()
        _playback_cancelled = threading.Event()
        echo = _echo_gate
        if echo is not None and hasattr(echo, "flush_playback"):
            echo.flush_playback()


def _handle_audio(
    data: bytes, media: int, sample_rate: int, flags: int
) -> None:
    with _playback_round_lock:
        packet = (data, media, sample_rate, flags, _playback_cancelled)
        try:
            _play_queue.put_nowait(packet)
        except queue.Full:
            # 队列满时丢最旧的帧再入队，防止累积延迟
            try:
                _play_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                _play_queue.put_nowait(packet)
            except queue.Full:
                pass


def _handle_disconnect(hconn_val: int) -> None:
    global _session_state, _active_hconn, _stream_thread, _play_thread
    global _round_first_frame, _echo_gate
    with _state_lock:
        if _active_hconn != hconn_val:
            return
        generation = _session_generation
        _cancel_session_timers_locked()
        _session_state = "DISCONNECTING"
        _active_hconn  = None
        t_stream, _stream_thread = _stream_thread, None
        t_play, _play_thread = _play_thread, None
    _stream_stop.set()
    _round_first_frame = False
    # 发送哨兵让播放线程退出
    try:
        _play_queue.put_nowait(None)
    except queue.Full:
        pass
    join_worker_before_uninit(t_stream, _warn, "AI 麦克风采集")
    join_worker_before_uninit(t_play, _warn, "AI 扬声器播放")
    if _echo_gate is not None:
        _echo_gate.close()
        _echo_gate = None
    with _state_lock:
        if _session_state == "DISCONNECTING":
            _session_state = "IDLE"
    _info("连接已断开，回到 IDLE")
    _notify_session_end_once(generation)


# _open_input / _open_output 已收敛到 audio_device.open_input_stream / open_output_stream


def _media_failed(generation: int, reason: str) -> None:
    """Stop both media directions; the control worker owns session teardown.

    A media worker must not join its peer: simultaneous capture/playback failures
    would deadlock. The generation also prevents late failures ending a new call.
    """
    with _state_lock:
        if generation != _session_generation or _session_state != "IN_CALL":
            return
        _stream_stop.set()
    _fail_after_callback(generation, reason)


def _mic_stream_worker(hconn_val: int, generation: int) -> None:
    """Capture local PCM 16k, then transcode to the negotiated AI wire format."""
    hconn  = ctypes.c_void_p(hconn_val)
    device = _mic_device if _mic_device is not None else sd.default.device[0]
    echo = _echo_gate
    webrtc_audio = echo if isinstance(echo, WebRtcAiAudio) else None

    encoder = None
    capture_resampler = None
    wire_resampler = None
    try:
        encoder = AudioCodec(_up_audio_format, encode=True)
        import audio_device as _audio_device
        open_input_stream = _audio_device.open_input_stream
        _stream_latency_ms = getattr(_audio_device, "stream_latency_ms", lambda _s: 0.0)
        if webrtc_audio is None:
            mic, actual = open_input_stream(device, SAMPLE_RATE, CHANNELS, AUDIO_PKT_MS)
        else:
            cb_pkt_ms = getattr(_audio_device, "callback_block_ms", lambda: webrtc_audio.frame_ms)()
            mic, actual = open_input_stream(
                device, SAMPLE_RATE, CHANNELS, cb_pkt_ms,
                callback=webrtc_audio.input_callback,
            )
            if hasattr(webrtc_audio, "set_input_latency_ms"):
                webrtc_audio.set_input_latency_ms(_stream_latency_ms(mic))
        wire = AUDIO_FORMATS[_up_audio_format]
        direct_wire = echo is None
        capture_target_rate = wire.sample_rate if direct_wire else SAMPLE_RATE
        rate_note = (
            f"{actual}Hz"
            if actual == capture_target_rate
            else f"{actual}Hz → AudioResampler → {capture_target_rate}Hz"
        )
        _info(f"麦克风采集线程启动  设备=[{device}] {sd.query_devices(device)['name']}  {rate_note}")
        _info(
            f"发送音频格式: {_up_audio_format} codec={wire.codec} "
            f"sample_rate={wire.sample_rate}Hz"
        )

        if actual != capture_target_rate:
            capture_resampler = AudioResampler(actual, capture_target_rate, channels=CHANNELS)
        if not direct_wire and wire.sample_rate != SAMPLE_RATE:
            wire_resampler = AudioResampler(SAMPLE_RATE, wire.sample_rate, channels=CHANNELS)

        pkt_pcm_bytes = capture_target_rate * 2 * CHANNELS * AUDIO_PKT_MS // 1000
        audio_ts_ms = 0
        pending_pcm = bytearray()
        with mic:
            frames = actual * AUDIO_PKT_MS // 1000
            while not _stream_stop.is_set():
                if webrtc_audio is None:
                    pkt, overflowed = mic.read(frames)
                    raw = desktop_sound.microphone_pcm(bytes(pkt), sample_rate=actual)
                else:
                    capture = webrtc_audio.read_capture()
                    if capture is None:
                        if not mic.active:
                            raise RuntimeError("AI audio input stream stopped")
                        webrtc_audio.wait_capture(0.005)
                        continue
                    raw, adc_time, overflowed = capture
                    if overflowed:
                        if capture_resampler is not None:
                            capture_resampler.reset()
                        pending_pcm.clear()
                if overflowed:
                    _warn("麦克风输入溢出")

                if capture_resampler is not None:
                    raw = capture_resampler.process(raw)
                if webrtc_audio is not None:
                    resampler_delay = (
                        float(getattr(capture_resampler, "latency_ms", 0.0) or 0.0) / 1000.0
                        if capture_resampler is not None
                        else 0.0
                    )
                    raw = webrtc_audio.process_capture(raw, adc_time - resampler_delay, overflowed)

                pending_pcm.extend(raw)
                while len(pending_pcm) >= pkt_pcm_bytes and not _stream_stop.is_set():
                    chunk = bytes(pending_pcm[:pkt_pcm_bytes])
                    del pending_pcm[:pkt_pcm_bytes]
                    if webrtc_audio is not None:
                        chunk = desktop_sound.microphone_pcm(chunk, sample_rate=SAMPLE_RATE)
                    elif echo is not None:
                        if hasattr(echo, "set_input_delay_ms"):
                            in_delay = (
                                _stream_latency_ms(mic)
                                + (capture_resampler.latency_ms if capture_resampler is not None else 0.0)
                                + len(pending_pcm) * 1000.0 / (2 * SAMPLE_RATE)
                            )
                            chunk = echo.process(chunk, input_delay_ms=in_delay)
                        else:
                            chunk = echo.process(chunk)

                    wire_data = wire_resampler.process(chunk) if wire_resampler is not None else chunk
                    wire_data = encoder.encode(wire_data)

                    fi = TIRTCFRAMEINFO()
                    fi.stream_id = AI_AUDIO_STREAM_ID
                    fi.media     = wire.media
                    fi.flags     = wire.flags
                    fi.reserved  = 0
                    fi.ts        = audio_ts_ms & 0xFFFFFFFF
                    fi.length    = len(wire_data)

                    buf = (ctypes.c_uint8 * len(wire_data)).from_buffer_copy(wire_data)
                    rc = sdk.TiRtcSendAudioStream(hconn, ctypes.byref(fi), buf)
                    if rc in CONN_FATAL_ERRORS:
                        _media_failed(generation, "AI 音频连接已关闭，请重新发起对话")
                        return
                    audio_ts_ms += AUDIO_PKT_MS

    except Exception:
        _media_failed(generation, "AI 麦克风采集失败，请检查设备后重新发起对话")
    finally:
        if capture_resampler is not None:
            capture_resampler.close()
        if wire_resampler is not None:
            wire_resampler.close()
        if encoder is not None:
            encoder.close()
        _log("麦克风采集线程退出")


def _speaker_play_worker(generation: int) -> None:
    """Own downlink recording, decoding and playback outside SDK callbacks."""
    global _audio_recv_count, _round_first_frame
    device = _spk_device if _spk_device is not None else sd.default.device[1]
    echo = _echo_gate
    webrtc_audio = echo if isinstance(echo, WebRtcAiAudio) else None

    decoder = None
    recorder = None
    playback_resampler = None
    recording_failed = False
    receive_dir, device_id = _receive_dir, _device_id
    try:
        decoder = AudioCodec(_down_audio_format, encode=False)
        import audio_device as _audio_device
        open_output_stream = _audio_device.open_output_stream
        _stream_latency_ms = getattr(_audio_device, "stream_latency_ms", lambda _s: 0.0)
        if webrtc_audio is None:
            spk, actual = open_output_stream(device, SAMPLE_RATE, CHANNELS, AI_PLAYBACK_PKT_MS)
        else:
            cb_pkt_ms = getattr(_audio_device, "callback_block_ms", lambda: webrtc_audio.frame_ms)()
            spk, actual = open_output_stream(
                device, SAMPLE_RATE, CHANNELS, cb_pkt_ms,
                callback=webrtc_audio.output_callback,
            )
            webrtc_audio.playback_rate = actual
            if hasattr(webrtc_audio, "set_output_latency_ms"):
                webrtc_audio.set_output_latency_ms(_stream_latency_ms(spk))
        rate_note = f"{actual}Hz" if actual == SAMPLE_RATE else f"{SAMPLE_RATE}Hz → AudioResampler → {actual}Hz"
        _info(f"扬声器播放线程启动  设备=[{device}] {sd.query_devices(device)['name']}  {rate_note}")

        playback_resample_rates = None
        frames = actual * AI_PLAYBACK_PKT_MS // 1000
        target_bytes = frames * 2
        silence = b'\x00' * target_bytes
        last_sample = 0
        need_fade_in = False
        fade_ms = 4.0

        cancelled = _playback_cancelled
        with spk:
            while not _stream_stop.is_set():
                if cancelled.is_set():
                    cancelled = _playback_cancelled
                    if playback_resampler is not None:
                        playback_resampler.reset()
                    if webrtc_audio is None and last_sample != 0:
                        tail = desktop_sound.make_fade_out_tail(last_sample, fade_ms, actual, frames)
                        last_sample = 0
                        need_fade_in = True
                        spk.write(tail)
                try:
                    item = _play_queue.get(timeout=AI_PLAYBACK_PKT_MS / 1000)
                except queue.Empty:
                    if _stream_stop.is_set():
                        break
                    if webrtc_audio is None:
                        if last_sample != 0:
                            tail = desktop_sound.make_fade_out_tail(last_sample, fade_ms, actual, frames)
                            last_sample = 0
                            spk.write(tail)
                        else:
                            spk.write(silence)
                        need_fade_in = True
                    elif not spk.active:
                        raise RuntimeError("AI audio output stream stopped")
                    continue
                if item is None:
                    break
                data, media, source_rate, flags, packet_cancelled = item
                if packet_cancelled.is_set():
                    continue
                if packet_cancelled is not cancelled:
                    # round_end arrived during the blocking queue read.
                    cancelled = packet_cancelled
                    if playback_resampler is not None:
                        playback_resampler.reset()
                    need_fade_in = True
                    last_sample = 0
                _audio_recv_count += 1
                count = _audio_recv_count
                if _round_first_frame and _round_end_ts is not None:
                    latency_ms = int(
                        (time.monotonic() - _round_end_ts) * 1000)
                    _info(f"AI 延迟 {latency_ms} ms")
                    _round_first_frame = False
                elif count == 1:
                    format_names = {
                        getattr(sdk, name): name
                        for name in dir(sdk)
                        if name.startswith("TIRTC_AUDIO_")
                    }
                    format_label = format_names.get(media, str(media))
                    khz = (
                        16
                        if flags == TIRTC_AUDIOSAMPLE_16K16B1C
                        else 8
                    )
                    _info(
                        f"收到 AI 音频格式: {format_label} "
                        f"{khz}kHz {len(data)}bytes/帧"
                    )
                elif count % 50 == 0:
                    _log(f"下行 AI 音频累计 {count} 帧")
                if (media != decoder.spec.media or source_rate != decoder.spec.sample_rate
                        or flags != decoder.spec.flags):
                    raise ValueError("AI 下行帧与协商的编码或采样率不一致")
                if not recording_failed:
                    try:
                        if recorder is None:
                            recorder = AudioRecorder(
                                receive_dir, device_id,
                                f"ai_{time.time_ns()}_{generation}.raw", _info, _warn)
                            path = recorder.open()
                            _info(f"AI 下行录音: {path}")
                        fi = TIRTCFRAMEINFO()
                        fi.media, fi.flags = media, flags
                        fi.stream_id, fi.length = AI_AUDIO_STREAM_ID, len(data)
                        recorder.write_frame(fi, data)
                    except (OSError, ValueError):
                        recording_failed = True
                        _warn("AI 下行录音失败，请检查磁盘空间和目录权限；继续播放")
                data = decoder.decode(data)
                if not data:
                    continue

                scaled_src = desktop_sound.speaker_pcm(data, sample_rate=source_rate)
                if webrtc_audio is None and need_fade_in:
                    scaled_src = desktop_sound.apply_fade_in(scaled_src, fade_ms, source_rate, start_sample=0)
                    need_fade_in = False
                ref_pcm = scaled_src

                if source_rate != actual:
                    rates = (source_rate, actual)
                    if playback_resampler is None or playback_resample_rates != rates:
                        if playback_resampler is not None:
                            playback_resampler.close()
                        playback_resampler = AudioResampler(source_rate, actual, channels=CHANNELS)
                        playback_resample_rates = rates
                    pcm = playback_resampler.process(scaled_src)
                else:
                    if playback_resampler is not None:
                        playback_resampler.close()
                        playback_resampler = None
                    playback_resample_rates = None
                    pcm = scaled_src

                if pcm and not cancelled.is_set():
                    if webrtc_audio is not None:
                        webrtc_audio.queue_playback(pcm, spk, _stream_stop, cancelled=cancelled)
                    else:
                        if len(pcm) >= 2:
                            last_sample = int(np.frombuffer(pcm[-2:], dtype=np.int16)[0])
                        if echo is not None:
                            out_delay = (
                                _stream_latency_ms(spk)
                                + (playback_resampler.latency_ms if playback_resampler is not None else 0.0)
                            )
                            if hasattr(echo, "set_output_delay_ms"):
                                echo.feed_far_end(ref_pcm, source_rate=source_rate, output_delay_ms=out_delay)
                            else:
                                echo.feed_far_end(ref_pcm, source_rate=source_rate)
                        spk.write(pcm)
    except Exception:
        _media_failed(generation, "AI 扬声器播放失败，请检查设备后重新发起对话")
    finally:
        if playback_resampler is not None:
            playback_resampler.close()
        if decoder is not None:
            decoder.close()
        if recorder is not None:
            try:
                recorder.close()
            except Exception:
                _warn("AI 下行录音收尾失败，请检查磁盘和录音文件")
        _log("扬声器播放线程退出")


def get_ai_token(ai_server: str, mqtt_token: str, device_id: str) -> dict:
    url = f"{ai_server}/v1/ai/token"
    headers = {"Authorization": f"Bearer {mqtt_token}"}
    _log(f"获取 AI token  GET {url}")
    try:
        resp = http_trace.request("GET", url, headers=headers, timeout=10)
    except requests.RequestException as e:
        _err(f"获取 AI token 请求失败: {e}")
        return {}
    try:
        data = resp.json()
    except Exception as e:
        body_length = len((resp.text or "").encode("utf-8"))
        _err(
            f"获取 AI token 响应非 JSON (HTTP {resp.status_code}): {e}; "
            f"响应体已省略（{body_length} bytes）"
        )
        return {}
    if data.get("code") != 200:
        _err(f"获取 AI token 失败 code={data.get('code')} msg={data.get('msg')}")
        return {}
    _info("AI token 获取成功")
    return data["data"]


def get_state() -> str:
    with _state_lock:
        return _session_state


def is_active() -> bool:
    with _state_lock:
        return _session_state in ("CONNECTING", "IN_CALL")


def _parse_peer_id(peer_id: str) -> dict:
    if "?" in peer_id:
        qs = peer_id.split("?", 1)[1]
        return dict(urllib.parse.parse_qsl(qs))
    return {}


def start_session(peer_id: str, token: str, audio_file: str = "", device_id: str = "") -> None:
    global _session_state, _active_hconn
    global _connect_cb_ref, _stream_stop, _stream_thread, _play_thread
    global _audio_recv_count, _session_generation
    global _device_id

    _audio_recv_count = 0

    global _start_request_id

    with _state_lock:
        if _session_state != "IDLE":
            _err(f"start_session: 当前状态 {_session_state}，不能发起新会话")
            return
        _cancel_session_timers_locked()
        _session_generation += 1
        generation = _session_generation
        _start_request_id = uuid.uuid4().hex
        request_id = _start_request_id
        while True:
            try:
                _play_queue.get_nowait()
            except queue.Empty:
                break
        _session_state = "CONNECTING"
        _device_id = device_id

    _stream_stop.clear()

    _peer_params = _parse_peer_id(peer_id)
    role_id = _peer_params.get("role_id", "")
    _info(f"发起 AI 对话 device_id={device_id} role_id={role_id}（麦克风模式）")

    def connect_cb(error, hconn, user_data):
        global _session_state, _active_hconn
        hconn_val = (
            ctypes.cast(hconn, ctypes.c_void_p).value if hconn else None)
        with _state_lock:
            _connect_cb_refs.pop(generation, None)
            current = (
                generation == _session_generation
                and _session_state == "CONNECTING"
            )
            if current and _connect_timer is not None:
                _connect_timer.cancel()
        if not current:
            if error == 0 and hconn_val is not None:
                _disconnect_stale_after_callback(hconn_val)
            return
        if error != 0 or hconn_val is None:
            detail = (
                f"rc={error} ({sdk.TiRtcGetErrorStr(error).decode()})"
                if error != 0 else "成功回调未返回 hconn"
            )
            _err(f"TiRtcWhipConnect 失败: {detail}")
            _fail_after_callback(
                generation, "AI WHIP 连接失败，已结束会话")
            return

        if not process_tirtc_runtime.bind_active_connection(
            ServiceKind.AI, hconn_val
        ):
            _warn(
                f"WHIP 连接完成时 AI 会话已切换 "
                f"hconn={hconn_val:#x}，丢弃连接")
            _disconnect_stale_after_callback(hconn_val)
            _fail_after_callback(
                generation, "AI runtime generation 已失效，结束会话")
            return

        _info(f"WHIP 连接成功 hconn={hconn_val:#x}")
        with _state_lock:
            if (
                generation != _session_generation
                or _session_state != "CONNECTING"
            ):
                stale = True
            else:
                stale = False
                _active_hconn = hconn_val
        if stale:
            _disconnect_stale_after_callback(hconn_val)
            return

        def _send_start_session():
            time.sleep(0.3)
            with _state_lock:
                if (
                    generation != _session_generation
                    or
                    _active_hconn != hconn_val
                    or _session_state in ("IDLE", "DISCONNECTING")
                ):
                    return
            params = {
                "device_id": device_id,
                "role_id":   role_id,
                "input_audio": ai_audio_descriptor(_up_audio_format),
                "output_audio": ai_audio_descriptor(_down_audio_format),
            }
            envelope = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "start_session",
                "params": params,
            }
            msg = json.dumps(envelope).encode()
            rc = sdk.TiRtcSendCommand(
                ctypes.c_void_p(hconn_val), AI_CMD, msg, len(msg))
            if rc < 0:
                _fail_current_session(
                    generation,
                    f"发送 AI start_session 失败 rc={rc}，已结束会话",
                )
                return
            _arm_start_response_timeout(generation, hconn_val)

        _callback_guard.defer(
            _send_start_session,
            name="ai-hw-start-session",
        )
        _info("等待 start_session 响应后开始采集…")

    _connect_cb_ref = ConnectCB(_callback_guard.wrap(connect_cb))
    with _state_lock:
        _connect_cb_refs[generation] = _connect_cb_ref
    rc = sdk.TiRtcWhipConnect(peer_id.encode(), token.encode(), _connect_cb_ref, None)
    _log(f"TiRtcWhipConnect rc={rc}")
    if rc != 0:
        _err(f"TiRtcWhipConnect 调用失败: rc={rc} ({sdk.TiRtcGetErrorStr(rc).decode()})")
        with _state_lock:
            _connect_cb_refs.pop(generation, None)
        _fail_current_session(
            generation,
            f"TiRtcWhipConnect 调用失败 rc={rc}，已结束 AI 会话",
        )
        return
    _arm_connect_timeout(generation)


def stop_session() -> None:
    _stop_session()


def _stop_session(*, expected_generation: int | None = None, send_end: bool = True) -> bool:
    global _session_state, _active_hconn, _stream_thread, _play_thread
    global _session_generation

    with _state_lock:
        if (_session_state in ("IDLE", "DISCONNECTING") or
                (expected_generation is not None and expected_generation != _session_generation)):
            return False
        _cancel_session_timers_locked()
        _session_generation += 1
        _session_state = "DISCONNECTING"
        hconn_val, _active_hconn = _active_hconn, None
        t_stream, _stream_thread = _stream_thread, None
        t_play, _play_thread = _play_thread, None

    global _round_first_frame, _echo_gate
    _stream_stop.set()
    _round_first_frame = False

    # 发送哨兵让播放线程退出
    try:
        _play_queue.put_nowait(None)
    except queue.Full:
        pass

    # 先等采集线程退出，再断开连接（避免 TiRtcSendAudioStream 访问已释放的 handle）
    join_worker_before_uninit(t_stream, _warn, "AI 麦克风采集")
    join_worker_before_uninit(t_play, _warn, "AI 扬声器播放")
    if _echo_gate is not None:
        _echo_gate.close()
        _echo_gate = None

    if hconn_val is not None:
        try:
            conn = ctypes.c_void_p(hconn_val)
            if send_end:
                _log(f"发送 end_session hconn={hconn_val:#x}")
                msg = json.dumps({"jsonrpc": "2.0", "method": "end_session"}).encode()
                sdk.TiRtcSendCommand(conn, AI_CMD, msg, len(msg))
            sdk.TiRtcDisconnect(conn)
        except OSError:
            pass  # handle 可能已失效

    with _state_lock:
        if _session_state == "DISCONNECTING":
            _session_state = "IDLE"

    _info("stop_session 完成")
    return True
