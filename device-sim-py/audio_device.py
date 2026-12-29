#!/usr/bin/env python3
from __future__ import annotations
"""audio_device.py — 音频设备抽象（Windows: WASAPI 优先 + MME 兜底；Linux/macOS: PortAudio 默认）

依赖：sounddevice（requirements-audio.txt）、numpy/av（requirements.txt）
"""

try:
    import sounddevice as sd
    HAS_SD = True
except ImportError:
    sd = None
    HAS_SD = False

try:
    import soxr
    HAS_SOXR = True
except ImportError:
    soxr = None
    HAS_SOXR = False

from collections import deque
import desktop_sound
import queue
import sys
import threading
import time

import numpy as np

from audio_resampler import AudioResampler
import media_diag

SAMPLE_RATE = 16000
CHANNELS = 1
DTYPE = "int16"
AUDIO_PKT_MS = 40
AUDIO_PKT_BYTES = SAMPLE_RATE * 2 * CHANNELS * AUDIO_PKT_MS // 1000  # 1280 bytes PCM

DEFAULT_JITTER_BUFFER_MS = 60
DEFAULT_HIGH_WATER_MS = 180
DEFAULT_HIGH_WATER_MAX_MS = 500
DEFAULT_TARGET_WATER_MS = 60
DEFAULT_FADE_MS = 4
CALLBACK_BLOCK_MS = 10
MACOS_CALLBACK_BLOCK_MS = 20
DEFAULT_START_CUSHION_MS = 40.0
DEFAULT_BURST_START_CUSHION_MS = 60.0
DEFAULT_MAX_BUFFER_WAIT_MS = 80
DEFAULT_UNDERFLOW_GRACE_MS = 80
DEFAULT_UNDERFLOW_GRACE_MAX_MS = 320
DEFAULT_BURST_GAP_MS = 15.0
DEFAULT_BURST_TAIL_GAP_MS = 30.0
DEFAULT_BURST_HEAD_MIN_MS = 38.0
DEFAULT_BURST_HIGH_WATER_MARGIN_MS = 80.0


def callback_block_ms(platform: "str | None" = None) -> int:
    """Preferred PortAudio callback block duration in ms (20 ms on macOS CoreAudio)."""
    plat = sys.platform if platform is None else platform
    return MACOS_CALLBACK_BLOCK_MS if plat == "darwin" else CALLBACK_BLOCK_MS

# ── 设备选择关键词 ────────────────────────────────────────────────────────
_MIC_PREFER = [
    "array", "阵列", "airpods", "hands-free",
    "headset", "headphone", "耳机",
]
_SPK_PREFER = [
    "airpods", "headphone", "耳机",
    "speakers", "扬声器", "realtek",
]


# ── 多声道降混 / 上混与流延迟工具 ──────────────────────────────────────────

def downmix_to_mono(pcm, channels: int) -> bytes:
    """Overflow-safe int16 multi-channel average downmix to mono."""
    if not pcm:
        return b""
    if channels <= 1:
        return pcm if isinstance(pcm, bytes) else bytes(pcm)
    samples = np.frombuffer(pcm, dtype=np.int16)
    usable = (len(samples) // channels) * channels
    if usable == 0:
        return b""
    frames = samples[:usable].reshape(-1, channels).astype(np.int32)
    mono = np.clip(np.rint(frames.mean(axis=1)), -32768.0, 32767.0).astype(np.int16)
    return mono.tobytes()


def upmix_from_mono(pcm: bytes, channels: int) -> bytes:
    """Upmix mono int16 samples to multi-channel output.

    - 2ch stereo: replicate mono to L and R.
    - >2ch (e.g. 4ch / 5.1 / 7.1): route mono to front L/R (ch0, ch1) only and
      zero remaining surround/center/LFE channels so voice is not routed to a subwoofer.
    """
    if channels <= 1 or not pcm:
        return pcm if isinstance(pcm, bytes) else bytes(pcm)
    usable = (len(pcm) // 2) * 2
    if usable == 0:
        return b""
    mono = np.frombuffer(pcm, dtype=np.int16, count=usable // 2)
    if channels == 2:
        return np.repeat(mono, 2).tobytes()
    out = np.zeros((len(mono), channels), dtype=np.int16)
    out[:, 0] = mono
    out[:, 1] = mono
    return out.tobytes()


def stream_latency_ms(stream) -> float:
    """Safely read PortAudio stream latency in milliseconds (0.0 if unavailable)."""
    if stream is None:
        return 0.0
    raw = getattr(stream, "latency", None)
    if isinstance(raw, (tuple, list)) and raw:
        raw = raw[-1]
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if 0.0 <= raw <= 2.0:
            return float(raw) * 1000.0
    return 0.0


class _MonoInputStreamWrapper:
    """Wraps a multi-channel RawInputStream to expose mono int16 frames transparently."""

    def __init__(self, stream, actual_channels: int):
        self._stream = stream
        self.channels = 1
        self.actual_channels = actual_channels

    def read(self, frames: int):
        data, overflowed = self._stream.read(frames)
        return downmix_to_mono(bytes(data), self.actual_channels), overflowed

    def __enter__(self):
        self._stream.__enter__()
        return self

    def __exit__(self, *args):
        return self._stream.__exit__(*args)

    def __getattr__(self, name: str):
        return getattr(self._stream, name)


class _MonoOutputStreamWrapper:
    """Wraps a multi-channel RawOutputStream to accept mono int16 frames transparently."""

    def __init__(self, stream, actual_channels: int):
        self._stream = stream
        self.channels = 1
        self.actual_channels = actual_channels

    def write(self, data):
        return self._stream.write(upmix_from_mono(bytes(data), self.actual_channels))

    def __enter__(self):
        self._stream.__enter__()
        return self

    def __exit__(self, *args):
        return self._stream.__exit__(*args)

    def __getattr__(self, name: str):
        return getattr(self._stream, name)


def _query_device_info(device: "int | None", want_input: bool) -> "dict | None":
    if not HAS_SD or not hasattr(sd, "query_devices"):
        return None
    kind = "input" if want_input else "output"
    try:
        info = sd.query_devices(device, kind=kind)
        if isinstance(info, dict):
            return info
    except TypeError:
        # Some minimal test fakes define query_devices(device) without kind=.
        if device is not None:
            try:
                info = sd.query_devices(device)
                if isinstance(info, dict):
                    return info
            except Exception:
                return None
    except Exception:
        return None
    return None


def _fallback_channel_counts(dev_info: "dict | None", want_input: bool, requested: int) -> list[int]:
    if requested != 1 or not dev_info:
        return []
    key = "max_input_channels" if want_input else "max_output_channels"
    max_ch = int(dev_info.get(key, 0) or 0)
    if max_ch <= 1:
        return []
    candidates = []
    for ch in (min(2, max_ch), max_ch):
        if ch > 1 and ch not in candidates:
            candidates.append(ch)
    return candidates


def _open_audio_stream(
    device: "int | None",
    target_rate: int,
    channels: int = 1,
    pkt_ms: int = 20,
    *,
    want_input: bool,
    callback=None,
    start_stream: bool = False,
) -> "tuple[object, int]":
    """统一打开策略：
    - macOS (CoreAudio)：优先按设备原生采样率（如 48kHz）与原生输出声道打开，避免 CoreAudio
      在非原生采样率下引入内部 AudioConverter 并压缩硬件 IO 缓冲；无设备信息时回退 target_rate。
    - Windows / Linux：目标率 → 本设备原生率（WASAPI/默认 + AudioResampler）→ MME 兜底。

    每个候选采样率均支持自动多声道降混/上混以对调用方暴露透明单声道接口。
    """
    if not HAS_SD:
        raise RuntimeError("sounddevice 未安装")

    stream_cls = sd.RawInputStream if want_input else sd.RawOutputStream
    last_error: "Exception | None" = None
    is_macos = sys.platform == "darwin"
    effective_pkt_ms = (
        MACOS_CALLBACK_BLOCK_MS
        if is_macos and callback is not None and pkt_ms <= 0
        else pkt_ms
    )

    def _channel_candidates(info: "dict | None", *, prefer_native_output: bool) -> list[int]:
        extra = _fallback_channel_counts(info, want_input, channels)
        if prefer_native_output and not want_input and extra:
            return [*extra, channels]
        return [channels, *extra]

    def _try_one(dev, rate: int, ch: int):
        nonlocal last_error
        blocksize = (rate * effective_pkt_ms // 1000) if effective_pkt_ms > 0 else 0
        options = {}
        if callback is not None:
            if channels == 1 and ch > 1:
                if want_input:
                    def _wrapped_in_cb(indata, frames, timing, status):
                        callback(downmix_to_mono(indata, ch), frames, timing, status)
                    options["callback"] = _wrapped_in_cb
                else:
                    cached_frames = blocksize if blocksize > 0 else 0
                    mono_buf = bytearray(cached_frames * 2) if cached_frames > 0 else bytearray()
                    upmix_arr = (
                        np.zeros((cached_frames, ch), dtype=np.int16)
                        if cached_frames > 0
                        else None
                    )
                    upmix_view = (
                        memoryview(upmix_arr).cast("B")
                        if upmix_arr is not None
                        else None
                    )

                    def _wrapped_out_cb(outdata, frames, timing, status):
                        nonlocal cached_frames, mono_buf, upmix_arr, upmix_view
                        if frames != cached_frames or upmix_arr is None:
                            cached_frames = frames
                            mono_buf = bytearray(frames * 2)
                            upmix_arr = np.zeros((frames, ch), dtype=np.int16)
                            upmix_view = memoryview(upmix_arr).cast("B")
                        callback(mono_buf, frames, timing, status)
                        mono_view = np.frombuffer(mono_buf, dtype=np.int16, count=frames)
                        upmix_arr[:, 0] = mono_view
                        upmix_arr[:, 1] = mono_view
                        outdata[:] = upmix_view
                    options["callback"] = _wrapped_out_cb
            else:
                options["callback"] = callback

        stream = None
        try:
            stream = stream_cls(
                samplerate=rate,
                channels=ch,
                dtype=DTYPE,
                blocksize=blocksize,
                device=dev,
                latency="low",
                **options,
            )
            if start_stream:
                stream.start()
            if channels == 1 and ch > 1 and callback is None:
                if want_input:
                    stream = _MonoInputStreamWrapper(stream, ch)
                else:
                    stream = _MonoOutputStreamWrapper(stream, ch)
            return stream
        except sd.PortAudioError as exc:
            last_error = exc
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            return None

    if is_macos:
        dev_info = _query_device_info(device, want_input)
        native = (
            int(dev_info["default_samplerate"])
            if dev_info and dev_info.get("default_samplerate")
            else 0
        )
        if dev_info and native > 0:
            ch_order = _channel_candidates(dev_info, prefer_native_output=True)
            for ch in ch_order:
                s = _try_one(device, native, ch)
                if s is not None:
                    return s, native
            if target_rate != native:
                for ch in ch_order:
                    s = _try_one(device, target_rate, ch)
                    if s is not None:
                        return s, target_rate
        else:
            # 极简 mock 或无法查询设备信息时直接回退 target_rate。
            for ch in _channel_candidates(dev_info, prefer_native_output=True):
                s = _try_one(device, target_rate, ch)
                if s is not None:
                    return s, target_rate
    else:
        # 1a. 优先直接以目标采样率 + 请求声道数打开（不额外查询设备信息，兼容极简 mock）。
        s = _try_one(device, target_rate, channels)
        if s is not None:
            return s, target_rate

        # 仅在 1a 失败后查询一次当前设备信息（供多声道回退与原生采样率共用）。
        dev_info = _query_device_info(device, want_input)
        extra_channels = _fallback_channel_counts(dev_info, want_input, channels)

        # 1b. 同设备目标采样率 + 多声道回退（如仅支持 2ch/4ch/6ch 的 WASAPI/CoreAudio 设备）。
        for ch in extra_channels:
            s = _try_one(device, target_rate, ch)
            if s is not None:
                return s, target_rate

        # 2. 同设备原生采样率（优先保留 WASAPI/CoreAudio 低延迟通路，配合高质量 AudioResampler）。
        native = int(dev_info["default_samplerate"]) if dev_info and dev_info.get("default_samplerate") else 0
        if native > 0 and native != target_rate:
            for ch in [channels, *extra_channels]:
                s = _try_one(device, native, ch)
                if s is not None:
                    return s, native

    # 3. Windows MME 兜底（仅当 WASAPI 目标率与原生率均无法打开时才回退）。
    if device is not None:
        mme = _find_mme_peer(device, want_input=want_input)
        if mme is not None:
            mme_info = _query_device_info(mme, want_input)
            mme_extra_ch = _fallback_channel_counts(mme_info, want_input, channels)
            for ch in [channels, *mme_extra_ch]:
                s = _try_one(mme, target_rate, ch)
                if s is not None:
                    return s, target_rate
            mme_native = int(mme_info["default_samplerate"]) if mme_info and mme_info.get("default_samplerate") else 0
            if mme_native > 0 and mme_native != target_rate:
                for ch in [channels, *mme_extra_ch]:
                    s = _try_one(mme, mme_native, ch)
                    if s is not None:
                        return s, mme_native

    if last_error is not None:
        raise last_error
    raise sd.PortAudioError(f"无法打开音频流 device={device} target_rate={target_rate}")


def open_input_stream(device: "int | None", target_rate: int = 16000,
                      channels: int = 1, pkt_ms: int = 20, *, callback=None) -> "tuple[object, int]":
    """打开麦克风输入流：WASAPI/默认目标率 → 原生率+AudioResampler → MME 兜底（含多声道降混）。

    返回 (RawInputStream, actual_rate)。多平台通用（Win/Mac/Linux）。
    """
    return _open_audio_stream(
        device, target_rate, channels=channels, pkt_ms=pkt_ms,
        want_input=True, callback=callback, start_stream=False,
    )


def open_output_stream(device: "int | None", target_rate: int = 16000,
                       channels: int = 1, pkt_ms: int = 20, *, callback=None) -> "tuple[object, int]":
    """打开扬声器输出流：WASAPI/默认目标率 → 原生率+AudioResampler → MME 兜底（含多声道上混）。

    返回 (RawOutputStream, actual_rate)。多平台通用（Win/Mac/Linux）。
    """
    return _open_audio_stream(
        device, target_rate, channels=channels, pkt_ms=pkt_ms,
        want_input=False, callback=callback, start_stream=False,
    )


_MME_MAX_NAME_LEN = 31


def _mme_name_matches(target_name: str, mme_name: str) -> bool:
    """Match WASAPI device name against MME name, handling Win32 31-char truncation."""
    if not target_name or not mme_name:
        return False
    if mme_name == target_name:
        return True
    if len(target_name) > _MME_MAX_NAME_LEN:
        truncated = target_name[:_MME_MAX_NAME_LEN]
        if mme_name == truncated or mme_name.rstrip() == truncated.rstrip():
            return True
    return False


def _find_mme_peer(device_idx: int, want_input: bool) -> "int | None":
    """找同名硬件的 MME 设备 index（兼容 Windows MME 31 字符名称截断）。"""
    if not HAS_SD or not hasattr(sd, "query_devices") or not hasattr(sd, "query_hostapis"):
        return None
    try:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception:
        return None
    if not isinstance(device_idx, int) or device_idx < 0 or device_idx >= len(devices):
        return None
    mme_api = next((i for i, h in enumerate(hostapis) if "MME" in h["name"]), None)
    if mme_api is None:
        return None
    target = devices[device_idx]["name"]
    ch_key = "max_input_channels" if want_input else "max_output_channels"
    prefix_match = None
    for i, d in enumerate(devices):
        if d["hostapi"] != mme_api or d[ch_key] <= 0:
            continue
        name = d["name"]
        if name == target:
            return i
        if prefix_match is None and _mme_name_matches(target, name):
            prefix_match = i
    return prefix_match


# Configured once by the launcher before any media worker starts.
_selected_devices: "tuple[int, int] | None" = None
_selected_device_names: "tuple[str, str] | None" = None
_selected_speaker_key: "str | None" = None


def list_audio_devices(platform: "str | None" = None):
    """枚举当前平台可用的麦克风与扬声器列表（去重、去虚拟别名）。"""
    from media_devices import AudioDevices, list_audio_devices as _list_audio_devices
    if not HAS_SD:
        return AudioDevices([], [])
    return _list_audio_devices(platform=platform, sd_module=sd)


def _supported_api(hostapi):
    return sys.platform != "win32" or any(
        name in hostapi["name"] for name in ("WASAPI", "MME", "Windows Multi"))


def _resolve_device(index, want_input):
    if not HAS_SD:
        raise RuntimeError("请先安装硬件音频依赖：python -m pip install -r requirements-audio.txt")
    devices = sd.query_devices()
    apis = sd.query_hostapis()
    label = "麦克风" if want_input else "扬声器"
    key = "max_input_channels" if want_input else "max_output_channels"
    is_default = index is None
    if is_default:
        index = sd.default.device[0 if want_input else 1]
        # WASAPI exposes the Windows default endpoint without the MME mapper alias.
        if sys.platform == "win32":
            default_key = "default_input_device" if want_input else "default_output_device"
            for api in apis:
                candidate = api.get(default_key, -1)
                if "WASAPI" in api["name"] and candidate >= 0:
                    index = candidate
                    break
    if (not isinstance(index, int) or index < 0 or index >= len(devices)
            or devices[index][key] <= 0
            or not _supported_api(apis[devices[index]["hostapi"]])):
        source = "系统默认" if is_default else f"指定的 [{index}]"
        raise ValueError(f"{source}{label}不可用，请用 --list-audio-devices 查看并指定设备")
    return index


def configure_audio_devices(
    mic=None,
    speaker=None,
    *,
    mic_name: str = "",
    speaker_name: str = "",
    speaker_key: "str | None" = None,
):
    """Validate both endpoints atomically; all media services share this selection."""
    global _selected_devices, _selected_device_names, _selected_speaker_key
    selected = (_resolve_device(mic, True), _resolve_device(speaker, False))
    devices = sd.query_devices()
    apis = sd.query_hostapis()
    _selected_devices = selected
    resolved_mic_name = mic_name or str(devices[selected[0]].get("name") or "")
    resolved_spk_name = speaker_name or str(devices[selected[1]].get("name") or "")
    _selected_device_names = (resolved_mic_name, resolved_spk_name)
    _selected_speaker_key = (speaker_key or None) if speaker is not None else None
    for label, index in zip(("麦克风", "扬声器"), selected):
        info = devices[index]
        print(f"[audio_device] {label}: [{index}] {info['name']} / {apis[info['hostapi']]['name']}")


def set_selected_audio_metadata(
    *,
    mic_name: str = "",
    speaker_name: str = "",
    speaker_key: "str | None" = None,
):
    """Attach friendly display names and stable speaker key after configure_audio_devices."""
    global _selected_device_names, _selected_speaker_key
    cur_mic, cur_spk = _selected_device_names or ("", "")
    _selected_device_names = (mic_name or cur_mic, speaker_name or cur_spk)
    _selected_speaker_key = speaker_key or None


def selected_device_names() -> "tuple[str, str]":
    """Return friendly (mic_name, speaker_name) for the active audio endpoints."""
    if _selected_device_names is not None:
        return _selected_device_names
    return ("", "")


def selected_speaker_key() -> "str | None":
    """Return stable key for explicitly selected speaker, or None for system default."""
    return _selected_speaker_key


def print_audio_devices():
    if not HAS_SD:
        raise RuntimeError("请先安装硬件音频依赖：python -m pip install -r requirements-audio.txt")
    devices = sd.query_devices()
    apis = sd.query_hostapis()
    defaults = []
    for want_input in (True, False):
        try:
            defaults.append(_resolve_device(None, want_input))
        except ValueError:
            defaults.append(None)
    print("[audio_device] 音频设备（编号用于 --mic-device / --speaker-device）")
    if not devices:
        print("[audio_device] 未发现音频设备，请连接设备后重启模拟器")
    for index, info in enumerate(devices):
        api = apis[info["hostapi"]]
        labels = []
        if index == defaults[0]:
            labels.append("默认输入")
        if index == defaults[1]:
            labels.append("默认输出")
        if not _supported_api(api):
            labels.append("不支持此音频接口")
        print(f"[{index}] {info['name']} / {api['name']} / "
              f"输入 {info['max_input_channels']} 声道 / 输出 {info['max_output_channels']} 声道 "
              + "、".join(labels))


def select_mic() -> "int | None":
    if _selected_devices is not None:
        return _selected_devices[0]
    if sys.platform == "win32":
        return _resolve_device(None, True)
    return _pick_device(_MIC_PREFER, want_input=True)


def select_speaker() -> "int | None":
    if _selected_devices is not None:
        return _selected_devices[1]
    if sys.platform == "win32":
        return _resolve_device(None, False)
    return _pick_device(_SPK_PREFER, want_input=False)


def _pick_device(keywords: list, want_input: bool) -> "int | None":
    if not HAS_SD:
        return None

    devices = sd.query_devices()
    ch_key = "max_input_channels" if want_input else "max_output_channels"

    # macOS / Linux: 所有 host API 都可用（CoreAudio / ALSA / PulseAudio）
    candidates = [
        (i, d) for i, d in enumerate(devices)
        if d[ch_key] > 0
    ]

    name_lower = [(i, d["name"].lower()) for i, d in candidates]
    for kw in keywords:
        for i, name in name_lower:
            if kw in name:
                return i

    if candidates:
        return candidates[0][0]
    return None


# ── MicCapture ─────────────────────────────────────────────────────────────

class MicCapture:
    """麦克风采集：16kHz mono int16 PCM"""

    def __init__(self, device: "int | None" = None, pkt_ms: int = AUDIO_PKT_MS):
        if not HAS_SD:
            raise RuntimeError("sounddevice 未安装，无法使用麦克风")
        if pkt_ms not in (20, 40):
            raise ValueError("麦克风帧长必须为 20 或 40ms")
        self._pkt_ms = pkt_ms
        self._packet_bytes = SAMPLE_RATE * 2 * pkt_ms // 1000
        self._device = device
        self._stream = None
        self._rate = SAMPLE_RATE
        self._resampler = None
        self._pcm_pending = bytearray()
        self._open()

    def _open(self):
        dev = self._device if self._device is not None else sd.default.device[0]
        if self._resampler is not None and hasattr(self._resampler, "close"):
            self._resampler.close()
        self._resampler = None
        self._rate = SAMPLE_RATE

        stream, actual_rate = _open_audio_stream(
            dev, SAMPLE_RATE, channels=CHANNELS, pkt_ms=self._pkt_ms,
            want_input=True, start_stream=True,
        )
        self._stream = stream
        self._rate = actual_rate
        media_diag.record_mic_rate(actual_rate)
        if actual_rate != SAMPLE_RATE:
            self._resampler = AudioResampler(actual_rate, SAMPLE_RATE, channels=CHANNELS)
            print(f"[audio_device] 麦克风: 原生 {actual_rate}Hz → AudioResampler 重采样到 16kHz")

    def input_delay_ms(self) -> float:
        """Estimated capture-to-read latency in ms (PortAudio ADC + resampler + pending)."""
        adc_ms = stream_latency_ms(self._stream)
        resampler_ms = float(getattr(self._resampler, "latency_ms", 0.0) or 0.0)
        pending_ms = len(self._pcm_pending) * 1000.0 / (2 * SAMPLE_RATE)
        return adc_ms + resampler_ms + pending_ms

    def read(self) -> bytes:
        """返回连续的指定帧长 PCM；重采样器输出按样本缓存，不补零或截断。"""
        while len(self._pcm_pending) < self._packet_bytes:
            for attempt in range(2):
                frames = self._rate * self._pkt_ms // 1000
                try:
                    pkt, overflowed = self._stream.read(frames)
                    if overflowed:
                        media_diag.record_mic_overflow()
                        print("[audio_device] WARNING: 麦克风输入溢出", file=sys.stderr, flush=True)
                    break
                except sd.PortAudioError:
                    if attempt == 0:
                        print("[audio_device] 麦克风流已停止，尝试重新打开...", file=sys.stderr, flush=True)
                        self.close()
                        time.sleep(0.5)
                        self._open()
                    else:
                        raise
            raw_chunk = bytes(pkt)
            if self._resampler is not None:
                if hasattr(self._resampler, "process"):
                    raw_chunk = self._resampler.process(raw_chunk)
                else:
                    pcm = np.frombuffer(raw_chunk, dtype=np.int16)
                    raw_chunk = self._resampler.resample_chunk(pcm).tobytes()
            self._pcm_pending.extend(raw_chunk)
        raw = bytes(self._pcm_pending[:self._packet_bytes])
        del self._pcm_pending[:self._packet_bytes]
        return desktop_sound.microphone_pcm(raw, sample_rate=SAMPLE_RATE)

    def close(self):
        self._pcm_pending.clear()
        if self._stream:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._resampler is not None and hasattr(self._resampler, "close"):
            self._resampler.close()
        self._resampler = None


# ── PlaybackJitterBuffer & SpeakerPlayback ─────────────────────────────────

class PlaybackJitterBuffer:
    """Thread-safe jitter buffer with pre-buffering, high-water trimming, and flush signaling."""

    def __init__(
        self,
        jitter_buffer_ms: float = DEFAULT_JITTER_BUFFER_MS,
        high_water_ms: float = DEFAULT_HIGH_WATER_MS,
        target_water_ms: float = DEFAULT_TARGET_WATER_MS,
        *,
        max_buffer_wait_ms: "float | None" = None,
        underflow_grace_ms: "float | None" = None,
        clock=time.monotonic,
    ):
        self.jitter_buffer_ms = max(0.0, float(jitter_buffer_ms))
        self.high_water_ms = max(self.jitter_buffer_ms, float(high_water_ms))
        self.target_water_ms = min(self.high_water_ms, max(0.0, float(target_water_ms)))
        self.max_buffer_wait_ms = (
            max(0.0, float(max_buffer_wait_ms))
            if max_buffer_wait_ms is not None
            else max(self.jitter_buffer_ms, float(DEFAULT_MAX_BUFFER_WAIT_MS))
        )
        self._underflow_grace_ms = (
            max(0.0, float(underflow_grace_ms))
            if underflow_grace_ms is not None
            else None
        )
        self._clock = clock
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._frames: "deque[tuple[bytes, int, float]]" = deque()
        self._buffered_ms = 0.0
        self._buffering = self.jitter_buffer_ms > 0.0
        self._buffering_since: "float | None" = None
        self._last_frame_ms = 0.0
        self._last_push_time: "float | None" = None
        self._burst_head_ms = 0.0
        self._cur_burst_ms = 0.0
        self._prev_burst_ms = 0.0
        self._burst_open = False
        self._dropped = 0
        self._closed = False
        self._splice_occurred = False
        self._flushed = False
        self._need_resume_fade = True

    def _reset_burst_state_locked(self) -> None:
        self._last_frame_ms = 0.0
        self._last_push_time = None
        self._burst_head_ms = 0.0
        self._cur_burst_ms = 0.0
        self._prev_burst_ms = 0.0
        self._burst_open = False

    def _effective_burst_ms_locked(self) -> float:
        return max(self._cur_burst_ms, self._prev_burst_ms)

    def _effective_high_water_ms_locked(self) -> float:
        burst_ms = self._effective_burst_ms_locked()
        if burst_ms < DEFAULT_BURST_HEAD_MIN_MS:
            return self.high_water_ms
        cap = max(self.high_water_ms, float(DEFAULT_HIGH_WATER_MAX_MS))
        return min(
            cap,
            max(self.high_water_ms, burst_ms + float(DEFAULT_BURST_HIGH_WATER_MARGIN_MS)),
        )

    @property
    def effective_burst_ms(self) -> float:
        with self._lock:
            return self._effective_burst_ms_locked()

    @property
    def effective_high_water_ms(self) -> float:
        with self._lock:
            return self._effective_high_water_ms_locked()

    def underflow_wait_sec(self) -> float:
        """Grace wait duration (seconds) before declaring underflow while playing."""
        with self._lock:
            if self._underflow_grace_ms is not None:
                return self._underflow_grace_ms / 1000.0
            cadence_ms = self._effective_burst_ms_locked()
            frame_based_ms = (
                cadence_ms * 2.0 + 40.0
                if cadence_ms > 0.0
                else 0.0
            )
            grace_ms = min(
                float(DEFAULT_UNDERFLOW_GRACE_MAX_MS),
                max(float(DEFAULT_UNDERFLOW_GRACE_MS), frame_based_ms),
            )
            return grace_ms / 1000.0

    @property
    def buffered_ms(self) -> float:
        with self._lock:
            return self._buffered_ms

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped

    @property
    def is_buffering(self) -> bool:
        with self._lock:
            return self._buffering

    def qsize(self) -> int:
        with self._lock:
            return len(self._frames)

    def empty(self) -> bool:
        with self._lock:
            return not self._frames

    def push(self, data: bytes, source_rate: int) -> int:
        if not data or source_rate <= 0:
            return 0
        frame_ms = len(data) * 1000.0 / (2 * source_rate)
        dropped_now = 0
        with self._cond:
            if self._closed:
                return 0
            now = self._clock()
            if self._buffering and self._buffering_since is None:
                self._buffering_since = now
            dt_ms = (
                max(0.0, (now - self._last_push_time) * 1000.0)
                if self._last_push_time is not None
                else float("inf")
            )
            self._last_push_time = now

            tail_gap_ms = (
                DEFAULT_BURST_TAIL_GAP_MS
                if self._burst_head_ms >= DEFAULT_BURST_HEAD_MIN_MS
                else DEFAULT_BURST_GAP_MS
            )
            is_short_tail = (
                self._burst_open
                and dt_ms < tail_gap_ms
                and frame_ms < self._burst_head_ms - 0.5
            )
            is_large_continuation = (
                self._burst_open
                and self._burst_head_ms >= DEFAULT_BURST_HEAD_MIN_MS
                and dt_ms < DEFAULT_BURST_GAP_MS
                and frame_ms <= self._burst_head_ms + 0.5
            )
            if is_short_tail or is_large_continuation:
                self._cur_burst_ms += frame_ms
                if is_short_tail:
                    self._burst_open = False
            else:
                if (
                    self._cur_burst_ms >= DEFAULT_BURST_HEAD_MIN_MS
                    and frame_ms >= DEFAULT_BURST_HEAD_MIN_MS
                ):
                    self._prev_burst_ms = self._cur_burst_ms
                else:
                    self._prev_burst_ms = 0.0
                self._burst_head_ms = frame_ms
                self._cur_burst_ms = frame_ms
                self._burst_open = frame_ms >= 20.0 - 0.5

            self._frames.append((data, int(source_rate), frame_ms))
            self._buffered_ms += frame_ms
            self._last_frame_ms = frame_ms
            effective_high_water = self._effective_high_water_ms_locked()
            if self._buffered_ms > effective_high_water:
                while len(self._frames) > 1 and self._buffered_ms > self.target_water_ms:
                    _, _, old_ms = self._frames.popleft()
                    self._buffered_ms = max(0.0, self._buffered_ms - old_ms)
                    self._dropped += 1
                    dropped_now += 1
                if dropped_now > 0 and not self._buffering:
                    self._splice_occurred = True
            exited_buffering = False
            if self._buffering and self._buffered_ms >= self.jitter_buffer_ms:
                self._buffering = False
                self._buffering_since = None
                self._need_resume_fade = True
                exited_buffering = True
            if not self._buffering or exited_buffering:
                self._cond.notify_all()
        return dropped_now

    def pop(self, timeout: float = 0.01) -> "tuple[bytes | None, int, str]":
        """Pop the next frame or return a state event.

        Events: 'closed', 'flushed', 'buffering', 'underflow', 'audio', 'audio_resume', 'audio_splice'.
        """
        with self._cond:
            if self._closed:
                return None, 0, "closed"
            if self._flushed:
                self._flushed = False
                return None, 0, "flushed"

            if self._buffering:
                deadline = self._clock() + timeout if timeout > 0 else None
                while self._buffering and not self._closed and not self._flushed:
                    if self._buffered_ms >= self.jitter_buffer_ms:
                        self._buffering = False
                        self._buffering_since = None
                        self._need_resume_fade = True
                        break
                    release_at = (
                        self._buffering_since + self.max_buffer_wait_ms / 1000.0
                        if (self._frames and self._buffering_since is not None)
                        else None
                    )
                    now = self._clock()
                    if release_at is not None and now >= release_at:
                        self._buffering = False
                        self._buffering_since = None
                        self._need_resume_fade = True
                        break
                    if deadline is None:
                        return None, 0, "buffering"
                    wait_until = (
                        min(deadline, release_at)
                        if release_at is not None
                        else deadline
                    )
                    remaining = wait_until - now
                    if remaining <= 0:
                        if release_at is not None and now >= release_at:
                            self._buffering = False
                            self._buffering_since = None
                            self._need_resume_fade = True
                            break
                        return None, 0, "buffering"
                    self._cond.wait(timeout=remaining)
                if self._closed:
                    return None, 0, "closed"
                if self._flushed:
                    self._flushed = False
                    return None, 0, "flushed"

            if not self._frames:
                if timeout > 0:
                    deadline = self._clock() + timeout
                    while not self._frames and not self._closed and not self._flushed:
                        remaining = deadline - self._clock()
                        if remaining <= 0:
                            break
                        self._cond.wait(timeout=remaining)
                    if self._closed:
                        return None, 0, "closed"
                    if self._flushed:
                        self._flushed = False
                        return None, 0, "flushed"
                if not self._frames:
                    self._buffering = self.jitter_buffer_ms > 0.0
                    self._buffering_since = None
                    self._splice_occurred = False
                    self._need_resume_fade = True
                    self._reset_burst_state_locked()
                    return None, 0, "underflow"

            data, source_rate, frame_ms = self._frames.popleft()
            self._buffered_ms = max(0.0, self._buffered_ms - frame_ms)
            if self._need_resume_fade:
                self._need_resume_fade = False
                self._splice_occurred = False
                return data, source_rate, "audio_resume"
            if self._splice_occurred:
                self._splice_occurred = False
                return data, source_rate, "audio_splice"
            return data, source_rate, "audio"

    def pop_ready(self, timeout: float = 0.02) -> "tuple[bytes | None, int, str]":
        """Pop the next ready frame without declaring underflow on empty timeout.

        Used by callback-driven playback where the downstream audio callback
        owns real underflow detection when the output ring actually runs dry.
        Events: 'closed', 'flushed', 'buffering', 'empty', 'audio', 'audio_resume', 'audio_splice'.
        """
        with self._cond:
            if self._closed:
                return None, 0, "closed"
            if self._flushed:
                self._flushed = False
                return None, 0, "flushed"

            if self._buffering:
                deadline = self._clock() + timeout if timeout > 0 else None
                while self._buffering and not self._closed and not self._flushed:
                    if self._buffered_ms >= self.jitter_buffer_ms:
                        self._buffering = False
                        self._buffering_since = None
                        self._need_resume_fade = True
                        break
                    release_at = (
                        self._buffering_since + self.max_buffer_wait_ms / 1000.0
                        if (self._frames and self._buffering_since is not None)
                        else None
                    )
                    now = self._clock()
                    if release_at is not None and now >= release_at:
                        self._buffering = False
                        self._buffering_since = None
                        self._need_resume_fade = True
                        break
                    if deadline is None:
                        return None, 0, "buffering"
                    wait_until = (
                        min(deadline, release_at)
                        if release_at is not None
                        else deadline
                    )
                    remaining = wait_until - now
                    if remaining <= 0:
                        if release_at is not None and now >= release_at:
                            self._buffering = False
                            self._buffering_since = None
                            self._need_resume_fade = True
                            break
                        return None, 0, "buffering"
                    self._cond.wait(timeout=remaining)
                if self._closed:
                    return None, 0, "closed"
                if self._flushed:
                    self._flushed = False
                    return None, 0, "flushed"

            if not self._frames:
                if timeout > 0:
                    deadline = self._clock() + timeout
                    while not self._frames and not self._closed and not self._flushed:
                        remaining = deadline - self._clock()
                        if remaining <= 0:
                            break
                        self._cond.wait(timeout=remaining)
                    if self._closed:
                        return None, 0, "closed"
                    if self._flushed:
                        self._flushed = False
                        return None, 0, "flushed"
                if not self._frames:
                    return None, 0, "empty"

            data, source_rate, frame_ms = self._frames.popleft()
            self._buffered_ms = max(0.0, self._buffered_ms - frame_ms)
            if self._need_resume_fade:
                self._need_resume_fade = False
                self._splice_occurred = False
                return data, source_rate, "audio_resume"
            if self._splice_occurred:
                self._splice_occurred = False
                return data, source_rate, "audio_splice"
            return data, source_rate, "audio"

    def enter_buffering_if_empty(self) -> bool:
        """Re-arm pre-buffering after the downstream callback ring actually runs dry."""
        with self._cond:
            if self._closed or self._frames:
                return False
            self._buffering = self.jitter_buffer_ms > 0.0
            self._buffering_since = None
            self._splice_occurred = False
            self._need_resume_fade = True
            self._reset_burst_state_locked()
            return True

    def wake(self) -> None:
        """Wake a consumer waiting in pop_ready() without modifying buffer state."""
        with self._cond:
            self._cond.notify_all()

    def flush(self) -> None:
        with self._cond:
            was_playing = not self._buffering
            self._frames.clear()
            self._buffered_ms = 0.0
            self._buffering = self.jitter_buffer_ms > 0.0
            self._buffering_since = None
            self._splice_occurred = False
            self._need_resume_fade = True
            self._reset_burst_state_locked()
            if was_playing:
                self._flushed = True
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._frames.clear()
            self._buffered_ms = 0.0
            self._buffering_since = None
            self._reset_burst_state_locked()
            self._cond.notify_all()


def _feed_echo_far_end(echo, pcm: bytes, source_rate: int, output_delay_ms: float) -> None:
    if hasattr(echo, "set_output_delay_ms"):
        echo.feed_far_end(pcm, source_rate=source_rate, output_delay_ms=output_delay_ms)
    else:
        echo.feed_far_end(pcm, source_rate=source_rate)


class SpeakerPlayback:
    """扬声器播放：PortAudio 10ms Callback 连续拉流 + 60ms 抖动缓冲 + 淡入淡出防爆音 + 高质量抗混叠重采样。"""

    def __init__(
        self,
        device: "int | None" = None,
        diagnostic=False,
        *,
        jitter_buffer_ms: float = DEFAULT_JITTER_BUFFER_MS,
        high_water_ms: float = DEFAULT_HIGH_WATER_MS,
        target_water_ms: float = DEFAULT_TARGET_WATER_MS,
        fade_ms: float = DEFAULT_FADE_MS,
        max_buffer_wait_ms: "float | None" = None,
        underflow_grace_ms: "float | None" = None,
        clock=time.monotonic,
    ):
        if not HAS_SD:
            raise RuntimeError("sounddevice 未安装，无法使用扬声器")
        self._diagnostic = diagnostic
        self.echo = None
        self._written_frames = 0
        self._written_samples = 0
        self._playback_dropped = 0
        self._next_diagnostic = 0.0
        self._device = device
        self._stream = None
        self._native_rate = SAMPLE_RATE
        self._current_source_rate: "int | None" = None
        self._clock = clock
        self._jitter_buffer = PlaybackJitterBuffer(
            jitter_buffer_ms=jitter_buffer_ms,
            high_water_ms=high_water_ms,
            target_water_ms=target_water_ms,
            max_buffer_wait_ms=max_buffer_wait_ms,
            underflow_grace_ms=underflow_grace_ms,
            clock=clock,
        )
        self._fade_ms = max(0.0, float(fade_ms))
        self._volume_smoother = desktop_sound.GainSmoother()
        self._stop_event = threading.Event()
        self._resampler: "AudioResampler | None" = None
        self._callback_mode = False

        # Lightweight PCM ring buffer consumed by the real-time PortAudio output callback.
        self._ring_lock = threading.Lock()
        self._ring_cond = threading.Condition(self._ring_lock)
        self._ring = bytearray()
        self._ring_pos = 0
        self._ring_cap_ms = min(
            max(30.0, float(self._jitter_buffer.jitter_buffer_ms)),
            max(20.0, float(self._jitter_buffer.high_water_ms) * 0.5),
        )
        self._ring_cap_bytes = max(
            2, int(round(self._native_rate * self._ring_cap_ms / 1000.0)) * 2,
        )
        self._start_cushion_ms = min(
            float(DEFAULT_START_CUSHION_MS),
            max(0.0, float(self._jitter_buffer.jitter_buffer_ms)),
        )
        self._burst_start_cushion_ms = min(
            float(DEFAULT_BURST_START_CUSHION_MS),
            max(0.0, float(self._jitter_buffer.jitter_buffer_ms)),
        )
        self._play_not_before: "float | None" = None
        self._ring_active = False
        self._ring_need_fade_in = False
        self._flush_requested = False
        self._flush_pending = False
        self._underflow_pending = False
        self._flush_gen = 0
        self._closed = False
        self._last_cb_sample = 0
        self._cb_dac_lead_ms = 0.0
        self._hw_underflow_count = 0
        self._hw_underflow_log_pending = 0
        self._next_hw_underflow_log = 0.0
        self._buf_underflow_count = 0
        self._cb_silence = b""
        self._cb_scratch = bytearray()

        self._opened = threading.Event()
        self._open_error: "Exception | None" = None
        self._thread = threading.Thread(
            target=self._worker, daemon=True, name="spk-worker",
        )
        self._thread.start()
        self._opened.wait(timeout=5.0)
        if self._open_error is not None:
            raise RuntimeError(f"无法打开扬声器设备 [{self._device}]") from self._open_error

    @property
    def callback_mode(self) -> bool:
        return self._callback_mode

    @property
    def hw_underflows(self) -> int:
        return self._hw_underflow_count

    @property
    def buf_underflows(self) -> int:
        return self._buf_underflow_count

    def _ring_bytes_locked(self) -> int:
        return max(0, len(self._ring) - self._ring_pos)

    def _ring_buffered_ms(self) -> float:
        rate = self._native_rate
        if rate <= 0:
            return 0.0
        with self._ring_lock:
            n_bytes = self._ring_bytes_locked()
        return n_bytes * 1000.0 / (2.0 * rate)

    @property
    def buffered_ms(self) -> float:
        return self._jitter_buffer.buffered_ms + self._ring_buffered_ms()

    def set_diagnostics(self, enabled):
        self._diagnostic = bool(enabled)
        self._next_diagnostic = 0.0

    def output_delay_ms(self) -> float:
        """Estimated write-to-DAC latency in ms (PortAudio DAC + resampler + callback ring)."""
        dac_ms = max(stream_latency_ms(self._stream), self._cb_dac_lead_ms)
        resampler_ms = float(getattr(self._resampler, "latency_ms", 0.0) or 0.0)
        extra_ms = 0.0
        if self._callback_mode and self._native_rate > 0:
            with self._ring_lock:
                extra_ms = self._ring_bytes_locked() * 1000.0 / (2.0 * self._native_rate)
                if not self._ring_active and self._play_not_before is not None:
                    rem_ms = (self._play_not_before - self._clock()) * 1000.0
                    if rem_ms > 0.0:
                        extra_ms += rem_ms
        return dac_ms + resampler_ms + extra_ms

    def _open_playback_stream(self, dev):
        """Open PortAudio callback stream (20ms on macOS, 10ms elsewhere); fall back safely."""
        cb_ms = callback_block_ms()
        try:
            s, actual_rate = open_output_stream(
                dev, SAMPLE_RATE, channels=CHANNELS,
                pkt_ms=cb_ms, callback=self._audio_callback,
            )
            return s, actual_rate, True
        except (sd.PortAudioError, TypeError) as cb_exc:
            if isinstance(cb_exc, sd.PortAudioError) and sys.platform != "darwin":
                try:
                    s, actual_rate = open_output_stream(
                        dev, SAMPLE_RATE, channels=CHANNELS,
                        pkt_ms=0, callback=self._audio_callback,
                    )
                    return s, actual_rate, True
                except (sd.PortAudioError, TypeError):
                    pass
            fallback_pkt_ms = cb_ms if sys.platform == "darwin" else 0
            s, actual_rate = open_output_stream(
                dev, SAMPLE_RATE, channels=CHANNELS, pkt_ms=fallback_pkt_ms,
            )
            return s, actual_rate, False

    def _audio_callback(self, outdata, _frames, timing, status) -> None:
        """PortAudio real-time output callback: pulls mono PCM from _ring with minimal allocation."""
        size = len(outdata)
        if size <= 0:
            return
        total_samples = size // 2
        rate = self._native_rate
        if len(self._cb_silence) != size:
            self._cb_silence = bytes(size)

        if timing is not None:
            cur_t = getattr(timing, "currentTime", None)
            dac_t = getattr(timing, "outputBufferDacTime", None)
            if isinstance(cur_t, (int, float)) and isinstance(dac_t, (int, float)):
                lead = dac_t - cur_t
                if 0.0 <= lead <= 0.5:
                    self._cb_dac_lead_ms = lead * 1000.0

        hw_underflow = bool(status is not None and getattr(status, "output_underflow", False))
        if hw_underflow:
            self._hw_underflow_count += 1
            self._hw_underflow_log_pending += 1
            media_diag.record_speaker_underflow()

        now = self._clock()
        wrote_direct = False
        pcm = None
        partial = None
        do_fade_in = False
        fade_out_from = 0
        underflowed = False
        should_wake_jb = False

        with self._ring_cond:
            if self._closed:
                outdata[:] = self._cb_silence
                return

            if self._flush_requested:
                self._flush_requested = False
                # flush() already cleared pre-flush bytes synchronously under _ring_cond;
                # emit the fade-out tail now without discarding any post-flush audio.
                self._ring_active = False
                self._ring_need_fade_in = True
                fade_out_from = self._last_cb_sample
                self._last_cb_sample = 0
                self._ring_cond.notify_all()
            else:
                avail = self._ring_bytes_locked()
                if not self._ring_active:
                    ready_time = (
                        self._play_not_before is None
                        or now >= self._play_not_before
                    )
                    if avail > 0 and ready_time:
                        self._ring_active = True
                        self._play_not_before = None

                if self._ring_active:
                    if avail >= size:
                        start = self._ring_pos
                        end = start + size
                        do_fade_in = self._ring_need_fade_in
                        self._ring_need_fade_in = False
                        if not do_fade_in:
                            outdata[:] = memoryview(self._ring)[start:end]
                            wrote_direct = True
                        else:
                            if len(self._cb_scratch) != size:
                                self._cb_scratch = bytearray(size)
                            self._cb_scratch[:] = memoryview(self._ring)[start:end]
                            pcm = self._cb_scratch
                        self._ring_pos = end
                        if self._ring_pos == len(self._ring):
                            self._ring.clear()
                            self._ring_pos = 0
                        elif self._ring_pos >= 16384:
                            del self._ring[:self._ring_pos]
                            self._ring_pos = 0
                        if self._ring_bytes_locked() < self._ring_cap_bytes:
                            self._ring_cond.notify_all()
                    elif avail > 0:
                        partial = bytes(self._ring[self._ring_pos:])
                        self._ring.clear()
                        self._ring_pos = 0
                        do_fade_in = self._ring_need_fade_in
                        self._ring_active = False
                        self._ring_need_fade_in = True
                        self._play_not_before = None
                        self._underflow_pending = True
                        self._buf_underflow_count += 1
                        underflowed = True
                        should_wake_jb = True
                        self._ring_cond.notify_all()
                    else:
                        self._ring_active = False
                        self._ring_need_fade_in = True
                        self._play_not_before = None
                        self._underflow_pending = True
                        self._buf_underflow_count += 1
                        fade_out_from = self._last_cb_sample
                        self._last_cb_sample = 0
                        underflowed = True
                        should_wake_jb = True
                        self._ring_cond.notify_all()

        if wrote_direct:
            if size >= 2:
                self._last_cb_sample = int.from_bytes(outdata[-2:], "little", signed=True)
        elif pcm is not None:
            faded = desktop_sound.apply_fade_in(pcm, self._fade_ms, rate, start_sample=0)
            if len(faded) >= 2:
                self._last_cb_sample = int.from_bytes(faded[-2:], "little", signed=True)
            outdata[:] = faded
        elif partial is not None:
            if do_fade_in:
                partial = desktop_sound.apply_fade_in(partial, self._fade_ms, rate, start_sample=0)
            usable = (len(partial) // 2) * 2
            partial = partial[:usable]
            rem_samples = max(0, (size - len(partial)) // 2)
            fade_samples = (
                max(1, int(round(rate * self._fade_ms / 1000.0)))
                if self._fade_ms > 0.0 and rate > 0
                else 0
            )
            last_s = (
                int.from_bytes(partial[-2:], "little", signed=True)
                if len(partial) >= 2
                else self._last_cb_sample
            )
            if fade_samples > 0 and rem_samples >= fade_samples:
                tail = desktop_sound.make_fade_out_tail(last_s, self._fade_ms, rate, rem_samples)
                out_block = (partial + tail)[:size]
            elif fade_samples > 0 and len(partial) >= 2:
                out_block = desktop_sound.apply_fade_out(partial, self._fade_ms, rate)
            else:
                out_block = partial
            if len(out_block) < size:
                out_block = out_block + self._cb_silence[:size - len(out_block)]
            self._last_cb_sample = 0
            outdata[:] = out_block
        elif fade_out_from != 0:
            outdata[:] = desktop_sound.make_fade_out_tail(
                fade_out_from, self._fade_ms, rate, total_samples,
            )
        else:
            outdata[:] = self._cb_silence

        if underflowed:
            media_diag.record_speaker_underflow()
        if should_wake_jb:
            self._jitter_buffer.wake()

    def _process_audio_frame(
        self,
        data: bytes,
        source_rate: int,
        event: str,
        last_native_sample: int,
        last_source_sample: int,
    ) -> "tuple[bytes, bytes]":
        """Apply smooth gain, resume/splice fades, and anti-aliasing resample outside the callback."""
        target_gain = max(0.0, desktop_sound.volume / 100.0)
        scaled_src = self._volume_smoother.apply(data, target_gain, sample_rate=source_rate)

        if event == "audio_resume":
            scaled_src = desktop_sound.apply_fade_in(
                scaled_src, self._fade_ms, source_rate, start_sample=0,
            )

        if source_rate != self._native_rate:
            if self._resampler is None or self._current_source_rate != source_rate:
                if self._resampler is not None:
                    self._resampler.close()
                self._resampler = AudioResampler(source_rate, self._native_rate, channels=CHANNELS)
                self._current_source_rate = source_rate
            elif event == "audio_splice":
                # Flush stale pre-splice FIR history before resampling the post-splice frame.
                self._resampler.reset()
            if event == "audio_splice":
                # Ramp resampler input from 0 to match zero-primed filter state without
                # Gibbs step ringing, then crossfade output from last_native_sample.
                src_for_resample = desktop_sound.apply_fade_in(
                    scaled_src, self._fade_ms, source_rate, start_sample=0,
                )
                out_pcm = self._resampler.process(src_for_resample)
                if not out_pcm:
                    return b"", b""
                out_pcm = desktop_sound.apply_fade_in(
                    out_pcm, self._fade_ms, self._native_rate, start_sample=last_native_sample,
                )
                ref_pcm = desktop_sound.apply_fade_in(
                    scaled_src, self._fade_ms, source_rate, start_sample=last_source_sample,
                )
            else:
                out_pcm = self._resampler.process(scaled_src)
                if not out_pcm:
                    return b"", b""
                ref_pcm = scaled_src
        else:
            if self._resampler is not None:
                self._resampler.close()
                self._resampler = None
            self._current_source_rate = None
            if event == "audio_splice":
                out_pcm = desktop_sound.apply_fade_in(
                    scaled_src, self._fade_ms, source_rate, start_sample=last_native_sample,
                )
            else:
                out_pcm = scaled_src
            ref_pcm = out_pcm
        return out_pcm, ref_pcm

    def _feed_fade_out_aec(
        self,
        last_native_sample: int,
        last_source_rate: "int | None",
        last_source_sample: int,
        native_tail: "bytes | None" = None,
    ) -> None:
        had_signal = last_native_sample != 0 or last_source_sample != 0
        if not had_signal:
            return
        echo = self.echo
        if echo is None:
            return
        ref_rate = last_source_rate if last_source_rate is not None else self._native_rate
        ref_start = last_source_sample if last_source_rate is not None else last_native_sample
        if ref_rate == self._native_rate and native_tail is not None:
            ref_tail = native_tail
        else:
            ref_samples = max(1, ref_rate * 10 // 1000)
            ref_tail = desktop_sound.make_fade_out_tail(
                ref_start, self._fade_ms, ref_rate, ref_samples,
            )
        dac_ms = max(stream_latency_ms(self._stream), self._cb_dac_lead_ms)
        _feed_echo_far_end(echo, ref_tail, ref_rate, output_delay_ms=dac_ms)

    def _log_hw_underflows_if_needed(self) -> None:
        pending = self._hw_underflow_log_pending
        if pending <= 0:
            return
        now = time.monotonic()
        if now < self._next_hw_underflow_log:
            return
        self._hw_underflow_log_pending = 0
        self._next_hw_underflow_log = now + 2.0
        print(
            f"[audio_device] WARNING: 扬声器硬件输出欠载 (+{pending}, 累计={self._hw_underflow_count})",
            file=sys.stderr,
            flush=True,
        )

    def _run_callback_worker(self) -> None:
        last_native_sample = 0
        last_source_rate: "int | None" = None
        last_source_sample = 0

        def _handle_stop_boundary(rearm_jb: bool) -> None:
            nonlocal last_native_sample, last_source_sample
            if self._resampler is not None:
                self._resampler.reset()
            self._feed_fade_out_aec(last_native_sample, last_source_rate, last_source_sample)
            last_native_sample = 0
            last_source_sample = 0
            if rearm_jb:
                self._jitter_buffer.enter_buffering_if_empty()

        def _drain_pending_cb_events(allow_rearm: bool = True) -> bool:
            with self._ring_cond:
                udf = self._underflow_pending
                flushed = self._flush_pending
                self._underflow_pending = False
                self._flush_pending = False
            if flushed:
                _handle_stop_boundary(rearm_jb=False)
                return True
            if udf:
                _handle_stop_boundary(rearm_jb=allow_rearm)
                return True
            return False

        while not self._stop_event.is_set():
            self._log_hw_underflows_if_needed()
            _drain_pending_cb_events()

            with self._ring_cond:
                while (
                    not self._stop_event.is_set()
                    and not self._underflow_pending
                    and not self._flush_pending
                    and self._ring_bytes_locked() >= self._ring_cap_bytes
                ):
                    self._ring_cond.wait(timeout=0.05)
            if self._stop_event.is_set():
                break
            if _drain_pending_cb_events():
                continue

            with self._ring_lock:
                flush_gen_before = self._flush_gen

            data, source_rate, event = self._jitter_buffer.pop_ready(timeout=0.02)
            if event == "closed":
                break
            if event == "flushed":
                with self._ring_cond:
                    self._flush_pending = False
                    self._underflow_pending = False
                _handle_stop_boundary(rearm_jb=False)
                continue
            if event in ("buffering", "empty") or data is None:
                if not getattr(self._stream, "active", True):
                    if self._diagnostic:
                        print("[room-audio] 扬声器回调流已停止，播放线程退出", flush=True)
                    break
                continue

            # If a callback underflow happened while we were waiting in pop_ready,
            # reset FIR history before resampling this newly arrived frame without
            # re-arming buffering mid-frame.
            _drain_pending_cb_events(allow_rearm=False)

            out_pcm, ref_pcm = self._process_audio_frame(
                data, source_rate, event, last_native_sample, last_source_sample,
            )
            if not out_pcm:
                continue

            pre_push_delay_ms = self.output_delay_ms()
            with self._ring_cond:
                if self._closed or self._stop_event.is_set() or self._flush_gen != flush_gen_before:
                    # Drop stale frame resampled across a concurrent flush() or close().
                    continue
                if event == "audio_resume" and not self._ring_active and self._ring_bytes_locked() == 0:
                    # _process_audio_frame already applied a clean fade-in from 0.
                    self._ring_need_fade_in = False
                self._ring.extend(out_pcm)

            if len(out_pcm) >= 2:
                last_native_sample = int(np.frombuffer(out_pcm[-2:], dtype=np.int16)[0])
            last_source_rate = source_rate
            if len(ref_pcm) >= 2:
                last_source_sample = int(np.frombuffer(ref_pcm[-2:], dtype=np.int16)[0])

            echo = self.echo
            if echo is not None:
                _feed_echo_far_end(echo, ref_pcm, source_rate, output_delay_ms=pre_push_delay_ms)

            self._written_samples += len(out_pcm) // 2
            self._written_frames += 1
            if self._diagnostic and time.monotonic() >= self._next_diagnostic:
                self._next_diagnostic = time.monotonic() + 2.0
                print(
                    f"[room-audio] 扬声器回调输出 frames={self._written_frames} "
                    f"rate={self._native_rate} audio_ms={self._written_samples*1000//self._native_rate} "
                    f"queue={self._jitter_buffer.qsize()} buf_ms={self.buffered_ms:.0f} "
                    f"dropped={self._playback_dropped} hw_udf={self._hw_underflow_count}",
                    flush=True,
                )

    def _run_blocking_worker(self) -> None:
        # Fallback path when the audio driver rejects PortAudio callback mode.
        idle_samples = max(1, self._native_rate * 10 // 1000)
        silence = bytes(idle_samples * 2)
        last_native_sample = 0
        last_source_rate: "int | None" = None
        last_source_sample = 0

        while not self._stop_event.is_set():
            wait_sec = (
                0.010
                if self._jitter_buffer.is_buffering
                else self._jitter_buffer.underflow_wait_sec()
            )
            data, source_rate, event = self._jitter_buffer.pop(timeout=wait_sec)
            if event == "closed":
                break
            if event in ("underflow", "flushed"):
                if event == "underflow":
                    self._buf_underflow_count += 1
                    media_diag.record_speaker_underflow()
                if self._resampler is not None:
                    self._resampler.reset()
                tail = desktop_sound.make_fade_out_tail(
                    last_native_sample, self._fade_ms, self._native_rate, idle_samples,
                )
                try:
                    self._feed_fade_out_aec(
                        last_native_sample, last_source_rate, last_source_sample, native_tail=tail,
                    )
                    last_native_sample = 0
                    last_source_sample = 0
                    underflowed = self._stream.write(tail)
                    if underflowed:
                        self._hw_underflow_count += 1
                        media_diag.record_speaker_underflow()
                except sd.PortAudioError:
                    if self._diagnostic:
                        print("[room-audio] 扬声器声卡写入失败，播放线程停止", flush=True)
                    break
                continue
            if event == "buffering" or data is None:
                try:
                    self._stream.write(silence)
                except sd.PortAudioError:
                    if self._diagnostic:
                        print("[room-audio] 扬声器声卡写入失败，播放线程停止", flush=True)
                    break
                continue

            out_pcm, ref_pcm = self._process_audio_frame(
                data, source_rate, event, last_native_sample, last_source_sample,
            )
            if not out_pcm:
                continue

            if len(out_pcm) >= 2:
                last_native_sample = int(np.frombuffer(out_pcm[-2:], dtype=np.int16)[0])
            last_source_rate = source_rate
            if len(ref_pcm) >= 2:
                last_source_sample = int(np.frombuffer(ref_pcm[-2:], dtype=np.int16)[0])

            try:
                echo = self.echo
                if echo is not None:
                    _feed_echo_far_end(
                        echo, ref_pcm, source_rate,
                        output_delay_ms=self.output_delay_ms(),
                    )
                underflowed = self._stream.write(out_pcm)
                if underflowed:
                    self._hw_underflow_count += 1
                    media_diag.record_speaker_underflow()
                self._written_samples += len(out_pcm) // 2
                self._written_frames += 1
                if self._diagnostic and time.monotonic() >= self._next_diagnostic:
                    self._next_diagnostic = time.monotonic() + 2.0
                    print(
                        f"[room-audio] 扬声器声卡写入 frames={self._written_frames} "
                        f"rate={self._native_rate} audio_ms={self._written_samples*1000//self._native_rate} "
                        f"queue={self._jitter_buffer.qsize()} buf_ms={self._jitter_buffer.buffered_ms:.0f} "
                        f"dropped={self._playback_dropped} hw_udf={self._hw_underflow_count}",
                        flush=True,
                    )
            except sd.PortAudioError:
                if self._diagnostic:
                    print("[room-audio] 扬声器声卡写入失败，播放线程停止", flush=True)
                break

    def _worker(self):
        dev = self._device if self._device is not None else sd.default.device[1]
        try:
            s, actual_rate, callback_mode = self._open_playback_stream(dev)
        except Exception as exc:
            self._open_error = exc
            self._opened.set()
            raise RuntimeError(f"无法打开扬声器设备 [{dev}]") from exc

        self._stream = s
        self._native_rate = actual_rate
        self._callback_mode = callback_mode
        self._ring_cap_bytes = max(
            2, int(round(self._native_rate * self._ring_cap_ms / 1000.0)) * 2,
        )
        media_diag.record_speaker_rate(actual_rate)
        media_diag.register_speaker_playback(self)
        if actual_rate != SAMPLE_RATE:
            self._resampler = AudioResampler(SAMPLE_RATE, actual_rate, channels=CHANNELS)
            self._current_source_rate = SAMPLE_RATE

        with self._stream:
            self._opened.set()
            if self._callback_mode:
                self._run_callback_worker()
            else:
                self._run_blocking_worker()

    def play(self, data: bytes, source_rate: int = 16000):
        """推入抖动缓冲队列。source_rate: 输入数据的采样率（默认 16kHz）。"""
        if not self._opened.is_set() or not self._thread or not self._thread.is_alive():
            if self._diagnostic and time.monotonic() >= self._next_diagnostic:
                self._next_diagnostic = time.monotonic() + 2.0
                print("[room-audio] 扬声器未就绪或播放线程已停止，音频未入队", flush=True)
            return
        if data and source_rate > 0 and self._callback_mode and self._burst_start_cushion_ms > 0.0:
            frame_ms = len(data) * 1000.0 / (2.0 * source_rate)
            cushion_ms = (
                self._burst_start_cushion_ms
                if frame_ms >= self._jitter_buffer.jitter_buffer_ms
                else self._start_cushion_ms
            )
            if cushion_ms > 0.0:
                with self._ring_lock:
                    if (
                        not self._ring_active
                        and self._ring_bytes_locked() == 0
                        and self._play_not_before is None
                    ):
                        self._play_not_before = self._clock() + (cushion_ms / 1000.0)
        dropped = self._jitter_buffer.push(data, source_rate)
        if dropped:
            self._playback_dropped += dropped
            media_diag.record_speaker_dropped(dropped)

    def flush(self):
        """Drop queued audio immediately with a smooth fade-out tail."""
        jb = getattr(self, "_jitter_buffer", None)
        if jb is not None:
            jb.flush()
        ring_cond = getattr(self, "_ring_cond", None)
        if ring_cond is not None:
            with ring_cond:
                self._flush_gen += 1
                had_buffered = self._ring_active or self._ring_bytes_locked() > 0
                self._ring.clear()
                self._ring_pos = 0
                self._play_not_before = None
                if had_buffered:
                    self._flush_requested = True
                    self._flush_pending = True
                ring_cond.notify_all()
        legacy_q = getattr(self, "_queue", None)
        if legacy_q is not None:
            while True:
                try:
                    legacy_q.get_nowait()
                except queue.Empty:
                    break

    def close(self):
        self._stop_event.set()
        jb = getattr(self, "_jitter_buffer", None)
        if jb is not None:
            jb.close()
        ring_cond = getattr(self, "_ring_cond", None)
        if ring_cond is not None:
            with ring_cond:
                self._closed = True
                self._ring.clear()
                self._ring_pos = 0
                self._ring_active = False
                self._flush_requested = False
                self._play_not_before = None
                ring_cond.notify_all()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        if self._stream:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._resampler is not None:
            self._resampler.close()
            self._resampler = None
        self._current_source_rate = None
        self._thread = None


# ── 自测 ───────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if not HAS_SD:
        print("sounddevice not installed, skipping audio_device test")
        sys.exit(0)

    mic_idx = select_mic()
    spk_idx = select_speaker()
    print(f"Selected mic: {mic_idx}, speaker: {spk_idx}")
    print("audio_device.py basic check passed")
