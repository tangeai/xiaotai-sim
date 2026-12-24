import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from rtc_aec import AcousticEchoCanceller
from rtc_ai_aec import WebRtcAiAudio


class AcousticEchoCancellerTests(unittest.TestCase):
    def test_feeds_reverse_stream_and_processes_20ms_capture_with_webrtc_apm(self):
        apm = Mock()
        frame = Mock(side_effect=lambda pcm, *_args: SimpleNamespace(data=memoryview(pcm)))
        rtc = SimpleNamespace(AudioFrame=frame, AudioProcessingModule=Mock(return_value=apm))
        with patch.dict(sys.modules, {"livekit.rtc": rtc}):
            echo = AcousticEchoCanceller(sample_rate=16000)
        self.addCleanup(echo.close)

        pcm_20ms = b"\x01\x02" * 320
        with patch("rtc_aec.time.monotonic", return_value=10.00):
            echo.feed_far_end(pcm_20ms, source_rate=16000)
        with patch("rtc_aec.time.monotonic", return_value=10.02):
            out = echo.process(pcm_20ms)

        self.assertEqual(out, pcm_20ms)
        self.assertEqual(apm.process_reverse_stream.call_count, 2)
        self.assertEqual(apm.process_stream.call_count, 2)
        apm.set_stream_delay_ms.assert_called_with(20)

    def test_cancels_delayed_playback_while_retaining_near_end_audio(self):
        try:
            echo = AcousticEchoCanceller()
        except (ImportError, OSError) as exc:
            if sys.platform in ("win32", "darwin"):
                raise
            self.skipTest(str(exc))
        self.addCleanup(echo.close)
        sample_rate, block = echo.sample_rate, echo.samples
        rng = np.random.default_rng(115)
        playback = (rng.normal(size=600 * block) * 3600).astype(np.int16)
        delay = 4 * block
        reflected = np.pad(playback[:-delay] * .55, (delay, 0))
        speech = np.zeros(len(playback))
        speech_phase = 2 * np.pi * 190 * np.arange(100 * block) / sample_rate
        speech[500 * block:] = 4500 * np.sin(speech_phase)
        microphone = (reflected + speech).astype(np.int16)

        frames = []
        for start in range(0, len(playback), block):
            end = start + block
            with patch("rtc_aec.time.monotonic", return_value=10 + start / sample_rate):
                echo.feed_far_end(playback[start:end].tobytes(), source_rate=sample_rate)
            with patch("rtc_aec.time.monotonic", return_value=10 + end / sample_rate):
                frames.append(echo.process(microphone[start:end].tobytes()))

        result = np.frombuffer(b"".join(frames), dtype=np.int16).astype(float)
        echo_only = slice(450 * block, 500 * block)
        self.assertLess(np.mean(result[echo_only] ** 2), np.mean(reflected[echo_only] ** 2) / 10)
        double_talk = result[530 * block:]
        phase = speech_phase[30 * block:]
        near_end_amplitude = 2 * np.hypot(np.mean(double_talk * np.sin(phase)),
                                          np.mean(double_talk * np.cos(phase)))
        self.assertGreater(near_end_amplitude, .4 * 4500)

    def test_apm_enables_hpf_ns_agc_by_default_and_honors_env_overrides(self):
        import os

        for cls in (AcousticEchoCanceller, WebRtcAiAudio):
            with self.subTest(cls=cls.__name__):
                apm_cls = Mock(return_value=Mock())
                rtc = SimpleNamespace(AudioFrame=Mock(), AudioProcessingModule=apm_cls)
                with patch.dict(os.environ, {}, clear=True), \
                        patch.dict(sys.modules, {"livekit.rtc": rtc}):
                    inst = cls()
                    inst.close()
                apm_cls.assert_called_once_with(
                    echo_cancellation=True,
                    high_pass_filter=True,
                    noise_suppression=True,
                    auto_gain_control=True,
                )

                apm_cls.reset_mock()
                with patch.dict(os.environ, {
                    "XIAOTAI_AUDIO_HPF": "0",
                    "XIAOTAI_AUDIO_NS": "false",
                    "XIAOTAI_AUDIO_AGC": "off",
                }, clear=True), patch.dict(sys.modules, {"livekit.rtc": rtc}):
                    inst = cls()
                    inst.close()
                apm_cls.assert_called_once_with(
                    echo_cancellation=True,
                    high_pass_filter=False,
                    noise_suppression=False,
                    auto_gain_control=False,
                )


class WebRtcAiAudioTests(unittest.TestCase):
    def test_capture_gap_is_reported_on_first_retained_frame_and_clocks_align(self):
        apm = Mock()
        frame = Mock(side_effect=lambda pcm, *_args: SimpleNamespace(data=memoryview(pcm)))
        rtc = SimpleNamespace(AudioFrame=frame, AudioProcessingModule=Mock(return_value=apm))
        with patch.dict(sys.modules, {"livekit.rtc": rtc}):
            audio = WebRtcAiAudio()
        self.addCleanup(audio.close)

        pcm = bytes(audio.frame_bytes)
        status = SimpleNamespace(input_overflow=False, output_underflow=False)
        input_time = SimpleNamespace(currentTime=10.0, inputBufferAdcTime=9.99)
        output_time = SimpleNamespace(currentTime=20.0, outputBufferDacTime=20.02)
        with patch("rtc_ai_aec.time.monotonic", return_value=30.0):
            audio.output_callback(bytearray(pcm), audio.frame_samples, output_time, status)
            for _ in range(16):
                audio.input_callback(pcm, audio.frame_samples, input_time, status)
            capture = [audio.read_capture() for _ in range(8)]
            self.assertEqual([item[2] for item in capture], [True] + [False] * 7)
            audio.process_capture(*capture[0])
        apm.set_stream_delay_ms.assert_called_once_with(30)
        apm.process_reverse_stream.assert_called_once()

    def test_timed_playback_reference_cancels_echo_and_preserves_near_end_speech(self):
        try:
            audio = WebRtcAiAudio()
        except ImportError as exc:
            if sys.platform in ("win32", "darwin"):
                raise
            self.skipTest(str(exc))
        self.addCleanup(audio.close)

        samples = audio.frame_samples
        render = (np.random.default_rng(115).normal(size=600 * samples) * 3600).astype(np.int16)
        delay = 4 * samples
        echo = np.pad(render[:-delay] * .55, (delay, 0))
        speech = np.zeros(len(render))
        speech_phase = 2 * np.pi * 190 * np.arange(100 * samples) / audio.sample_rate
        speech[500 * samples:] = 4500 * np.sin(speech_phase)
        microphone = (echo + speech).astype(np.int16)

        stream = SimpleNamespace(active=True)
        stop = threading.Event()
        status = SimpleNamespace(input_overflow=False, output_underflow=False)
        output = bytearray(audio.frame_bytes)
        cleaned = bytearray()
        with patch("rtc_ai_aec.time.monotonic") as now:
            for block in range(600):
                start = block * samples
                end = start + samples
                clock = 10 + block * audio.frame_ms / 1000
                now.return_value = clock
                timing = SimpleNamespace(currentTime=clock, outputBufferDacTime=clock + .02,
                                         inputBufferAdcTime=clock - .01)
                pcm = render[start:end].tobytes()
                audio.queue_playback(pcm, stream, stop)
                audio.output_callback(output, samples, timing, status)
                self.assertEqual(output, pcm)
                audio.input_callback(microphone[start:end].tobytes(), samples, timing, status)
                cleaned.extend(audio.process_capture(*audio.read_capture()))

        result = np.frombuffer(cleaned, dtype=np.int16).astype(float)
        echo_only = slice(450 * samples, 500 * samples)
        self.assertLess(np.mean(result[echo_only] ** 2), np.mean(echo[echo_only] ** 2) / 10)
        double_talk = result[530 * samples:]
        phase = speech_phase[30 * samples:]
        near_end_amplitude = 2 * np.hypot(np.mean(double_talk * np.sin(phase)),
                                         np.mean(double_talk * np.cos(phase)))
        self.assertGreater(near_end_amplitude, .4 * 4500)
