import os
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

import requests
import device_flow
from device_rtc_runtime import (
    DeviceRtcRuntime,
    RuntimeConfig,
    _device_report_metadata,
    _stream_presentation_env,
)
from sim_version import DEVICE_SIM_VERSION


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
        self.assertEqual(profiles["call"]["down_audio_mt"], ["opus"])
        self.assertEqual(profiles["call"]["up_video_mt"], ["h265"])
        self.assertEqual(profiles["call"]["down_video_mt"], ["mjpeg"])
        self.assertNotIn("camera_rotation", profiles["stream"])
        runtime.config = replace(config, up_video_file="camera://0", up_video_format="h264", down_video_format="h264")
        with patch.dict(os.environ, {"VOIP_UPLINK_PIXEL_ROTATION": "0", "VOIP_ASPECT_RATIO": "1.77"}):
            profiles = runtime.profiles()
        self.assertEqual(profiles["voip"]["up_video_mt"], "h264")
        self.assertEqual(profiles["voip"]["down_video_mt"], "h264")
        self.assertEqual(profiles["voip"]["aspect_ratio"], 4 / 3)
        self.assertEqual(profiles["stream"]["up_video_mt"], ["h264"])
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
