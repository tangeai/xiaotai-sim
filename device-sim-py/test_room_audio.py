import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

import numpy as np

from room_audio import RoomAudio


class RoomAudioDiagnosticsTests(unittest.TestCase):
    def test_default_audio_diagnostics_are_quiet(self):
        audio = RoomAudio('alaw_8khz', 'alaw_8khz')
        with redirect_stdout(io.StringIO()) as output:
            audio._level('test', b'\0\0' * 640)
        self.assertEqual(output.getvalue(), '')

    def test_capture_logs_peak_and_preserves_alaw_frame(self):
        audio = RoomAudio('alaw_8khz', 'alaw_8khz', diagnostic=True)
        audio.mic = mock.Mock()
        audio.mic.read.return_value = np.full(320, -32768, dtype=np.int16).tobytes()
        output = io.StringIO()
        with redirect_stdout(output):
            packet, duration = audio.capture()
        self.assertEqual((len(packet), duration), (160, 20))
        self.assertIn('peak=32768/32768', output.getvalue())
        self.assertIn('静音=否', output.getvalue())

    def test_level_is_rate_limited_and_reports_silence(self):
        audio = RoomAudio('alaw_8khz', 'alaw_8khz', diagnostic=True)
        output = io.StringIO()
        with redirect_stdout(output), mock.patch('room_audio.time.monotonic', side_effect=[0, 1, 2]):
            for _ in range(3):
                audio._level('test', b'\0\0' * 640)
        self.assertEqual(output.getvalue().count('[room-audio]'), 2)
        self.assertIn('frames=3 peak=0/32768 近静音=是', output.getvalue())

    def test_alaw_silence_is_near_silence(self):
        audio = RoomAudio('alaw_8khz', 'alaw_8khz', diagnostic=True)
        audio.speaker = mock.Mock()
        with redirect_stdout(io.StringIO()) as output:
            audio.play(audio.down.media, audio.down.flags, b'\xd5' * 320)
        self.assertIn('peak=8/32768 近静音=是', output.getvalue())

    def test_downlink_logs_decoded_level_and_preserves_playback(self):
        audio = RoomAudio('alaw_8khz', 'alaw_8khz', diagnostic=True)
        audio.speaker = mock.Mock()
        with redirect_stdout(io.StringIO()) as output:
            audio.play(audio.down.media, audio.down.flags, b'\xd5' * 320)
        self.assertIn('下行解码', output.getvalue())
        args = audio.speaker.play.call_args.args
        self.assertEqual((len(args[0]), args[1]), (640, 8000))

    def test_close_waits_for_in_flight_capture_and_prevents_reopen(self):
        import threading

        audio = RoomAudio('alaw_8khz', 'alaw_8khz')
        entered = threading.Event()
        release = threading.Event()
        closed_after_read = []

        class _BlockingMic:
            def read(self):
                entered.set()
                release.wait(2.0)
                closed_after_read.append('read-done')
                return bytes(640)

            def close(self):
                closed_after_read.append('closed')

        audio.mic = _BlockingMic()
        result = []
        reader = threading.Thread(target=lambda: result.append(audio.capture()))
        reader.start()
        self.assertTrue(entered.wait(1.0))
        closer = threading.Thread(target=audio.close)
        closer.start()
        self.assertEqual(closed_after_read, [])
        release.set()
        reader.join(2.0)
        closer.join(2.0)
        self.assertEqual(closed_after_read, ['read-done', 'closed'])
        self.assertEqual(len(result), 1)
        self.assertIsNone(audio.capture())

    def test_room_audio_16k_to_8k_uses_anti_aliasing_resampler(self):
        audio = RoomAudio('pcm_s16le_8khz', 'pcm_s16le_8khz')
        t = np.arange(16000, dtype=np.float64) / 16000.0
        tone_5500 = (np.sin(2.0 * np.pi * 5500.0 * t) * 20000.0).astype(np.int16)
        chunks = [tone_5500[i:i + 320].tobytes() for i in range(0, 16000, 320)]
        audio.mic = mock.Mock()
        audio.mic.read.side_effect = chunks
        audio.mic.input_delay_ms.return_value = 20.0

        outs = [np.frombuffer(audio.capture()[0], dtype=np.int16) for _ in range(50)]
        y = np.concatenate(outs).astype(np.float64)[800:-800]
        in_rms = float(np.sqrt(np.mean(tone_5500.astype(np.float64) ** 2)))
        out_rms = float(np.sqrt(np.mean(y ** 2)))
        db = 20.0 * np.log10(max(out_rms, 1e-12) / in_rms)
        self.assertLess(db, -70.0)
        audio.close()
