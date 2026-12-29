"""Exercise hardware failure recovery without requiring PortAudio or a device."""
import importlib.util
from pathlib import Path
import threading
import tempfile
import json
import sys
import os
import types
import unittest
from unittest import mock


class AiHardwareFailureTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            "ai_hw_under_test", Path(__file__).with_name("rtc_ai_hw.py"))
        self.ai = importlib.util.module_from_spec(spec)
        fake_audio = types.SimpleNamespace(default=types.SimpleNamespace(device=(0, 1)))
        # Replace only sounddevice: restoring all sys.modules would unload NumPy
        # imported by rtc_echo_gate, which cannot be reimported on Windows.
        previous = sys.modules.get('sounddevice')
        sys.modules['sounddevice'] = fake_audio
        try:
            spec.loader.exec_module(self.ai)
        finally:
            if previous is None:
                sys.modules.pop('sounddevice', None)
            else:
                sys.modules['sounddevice'] = previous
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.record_dir = Path(temp.name)
        self.ai.configure_receive_dir(str(self.record_dir))
        self.ai._device_id = 'test-device'
        self.convert = mock.Mock()
        mock.patch.dict(self.ai.AudioRecorder.close.__globals__,
                        convert_audio_to_wav=self.convert).start()
        self.ai._callback_guard.start()
        self.ai._session_generation = 7
        self.ai._session_state = "IN_CALL"
        self.ai._active_hconn = 123
        self.ended = mock.Mock()
        self.ai.set_session_end_callback(self.ended)
        self.disconnect = mock.patch.object(self.ai.sdk, 'TiRtcDisconnect', return_value=0).start()
        mock.patch.object(self.ai.sdk, 'TiRtcSendCommand', return_value=0).start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.ai._callback_guard.close)

    def test_microphone_failure_releases_session(self):
        with mock.patch('audio_device.open_input_stream', side_effect=OSError('injected')):
            self.ai._mic_stream_worker(123, 7)
        self.ai._callback_guard.wait_for_all()
        self.assertEqual(self.ai.get_state(), 'IDLE')
        self.ended.assert_called_once_with()

    def test_remote_disconnect_stops_media_before_releasing_connection(self):
        events = mock.Mock()
        self.ai._stream_thread = mock.Mock()
        self.ai._play_thread = mock.Mock()
        self.ai._stream_thread.join.side_effect = events.stop_mic
        self.ai._play_thread.join.side_effect = events.stop_speaker
        self.ai._stream_thread.is_alive.return_value = False
        self.ai._play_thread.is_alive.return_value = False
        self.disconnect.side_effect = events.disconnect
        self.ended.side_effect = events.finished
        self.ai._schedule_disconnect_after_callback(123)
        self.ai._callback_guard.wait_for_all()
        self.assertEqual([call[0] for call in events.mock_calls],
                         ["stop_mic", "stop_speaker", "disconnect", "finished"])
        self.disconnect.assert_called_once()

    def test_speaker_failure_releases_session(self):
        with mock.patch('audio_device.open_output_stream', side_effect=OSError('injected')):
            self.ai._speaker_play_worker(7)
        self.ai._callback_guard.wait_for_all()
        self.assertEqual(self.ai.get_state(), 'IDLE')
        self.ended.assert_called_once_with()

    def test_downlink_opus_is_saved_and_finalized_even_when_playback_fails(self):
        from ai_audio_codec import AudioCodec, validate_live_codecs
        try:
            validate_live_codecs('opus_16khz', 'opus_16khz')
        except RuntimeError as exc:
            if sys.platform == 'win32' or os.environ.get('REQUIRE_AI_CODECS') == '1':
                raise
            self.skipTest(str(exc))
        self.ai._down_audio_format = 'opus_16khz'
        with AudioCodec('opus_16khz', encode=True) as encoder:
            packet = encoder.encode(bytes(640))
            spec = encoder.spec
        for fail in (False, True):
            with self.subTest(playback_failure=fail):
                spk = mock.MagicMock()
                if fail:
                    spk.write.side_effect = OSError('speaker disconnected')
                self.ai._handle_audio(packet, spec.media, spec.sample_rate, spec.flags)
                if not fail:
                    self.ai._play_queue.put(None)
                with mock.patch('audio_device.open_output_stream', return_value=(spk, 16000)), \
                        mock.patch.object(self.ai.sd, 'query_devices', create=True, return_value={'name': 'test'}), \
                        mock.patch.object(self.ai, '_media_failed') as failed:
                    self.ai._speaker_play_worker(7)
                self.assertEqual(failed.call_count, int(fail))
        recordings = list((self.record_dir / 'test-device').glob('ai_*.raw'))
        self.assertEqual(len(recordings), 2)
        for raw in recordings:
            self.assertEqual(raw.read_bytes(), packet)
            self.assertTrue(raw.with_suffix('.opus').read_bytes().startswith(b'OggS'))
            metadata = json.loads(raw.with_suffix('.fmt.json').read_text())
            self.assertEqual(metadata['encoding'], 'opus')
            self.assertEqual(metadata['sample_rate'], 16000)
        self.assertEqual(self.convert.call_count, 2)

    def test_recording_failure_does_not_interrupt_playback(self):
        spk = mock.MagicMock()
        for _ in range(2):
            self.ai._handle_audio(bytes(160), self.ai.sdk.TIRTC_AUDIO_ALAW, 8000, 0)
        self.ai._play_queue.put(None)
        with mock.patch('audio_device.open_output_stream', return_value=(spk, 16000)), \
                mock.patch.object(self.ai.sd, 'query_devices', create=True, return_value={'name': 'test'}), \
                mock.patch.object(self.ai, 'AudioRecorder') as recorder, \
                mock.patch.object(self.ai, '_media_failed') as failed:
            recorder.return_value.open.side_effect = OSError('disk full')
            self.ai._speaker_play_worker(7)
        failed.assert_not_called()
        recorder.return_value.open.assert_called_once()
        recorder.return_value.close.assert_called_once()
        self.assertEqual(spk.write.call_count, 2)

    def test_simultaneous_media_failures_are_idempotent(self):
        barrier = threading.Barrier(3)
        def fail():
            barrier.wait()
            self.ai._media_failed(7, 'injected')
        workers = [threading.Thread(target=fail) for _ in range(2)]
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
        self.ai._callback_guard.wait_for_all()
        self.ended.assert_called_once_with()
        self.disconnect.assert_called_once()

    def test_late_media_failure_does_not_stop_new_generation(self):
        self.ai._media_failed(6, 'old failure')
        self.ai._callback_guard.wait_for_all()
        self.assertEqual(self.ai.get_state(), 'IN_CALL')
        self.assertFalse(self.ai._stream_stop.is_set())
        self.ended.assert_not_called()
        self.disconnect.assert_not_called()

    def test_media_start_failures_join_both_workers_before_disconnect(self):
        self.ai._session_state = 'CONNECTING'
        workers = []
        session_ended = threading.Event()
        self.ended.side_effect = session_ended.set
        real_thread = threading.Thread
        def remember_thread(*args, **kwargs):
            worker = real_thread(*args, **kwargs)
            workers.append(worker)
            return worker
        def disconnected(conn):
            self.assertTrue(all(not worker.is_alive() for worker in workers))
            return 0
        self.disconnect.side_effect = disconnected
        with mock.patch('audio_device.open_input_stream', side_effect=OSError('input')), \
                mock.patch('audio_device.open_output_stream', side_effect=OSError('output')), \
                mock.patch.object(self.ai.threading, 'Thread', side_effect=remember_thread):
            self.ai._callback_guard.defer(self.ai._start_media_after_callback, 7, 123,
                                           name='test-media-start')
            self.assertTrue(session_ended.wait(timeout=5))
            self.ai._callback_guard.wait_for_all()
        self.assertEqual(len(workers), 2)
        self.assertEqual(self.ai.get_state(), 'IDLE')
        self.ended.assert_called_once_with()
        self.disconnect.assert_called_once()

    def test_media_start_keeps_audio_received_during_aec_initialization(self):
        self.ai._session_state = 'CONNECTING'
        echo = mock.Mock()
        frame = (bytes(160), self.ai.sdk.TIRTC_AUDIO_ALAW, 8000, 0)

        def initialize(*_args):
            self.ai._handle_audio(*frame)
            return echo

        with mock.patch.object(self.ai, 'create_webrtc_ai_audio', side_effect=initialize), \
                mock.patch.object(self.ai.threading, 'Thread'):
            self.ai._start_media_after_callback(7, 123)
        self.assertEqual(self.ai._play_queue.get_nowait()[:4], frame)

    def test_partial_media_thread_start_cleans_up_started_worker(self):
        self.ai._session_state = 'CONNECTING'
        echo, mic, speaker = mock.Mock(), mock.Mock(), mock.Mock()
        mic.is_alive.return_value = False
        speaker.start.side_effect = RuntimeError('injected')
        with mock.patch.object(self.ai, 'create_webrtc_ai_audio', return_value=echo), \
                mock.patch.object(self.ai.threading, 'Thread', side_effect=[mic, speaker]):
            self.ai._start_media_after_callback(7, 123)
        mic.join.assert_called_once()
        speaker.join.assert_not_called()
        echo.close.assert_called_once()
        self.disconnect.assert_called_once()
        self.assertEqual(self.ai.get_state(), 'IDLE')

    def test_microphone_sends_twenty_ms_with_negotiated_metadata(self):
        import ctypes
        from ai_audio_codec import AudioCodec, validate_live_codecs
        from media_formats import AI_AUDIO_FORMAT_CHOICES
        for name in AI_AUDIO_FORMAT_CHOICES:
            with self.subTest(format=name):
                try:
                    validate_live_codecs(name, name)
                except RuntimeError as exc:
                    import os
                    if os.environ.get('REQUIRE_AI_CODECS') == '1':
                        raise
                    self.skipTest(str(exc))
                self.ai._stream_stop.clear()
                self.ai._up_audio_format = name
                mic = mock.MagicMock()
                mic.read.return_value = (bytes(640), False)
                packets = []
                def send(conn, ptr, buf):
                    frame = ctypes.cast(ptr, ctypes.POINTER(self.ai.TIRTCFRAMEINFO)).contents
                    packets.append((frame.media, frame.flags, frame.ts, bytes(buf)))
                    if len(packets) == 2:
                        self.ai._stream_stop.set()
                    return frame.length
                with mock.patch('audio_device.open_input_stream', return_value=(mic, 16000)), \
                        mock.patch.object(self.ai.sd, 'query_devices', create=True, return_value={'name': 'test'}), \
                        mock.patch.object(self.ai.sdk, 'TiRtcSendAudioStream', side_effect=send), \
                        mock.patch.object(self.ai, '_media_failed') as failed:
                    self.ai._mic_stream_worker(123, 7)
                failed.assert_not_called()
                self.assertEqual(len(packets), 2)
                with AudioCodec(name, encode=False) as decoder:
                    for index, (media, flags, ts, packet) in enumerate(packets):
                        self.assertEqual((media, flags, ts), (decoder.spec.media, decoder.spec.flags, index * 20))
                        self.assertEqual(len(decoder.decode(packet)), decoder.samples * 2)

    def test_speaker_decodes_without_padding_twenty_ms_to_forty(self):
        from ai_audio_codec import AudioCodec, validate_live_codecs
        from media_formats import AI_AUDIO_FORMAT_CHOICES
        for name in AI_AUDIO_FORMAT_CHOICES:
            with self.subTest(format=name):
                try:
                    validate_live_codecs(name, name)
                except RuntimeError as exc:
                    import os
                    if os.environ.get('REQUIRE_AI_CODECS') == '1':
                        raise
                    self.skipTest(str(exc))
                self.ai._down_audio_format = name
                with AudioCodec(name, encode=True) as encoder:
                    packet = encoder.encode(bytes(encoder.samples * 2))
                    spec = encoder.spec
                spk = mock.MagicMock()
                self.ai._handle_audio(packet, spec.media, spec.sample_rate, spec.flags)
                self.ai._play_queue.put(None)
                with mock.patch('audio_device.open_output_stream', return_value=(spk, spec.sample_rate)), \
                        mock.patch.object(self.ai.sd, 'query_devices', create=True, return_value={'name': 'test'}), \
                        mock.patch.object(self.ai, '_media_failed') as failed:
                    self.ai._speaker_play_worker(7)
                failed.assert_not_called()
                spk.write.assert_called_once()
                self.assertEqual(len(spk.write.call_args.args[0]), spec.sample_rate * 2 // 50)

    def test_negotiation_mismatch_and_stale_response_never_start_media(self):
        self.ai._session_state = 'CONNECTING'
        self.ai._start_request_id = 'expected'
        good = {'codec': 'alaw', 'sample_rate': 8000, 'channels': 1}
        with mock.patch.object(self.ai._callback_guard, 'defer') as defer, \
                mock.patch.object(self.ai, '_fail_after_callback') as fail:
            self.ai._handle_ai_message(123, {'id': 'stale', 'result': {}})
            defer.assert_not_called()
            fail.assert_not_called()
            self.ai._handle_ai_message(123, {'id': 'expected', 'result': {'input_audio': good}})
            defer.assert_not_called()
            fail.assert_called_once()
            self.ai._handle_ai_message(123, {'id': 'expected', 'result': {
                'input_audio': good, 'output_audio': good}})
            defer.assert_called_once()

    def test_round_end_flushes_pending_play_queue_and_notifies_webrtc_audio(self):
        cancelled = self.ai._playback_cancelled
        fake_webrtc = mock.Mock()
        self.ai._echo_gate = fake_webrtc
        for i in range(5):
            self.ai._handle_audio(bytes([i]) * 160, self.ai.sdk.TIRTC_AUDIO_ALAW, 8000, 0)

        self.ai._handle_ai_message(123, {"method": "round_end", "params": {}})

        self.assertTrue(self.ai._play_queue.empty())
        self.assertTrue(cancelled.is_set())
        fake_webrtc.flush_playback.assert_called_once_with()

        # Preserves shutdown sentinel if already queued.
        self.ai._handle_audio(b"\x01" * 160, self.ai.sdk.TIRTC_AUDIO_ALAW, 8000, 0)
        self.ai._play_queue.put(None)
        self.ai._handle_ai_message(123, {"method": "round_end", "params": {}})
        self.assertIsNone(self.ai._play_queue.get_nowait())
        self.assertTrue(self.ai._play_queue.empty())

    def test_blocking_speaker_fades_out_on_underflow_and_fades_in_on_resume(self):
        import numpy as np
        import queue as _q

        self.ai._down_audio_format = "pcm_s16le_16khz"
        tone_20ms = np.full(320, 16000, dtype=np.int16).tobytes()
        written = []

        class _FakeSpk:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def write(self, data):
                written.append(np.frombuffer(data, dtype=np.int16).copy())

        items = [
            (tone_20ms, self.ai.sdk.TIRTC_AUDIO_PCM, 16000, self.ai.TIRTC_AUDIOSAMPLE_16K16B1C, self.ai._playback_cancelled),
            _q.Empty(),
            (tone_20ms, self.ai.sdk.TIRTC_AUDIO_PCM, 16000, self.ai.TIRTC_AUDIOSAMPLE_16K16B1C, self.ai._playback_cancelled),
            None,
        ]

        def fake_get(timeout=None):
            item = items.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch("audio_device.open_output_stream", return_value=(_FakeSpk(), 16000)), \
                mock.patch.object(self.ai.sd, "query_devices", create=True, return_value={"name": "test"}), \
                mock.patch.object(self.ai._play_queue, "get", side_effect=fake_get), \
                mock.patch.object(self.ai, "_media_failed") as failed:
            self.ai._speaker_play_worker(7)

        failed.assert_not_called()
        self.assertEqual(len(written), 3)
        # Frame 0: full tone.
        self.assertEqual(int(written[0][-1]), 16000)
        # Frame 1 (underflow): smooth linear fade-out from ~16000 to 0.
        self.assertGreater(int(written[1][0]), 12000)
        self.assertEqual(int(written[1][-1]), 0)
        self.assertLess(int(np.max(np.abs(np.diff(written[1].astype(np.int32))))), 500)
        # Frame 2 (resume): smooth linear fade-in from 0 to 16000.
        self.assertEqual(int(written[2][0]), 0)
        self.assertEqual(int(written[2][-1]), 16000)
        self.assertLess(int(np.max(np.abs(np.diff(written[2].astype(np.int32))))), 500)

    def test_mic_worker_resamples_48k_directly_to_8k_without_double_cascade(self):
        self.ai._stream_stop.clear()
        self.ai._up_audio_format = "alaw_8khz"
        self.ai._echo_gate = None
        mic = mock.MagicMock()
        mic.read.return_value = (bytes(960 * 2), False)  # 20ms @ 48kHz
        resampler_rates = []
        real_resampler = self.ai.AudioResampler

        def track_resampler(src, dst, channels=1, **kwargs):
            resampler_rates.append((src, dst))
            return real_resampler(src, dst, channels=channels, **kwargs)

        sent = []

        def fake_send(_hconn, _fi, _buf):
            sent.append(1)
            self.ai._stream_stop.set()
            return 160

        with mock.patch("audio_device.open_input_stream", return_value=(mic, 48000)), \
                mock.patch.object(self.ai, "AudioResampler", side_effect=track_resampler), \
                mock.patch.object(self.ai.sd, "query_devices", create=True, return_value={"name": "test"}), \
                mock.patch.object(self.ai.sdk, "TiRtcSendAudioStream", side_effect=fake_send), \
                mock.patch.object(self.ai, "_media_failed") as failed:
            self.ai._mic_stream_worker(123, 7)

        failed.assert_not_called()
        self.assertEqual(len(sent), 1)
        # Single direct 48k -> 8k resampler, never 48k -> 16k -> 8k!
        self.assertEqual(resampler_rates, [(48000, 8000)])

    def test_round_end_cancels_backpressured_frame_but_keeps_next_round(self):
        rtc = types.SimpleNamespace(AudioFrame=mock.Mock(), AudioProcessingModule=mock.Mock())
        with mock.patch.dict(sys.modules, {"livekit.rtc": rtc}):
            audio = self.ai.WebRtcAiAudio(jitter_buffer_ms=0, queue_cap_ms=20)
        self.addCleanup(audio.close)
        self.ai._echo_gate = audio
        self.ai._down_audio_format = "pcm_s16le_16khz"
        spec = self.ai.AUDIO_FORMATS[self.ai._down_audio_format]

        def send(sample):
            data = sample.to_bytes(2, "little", signed=True) * 320
            self.ai._handle_audio(data, spec.media, spec.sample_rate, spec.flags)

        send(12000)
        send(12000)

        def interrupt(timeout):
            if wait.call_count > 1:
                self.ai._stream_stop.set()
                return
            self.ai._handle_ai_message(123, {"method": "round_end", "params": {}})
            send(-12000)
            self.ai._play_queue.put(None)

        spk = mock.MagicMock(active=True, latency=0.02)
        with mock.patch("audio_device.open_output_stream", return_value=(spk, 16000)), \
                mock.patch.object(self.ai.sd, "query_devices", create=True, return_value={"name": "test"}), \
                mock.patch.object(audio._playback_space_event, "wait") as wait, \
                mock.patch.object(self.ai, "_media_failed") as failed:
            wait.side_effect = interrupt
            self.ai._speaker_play_worker(7)
        failed.assert_not_called()
        self.assertEqual(wait.call_count, 1)
        out = bytearray(640)
        audio.output_callback(out, 320, None, None)
        self.assertEqual(int.from_bytes(out[-2:], "little", signed=True), -12000)
        self.assertEqual(audio.playback_buffered_ms(), 0)

    def test_play_queue_accepts_long_tts_burst_without_dropping_packets(self):
        # 300 x 20ms = 6.0s TTS burst must fit cleanly without dropping earliest packets.
        for idx in range(300):
            self.ai._handle_audio(bytes([idx % 251]) * 40, self.ai.sdk.TIRTC_AUDIO_ALAW, 8000, 0)
        self.assertEqual(self.ai._play_queue.qsize(), 300)
        first = self.ai._play_queue.get_nowait()
        self.assertEqual(first[0][0], 0)

    def test_webrtc_workers_use_platform_callback_block_ms_and_propagate_stream_latency(self):
        import audio_device

        apm = mock.Mock()
        frame = mock.Mock(side_effect=lambda pcm, *_args: types.SimpleNamespace(data=memoryview(pcm)))
        fake_rtc = types.SimpleNamespace(
            AudioFrame=frame,
            AudioProcessingModule=mock.Mock(return_value=apm),
        )
        with mock.patch.dict(sys.modules, {"livekit.rtc": fake_rtc}):
            webrtc = self.ai.WebRtcAiAudio()
        self.addCleanup(webrtc.close)
        self.ai._echo_gate = webrtc
        self.ai._stream_stop.clear()

        mic = mock.MagicMock()
        mic.latency = 0.051
        mic.active = True
        mic.__enter__.return_value = mic

        spk = mock.MagicMock()
        spk.latency = 0.037
        spk.active = True
        spk.__enter__.return_value = spk

        def stop_on_wait(_timeout=0.005):
            self.ai._stream_stop.set()
            return False

        self.ai._play_queue.put(None)
        with mock.patch.object(audio_device.sys, "platform", "darwin"), \
                mock.patch("audio_device.open_input_stream", return_value=(mic, 48000)) as open_in, \
                mock.patch("audio_device.open_output_stream", return_value=(spk, 48000)) as open_out, \
                mock.patch.object(webrtc, "wait_capture", side_effect=stop_on_wait), \
                mock.patch.object(self.ai.sd, "query_devices", create=True, return_value={"name": "MacBook Pro"}), \
                mock.patch.object(self.ai, "_media_failed") as failed:
            self.ai._mic_stream_worker(123, 7)
            self.ai._stream_stop.clear()
            self.ai._speaker_play_worker(7)

        failed.assert_not_called()
        self.assertEqual(open_in.call_args.args[3], 20)
        self.assertEqual(open_out.call_args.args[3], 20)
        self.assertEqual(webrtc.playback_rate, 48000)
        self.assertAlmostEqual(webrtc.input_latency_ms, 51.0, places=1)
        self.assertAlmostEqual(webrtc.output_latency_ms, 37.0, places=1)
