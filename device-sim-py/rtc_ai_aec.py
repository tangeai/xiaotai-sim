"""Timed PortAudio input and output for the AI session's WebRTC AEC3."""
from __future__ import annotations

from collections import deque
from itertools import count
import sys
import threading
import time

import numpy as np

from audio_resampler import AudioResampler
import desktop_sound


class WebRtcAiAudio:
    sample_rate = 16000
    frame_ms = 10
    frame_samples = sample_rate * frame_ms // 1000
    frame_bytes = frame_samples * 2
    fade_ms = 4.0

    def __init__(self):
        from livekit.rtc import AudioFrame, AudioProcessingModule
        from rtc_aec import apm_options

        self._audio_frame = AudioFrame
        self._apm = AudioProcessingModule(**apm_options())
        self._capture = deque(maxlen=8)
        self._capture_event = threading.Event()
        self._capture_sequence = count()
        self._next_capture = 0
        self._capture_pending = bytearray()
        self._playback_lock = threading.Lock()
        self._playback = deque()
        self._playback_pending = b""
        self._flush_requested = False
        self._last_out_sample = 0
        self._need_fade_in = False
        self.playback_rate = self.sample_rate
        self._render = deque(maxlen=32)
        self._render_sequence = count()
        self._next_render = 0
        self._render_pending = bytearray()
        self._render_resampler: "AudioResampler | None" = None
        self._render_resampler_rate = self.sample_rate
        self._render_delay = 0.0

    def input_callback(self, indata, _frames, timing, status):
        # PortAudio's stream clocks can differ. Translate each device time
        # using the interval from that stream's callback to its first sample.
        now = time.monotonic()
        age = max(0.0, min(0.5, timing.currentTime - timing.inputBufferAdcTime))
        self._capture.append((next(self._capture_sequence), bytes(indata), now - age, status.input_overflow))
        self._capture_event.set()

    def flush_playback(self) -> None:
        """Clear queued AI playback audio immediately (e.g. on user barge-in / round_end)."""
        with self._playback_lock:
            self._playback.clear()
            self._flush_requested = True

    def output_callback(self, outdata, _frames, timing, status):
        now = time.monotonic()
        lead = max(0.0, min(0.5, timing.outputBufferDacTime - timing.currentTime))
        size = len(outdata)
        total_samples = size // 2
        rate = self.playback_rate

        with self._playback_lock:
            if self._flush_requested:
                self._flush_requested = False
                self._playback_pending = b""
                self._need_fade_in = True
            else:
                while len(self._playback_pending) < size:
                    try:
                        self._playback_pending += self._playback.popleft()
                    except IndexError:
                        break
            avail = len(self._playback_pending)
            if avail >= size:
                pcm = self._playback_pending[:size]
                self._playback_pending = self._playback_pending[size:]
                partial = None
            elif avail > 0:
                partial = self._playback_pending
                self._playback_pending = b""
                pcm = None
            else:
                partial = None
                pcm = None

        if pcm is not None:
            if self._need_fade_in:
                pcm = desktop_sound.apply_fade_in(pcm, self.fade_ms, rate, start_sample=0)
                self._need_fade_in = False
            if len(pcm) >= 2:
                self._last_out_sample = int(np.frombuffer(pcm[-2:], dtype=np.int16)[0])
        elif partial is not None:
            if self._need_fade_in:
                partial = desktop_sound.apply_fade_in(partial, self.fade_ms, rate, start_sample=0)
            rem_samples = max(0, (size - len(partial)) // 2)
            fade_samples = max(1, int(round(rate * self.fade_ms / 1000.0)))
            last_s = (
                int(np.frombuffer(partial[-2:], dtype=np.int16)[0])
                if len(partial) >= 2 else self._last_out_sample
            )
            if rem_samples >= fade_samples:
                tail = desktop_sound.make_fade_out_tail(last_s, self.fade_ms, rate, rem_samples)
                pcm = (partial + tail)[:size].ljust(size, b"\x00")
            else:
                partial = desktop_sound.apply_fade_out(partial, self.fade_ms, rate)
                pcm = partial.ljust(size, b"\x00")
            self._last_out_sample = 0
            self._need_fade_in = True
        else:
            if self._last_out_sample != 0:
                pcm = desktop_sound.make_fade_out_tail(
                    self._last_out_sample, self.fade_ms, rate, total_samples,
                )
                self._last_out_sample = 0
            else:
                pcm = bytes(size)
            self._need_fade_in = True

        outdata[:] = pcm
        self._render.append((next(self._render_sequence), pcm, now + lead, status.output_underflow))

    def wait_capture(self, timeout: float = 0.01) -> bool:
        if self._capture:
            return True
        triggered = self._capture_event.wait(timeout=timeout)
        self._capture_event.clear()
        return triggered or bool(self._capture)

    def read_capture(self):
        try:
            sequence, pcm, adc_time, overflowed = self._capture.popleft()
        except IndexError:
            return None
        gap = sequence != self._next_capture
        self._next_capture = sequence + 1
        return pcm, adc_time, overflowed or gap

    def queue_playback(self, pcm, stream, stop):
        while not stop.is_set():
            if not stream.active:
                raise RuntimeError("AI audio output stream stopped")
            with self._playback_lock:
                if len(self._playback) < 4:
                    self._playback.append(pcm)
                    return
            stop.wait(0.005)

    def _frame(self, pcm):
        return self._audio_frame(pcm, self.sample_rate, 1, self.frame_samples)

    def _process_render(self):
        for _ in range(len(self._render)):
            sequence, pcm, dac_time, underflowed = self._render.popleft()
            if sequence != self._next_render or underflowed:
                self._render_pending.clear()
                if self._render_resampler is not None:
                    self._render_resampler.reset()
            self._next_render = sequence + 1
            if self.playback_rate != self.sample_rate:
                if (
                    self._render_resampler is None
                    or self._render_resampler_rate != self.playback_rate
                ):
                    if self._render_resampler is not None:
                        self._render_resampler.close()
                    self._render_resampler = AudioResampler(
                        self.playback_rate, self.sample_rate, channels=1,
                    )
                    self._render_resampler_rate = self.playback_rate
                pcm = self._render_resampler.process(pcm)
                resampler_delay = self._render_resampler.latency_ms / 1000.0
            else:
                resampler_delay = 0.0
            frame_time = dac_time - resampler_delay - len(self._render_pending) / (2 * self.sample_rate)
            self._render_pending.extend(pcm)
            while len(self._render_pending) >= self.frame_bytes:
                frame = self._frame(self._render_pending[:self.frame_bytes])
                del self._render_pending[:self.frame_bytes]
                self._render_delay = frame_time - time.monotonic()
                self._apm.process_reverse_stream(frame)
                frame_time += self.frame_ms / 1000

    def process_capture(self, pcm, adc_time, overflowed=False):
        self._process_render()
        if overflowed:
            self._capture_pending.clear()
        frame_time = adc_time - len(self._capture_pending) / (2 * self.sample_rate)
        self._capture_pending.extend(pcm)
        cleaned = bytearray()
        while len(self._capture_pending) >= self.frame_bytes:
            frame = self._frame(self._capture_pending[:self.frame_bytes])
            del self._capture_pending[:self.frame_bytes]
            # APM expects the render lead plus the time elapsed since capture.
            delay = self._render_delay + time.monotonic() - frame_time
            self._apm.set_stream_delay_ms(max(0, min(500, round(delay * 1000))))
            self._apm.process_stream(frame)
            cleaned.extend(frame.data.cast("B"))
            frame_time += self.frame_ms / 1000
        return bytes(cleaned)

    def close(self):
        # LiveKit releases the APM handle when its owner is collected.
        self._apm = None
        if self._render_resampler is not None:
            self._render_resampler.close()
            self._render_resampler = None


def create_webrtc_ai_audio(info, warn):
    if sys.platform not in ("win32", "darwin"):
        return None
    try:
        audio = WebRtcAiAudio()
    except (ImportError, OSError, RuntimeError, AttributeError) as exc:
        warn(f"WebRTC AEC3 不可用，将尝试备用回声处理：{exc}")
        return None
    info("WebRTC AEC3 已启用")
    return audio
