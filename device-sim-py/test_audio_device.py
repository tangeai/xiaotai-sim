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
        from audio_resampler import AudioResampler

        for sr, dr, expected in ((8000, 16000, 320), (8000, 48000, 960), (48000, 16000, 320)):
            with self.subTest(rates=(sr, dr)):
                r = AudioResampler(sr, dr, 1)
                chunk = bytes((sr * 20 // 1000) * 2)
                chunk_lens = [len(r.process(chunk)) // 2 for _ in range(5)]
                self.assertEqual(chunk_lens, [expected] * 5)


class MicResamplingContinuityTests(unittest.TestCase):
    def test_usb_48k_stream_preserves_samples_across_reads(self):
        import numpy as np
        from audio_resampler import AudioResampler

        for packet_ms in (20, 40):
            with self.subTest(packet_ms=packet_ms):
                input_size = 48000 * packet_ms // 1000
                output_size = 16000 * packet_ms // 1000
                signal = (np.sin(np.arange(input_size * 100) * 2 * np.pi * 437 / 48000) * 12000).astype(np.int16)
                chunks = [signal[i:i+input_size] for i in range(0, len(signal), input_size)]
                reference = AudioResampler(48000, 16000, 1)
                expected = np.frombuffer(
                    b"".join(reference.process(chunk.tobytes()) for chunk in chunks),
                    dtype=np.int16,
                )
                capture = audio_device.MicCapture.__new__(audio_device.MicCapture)
                capture._pkt_ms = packet_ms
                capture._packet_bytes = output_size * 2
                capture._rate = 48000
                capture._resampler = AudioResampler(48000, 16000, 1)
                capture._pcm_pending = bytearray()
                capture._stream = mock.Mock()
                capture._stream.read.side_effect = [(chunk.tobytes(), False) for chunk in chunks]
                output = b''.join(capture.read() for _ in range(60))
                self.assertEqual(len(output), 60 * output_size * 2)
                actual = np.frombuffer(output, dtype=np.int16).astype(np.int32)
                difference = actual - expected[:60*output_size].astype(np.int32)
                self.assertLessEqual(int(np.max(np.abs(difference))), 1)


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


class Wave2PlaybackAndDeviceTests(unittest.TestCase):
    def test_jitter_buffer_prebuffers_60ms_trims_high_water_and_handles_underflow(self):
        jb = audio_device.PlaybackJitterBuffer(
            jitter_buffer_ms=60, high_water_ms=180, target_water_ms=60,
        )
        frame_20ms = b"\x01\x02" * 320  # 20ms @ 16k

        # 20ms and 40ms stay buffering until 60ms pre-buffer is reached.
        jb.push(frame_20ms, 16000)
        self.assertEqual(jb.pop(timeout=0)[2], "buffering")
        jb.push(frame_20ms, 16000)
        self.assertEqual(jb.pop(timeout=0)[2], "buffering")
        jb.push(frame_20ms, 16000)

        data, rate, ev = jb.pop(timeout=0)
        self.assertEqual((ev, rate, len(data)), ("audio_resume", 16000, len(frame_20ms)))
        self.assertEqual(jb.pop(timeout=0)[2], "audio")
        self.assertEqual(jb.pop(timeout=0)[2], "audio")

        # Drain -> underflow re-arms 60ms pre-buffering.
        self.assertEqual(jb.pop(timeout=0)[2], "underflow")
        self.assertTrue(jb.is_buffering)

        # Burst of 10 frames (200ms > 180ms high water) trims back to target 60ms.
        for _ in range(10):
            jb.push(frame_20ms, 16000)
        self.assertEqual(jb.dropped, 7)
        self.assertLessEqual(jb.buffered_ms, 60.0)
        self.assertFalse(jb.is_buffering)
        self.assertEqual(jb.pop(timeout=0)[2], "audio_resume")

        # Another burst while actively playing triggers audio_splice.
        for _ in range(10):
            jb.push(frame_20ms, 16000)
        self.assertEqual(jb.pop(timeout=0)[2], "audio_splice")

        # flush() empties buffer and signals flushed.
        jb.flush()
        self.assertEqual(jb.qsize(), 0)
        self.assertEqual(jb.pop(timeout=0)[2], "flushed")

    def test_speaker_playback_fades_in_on_resume_fades_out_on_underflow_and_feeds_pre_resample_aec(self):
        import numpy as np

        now = [10.0]
        streams = []

        class _ManualCallbackStream:
            latency = 0.042

            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.active = False
                self.closed = False
                self.callback = kwargs["callback"]
                self.samplerate = kwargs["samplerate"]
                self.channels = kwargs["channels"]
                self.blocksize = kwargs["blocksize"]
                self.blocks = []

            def __enter__(self):
                self.active = True
                return self

            def __exit__(self, *args):
                self.active = False
                self.closed = True
                return False

            def tick(self, underflow=False):
                frames = self.blocksize or (self.samplerate * 10 // 1000)
                buf = bytearray(frames * self.channels * 2)
                timing = types.SimpleNamespace(
                    currentTime=now[0],
                    outputBufferDacTime=now[0] + self.latency,
                )
                status = types.SimpleNamespace(output_underflow=underflow)
                self.callback(buf, frames, timing, status)
                arr = np.frombuffer(buf, dtype=np.int16).reshape(frames, self.channels).copy()
                self.blocks.append(arr)
                now[0] += frames / float(self.samplerate)
                return arr

            def stop(self):
                self.active = False

            def close(self):
                self.closed = True

        def fake_raw_output(**kwargs):
            if kwargs["samplerate"] == 16000 or kwargs["channels"] == 1:
                raise _FakePortAudioError("WASAPI requires 48kHz stereo")
            s = _ManualCallbackStream(**kwargs)
            streams.append(s)
            return s

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawOutputStream=fake_raw_output,
            query_devices=lambda dev=None, kind=None: {"default_samplerate": 48000.0, "max_output_channels": 2},
            query_hostapis=lambda: [{"name": "Windows WASAPI"}],
            default=types.SimpleNamespace(device=(0, 1)),
        )

        aec_calls = []

        class _FakeAec:
            def set_output_delay_ms(self, _ms):
                pass

            def feed_far_end(self, pcm, source_rate, output_delay_ms=None):
                aec_calls.append((len(pcm), source_rate, output_delay_ms))

        tone_20ms = np.full(320, 16000, dtype=np.int16).tobytes()
        with mock.patch.object(audio_device.sys, "platform", "win32"), \
                mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            spk = audio_device.SpeakerPlayback(
                1, jitter_buffer_ms=60, fade_ms=4, clock=lambda: now[0],
            )
            spk.echo = _FakeAec()
            try:
                self.assertTrue(spk.callback_mode)
                s = streams[0]
                self.assertEqual((s.samplerate, s.channels, s.blocksize), (48000, 2, 480))
                self.assertEqual(s.kwargs["latency"], "low")

                # Feed 3 frames (60ms) at real 20ms cadence to open the jitter buffer gate,
                # then stop to induce a single real end-of-stream underflow.
                for idx in range(3):
                    spk.play(tone_20ms, source_rate=16000)
                    if idx < 2:
                        s.tick()
                        s.tick()
                # Wait for worker to resample and push all 3 frames (60ms) into the callback ring.
                deadline = audio_device.time.monotonic() + 2.0
                while spk._written_frames < 3 and audio_device.time.monotonic() < deadline:
                    audio_device.time.sleep(0.002)
                self.assertEqual(spk._written_frames, 3)

                # Pull 6x10ms (60ms active) + 2x10ms (fade-out tail + silence).
                for _ in range(8):
                    s.tick()
            finally:
                spk.close()

        # Verify stereo L==R and extract mono channel for waveform checks.
        for blk in streams[0].blocks:
            self.assertTrue(np.array_equal(blk[:, 0], blk[:, 1]))
        mono_blocks = [blk[:, 0] for blk in streams[0].blocks]

        # Active 10ms blocks (480 samples @ 48k) should start with smooth fade-in, stay ~16000,
        # and end with a single smooth fade-out tail back to 0.
        active_idx = [i for i, a in enumerate(mono_blocks) if int(np.max(np.abs(a))) > 1000]
        self.assertEqual(len(active_idx), 7)  # 6 active 10ms blocks + 1 fade-out block
        first_active = mono_blocks[active_idx[0]]
        self.assertLess(abs(int(first_active[0])), 2000)
        self.assertGreater(int(first_active[-1]), 14000)

        tail = mono_blocks[active_idx[-1]]
        self.assertGreater(int(tail[0]), 10000)
        self.assertEqual(int(tail[-1]), 0)
        self.assertLess(int(np.max(np.abs(np.diff(tail.astype(np.int32))))), 1000)
        # Subsequent block is pure silence.
        self.assertEqual(int(np.max(np.abs(mono_blocks[active_idx[-1] + 1]))), 0)

        # AEC far-end reference received pre-resampled 16kHz PCM + real DAC latency (~43ms+).
        active_aec = [c for c in aec_calls if c[1] == 16000]
        self.assertGreaterEqual(len(active_aec), 3)
        self.assertGreater(active_aec[0][2], 40.0)

    def test_wasapi_native_rate_beats_mme_fallback_and_mme_used_when_wasapi_fails(self):
        devices = [
            dict(name="USB Audio", hostapi=0, max_input_channels=2, max_output_channels=2, default_samplerate=44100.0),
            dict(name="USB Audio", hostapi=1, max_input_channels=2, max_output_channels=2, default_samplerate=48000.0),
        ]
        apis = [dict(name="MME"), dict(name="Windows WASAPI")]
        opened = []

        def query_devices(dev=None, kind=None):
            if dev is None and kind is None:
                return devices
            return devices[dev]

        def open_stream(**kwargs):
            opened.append((kwargs["device"], kwargs["samplerate"], kwargs["channels"]))
            # WASAPI (dev=1) fails at 16k, succeeds at native 48k; MME (dev=0) supports 16k.
            if kwargs["device"] == 1 and kwargs["samplerate"] == 16000:
                raise _FakePortAudioError("WASAPI 16k unsupported")
            return _FakeInputStream(**kwargs)

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawInputStream=open_stream,
            RawOutputStream=open_stream,
            query_devices=query_devices,
            query_hostapis=lambda: apis,
            default=types.SimpleNamespace(device=(1, 1)),
        )
        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            in_s, in_rate = audio_device.open_input_stream(1, target_rate=16000)
            out_s, out_rate = audio_device.open_output_stream(1, target_rate=16000)

        # Must pick WASAPI (dev=1) at 48000Hz, NEVER MME (dev=0) at 16000Hz!
        self.assertEqual((in_rate, out_rate), (48000, 48000))
        self.assertTrue(all(dev == 1 for dev, _, _ in opened))
        self.assertIsNotNone(in_s)
        self.assertIsNotNone(out_s)

        # Now fail ALL WASAPI attempts -> must fall back to MME (dev=0) at 16kHz.
        opened.clear()

        def fail_wasapi_allow_mme(**kwargs):
            opened.append((kwargs["device"], kwargs["samplerate"], kwargs["channels"]))
            if kwargs["device"] == 1:
                raise _FakePortAudioError("WASAPI unavailable")
            return _FakeInputStream(**kwargs)

        fake_sd.RawInputStream = fail_wasapi_allow_mme
        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            mme_s, mme_rate = audio_device.open_input_stream(1, target_rate=16000)
        self.assertEqual(mme_rate, 16000)
        self.assertEqual(opened[-1][0], 0)
        self.assertIsNotNone(mme_s)

    def test_multichannel_downmix_upmix_and_stream_fallback(self):
        import numpy as np

        # Overflow-safe int16 average downmix.
        extreme = np.array([-32768, -32768, 32767, 32767, 10000, -10000], dtype=np.int16).tobytes()
        mono = np.frombuffer(audio_device.downmix_to_mono(extreme, 2), dtype=np.int16)
        self.assertEqual(mono.tolist(), [-32768, 32767, 0])

        # Multi-channel upmix: 2ch duplicates to L/R; >2ch routes ONLY to front L/R
        # and zeroes surround/center/LFE channels so voice is never pumped into a subwoofer.
        mono_in = np.array([1234, -5678], dtype=np.int16).tobytes()
        stereo = np.frombuffer(audio_device.upmix_from_mono(mono_in, 2), dtype=np.int16)
        self.assertEqual(stereo.tolist(), [1234, 1234, -5678, -5678])
        quad = np.frombuffer(audio_device.upmix_from_mono(mono_in, 4), dtype=np.int16)
        self.assertEqual(quad.tolist(), [1234, 1234, 0, 0, -5678, -5678, 0, 0])
        six_ch = np.frombuffer(audio_device.upmix_from_mono(mono_in, 6), dtype=np.int16)
        self.assertEqual(six_ch.tolist(), [1234, 1234, 0, 0, 0, 0, -5678, -5678, 0, 0, 0, 0])
        eight_ch = np.frombuffer(audio_device.upmix_from_mono(mono_in, 8), dtype=np.int16)
        self.assertEqual(
            eight_ch.tolist(),
            [1234, 1234, 0, 0, 0, 0, 0, 0, -5678, -5678, 0, 0, 0, 0, 0, 0],
        )

        # Input & output stream fallback when channels=1 fails on stereo-only device.
        written_raw = []

        class _StereoOnlyStream:
            latency = 0.025

            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def read(self, frames):
                # Ch0 = 4000, Ch1 = 8000 -> downmixed mono must be 6000.
                stereo = np.tile(np.array([4000, 8000], dtype=np.int16), frames).tobytes()
                return stereo, False

            def write(self, data):
                written_raw.append(np.frombuffer(data, dtype=np.int16).copy())

            def close(self):
                pass

        def stereo_only(**kwargs):
            if kwargs["channels"] == 1:
                raise _FakePortAudioError("mono unsupported")
            return _StereoOnlyStream(**kwargs)

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawInputStream=stereo_only,
            RawOutputStream=stereo_only,
            query_devices=lambda dev=None, kind=None: {
                "default_samplerate": 48000.0,
                "max_input_channels": 2,
                "max_output_channels": 2,
            },
            query_hostapis=lambda: [{"name": "Core Audio"}],
            default=types.SimpleNamespace(device=(0, 0)),
        )
        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            in_stream, in_rate = audio_device.open_input_stream(0, target_rate=48000, channels=1)
            out_stream, out_rate = audio_device.open_output_stream(0, target_rate=48000, channels=1)

        self.assertEqual((in_rate, out_rate), (48000, 48000))
        self.assertEqual(in_stream.actual_channels, 2)
        self.assertEqual(out_stream.actual_channels, 2)
        self.assertAlmostEqual(audio_device.stream_latency_ms(in_stream), 25.0)

        mono_cap, ovf = in_stream.read(10)
        self.assertFalse(ovf)
        self.assertEqual(np.frombuffer(mono_cap, dtype=np.int16).tolist(), [6000] * 10)

        out_stream.write(np.array([1000, -2000], dtype=np.int16).tobytes())
        self.assertEqual(written_raw[0].tolist(), [1000, 1000, -2000, -2000])

        # Callback mode transparently downmixes input and upmixes output.
        cb_in_seen = []
        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            cb_in, _ = audio_device.open_input_stream(
                0, target_rate=48000, channels=1,
                callback=lambda data, frames, timing, status: cb_in_seen.append(
                    np.frombuffer(data, dtype=np.int16).tolist()
                ),
            )
            cb_out, _ = audio_device.open_output_stream(
                0, target_rate=48000, channels=1,
                callback=lambda outdata, frames, timing, status: outdata.__setitem__(
                    slice(None), np.full(frames, 500, dtype=np.int16).tobytes()
                ),
            )
        cb_in.kwargs["callback"](np.array([2000, 6000, 10000, 14000], dtype=np.int16).tobytes(), 2, None, None)
        self.assertEqual(cb_in_seen, [[4000, 12000]])
        out_buf = bytearray(2 * 2 * 2)  # 2 frames, 2 channels, int16
        cb_out.kwargs["callback"](out_buf, 2, None, None)
        self.assertEqual(np.frombuffer(out_buf, dtype=np.int16).tolist(), [500, 500, 500, 500])

    def test_desktop_sound_gain_smoother_ramps_volume_and_mute_without_clicks(self):
        import desktop_sound
        import numpy as np

        old_muted = desktop_sound.muted
        old_volume = desktop_sound.volume
        self.addCleanup(lambda: (
            setattr(desktop_sound, "muted", old_muted),
            setattr(desktop_sound, "volume", old_volume),
            desktop_sound.reset_smoothers(),
        ))
        desktop_sound.muted = False
        desktop_sound.volume = 100
        desktop_sound.reset_smoothers()

        tone_20ms = np.full(320, 20000, dtype=np.int16).tobytes()
        # Steady state 100% is exact passthrough.
        self.assertEqual(desktop_sound.speaker_pcm(tone_20ms, sample_rate=16000), tone_20ms)

        # Dropping volume 100 -> 20 produces a 5ms (80-sample) smooth linear ramp.
        desktop_sound.volume = 20
        ramped = np.frombuffer(desktop_sound.speaker_pcm(tone_20ms, sample_rate=16000), dtype=np.int16)
        self.assertEqual(int(ramped[0]), 20000)
        self.assertEqual(int(ramped[80]), 4000)
        self.assertEqual(int(ramped[-1]), 4000)
        # Max adjacent sample jump is bounded by ~200 (vs 16000 step click!).
        self.assertLess(int(np.max(np.abs(np.diff(ramped.astype(np.int32))))), 300)

        # Microphone mute toggle False -> True ramps smoothly to 0 over 5ms.
        self.assertEqual(desktop_sound.microphone_pcm(tone_20ms, sample_rate=16000), tone_20ms)
        desktop_sound.muted = True
        muted_frame = np.frombuffer(desktop_sound.microphone_pcm(tone_20ms, sample_rate=16000), dtype=np.int16)
        self.assertEqual(int(muted_frame[0]), 20000)
        self.assertEqual(int(muted_frame[80]), 0)
        self.assertLess(int(np.max(np.abs(np.diff(muted_frame.astype(np.int32))))), 300)
        # Subsequent muted frame is pure silence.
        self.assertEqual(desktop_sound.microphone_pcm(tone_20ms, sample_rate=16000), bytes(len(tone_20ms)))

    def test_40ms_stream_with_instant_driver_write_does_not_false_underflow(self):
        import time
        import numpy as np
        import media_diag

        # Deterministic check of adaptive grace durations (20ms -> 80ms, 40ms -> 120ms)
        # so 40ms frames survive 30-50ms Wi-Fi/OS scheduling jitter without false underflow.
        jb_det = audio_device.PlaybackJitterBuffer(jitter_buffer_ms=60)
        jb_det.push(b"\x01\x02" * 320, 16000)  # 20ms
        self.assertAlmostEqual(jb_det.underflow_wait_sec(), 0.080, places=3)
        jb_det.push(b"\x01\x02" * 640, 16000)  # 40ms
        self.assertAlmostEqual(jb_det.underflow_wait_sec(), 0.120, places=3)

        media_diag.reset()
        now = [0.0]
        streams = []
        frame_40ms = np.full(640, 12000, dtype=np.int16).tobytes()  # 40ms @ 16k

        class _CallbackStream:
            latency = 0.020

            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.callback = kwargs["callback"]
                self.samplerate = kwargs["samplerate"]
                self.channels = kwargs["channels"]
                self.blocksize = kwargs["blocksize"]
                self.active = False
                self.blocks = []

            def __enter__(self):
                self.active = True
                return self

            def __exit__(self, *args):
                self.active = False
                return False

            def tick(self):
                frames = self.blocksize
                buf = bytearray(frames * self.channels * 2)
                timing = types.SimpleNamespace(
                    currentTime=now[0], outputBufferDacTime=now[0] + self.latency,
                )
                status = types.SimpleNamespace(output_underflow=False)
                self.callback(buf, frames, timing, status)
                arr = np.frombuffer(buf, dtype=np.int16).reshape(frames, self.channels)[:, 0].copy()
                self.blocks.append(arr)
                now[0] += frames / float(self.samplerate)

            def stop(self):
                self.active = False

            def close(self):
                pass

        def fake_raw_output(**kwargs):
            if kwargs["samplerate"] == 16000 or kwargs["channels"] == 1:
                raise _FakePortAudioError("16k/mono unsupported")
            s = _CallbackStream(**kwargs)
            streams.append(s)
            return s

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawOutputStream=fake_raw_output,
            query_devices=lambda dev=None, kind=None: {"default_samplerate": 48000.0, "max_output_channels": 2},
            query_hostapis=lambda: [{"name": "Windows WASAPI"}],
            default=types.SimpleNamespace(device=(0, 1)),
        )

        with mock.patch.object(audio_device.sys, "platform", "win32"), \
                mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            spk = audio_device.SpeakerPlayback(
                1, jitter_buffer_ms=60, fade_ms=4, clock=lambda: now[0],
            )
            try:
                s = streams[0]
                with mock.patch.object(
                    spk._resampler, "reset", wraps=spk._resampler.reset
                ) as reset_spy:
                    # Feed 6 frames of 40ms at strict 40ms cadence while PortAudio pulls every 10ms.
                    for idx in range(6):
                        spk.play(frame_40ms, source_rate=16000)
                        if idx >= 1:
                            deadline = time.monotonic() + 1.0
                            while spk._written_frames < idx + 1 and time.monotonic() < deadline:
                                time.sleep(0.001)
                        for _ in range(4):
                            s.tick()
                    self.assertFalse(spk._jitter_buffer.is_buffering)
                    self.assertEqual(spk.hw_underflows, 0)
                    self.assertEqual(spk.buf_underflows, 0)
                    self.assertEqual(media_diag.snapshot().speaker_underflow_total, 0)
                    self.assertEqual(reset_spy.call_count, 0)
            finally:
                spk.close()

        # Verify all 20 active 10ms blocks after the 40ms initial pre-buffer are consecutive with no fade-out gap.
        active_indices = [
            i for i, a in enumerate(streams[0].blocks)
            if int(np.max(np.abs(a))) > 1000
        ]
        self.assertGreaterEqual(len(active_indices), 20)
        self.assertEqual(active_indices, list(range(active_indices[0], active_indices[0] + len(active_indices))))

    def test_short_packet_below_watermark_is_released_after_max_wait_and_prebuffer_does_not_wake_early(self):
        import threading
        import time

        now = [100.0]
        jb = audio_device.PlaybackJitterBuffer(
            jitter_buffer_ms=60,
            high_water_ms=180,
            target_water_ms=60,
            max_buffer_wait_ms=80,
            clock=lambda: now[0],
        )
        frame_40ms = b"\x10\x20" * 640  # 40ms @ 16k (< 60ms watermark)

        # Single <60ms short packet stays buffering before max_buffer_wait_ms, then releases cleanly.
        jb.push(frame_40ms, 16000)
        self.assertEqual(jb.pop(timeout=0)[2], "buffering")
        now[0] += 0.050
        self.assertEqual(jb.pop(timeout=0)[2], "buffering")
        now[0] += 0.035  # 85ms >= 80ms max_buffer_wait_ms
        data, rate, ev = jb.pop(timeout=0)
        self.assertEqual((ev, rate, len(data)), ("audio_resume", 16000, len(frame_40ms)))
        self.assertFalse(jb.is_buffering)

        # Pre-buffering push below watermark must NOT wake pop() early to inject extra silence.
        jb_real = audio_device.PlaybackJitterBuffer(
            jitter_buffer_ms=60,
            high_water_ms=180,
            target_water_ms=60,
            max_buffer_wait_ms=200,
        )
        frame_20ms = b"\x01\x02" * 320  # 20ms @ 16k
        pop_result = []

        def waiter():
            t0 = time.monotonic()
            res = jb_real.pop(timeout=0.05)
            pop_result.append((time.monotonic() - t0, res[2]))

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.01)
        jb_real.push(frame_20ms, 16000)  # 20ms < 60ms -> must not wake early
        time.sleep(0.01)
        jb_real.push(frame_20ms, 16000)  # 40ms < 60ms -> must not wake early
        t.join(timeout=1.0)
        self.assertEqual(len(pop_result), 1)
        elapsed, ev = pop_result[0]
        self.assertEqual(ev, "buffering")
        self.assertGreaterEqual(elapsed, 0.042)

        # Reaching watermark wakes pop() immediately.
        pop_result.clear()
        t2 = threading.Thread(target=waiter, daemon=True)
        t2.start()
        time.sleep(0.005)
        jb_real.push(frame_20ms, 16000)  # 60ms >= 60ms -> immediate wake
        t2.join(timeout=1.0)
        self.assertEqual(pop_result[0][1], "audio_resume")
        self.assertLess(pop_result[0][0], 0.04)

    def test_flush_interrupts_active_underflow_grace_wait_immediately(self):
        import threading
        import time

        jb = audio_device.PlaybackJitterBuffer(
            jitter_buffer_ms=60,
            underflow_grace_ms=300,
        )
        frame_40ms = b"\x05\x06" * 640
        jb.push(frame_40ms, 16000)
        jb.push(frame_40ms, 16000)
        self.assertEqual(jb.pop(timeout=0)[2], "audio_resume")
        self.assertEqual(jb.pop(timeout=0)[2], "audio")
        self.assertFalse(jb.is_buffering)

        result = []

        def wait_underflow():
            t0 = time.monotonic()
            _, _, ev = jb.pop(timeout=jb.underflow_wait_sec())
            result.append((time.monotonic() - t0, ev))

        t = threading.Thread(target=wait_underflow, daemon=True)
        t.start()
        time.sleep(0.015)
        jb.flush()
        t.join(timeout=1.0)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][1], "flushed")
        self.assertLess(result[0][0], 0.15)
        self.assertTrue(jb.is_buffering)

    def test_adaptive_burst_jitter_buffer_six_traffic_profiles_zero_false_underflow_and_zero_drop(self):
        # Covers 20ms, 40ms, 42.6ms, [80, 5.25]ms, [80, 48]ms + 15-30ms jitter, and [80x3, 16]ms.
        profiles = [
            ("20ms", 16000, [320], 0.0, 80.0, 180.0),
            ("40ms", 16000, [640], 0.0, 120.0, 180.0),
            ("42.6ms", 8000, [341], 0.0, 125.25, 180.0),
            ("[80,5.25]ms", 8000, [640, 42], 0.0, 210.5, 180.0),
            ("[80,48]ms+jitter", 8000, [640, 384], 25.0, 296.0, 208.0),
            ("[80x3,16]ms", 8000, [640, 640, 640, 128], 0.0, 320.0, 336.0),
        ]
        jitter_seq = [0.0, 1.0, -1.0, 0.8, -0.6]

        for name, rate, sample_slices, jitter_ms, exp_grace_ms, exp_hw_ms in profiles:
            with self.subTest(profile=name):
                now = [0.0]
                jb = audio_device.PlaybackJitterBuffer(clock=lambda: now[0])
                burst_period_s = sum(sample_slices) / float(rate)
                total_dropped = 0
                false_underflows = 0
                pushed_bytes = 0
                popped_bytes = 0

                for burst_idx in range(16):
                    jit_s = (
                        jitter_seq[burst_idx % len(jitter_seq)] * (jitter_ms / 1000.0)
                        if burst_idx > 0
                        else 0.0
                    )
                    arrive_t = max(now[0], burst_idx * burst_period_s + jit_s)
                    if burst_idx > 0 and not jb.is_buffering:
                        if arrive_t - now[0] > jb.underflow_wait_sec():
                            false_underflows += 1
                            jb.pop(timeout=0)
                    now[0] = arrive_t
                    for frag_idx, n_samples in enumerate(sample_slices):
                        if frag_idx > 0:
                            now[0] += 0.0005
                        payload = b"\x11\x22" * n_samples
                        total_dropped += jb.push(payload, rate)
                        pushed_bytes += len(payload)
                    while not jb.is_buffering and not jb.empty():
                        data, popped_rate, _ev = jb.pop(timeout=0)
                        self.assertEqual(popped_rate, rate)
                        popped_bytes += len(data)

                self.assertEqual(total_dropped, 0)
                self.assertEqual(false_underflows, 0)
                self.assertEqual(popped_bytes, pushed_bytes)
                self.assertAlmostEqual(jb.underflow_wait_sec() * 1000.0, exp_grace_ms, places=1)
                self.assertAlmostEqual(jb.effective_high_water_ms, exp_hw_ms, places=1)

                # Real silence past grace triggers a single underflow and re-arms buffering.
                now[0] += jb.underflow_wait_sec() + 0.020
                self.assertEqual(jb.pop(timeout=0)[2], "underflow")
                self.assertTrue(jb.is_buffering)

        # Safety cap: runaway 80ms flood exceeding 500ms cap still trims backlog.
        now = [0.0]
        jb_cap = audio_device.PlaybackJitterBuffer(clock=lambda: now[0])
        frame_80ms = b"\x01\x02" * 640
        dropped = 0
        for _ in range(8):  # 640ms > 500ms cap
            now[0] += 0.0005
            dropped += jb_cap.push(frame_80ms, 8000)
        self.assertGreater(dropped, 0)
        self.assertLessEqual(jb_cap.effective_high_water_ms, audio_device.DEFAULT_HIGH_WATER_MAX_MS)

        # flush() resets burst tracking so a subsequent 20ms stream reverts to 80ms grace / 180ms high water.
        jb_cap.flush()
        self.assertEqual(jb_cap.pop(timeout=0)[2], "flushed")
        jb_cap.push(b"\x01\x02" * 320, 16000)  # 20ms
        self.assertAlmostEqual(jb_cap.underflow_wait_sec(), 0.080, places=3)
        self.assertAlmostEqual(jb_cap.effective_high_water_ms, 180.0, places=1)

    def test_speaker_playback_underflow_and_flush_keep_aec_source_rate_without_resampler_rebuild(self):
        import sys
        import time
        import numpy as np
        import rtc_aec

        apm = mock.Mock()
        frame = mock.Mock(side_effect=lambda pcm, *_args: types.SimpleNamespace(data=memoryview(pcm)))
        fake_rtc = types.SimpleNamespace(
            AudioFrame=frame,
            AudioProcessingModule=mock.Mock(return_value=apm),
        )
        with mock.patch.dict(sys.modules, {"livekit.rtc": fake_rtc}):
            echo = rtc_aec.AcousticEchoCanceller(sample_rate=16000)
        self.addCleanup(echo.close)

        now = [0.0]
        streams = []

        class _ManualCallbackStream:
            latency = 0.040

            def __init__(self, **kwargs):
                self.callback = kwargs["callback"]
                self.samplerate = kwargs["samplerate"]
                self.channels = kwargs["channels"]
                self.blocksize = kwargs["blocksize"]
                self.active = False
                self.blocks = []

            def __enter__(self):
                self.active = True
                return self

            def __exit__(self, *args):
                self.active = False
                return False

            def tick(self):
                frames = self.blocksize
                buf = bytearray(frames * self.channels * 2)
                timing = types.SimpleNamespace(
                    currentTime=now[0], outputBufferDacTime=now[0] + self.latency,
                )
                status = types.SimpleNamespace(output_underflow=False)
                self.callback(buf, frames, timing, status)
                arr = np.frombuffer(buf, dtype=np.int16).reshape(frames, self.channels)[:, 0].copy()
                self.blocks.append(arr)
                now[0] += frames / float(self.samplerate)
                return arr

            def stop(self):
                self.active = False

            def close(self):
                pass

        def fake_raw_output(**kwargs):
            if kwargs["samplerate"] == 16000 or kwargs["channels"] == 1:
                raise _FakePortAudioError("16k/mono unsupported")
            s = _ManualCallbackStream(**kwargs)
            streams.append(s)
            return s

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawOutputStream=fake_raw_output,
            query_devices=lambda dev=None, kind=None: {"default_samplerate": 48000.0, "max_output_channels": 2},
            query_hostapis=lambda: [{"name": "Windows WASAPI"}],
            default=types.SimpleNamespace(device=(0, 1)),
        )

        created_aec_resamplers = []
        orig_resampler = rtc_aec.AudioResampler

        def spy_resampler(src_rate, dst_rate, channels=1, **kwargs):
            created_aec_resamplers.append((src_rate, dst_rate))
            return orig_resampler(src_rate, dst_rate, channels=channels, **kwargs)

        def wait_written(spk, target):
            deadline = time.monotonic() + 2.0
            while spk._written_frames < target and time.monotonic() < deadline:
                time.sleep(0.002)
            self.assertGreaterEqual(spk._written_frames, target)

        tone_8k_20ms = np.full(160, 14000, dtype=np.int16).tobytes()
        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True), \
                mock.patch.object(rtc_aec, "AudioResampler", side_effect=spy_resampler):
            spk = audio_device.SpeakerPlayback(
                1, jitter_buffer_ms=60, fade_ms=4, clock=lambda: now[0],
            )
            spk.echo = echo
            try:
                s = streams[0]
                # Phase 1: play 3 frames @ 8kHz then stop to induce real underflow.
                for idx in range(3):
                    spk.play(tone_8k_20ms, source_rate=8000)
                    if idx < 2:
                        s.tick()
                        s.tick()
                wait_written(spk, 3)
                # Pull 6x10ms active + 1x10ms underflow fade-out + 1x10ms silence.
                for _ in range(8):
                    s.tick()
                # Wait for worker to process the underflow boundary and feed AEC fade-out tail.
                deadline = time.monotonic() + 2.0
                while not spk._jitter_buffer.is_buffering and time.monotonic() < deadline:
                    time.sleep(0.002)
                self.assertTrue(spk._jitter_buffer.is_buffering)

                # Phase 2: resume 8kHz audio then call flush() while actively playing.
                for idx in range(3):
                    spk.play(tone_8k_20ms, source_rate=8000)
                    if idx < 2:
                        s.tick()
                        s.tick()
                wait_written(spk, 6)
                s.tick()
                s.tick()
                spk.flush()
                flushed_tail = s.tick()
                after_flush = s.tick()
                # Flush produces a smooth fade-out tail followed immediately by pure silence.
                self.assertGreater(int(flushed_tail[0]), 8000)
                self.assertEqual(int(flushed_tail[-1]), 0)
                self.assertEqual(int(np.max(np.abs(after_flush))), 0)
                time.sleep(0.02)
            finally:
                spk.close()

        # AEC3 resampler must stay locked on 8000 -> 16000 and NEVER rebuild at 48000 -> 16000.
        self.assertEqual(created_aec_resamplers, [(8000, 16000)])
        self.assertEqual(echo._source_rate, 8000)

    def test_speaker_playback_audio_splice_resets_resampler_and_fades_smoothly_in_output_domain(self):
        import time
        import numpy as np

        now = [0.0]
        streams = []

        class _ManualCallbackStream:
            latency = 0.030

            def __init__(self, **kwargs):
                self.callback = kwargs["callback"]
                self.samplerate = kwargs["samplerate"]
                self.channels = kwargs["channels"]
                self.blocksize = kwargs["blocksize"]
                self.active = False
                self.blocks = []

            def __enter__(self):
                self.active = True
                return self

            def __exit__(self, *args):
                self.active = False
                return False

            def tick(self):
                frames = self.blocksize
                buf = bytearray(frames * self.channels * 2)
                timing = types.SimpleNamespace(
                    currentTime=now[0], outputBufferDacTime=now[0] + self.latency,
                )
                status = types.SimpleNamespace(output_underflow=False)
                self.callback(buf, frames, timing, status)
                arr = np.frombuffer(buf, dtype=np.int16).reshape(frames, self.channels)[:, 0].copy()
                self.blocks.append(arr)
                now[0] += frames / float(self.samplerate)
                return arr

            def stop(self):
                self.active = False

            def close(self):
                pass

        def fake_raw_output(**kwargs):
            if kwargs["samplerate"] == 16000 or kwargs["channels"] == 1:
                raise _FakePortAudioError("16k/mono unsupported")
            s = _ManualCallbackStream(**kwargs)
            streams.append(s)
            return s

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawOutputStream=fake_raw_output,
            query_devices=lambda dev=None, kind=None: {"default_samplerate": 48000.0, "max_output_channels": 2},
            query_hostapis=lambda: [{"name": "Windows WASAPI"}],
            default=types.SimpleNamespace(device=(0, 1)),
        )

        pos_20ms = np.full(160, 16000, dtype=np.int16).tobytes()
        neg_20ms = np.full(160, -16000, dtype=np.int16).tobytes()
        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            spk = audio_device.SpeakerPlayback(
                1, jitter_buffer_ms=40, high_water_ms=80, target_water_ms=20, fade_ms=4,
                clock=lambda: now[0],
            )
            try:
                s = streams[0]
                # Start playback with 40ms positive DC; worker fills _ring to _ring_cap (40ms)
                # and naturally pauses on ring backpressure.
                spk.play(pos_20ms, source_rate=8000)
                s.tick()
                s.tick()
                spk.play(pos_20ms, source_rate=8000)
                deadline = time.monotonic() + 2.0
                while spk._written_frames < 2 and time.monotonic() < deadline:
                    time.sleep(0.002)
                self.assertEqual(spk._written_frames, 2)

                # While worker is paused on ring backpressure, overflow high_water with negative DC.
                with mock.patch.object(
                    spk._resampler, "reset", wraps=spk._resampler.reset
                ) as reset_spy:
                    for _ in range(6):
                        spk.play(neg_20ms, source_rate=8000)
                    self.assertGreater(spk._playback_dropped, 0)

                    # Pull audio in 10ms callback ticks until post-splice negative DC plays out.
                    for _ in range(10):
                        s.tick()
                        deadline = time.monotonic() + 0.2
                        while spk._written_frames < 3 and time.monotonic() < deadline:
                            time.sleep(0.001)
                    self.assertGreaterEqual(reset_spy.call_count, 1)
            finally:
                spk.close()

        pcm = np.concatenate(streams[0].blocks).astype(np.int32)
        pos_idx = np.where(pcm > 14000)[0]
        neg_idx = np.where(pcm < -14000)[0]
        self.assertGreater(len(pos_idx), 0)
        self.assertGreater(len(neg_idx), 0)
        # Transition seam from positive DC (+16000) into post-splice negative DC (-16000)
        # must be smoothly crossfaded (no 32000 step click!).
        seam = pcm[pos_idx[-1]:neg_idx[0] + 1]
        self.assertLess(int(np.max(np.abs(np.diff(seam)))), 600)

    def test_odd_341_and_371_sample_frames_resample_cleanly_at_48k_and_44100(self):
        import numpy as np
        from audio_resampler import AudioResampler, HAS_AV

        backends = ("av", "numpy") if HAS_AV else ("numpy",)
        t = np.arange(8000, dtype=np.float64) / 8000.0
        sig = (np.sin(2.0 * np.pi * 440.0 * t) * 14000.0).astype(np.int16).tobytes()
        for backend in backends:
            for dst_rate in (48000, 44100):
                for chunk_samples in (341, 371):
                    with self.subTest(backend=backend, dst_rate=dst_rate, chunk=chunk_samples):
                        r_whole = AudioResampler(8000, dst_rate, 1, backend=backend)
                        whole = r_whole.process(sig)
                        r_whole.close()

                        r_stream = AudioResampler(8000, dst_rate, 1, backend=backend)
                        step = chunk_samples * 2
                        out_chunks = []
                        for i in range(0, len(sig), step):
                            out = r_stream.process(sig[i:i + step])
                            self.assertEqual(len(out) % 2, 0)
                            out_chunks.append(out)
                        r_stream.close()
                        streamed = b"".join(out_chunks)

                        self.assertEqual(len(streamed), len(whole))
                        diff = np.abs(
                            np.frombuffer(streamed, dtype=np.int16).astype(np.int32)
                            - np.frombuffer(whole, dtype=np.int16).astype(np.int32)
                        )
                        self.assertLessEqual(int(np.max(diff)), 1)


class SpeakerPlaybackCallbackArchitectureTests(unittest.TestCase):
    """Comprehensive tests for PortAudio 10ms callback-driven SpeakerPlayback."""

    def _make_fake_sd(self, *, native_rate=48000, max_channels=2, latency=0.020, now_box=None,
                      reject_callback=False):
        if now_box is None:
            now_box = [0.0]
        streams = []

        class _CallbackStream:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.callback = kwargs.get("callback")
                self.samplerate = kwargs["samplerate"]
                self.channels = kwargs["channels"]
                self.blocksize = kwargs["blocksize"]
                self.latency = latency
                self.active = False
                self.closed = False
                self.blocks = []
                self.written = []
                self.write_underflow = False

            def __enter__(self):
                self.active = True
                return self

            def __exit__(self, *args):
                self.active = False
                self.closed = True
                return False

            def tick(self, *, underflow=False):
                import numpy as np

                frames = self.blocksize or (self.samplerate * 10 // 1000)
                buf = bytearray(frames * self.channels * 2)
                timing = types.SimpleNamespace(
                    currentTime=now_box[0],
                    outputBufferDacTime=now_box[0] + self.latency,
                )
                status = types.SimpleNamespace(output_underflow=underflow)
                self.callback(buf, frames, timing, status)
                arr = np.frombuffer(buf, dtype=np.int16).reshape(frames, self.channels).copy()
                self.blocks.append(arr)
                now_box[0] += frames / float(self.samplerate)
                return arr

            def write(self, data):
                import numpy as np

                self.written.append(np.frombuffer(data, dtype=np.int16).copy())
                return self.write_underflow

            def stop(self):
                self.active = False

            def close(self):
                self.closed = True

        def fake_raw_output(**kwargs):
            if reject_callback and kwargs.get("callback") is not None:
                raise _FakePortAudioError("callback unsupported")
            if kwargs["samplerate"] != native_rate or kwargs["channels"] != max_channels:
                raise _FakePortAudioError("requires native rate/channels")
            s = _CallbackStream(**kwargs)
            streams.append(s)
            return s

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawOutputStream=fake_raw_output,
            query_devices=lambda dev=None, kind=None: {
                "default_samplerate": float(native_rate),
                "max_output_channels": max_channels,
            },
            query_hostapis=lambda: [{"name": "Windows WASAPI"}],
            default=types.SimpleNamespace(device=(0, 1)),
        )
        return fake_sd, streams, now_box

    def test_real_audio_40ms_and_five_web_talkback_profiles_zero_underflow_and_unity_correlation(self):
        import os
        import time
        import numpy as np
        import alaw
        import media_diag
        from audio_resampler import AudioResampler

        asset_path = os.path.join(os.path.dirname(__file__), "..", "assets", "audio.g711a")
        with open(asset_path, "rb") as f:
            raw_alaw = f.read(8000 * 3)  # 3 seconds of clean 8kHz real speech asset
        pcm_8k = alaw.alaw_decode(raw_alaw)
        samples_8k = np.frombuffer(pcm_8k, dtype=np.int16)

        # Reference offline resample 8kHz -> 48kHz (same AudioResampler backend, zero glitches).
        ref_resampler = AudioResampler(8000, 48000, channels=1)
        ref_48k = np.frombuffer(ref_resampler.process(pcm_8k), dtype=np.int16).astype(np.float64)
        ref_resampler.close()

        profiles = [
            ("40ms_realtime_groupF", [320], 0.0),
            ("42.6ms_web_341", [341], 0.0),
            ("46.4ms_web_371", [371], 0.0),
            ("[80,5.25]ms_web", [640, 42], 0.0),
            ("[80,48]ms+15ms_jitter", [640, 384], 15.0),
            ("[80,48]ms+30ms_weak_net", [640, 384], 30.0),
            ("[80x3,16]ms_web", [640, 640, 640, 128], 0.0),
        ]
        jitter_seq = [0.0, 1.0, -1.0, 0.8, -0.7, 0.5, -0.5]

        for name, slice_lens, jitter_ms in profiles:
            with self.subTest(profile=name):
                media_diag.reset()
                now = [0.0]
                fake_sd, streams, _ = self._make_fake_sd(
                    native_rate=48000, max_channels=2, latency=0.020, now_box=now,
                )
                with mock.patch.object(audio_device.sys, "platform", "win32"), \
                        mock.patch.object(audio_device, "sd", fake_sd), \
                        mock.patch.object(audio_device, "HAS_SD", True):
                    spk = audio_device.SpeakerPlayback(
                        1, jitter_buffer_ms=60, fade_ms=4, clock=lambda: now[0],
                    )
                    try:
                        self.assertTrue(spk.callback_mode)
                        s = streams[0]
                        self.assertEqual((s.samplerate, s.channels, s.blocksize), (48000, 2, 480))

                        # Build scheduled arrival timeline (time_sec, chunk_bytes) for ~2.0s of audio.
                        events = []
                        cursor = 0
                        burst_idx = 0
                        burst_samples = sum(slice_lens)
                        burst_period_s = burst_samples / 8000.0
                        target_samples = 8000 * 2
                        while cursor + burst_samples <= target_samples:
                            jit_s = (
                                jitter_seq[burst_idx % len(jitter_seq)] * (jitter_ms / 1000.0)
                                if burst_idx > 0
                                else 0.0
                            )
                            base_t = max(0.0, burst_idx * burst_period_s + jit_s)
                            for frag_idx, n_samp in enumerate(slice_lens):
                                chunk = samples_8k[cursor:cursor + n_samp].tobytes()
                                cursor += n_samp
                                events.append((base_t + frag_idx * 0.0005, chunk))
                            burst_idx += 1

                        # Drive simulated 10ms PortAudio callback strictly in lockstep with packet arrivals.
                        pushed_total = 0
                        ev_idx = 0
                        end_t = events[-1][0]
                        while now[0] <= end_t + 0.001:
                            while ev_idx < len(events) and events[ev_idx][0] <= now[0] + 1e-6:
                                spk.play(events[ev_idx][1], source_rate=8000)
                                pushed_total += 1
                                ev_idx += 1
                            # Wait deterministically until worker has finished resampling every
                            # eligible arrived frame into the ring (not merely popped from jb).
                            deadline = time.monotonic() + 0.5
                            while (
                                not spk._jitter_buffer.is_buffering
                                and spk._written_frames < (pushed_total - spk._playback_dropped)
                                and spk._ring_buffered_ms() < spk._ring_cap_ms
                                and time.monotonic() < deadline
                            ):
                                time.sleep(0.0005)
                            s.tick()

                        # Zero hardware underflows, zero false buffer underflows, zero drops!
                        self.assertEqual(spk.hw_underflows, 0)
                        self.assertEqual(spk.buf_underflows, 0)
                        self.assertEqual(spk._playback_dropped, 0)
                        self.assertEqual(media_diag.snapshot().speaker_underflow_total, 0)
                        self.assertEqual(media_diag.snapshot().speaker_dropped_total, 0)
                        self.assertGreater(spk.buffered_ms, 0.0)
                    finally:
                        spk.close()

                # Verify rendered stereo output matches clean reference waveform (correlation ~1.0
                # and sample-exact within +/-1 int16 LSB after the 4ms resume fade-in).
                all_stereo = np.concatenate(streams[0].blocks, axis=0)
                self.assertTrue(np.array_equal(all_stereo[:, 0], all_stereo[:, 1]))
                out_mono = all_stereo[:, 0].astype(np.float64)
                nz = np.where(np.abs(out_mono) > 0)[0]
                self.assertGreater(len(nz), 24000)
                # Playback starts on an exact 10ms (480-sample) callback block boundary.
                play_start = (int(nz[0]) // 480) * 480
                skip = 960  # skip initial 20ms (well past 4ms fade-in + FIR warm-up)
                seg_len = min(len(out_mono) - (play_start + skip), len(ref_48k) - skip, 48000)
                self.assertGreater(seg_len, 24000)
                out_seg = out_mono[play_start + skip:play_start + skip + seg_len]
                ref_seg = ref_48k[skip:skip + seg_len]
                corr = float(np.corrcoef(out_seg, ref_seg)[0, 1])
                self.assertGreater(corr, 0.9999)
                self.assertLessEqual(int(np.max(np.abs(out_seg - ref_seg))), 1)

    def test_hw_output_underflow_status_is_recorded_and_multichannel_upmix_zeroes_surround_lfe(self):
        import time
        import numpy as np
        import media_diag

        for channels in (2, 6, 8):
            with self.subTest(channels=channels):
                media_diag.reset()
                now = [0.0]
                fake_sd, streams, _ = self._make_fake_sd(
                    native_rate=48000, max_channels=channels, latency=0.020, now_box=now,
                )
                tone_40ms = np.full(640, 12000, dtype=np.int16).tobytes()
                with mock.patch.object(audio_device, "sd", fake_sd), \
                        mock.patch.object(audio_device, "HAS_SD", True):
                    spk = audio_device.SpeakerPlayback(
                        1, jitter_buffer_ms=60, fade_ms=4, clock=lambda: now[0],
                    )
                    try:
                        s = streams[0]
                        self.assertEqual(s.channels, channels)
                        spk.play(tone_40ms, source_rate=16000)
                        for _ in range(4):
                            s.tick()
                        spk.play(tone_40ms, source_rate=16000)
                        deadline = time.monotonic() + 2.0
                        while spk._written_frames < 2 and time.monotonic() < deadline:
                            time.sleep(0.002)

                        # Simulate one hardware PortAudio output_underflow flag.
                        blk = s.tick(underflow=True)
                        self.assertEqual(spk.hw_underflows, 1)
                        self.assertEqual(media_diag.snapshot().speaker_underflow_total, 1)

                        # Front L/R carry the active signal; ch2..chN-1 are exact 0 (never feed LFE).
                        self.assertGreater(int(np.max(np.abs(blk[:, 0]))), 8000)
                        self.assertTrue(np.array_equal(blk[:, 0], blk[:, 1]))
                        if channels > 2:
                            self.assertEqual(int(np.max(np.abs(blk[:, 2:]))), 0)
                    finally:
                        spk.close()

    def test_volume_ramp_mute_and_clean_close_without_clipping_or_lingering_threads(self):
        import time
        import numpy as np
        import desktop_sound

        old_vol = desktop_sound.volume
        self.addCleanup(lambda: setattr(desktop_sound, "volume", old_vol))
        desktop_sound.volume = 100

        now = [0.0]
        fake_sd, streams, _ = self._make_fake_sd(
            native_rate=48000, max_channels=2, latency=0.020, now_box=now,
        )
        # Near full-scale 16kHz tone to verify zero int16 overflow during volume transitions.
        hot_40ms = np.full(640, 30000, dtype=np.int16).tobytes()
        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            spk = audio_device.SpeakerPlayback(
                1, jitter_buffer_ms=40, fade_ms=4, clock=lambda: now[0],
            )
            worker_thread = spk._thread
            try:
                s = streams[0]
                spk.play(hot_40ms, source_rate=16000)
                for _ in range(4):
                    s.tick()
                deadline = time.monotonic() + 2.0
                while spk._written_frames < 1 and time.monotonic() < deadline:
                    time.sleep(0.002)
                for _ in range(3):
                    s.tick()

                # Drop volume to 30% -> smooth ramp, no clipping.
                desktop_sound.volume = 30
                spk.play(hot_40ms, source_rate=16000)
                deadline = time.monotonic() + 2.0
                while spk._written_frames < 2 and time.monotonic() < deadline:
                    time.sleep(0.002)
                for _ in range(4):
                    s.tick()

                # Mute to 0% -> decays cleanly to exact silence.
                desktop_sound.volume = 0
                spk.play(hot_40ms, source_rate=16000)
                deadline = time.monotonic() + 2.0
                while spk._written_frames < 3 and time.monotonic() < deadline:
                    time.sleep(0.002)
                for _ in range(5):
                    s.tick()
            finally:
                spk.close()

        self.assertFalse(worker_thread.is_alive())
        self.assertTrue(streams[0].closed)
        self.assertIsNone(spk._resampler)
        self.assertIsNone(spk._stream)

        mono = np.concatenate([b[:, 0] for b in streams[0].blocks]).astype(np.int32)
        # Reached high level (~30000), ramped to ~9000, then muted to exact 0.
        self.assertGreater(int(np.max(mono)), 25000)
        self.assertEqual(int(mono[-1]), 0)
        # No int16 wraparound/sign-flip glitches anywhere in the waveform.
        self.assertGreaterEqual(int(np.min(mono)), -2000)

    def test_callback_open_failure_falls_back_cleanly_to_blocking_write_mode(self):
        import time
        import numpy as np
        import media_diag

        media_diag.reset()
        now = [0.0]
        fake_sd, streams, _ = self._make_fake_sd(
            native_rate=48000, max_channels=2, latency=0.025, now_box=now,
            reject_callback=True,
        )
        tone_20ms = np.full(320, 12000, dtype=np.int16).tobytes()
        with mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            spk = audio_device.SpeakerPlayback(1, jitter_buffer_ms=40, fade_ms=4)
            try:
                self.assertFalse(spk.callback_mode)
                streams[0].write_underflow = True
                spk.play(tone_20ms, source_rate=16000)
                spk.play(tone_20ms, source_rate=16000)
                deadline = time.monotonic() + 2.0
                while spk._written_frames < 2 and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertGreaterEqual(spk._written_frames, 2)
                self.assertGreaterEqual(spk.hw_underflows, 1)
                self.assertGreaterEqual(media_diag.snapshot().speaker_underflow_total, 1)
            finally:
                spk.close()
        self.assertTrue(streams[0].closed)

    def test_macos_prefers_native_48k_2ch_and_20ms_callback_and_forbids_zero_blocksize(self):
        opened = []

        class _AcceptAllCoreAudioStream:
            latency = 0.036

            def __init__(self, **kwargs):
                self.kwargs = kwargs
                opened.append((
                    "in" if kwargs.get("_is_in") else "out",
                    kwargs["samplerate"],
                    kwargs["channels"],
                    kwargs["blocksize"],
                    kwargs.get("callback") is not None,
                ))

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def stop(self):
                pass

            def close(self):
                pass

        def make_in(**kwargs):
            return _AcceptAllCoreAudioStream(_is_in=True, **kwargs)

        def make_out(**kwargs):
            return _AcceptAllCoreAudioStream(_is_in=False, **kwargs)

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawInputStream=make_in,
            RawOutputStream=make_out,
            query_devices=lambda dev=None, kind=None: {
                "default_samplerate": 48000.0,
                "max_input_channels": 1,
                "max_output_channels": 2,
            },
            query_hostapis=lambda: [{"name": "Core Audio"}],
            default=types.SimpleNamespace(device=(0, 1)),
        )

        # Even though CoreAudio would accept 16kHz/8kHz, macOS must open native 48kHz
        # (2ch stereo for output, 1ch for input) and clamp callback pkt_ms=0 to 20ms.
        with mock.patch.object(audio_device.sys, "platform", "darwin"), \
                mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            self.assertEqual(audio_device.callback_block_ms(), 20)
            out_s, out_rate = audio_device.open_output_stream(
                1, target_rate=16000, channels=1, pkt_ms=20, callback=lambda *a: None,
            )
            in_s, in_rate = audio_device.open_input_stream(
                0, target_rate=16000, channels=1, pkt_ms=20, callback=lambda *a: None,
            )
            out_zero, out_zero_rate = audio_device.open_output_stream(
                1, target_rate=8000, channels=1, pkt_ms=0, callback=lambda *a: None,
            )

        self.assertEqual((out_rate, in_rate, out_zero_rate), (48000, 48000, 48000))
        self.assertIsNotNone(out_s)
        self.assertIsNotNone(in_s)
        self.assertIsNotNone(out_zero)
        self.assertEqual(opened, [
            ("out", 48000, 2, 960, True),
            ("in", 48000, 1, 960, True),
            ("out", 48000, 2, 960, True),
        ])

        # Minimal mock without query_devices still falls back cleanly to target_rate on darwin.
        opened.clear()
        minimal_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawInputStream=make_in,
            RawOutputStream=make_out,
            default=types.SimpleNamespace(device=(0, 1)),
        )
        with mock.patch.object(audio_device.sys, "platform", "darwin"), \
                mock.patch.object(audio_device, "sd", minimal_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            _, fallback_rate = audio_device.open_output_stream(1, target_rate=16000, channels=1, pkt_ms=20)
        self.assertEqual(fallback_rate, 16000)
        self.assertEqual(opened, [("out", 16000, 1, 320, False)])

    def test_macos_speaker_playback_uses_20ms_blocks_and_never_retries_pkt_ms_zero(self):
        import time
        import numpy as np

        cb_attempts = []

        class _RejectCallbackStream:
            latency = 0.036

            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.closed = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.closed = True
                return False

            def write(self, _data):
                return False

            def stop(self):
                pass

            def close(self):
                self.closed = True

        def fake_raw_out(**kwargs):
            cb_attempts.append((kwargs["samplerate"], kwargs["channels"], kwargs["blocksize"], kwargs.get("callback") is not None))
            if kwargs.get("callback") is not None:
                raise _FakePortAudioError("callback rejected")
            return _RejectCallbackStream(**kwargs)

        fake_sd = types.SimpleNamespace(
            PortAudioError=_FakePortAudioError,
            RawOutputStream=fake_raw_out,
            query_devices=lambda dev=None, kind=None: {
                "default_samplerate": 48000.0,
                "max_output_channels": 2,
            },
            query_hostapis=lambda: [{"name": "Core Audio"}],
            default=types.SimpleNamespace(device=(0, 1)),
        )

        with mock.patch.object(audio_device.sys, "platform", "darwin"), \
                mock.patch.object(audio_device, "sd", fake_sd), \
                mock.patch.object(audio_device, "HAS_SD", True):
            spk = audio_device.SpeakerPlayback(1, jitter_buffer_ms=40, fade_ms=4)
            try:
                self.assertFalse(spk.callback_mode)
            finally:
                spk.close()

        # No attempt on macOS may ever pass blocksize=0 (pkt_ms=0).
        self.assertTrue(all(bs > 0 for _, _, bs, _ in cb_attempts))
        # First attempt was 48kHz 2ch 960 (20ms) callback, then blocking fallback with 960.
        self.assertEqual(cb_attempts[0], (48000, 2, 960, True))
        self.assertEqual(cb_attempts[-1], (48000, 2, 960, False))

        # Verify macOS 20ms callback mode plays 48kHz/2ch smoothly with 0 underflows.
        now = [0.0]
        fake_sd_ok, streams, _ = self._make_fake_sd(
            native_rate=48000, max_channels=2, latency=0.036, now_box=now,
        )
        tone_20ms = np.full(320, 12000, dtype=np.int16).tobytes()
        with mock.patch.object(audio_device.sys, "platform", "darwin"), \
                mock.patch.object(audio_device, "sd", fake_sd_ok), \
                mock.patch.object(audio_device, "HAS_SD", True):
            spk = audio_device.SpeakerPlayback(1, jitter_buffer_ms=60, fade_ms=4, clock=lambda: now[0])
            try:
                self.assertTrue(spk.callback_mode)
                s = streams[0]
                self.assertEqual((s.samplerate, s.channels, s.blocksize), (48000, 2, 960))
                for idx in range(6):
                    spk.play(tone_20ms, source_rate=16000)
                    if idx >= 2:
                        deadline = time.monotonic() + 1.0
                        while spk._written_frames < idx + 1 and time.monotonic() < deadline:
                            time.sleep(0.001)
                    s.tick()
                self.assertEqual(spk.hw_underflows, 0)
                self.assertEqual(spk.buf_underflows, 0)
            finally:
                spk.close()

    def test_h5_342_byte_five_frame_burst_expands_high_water_without_drops(self):
        # Real H5 talkback sends 342-byte 8kHz A-law frames (42.75ms each).
        # A 5-frame (~213.75ms) burst must trigger adaptive high-water expansion instead of
        # trimming to 60ms and creating silence holes.
        now = [0.0]
        jb = audio_device.PlaybackJitterBuffer(clock=lambda: now[0])
        frame_342 = b"\x11\x22" * 342  # 42.75ms @ 8kHz
        total_dropped = 0
        for burst in range(8):
            base_t = burst * (5 * 0.04275)
            for frag in range(5):
                now[0] = base_t + frag * 0.002
                total_dropped += jb.push(frame_342, 8000)
            while not jb.is_buffering and not jb.empty():
                _, _, ev = jb.pop(timeout=0)
                self.assertNotEqual(ev, "audio_splice")
        self.assertEqual(total_dropped, 0)
        self.assertGreaterEqual(jb.effective_high_water_ms, 290.0)

    def test_desktop_sound_play_pcm_fades_edges_feeds_ringtone_gap_silence_and_fades_on_cancel(self):
        import threading
        import numpy as np
        import desktop_sound

        written = []
        aborted = []

        class _FakeOutStream:
            def __init__(self):
                self.closed = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def write(self, data):
                written.append(np.frombuffer(data, dtype=np.int16).copy())
                return False

            def abort(self):
                aborted.append(True)

            def close(self):
                self.closed = True

        # 1) One-shot binding announcement: smooth head fade-in, smooth tail fade-out, trailing silence.
        tone_8k = np.full(800, 16000, dtype=np.int16).tobytes()  # 100ms @ 8kHz
        cancel = threading.Event()
        stream = _FakeOutStream()
        with mock.patch("audio_device.open_output_stream", return_value=(stream, 48000)):
            desktop_sound.play_binding(tone_8k, 1, cancel)
        self.assertTrue(stream.closed)
        self.assertFalse(aborted)
        full = np.concatenate(written).astype(np.int32)
        self.assertLess(abs(int(full[0])), 500)
        self.assertGreater(int(np.max(full)), 14000)
        self.assertEqual(int(full[-1]), 0)
        self.assertLess(int(np.max(np.abs(np.diff(full)))), 1200)

        # 2) Looping ringtone: gap between loops writes continuous silence chunks (no underflow!).
        written.clear()
        cancel2 = threading.Event()
        stream2 = _FakeOutStream()
        writes_seen = [0]

        orig_write = stream2.write

        def cancel_after_gap(data):
            orig_write(data)
            writes_seen[0] += 1
            # 5 active 20ms chunks + 18 silence gap chunks = 23; cancel at start of loop 2.
            if writes_seen[0] >= 25:
                cancel2.set()
            return False

        stream2.write = cancel_after_gap
        with mock.patch("audio_device.open_output_stream", return_value=(stream2, 48000)):
            desktop_sound._play_pcm(tone_8k, 8000, 1, cancel2, volume_percent=lambda: 100)
        self.assertTrue(stream2.closed)
        # Verify continuous silence chunks were written during the 0.35s gap and cancel emitted fade-out.
        silent_chunks = [c for c in written if int(np.max(np.abs(c))) == 0]
        self.assertGreaterEqual(len(silent_chunks), 15)
        full2 = np.concatenate(written).astype(np.int32)
        self.assertEqual(int(full2[-1]), 0)
        self.assertLess(int(np.max(np.abs(np.diff(full2)))), 1200)


if __name__ == "__main__":
    unittest.main()
