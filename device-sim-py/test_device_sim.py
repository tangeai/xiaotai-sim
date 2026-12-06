#!/usr/bin/env python3

import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import device_credentials
import device_flow
import device_sim_main
from endpoint_settings import handle_endpoint_command


class FakeResponse:
    status_code = 502
    text = "<html>bad gateway</html>"

    def json(self):
        raise ValueError("not json")


class JsonResponse:
    status_code = 200
    text = ""

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class DeviceSimulatorTests(unittest.TestCase):
    def test_wechat_uplink_defaults_to_h264_and_accepts_mjpeg_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            for codec, flags in (("h264", []), ("mjpeg", ["--voip-up-video-format", "mjpeg"])):
                with self.subTest(codec=codec), \
                        mock.patch.object(device_sim_main.sys, "argv", [
                            "device_sim_main.py", "--file-media", "--up-video-format", "h265",
                            "--down-media-dir", directory, *flags,
                        ]), \
                        mock.patch.object(device_sim_main, "emit") as event, \
                        mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                        self.assertRaisesRegex(RuntimeError, "discovery"):
                    device_sim_main.main()
                media = next(call.kwargs["media"] for call in event.call_args_list if "media" in call.kwargs)
                self.assertEqual(media["voip_up_video_format"], codec)

    def test_startup_discovery_uses_saved_endpoint_until_reset(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("endpoint_settings.user_data_dir", return_value=Path(directory)), \
                mock.patch.object(device_sim_main.sys, "argv", [
                    "device_sim_main.py", "--file-media", "--down-media-dir", directory,
                    "--endpoint", "https://default.example",
                ]), \
                mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")) as fetch:
            handle_endpoint_command("ep-set https://custom.example/pre", mock.Mock(), mock.Mock())
            with self.assertRaisesRegex(RuntimeError, "discovery"):
                device_sim_main.main()
            fetch.assert_called_once_with(base_url="https://custom.example/pre")
            fetch.reset_mock()
            handle_endpoint_command("ep-reset", mock.Mock(), mock.Mock())
            with self.assertRaisesRegex(RuntimeError, "discovery"):
                device_sim_main.main()
            fetch.assert_called_once_with(base_url="https://default.example")

    def test_ai_rejects_opus_8k_from_cli_environment_and_shared_defaults(self):
        cases = [
            (["--ai-up-audio-format", "opus_8khz"], {}),
            (["--ai-down-audio-format", "opus_8k"], {}),
            ([], {"AI_UP_AUDIO_FORMAT": "opus_8k"}),
            ([], {"AI_DOWN_AUDIO_FORMAT": "opus_8khz"}),
            (["--up-audio-format", "opus_8khz"], {}),
        ]
        for args, env in cases:
            with self.subTest(args=args, env=env), \
                    mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py"] + args), \
                    mock.patch.object(device_sim_main, "fetch_services") as discovery, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                device_sim_main.main()
            self.assertEqual(raised.exception.code, 2)
            discovery.assert_not_called()

    def test_ai_file_format_override_requires_matching_file(self):
        with mock.patch.object(device_sim_main.sys, "argv", [
                "device_sim_main.py", "--file-media", "--ai-up-audio-format", "pcm_16k"]), \
                redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            device_sim_main.main()
        self.assertIn("--ai-up-audio-file", error.getvalue())

    def test_ai_pcm_downlink_is_allowed_without_changing_voip(self):
        # Stop at discovery; no network, SDK, or credentials are needed.
        with tempfile.TemporaryDirectory() as root:
            audio = os.path.join(root, "audio.g711a")
            with open(audio, "wb") as target:
                target.write(bytes(160))
            with mock.patch.object(device_sim_main.sys, "argv", [
                    "device_sim_main.py", "--file-media", "--ai-down-audio-format", "pcm_8k",
                    "--up-audio-file", audio, "--up-video-file", "",
                    "--down-media-dir", root]), \
                    mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery reached")):
                with self.assertRaisesRegex(RuntimeError, "discovery reached"):
                    device_sim_main.main()

    def test_audio_list_exits_without_discovery(self):
        with mock.patch("audio_device.print_audio_devices") as listing, \
                mock.patch.object(device_sim_main, "fetch_services") as discovery, \
                mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py", "--list-audio-devices"]):
            device_sim_main.main()
        listing.assert_called_once_with()
        discovery.assert_not_called()

    def test_audio_selection_requires_hardware_mode(self):
        with mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py", "--file-media", "--mic-device", "1"]), \
                redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as raised:
            device_sim_main.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--file-media", error.getvalue())

    def test_without_mic_does_not_probe_audio_dependencies(self):
        stderr = io.StringIO()
        with mock.patch.object(
                device_sim_main, "_find_missing_deps") as find_missing, \
                mock.patch.object(
                    device_sim_main.sys,
                    "argv",
                    ["device_sim_main.py", "--device-id", "unpaired"],
                ), \
                redirect_stderr(stderr), \
                self.assertRaises(SystemExit):
            device_sim_main.main()

        find_missing.assert_not_called()
        self.assertNotIn("requirements-audio.txt", stderr.getvalue())

    def test_with_mic_missing_dependency_points_to_audio_requirements(self):
        stderr = io.StringIO()
        with mock.patch.object(device_sim_main.sys, "platform", "win32"), \
                mock.patch.object(
                    device_sim_main,
                    "_find_missing_deps",
                    return_value=[("sounddevice", "sounddevice")],
                ), \
                mock.patch.object(
                    device_sim_main.sys,
                    "argv",
                    ["device_sim_main.py", "--with-mic"],
                ), \
                redirect_stderr(stderr), \
                self.assertRaises(SystemExit) as raised:
            device_sim_main.main()

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("requirements-audio.txt", stderr.getvalue())
        self.assertIn("sounddevice", stderr.getvalue())

    def test_with_camera_missing_dependency_points_to_camera_requirements(self):
        stderr = io.StringIO()
        with mock.patch.object(device_sim_main.sys, "platform", "win32"), \
                mock.patch.object(
                    device_sim_main,
                    "_find_missing_deps",
                    return_value=[("cv2", "opencv-python"), ("av", "av")],
                ), \
                mock.patch.object(
                    device_sim_main.sys,
                    "argv",
                    ["device_sim_main.py", "--with-camera"],
                ), \
                redirect_stderr(stderr), \
                self.assertRaises(SystemExit) as raised:
            device_sim_main.main()

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("requirements-camera.txt", stderr.getvalue())
        self.assertIn("opencv-python", stderr.getvalue())

    def test_default_desktop_validates_microphone_and_camera_on_both_platforms(self):
        for platform in ("darwin", "win32"):
            with self.subTest(platform=platform), \
                    mock.patch("ai_audio_codec.validate_live_codecs") as codecs, \
                    mock.patch("audio_device.configure_audio_devices") as audio, \
                    mock.patch.object(device_sim_main.sys, "platform", platform), \
                    mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py"]), \
                    mock.patch.object(device_sim_main, "_find_missing_deps", return_value=[]), \
                    mock.patch.dict("sys.modules", {"rtc_ai_hw": mock.Mock()}), \
                    mock.patch.object(device_sim_main, "validate_camera_source") as camera, \
                    mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                    self.assertRaisesRegex(RuntimeError, "discovery"):
                device_sim_main.main()
            codecs.assert_called_once()
            audio.assert_called_once_with(None, None)
            camera.assert_called_once_with(0)

    def test_linux_default_uses_bundled_media_without_probing_peripherals(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(device_sim_main.sys, "platform", "linux"), \
                mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py"]), \
                mock.patch.object(device_sim_main, "_find_missing_deps") as dependencies, \
                mock.patch.object(device_sim_main, "validate_camera_source") as camera, \
                mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                self.assertRaisesRegex(RuntimeError, "discovery"):
            device_sim_main.main()
        dependencies.assert_not_called()
        camera.assert_not_called()

    def test_desktop_continues_after_default_camera_times_out(self):
        for platform in ("darwin", "win32"):
            with self.subTest(platform=platform):
                self._assert_desktop_continues_after_default_camera_times_out(platform)

    def _assert_desktop_continues_after_default_camera_times_out(self, platform):
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {device_sim_main.WORKER_ENV: "1"}, clear=True), \
                mock.patch.object(device_sim_main.sys, "platform", platform), \
                mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py"]), \
                mock.patch.object(device_sim_main, "_find_missing_deps", return_value=[]), \
                mock.patch.dict("sys.modules", {"rtc_ai_hw": mock.Mock()}), \
                mock.patch("ai_audio_codec.validate_live_codecs"), \
                mock.patch("audio_device.configure_audio_devices"), \
                mock.patch("audio_device.select_speaker"), \
                mock.patch.object(device_sim_main, "validate_camera_source",
                                  side_effect=RuntimeError("等待摄像头 0 首帧超时")), \
                mock.patch.object(device_sim_main, "emit") as emit, \
                mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                redirect_stderr(stderr), self.assertRaisesRegex(RuntimeError, "discovery"):
            device_sim_main.main()
        media = next(call.kwargs["media"] for call in emit.call_args_list if "media" in call.kwargs)
        self.assertTrue(media["speaker"])
        self.assertIsNone(media["audio"])
        self.assertTrue(media["video"].endswith("video.h264"))
        self.assertIn("使用视频素材，麦克风保持启用", stderr.getvalue())

    def test_unsupported_python_is_rejected_before_opening_window(self):
        import runpy

        desktop = mock.Mock()
        with mock.patch.object(device_sim_main.sys, "version_info", (3, 9, 6)), \
                mock.patch.object(device_sim_main.sys, "argv", [device_sim_main.__file__]), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.dict("sys.modules", {"desktop_ui": desktop}), \
                self.assertRaisesRegex(SystemExit, "请使用 Python 3.10"):
            runpy.run_path(device_sim_main.__file__, run_name="__main__")
        desktop.launch.assert_not_called()

    def test_supported_python_versions_are_3_10_through_3_14(self):
        for minor in range(10, 15):
            with self.subTest(minor=minor):
                self.assertTrue(device_sim_main._is_supported_python((3, minor, 0)))

        self.assertFalse(device_sim_main._is_supported_python((3, 9, 99)))
        self.assertFalse(device_sim_main._is_supported_python((3, 15, 0)))
        self.assertFalse(device_sim_main._is_supported_python((4, 0, 0)))

    def test_default_audio_is_bundled_alaw_file(self):
        self.assertEqual(device_sim_main.DEFAULT_AUDIO_FILENAME, "audio.g711a")

    def test_bind_guide_uses_fixed_experience_platform(self):
        output = io.StringIO()
        with redirect_stdout(output):
            device_sim_main._print_bind_guide()

        self.assertIn("https://xiaotai.chat", output.getvalue())
        self.assertNotIn("srv-open.tangeopen.com", output.getvalue())

    def test_bind_guide_accepts_explicit_homepage(self):
        output = io.StringIO()
        with redirect_stdout(output):
            device_sim_main._print_bind_guide("http://dev-demo-open.tangeai.cn:8080")
        self.assertIn("http://dev-demo-open.tangeai.cn:8080", output.getvalue())
        self.assertNotIn("https://xiaotai.chat", output.getvalue())

    def test_temp_mqtt_rejection_does_not_claim_token_expiration(self):
        client = mock.Mock()
        client.loop_start.side_effect = lambda: client.on_connect(client, None, {}, 135)
        output = io.StringIO()
        with mock.patch.object(device_flow, "_new_mqtt_client", return_value=client), \
                redirect_stdout(output), redirect_stderr(output), self.assertRaises(SystemExit):
            device_flow.connect_temp_mqtt("localhost", 1883, "tmp_test", "secret-test-token", 1, False)
        self.assertIn("rc=135", output.getvalue())
        self.assertIn("JWT 验签密钥", output.getvalue())
        self.assertNotIn("temp_token 已过期？", output.getvalue())
        self.assertNotIn("secret-test-token", output.getvalue())
        client.publish.assert_not_called()
        client.disconnect.assert_called_once()

    def test_device_id_and_key_must_be_paired(self):
        self.assertTrue(device_credentials.credentials_are_paired("dev1", "key1"))
        self.assertTrue(device_credentials.credentials_are_paired("", ""))
        self.assertFalse(device_credentials.credentials_are_paired("dev1", ""))
        self.assertFalse(device_credentials.credentials_are_paired("", "key1"))

    def test_credentials_are_atomic_and_owner_only(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "nested", "creds.json")
            self.assertTrue(device_credentials.save_creds("dev1", "key1", path))
            if os.name == 'posix':
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(device_credentials.load_saved_creds(path), ("dev1", "key1"))
            with open(path) as f:
                self.assertEqual(json.load(f), {"device_id": "dev1", "device_key": "key1"})
            self.assertEqual([n for n in os.listdir(os.path.dirname(path))
                              if n.startswith(".device-creds-")], [])

    def test_credentials_save_without_fchmod_on_windows(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "creds.json")
            with mock.patch.object(device_credentials.os, "fchmod", None, create=True):
                self.assertTrue(device_credentials.save_creds("dev1", "key1", path))
            self.assertEqual(device_credentials.load_saved_creds(path), ("dev1", "key1"))

    def test_non_json_report_exits_cleanly(self):
        with mock.patch.object(device_flow.requests, "post", return_value=FakeResponse()):
            with self.assertRaises(SystemExit) as raised:
                device_flow.report_device("http://device", "AA:BB:CC:DD:EE:FF")
        self.assertEqual(raised.exception.code, 1)

    def test_paho_v2_reason_code_uses_value(self):
        reason = type("Reason", (), {"value": 0x98})()
        self.assertEqual(device_flow._mqtt_reason_value(reason), 0x98)
        self.assertEqual(device_flow._mqtt_reason_value(7), 7)

    def test_service_discovery_requires_all_business_and_tirtc_addresses(self):
        body = {
            "device-srv": "https://device.example",
            "voip-srv": "https://voip.example",
            "ai-srv": "https://ai.example",
            "call-srv": "https://call.example",
            "mqtt-srv": "mqtts://mqtt.example:8883",
            "tirtc-srv": "http://rtc.example",
        }
        with mock.patch.object(
                device_flow.requests, "get",
                return_value=JsonResponse(body)):
            services = device_flow.fetch_services("https://open.example")
        self.assertEqual(services["call_server"], "https://call.example")
        self.assertEqual(services["recognition_server"], "")
        body["recognition-srv"] = "https://recognition.example"
        with mock.patch.object(device_flow.requests, "get", return_value=JsonResponse(body)):
            discovered = device_flow.fetch_services("https://open.example")
        self.assertEqual(discovered["recognition_server"], "https://recognition.example")
        self.assertEqual(services["tirtc_endpoint"], "http://rtc.example")

        body.pop("call-srv")
        with mock.patch.object(
                device_flow.requests, "get",
                return_value=JsonResponse(body)):
            with self.assertRaises(SystemExit):
                device_flow.fetch_services("https://open.example")


if __name__ == "__main__":
    unittest.main()
