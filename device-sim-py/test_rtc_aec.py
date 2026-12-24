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

    def test_stream_delay_uses_dac_and_adc_latencies_with_10ms_subframe_stepping(self):
        apm = Mock()
        frame = Mock(side_effect=lambda pcm, *_args: SimpleNamespace(data=memoryview(pcm)))
        rtc = SimpleNamespace(AudioFrame=frame, AudioProcessingModule=Mock(return_value=apm))
        with patch.dict(sys.modules, {"livekit.rtc": rtc}):
            echo = AcousticEchoCanceller(sample_rate=16000)
        self.addCleanup(echo.close)

        pcm_20ms = b"\x01\x02" * 320
        pcm_40ms = b"\x03\x04" * 640
        # Speaker DAC latency = 40ms; feed 20ms (2 subframes -> render leads 40ms, 50ms).
        with patch("rtc_aec.time.monotonic", return_value=10.000):
            echo.feed_far_end(pcm_20ms, source_rate=16000, output_delay_ms=40.0)
        # Process 40ms (4 subframes) with Mic ADC latency = 30ms.
        # Subframes captured at ages 60, 50, 40, 30ms -> delays = 50 + [60, 50, 40, 30] = [110, 100, 90, 80].
        with patch("rtc_aec.time.monotonic", return_value=10.005):
            echo.process(pcm_40ms, input_delay_ms=30.0)

        delays = [call.args[0] for call in apm.set_stream_delay_ms.call_args_list]
        self.assertEqual(delays, [110, 100, 90, 80])

    def test_stream_delay_clamped_to_0_500_ms_and_resamples_48k_far_end(self):
        apm = Mock()
        frame = Mock(side_effect=lambda pcm, *_args: SimpleNamespace(data=memoryview(pcm)))
        rtc = SimpleNamespace(AudioFrame=frame, AudioProcessingModule=Mock(return_value=apm))
        with patch.dict(sys.modules, {"livekit.rtc": rtc}):
            echo = AcousticEchoCanceller(sample_rate=16000)
        self.addCleanup(echo.close)

        # Feed 20ms @ 48kHz (960 samples) -> must produce 2x10ms reverse frames at 16kHz.
        pcm_48k_20ms = bytes(960 * 2)
        with patch("rtc_aec.time.monotonic", return_value=20.000):
            echo.feed_far_end(pcm_48k_20ms, source_rate=48000, output_delay_ms=400.0)
        self.assertEqual(apm.process_reverse_stream.call_count, 2)

        # Huge input delay -> clamped to 500ms.
        with patch("rtc_aec.time.monotonic", return_value=20.010):
            echo.process(bytes(320), input_delay_ms=300.0)
        self.assertEqual(apm.set_stream_delay_ms.call_args.args[0], 500)

        # Negative timing -> clamped to 0ms.
        with patch("rtc_aec.time.monotonic", return_value=20.010):
            echo.feed_far_end(bytes(320), source_rate=16000, dac_time=19.900)
            echo.process(bytes(320), adc_time=20.100)
        self.assertEqual(apm.set_stream_delay_ms.call_args.args[0], 0)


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

    def test_output_callback_fades_out_on_underflow_and_fades_in_on_resume(self):
        apm = Mock()
        frame = Mock(side_effect=lambda pcm, *_args: SimpleNamespace(data=memoryview(pcm)))
        rtc = SimpleNamespace(AudioFrame=frame, AudioProcessingModule=Mock(return_value=apm))
        with patch.dict(sys.modules, {"livekit.rtc": rtc}):
            audio = WebRtcAiAudio()
        self.addCleanup(audio.close)

        stream = SimpleNamespace(active=True)
        stop = threading.Event()
        status = SimpleNamespace(input_overflow=False, output_underflow=False)
        timing = SimpleNamespace(currentTime=10.0, outputBufferDacTime=10.02)
        tone = np.full(audio.frame_samples, 16000, dtype=np.int16).tobytes()
        out = bytearray(audio.frame_bytes)

        # 1) Play one full frame cleanly.
        audio.queue_playback(tone, stream, stop)
        audio.output_callback(out, audio.frame_samples, timing, status)
        self.assertEqual(bytes(out), tone)

        # 2) Queue empty -> underflow fades smoothly from 16000 down to 0 (no abrupt jump).
        audio.output_callback(out, audio.frame_samples, timing, status)
        fade_out = np.frombuffer(out, dtype=np.int16)
        self.assertGreater(int(fade_out[0]), 12000)
        self.assertEqual(int(fade_out[-1]), 0)
        self.assertLess(int(np.max(np.abs(np.diff(fade_out.astype(np.int32))))), 500)

        # 3) Resume after underflow -> fades smoothly in from 0 up to 16000.
        audio.queue_playback(tone, stream, stop)
        audio.output_callback(out, audio.frame_samples, timing, status)
        fade_in = np.frombuffer(out, dtype=np.int16)
        self.assertEqual(int(fade_in[0]), 0)
        self.assertEqual(int(fade_in[-1]), 16000)
        self.assertLess(int(np.max(np.abs(np.diff(fade_in.astype(np.int32))))), 500)

    def test_flush_playback_clears_queued_audio_with_fade_out(self):
        apm = Mock()
        frame = Mock(side_effect=lambda pcm, *_args: SimpleNamespace(data=memoryview(pcm)))
        rtc = SimpleNamespace(AudioFrame=frame, AudioProcessingModule=Mock(return_value=apm))
        with patch.dict(sys.modules, {"livekit.rtc": rtc}):
            audio = WebRtcAiAudio()
        self.addCleanup(audio.close)

        stream = SimpleNamespace(active=True)
        stop = threading.Event()
        status = SimpleNamespace(input_overflow=False, output_underflow=False)
        timing = SimpleNamespace(currentTime=10.0, outputBufferDacTime=10.02)
        tone = np.full(audio.frame_samples, 16000, dtype=np.int16).tobytes()
        out = bytearray(audio.frame_bytes)

        for _ in range(3):
            audio.queue_playback(tone, stream, stop)
        audio.output_callback(out, audio.frame_samples, timing, status)
        self.assertEqual(bytes(out), tone)

        # User interrupts -> flush drops remaining queued frames and fades smoothly to 0.
        audio.flush_playback()
        audio.output_callback(out, audio.frame_samples, timing, status)
        flushed = np.frombuffer(out, dtype=np.int16)
        self.assertGreater(int(flushed[0]), 12000)
        self.assertEqual(int(flushed[-1]), 0)

        # Next callback is pure silence (no stale queued tail!).
        audio.output_callback(out, audio.frame_samples, timing, status)
        self.assertEqual(bytes(out), bytes(audio.frame_bytes))
