#!/usr/bin/env python3
from __future__ import annotations
"""audio_resampler.py — 低延迟、高质量抗混叠实时音频重采样器。

设计目标：
  - < 2 ms 算法延迟，逐帧（10ms / 20ms / 40ms）稳定输出，绝不发生首包欠载饥饿；
  - >= 70–95 dB 阻带抗混叠与抗镜像抑制，彻底消除声音发刺与高频毛刺；
  - 优先复用 PyAV 内置 FFmpeg libswresample（时域加窗 Sinc 多相 FIR），
    在 PyAV 不可用时自动回退至纯 NumPy 有状态多相 Blackman-Sinc FIR，零额外依赖。
"""

import math
import numpy as np

try:
    import av as _av
    HAS_AV = hasattr(_av, "AudioResampler") and hasattr(_av, "AudioFrame")
except ImportError:
    _av = None
    HAS_AV = False


def _av_layout(channels: int):
    if channels == 1:
        return "mono"
    if channels == 2:
        return "stereo"
    return _av.AudioLayout(channels)


class _AvBackend:
    """FFmpeg libswresample stateful resampler primed for exact frame-0 emission."""

    # libswresample default filter_size=32 at min(src, dst) -> half-length = 16 samples.
    _HALF_FILTER_TAPS = 16

    def __init__(self, src_rate: int, dst_rate: int, channels: int):
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        self.channels = channels
        self._layout = _av_layout(channels)
        self._resampler = None
        self.latency_ms = self._HALF_FILTER_TAPS * 1000.0 / min(src_rate, dst_rate)
        self.reset()

    def reset(self) -> None:
        self._resampler = _av.AudioResampler(
            format="s16",
            layout=self._layout,
            rate=self.dst_rate,
        )
        # Prime the causal half-filter with silence so the very first 10ms/20ms chunk
        # emits the exact expected sample count with zero startup starvation.
        prime_samples = int(round(
            self._HALF_FILTER_TAPS * self.src_rate / min(self.src_rate, self.dst_rate)
        ))
        if prime_samples > 0:
            zeros = np.zeros((1, prime_samples * self.channels), dtype=np.int16)
            frame = _av.AudioFrame.from_ndarray(zeros, format="s16", layout=self._layout)
            frame.sample_rate = self.src_rate
            self._resampler.resample(frame)

    def process(self, samples: np.ndarray) -> bytes:
        n_frames = len(samples) // self.channels
        if n_frames <= 0:
            return b""
        arr = np.ascontiguousarray(samples[:n_frames * self.channels], dtype=np.int16).reshape(1, -1)
        frame = _av.AudioFrame.from_ndarray(arr, format="s16", layout=self._layout)
        frame.sample_rate = self.src_rate
        out_frames = self._resampler.resample(frame)
        if not out_frames:
            return b""
        if len(out_frames) == 1:
            return out_frames[0].to_ndarray().tobytes()
        return b"".join(of.to_ndarray().tobytes() for of in out_frames)

    def close(self) -> None:
        self._resampler = None


class _NumpyPolyphaseBackend:
    """Pure-NumPy stateful polyphase Blackman-Sinc FIR resampler fallback.

    Provides >75 dB stopband/imaging suppression and <2 ms delay for any rational
    sample rate pair without external C resampling libraries.
    """

    def __init__(self, src_rate: int, dst_rate: int, channels: int):
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        self.channels = channels
        g = math.gcd(src_rate, dst_rate)
        self._up = dst_rate // g
        self._down = src_rate // g
        # Half-length in min(src, dst) domain: 16 taps -> 1.0 ms @ 16k, 2.0 ms @ 8k, >74 dB stopband.
        half_base = 16
        # Number of input-domain taps per polyphase branch.
        self._taps_per_phase = max(8, int(math.ceil(2 * half_base * src_rate / min(src_rate, dst_rate))))
        if self._taps_per_phase % 2 == 0:
            self._taps_per_phase += 1
        self._history_len = self._taps_per_phase - 1
        self._half_input = self._history_len / 2.0
        self.latency_ms = self._half_input * 1000.0 / src_rate

        # Build prototype low-pass Blackman-windowed sinc filter in upsampled domain.
        cutoff = 0.45 * min(src_rate, dst_rate) / (src_rate * self._up)
        n_total = self._taps_per_phase * self._up
        center = (n_total - 1) / 2.0
        idx = np.arange(n_total, dtype=np.float64) - center
        # sinc(2 * cutoff * idx)
        h = np.sinc(2.0 * cutoff * idx)
        w = np.blackman(n_total)
        h = h * w
        # Normalize each polyphase branch to exact unity DC gain.
        # Phase p uses taps h[p::up] reversed for direct dot-product with causal history.
        self._phases = np.empty((self._up, self._taps_per_phase), dtype=np.float32)
        for p in range(self._up):
            taps = h[p::self._up]
            s = float(np.sum(taps))
            if s != 0.0:
                taps = taps / s
            # Reverse so taps[0] multiplies oldest sample and taps[-1] multiplies newest.
            self._phases[p] = taps[::-1].astype(np.float32)

        self._history = np.zeros((self._history_len, self.channels), dtype=np.float32)
        self._phase = 0

    def reset(self) -> None:
        self._history.fill(0.0)
        self._phase = 0

    def process(self, samples: np.ndarray) -> bytes:
        n_in = len(samples) // self.channels
        if n_in <= 0:
            return b""
        x = samples[:n_in * self.channels].reshape(n_in, self.channels).astype(np.float32)
        buf = np.concatenate([self._history, x], axis=0)

        up = self._up
        down = self._down
        # Total upsampled ticks available for this chunk: n_in * up.
        # Output sample m is taken at upsampled index pos = self._phase + m * down,
        # while pos < n_in * up.
        limit = n_in * up
        if self._phase >= limit:
            self._phase -= limit
            self._history = buf[-self._history_len:].copy()
            return b""

        positions = np.arange(self._phase, limit, down, dtype=np.int64)
        self._phase = int(positions[-1] + down - limit)

        in_idx = positions // up       # 0 .. n_in - 1
        phase_idx = positions % up     # 0 .. up - 1

        # Gather sliding windows of length taps_per_phase ending at in_idx + history_len.
        offsets = np.arange(self._taps_per_phase, dtype=np.int64)
        window_idx = in_idx[:, None] + offsets[None, :]  # (n_out, taps_per_phase)
        coeffs = self._phases[phase_idx]                 # (n_out, taps_per_phase)

        if self.channels == 1:
            windows = buf[window_idx, 0]                 # (n_out, taps_per_phase)
            out = np.einsum("ij,ij->i", windows, coeffs)
        else:
            windows = buf[window_idx]                    # (n_out, taps_per_phase, ch)
            out = np.einsum("ijk,ij->ik", windows, coeffs).reshape(-1)

        self._history = buf[-self._history_len:].copy()
        out_i16 = np.clip(np.rint(out), -32768.0, 32767.0).astype(np.int16)
        return out_i16.tobytes()

    def close(self) -> None:
        pass


class AudioResampler:
    """Stateful, low-latency, anti-aliasing PCM S16LE audio resampler.

    Args:
        src_rate: Input sample rate in Hz (e.g. 48000, 44100, 16000, 8000).
        dst_rate: Output sample rate in Hz.
        channels: Number of interleaved PCM int16 channels (default 1).
        backend: Optional backend override ('auto', 'av', 'numpy') for testing.
    """

    def __init__(
        self,
        src_rate: int,
        dst_rate: int,
        channels: int = 1,
        *,
        backend: str = "auto",
    ):
        if src_rate <= 0 or dst_rate <= 0:
            raise ValueError(f"采样率必须为正整数: {src_rate} -> {dst_rate}")
        if channels <= 0:
            raise ValueError(f"声道数必须为正整数: {channels}")
        self.src_rate = int(src_rate)
        self.dst_rate = int(dst_rate)
        self.channels = int(channels)
        self._frame_bytes = 2 * self.channels
        self._remainder = bytearray()

        if self.src_rate == self.dst_rate:
            self._impl = None
            self.backend = "passthrough"
            self.latency_ms = 0.0
        elif backend == "numpy" or (backend == "auto" and not HAS_AV):
            self._impl = _NumpyPolyphaseBackend(self.src_rate, self.dst_rate, self.channels)
            self.backend = "numpy"
            self.latency_ms = self._impl.latency_ms
        elif backend in ("auto", "av"):
            if not HAS_AV:
                raise RuntimeError("PyAV 不可用，无法创建 av 重采样后端")
            self._impl = _AvBackend(self.src_rate, self.dst_rate, self.channels)
            self.backend = "av"
            self.latency_ms = self._impl.latency_ms
        else:
            raise ValueError(f"不支持的重采样后端: {backend}")

    def process(self, pcm_bytes: bytes) -> bytes:
        """Resample one chunk of interleaved int16 PCM bytes."""
        if not pcm_bytes:
            return b""
        if self._remainder:
            buf = bytes(self._remainder) + bytes(pcm_bytes)
            self._remainder.clear()
        else:
            buf = pcm_bytes if isinstance(pcm_bytes, (bytes, bytearray, memoryview)) else bytes(pcm_bytes)

        usable = (len(buf) // self._frame_bytes) * self._frame_bytes
        if usable < len(buf):
            self._remainder.extend(buf[usable:])
        if usable == 0:
            return b""

        if self._impl is None:
            return bytes(buf[:usable])

        samples = np.frombuffer(buf, dtype=np.int16, count=usable // 2)
        return self._impl.process(samples)

    def reset(self) -> None:
        """Reset internal filter state (e.g. on discontinuity, overflow, or flush)."""
        self._remainder.clear()
        if self._impl is not None:
            self._impl.reset()

    def close(self) -> None:
        """Release backend resources."""
        self._remainder.clear()
        if self._impl is not None:
            self._impl.close()
            self._impl = None
