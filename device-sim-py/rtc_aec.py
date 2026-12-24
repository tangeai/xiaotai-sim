"""WebRTC AEC3 echo cancellation using the PCM actually sent to the speaker."""

import audioop
import os
import sys
import threading
import time


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def apm_options() -> dict[str, bool]:
    """Return WebRTC AudioProcessingModule flags with env overrides for troubleshooting."""
    return {
        "echo_cancellation": True,
        "high_pass_filter": _env_flag("XIAOTAI_AUDIO_HPF", True),
        "noise_suppression": _env_flag("XIAOTAI_AUDIO_NS", True),
        "auto_gain_control": _env_flag("XIAOTAI_AUDIO_AGC", True),
    }


class AcousticEchoCanceller:
    """Thread-safe WebRTC AEC3 wrapper for desktop stream, VoIP, call, and room audio."""

    frame_ms = 10

    def __init__(self, sample_rate=16000):
        from livekit.rtc import AudioFrame, AudioProcessingModule

        self.sample_rate = sample_rate
        self.samples = sample_rate * self.frame_ms // 1000
        self.frame_bytes = self.samples * 2
        self._audio_frame = AudioFrame
        self._apm = AudioProcessingModule(**apm_options())
        self._lock = threading.Lock()
        self._source_rate = sample_rate
        self._resample_state = None
        self._render_pending = bytearray()
        self._last_render_time = None

    def _frame(self, pcm):
        return self._audio_frame(pcm, self.sample_rate, 1, self.samples)

    def feed_far_end(self, pcm, source_rate):
        now = time.monotonic()
        with self._lock:
            if self._apm is None or not pcm:
                return
            if (source_rate != self._source_rate
                    or (self._last_render_time is not None and now - self._last_render_time > 0.1)):
                self._resample_state = None
                self._render_pending.clear()
                self._source_rate = source_rate
            if source_rate != self.sample_rate:
                pcm, self._resample_state = audioop.ratecv(
                    pcm, 2, 1, source_rate, self.sample_rate, self._resample_state
                )
            self._render_pending.extend(pcm)
            while len(self._render_pending) >= self.frame_bytes:
                chunk = bytes(self._render_pending[:self.frame_bytes])
                del self._render_pending[:self.frame_bytes]
                self._apm.process_reverse_stream(self._frame(chunk))
            self._last_render_time = now

    def process(self, pcm):
        if not pcm or len(pcm) % self.frame_bytes:
            return pcm
        now = time.monotonic()
        with self._lock:
            if self._apm is None:
                return pcm
            if self._last_render_time is not None and 0.0 <= now - self._last_render_time <= 0.5:
                delay_ms = round((now - self._last_render_time) * 1000)
            else:
                delay_ms = 0
            result = bytearray()
            for offset in range(0, len(pcm), self.frame_bytes):
                frame = self._frame(bytearray(pcm[offset:offset + self.frame_bytes]))
                self._apm.set_stream_delay_ms(delay_ms)
                self._apm.process_stream(frame)
                result.extend(frame.data.cast("B"))
            return bytes(result)

    def close(self):
        with self._lock:
            self._apm = None
            self._render_pending.clear()
            self._resample_state = None
            self._last_render_time = None


def create_desktop_aec(info, warn, sample_rate=16000):
    if sys.platform not in ("win32", "darwin"):
        return None
    try:
        echo = AcousticEchoCanceller(sample_rate)
    except (ImportError, OSError, AttributeError, RuntimeError) as exc:
        warn(f"WebRTC AEC3 不可用: {exc}")
        return None
    info("WebRTC AEC3 已启用")
    return echo
