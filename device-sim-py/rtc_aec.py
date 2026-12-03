"""SpeexDSP echo cancellation using the PCM actually sent to the speaker."""

import audioop
from collections import deque
import ctypes as C
from ctypes.util import find_library
import os
from pathlib import Path
import sys
import threading
import time


def _load_library():
    if bundle := getattr(sys, "_MEIPASS", None):
        name = "libspeexdsp.dll" if sys.platform == "win32" else "libspeexdsp.1.dylib"
        return C.CDLL(str(Path(bundle) / "aec" / name))
    if override := os.environ.get("XIAOTAI_SPEEXDSP_LIBRARY"):
        return C.CDLL(str(Path(override).expanduser().resolve()))
    if sys.platform == "darwin":
        return C.CDLL("/opt/homebrew/opt/speexdsp/lib/libspeexdsp.1.dylib")
    name = find_library("libspeexdsp" if sys.platform == "win32" else "speexdsp")
    if not name:
        raise OSError("SpeexDSP library is unavailable")
    return C.CDLL(name)


class AcousticEchoCanceller:
    def __init__(self, sample_rate=16000):
        self.sample_rate = sample_rate
        self.samples = sample_rate // 50
        self.frame_bytes = self.samples * 2
        self._references = deque(maxlen=64)
        self._lock = threading.Lock()
        self._render_end = 0
        self._capture_end = 0
        self._source_rate = sample_rate
        self._resample_state = None
        self._lib = lib = _load_library()
        lib.speex_echo_state_init.argtypes = (C.c_int, C.c_int)
        lib.speex_echo_state_init.restype = C.c_void_p
        lib.speex_echo_state_destroy.argtypes = (C.c_void_p,)
        lib.speex_echo_state_destroy.restype = None
        lib.speex_echo_ctl.argtypes = (C.c_void_p, C.c_int, C.c_void_p)
        lib.speex_echo_ctl.restype = C.c_int
        pcm = C.POINTER(C.c_int16)
        lib.speex_echo_cancellation.argtypes = (C.c_void_p, pcm, pcm, pcm)
        lib.speex_echo_cancellation.restype = None
        self._array = C.c_int16 * self.samples
        self._output = self._array()
        self._state = lib.speex_echo_state_init(self.samples, sample_rate // 5)
        if not self._state:
            raise RuntimeError("SpeexDSP echo state could not be allocated")
        if lib.speex_echo_ctl(self._state, 24, C.byref(C.c_int(sample_rate))):
            self.close()
            raise RuntimeError("SpeexDSP rejected the AEC sampling rate")

    def feed_far_end(self, pcm, source_rate):
        now = round(time.monotonic() * self.sample_rate)
        with self._lock:
            if not self._state or not pcm:
                return
            if source_rate != self._source_rate or now > self._render_end + self.samples:
                self._resample_state = None
                self._source_rate = source_rate
            if source_rate != self.sample_rate:
                pcm, self._resample_state = audioop.ratecv(
                    pcm, 2, 1, source_rate, self.sample_rate, self._resample_state)
            # Blocking playback writes may submit the next buffer slightly early.
            start = self._render_end if abs(now - self._render_end) <= self.samples // 2 else now
            self._render_end = start + len(pcm) // 2
            self._references.append((start, pcm))

    def process(self, pcm):
        if not pcm or len(pcm) % self.frame_bytes:
            return pcm
        now = round(time.monotonic() * self.sample_rate)
        with self._lock:
            if not self._state:
                return pcm
            start = now - len(pcm) // 2
            if abs(start - self._capture_end) <= self.samples // 2:
                start = self._capture_end
            self._capture_end = start + len(pcm) // 2
            result = bytearray()
            for offset in range(0, len(pcm), self.frame_bytes):
                render = self._reference(start + offset // 2)
                self._lib.speex_echo_cancellation(
                    self._state, self._array.from_buffer_copy(pcm, offset), render, self._output)
                result.extend(bytes(self._output))
            return bytes(result)

    def _reference(self, start):
        end = start + self.samples
        result = bytearray(self.frame_bytes)
        while self._references:
            first_start, first_pcm = self._references[0]
            if first_start + len(first_pcm) // 2 > start:
                break
            self._references.popleft()
        for render_start, pcm in self._references:
            overlap_start = max(start, render_start)
            overlap_end = min(end, render_start + len(pcm) // 2)
            if overlap_start < overlap_end:
                result[2*(overlap_start-start):2*(overlap_end-start)] = (
                    pcm[2*(overlap_start-render_start):2*(overlap_end-render_start)])
        return self._array.from_buffer_copy(result)

    def close(self):
        with self._lock:
            if self._state:
                self._lib.speex_echo_state_destroy(self._state)
                self._state = None
            self._references.clear()


def create_desktop_aec(info, warn, sample_rate=16000):
    if sys.platform not in ("win32", "darwin"):
        return None
    try:
        echo = AcousticEchoCanceller(sample_rate)
    except (OSError, AttributeError, RuntimeError) as exc:
        warn(f"SpeexDSP AEC 不可用: {exc}")
        return None
    info("SpeexDSP AEC 已启用")
    return echo
