#!/usr/bin/env python3

from fractions import Fraction
import os
from pathlib import Path
from types import SimpleNamespace
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import call, patch

import av
import numpy as np
from PIL import Image

from camera_video_source import (
    CAMERA_BIT_RATE,
    CAMERA_FPS,
    CAMERA_HEIGHT,
    CAMERA_WIDTH,
    CameraProfile,
    DEFAULT_CAMERA,
    WECHAT_CAMERA,
    WECHAT_CAMERA_FPS,
    CameraVideoSource,
    _as_annexb,
    camera_index_from_uri,
    camera_source_uri,
    capture_macos_camera_jpeg,
    describe_video_source,
    is_camera_source,
    macos_avfoundation_input_args,
    macos_avfoundation_input_candidates,
    open_video_source,
)


def _fake_image(width=640, height=480):
    return np.zeros((height, width, 3), dtype=np.uint8)


class _FakeCapture:
    def __init__(self):
        self.opened = True
        self.properties = {}

    def isOpened(self):
        return self.opened

    def set(self, prop, value):
        self.properties[prop] = value
        return True

    def get(self, prop):
        return 0

    def read(self):
        time.sleep(0.002)
        return self.opened, (_fake_image() if self.opened else None)

    def release(self):
        self.opened = False


class _FakeCv2:
    CAP_DSHOW = 700
    CAP_PROP_FOURCC = 1
    CAP_PROP_FRAME_WIDTH = 2
    CAP_PROP_FRAME_HEIGHT = 3
    CAP_PROP_FPS = 4
    CAP_PROP_BUFFERSIZE = 5
    CAP_PROP_SAR_NUM = 6
    CAP_PROP_SAR_DEN = 7
    INTER_LINEAR = 6

    def __init__(self):
        self.capture = _FakeCapture()
        self.resize_calls = []

    def VideoCapture(self, index, backend=None):
        self.open_args = (index, backend)
        return self.capture

    @staticmethod
    def VideoWriter_fourcc(*value):
        return 1234

    def resize(self, image, size, interpolation=None):
        self.resize_calls.append((image.shape, size, interpolation))
        return _fake_image(*size)


class _FakeFrame:
    def __init__(self, image):
        self.image = image
        self.pts = None
        self.time_base = None
        self.pict_type = None


class _FakePacket:
    def __init__(self, key):
        self.is_keyframe = key

    def __bytes__(self):
        return b"\x00\x00\x00\x01" + (b"\x65" if self.is_keyframe else b"\x41")


class _FakeCodec:
    def __init__(self):
        self.opened = False
        self.closed = False

    def open(self):
        self.opened = True

    def encode(self, frame):
        return [_FakePacket(frame.pict_type == "I" or frame.pts == 0)]

    def close(self):
        self.closed = True


class _FakeCodecContext:
    created = None

    @classmethod
    def create(cls, name, mode):
        cls.create_args = (name, mode)
        cls.created = _FakeCodec()
        return cls.created


class _FakeVideoFrame:
    @staticmethod
    def from_ndarray(image, format):
        _FakeVideoFrame.last_args = (image, format)
        return _FakeFrame(image)


def _fake_av():
    return SimpleNamespace(
        CodecContext=_FakeCodecContext,
        VideoFrame=_FakeVideoFrame,
        video=SimpleNamespace(
            frame=SimpleNamespace(PictureType=SimpleNamespace(I="I"))),
    )


class CameraVideoSourceTests(unittest.TestCase):
    def _assert_circle(self, source, video_format, size, content_size, center):
        with self.subTest(video_format=video_format):
            payload, is_key = source.next_frame(force_key=True)
            self.assertTrue(is_key)
            decoder = av.CodecContext.create(video_format, "r")
            frame, = decoder.decode(av.Packet(payload)) + decoder.decode(None)
            self.assertEqual((frame.width, frame.height), size)
            pixels = frame.to_ndarray(format="gray")
            yy, xx = np.nonzero(pixels > 180)
            circle_width = int(xx.max() - xx.min() + 1)
            circle_height = int(yy.max() - yy.min() + 1)
            self.assertAlmostEqual(circle_width, circle_height, delta=2,
                                   msg=f"decoded circle: {circle_width}x{circle_height}")
            self.assertAlmostEqual(xx.mean(), center[0], delta=2)
            self.assertAlmostEqual(yy.mean(), center[1], delta=2)
            content_y, content_x = np.nonzero(pixels > 24)
            self.assertEqual((int(np.ptp(content_x)) + 1, int(np.ptp(content_y)) + 1), content_size)
            self.assertAlmostEqual((content_x.min() + content_x.max()) / 2, (size[0] - 1) / 2, delta=1)
            self.assertAlmostEqual((content_y.min() + content_y.max()) / 2, (size[1] - 1) / 2, delta=1)
            if video_format == "h264":
                self.assertEqual(decoder.sample_aspect_ratio, Fraction(1))

    def test_camera_fits_actual_frames_before_encoding(self):
        cv2 = _FakeCv2()
        cv2.resize = lambda frame, size, **_: np.asarray(
            Image.fromarray(frame).resize(size, Image.Resampling.BILINEAR))
        for index, (size, sar, rotation, video_format, encoded_size, content_size, center) in enumerate([
            ((640, 360), 1, 0, "h264", (320, 240), (320, 180), (80, 120)),
            ((640, 480), 1, 0, "mjpeg", (320, 240), (320, 240), (80, 120)),
            ((360, 640), 1, 90, "h264", (240, 320), (240, 135), (120, 126)),
            ((480, 360), Fraction(4, 3), 0, "h264", (320, 240), (320, 180), (80, 120)),
        ]):
            with self.subTest(size=size, sar=sar, rotation=rotation):
                w, h = size
                x, y = np.meshgrid(np.arange(w), np.arange(h))
                mask = ((x - w / 4) * float(sar)) ** 2 + (y - h / 2) ** 2 <= 70 ** 2
                image = np.repeat(np.where(mask, 255, 64).astype(np.uint8)[:, :, None], 3, axis=2)
                cv2.capture = _FakeCapture()

                def read():
                    time.sleep(0.002)
                    return True, image

                cv2.capture.read = read
                open_capture = cv2.VideoCapture
                expected_opens = [call(index, cv2.CAP_DSHOW)]
                if sar != 1:
                    # DirectShow exposes no SAR. Exercise the default backend fallback with SAR.
                    closed = _FakeCapture()
                    closed.release()
                    cv2.capture.get = {cv2.CAP_PROP_SAR_NUM: sar.numerator,
                                       cv2.CAP_PROP_SAR_DEN: sar.denominator}.get
                    open_capture = [closed, cv2.capture]
                    expected_opens.append(call(index))

                with patch("camera_video_source.sys", SimpleNamespace(platform="win32")), \
                        patch.object(cv2, "VideoCapture", side_effect=open_capture) as open_camera:
                    source = CameraVideoSource(index, profile=WECHAT_CAMERA, rotation=rotation,
                                               video_format=video_format, cv2_module=cv2)
                    try:
                        self.assertEqual(open_camera.call_args_list, expected_opens)
                        self.assertEqual(cv2.capture.properties[cv2.CAP_PROP_FRAME_WIDTH], 320)
                        self.assertEqual(cv2.capture.properties[cv2.CAP_PROP_FRAME_HEIGHT], 240)
                        self._assert_circle(source, video_format, encoded_size, content_size, center)
                    finally:
                        source.close()

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires the camera's FFmpeg filter")
    def test_macos_ffmpeg_fits_source_display_aspect_before_h264_encoding(self):
        popen = subprocess.Popen
        for width, height, sar, rotation, size, content_size, center in [
            (640, 360, 1, 0, (320, 240), (320, 180), (80, 120)),
            (640, 480, 1, 0, (320, 240), (320, 240), (80, 120)),
            # 4:2:0 yuv420p pad aligns odd scaled width 135 -> 134 for chroma subsampling.
            (360, 640, 1, 90, (240, 320), (240, 134), (120, 126)),
            (480, 360, Fraction(4, 3), 0, (320, 240), (320, 180), (80, 120)),
        ]:
            with self.subTest(size=(width, height), sar=sar):
                # Generate a circle in display pixels, including for an anamorphic source.
                circle = f"64+191*lte(pow((X-W/4)*{sar},2)+pow(Y-H/2,2),4900)"
                fixture = (f"nullsrc=s={width}x{height}:r=30,format=gbrp,"
                           f"geq=r='{circle}':g='{circle}':b='{circle}',setsar={sar}")

                def capture_fixture(command, **kwargs):
                    return popen([*command[:5], "-f", "lavfi", "-i", fixture,
                                  *command[command.index("-vf"):]], **kwargs)

                with patch("camera_video_source.sys", SimpleNamespace(platform="darwin")), \
                        patch("camera_video_source.subprocess.Popen", side_effect=capture_fixture):
                    source = CameraVideoSource(0, profile=WECHAT_CAMERA, rotation=rotation)
                    try:
                        self._assert_circle(source, "h264", size, content_size, center)
                    finally:
                        source.close()

    def test_capture_is_released_by_the_read_thread_after_read_returns(self):
        entered = threading.Event()
        unblock = threading.Event()
        released = threading.Event()
        reader_ids = set()
        release_ids = []

        class Capture(_FakeCapture):
            def read(self):
                reader_ids.add(threading.get_ident())
                if entered.is_set():
                    unblock.wait(2)
                else:
                    entered.set()
                    return True, _fake_image()
                return True, _fake_image()

            def release(self):
                release_ids.append(threading.get_ident())
                released.set()

        class CV2(_FakeCv2):
            def VideoCapture(self, index, backend=None):
                return Capture()

        source = CameraVideoSource(0, cv2_module=CV2(), av_module=_fake_av())
        stop = threading.Thread(target=source.close)
        stop.start()
        try:
            self.assertTrue(source._stop_event.wait(1))
            self.assertFalse(released.is_set())
        finally:
            unblock.set()
            stop.join(2)
        self.assertFalse(stop.is_alive())
        self.assertEqual(set(release_ids), reader_ids)
        self.assertEqual(len(release_ids), 1)

    def test_macos_camera_reads_complete_frames_from_ffmpeg(self):
        import io
        from camera_video_source import CameraProfile, _MacCameraCapture

        raw_yuv420p = bytes(range(12))
        with patch("camera_video_source.shutil.which", return_value="/opt/homebrew/bin/ffmpeg"), \
                patch("camera_video_source.subprocess.Popen") as popen:
            process = popen.return_value
            process.stdout = io.BytesIO(raw_yuv420p)
            process.poll.return_value = None
            with patch.object(sys, "platform", "darwin"):
                capture = _MacCameraCapture(2, CameraProfile(4, 2, 1000))
            try:
                ok, frame = capture.read()
                self.assertTrue(ok)
                self.assertIsInstance(frame, bytes)
                self.assertEqual(len(frame), 12)
                self.assertEqual(frame, raw_yuv420p)
                command = popen.call_args.args[0]
                self.assertEqual(popen.call_args.kwargs.get("bufsize"), 0)
                self.assertIn("avfoundation", command)
                self.assertIn("2:none", command)
                self.assertIn("yuv420p", command)
                self.assertNotIn("bgr24", command)
                self.assertNotIn("-threads", command)
                self.assertIn("-fflags", command)
                self.assertIn("nobuffer", command)
                self.assertIn("low_delay", command)
                self.assertIn("-probesize", command)
                self.assertIn("32768", command)
                self.assertIn("-analyzeduration", command)
                vf = command[command.index("-vf") + 1]
                self.assertIn("format=yuv420p", vf)
                self.assertNotIn("bgr24", vf)
            finally:
                capture.release()
        process.terminate.assert_called_once()
        self.assertTrue(process.stdout.closed)

    def test_macos_interrupt_stops_subprocess_without_closing_the_reader_pipe(self):
        from camera_video_source import CameraProfile, _MacCameraCapture

        with patch("camera_video_source.shutil.which", return_value="ffmpeg"), \
                patch("camera_video_source.subprocess.Popen") as popen:
            capture = _MacCameraCapture(0, CameraProfile(4, 2, 1000))
            capture.interrupt()
        popen.return_value.kill.assert_called_once()
        popen.return_value.stdout.close.assert_not_called()

    def test_macos_camera_close_reaps_child_during_partial_frame_read(self):
        from camera_video_source import CameraProfile, _MacCameraCapture

        reading_second_frame = threading.Event()
        profile = CameraProfile(4, 2, 1000)
        child = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "import sys, time; sys.stdout.buffer.write(bytes(13)); time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        )
        read = _MacCameraCapture.read
        first_frame_read = False

        def capture_read(capture):
            nonlocal first_frame_read
            if first_frame_read:
                reading_second_frame.set()
            result = read(capture)
            first_frame_read = True
            return result

        try:
            with patch("camera_video_source.sys", SimpleNamespace(platform="darwin")), \
                    patch("camera_video_source.shutil.which", return_value="ffmpeg"), \
                    patch("camera_video_source.subprocess.Popen", return_value=child), \
                    patch.object(_MacCameraCapture, "read", capture_read):
                source = CameraVideoSource(0, profile=profile, av_module=_fake_av())
                reader = source._capture_thread
                try:
                    self.assertTrue(reading_second_frame.wait(2))
                    self.assertIsNone(child.poll())
                finally:
                    source.close()
            self.assertFalse(reader.is_alive())
            self.assertIsNotNone(child.poll())
            self.assertTrue(child.stdout.closed)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=2)
            child.stdout.close()

    def test_camera_uri_helpers(self):
        uri = camera_source_uri(2)
        self.assertEqual(uri, "camera://2")
        self.assertTrue(is_camera_source(uri))
        self.assertEqual(camera_index_from_uri(uri), 2)
        self.assertIn("1280x720 30fps H.264 目标 1200 kbit/s", describe_video_source(uri))
        self.assertIn("240x320 15fps", describe_video_source(uri, profile=WECHAT_CAMERA, rotation=270))
        with self.assertRaises(ValueError):
            camera_source_uri(-1)

    def test_camera_encodes_resized_annexb_key_frame(self):
        cv2 = _FakeCv2()
        source = CameraVideoSource(1, cv2_module=cv2, av_module=_fake_av())
        codec = _FakeCodecContext.created
        capture_thread = source._capture_thread
        try:
            payload, is_key = source.next_frame(force_key=True)
        finally:
            source.close()

        self.assertTrue(payload.startswith(b"\x00\x00\x00\x01\x65"))
        self.assertTrue(is_key)
        self.assertEqual(cv2.open_args, (1, cv2.CAP_DSHOW if sys.platform == "win32" else None))
        self.assertEqual(codec.width, CAMERA_WIDTH)
        self.assertEqual(codec.height, CAMERA_HEIGHT)
        self.assertEqual(codec.framerate, Fraction(CAMERA_FPS, 1))
        self.assertEqual(codec.max_b_frames, 0)
        self.assertIn("repeat-headers=1", codec.options["x264-params"])
        self.assertEqual(cv2.resize_calls[0][1], (960, CAMERA_HEIGHT))
        image, _ = _FakeVideoFrame.last_args
        self.assertEqual(image.shape, (CAMERA_HEIGHT, CAMERA_WIDTH, 3))
        self.assertTrue(codec.closed)
        self.assertFalse(capture_thread.is_alive())

    def test_close_supports_pyav_codec_without_close_method(self):
        source = CameraVideoSource(
            0, cv2_module=_FakeCv2(), av_module=_fake_av())
        capture_thread = source._capture_thread
        source._codec.close = None

        source.close()

        self.assertFalse(capture_thread.is_alive())

    def test_wechat_camera_uses_one_slice_per_h264_frame(self):
        source = CameraVideoSource(0, profile=WECHAT_CAMERA, cv2_module=_FakeCv2(), av_module=_fake_av())
        try:
            codec = _FakeCodecContext.created
            self.assertEqual(codec.width, 320)
            self.assertEqual(codec.height, 240)
            self.assertEqual(codec.bit_rate, 200_000)
            self.assertEqual(codec.framerate, Fraction(WECHAT_CAMERA_FPS, 1))
            self.assertEqual(codec.gop_size, 30)
            self.assertEqual(codec.thread_count, 1)
            params = codec.options["x264-params"].split(":")
            self.assertIn("keyint=30", params)
            self.assertIn("min-keyint=15", params)
            self.assertIn("slices=1", params)
            self.assertIn("sliced-threads=0", params)
            self.assertIn("aud=0", params)
            self.assertEqual(codec.options["profile"], "baseline")
            self.assertEqual(codec.options["forced-idr"], "1")
            self.assertEqual(codec.options["maxrate"], "200000")
            self.assertEqual(codec.options["bufsize"], "200000")
        finally:
            source.close()

    def test_default_camera_encoder_vbv_profile_forced_idr_and_30fps(self):
        cv2 = _FakeCv2()
        source = CameraVideoSource(0, profile=DEFAULT_CAMERA, cv2_module=cv2, av_module=_fake_av())
        try:
            codec = _FakeCodecContext.created
            self.assertEqual(source.fps, 30)
            self.assertEqual(CAMERA_FPS, 30)
            self.assertEqual(CAMERA_BIT_RATE, 1_200_000)
            self.assertEqual(cv2.capture.properties[cv2.CAP_PROP_FPS], 30)
            self.assertEqual(codec.width, 1280)
            self.assertEqual(codec.height, 720)
            self.assertEqual(codec.bit_rate, 1_200_000)
            self.assertEqual(codec.time_base, Fraction(1, 30))
            self.assertEqual(codec.framerate, Fraction(30, 1))
            self.assertEqual(codec.gop_size, 60)
            self.assertEqual(codec.max_b_frames, 0)
            self.assertEqual(codec.options["profile"], "baseline")
            self.assertEqual(codec.options["forced-idr"], "1")
            params = codec.options["x264-params"].split(":")
            self.assertIn("keyint=60", params)
            self.assertIn("min-keyint=30", params)
            self.assertIn("vbv-maxrate=1500", params)
            self.assertIn("vbv-bufsize=1000", params)
            self.assertIn("aud=1", params)
            self.assertIn("repeat-headers=1", params)
            self.assertIn("annexb=1", params)
        finally:
            source.close()

    def test_opencv_capture_requests_30fps_for_high_fps_profiles_and_15fps_for_wechat(self):
        from camera_video_source import open_opencv_camera_capture

        for profile, expected_fps in (
            (DEFAULT_CAMERA, 30),
            (CameraProfile(1280, 720, 1_200_000, 25), 30),
            (WECHAT_CAMERA, 15),
        ):
            with self.subTest(profile_fps=profile.fps):
                cv2 = _FakeCv2()
                cap = open_opencv_camera_capture(0, cv2_module=cv2, profile=profile)
                try:
                    self.assertEqual(cap.properties[cv2.CAP_PROP_FPS], expected_fps)
                finally:
                    cap.release()

    def test_macos_fallback_timeout_budget_covers_all_four_tiers_and_kills_hung_probes(self):
        import io
        from camera_video_source import (
            CAMERA_FIRST_FRAME_TIMEOUT_SEC,
            _MACOS_FALLBACK_FIRST_FRAME_TIMEOUT_SEC,
            _MacCameraCapture,
        )

        # Three fallback tiers must leave ample time for the 4th tier inside the outer timeout.
        self.assertLess(
            3 * _MACOS_FALLBACK_FIRST_FRAME_TIMEOUT_SEC + 2.0,
            CAMERA_FIRST_FRAME_TIMEOUT_SEC,
        )

        def _fake_proc(stream):
            proc = SimpleNamespace(
                stdout=stream,
                poll=lambda: None,
                terminated=False,
                killed=False,
                waited=False,
            )
            proc.terminate = lambda: setattr(proc, "terminated", True)
            proc.kill = lambda: setattr(proc, "killed", True)
            proc.wait = lambda timeout=None: setattr(proc, "waited", True)
            return proc

        expected_frame = bytes(range(12))
        procs = [
            _fake_proc(io.BytesIO(b"")),
            _fake_proc(io.BytesIO(b"")),
            _fake_proc(io.BytesIO(b"")),
            _fake_proc(io.BytesIO(expected_frame)),
        ]
        spawned = []

        def fake_popen(cmd, **_kwargs):
            spawned.append(cmd)
            return procs[len(spawned) - 1]

        now = [100.0]

        def fake_monotonic():
            return now[0]

        def fake_read_exact(stream, size, *, deadline=None):
            if deadline is not None:
                # Simulate probe hanging past its per-tier deadline.
                now[0] = deadline + 0.05
                return b""
            return stream.read(size)

        with patch("camera_video_source.shutil.which", return_value="/usr/bin/ffmpeg"), \
                patch("camera_video_source.subprocess.Popen", side_effect=fake_popen), \
                patch("camera_video_source.time.monotonic", side_effect=fake_monotonic), \
                patch("camera_video_source._read_exact", side_effect=fake_read_exact):
            capture = _MacCameraCapture(0, CameraProfile(4, 2, 1000))
            try:
                ok, frame = capture.read()
                self.assertTrue(ok)
                self.assertEqual(frame, expected_frame)
            finally:
                capture.release()

        self.assertEqual(len(spawned), 4)
        # Timed-out probe tiers 1-3 must be force-killed immediately (no 1s terminate wait).
        for hung_proc in procs[:3]:
            self.assertTrue(hung_proc.killed)
            self.assertFalse(hung_proc.terminated)
            self.assertTrue(hung_proc.stdout.closed)
        # Active final tier shuts down cleanly on release().
        self.assertTrue(procs[3].terminated)

    def test_read_exact_handles_closed_stream_and_skips_select_on_windows_pipes(self):
        import io
        from camera_video_source import _read_exact

        closed_stream = io.BytesIO(b"1234")
        closed_stream.close()
        self.assertEqual(_read_exact(closed_stream, 4), b"")

        class _PipeStream:
            def __init__(self, payload):
                self._payload = payload

            def fileno(self):
                return 42

            def read(self, size=-1):
                data, self._payload = self._payload[:size], self._payload[size:]
                return data

        # Even when sys.platform is mocked to 'darwin' on a Windows host (os.name == 'nt'),
        # _read_exact must not call select.select() on a pipe fd.
        with patch("camera_video_source.os.name", "nt"), \
                patch("camera_video_source.sys", SimpleNamespace(platform="darwin")), \
                patch("camera_video_source.select.select",
                      side_effect=OSError("WinError 10038: not a socket")) as select_mock:
            self.assertEqual(
                _read_exact(_PipeStream(b"abcdef"), 6, deadline=time.monotonic() + 1.0),
                b"abcdef",
            )
        select_mock.assert_not_called()

    def test_macos_avfoundation_input_candidates_order_and_low_latency_flags(self):
        default_tiers = macos_avfoundation_input_candidates(1, profile=DEFAULT_CAMERA)
        self.assertEqual(len(default_tiers), 4)
        self.assertEqual(macos_avfoundation_input_args(1, profile=DEFAULT_CAMERA), default_tiers[0])
        for tier in default_tiers:
            self.assertEqual(
                tier[:8],
                ["-fflags", "nobuffer", "-flags", "low_delay", "-probesize", "32768", "-analyzeduration", "0"],
            )
            self.assertIn("avfoundation", tier)
            self.assertEqual(tier[-2:], ["-i", "1:none"])
        # Tier 1: nv12 + 1280x720 + 30fps
        self.assertIn("nv12", default_tiers[0])
        self.assertIn("1280x720", default_tiers[0])
        self.assertIn("30", default_tiers[0])
        # Tier 2: nv12 + 30fps without video_size
        self.assertIn("nv12", default_tiers[1])
        self.assertNotIn("-video_size", default_tiers[1])
        self.assertIn("30", default_tiers[1])
        # Tier 3: uyvy422 + 1280x720 + 30fps
        self.assertIn("uyvy422", default_tiers[2])
        self.assertIn("1280x720", default_tiers[2])
        self.assertIn("30", default_tiers[2])
        # Tier 4: default fallback without forcing pixel_format, video_size, or framerate
        self.assertNotIn("-pixel_format", default_tiers[3])
        self.assertNotIn("-video_size", default_tiers[3])
        self.assertNotIn("-framerate", default_tiers[3])

        # WeChat profile (320x240) must request standard 640x480 instead of unsupported 320x240.
        wechat_tiers = macos_avfoundation_input_candidates(0, profile=WECHAT_CAMERA)
        self.assertIn("640x480", wechat_tiers[0])
        self.assertNotIn("320x240", wechat_tiers[0])

    def test_macos_camera_capture_falls_back_when_preferred_tier_fails(self):
        import io
        from camera_video_source import _MacCameraCapture

        class _ChunkedStream:
            def __init__(self, chunks):
                self._chunks = list(chunks)
                self.closed = False

            def read(self, _size=-1):
                if not self._chunks:
                    return b""
                return self._chunks.pop(0)

            def close(self):
                self.closed = True

        def _fake_proc(stream):
            proc = SimpleNamespace(
                stdout=stream,
                poll=lambda: None,
                terminated=False,
                killed=False,
                waited=False,
            )
            proc.terminate = lambda: setattr(proc, "terminated", True)
            proc.kill = lambda: setattr(proc, "killed", True)
            proc.wait = lambda timeout=None: setattr(proc, "waited", True)
            return proc

        p1 = _fake_proc(io.BytesIO(b""))
        p2 = _fake_proc(io.BytesIO(b"\x01\x02"))  # short read -> fallback
        expected_frame = bytes(range(12))
        p3 = _fake_proc(_ChunkedStream([expected_frame[:5], expected_frame[5:]]))
        spawned_commands = []

        def fake_popen(cmd, **_kwargs):
            spawned_commands.append(cmd)
            return [p1, p2, p3][len(spawned_commands) - 1]

        with patch("camera_video_source.shutil.which", return_value="/usr/bin/ffmpeg"), \
                patch("camera_video_source.subprocess.Popen", side_effect=fake_popen):
            capture = _MacCameraCapture(0, CameraProfile(4, 2, 1000))
            try:
                ok, frame = capture.read()
                self.assertTrue(ok)
                self.assertEqual(frame, expected_frame)
            finally:
                capture.release()

        self.assertEqual(len(spawned_commands), 3)
        self.assertIn("nv12", spawned_commands[0])
        self.assertIn("-video_size", spawned_commands[0])
        self.assertIn("nv12", spawned_commands[1])
        self.assertNotIn("-video_size", spawned_commands[1])
        self.assertIn("uyvy422", spawned_commands[2])
        self.assertTrue(p1.terminated and p1.stdout.closed)
        self.assertTrue(p2.terminated and p2.stdout.closed)
        self.assertTrue(p3.terminated and p3.stdout.closed)

    def test_capture_macos_camera_jpeg_falls_back_across_tiers(self):
        commands = []

        def fake_run(cmd, **_kwargs):
            commands.append(cmd)
            if len(commands) == 1:
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"nv12 1280x720 failed")
            if len(commands) == 2:
                raise subprocess.TimeoutExpired(cmd, 1.0)
            return SimpleNamespace(returncode=0, stdout=b"\xff\xd8\xff\xe0jpeg\xff\xd9", stderr=b"")

        with patch("camera_video_source.shutil.which", return_value="/usr/bin/ffmpeg"), \
                patch("camera_video_source.subprocess.run", side_effect=fake_run):
            payload = capture_macos_camera_jpeg(0, timeout=5.0)

        self.assertEqual(payload, b"\xff\xd8\xff\xe0jpeg\xff\xd9")
        self.assertEqual(len(commands), 3)
        self.assertIn("nv12", commands[0])
        self.assertIn("uyvy422", commands[2])

    def test_macos_yuv420p_1280x720_encodes_direct_without_bgr24_roundtrip(self):
        import io

        width, height = DEFAULT_CAMERA.width, DEFAULT_CAMERA.height
        y_plane = np.full((height, width), 120, dtype=np.uint8)
        y_plane[200:520, 400:880] = 220
        u_plane = np.full((height // 2, width // 2), 128, dtype=np.uint8)
        v_plane = np.full((height // 2, width // 2), 128, dtype=np.uint8)
        raw_frame = y_plane.tobytes() + u_plane.tobytes() + v_plane.tobytes()
        self.assertEqual(len(raw_frame), width * height * 3 // 2)

        class _RepeatingYuvStream:
            def __init__(self, frame_bytes):
                self._frame = frame_bytes
                self.closed = False

            def read(self, size=-1):
                if self.closed:
                    return b""
                time.sleep(0.002)
                return self._frame[:size] if size > 0 else self._frame

            def close(self):
                self.closed = True

        stream = _RepeatingYuvStream(raw_frame)
        fake_proc = SimpleNamespace(
            stdout=stream,
            poll=lambda: None,
            terminate=lambda: stream.close(),
            kill=lambda: stream.close(),
            wait=lambda timeout=None: 0,
        )

        with patch("camera_video_source.sys", SimpleNamespace(platform="darwin")), \
                patch("camera_video_source.shutil.which", return_value="/usr/bin/ffmpeg"), \
                patch("camera_video_source.subprocess.Popen", return_value=fake_proc), \
                patch.object(av.VideoFrame, "from_ndarray", side_effect=AssertionError("should not use bgr24 from_ndarray")):
            source = CameraVideoSource(0, profile=DEFAULT_CAMERA)
            try:
                frame1, key1 = source.next_frame(force_key=True)
                frame2, key2 = source.next_frame(force_key=False)
                frame3, key3 = source.next_frame(force_key=True)
            finally:
                source.close()

        self.assertTrue(frame1.startswith((b"\x00\x00\x01", b"\x00\x00\x00\x01")))
        self.assertTrue(key1)
        self.assertFalse(key2)
        self.assertTrue(key3)
        decoder = av.CodecContext.create("h264", "r")
        decoded = decoder.decode(av.Packet(frame1)) + decoder.decode(None)
        self.assertGreaterEqual(len(decoded), 1)
        self.assertEqual((decoded[0].width, decoded[0].height), (1280, 720))
        self.assertEqual(decoder.profile, "Constrained Baseline")

    def test_camera_frame_seq_deduplication_and_force_key_immediate(self):
        allow_second = threading.Event()
        second_delivered = threading.Event()
        stop_capture = threading.Event()
        encoded_values = []

        class _GatedCapture(_FakeCapture):
            def __init__(self):
                super().__init__()
                self.count = 0

            def read(self):
                self.count += 1
                if self.count == 1:
                    return True, np.full((240, 320, 3), 10, dtype=np.uint8)
                if self.count == 2:
                    allow_second.wait(2.0)
                    if stop_capture.is_set() or not self.opened:
                        return False, None
                    second_delivered.set()
                    return True, np.full((240, 320, 3), 90, dtype=np.uint8)
                # Pause subsequent frames until test completes.
                stop_capture.wait(2.0)
                return False, None

        class _TrackingCodec(_FakeCodec):
            def encode(self, frame):
                encoded_values.append((int(frame.image[0, 0, 0]), frame.pict_type == "I"))
                return super().encode(frame)

        class _TrackingCodecContext(_FakeCodecContext):
            @classmethod
            def create(cls, name, mode):
                cls.created = _TrackingCodec()
                return cls.created

        class _CV2(_FakeCv2):
            def __init__(self):
                super().__init__()
                self.capture = _GatedCapture()

            def VideoCapture(self, index, backend=None):
                return self.capture

        fake_av = SimpleNamespace(
            CodecContext=_TrackingCodecContext,
            VideoFrame=_FakeVideoFrame,
            video=SimpleNamespace(frame=SimpleNamespace(PictureType=SimpleNamespace(I="I"))),
        )
        source = CameraVideoSource(0, profile=CameraProfile(320, 240, 200_000, 25), cv2_module=_CV2(), av_module=fake_av)
        try:
            # First frame is already ready.
            _, is_key = source.next_frame(force_key=True)
            self.assertTrue(is_key)
            self.assertEqual(encoded_values[-1], (10, True))

            # force_key=True returns immediately even when no new frame has arrived yet.
            t0 = time.monotonic()
            _, is_key2 = source.next_frame(force_key=True)
            self.assertTrue(is_key2)
            self.assertLess(time.monotonic() - t0, 0.03)
            self.assertEqual(encoded_values[-1], (10, True))

            # Non-key frame waits for new frame 2 instead of immediately re-encoding frame 1.
            result_holder = []
            reader = threading.Thread(target=lambda: result_holder.append(source.next_frame(force_key=False)))
            reader.start()
            time.sleep(0.01)
            self.assertEqual(result_holder, [])
            allow_second.set()
            reader.join(timeout=1.0)
            self.assertFalse(reader.is_alive())
            self.assertTrue(second_delivered.is_set())
            self.assertEqual(encoded_values[-1], (90, False))

            # When capture stalls beyond one frame interval, next_frame falls back cleanly without hanging.
            t1 = time.monotonic()
            _, is_key3 = source.next_frame(force_key=False)
            elapsed = time.monotonic() - t1
            self.assertFalse(is_key3)
            self.assertGreaterEqual(elapsed, 0.025)
            self.assertLess(elapsed, 0.3)
        finally:
            stop_capture.set()
            allow_second.set()
            source.close()

    def test_length_prefixed_nals_are_converted_to_annexb(self):
        encoded = b"\x00\x00\x00\x02\x67\x01\x00\x00\x00\x02\x65\x02"
        self.assertEqual(
            _as_annexb(encoded),
            b"\x00\x00\x00\x01\x67\x01\x00\x00\x00\x01\x65\x02",
        )
        with self.assertRaises(RuntimeError):
            _as_annexb(b"invalid")

    def _write_circle_h264(self, path: str, width: int, height: int, *,
                           sar: Fraction = Fraction(1), center_ratio=(0.25, 0.5),
                           radius: int = 70) -> None:
        x, y = np.meshgrid(np.arange(width), np.arange(height))
        cx, cy = width * center_ratio[0], height * center_ratio[1]
        mask = ((x - cx) * float(sar)) ** 2 + (y - cy) ** 2 <= radius ** 2
        image = np.repeat(np.where(mask, 255, 64).astype(np.uint8)[:, :, None], 3, axis=2)

        codec = av.CodecContext.create("libx264", "w")
        codec.width = width
        codec.height = height
        codec.sample_aspect_ratio = sar
        codec.pix_fmt = "yuv420p"
        codec.time_base = Fraction(1, CAMERA_FPS)
        codec.framerate = Fraction(CAMERA_FPS, 1)
        codec.max_b_frames = 0
        codec.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "x264-params": "repeat-headers=1:annexb=1",
        }
        codec.open()
        frame = av.VideoFrame.from_ndarray(image, format="bgr24").reformat(format="yuv420p")
        frame.pts = 0
        frame.time_base = codec.time_base
        with open(path, "wb") as target:
            for packet in list(codec.encode(frame)) + list(codec.encode(None)):
                target.write(_as_annexb(bytes(packet)))

    def test_transcoded_video_file_preserves_display_aspect_ratio(self):
        profile_16x9 = CameraProfile(320, 180, 200_000)
        cases = [
            # 16:9 -> 4:3 (1280x720 -> 320x240) letterbox, H.264 and MJPEG
            ("16x9_to_4x3_h264", (1280, 720), Fraction(1), (0.5, 0.5), 140,
             WECHAT_CAMERA, 0, "h264", (320, 240), (320, 180), (160, 120)),
            ("16x9_to_4x3_mjpeg", (1280, 720), Fraction(1), (0.5, 0.5), 140,
             WECHAT_CAMERA, 0, "mjpeg", (320, 240), (320, 180), (160, 120)),
            # 4:3 -> 16:9 (640x480 -> 320x180) pillarbox
            ("4x3_to_16x9_h264", (640, 480), Fraction(1), (0.5, 0.5), 100,
             profile_16x9, 0, "h264", (320, 180), (240, 180), (160, 90)),
            # Same ratio scaled (640x480 -> 320x240): no black bars
            ("same_ratio_scaled", (640, 480), Fraction(1), (0.25, 0.5), 70,
             WECHAT_CAMERA, 0, "h264", (320, 240), (320, 240), (80, 120)),
            # Same exact dimensions (320x240 -> 320x240): no scaling, no black bars
            ("same_dimensions", (320, 240), Fraction(1), (0.5, 0.5), 50,
             WECHAT_CAMERA, 0, "h264", (320, 240), (320, 240), (160, 120)),
            # Non-1:1 SAR (480x360 with SAR=4:3 -> display 16:9 -> 320x240 letterbox)
            ("anamorphic_sar_4_3", (480, 360), Fraction(4, 3), (0.25, 0.5), 70,
             WECHAT_CAMERA, 0, "h264", (320, 240), (320, 180), (80, 120)),
            # Rotated output (360x640, rotation=90 -> 240x320)
            ("rotated_90", (360, 640), Fraction(1), (0.25, 0.5), 70,
             WECHAT_CAMERA, 90, "h264", (240, 320), (240, 135), (120, 126)),
        ]
        with tempfile.TemporaryDirectory() as root:
            for (name, size, sar, center_ratio, radius,
                 profile, rotation, out_fmt, encoded_size, content_size, center) in cases:
                with self.subTest(case=name):
                    src_path = os.path.join(root, f"{name}.h264")
                    self._write_circle_h264(
                        src_path, size[0], size[1], sar=sar,
                        center_ratio=center_ratio, radius=radius)
                    source = open_video_source(
                        src_path, out_fmt, profile=profile,
                        rotation=rotation, input_format="h264")
                    try:
                        self._assert_circle(source, out_fmt, encoded_size, content_size, center)
                    finally:
                        source.close()

            # MJPEG 16:9 -> H.264 4:3 letterbox
            with self.subTest(case="mjpeg_16x9_to_4x3_h264"):
                mjpeg_path = os.path.join(root, "circle_16x9.mjpeg")
                w, h = 640, 360
                x, y = np.meshgrid(np.arange(w), np.arange(h))
                mask = (x - w / 2) ** 2 + (y - h / 2) ** 2 <= 70 ** 2
                rgb = np.repeat(np.where(mask, 255, 64).astype(np.uint8)[:, :, None], 3, axis=2)
                with open(mjpeg_path, "wb") as out:
                    Image.fromarray(rgb, mode="RGB").save(out, format="JPEG")
                source = open_video_source(
                    mjpeg_path, "h264", profile=WECHAT_CAMERA, rotation=0, input_format="mjpeg")
                try:
                    self._assert_circle(source, "h264", (320, 240), (320, 180), (160, 120))
                finally:
                    source.close()

    def test_transcoded_repo_16x9_asset_has_symmetric_letterbox_and_unit_sar(self):
        asset = Path(__file__).resolve().parent.parent / "assets" / "video.h264"
        self.assertTrue(asset.is_file())
        source = open_video_source(
            str(asset), "h264", profile=WECHAT_CAMERA, rotation=0, input_format="h264")
        decoder = av.CodecContext.create("h264", "r")
        decoded = []
        try:
            for index in range(5):
                payload, is_key = source.next_frame(force_key=(index == 0))
                if index == 0:
                    self.assertTrue(is_key)
                decoded.extend(decoder.decode(av.Packet(payload)))
            decoded.extend(decoder.decode(None))
        finally:
            source.close()
        self.assertGreaterEqual(len(decoded), 4)
        frame = decoded[3]
        self.assertEqual((frame.width, frame.height), (320, 240))
        self.assertEqual(decoder.sample_aspect_ratio, Fraction(1))
        pixels = frame.to_ndarray(format="gray")
        # 1280x720 -> 320x180 centered in 320x240 leaves 30px black bars top and bottom.
        self.assertLessEqual(int(pixels[:28, :].max()), 24)
        self.assertLessEqual(int(pixels[-28:, :].max()), 24)
        self.assertGreater(int(pixels[35:-35, :].max()), 150)


class CameraEnumerationAndFallbackTests(unittest.TestCase):
    def test_windows_dshow_mock_preserves_index_order_and_deduplicates_names(self):
        import media_devices

        raw = [
            ("Integrated Camera", r"\\?\usb#vid_04f2&pid_b6d0#0001"),
            ("USB Webcam", r"\\?\usb#vid_046d&pid_0825#0001"),
            ("USB Webcam", r"\\?\usb#vid_046d&pid_0825#0002"),
            ("OBS Virtual Camera", ""),
        ]
        with patch.object(media_devices, "_enumerate_windows_dshow_raw", return_value=raw):
            cameras = media_devices.list_cameras(platform="win32")

        self.assertEqual([c.index for c in cameras], [0, 1, 2, 3])
        self.assertEqual(
            [c.display_name for c in cameras],
            ["Integrated Camera", "USB Webcam", "USB Webcam #2", "OBS Virtual Camera"],
        )
        self.assertEqual(cameras[0].key, r"dshow::\\?\usb#vid_04f2&pid_b6d0#0001")
        self.assertEqual(cameras[1].key, r"dshow::\\?\usb#vid_046d&pid_0825#0001")
        self.assertEqual(cameras[2].key, r"dshow::\\?\usb#vid_046d&pid_0825#0002")
        self.assertEqual(cameras[3].key, "dshow-name::OBS Virtual Camera::0")
        self.assertEqual([c.is_default for c in cameras], [True, False, False, False])

    def test_macos_avfoundation_filters_capture_screen_and_stops_at_audio(self):
        import media_devices

        sample_stderr = (
            "[AVFoundation indev @ 0x13b604e80] AVFoundation video devices:\n"
            "[AVFoundation indev @ 0x13b604e80] [0] FaceTime HD Camera\n"
            "[AVFoundation indev @ 0x13b604e80] [1] Capture screen 0\n"
            "[AVFoundation indev @ 0x13b604e80] [2] Capture screen 1\n"
            "[AVFoundation indev @ 0x13b604e80] [3] Logitech Brio\n"
            "[AVFoundation indev @ 0x13b604e80] AVFoundation audio devices:\n"
            "[AVFoundation indev @ 0x13b604e80] [0] MacBook Pro Microphone\n"
        )
        proc = SimpleNamespace(returncode=1, stdout=b"", stderr=sample_stderr.encode("utf-8"))
        with patch.object(media_devices.shutil, "which", return_value="/opt/homebrew/bin/ffmpeg"), \
                patch.object(media_devices.subprocess, "run", return_value=proc):
            cameras = media_devices.list_cameras(platform="darwin")

        self.assertEqual([(c.index, c.display_name, c.key, c.is_default) for c in cameras], [
            (0, "FaceTime HD Camera", "avfoundation::FaceTime HD Camera::0", True),
            (3, "Logitech Brio", "avfoundation::Logitech Brio::0", False),
        ])

    def test_macos_single_camera_plus_capture_screen_counts_as_one(self):
        import media_devices

        sample_stderr = (
            "[AVFoundation indev @ 0x13b604e80] AVFoundation video devices:\n"
            "[AVFoundation indev @ 0x13b604e80] [0] FaceTime HD Camera\n"
            "[AVFoundation indev @ 0x13b604e80] [1] Capture screen 0\n"
            "[AVFoundation indev @ 0x13b604e80] AVFoundation audio devices:\n"
            "[AVFoundation indev @ 0x13b604e80] [0] MacBook Pro Microphone\n"
        )
        cameras = media_devices.parse_macos_avfoundation_cameras(sample_stderr)
        self.assertEqual(len(cameras), 1)
        self.assertEqual(cameras[0].display_name, "FaceTime HD Camera")

    def test_resolve_saved_device_handles_single_matched_and_unplugged_fallback(self):
        import media_devices

        cam0 = media_devices.MediaDevice("dshow::cam0", "Built-in", "Built-in", 0, "DirectShow", True)
        cam1 = media_devices.MediaDevice("dshow::cam1", "USB Cam", "USB Cam", 1, "DirectShow", False)

        # Single device always uses default even if an old key was saved.
        single = media_devices.resolve_saved_device("dshow::cam1", [cam0], kind_label="摄像头")
        self.assertTrue(single.used_default)
        self.assertEqual(single.device, cam0)

        # Multiple devices with matching saved key picks saved device.
        matched = media_devices.resolve_saved_device("dshow::cam1", [cam0, cam1], kind_label="摄像头")
        self.assertFalse(matched.used_default)
        self.assertEqual(matched.device, cam1)

        # Multiple devices with unplugged saved key falls back to default and logs warning.
        logs = []
        fallback = media_devices.resolve_saved_device(
            "dshow::unplugged", [cam0, cam1], kind_label="摄像头", log=logs.append,
        )
        self.assertTrue(fallback.used_default)
        self.assertEqual(fallback.fallback_reason, "not_found")
        self.assertEqual(fallback.device, cam0)
        self.assertTrue(any("回退" in line for line in logs))

    def test_image_recognition_uses_shared_camera_capture_helper(self):
        import image_recognition

        fake_cv2 = _FakeCv2()
        with patch("camera_video_source.open_opencv_camera_capture", return_value=fake_cv2.capture) as opener:
            img = image_recognition._grab_camera_image(2, cv2_module=fake_cv2)
        opener.assert_called_once_with(2, cv2_module=fake_cv2)
        self.assertEqual(img.size, (640, 480))
        self.assertFalse(fake_cv2.capture.opened)


if __name__ == "__main__":
    unittest.main()
