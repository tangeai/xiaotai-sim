"""Timed PortAudio input and output for the AI session's WebRTC AEC3."""
from __future__ import annotations

from collections import deque
from itertools import count
import sys
import threading
import time

from audio_device import PlaybackJitterBuffer
from audio_resampler import AudioResampler
import desktop_sound

DEFAULT_AI_JITTER_BUFFER_MS = 60.0
DEFAULT_AI_HIGH_WATER_MS = 280.0
DEFAULT_AI_TARGET_WATER_MS = 80.0
DEFAULT_AI_QUEUE_CAP_MS = 180.0
DEFAULT_AI_MAX_BUFFER_WAIT_MS = 80.0
DEFAULT_AI_START_CUSHION_MS = 40.0


class WebRtcAiAudio:
    sample_rate = 16000
    frame_ms = 10
    frame_samples = sample_rate * frame_ms // 1000
    frame_bytes = frame_samples * 2
    fade_ms = 4.0

    def __init__(
        self,
        *,
        jitter_buffer_ms: float = DEFAULT_AI_JITTER_BUFFER_MS,
        high_water_ms: float = DEFAULT_AI_HIGH_WATER_MS,
        target_water_ms: float = DEFAULT_AI_TARGET_WATER_MS,
        max_buffer_wait_ms: "float | None" = DEFAULT_AI_MAX_BUFFER_WAIT_MS,
        queue_cap_ms: "float | None" = None,
        clock=None,
    ):
        from livekit.rtc import AudioFrame, AudioProcessingModule
        from rtc_aec import apm_options

        self._clock = clock
        self._audio_frame = AudioFrame
        self._apm = AudioProcessingModule(**apm_options())
        self._capture = deque(maxlen=8)
        self._capture_event = threading.Event()
        self._capture_sequence = count()
        self._next_capture = 0
        self._capture_pending = bytearray()

        jb_ms = max(0.0, float(jitter_buffer_ms))
        hw_ms = max(jb_ms, float(high_water_ms))
        tw_ms = min(hw_ms, max(0.0, float(target_water_ms)))
        self._jitter_buffer = PlaybackJitterBuffer(
            jitter_buffer_ms=jb_ms,
            high_water_ms=hw_ms,
            target_water_ms=tw_ms,
            max_buffer_wait_ms=max_buffer_wait_ms,
            clock=self._now,
        )
        if queue_cap_ms is not None:
            self._queue_cap_ms = max(20.0, float(queue_cap_ms))
        elif jb_ms > 0.0:
            self._queue_cap_ms = max(
                jb_ms + 80.0,
                min(float(DEFAULT_AI_QUEUE_CAP_MS), max(jb_ms, hw_ms - 40.0)),
            )
        else:
            self._queue_cap_ms = 80.0
        self._start_cushion_ms = min(float(DEFAULT_AI_START_CUSHION_MS), jb_ms)

        self._playback_lock = threading.Lock()
        self._playback_space_event = threading.Event()
        self._playback_space_event.set()
        self._playback_pending = bytearray()
        self._playback_pos = 0
        self._playback_active = False
        self._play_not_before: "float | None" = None
        self._flush_requested = False
        self._last_out_sample = 0
        self._need_fade_in = jb_ms > 0.0
        self._cb_silence = b""
        self._cb_scratch = bytearray()
        self._buf_underflow_count = 0
        self._hw_underflow_count = 0
        self._playback_dropped = 0
        self.playback_rate = self.sample_rate
        self._input_latency_sec = 0.0
        self._output_latency_sec = 0.0

        self._render = deque(maxlen=32)
        self._render_sequence = count()
        self._next_render = 0
        self._render_pending = bytearray()
        self._render_resampler: "AudioResampler | None" = None
        self._render_resampler_rate = self.sample_rate
        self._render_delay = 0.0

    def _now(self) -> float:
        return time.monotonic() if self._clock is None else self._clock()

    def set_input_latency_ms(self, latency_ms: float) -> None:
        """Set PortAudio input stream latency floor (ms) for AEC3 delay estimation."""
        try:
            val = float(latency_ms)
        except (TypeError, ValueError):
            val = 0.0
        self._input_latency_sec = max(0.0, min(0.5, val / 1000.0))

    def set_output_latency_ms(self, latency_ms: float) -> None:
        """Set PortAudio output stream latency floor (ms) for AEC3 delay estimation."""
        try:
            val = float(latency_ms)
        except (TypeError, ValueError):
            val = 0.0
        self._output_latency_sec = max(0.0, min(0.5, val / 1000.0))

    @property
    def input_latency_ms(self) -> float:
        return self._input_latency_sec * 1000.0

    @property
    def output_latency_ms(self) -> float:
        return self._output_latency_sec * 1000.0

    @property
    def buf_underflows(self) -> int:
        return self._buf_underflow_count

    @property
    def hw_underflows(self) -> int:
        return self._hw_underflow_count

    @property
    def playback_dropped(self) -> int:
        return self._playback_dropped

    def _pending_bytes_locked(self) -> int:
        return max(0, len(self._playback_pending) - self._playback_pos)

    def playback_buffered_ms(self) -> float:
        rate = self.playback_rate
        jb_ms = self._jitter_buffer.buffered_ms
        if rate <= 0:
            return jb_ms
        with self._playback_lock:
            pending_bytes = self._pending_bytes_locked()
        return jb_ms + (pending_bytes * 1000.0 / (2.0 * rate))

    def input_callback(self, indata, _frames, timing, status):
        # PortAudio's stream clocks can differ. Translate each device time
        # using the interval from that stream's callback to its first sample,
        # floored by stream.latency to prevent hidden SRC/HAL buffering from
        # underestimating AEC3 delay.
        now = self._now()
        timing_age = 0.0
        if timing is not None:
            cur_t = getattr(timing, "currentTime", None)
            adc_t = getattr(timing, "inputBufferAdcTime", None)
            if isinstance(cur_t, (int, float)) and isinstance(adc_t, (int, float)):
                timing_age = max(0.0, min(0.5, cur_t - adc_t))
        age = max(timing_age, self._input_latency_sec)
        overflowed = bool(status is not None and getattr(status, "input_overflow", False))
        self._capture.append((next(self._capture_sequence), bytes(indata), now - age, overflowed))
        self._capture_event.set()

    def flush_playback(self) -> None:
        """Clear queued AI playback audio immediately (e.g. on user barge-in / round_end)."""
        with self._playback_lock:
            self._jitter_buffer.flush()
            had_audio = self._playback_active or self._pending_bytes_locked() > 0
            self._playback_pending.clear()
            self._playback_pos = 0
            self._playback_active = False
            self._play_not_before = None
            self._need_fade_in = True
            if had_audio:
                self._flush_requested = True
        self._playback_space_event.set()

    def output_callback(self, outdata, _frames, timing, status):
        now = self._now()
        timing_lead = 0.0
        if timing is not None:
            cur_t = getattr(timing, "currentTime", None)
            dac_t = getattr(timing, "outputBufferDacTime", None)
            if isinstance(cur_t, (int, float)) and isinstance(dac_t, (int, float)):
                timing_lead = max(0.0, min(0.5, dac_t - cur_t))
        lead = max(timing_lead, self._output_latency_sec)
        hw_underflow = bool(status is not None and getattr(status, "output_underflow", False))
        if hw_underflow:
            self._hw_underflow_count += 1

        size = len(outdata)
        if size <= 0:
            return
        total_samples = size // 2
        rate = self.playback_rate
        if len(self._cb_silence) != size:
            self._cb_silence = bytes(size)

        pcm = None
        partial = None
        do_fade_in = False
        do_splice_fade = False
        fade_out_from = 0
        rearm_jb = False

        with self._playback_lock:
            if self._flush_requested:
                self._flush_requested = False
                self._playback_pending.clear()
                self._playback_pos = 0
                self._playback_active = False
                self._play_not_before = None
                self._need_fade_in = True
                fade_out_from = self._last_out_sample
                self._last_out_sample = 0
            else:
                ready_to_pull = (
                    self._playback_active
                    or self._play_not_before is None
                    or now >= self._play_not_before
                )
                if ready_to_pull:
                    while self._pending_bytes_locked() < size:
                        chunk, _sr, ev = self._jitter_buffer.pop_ready(timeout=0.0)
                        if ev == "flushed":
                            continue
                        if ev in ("buffering", "empty", "closed") or chunk is None:
                            break
                        if ev == "audio_splice" and self._playback_active:
                            do_splice_fade = True
                        self._playback_pending.extend(chunk)
                    avail = self._pending_bytes_locked()
                    if avail > 0 and not self._playback_active:
                        self._playback_active = True
                        self._play_not_before = None

                if self._playback_active:
                    avail = self._pending_bytes_locked()
                    if avail >= size:
                        start = self._playback_pos
                        end = start + size
                        if len(self._cb_scratch) != size:
                            self._cb_scratch = bytearray(size)
                        self._cb_scratch[:] = memoryview(self._playback_pending)[start:end]
                        pcm = self._cb_scratch
                        self._playback_pos = end
                        if self._playback_pos == len(self._playback_pending):
                            self._playback_pending.clear()
                            self._playback_pos = 0
                        elif self._playback_pos >= 16384:
                            del self._playback_pending[:self._playback_pos]
                            self._playback_pos = 0
                        do_fade_in = self._need_fade_in
                        self._need_fade_in = False
                    elif avail > 0:
                        partial = bytes(self._playback_pending[self._playback_pos:])
                        self._playback_pending.clear()
                        self._playback_pos = 0
                        do_fade_in = self._need_fade_in
                        self._playback_active = False
                        self._play_not_before = None
                        self._need_fade_in = True
                        self._buf_underflow_count += 1
                        rearm_jb = True
                    else:
                        self._playback_active = False
                        self._play_not_before = None
                        self._need_fade_in = True
                        self._buf_underflow_count += 1
                        fade_out_from = self._last_out_sample
                        self._last_out_sample = 0
                        rearm_jb = True

        if rearm_jb:
            self._jitter_buffer.enter_buffering_if_empty()

        if pcm is not None:
            if do_fade_in:
                render_pcm = desktop_sound.apply_fade_in(pcm, self.fade_ms, rate, start_sample=0)
            elif do_splice_fade:
                render_pcm = desktop_sound.apply_fade_in(
                    pcm, self.fade_ms, rate, start_sample=self._last_out_sample,
                )
            else:
                render_pcm = bytes(pcm)
            if len(render_pcm) >= 2:
                self._last_out_sample = int.from_bytes(render_pcm[-2:], "little", signed=True)
        elif partial is not None:
            if do_fade_in:
                partial = desktop_sound.apply_fade_in(partial, self.fade_ms, rate, start_sample=0)
            usable = (len(partial) // 2) * 2
            partial = partial[:usable]
            rem_samples = max(0, (size - len(partial)) // 2)
            fade_samples = max(1, int(round(rate * self.fade_ms / 1000.0)))
            last_s = (
                int.from_bytes(partial[-2:], "little", signed=True)
                if len(partial) >= 2 else self._last_out_sample
            )
            if rem_samples >= fade_samples:
                tail = desktop_sound.make_fade_out_tail(last_s, self.fade_ms, rate, rem_samples)
                render_pcm = (partial + tail)[:size]
            else:
                render_pcm = desktop_sound.apply_fade_out(partial, self.fade_ms, rate)
            if len(render_pcm) < size:
                render_pcm = render_pcm + self._cb_silence[:size - len(render_pcm)]
            self._last_out_sample = 0
        elif fade_out_from != 0:
            render_pcm = desktop_sound.make_fade_out_tail(
                fade_out_from, self.fade_ms, rate, total_samples,
            )
        else:
            render_pcm = self._cb_silence

        outdata[:] = render_pcm
        self._render.append((next(self._render_sequence), render_pcm, now + lead, hw_underflow))
        if self.playback_buffered_ms() < self._queue_cap_ms:
            self._playback_space_event.set()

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

    def queue_playback(self, pcm, stream, stop, *, cancelled=None):
        if not pcm:
            return
        while not stop.is_set():
            if not stream.active:
                raise RuntimeError("AI audio output stream stopped")
            if cancelled is not None and cancelled.is_set():
                return
            if self.playback_buffered_ms() < self._queue_cap_ms:
                rate = self.playback_rate or self.sample_rate
                with self._playback_lock:
                    # Serialize the final cancellation check and push with flush_playback.
                    if cancelled is not None and cancelled.is_set():
                        return
                    if (
                        self._start_cushion_ms > 0.0
                        and not self._playback_active
                        and self._pending_bytes_locked() == 0
                        and self._play_not_before is None
                    ):
                        self._play_not_before = self._now() + (self._start_cushion_ms / 1000.0)
                    dropped = self._jitter_buffer.push(pcm, rate)
                    self._playback_dropped += dropped
                if self.playback_buffered_ms() >= self._queue_cap_ms:
                    self._playback_space_event.clear()
                return
            self._playback_space_event.wait(timeout=0.005)
            self._playback_space_event.clear()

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
                self._render_delay = frame_time - self._now()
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
            delay = self._render_delay + self._now() - frame_time
            self._apm.set_stream_delay_ms(max(0, min(500, round(delay * 1000))))
            self._apm.process_stream(frame)
            cleaned.extend(frame.data.cast("B"))
            frame_time += self.frame_ms / 1000
        return bytes(cleaned)

    def close(self):
        self._jitter_buffer.close()
        self._playback_space_event.set()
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
