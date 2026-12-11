#!/usr/bin/env python3

from fractions import Fraction
from types import SimpleNamespace
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import call, patch

import av
import numpy as np
from PIL import Image

from camera_video_source import (
    CAMERA_FPS,
    CAMERA_HEIGHT,
    CAMERA_WIDTH,
    WECHAT_CAMERA,
    CameraVideoSource,
    _as_annexb,
    camera_index_from_uri,
    camera_source_uri,
    describe_video_source,
    is_camera_source,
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
            (360, 640, 1, 90, (240, 320), (240, 135), (120, 126)),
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

        with patch("camera_video_source.shutil.which", return_value="/opt/homebrew/bin/ffmpeg"), \
                patch("camera_video_source.subprocess.Popen") as popen:
            process = popen.return_value
            process.stdout = io.BytesIO(bytes(range(18)))
            process.poll.return_value = None
            with patch.object(sys, "platform", "darwin"):
                capture = _MacCameraCapture(2, CameraProfile(3, 2, 1000))
            try:
                _, frame = capture.read()
                self.assertEqual(frame.shape, (2, 3, 3))
                self.assertEqual(frame[1, 2].tolist(), [15, 16, 17])
                command = popen.call_args.args[0]
                self.assertIn("avfoundation", command)
                self.assertIn("2:none", command)
            finally:
                capture.release()
        process.terminate.assert_called_once()
        self.assertTrue(process.stdout.closed)

    def test_macos_interrupt_stops_subprocess_without_closing_the_reader_pipe(self):
        from camera_video_source import CameraProfile, _MacCameraCapture

        with patch("camera_video_source.shutil.which", return_value="ffmpeg"), \
                patch("camera_video_source.subprocess.Popen") as popen:
            capture = _MacCameraCapture(0, CameraProfile(3, 2, 1000))
            capture.interrupt()
        popen.return_value.kill.assert_called_once()
        popen.return_value.stdout.close.assert_not_called()

    def test_macos_camera_close_reaps_child_during_partial_frame_read(self):
        from camera_video_source import CameraProfile, _MacCameraCapture

        reading_second_frame = threading.Event()
        profile = CameraProfile(3, 2, 1000)
        child = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "import sys, time; sys.stdout.buffer.write(bytes(19)); time.sleep(60)"],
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
        self.assertIn("1280x720 15fps H.264", describe_video_source(uri))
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
            self.assertEqual(codec.thread_count, 1)
            self.assertIn("slices=1", codec.options["x264-params"].split(":"))
            self.assertIn("sliced-threads=0", codec.options["x264-params"].split(":"))
        finally:
            source.close()

    def test_length_prefixed_nals_are_converted_to_annexb(self):
        encoded = b"\x00\x00\x00\x02\x67\x01\x00\x00\x00\x02\x65\x02"
        self.assertEqual(
            _as_annexb(encoded),
            b"\x00\x00\x00\x01\x67\x01\x00\x00\x00\x01\x65\x02",
        )
        with self.assertRaises(RuntimeError):
            _as_annexb(b"invalid")


if __name__ == "__main__":
    unittest.main()
