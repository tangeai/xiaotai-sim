"""WebRTC AEC3 echo cancellation using the PCM actually sent to the speaker."""
from __future__ import annotations

import os
import sys
import threading
import time

from audio_resampler import AudioResampler
import media_diag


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
    """Thread-safe WebRTC AEC3 wrapper for desktop stream, VoIP, call, and room audio.

    Supports accurate end-to-end stream delay estimation from PortAudio DAC/ADC
    buffer latencies and per-10ms-subframe timestamp stepping, while remaining
    backward-compatible with callers that omit stream timing.
    """

    frame_ms = 10
    max_delay_ms = 500

    def __init__(self, sample_rate=16000):
        from livekit.rtc import AudioFrame, AudioProcessingModule

        self.sample_rate = sample_rate
        self.samples = sample_rate * self.frame_ms // 1000
        self.frame_bytes = self.samples * 2
        self._audio_frame = AudioFrame
        self._apm = AudioProcessingModule(**apm_options())
        self._lock = threading.Lock()
        self._source_rate = sample_rate
        self._resampler: "AudioResampler | None" = None
        self._render_pending = bytearray()
        self._last_render_time: "float | None" = None
        self._render_lead_sec = 0.0
        self._output_delay_ms = 0.0
        self._input_delay_ms = 0.0
        self._has_stream_timing = False
        self.last_delay_ms = 0
        media_diag.record_aec_state(enabled=True, delay_ms=0)

    def _frame(self, pcm):
        return self._audio_frame(pcm, self.sample_rate, 1, self.samples)

    def set_output_delay_ms(self, delay_ms: float) -> None:
        """Update known speaker DAC + playback resampler latency in milliseconds."""
        with self._lock:
            self._output_delay_ms = max(0.0, min(float(self.max_delay_ms), float(delay_ms)))
            self._has_stream_timing = True

    def set_input_delay_ms(self, delay_ms: float) -> None:
        """Update known microphone ADC + capture resampler latency in milliseconds."""
        with self._lock:
            self._input_delay_ms = max(0.0, min(float(self.max_delay_ms), float(delay_ms)))
            self._has_stream_timing = True

    def feed_far_end(
        self,
        pcm,
        source_rate,
        *,
        output_delay_ms: "float | None" = None,
        dac_time: "float | None" = None,
    ):
        now = time.monotonic()
        with self._lock:
            if self._apm is None or not pcm:
                return
            if output_delay_ms is not None:
                self._output_delay_ms = max(0.0, min(float(self.max_delay_ms), float(output_delay_ms)))
                self._has_stream_timing = True
            if dac_time is not None:
                self._has_stream_timing = True

            if source_rate != self._source_rate:
                if self._resampler is not None:
                    self._resampler.close()
                    self._resampler = None
                self._render_pending.clear()
                self._source_rate = source_rate
            elif self._last_render_time is not None and now - self._last_render_time > 0.1:
                if self._resampler is not None:
                    self._resampler.reset()
                self._render_pending.clear()

            if source_rate != self.sample_rate:
                if self._resampler is None:
                    self._resampler = AudioResampler(source_rate, self.sample_rate, channels=1)
                pcm = self._resampler.process(pcm)
                resampler_delay_sec = self._resampler.latency_ms / 1000.0
            else:
                resampler_delay_sec = 0.0

            pending_sec = len(self._render_pending) / (2 * self.sample_rate)
            if dac_time is not None:
                frame_dac_time = float(dac_time) - pending_sec - resampler_delay_sec
            else:
                # Output latency already represents time until DAC output; subtract any
                # bytes previously buffered in _render_pending.
                frame_dac_time = now + (self._output_delay_ms / 1000.0) - pending_sec

            self._render_pending.extend(pcm)
            step_sec = self.frame_ms / 1000.0
            while len(self._render_pending) >= self.frame_bytes:
                chunk = bytes(self._render_pending[:self.frame_bytes])
                del self._render_pending[:self.frame_bytes]
                self._render_lead_sec = frame_dac_time - now
                self._apm.process_reverse_stream(self._frame(chunk))
                frame_dac_time += step_sec
            self._last_render_time = now

    def process(
        self,
        pcm,
        *,
        input_delay_ms: "float | None" = None,
        adc_time: "float | None" = None,
    ):
        if not pcm or len(pcm) % self.frame_bytes:
            return pcm
        now = time.monotonic()
        with self._lock:
            if self._apm is None:
                return pcm
            if input_delay_ms is not None:
                self._input_delay_ms = max(0.0, min(float(self.max_delay_ms), float(input_delay_ms)))
                self._has_stream_timing = True
            if adc_time is not None:
                self._has_stream_timing = True

            step_sec = self.frame_ms / 1000.0
            num_subframes = len(pcm) // self.frame_bytes
            result = bytearray()

            last_delay_ms = 0
            if self._has_stream_timing:
                if adc_time is not None:
                    frame_adc_time = float(adc_time)
                else:
                    # The newest 10ms subframe was captured at (now - input_delay);
                    # earlier 10ms subframes in a 20ms/40ms packet were captured earlier.
                    frame_adc_time = (
                        now
                        - (self._input_delay_ms / 1000.0)
                        - (num_subframes - 1) * step_sec
                    )
                render_lead_sec = (
                    self._render_lead_sec
                    if self._last_render_time is not None
                    else (self._output_delay_ms / 1000.0)
                )
                for offset in range(0, len(pcm), self.frame_bytes):
                    capture_age_sec = now - frame_adc_time
                    delay_ms = max(
                        0,
                        min(self.max_delay_ms, round((render_lead_sec + capture_age_sec) * 1000.0)),
                    )
                    last_delay_ms = delay_ms
                    frame = self._frame(bytearray(pcm[offset:offset + self.frame_bytes]))
                    self._apm.set_stream_delay_ms(delay_ms)
                    self._apm.process_stream(frame)
                    result.extend(frame.data.cast("B"))
                    frame_adc_time += step_sec
            else:
                if self._last_render_time is not None and 0.0 <= now - self._last_render_time <= 0.5:
                    delay_ms = max(0, min(self.max_delay_ms, round((now - self._last_render_time) * 1000)))
                else:
                    delay_ms = 0
                last_delay_ms = delay_ms
                for offset in range(0, len(pcm), self.frame_bytes):
                    frame = self._frame(bytearray(pcm[offset:offset + self.frame_bytes]))
                    self._apm.set_stream_delay_ms(delay_ms)
                    self._apm.process_stream(frame)
                    result.extend(frame.data.cast("B"))
            self.last_delay_ms = last_delay_ms
        media_diag.record_aec_delay(last_delay_ms)
        return bytes(result)

    def close(self):
        with self._lock:
            self._apm = None
            self._render_pending.clear()
            if self._resampler is not None:
                self._resampler.close()
                self._resampler = None
            self._last_render_time = None
            self._render_lead_sec = 0.0
            self._has_stream_timing = False
        media_diag.record_aec_state(enabled=False)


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
