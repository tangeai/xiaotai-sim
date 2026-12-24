import types
import unittest
from unittest import mock

import audio_device


class _FakePortAudioError(Exception):
    pass


class _FakeInputStream:
    def __init__(self, **_kwargs):
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def read(self, frames):
        if not self.started:
            raise _FakePortAudioError("Stream is stopped")
        return b"\x00\x00" * frames, False

    def stop(self):
        self.started = False

    def close(self):
        self.closed = True


class MicCaptureTests(unittest.TestCase):
    def test_open_starts_stream_before_first_read(self):
        streams = []

        def new_stream(**kwargs):
            stream = _FakeInputStream(**kwargs)
            streams.append(stream)
            return stream

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawInputStream=new_stream,
            default=types.SimpleNamespace(device=(12, 11)),
        )

        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            capture = audio_device.MicCapture(12)
            try:
                self.assertTrue(streams[0].started)
                self.assertEqual(len(capture.read()), audio_device.AUDIO_PKT_BYTES)
            finally:
                capture.close()

        self.assertTrue(streams[0].closed)


class SpeakerPlaybackTests(unittest.TestCase):
    def test_flush_drops_audio_queued_by_disconnected_viewer(self):
        speaker = audio_device.SpeakerPlayback.__new__(
            audio_device.SpeakerPlayback)
        speaker._queue = audio_device.queue.Queue()
        speaker._queue.put_nowait((b"old audio", 8000))

        speaker.flush()

        self.assertTrue(speaker._queue.empty())

    def test_resampler_emits_every_20ms_frame_without_burst_starvation(self):
        import numpy as np
        import soxr

        r = soxr.ResampleStream(8000, 16000, 1, dtype="int16", quality="QQ")
        chunk_lens = [len(r.resample_chunk(np.zeros(160, dtype=np.int16))) for _ in range(5)]
        self.assertTrue(all(length > 0 for length in chunk_lens))
        self.assertEqual(chunk_lens[1:], [320, 320, 320, 320])


class MicResamplingContinuityTests(unittest.TestCase):
    def test_usb_48k_stream_preserves_samples_across_reads(self):
        import numpy as np
        import soxr
        for packet_ms in (20, 40):
            with self.subTest(packet_ms=packet_ms):
                input_size = 48000 * packet_ms // 1000
                output_size = 16000 * packet_ms // 1000
                signal = (np.sin(np.arange(input_size * 100) * 2 * np.pi * 437 / 48000) * 12000).astype(np.int16)
                chunks = [signal[i:i+input_size] for i in range(0, len(signal), input_size)]
                reference = soxr.ResampleStream(48000, 16000, 1, dtype='int16', quality='HQ')
                expected = np.concatenate([reference.resample_chunk(chunk) for chunk in chunks])
                capture = audio_device.MicCapture.__new__(audio_device.MicCapture)
                capture._pkt_ms = packet_ms
                capture._packet_bytes = output_size * 2
                capture._rate = 48000
                capture._resampler = soxr.ResampleStream(48000, 16000, 1, dtype='int16', quality='HQ')
                capture._pcm_pending = bytearray()
                capture._stream = mock.Mock()
                capture._stream.read.side_effect = [(chunk.tobytes(), False) for chunk in chunks]
                output = b''.join(capture.read() for _ in range(60))
                self.assertEqual(len(output), 60 * output_size * 2)
                # Integer resampler dithering may vary by a few least-significant bits.
                # Sample alignment must still match the continuous reference.
                actual = np.frombuffer(output, dtype=np.int16).astype(np.int32)
                difference = actual - expected[:60*output_size].astype(np.int32)
                self.assertLessEqual(int(np.max(np.abs(difference))), 4)


class AudioSelectionTests(unittest.TestCase):
    def setUp(self):
        self.devices = [
            dict(name="Microphone Array", hostapi=0, max_input_channels=1, max_output_channels=0),
            dict(name="USB Microphone", hostapi=0, max_input_channels=1, max_output_channels=0),
            dict(name="USB Speakers", hostapi=0, max_input_channels=0, max_output_channels=2),
            dict(name="USB Microphone", hostapi=1, max_input_channels=1, max_output_channels=0),
        ]
        self.sd = types.SimpleNamespace(
            query_devices=lambda: self.devices,
            query_hostapis=lambda: [dict(name="Windows WASAPI"), dict(name="Windows WDM-KS")],
            default=types.SimpleNamespace(device=(1, 2)),
        )
        for key, value in [("sd", self.sd), ("HAS_SD", True)]:
            patch = mock.patch.object(audio_device, key, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(audio_device.sys, "platform", "win32")
        patch.start()
        self.addCleanup(patch.stop)
        # Selection configuration belongs to startup, before any audio workers.
        self.addCleanup(lambda: setattr(audio_device, "_selected_devices", None))
        audio_device._selected_devices = None

    def test_usb_system_default_beats_builtin_array(self):
        self.assertEqual(audio_device.select_mic(), 1)
        self.assertEqual(audio_device.select_speaker(), 2)

    def test_windows_default_endpoint_beats_mme_mapper(self):
        self.sd.default.device = (0, 2)
        self.sd.query_hostapis = lambda: [dict(
            name="Windows WASAPI", default_input_device=1, default_output_device=2),
            dict(name="Windows WDM-KS")]
        self.assertEqual(audio_device.select_mic(), 1)

    def test_startup_reports_selected_names(self):
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            audio_device.configure_audio_devices()
        self.assertIn("麦克风: [1] USB Microphone", out.getvalue())
        self.assertIn("扬声器: [2] USB Speakers", out.getvalue())

    def test_explicit_selection_is_shared_by_all_consumers(self):
        audio_device.configure_audio_devices(0, 2)
        self.assertEqual(audio_device.select_mic(), 0)
        self.assertEqual(audio_device.select_speaker(), 2)

    def test_invalid_selection_does_not_silently_fallback(self):
        for mic, speaker in [(2, 2), (-1, 2), (99, 2), (3, 2), (1, 1)]:
            with self.subTest(mic=mic, speaker=speaker):
                with self.assertRaises(ValueError):
                    audio_device.configure_audio_devices(mic, speaker)
                self.assertIsNone(audio_device._selected_devices)

    def test_missing_default_requires_user_selection(self):
        self.sd.default.device = (-1, 2)
        with self.assertRaisesRegex(ValueError, "默认"):
            audio_device.select_mic()

    def test_listing_includes_names_indices_and_directions(self):
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            audio_device.print_audio_devices()
        self.assertIn("[1] USB Microphone", out.getvalue())
        self.assertIn("默认输入", out.getvalue())
        self.assertIn("默认输出", out.getvalue())
        self.assertIn("不支持", out.getvalue())


class PeripheralAudioEnumerationTests(unittest.TestCase):
    def test_windows_wasapi_only_avoids_multi_hostapi_duplication_and_loopback(self):
        import media_devices

        devices = [
            dict(name="Microsoft Sound Mapper - Input", hostapi=0, max_input_channels=2, max_output_channels=0),
            dict(name="Microphone (Realtek Audio)", hostapi=0, max_input_channels=2, max_output_channels=0),
            dict(name="Microsoft Sound Mapper - Output", hostapi=0, max_input_channels=0, max_output_channels=2),
            dict(name="Speakers (Realtek Audio)", hostapi=0, max_input_channels=0, max_output_channels=2),
            dict(name="Primary Sound Capture Driver", hostapi=1, max_input_channels=2, max_output_channels=0),
            dict(name="Microphone (Realtek Audio)", hostapi=1, max_input_channels=2, max_output_channels=0),
            dict(name="Microphone (Realtek Audio)", hostapi=2, max_input_channels=2, max_output_channels=0),
            dict(name="Speakers (Realtek Audio)", hostapi=2, max_input_channels=0, max_output_channels=2),
            dict(name="Speakers (Realtek Audio) [Loopback]", hostapi=2, max_input_channels=2, max_output_channels=0),
            dict(name="Virtual Monitor", hostapi=2, max_input_channels=2, max_output_channels=0, is_loopback=True),
            dict(name="Microphone (Realtek Audio)", hostapi=3, max_input_channels=2, max_output_channels=0),
        ]
        apis = [
            dict(name="MME", default_input_device=0, default_output_device=2),
            dict(name="Windows DirectSound", default_input_device=4, default_output_device=-1),
            dict(name="Windows WASAPI", default_input_device=6, default_output_device=7),
            dict(name="Windows WDM-KS", default_input_device=10, default_output_device=-1),
        ]
        fake_sd = types.SimpleNamespace(
            query_devices=lambda: devices,
            query_hostapis=lambda: apis,
            default=types.SimpleNamespace(device=(0, 2)),
        )

        result = media_devices.list_audio_devices(platform="win32", sd_module=fake_sd)
        self.assertEqual(len(result.mics), 1)
        self.assertEqual(len(result.speakers), 1)
        self.assertEqual(result.mics[0].index, 6)
        self.assertEqual(result.mics[0].key, "wasapi::Microphone (Realtek Audio)::0")
        self.assertTrue(result.mics[0].is_default)
        self.assertEqual(result.speakers[0].index, 7)
        self.assertEqual(result.speakers[0].key, "wasapi::Speakers (Realtek Audio)::0")
        self.assertTrue(result.speakers[0].is_default)

    def test_windows_falls_back_to_mme_and_filters_sound_mapper_aliases(self):
        import media_devices

        devices = [
            dict(name="Microsoft Sound Mapper - Input", hostapi=0, max_input_channels=2, max_output_channels=0),
            dict(name="Primary Sound Capture Driver", hostapi=0, max_input_channels=2, max_output_channels=0),
            dict(name="USB Mic", hostapi=0, max_input_channels=1, max_output_channels=0),
            dict(name="Microsoft Sound Mapper - Output", hostapi=0, max_input_channels=0, max_output_channels=2),
            dict(name="Primary Sound Driver", hostapi=0, max_input_channels=0, max_output_channels=2),
            dict(name="USB Speaker", hostapi=0, max_input_channels=0, max_output_channels=2),
        ]
        apis = [
            dict(name="MME", default_input_device=2, default_output_device=5),
            dict(name="Windows WASAPI", default_input_device=-1, default_output_device=-1),
        ]
        fake_sd = types.SimpleNamespace(
            query_devices=lambda: devices,
            query_hostapis=lambda: apis,
            default=types.SimpleNamespace(device=(2, 5)),
        )

        result = media_devices.list_audio_devices(platform="win32", sd_module=fake_sd)
        self.assertEqual([d.name for d in result.mics], ["USB Mic"])
        self.assertEqual([d.name for d in result.speakers], ["USB Speaker"])
        self.assertEqual(result.mics[0].key, "mme::USB Mic::0")
        self.assertTrue(result.mics[0].is_default)

    def test_duplicate_names_append_suffix_and_macos_coreaudio_enumeration(self):
        import media_devices

        devices = [
            dict(name="USB Mic", hostapi=0, max_input_channels=1, max_output_channels=0),
            dict(name="USB Mic", hostapi=0, max_input_channels=1, max_output_channels=0),
            dict(name="USB Mic", hostapi=0, max_input_channels=1, max_output_channels=0),
            dict(name="MacBook Pro Speakers", hostapi=0, max_input_channels=0, max_output_channels=2),
        ]
        apis = [dict(name="Core Audio", default_input_device=0, default_output_device=3)]
        fake_sd = types.SimpleNamespace(
            query_devices=lambda: devices,
            query_hostapis=lambda: apis,
            default=types.SimpleNamespace(device=(0, 3)),
        )

        result = media_devices.list_audio_devices(platform="darwin", sd_module=fake_sd)
        self.assertEqual([d.display_name for d in result.mics], ["USB Mic", "USB Mic #2", "USB Mic #3"])
        self.assertEqual(
            [d.key for d in result.mics],
            ["coreaudio::USB Mic::0", "coreaudio::USB Mic::1", "coreaudio::USB Mic::2"],
        )
        self.assertEqual([d.is_default for d in result.mics], [True, False, False])
        self.assertEqual(len(result.speakers), 1)
        self.assertEqual(result.speakers[0].key, "coreaudio::MacBook Pro Speakers::0")

    def test_find_mme_peer_matches_31_char_truncated_name(self):
        long_wasapi = "Microphone (USB High Definition Audio Device)"
        truncated_mme = long_wasapi[:31]
        self.assertEqual(len(truncated_mme), 31)
        devices = [
            dict(name=truncated_mme, hostapi=0, max_input_channels=2, max_output_channels=0),
            dict(name=long_wasapi, hostapi=1, max_input_channels=2, max_output_channels=0),
        ]
        apis = [dict(name="MME"), dict(name="Windows WASAPI")]
        fake_sd = types.SimpleNamespace(
            query_devices=lambda: devices,
            query_hostapis=lambda: apis,
        )
        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            self.assertEqual(audio_device._find_mme_peer(1, want_input=True), 0)

    def test_desktop_sound_resolves_speaker_key_and_refreshes_portaudio_on_miss(self):
        import desktop_sound
        import media_devices

        state = {"refreshed": False}

        def query_devices():
            if not state["refreshed"]:
                return [dict(name="Built-in Speaker", hostapi=0, max_input_channels=0, max_output_channels=2)]
            return [
                dict(name="Built-in Speaker", hostapi=0, max_input_channels=0, max_output_channels=2),
                dict(name="USB Headset", hostapi=0, max_input_channels=0, max_output_channels=2),
            ]

        def terminate():
            pass

        def initialize():
            state["refreshed"] = True

        fake_sd = types.SimpleNamespace(
            query_devices=query_devices,
            query_hostapis=lambda: [dict(name="Windows WASAPI", default_output_device=0)],
            default=types.SimpleNamespace(device=(-1, 0)),
            _terminate=terminate,
            _initialize=initialize,
        )

        self.assertEqual(
            media_devices.resolve_audio_output_index(
                "wasapi::USB Headset::0", platform="win32", sd_module=fake_sd,
            ),
            1,
        )
        self.assertTrue(state["refreshed"])
        # Unplugged speaker falls back safely to None (system default).
        self.assertIsNone(
            media_devices.resolve_audio_output_index(
                "wasapi::Missing Speaker::0", platform="win32", sd_module=fake_sd,
            )
        )
        self.assertIsNone(desktop_sound._resolve_playback_device(None))
        self.assertEqual(desktop_sound._resolve_playback_device(4), 4)

    def test_open_streams_pass_kind_when_device_is_none_on_native_rate_fallback(self):
        queried = []

        def strict_query_devices(device=None, kind=None):
            queried.append((device, kind))
            if device is None and kind is None:
                raise TypeError("sounddevice.query_devices(None) returns DeviceList, not dict")
            return {"default_samplerate": 48000.0}

        def fail_8k_allow_48k(**kwargs):
            if kwargs["samplerate"] == 8000:
                raise _FakePortAudioError("8kHz unsupported")
            return _FakeInputStream(**kwargs)

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawInputStream=fail_8k_allow_48k,
            RawOutputStream=fail_8k_allow_48k,
            query_devices=strict_query_devices,
            default=types.SimpleNamespace(device=(None, None)),
        )
        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            in_stream, in_rate = audio_device.open_input_stream(None, target_rate=8000)
            out_stream, out_rate = audio_device.open_output_stream(None, target_rate=8000)
        self.assertEqual((in_rate, out_rate), (48000, 48000))
        self.assertIsNotNone(in_stream)
        self.assertIsNotNone(out_stream)
        self.assertEqual(queried, [(None, "input"), (None, "output")])


if __name__ == "__main__":
    unittest.main()
