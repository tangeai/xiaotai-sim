#!/usr/bin/env python3
"""Tests for media_diag real-time audio/video diagnostics and lifecycle safety."""

import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

import media_diag
from media_diag import MediaDiagCollector


class MediaDiagCollectorTests(unittest.TestCase):
    def test_collector_tracks_capture_encode_send_and_audio_metrics(self):
        now = 100.0
        collector = MediaDiagCollector(clock=lambda: now)

        collector.record_capture_mode("1280x720@30.000030fps (nv12)")
        collector.record_video_encoder_config(
            width=1280,
            height=720,
            target_fps=30,
            target_bitrate_bps=1_200_000,
            codec="h264",
        )
        collector.register_stream_live_provider(lambda: (2, 16384))
        fake_speaker = SimpleNamespace(_jitter_buffer=SimpleNamespace(buffered_ms=64.5))
        collector.register_speaker_playback(fake_speaker)
        collector.record_mic_rate(48000)
        collector.record_speaker_rate(48000)
        collector.record_aec_state(enabled=True, delay_ms=42)

        # Simulate 2 seconds of streaming: 60 capture frames, 60 encoded (6 duplicate = 10%), 58 sent.
        for idx in range(60):
            now = 100.0 + (idx + 1) * (2.0 / 60.0)
            collector.record_capture_frame()
            is_key = (idx == 0)
            is_dup = (idx % 10 == 9)
            size = 40_960 if is_key else 4_096
            enc_ms = 12.0 if is_key else 4.0
            collector.record_video_encode(
                frame_bytes=size,
                is_key=is_key,
                is_duplicate=is_dup,
                encode_ms=enc_ms,
            )
            if idx < 58:
                collector.record_video_send(size)
        collector.record_send_busy()
        collector.record_send_busy()
        collector.record_keyframe_request()
        collector.record_mic_overflow()
        collector.record_speaker_underflow()
        collector.record_speaker_underflow()
        collector.record_bwe_bitrate_update(old_bps=1_200_000, new_bps=800_000)
        now = 102.5

        snap = collector.snapshot()
        self.assertAlmostEqual(snap.window_sec, 2.5, places=2)
        self.assertEqual(snap.capture_mode, "1280x720@30.000030fps (nv12)")
        self.assertAlmostEqual(snap.capture_fps, 24.0, places=1)
        self.assertEqual(snap.capture_frames_total, 60)
        self.assertEqual((snap.encode_width, snap.encode_height), (1280, 720))
        self.assertAlmostEqual(snap.encode_fps, 24.0, places=1)
        self.assertEqual(snap.encode_dup_frames_window, 6)
        self.assertAlmostEqual(snap.encode_dup_pct, 10.0, places=1)
        expected_bytes = 40_960 + 59 * 4_096
        self.assertAlmostEqual(snap.encode_bitrate_kbps, expected_bytes * 8.0 / 1000.0 / 2.5, places=1)
        self.assertAlmostEqual(snap.encode_avg_frame_kb, expected_bytes / 60.0 / 1024.0, places=1)
        self.assertAlmostEqual(snap.encode_max_idr_kb, 40.0, places=1)
        self.assertAlmostEqual(snap.encode_avg_ms, (12.0 + 59 * 4.0) / 60.0, places=2)
        self.assertAlmostEqual(snap.encode_max_ms, 12.0, places=2)
        self.assertEqual(snap.encode_target_bitrate_kbps, 800)
        self.assertEqual(snap.bwe_update_count, 1)
        self.assertEqual((snap.bwe_last_from_kbps, snap.bwe_last_to_kbps), (1200, 800))
        self.assertAlmostEqual(snap.bwe_last_age_sec, 0.5, places=2)
        self.assertAlmostEqual(snap.send_fps, 58.0 / 2.5, places=1)
        self.assertAlmostEqual(snap.send_buffer_kb, 16.0, places=1)
        self.assertEqual(snap.send_busy_total, 2)
        self.assertEqual(snap.keyframe_request_total, 1)
        self.assertEqual(snap.viewer_count, 2)
        self.assertEqual(snap.mic_sample_rate, 48000)
        self.assertEqual(snap.speaker_sample_rate, 48000)
        self.assertEqual(snap.mic_overflow_total, 1)
        self.assertEqual(snap.speaker_underflow_total, 2)
        self.assertAlmostEqual(snap.jitter_buffer_ms, 64.5, places=1)
        self.assertTrue(snap.aec_enabled)
        self.assertEqual(snap.aec_delay_ms, 42)

        report = collector.format_report(snap)
        for token in (
            "1280x720@30.000030fps (nv12)",
            "采集FPS=24.0",
            "累计帧数=60",
            "1280x720 目标30fps (h264)",
            "编码FPS=24.0",
            "重复帧=6 (10.0%)",
            "目标=800 kbps",
            "BWE=1200->800 kbps (0.5s前, 共1次)",
            "最大IDR=40.0 KB",
            "发送FPS=23.2",
            "发送缓冲=16.0 KB",
            "BUSY=2",
            "关键帧请求=1",
            "观看者=2",
            "麦克风=48000Hz (溢出=1)",
            "扬声器=48000Hz (欠载=2)",
            "抖动缓冲=64.5 ms",
            "AEC3=启用 (延迟=42 ms)",
        ):
            self.assertIn(token, report)

        # reset() clears counters while preserving negotiated mode, rates, and AEC state.
        now = 105.0
        collector.reset()
        after = collector.snapshot()
        self.assertEqual(after.capture_frames_total, 0)
        self.assertEqual(after.encode_frames_total, 0)
        self.assertEqual(after.send_busy_total, 0)
        self.assertEqual(after.mic_overflow_total, 0)
        self.assertEqual(after.speaker_underflow_total, 0)
        self.assertEqual(after.capture_mode, "1280x720@30.000030fps (nv12)")
        self.assertEqual(after.mic_sample_rate, 48000)
        self.assertTrue(after.aec_enabled)

    def test_rolling_window_reflects_recent_rate_after_long_run(self):
        now = 0.0
        collector = MediaDiagCollector(clock=lambda: now)
        # First 10 seconds at 5 fps (50 frames)
        for i in range(50):
            now = (i + 1) * 0.2
            collector.record_capture_frame()
        # Next 5 seconds at 30 fps (150 frames)
        for i in range(150):
            now = 10.0 + (i + 1) / 30.0
            collector.record_capture_frame()
        snap = collector.snapshot()
        self.assertEqual(snap.capture_frames_total, 200)
        self.assertAlmostEqual(snap.capture_fps, 30.0, delta=0.8)

    def test_periodic_reporter_emits_compact_lines_and_stops_cleanly(self):
        collector = MediaDiagCollector()
        lines: list[str] = []
        done = threading.Event()

        def capture_line(line: str) -> None:
            lines.append(line)
            if len(lines) >= 2:
                done.set()

        collector.record_capture_mode("1280x720@30.000030fps (nv12)")
        collector.start_periodic(0.03, emit_fn=capture_line)
        try:
            self.assertTrue(collector.is_periodic_running())
            collector.record_capture_frame()
            collector.record_video_encode(frame_bytes=2048, is_key=True, encode_ms=3.5)
            collector.record_video_send(2048)
            self.assertTrue(done.wait(timeout=1.5))
        finally:
            stopped = collector.stop_periodic()
        self.assertTrue(stopped)
        self.assertFalse(collector.is_periodic_running())
        self.assertGreaterEqual(len(lines), 2)
        self.assertIn("[media-diag]", lines[0])
        self.assertIn("1280x720@30.000030fps (nv12)", lines[0])

    def test_handle_command_validation(self):
        collector = MediaDiagCollector()
        self.addCleanup(collector.stop_periodic)

        self.assertIn("用法", collector.handle_command([]))
        self.assertIn("用法", collector.handle_command(["unknown"]))
        self.assertIn("无效的周期秒数", collector.handle_command(["on", "0"]))
        self.assertIn("无效的周期秒数", collector.handle_command(["on", "abc"]))
        self.assertIn("未开启", collector.handle_command(["off"]))

        self.assertIn("已开启周期诊断输出（每 5 秒）", collector.handle_command(["on"]))
        self.assertTrue(collector.is_periodic_running())
        self.assertIn("已关闭周期诊断输出", collector.handle_command(["off"]))
        self.assertFalse(collector.is_periodic_running())


class MediaDiagIntegrationTests(unittest.TestCase):
    def tearDown(self):
        media_diag.stop_periodic()

    def test_camera_source_records_capture_encode_and_duplicate_frames(self):
        import camera_video_source

        frame_img = np.full((240, 320, 3), 120, dtype=np.uint8)
        frame_ready = threading.Event()
        allow_next = threading.Event()

        class _SingleShotCapture:
            def __init__(self):
                self._count = 0

            def isOpened(self):
                return True

            def set(self, *_args):
                return True

            def get(self, prop):
                if prop == 5:
                    return 30.0
                return 0.0

            def read(self):
                if self._count == 0:
                    self._count += 1
                    frame_ready.set()
                    return True, frame_img
                allow_next.wait(0.05)
                return False, None

            def release(self):
                pass

        fake_cv2 = SimpleNamespace(
            CAP_PROP_FOURCC=6,
            CAP_PROP_FRAME_WIDTH=3,
            CAP_PROP_FRAME_HEIGHT=4,
            CAP_PROP_FPS=5,
            CAP_PROP_BUFFERSIZE=38,
            CAP_PROP_SAR_NUM=40,
            CAP_PROP_SAR_DEN=41,
            INTER_LINEAR=1,
            VideoCapture=lambda *_a, **_kw: _SingleShotCapture(),
            resize=lambda img, *_a, **_kw: img,
        )

        class _FakePacket(bytes):
            is_keyframe = False

        class _FakeCodec:
            pix_fmt = "yuv420p"
            time_base = None

            def open(self):
                pass

            def encode(self, frame):
                pkt = _FakePacket(b"\x00\x00\x00\x01\x65" + b"\xaa" * 512)
                pkt.is_keyframe = (getattr(frame, "pict_type", None) == "I")
                return [pkt]

        class _FakeFrame:
            def __init__(self):
                self.pts = 0
                self.time_base = None
                self.pict_type = None

        fake_av = SimpleNamespace(
            CodecContext=SimpleNamespace(create=lambda *_a: _FakeCodec()),
            VideoFrame=SimpleNamespace(from_ndarray=lambda *_a, **_kw: _FakeFrame()),
            video=SimpleNamespace(frame=SimpleNamespace(PictureType=SimpleNamespace(I="I", NONE="N"))),
        )

        profile = camera_video_source.CameraProfile(320, 240, 200_000, 30)
        for plat in ("linux", "win32"):
            with self.subTest(platform=plat):
                frame_ready.clear()
                allow_next.clear()
                media_diag.reset()
                with mock.patch.object(camera_video_source.sys, "platform", plat):
                    source = camera_video_source.CameraVideoSource(
                        0, profile=profile, cv2_module=fake_cv2, av_module=fake_av,
                    )
                    try:
                        source.next_frame(force_key=True)
                        # Second call with no new capture frame produces a duplicate frame.
                        source.next_frame(force_key=False)
                    finally:
                        allow_next.set()
                        source.close()

                snap = media_diag.snapshot()
                self.assertEqual(snap.capture_mode, "OpenCV 320x240@30.0fps")
                self.assertGreaterEqual(snap.capture_frames_total, 1)
                self.assertEqual(snap.encode_frames_total, 2)
                self.assertEqual(snap.encode_dup_frames_total, 1)
                self.assertGreater(snap.encode_max_idr_kb, 0.0)
                self.assertGreaterEqual(snap.encode_max_ms, 0.0)

    def test_rtc_stream_stop_service_preserves_media_diag_periodic_thread(self):
        import rtc_stream

        media_diag.start_periodic(1.0, emit_fn=lambda _line: None)
        self.assertTrue(media_diag.is_periodic_running())
        rtc_stream.stop_service()
        self.assertTrue(media_diag.is_periodic_running())

    def test_device_rtc_runtime_shutdown_stops_media_diag_periodic_thread(self):
        from device_rtc_runtime import DeviceRtcRuntime, RuntimeConfig

        stream = mock.Mock()
        voip = mock.Mock()
        ai = mock.Mock()
        call = mock.Mock()
        sdk_runtime = mock.Mock()
        cfg = RuntimeConfig(
            device_id="dev1", device_key="key1", client_id="cid1", mqtt_token="tok",
            tirtc_endpoint="http://rtc", voip_server="http://voip",
            ai_server="http://ai", call_server="http://call",
            up_audio_file="", up_video_file="", down_media_dir="/tmp",
            file_media=True,
        )
        runtime = DeviceRtcRuntime(cfg, stream, voip, ai, call, sdk_runtime=sdk_runtime)
        media_diag.start_periodic(1.0, emit_fn=lambda _line: None)
        self.assertTrue(media_diag.is_periodic_running())
        runtime.shutdown()
        self.assertFalse(media_diag.is_periodic_running())

    def test_rtc_stream_live_diag_and_audio_hooks(self):
        import rtc_stream

        old_conns = rtc_stream._connections.copy()
        try:
            media_diag.reset()
            conn = rtc_stream._StreamConnection(pending=False, send_video_subscribed=True)
            rtc_stream._connections.clear()
            rtc_stream._connections[0x1234] = conn
            with mock.patch.object(rtc_stream.sdk, "TiRtcGetSendBufferUsed", return_value=24576):
                viewers, buf_bytes = rtc_stream._stream_diag_live()
            self.assertEqual(viewers, 1)
            self.assertEqual(buf_bytes, 24576)
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_conns)


if __name__ == "__main__":
    unittest.main()
