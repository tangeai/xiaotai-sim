"""Process-wide PCM gain shared by local microphone and speaker paths."""
from __future__ import annotations

import audioop
import threading
import time
import wave

import numpy as np

muted = False
volume = 100

DEFAULT_GAIN_RAMP_MS = 5.0
DEFAULT_FADE_MS = 4.0


class GainSmoother:
    """Stateful sample-level linear gain ramp (~5 ms) to prevent volume/mute clicks."""

    def __init__(self, ramp_ms: float = DEFAULT_GAIN_RAMP_MS):
        self.ramp_ms = max(0.0, float(ramp_ms))
        self._lock = threading.Lock()
        self._current_gain: "float | None" = None

    @property
    def current_gain(self) -> "float | None":
        with self._lock:
            return self._current_gain

    def reset(self, initial_gain: "float | None" = None) -> None:
        with self._lock:
            self._current_gain = None if initial_gain is None else max(0.0, float(initial_gain))

    def apply(
        self,
        data: bytes,
        target_gain: float,
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> bytes:
        if not data:
            return b""
        target = max(0.0, float(target_gain))
        frame_bytes = 2 * max(1, int(channels))
        usable = (len(data) // frame_bytes) * frame_bytes
        if usable == 0:
            return bytes(data)

        with self._lock:
            if self._current_gain is None:
                self._current_gain = target
            start = self._current_gain
            if abs(start - target) <= 1e-6 or self.ramp_ms <= 0.0:
                self._current_gain = target
                if target == 1.0:
                    return data if isinstance(data, bytes) else bytes(data)
                if target == 0.0:
                    return bytes(len(data))
                return audioop.mul(data, 2, target)

            n_frames = usable // frame_bytes
            ramp_frames = max(1, int(round(sample_rate * self.ramp_ms / 1000.0)))
            if n_frames >= ramp_frames:
                end = target
                ramp = np.linspace(start, target, ramp_frames, dtype=np.float32)
                if n_frames > ramp_frames:
                    gains = np.empty(n_frames, dtype=np.float32)
                    gains[:ramp_frames] = ramp
                    gains[ramp_frames:] = target
                else:
                    gains = ramp
            else:
                frac = n_frames / float(ramp_frames)
                end = start + (target - start) * frac
                gains = np.linspace(start, end, n_frames, dtype=np.float32)
            self._current_gain = end

        samples = np.frombuffer(data, dtype=np.int16, count=usable // 2)
        if channels > 1:
            scaled = samples.reshape(n_frames, channels).astype(np.float32) * gains[:, None]
            out = np.clip(np.rint(scaled), -32768.0, 32767.0).astype(np.int16).tobytes()
        else:
            scaled = samples.astype(np.float32) * gains
            out = np.clip(np.rint(scaled), -32768.0, 32767.0).astype(np.int16).tobytes()
        if usable < len(data):
            return out + bytes(data[usable:])
        return out


def apply_fade_in(
    data: bytes,
    fade_ms: float = DEFAULT_FADE_MS,
    sample_rate: int = 16000,
    *,
    start_sample: int = 0,
    channels: int = 1,
) -> bytes:
    """Linearly ramp/crossfade the start of a PCM buffer from start_sample into the audio."""
    if not data or fade_ms <= 0.0 or sample_rate <= 0:
        return bytes(data)
    frame_bytes = 2 * max(1, int(channels))
    n_frames = len(data) // frame_bytes
    if n_frames <= 0:
        return bytes(data)
    fade_frames = min(n_frames, max(1, int(round(sample_rate * fade_ms / 1000.0))))
    samples = np.frombuffer(data, dtype=np.int16, count=n_frames * channels).copy()
    alpha = np.linspace(0.0, 1.0, fade_frames, endpoint=False, dtype=np.float32)
    if channels > 1:
        view = samples.reshape(n_frames, channels)
        head = view[:fade_frames].astype(np.float32)
        blended = float(start_sample) * (1.0 - alpha[:, None]) + head * alpha[:, None]
        view[:fade_frames] = np.clip(np.rint(blended), -32768.0, 32767.0).astype(np.int16)
    else:
        head = samples[:fade_frames].astype(np.float32)
        blended = float(start_sample) * (1.0 - alpha) + head * alpha
        samples[:fade_frames] = np.clip(np.rint(blended), -32768.0, 32767.0).astype(np.int16)
    usable = n_frames * frame_bytes
    out = samples.tobytes()
    return out if usable == len(data) else out + bytes(data[usable:])


def apply_fade_out(
    data: bytes,
    fade_ms: float = DEFAULT_FADE_MS,
    sample_rate: int = 16000,
    *,
    channels: int = 1,
) -> bytes:
    """Linearly ramp the tail of a PCM buffer down to 0."""
    if not data or fade_ms <= 0.0 or sample_rate <= 0:
        return bytes(data)
    frame_bytes = 2 * max(1, int(channels))
    n_frames = len(data) // frame_bytes
    if n_frames <= 0:
        return bytes(data)
    fade_frames = min(n_frames, max(1, int(round(sample_rate * fade_ms / 1000.0))))
    samples = np.frombuffer(data, dtype=np.int16, count=n_frames * channels).copy()
    alpha = np.linspace(1.0, 0.0, fade_frames, endpoint=True, dtype=np.float32)
    if channels > 1:
        view = samples.reshape(n_frames, channels)
        tail = view[-fade_frames:].astype(np.float32) * alpha[:, None]
        view[-fade_frames:] = np.clip(np.rint(tail), -32768.0, 32767.0).astype(np.int16)
    else:
        tail = samples[-fade_frames:].astype(np.float32) * alpha
        samples[-fade_frames:] = np.clip(np.rint(tail), -32768.0, 32767.0).astype(np.int16)
    usable = n_frames * frame_bytes
    out = samples.tobytes()
    return out if usable == len(data) else out + bytes(data[usable:])


def make_fade_out_tail(
    last_sample: int,
    fade_ms: float,
    sample_rate: int,
    total_samples: int,
    *,
    channels: int = 1,
) -> bytes:
    """Create a silence block whose prefix smoothly decays from last_sample to 0."""
    total_samples = max(0, int(total_samples))
    channels = max(1, int(channels))
    if total_samples == 0:
        return b""
    if last_sample == 0 or fade_ms <= 0.0 or sample_rate <= 0:
        return bytes(total_samples * channels * 2)
    fade_frames = min(total_samples, max(1, int(round(sample_rate * fade_ms / 1000.0))))
    out = np.zeros(total_samples, dtype=np.int16)
    # Decay strictly below last_sample down to 0 over fade_frames.
    ramp = np.linspace(float(last_sample), 0.0, fade_frames + 1, dtype=np.float32)[1:]
    out[:fade_frames] = np.clip(np.rint(ramp), -32768.0, 32767.0).astype(np.int16)
    if channels > 1:
        out = np.repeat(out, channels)
    return out.tobytes()


_mic_smoother = GainSmoother(ramp_ms=DEFAULT_GAIN_RAMP_MS)
_spk_smoother = GainSmoother(ramp_ms=DEFAULT_GAIN_RAMP_MS)


def reset_smoothers() -> None:
    """Reset process-wide gain smoothers (used when restarting streams or in tests)."""
    _mic_smoother.reset()
    _spk_smoother.reset()


def microphone_pcm(data, sample_rate: int = 16000, channels: int = 1):
    return _mic_smoother.apply(
        data, 0.0 if muted else 1.0, sample_rate=sample_rate, channels=channels
    )


def speaker_pcm(data, sample_rate: int = 16000, channels: int = 1):
    return _spk_smoother.apply(
        data, max(0.0, volume / 100.0), sample_rate=sample_rate, channels=channels
    )


def play_binding(pcm, device, cancelled):
    """Play one announcement on the selected output, including native-rate devices."""
    _play_pcm(pcm, 8000, device, cancelled)


def play_ringtone(path, device, cancelled, volume_percent):
    with wave.open(str(path), "rb") as source:
        rate = source.getframerate()
        pcm = source.readframes(source.getnframes())
    _play_pcm(pcm, rate, device, cancelled, volume_percent)


def _resolve_playback_device(device):
    """Resolve a speaker key/index/None into a PortAudio output index for this process."""
    if device is None or device == "":
        return None
    if isinstance(device, int):
        return device
    from media_devices import resolve_audio_output_index
    return resolve_audio_output_index(device, refresh_on_miss=True)


def _play_pcm(pcm, source_rate, device, cancelled, volume_percent=None):
    from audio_device import open_output_stream
    from audio_resampler import AudioResampler
    if cancelled.is_set():
        return
    resolved = _resolve_playback_device(device)
    stream, rate = open_output_stream(resolved, target_rate=source_rate, channels=1)
    resampler = AudioResampler(source_rate, rate, channels=1) if source_rate != rate else None
    smoother = GainSmoother(ramp_ms=DEFAULT_GAIN_RAMP_MS) if volume_percent is not None else None
    try:
        shaped = pcm
        if shaped:
            shaped = apply_fade_in(shaped, DEFAULT_FADE_MS, source_rate, start_sample=0)
            shaped = apply_fade_out(shaped, DEFAULT_FADE_MS, source_rate)
        data = resampler.process(shaped) if resampler is not None else shaped
        if data and resampler is not None:
            data = apply_fade_in(data, DEFAULT_FADE_MS, rate, start_sample=0)
            data = apply_fade_out(data, DEFAULT_FADE_MS, rate)
        step_samples = max(1, rate // 50)
        step = step_samples * 2
        silence = bytes(step)
        gap_chunks = max(1, int(round(0.35 * rate / step_samples)))
        last_sample = 0
        with stream:
            while not cancelled.is_set():
                for start in range(0, len(data), step):
                    if cancelled.is_set():
                        if last_sample != 0:
                            tail = make_fade_out_tail(
                                last_sample, DEFAULT_FADE_MS, rate, step_samples,
                            )
                            try:
                                stream.write(tail)
                            except Exception:
                                stream.abort()
                        return
                    frame = data[start:start + step]
                    if smoother is not None:
                        frame = smoother.apply(frame, max(0.0, volume_percent() / 100.0), sample_rate=rate)
                    stream.write(frame)
                    last_sample = (
                        int.from_bytes(frame[-2:], "little", signed=True)
                        if len(frame) >= 2 else 0
                    )
                last_sample = 0
                if volume_percent is None:
                    if not cancelled.is_set():
                        stream.write(silence)
                    break
                # Keep the output stream fed with silence across the 0.35s ringtone gap
                # so PortAudio/CoreAudio never triggers write_underflow clicks.
                gap_start = time.monotonic()
                for _ in range(gap_chunks):
                    if cancelled.is_set():
                        return
                    stream.write(silence)
                elapsed = time.monotonic() - gap_start
                if elapsed < 0.02 and cancelled.wait(max(0.0, 0.35 - elapsed)):
                    break
    finally:
        if resampler is not None:
            resampler.close()
        stream.close()
