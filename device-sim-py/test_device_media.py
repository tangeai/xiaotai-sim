import os
from pathlib import Path
import tempfile
import unittest
from dataclasses import replace
from fractions import Fraction
from unittest.mock import Mock, patch

import av
import numpy as np
from PIL import Image
import requests
import device_flow
from camera_video_source import probe_video_aspect_ratio
from device_rtc_runtime import (
    DeviceRtcRuntime,
    RuntimeConfig,
    _device_report_metadata,
    _stream_presentation_env,
)
from sim_version import DEVICE_SIM_VERSION


def _write_h264_fixture(path: str, width: int, height: int, *, sar: Fraction | None = None) -> None:
    codec = av.CodecContext.create("libx264", "w")
    codec.width = width
    codec.height = height
    if sar is not None:
        codec.sample_aspect_ratio = sar
    codec.pix_fmt = "yuv420p"
    codec.time_base = Fraction(1, 15)
    codec.framerate = Fraction(15, 1)
    codec.options = {"preset": "ultrafast", "tune": "zerolatency", "x264-params": "repeat-headers=1:annexb=1"}
    codec.open()
    frame = av.VideoFrame.from_ndarray(np.full((height, width, 3), 80, dtype=np.uint8), format="bgr24")
    frame.pts = 0
    frame.time_base = codec.time_base
    with open(path, "wb") as target:
        for packet in list(codec.encode(frame)) + list(codec.encode(None)):
            target.write(bytes(packet))


def _write_mp4_fixture(path: str, width: int, height: int, *, sar: Fraction | None = None) -> None:
    with av.open(path, "w") as container:
        stream = container.add_stream("libx264", rate=15)
        stream.codec_context.width = width
        stream.codec_context.height = height
        if sar is not None:
            stream.codec_context.sample_aspect_ratio = sar
        stream.codec_context.pix_fmt = "yuv420p"
        frame = av.VideoFrame.from_ndarray(np.full((height, width, 3), 80, dtype=np.uint8), format="bgr24")
        for packet in list(stream.encode(frame)) + list(stream.encode(None)):
            container.mux(packet)


def _runtime_with_video(video_file: str, video_format: str = "h264") -> DeviceRtcRuntime:
    runtime = object.__new__(DeviceRtcRuntime)
    runtime.config = RuntimeConfig(
        device_id="dev", device_key="key", client_id="sim", mqtt_token="token",
        tirtc_endpoint="", voip_server="", ai_server="", call_server="",
        up_audio_file="audio.g711a", down_media_dir="received",
        up_video_file=video_file, up_video_format=video_format,
    )
    return runtime


class DeviceMediaTests(unittest.TestCase):
    @patch.dict(os.environ, {
        "STREAM_ASPECT_RATIO": "", "STREAM_OBJECT_FIT": "",
        "STREAM_CAMERA_ROTATION": "", "STREAM_HOR_MIRROR": "", "STREAM_VERT_MIRROR": "",
    })
    def test_scene_profiles_follow_config_not_voip_defaults(self):
        runtime = object.__new__(DeviceRtcRuntime)
        config = RuntimeConfig(
            device_id="dev", device_key="key", client_id="sim", mqtt_token="token",
            tirtc_endpoint="", voip_server="", ai_server="", call_server="",
            up_audio_file="audio.pcm", down_media_dir="received",
            up_audio_format="pcm_s16le_16khz", down_audio_format="opus_16khz",
            up_video_file="camera.h265", up_video_format="h265", down_video_format="mjpeg")
        runtime.config = config
        profiles = runtime.profiles()
        for scene, expected in {
            "stream": (10, 11, 14, 15),
        }.items():
            self.assertEqual(tuple(profiles[scene][key] for key in (
                "up_audio_streamid", "up_video_streamid",
                "down_audio_streamid", "down_video_streamid")), expected)
        self.assertNotIn("ai", profiles)
        self.assertNotIn("up_audio_streamid", profiles["voip"])
        self.assertNotIn("up_video_streamid", profiles["voip"])
        self.assertNotIn("no_video", profiles["voip"])
        self.assertEqual(profiles["voip"]["up_video_mt"], "h264")
        self.assertEqual(profiles["voip"]["down_video_mt"], "mjpeg")
        self.assertEqual(profiles["stream"]["down_audio_mt"], ["alaw"])
        self.assertEqual(profiles["stream"]["audio_rate"], 16000)
        self.assertEqual(profiles["call"]["down_audio_mt"], ["opus"])
        self.assertEqual(profiles["call"]["up_video_mt"], ["h265"])
        self.assertEqual(profiles["call"]["down_video_mt"], ["mjpeg"])
        self.assertNotIn("camera_rotation", profiles["stream"])
        self.assertNotIn("aspect_ratio", profiles["stream"])
        self.assertNotIn("object_fit", profiles["stream"])
        runtime.config = replace(config, up_video_file="camera://0", up_video_format="h264", down_video_format="h264")
        with patch.dict(os.environ, {"VOIP_UPLINK_PIXEL_ROTATION": "0", "VOIP_ASPECT_RATIO": "1.77"}):
            profiles = runtime.profiles()
        self.assertEqual(profiles["voip"]["up_video_mt"], "h264")
        self.assertEqual(profiles["voip"]["down_video_mt"], "h264")
        self.assertEqual(profiles["voip"]["aspect_ratio"], 4 / 3)
        self.assertEqual(profiles["stream"]["up_video_mt"], ["h264"])
        self.assertAlmostEqual(profiles["stream"]["aspect_ratio"], 16 / 9)
        self.assertNotIn("object_fit", profiles["stream"])
        runtime.config = replace(runtime.config, voip_up_video_format="mjpeg")
        with patch.dict(os.environ, {
            "VOIP_UPLINK_PIXEL_ROTATION": "90", "VOIP_CAMERA_ROTATION": "180",
            "VOIP_SCREEN_WIDTH": "1280", "VOIP_SCREEN_HEIGHT": "720",
        }):
            profiles = runtime.profiles()
        self.assertEqual(profiles["voip"]["up_video_mt"], "mjpeg")
        self.assertEqual(profiles["voip"]["down_video_mt"], "h264")
        self.assertEqual(profiles["voip"]["aspect_ratio"], 3 / 4)
        self.assertEqual(profiles["voip"]["camera_rotation"], 180)
        self.assertEqual((profiles["voip"]["screen_width"], profiles["voip"]["screen_height"]), (1280, 720))
        self.assertEqual(profiles["call"]["up_video_mt"], ["h264"])
        runtime.config = replace(runtime.config, up_video_file="")
        profiles = runtime.profiles()
        self.assertEqual(profiles["call"]["down_video_mt"], [])
        self.assertTrue(profiles["call"]["no_video"])
        self.assertNotIn("no_video", profiles["voip"])
        self.assertEqual(profiles["voip"]["up_video_mt"], "none")
        self.assertEqual(profiles["voip"]["down_video_mt"], "none")
        self.assertNotIn("aspect_ratio", profiles["stream"])

    @patch.dict(os.environ, {
        "STREAM_ASPECT_RATIO": "", "STREAM_OBJECT_FIT": "",
        "STREAM_CAMERA_ROTATION": "", "STREAM_HOR_MIRROR": "", "STREAM_VERT_MIRROR": "",
    })
    def test_stream_aspect_ratio_camera_mode_and_env_overrides(self):
        runtime = _runtime_with_video("camera://0")
        stream = runtime.profiles()["stream"]
        self.assertAlmostEqual(stream["aspect_ratio"], 16 / 9)
        self.assertEqual(stream["audio_rate"], 8000)
        self.assertNotIn("object_fit", stream)

        with patch.dict(os.environ, {"STREAM_ASPECT_RATIO": "4:3", "STREAM_OBJECT_FIT": "contain"}):
            overridden = runtime.profiles()["stream"]
        self.assertEqual(overridden["aspect_ratio"], "4:3")
        self.assertEqual(overridden["object_fit"], "contain")

        with patch.dict(os.environ, {"STREAM_ASPECT_RATIO": "2.0", "STREAM_OBJECT_FIT": "cover"}):
            numeric = runtime.profiles()["stream"]
        self.assertEqual(numeric["aspect_ratio"], 2.0)
        self.assertEqual(numeric["object_fit"], "cover")

        with patch.dict(os.environ, {"STREAM_ASPECT_RATIO": "invalid"}):
            invalid_env = runtime.profiles()["stream"]
        self.assertAlmostEqual(invalid_env["aspect_ratio"], 16 / 9)

    @patch.dict(os.environ, {
        "STREAM_ASPECT_RATIO": "", "STREAM_OBJECT_FIT": "",
        "STREAM_CAMERA_ROTATION": "", "STREAM_HOR_MIRROR": "", "STREAM_VERT_MIRROR": "",
    })
    def test_stream_aspect_ratio_probes_video_files_and_updates_on_switch(self):
        assets_dir = Path(__file__).resolve().parent.parent / "assets"
        video_16x9 = assets_dir / "video.h264"
        video_1x1 = assets_dir / "video_192x192.h264"
        self.assertTrue(video_16x9.is_file())
        self.assertTrue(video_1x1.is_file())

        with tempfile.TemporaryDirectory() as root:
            h264_4x3 = os.path.join(root, "sample_4x3.h264")
            mp4_portrait = os.path.join(root, "portrait_9x16.mp4")
            h264_sar = os.path.join(root, "anamorphic.h264")
            mjpeg_4x3 = os.path.join(root, "sample.mjpeg")
            _write_h264_fixture(h264_4x3, 640, 480)
            _write_mp4_fixture(mp4_portrait, 360, 640)
            _write_h264_fixture(h264_sar, 480, 360, sar=Fraction(4, 3))
            with open(mjpeg_4x3, "wb") as out:
                Image.new("RGB", (320, 240), (30, 60, 90)).save(out, format="JPEG")

            cases = [
                (str(video_16x9), "h264", 16 / 9),
                (str(video_1x1), "h264", 1.0),
                (h264_4x3, "h264", 4 / 3),
                (mp4_portrait, "h264", 9 / 16),
                (h264_sar, "h264", 16 / 9),
                (mjpeg_4x3, "mjpeg", 4 / 3),
            ]
            # Simulate switching test video files across restarts.
            for path, fmt, expected in cases:
                with self.subTest(path=os.path.basename(path), fmt=fmt):
                    runtime = _runtime_with_video(path, fmt)
                    stream = runtime.profiles()["stream"]
                    self.assertAlmostEqual(stream["aspect_ratio"], expected)
                    self.assertNotIn("object_fit", stream)

            # Env override still takes precedence over probed file ratio.
            with patch.dict(os.environ, {"STREAM_ASPECT_RATIO": "1:1"}):
                stream = _runtime_with_video(h264_4x3, "h264").profiles()["stream"]
            self.assertEqual(stream["aspect_ratio"], "1:1")

            # Also verify switching video files on the same runtime instance updates profiles().
            runtime = _runtime_with_video(str(video_16x9), "h264")
            self.assertAlmostEqual(runtime.profiles()["stream"]["aspect_ratio"], 16 / 9)
            runtime.config = replace(runtime.config, up_video_file=h264_4x3)
            self.assertAlmostEqual(runtime.profiles()["stream"]["aspect_ratio"], 4 / 3)
            runtime.config = replace(runtime.config, up_video_file=mp4_portrait)
            self.assertAlmostEqual(runtime.profiles()["stream"]["aspect_ratio"], 9 / 16)

    @patch.dict(os.environ, {
        "STREAM_ASPECT_RATIO": "", "STREAM_OBJECT_FIT": "",
        "STREAM_CAMERA_ROTATION": "", "STREAM_HOR_MIRROR": "", "STREAM_VERT_MIRROR": "",
    })
    def test_stream_aspect_ratio_safely_falls_back_on_missing_or_corrupt_files(self):
        with tempfile.TemporaryDirectory() as root:
            missing = os.path.join(root, "does_not_exist.h264")
            empty = os.path.join(root, "empty.h264")
            corrupt = os.path.join(root, "corrupt.h264")
            open(empty, "wb").close()
            with open(corrupt, "wb") as out:
                out.write(b"not valid video bytes 0123456789")

            for path in ("", missing, empty, corrupt):
                with self.subTest(path=os.path.basename(path) or "<empty>"):
                    self.assertIsNone(probe_video_aspect_ratio(path, "h264"))
                    stream = _runtime_with_video(path, "h264").profiles()["stream"]
                    self.assertNotIn("aspect_ratio", stream)
                    self.assertNotIn("object_fit", stream)

    @patch.dict(os.environ, {
        "STREAM_ASPECT_RATIO": "4:3", "STREAM_OBJECT_FIT": "cover",
        "STREAM_CAMERA_ROTATION": "90",
        "STREAM_HOR_MIRROR": "true", "STREAM_VERT_MIRROR": "false",
    })
    def test_stream_presentation_env_fields(self):
        fields = _stream_presentation_env()
        self.assertEqual(fields["aspect_ratio"], "4:3")
        self.assertEqual(fields["object_fit"], "cover")
        self.assertEqual(fields["camera_rotation"], 90)
        self.assertTrue(fields["hor_mirror"])
        self.assertFalse(fields["vert_mirror"])

    @patch.dict(os.environ, {
        "STREAM_ASPECT_RATIO": "1.7777777778", "STREAM_OBJECT_FIT": "",
        "STREAM_CAMERA_ROTATION": "45", "STREAM_HOR_MIRROR": "", "STREAM_VERT_MIRROR": "maybe",
    })
    def test_stream_presentation_env_invalid_values_are_dropped(self):
        fields = _stream_presentation_env()
        self.assertEqual(fields["aspect_ratio"], 1.7777777778)
        self.assertNotIn("object_fit", fields)
        self.assertNotIn("camera_rotation", fields)
        self.assertNotIn("hor_mirror", fields)
        self.assertNotIn("vert_mirror", fields)

    @patch("device_flow.time.sleep")
    @patch("device_flow.http_trace.request")
    def test_retry_reuses_payload_and_numeric_code(self, request, sleep):
        request.side_effect = [requests.Timeout(), Mock(status_code=503),
                               Mock(status_code=200, json=lambda: {"code": 200, "msg": "anything"})]
        profile = {"stream": {"hor_mirror": False, "camera_rotation": 0}}
        hardware = {"chip_model": "x86_64", "board_model": "thingconnect-device-sim-py"}
        firmware_version = "1.0.0"
        self.assertTrue(device_flow.report_profiles(
            "https://device.example/", "test-token", profile,
            hardware=hardware, firmware_version=firmware_version))
        self.assertEqual(request.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])
        for call in request.call_args_list:
            self.assertEqual(call.args, ("POST", "https://device.example/v1/device/profile"))
            self.assertEqual(call.kwargs["json"], {
                "hardware": hardware,
                "firmware_version": firmware_version,
                "profiles": profile,
            })
            self.assertEqual(call.kwargs["timeout"], 10)

    def test_device_report_metadata_identifies_python_simulator(self):
        metadata = _device_report_metadata()
        self.assertTrue(metadata["hardware"]["chip_model"])
        self.assertEqual(
            metadata["hardware"]["board_model"],
            "thingconnect-device-sim-py",
        )
        self.assertEqual(metadata["firmware_version"], DEVICE_SIM_VERSION)

    @patch("device_flow.time.sleep")
    @patch("device_flow.http_trace.request")
    def test_permanent_failure_and_retry_limit(self, request, sleep):
        request.return_value = Mock(status_code=410, json=lambda: {"code": 6006})
        self.assertFalse(device_flow.report_profiles("https://device.example", "token", {"call": {}}))
        request.assert_called_once()
        sleep.assert_not_called()
        request.reset_mock()
        request.side_effect = requests.Timeout()
        self.assertFalse(device_flow.report_profiles("https://device.example", "token", {"call": {}}))
        self.assertEqual(request.call_count, 3)


if __name__ == "__main__":
    unittest.main()
