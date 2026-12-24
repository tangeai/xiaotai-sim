#!/usr/bin/env python3

import ctypes
import os
import tempfile
import threading
import unittest
from unittest import mock


import rtc_call_media


_STATE_FIELDS = {
    "send_audio_path": "_send_audio_path",
    "send_video_path": "_send_video_path",
    "recv_dir": "_recv_dir",
    "device_id": "_device_id",
    "send_audio_fmt": "_send_audio_fmt",
    "send_video_fmt": "_send_video_fmt",
    "recv_video_fmt": "_recv_video_fmt",
    "recv_recorder": "_recv_recorder",
    "recv_vf": "_recv_vf",
    "recv_video_path": "_recv_video_path",
    "stream_thread": "_stream_thread",
    "mic_thread": "_mic_thread",
    "video_thread": "_video_thread",
    "hconn": "_hconn",
    "hw_audio": "_hw_audio",
    "hw_audio_fmt": "_hw_audio_fmt",
    "hw_mic_device": "_hw_mic_device",
    "hw_spk_device": "_hw_spk_device",
    "hw_spk": "_hw_spk",
    "receive_work": "_receive_work",
    "echo_gate": "_echo_gate",
    "session_video_capable": "_session_video_capable",
    "audio_enabled": "_audio_enabled",
    "video_enabled": "_video_enabled",
    "video_generation": "_video_generation",
}


class _FakeThread:
    def __init__(self, target, args=(), daemon=None, name=None):
        self.target = target
        self.args = args
        self.daemon = daemon
        self.name = name
        self.started = False

    def start(self):
        self.started = True

    def is_alive(self):
        return self.started

    def join(self, timeout=None):
        self.started = False


class RtcCallMediaTests(unittest.TestCase):
    def setUp(self):
        self._saved = {
            name: getattr(rtc_call_media, attr_name)
            for name, attr_name in _STATE_FIELDS.items()
        }
        rtc_call_media._stream_stop.clear()

    def tearDown(self):
        if rtc_call_media._recv_vf is not None:
            rtc_call_media._recv_vf.close()
            rtc_call_media._recv_vf = None
        if rtc_call_media._recv_recorder is not None:
            rtc_call_media._recv_recorder.close()
            rtc_call_media._recv_recorder = None
        for name, attr_name in _STATE_FIELDS.items():
            setattr(rtc_call_media, attr_name, self._saved[name])
        rtc_call_media._stream_stop.set()

    def test_start_allows_audio_only_file_mode(self):
        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            with open(audio_path, "wb") as target:
                target.write(b"\xd5" * 320)

            rtc_call_media.configure(
                "DEV000001",
                audio_path,
                "",
                root,
                audio_fmt="alaw_8khz",
                up_video_fmt="h264",
                down_video_fmt="h264",
            )
            rtc_call_media.set_hconn(0x1234)
            rtc_call_media._hw_audio = False
            rtc_call_media._stream_thread = None

            original_thread = rtc_call_media.threading.Thread
            rtc_call_media.threading.Thread = _FakeThread
            try:
                rtc_call_media.start()
                self.assertIsNotNone(rtc_call_media._stream_thread)
                self.assertTrue(rtc_call_media._stream_thread.started)
                self.assertIsNone(rtc_call_media._recv_vf)
                self.assertEqual(rtc_call_media._recv_video_path, "")
            finally:
                rtc_call_media.threading.Thread = original_thread
                rtc_call_media.stop()

    def test_audio_call_does_not_start_configured_video(self):
        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            video_path = os.path.join(root, "video.h264")
            with open(audio_path, "wb") as target:
                target.write(b"\xd5" * 320)
            with open(video_path, "wb") as target:
                target.write(b"\x00\x00\x00\x01\x65\x80")

            rtc_call_media.configure(
                "DEV000001",
                audio_path,
                video_path,
                root,
                audio_fmt="alaw_8khz",
                up_video_fmt="h264",
                down_video_fmt="h264",
            )
            rtc_call_media.prepare_session(False)
            rtc_call_media.set_hconn(0x1234)
            rtc_call_media._hw_audio = False
            rtc_call_media._stream_thread = None

            with mock.patch.object(
                    rtc_call_media.threading, "Thread",
                    side_effect=_FakeThread):
                rtc_call_media.start()

            self.assertIsNotNone(rtc_call_media._stream_thread)
            self.assertIsNone(rtc_call_media._video_thread)
            self.assertIsNone(rtc_call_media._recv_vf)
            self.assertEqual(rtc_call_media._recv_video_path, "")
            rtc_call_media.stop()

    def test_video_subscription_cannot_override_audio_call(self):
        rtc_call_media._send_video_path = "video.h264"

        rtc_call_media.prepare_session(False)
        self.assertEqual(
            rtc_call_media._subscription_state()[:3],
            (False, False, False),
        )
        self.assertTrue(
            rtc_call_media.subscribe_audio(rtc_call_media.AUDIO_STREAM_ID))
        self.assertFalse(
            rtc_call_media.subscribe_video(rtc_call_media.VIDEO_STREAM_ID))
        self.assertEqual(
            rtc_call_media._subscription_state()[:3],
            (True, False, False),
        )

        rtc_call_media.prepare_session(True)
        self.assertEqual(
            rtc_call_media._subscription_state()[:3],
            (False, True, False),
        )
        self.assertTrue(
            rtc_call_media.subscribe_audio(rtc_call_media.AUDIO_STREAM_ID))
        self.assertTrue(
            rtc_call_media.subscribe_video(rtc_call_media.VIDEO_STREAM_ID))
        self.assertEqual(
            rtc_call_media._subscription_state()[:3],
            (True, True, True),
        )
        self.assertTrue(
            rtc_call_media.unsubscribe_audio(rtc_call_media.AUDIO_STREAM_ID))
        self.assertTrue(
            rtc_call_media.unsubscribe_video(rtc_call_media.VIDEO_STREAM_ID))
        self.assertEqual(
            rtc_call_media._subscription_state()[:3],
            (False, True, False),
        )
        self.assertFalse(
            rtc_call_media.request_video_key_frame(
                rtc_call_media.VIDEO_STREAM_ID))
        self.assertTrue(
            rtc_call_media.subscribe_video(rtc_call_media.VIDEO_STREAM_ID))
        self.assertTrue(
            rtc_call_media.request_video_key_frame(
                rtc_call_media.VIDEO_STREAM_ID))

    def test_start_without_file_audio_skips_output_initialization(self):
        with tempfile.TemporaryDirectory() as root:
            rtc_call_media.configure(
                "DEV000001",
                "",
                "",
                root,
                audio_fmt="alaw_8khz",
                up_video_fmt="h264",
                down_video_fmt="h264",
            )
            rtc_call_media.set_hconn(0x1234)
            rtc_call_media._hw_audio = False

            rtc_call_media.start()

            self.assertIsNone(rtc_call_media._recv_recorder)
            self.assertIsNone(rtc_call_media._recv_vf)
            self.assertEqual(rtc_call_media._recv_video_path, "")
            self.assertIsNone(rtc_call_media._stream_thread)

    def test_hardware_audio_uses_system_default_mic_when_device_index_is_none(self):
        with tempfile.TemporaryDirectory() as root:
            rtc_call_media.configure(
                "DEV000001",
                "",
                "",
                root,
                audio_fmt="pcm_s16le_16khz",
                up_video_fmt="h264",
                down_video_fmt="h264",
            )
            rtc_call_media.set_hconn(0x1234)
            rtc_call_media._hw_audio = True
            rtc_call_media._hw_audio_fmt = "pcm_s16le_16khz"
            rtc_call_media._hw_mic_device = None
            rtc_call_media._hw_spk = mock.Mock()
            rtc_call_media._stream_thread = None

            with mock.patch.object(
                    rtc_call_media.threading, "Thread", side_effect=_FakeThread), \
                    mock.patch.object(rtc_call_media, "_ECHO_GATE_AVAILABLE", False):
                rtc_call_media.start()

            self.assertIsNotNone(rtc_call_media._mic_thread)
            self.assertTrue(rtc_call_media._mic_thread.started)
            self.assertIsNone(rtc_call_media._stream_thread)
            rtc_call_media.stop()

    def test_process_audio_frame_feeds_speaker_directly_without_double_queue(self):
        rtc_call_media._hw_audio = True
        rtc_call_media._hw_spk = mock.Mock()
        rtc_call_media._stream_stop.clear()

        fi = rtc_call_media.TIRTCFRAMEINFO()
        fi.media = rtc_call_media.TIRTC_AUDIO_ALAW
        fi.flags = rtc_call_media.TIRTC_AUDIOSAMPLE_16K16B1C
        fi.length = 320
        alaw_payload = b"\xd5" * 320

        rtc_call_media._process_audio_frame(fi, alaw_payload)

        rtc_call_media._hw_spk.play.assert_called_once()
        pcm_arg = rtc_call_media._hw_spk.play.call_args.args[0]
        self.assertEqual(len(pcm_arg), 640)
        self.assertEqual(rtc_call_media._hw_spk.play.call_args.kwargs["source_rate"], 16000)

    def test_start_ignores_duplicate_start_when_media_thread_is_alive(self):
        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            with open(audio_path, "wb") as target:
                target.write(b"\xd5" * 320)

            rtc_call_media.configure(
                "DEV000001",
                audio_path,
                "",
                root,
                audio_fmt="alaw_8khz",
                up_video_fmt="h264",
                down_video_fmt="h264",
            )
            rtc_call_media.set_hconn(0x1234)
            rtc_call_media._hw_audio = False
            rtc_call_media._stream_thread = _FakeThread(target=lambda: None)
            rtc_call_media._stream_thread.started = True

            with mock.patch.object(rtc_call_media, "AudioRecorder") as recorder_cls, \
                    mock.patch.object(rtc_call_media.threading, "Thread", side_effect=_FakeThread) as thread_ctor:
                rtc_call_media.start()
                recorder_cls.assert_not_called()
                self.assertEqual(thread_ctor.call_count, 0)

    def test_real_file_media_worker_sends_and_stops_cleanly(self):
        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            with open(audio_path, "wb") as target:
                target.write(b"\xd5" * 320)

            rtc_call_media.configure(
                "DEV000001",
                audio_path,
                "",
                root,
                audio_fmt="alaw_8khz",
                up_video_fmt="h264",
                down_video_fmt="h264",
            )
            rtc_call_media.prepare_session(False)
            rtc_call_media.set_hconn(0x1234)
            rtc_call_media._hw_audio = False
            rtc_call_media._stream_thread = None
            sent = threading.Event()

            def send_audio(_hconn, _frame, _buffer):
                sent.set()
                return 0

            with mock.patch.object(
                    rtc_call_media.sdk,
                    "TiRtcSendAudioStream",
                    side_effect=send_audio), \
                    mock.patch.object(rtc_call_media, "_warn") as warn:
                rtc_call_media.start()
                worker = rtc_call_media._stream_thread
                try:
                    self.assertIsNotNone(worker)
                    self.assertFalse(sent.wait(timeout=0.05))
                    self.assertTrue(rtc_call_media.subscribe_audio(
                        rtc_call_media.AUDIO_STREAM_ID))
                    self.assertTrue(sent.wait(timeout=1.0))
                finally:
                    rtc_call_media.stop()

                self.assertFalse(worker.is_alive())
                self.assertFalse(
                    any(
                        "内未退出" in str(call)
                        for call in warn.call_args_list
                    )
                )

    def test_mic_worker_preserves_full_20ms_frame_with_10ms_aec(self):
        import sys
        from types import SimpleNamespace
        import numpy as np

        fmt_cfg = rtc_call_media.AUDIO_FORMATS["alaw_8khz"]
        # 20ms at 8kHz = 160 int16 samples = 320 bytes; make second half distinct from silence.
        samples = np.full(160, 4000, dtype=np.int16)
        pcm_20ms = samples.tobytes()

        class FakeMic:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, frames):
                self.read_calls = getattr(self, "read_calls", 0) + 1
                if self.read_calls > 1:
                    rtc_call_media._stream_stop.set()
                return pcm_20ms, False

        processed_sizes = []

        class FakeAec10ms:
            frame_bytes = 160  # 10ms at 8kHz, like AcousticEchoCanceller(8000)

            def process(self, pcm):
                processed_sizes.append(len(pcm))
                return pcm

        sent_payloads = []

        def fake_send(_hconn, fi_ptr, buf):
            sent_payloads.append(bytes(buf)[:fi_ptr._obj.length])
            rtc_call_media._stream_stop.set()
            return 0

        fake_sd = SimpleNamespace(
            PortAudioError=RuntimeError,
            default=SimpleNamespace(device=(0, 0)),
            query_devices=lambda _dev: {"name": "FakeMic"},
        )
        fake_soxr = SimpleNamespace(ResampleStream=mock.Mock())
        fake_audio_device = SimpleNamespace(open_input_stream=lambda _dev, rate: (FakeMic(), rate))

        rtc_call_media.set_hconn(0x1234)
        rtc_call_media._audio_enabled = True
        rtc_call_media._echo_gate = FakeAec10ms()
        rtc_call_media._hw_mic_device = 0

        with mock.patch.dict(sys.modules, {
                "sounddevice": fake_sd,
                "soxr": fake_soxr,
                "audio_device": fake_audio_device,
            }), mock.patch.object(rtc_call_media.sdk, "TiRtcSendAudioStream", side_effect=fake_send):
            rtc_call_media._mic_worker(fmt_cfg)

        self.assertEqual(processed_sizes, [320])
        self.assertEqual(len(sent_payloads), 1)
        self.assertEqual(len(sent_payloads[0]), 160)
        # Second 10ms half (bytes 80..160) must NOT be padded with A-law silence (0xD5).
        self.assertEqual(sent_payloads[0][:80], sent_payloads[0][80:])
        self.assertNotEqual(sent_payloads[0][80:], b"\xd5" * 80)

    def test_video_only_worker_backs_off_and_recovers_with_keyframe_after_busy(self):
        rtc_call_media._send_video_path = "video.h264"
        rtc_call_media._send_video_fmt = "h264"
        rtc_call_media.set_hconn(0x1234)
        rtc_call_media.prepare_session(True)
        rtc_call_media.subscribe_video(rtc_call_media.VIDEO_STREAM_ID)

        now_ms = [0]
        force_keys = []
        buffer_used = [rtc_call_media.sdk.TIRTC_MAX_SEND_BUFFER_BYTES]

        class _FakeReader:
            fps = 30

            def next_frame(self, force_key=False):
                force_keys.append((now_ms[0], force_key))
                if len(force_keys) >= 3:
                    rtc_call_media._stream_stop.set()
                return b"\x00\x00\x00\x01\x65", force_key

            def close(self):
                pass

        def sleep(seconds):
            now_ms[0] += max(100, int(seconds * 1000))
            if now_ms[0] >= 350:
                buffer_used[0] = 0

        send_results = [rtc_call_media.TIRTC_E_BUSY, 100, 100]

        def send_video(_hconn, _fi, _buf):
            return send_results.pop(0) if send_results else 100

        with mock.patch.object(rtc_call_media, "open_video_source", return_value=_FakeReader()), \
                mock.patch.object(rtc_call_media, "_now_ms", side_effect=lambda: now_ms[0]), \
                mock.patch.object(rtc_call_media.time, "sleep", side_effect=sleep), \
                mock.patch.object(rtc_call_media.sdk, "TiRtcGetSendBufferUsed",
                                  side_effect=lambda _h: buffer_used[0]), \
                mock.patch.object(rtc_call_media.sdk, "TiRtcSendVideoStream",
                                  side_effect=send_video):
            rtc_call_media._video_only_worker()

        # Frame 1: initial keyframe -> BUSY; P-frames skipped during backoff + full buffer;
        # Frame 2 (after >=250ms & drained buffer): force_key=True recovers; Frame 3: P-frame.
        self.assertEqual([fk for _, fk in force_keys], [True, True, False])
        self.assertGreaterEqual(force_keys[1][0], 250)


if __name__ == "__main__":
    unittest.main()
