"""Timed PortAudio input and output for the AI session's WebRTC AEC3."""

import audioop
from collections import deque
from itertools import count
import sys
import time


class WebRtcAiAudio:
    sample_rate = 16000
    frame_ms = 10
    frame_samples = sample_rate * frame_ms // 1000
    frame_bytes = frame_samples * 2

    def __init__(self):
        from livekit.rtc import AudioFrame, AudioProcessingModule
        from rtc_aec import apm_options

        self._audio_frame = AudioFrame
        self._apm = AudioProcessingModule(**apm_options())
        self._capture = deque(maxlen=8)
        self._capture_sequence = count()
        self._next_capture = 0
        self._capture_pending = bytearray()
        self._playback = deque()
        self._playback_pending = b""
        self.playback_rate = self.sample_rate
        self._render = deque(maxlen=32)
        self._render_sequence = count()
        self._next_render = 0
        self._render_pending = bytearray()
        self._render_resample_state = None
        self._render_delay = 0.0

    def input_callback(self, indata, _frames, timing, status):
        # PortAudio's stream clocks can differ. Translate each device time
        # using the interval from that stream's callback to its first sample.
        now = time.monotonic()
        age = max(0.0, min(0.5, timing.currentTime - timing.inputBufferAdcTime))
        self._capture.append((next(self._capture_sequence), bytes(indata), now - age, status.input_overflow))

    def output_callback(self, outdata, _frames, timing, status):
        now = time.monotonic()
        lead = max(0.0, min(0.5, timing.outputBufferDacTime - timing.currentTime))
        size = len(outdata)
        while len(self._playback_pending) < size:
            try:
                self._playback_pending += self._playback.popleft()
            except IndexError:
                break
        pcm = self._playback_pending[:size].ljust(size, b"\x00")
        self._playback_pending = self._playback_pending[size:]
        outdata[:] = pcm
        self._render.append((next(self._render_sequence), pcm, now + lead, status.output_underflow))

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
            # Only this worker appends. The audio callback only removes data.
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
                self._render_resample_state = None
            self._next_render = sequence + 1
            if self.playback_rate != self.sample_rate:
                pcm, self._render_resample_state = audioop.ratecv(
                    pcm, 2, 1, self.playback_rate, self.sample_rate, self._render_resample_state,
                )
            frame_time = dac_time - len(self._render_pending) / (2 * self.sample_rate)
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
