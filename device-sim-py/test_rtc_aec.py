import unittest
from unittest.mock import patch

import numpy as np

from rtc_aec import AcousticEchoCanceller


class AcousticEchoCancellerTests(unittest.TestCase):
    def test_cancels_delayed_playback_while_retaining_near_end_audio(self):
        try:
            echo = AcousticEchoCanceller()
        except OSError as exc:
            self.skipTest(str(exc))
        self.addCleanup(echo.close)
        sample_rate, block = echo.sample_rate, echo.samples
        rng = np.random.default_rng(42)
        playback = rng.normal(0, 4400, 420 * block).astype(np.int16)
        delay = 440
        reflected = np.pad(playback[:-delay] * .58, (delay, 0))
        speech = np.zeros(len(playback))
        speech[-sample_rate:] = 1400 * np.sin(2 * np.pi * 230 * np.arange(sample_rate) / sample_rate)
        microphone = (speech + reflected).astype(np.int16)

        frames = []
        for start in range(0, len(playback), block):
            end = start + block
            with patch("rtc_aec.time.monotonic", return_value=10 + start / sample_rate):
                echo.feed_far_end(playback[start:end].tobytes(), source_rate=sample_rate)
            with patch("rtc_aec.time.monotonic", return_value=10 + end / sample_rate):
                frames.append(echo.process(microphone[start:end].tobytes()))

        mixed = slice(-15000, -1000)
        cleaned = np.frombuffer(b"".join(frames), dtype=np.int16)[mixed]
        residual_power = np.mean((cleaned - speech[mixed]) ** 2)
        self.assertLess(residual_power, np.mean(reflected[mixed] ** 2) / 10)
        self.assertGreater(np.corrcoef(cleaned, speech[mixed])[0, 1], .85)
