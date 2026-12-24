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

    def test_probe_devices_json_and_list_cameras_exit_without_discovery(self):
        payload = {
            "cameras": [{"key": "dshow::cam0", "name": "XiaoMi WebCam", "display_name": "XiaoMi WebCam", "index": 0, "hostapi": "DirectShow", "is_default": True}],
            "mics": [{"key": "wasapi::麦克风阵列 (2- 适用于数字麦克风的英特尔® 智音技术)::0", "name": "麦克风阵列 (2- 适用于数字麦克风的英特尔® 智音技术)", "display_name": "麦克风阵列 (2- 适用于数字麦克风的英特尔® 智音技术)", "index": 9, "hostapi": "Windows WASAPI", "is_default": True}],
            "speakers": [{"key": "wasapi::扬声器 (2- Realtek™ Audio)::0", "name": "扬声器 (2- Realtek™ Audio)", "display_name": "扬声器 (2- Realtek™ Audio)", "index": 8, "hostapi": "Windows WASAPI", "is_default": True}],
            "defaults": {"camera": {"key": "dshow::cam0", "name": "XiaoMi WebCam", "display_name": "XiaoMi WebCam", "index": 0, "hostapi": "DirectShow", "is_default": True}, "mic": None, "speaker": None},
        }
        out = io.StringIO()
        with mock.patch("media_devices.probe_devices_payload", return_value=payload), \
                mock.patch.object(device_sim_main, "fetch_services") as discovery, \
                mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py", "--probe-devices-json"]), \
                redirect_stdout(out):
            device_sim_main.main()
        raw_output = out.getvalue()
        # Pure ASCII JSON prevents Windows cp936/GBK pipe garbling or UnicodeEncodeError.
        self.assertTrue(raw_output.isascii())
        self.assertEqual(json.loads(raw_output), payload)
        discovery.assert_not_called()

        with mock.patch("media_devices.print_cameras") as cam_list, \
                mock.patch.object(device_sim_main, "fetch_services") as discovery, \
                mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py", "--list-cameras"]):
            device_sim_main.main()
        cam_list.assert_called_once_with()
        discovery.assert_not_called()

    def test_cli_explicit_indices_override_saved_peripheral_keys(self):
        import media_devices

        cams = [
            media_devices.MediaDevice("dshow::c0", "Built-in Cam", "Built-in Cam", 0, "DirectShow", True),
            media_devices.MediaDevice("dshow::c1", "USB Cam", "USB Cam", 1, "DirectShow", False),
        ]
        mics = [
            media_devices.MediaDevice("wasapi::Mic A::0", "Mic A", "Mic A", 2, "Windows WASAPI", True),
            media_devices.MediaDevice("wasapi::Mic B::0", "Mic B", "Mic B", 3, "Windows WASAPI", False),
        ]
        spks = [
            media_devices.MediaDevice("wasapi::Spk A::0", "Spk A", "Spk A", 4, "Windows WASAPI", True),
            media_devices.MediaDevice("wasapi::Spk B::0", "Spk B", "Spk B", 5, "Windows WASAPI", False),
        ]

        # 1) Saved keys select non-default devices and emit friendly names + stable speaker key.
        with mock.patch.dict(os.environ, {device_sim_main.WORKER_ENV: "1"}, clear=True), \
                mock.patch.object(device_sim_main.sys, "platform", "win32"), \
                mock.patch.object(device_sim_main.sys, "argv", [
                    "device_sim_main.py",
                    "--camera-key", "dshow::c1",
                    "--mic-key", "wasapi::Mic B::0",
                    "--speaker-key", "wasapi::Spk B::0",
                ]), \
                mock.patch.object(device_sim_main, "_find_missing_deps", return_value=[]), \
                mock.patch.dict("sys.modules", {"rtc_ai_hw": mock.Mock()}), \
                mock.patch("ai_audio_codec.validate_live_codecs"), \
                mock.patch("media_devices.list_cameras", return_value=cams), \
                mock.patch("media_devices.list_audio_devices", return_value=media_devices.AudioDevices(mics, spks)), \
                mock.patch("audio_device.configure_audio_devices") as audio_cfg, \
                mock.patch.object(device_sim_main, "validate_camera_source") as cam_val, \
                mock.patch.object(device_sim_main, "emit") as emit, \
                mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                self.assertRaisesRegex(RuntimeError, "discovery"):
            device_sim_main.main()
        audio_cfg.assert_called_once_with(3, 5)
        cam_val.assert_called_once_with(1)
        media = next(c.kwargs["media"] for c in emit.call_args_list if "media" in c.kwargs)
        self.assertEqual(media["mic_name"], "Mic B")
        self.assertEqual(media["speaker_name"], "Spk B")
        self.assertEqual(media["camera_name"], "USB Cam")
        ring = next(c.kwargs["ringtone_speaker"] for c in emit.call_args_list if "ringtone_speaker" in c.kwargs)
        self.assertEqual(ring, "wasapi::Spk B::0")

        # 2) Explicit CLI indices take strict precedence over saved keys.
        with mock.patch.dict(os.environ, {device_sim_main.WORKER_ENV: "1"}, clear=True), \
                mock.patch.object(device_sim_main.sys, "platform", "win32"), \
                mock.patch.object(device_sim_main.sys, "argv", [
                    "device_sim_main.py",
                    "--camera-index", "0", "--camera-key", "dshow::c1",
                    "--mic-device", "2", "--mic-key", "wasapi::Mic B::0",
                    "--speaker-device", "4", "--speaker-key", "wasapi::Spk B::0",
                ]), \
                mock.patch.object(device_sim_main, "_find_missing_deps", return_value=[]), \
                mock.patch.dict("sys.modules", {"rtc_ai_hw": mock.Mock()}), \
                mock.patch("ai_audio_codec.validate_live_codecs"), \
                mock.patch("media_devices.list_cameras", return_value=cams), \
                mock.patch("media_devices.list_audio_devices", return_value=media_devices.AudioDevices(mics, spks)), \
                mock.patch("audio_device.configure_audio_devices") as audio_cfg, \
                mock.patch.object(device_sim_main, "validate_camera_source") as cam_val, \
                mock.patch.object(device_sim_main, "emit") as emit, \
                mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                self.assertRaisesRegex(RuntimeError, "discovery"):
            device_sim_main.main()
        audio_cfg.assert_called_once_with(2, 4)
        cam_val.assert_called_once_with(0)
        media = next(c.kwargs["media"] for c in emit.call_args_list if "media" in c.kwargs)
        self.assertEqual(media["mic_name"], "Mic A")
        self.assertEqual(media["camera_name"], "Built-in Cam")

        # 3) Unplugged saved keys safely fall back to system default (None / default camera 0).
        out = io.StringIO()
        with mock.patch.dict(os.environ, {device_sim_main.WORKER_ENV: "1"}, clear=True), \
                mock.patch.object(device_sim_main.sys, "platform", "win32"), \
                mock.patch.object(device_sim_main.sys, "argv", [
                    "device_sim_main.py",
                    "--camera-key", "dshow::missing",
                    "--mic-key", "wasapi::Missing Mic::0",
                    "--speaker-key", "wasapi::Missing Spk::0",
                ]), \
                mock.patch.object(device_sim_main, "_find_missing_deps", return_value=[]), \
                mock.patch.dict("sys.modules", {"rtc_ai_hw": mock.Mock()}), \
                mock.patch("ai_audio_codec.validate_live_codecs"), \
                mock.patch("media_devices.list_cameras", return_value=cams), \
                mock.patch("media_devices.list_audio_devices", return_value=media_devices.AudioDevices(mics, spks)), \
                mock.patch("audio_device.configure_audio_devices") as audio_cfg, \
                mock.patch.object(device_sim_main, "validate_camera_source") as cam_val, \
                mock.patch.object(device_sim_main, "emit") as emit, \
                mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                redirect_stdout(out), \
                self.assertRaisesRegex(RuntimeError, "discovery"):
            device_sim_main.main()
        audio_cfg.assert_called_once_with(None, None)
        cam_val.assert_called_once_with(0)
        ring = next(c.kwargs["ringtone_speaker"] for c in emit.call_args_list if "ringtone_speaker" in c.kwargs)
        self.assertIsNone(ring)
        self.assertIn("回退", out.getvalue())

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

    def test_default_log_level_is_info_and_hardware_ai_uplink_prefers_opus_16khz(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(device_sim_main.sys, "platform", "win32"), \
                mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py", "--with-mic"]), \
                mock.patch.object(device_sim_main, "_find_missing_deps", return_value=[]), \
                mock.patch.dict("sys.modules", {"rtc_ai_hw": mock.Mock()}), \
                mock.patch("ai_audio_codec.is_opus_encode_available", return_value=True), \
                mock.patch("ai_audio_codec.validate_live_codecs") as validate_codecs, \
                mock.patch("audio_device.configure_audio_devices"), \
                mock.patch.object(device_sim_main, "set_log_level") as set_level, \
                mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                self.assertRaisesRegex(RuntimeError, "discovery"):
            device_sim_main.main()
        validate_codecs.assert_called_once_with("opus_16khz", "opus_16khz")
        set_level.assert_called_once_with("info")

        # Explicit --ai-up-audio-format and --log-level debug remain honored.
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(device_sim_main.sys, "platform", "win32"), \
                mock.patch.object(device_sim_main.sys, "argv", [
                    "device_sim_main.py", "--with-mic",
                    "--ai-up-audio-format", "alaw_8khz", "--log-level", "debug",
                ]), \
                mock.patch.object(device_sim_main, "_find_missing_deps", return_value=[]), \
                mock.patch.dict("sys.modules", {"rtc_ai_hw": mock.Mock()}), \
                mock.patch("ai_audio_codec.is_opus_encode_available", return_value=True), \
                mock.patch("ai_audio_codec.validate_live_codecs") as validate_codecs, \
                mock.patch("audio_device.configure_audio_devices"), \
                mock.patch.object(device_sim_main, "set_log_level") as set_level, \
                mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                self.assertRaisesRegex(RuntimeError, "discovery"):
            device_sim_main.main()
        validate_codecs.assert_called_once_with("alaw_8khz", "opus_16khz")
        set_level.assert_called_once_with("debug")

    def test_stream_video_size_cli_and_env_override(self):
        from camera_video_source import CameraProfile
        import media_devices

        cams = [media_devices.MediaDevice("dshow::c0", "Cam0", "Cam0", 0, "DirectShow", True)]

        # CLI --stream-video-size 640x360 passes scaled profile to validate_camera_source.
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(device_sim_main.sys, "platform", "win32"), \
                mock.patch.object(device_sim_main.sys, "argv", [
                    "device_sim_main.py", "--with-camera", "--stream-video-size", "640x360",
                ]), \
                mock.patch.object(device_sim_main, "_find_missing_deps", return_value=[]), \
                mock.patch("media_devices.list_cameras", return_value=cams), \
                mock.patch.object(device_sim_main, "validate_camera_source") as cam_val, \
                mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                self.assertRaisesRegex(RuntimeError, "discovery"):
            device_sim_main.main()
        cam_val.assert_called_once_with(0, profile=CameraProfile(640, 360, 500_000, 30))

        # Env STREAM_VIDEO_SIZE=848x480 works without CLI flag.
        with mock.patch.dict(os.environ, {"STREAM_VIDEO_SIZE": "848x480"}, clear=True), \
                mock.patch.object(device_sim_main.sys, "platform", "win32"), \
                mock.patch.object(device_sim_main.sys, "argv", [
                    "device_sim_main.py", "--with-camera",
                ]), \
                mock.patch.object(device_sim_main, "_find_missing_deps", return_value=[]), \
                mock.patch("media_devices.list_cameras", return_value=cams), \
                mock.patch.object(device_sim_main, "validate_camera_source") as cam_val, \
                mock.patch.object(device_sim_main, "fetch_services", side_effect=RuntimeError("discovery")), \
                self.assertRaisesRegex(RuntimeError, "discovery"):
            device_sim_main.main()
        cam_val.assert_called_once_with(0, profile=CameraProfile(848, 480, 800_000, 30))

        # Invalid size exits with argparse error before discovery.
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(device_sim_main.sys, "argv", [
                    "device_sim_main.py", "--file-media", "--stream-video-size", "641x360",
                ]), \
                mock.patch.object(device_sim_main, "fetch_services") as discovery, \
                redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as raised:
            device_sim_main.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("偶数", err.getvalue())
        discovery.assert_not_called()

    def test_linux_desktop_probe_failure_falls_back_with_consistent_locale(self):
        class FakeDesktopUnavailable(RuntimeError):
            pass

        fake_desktop = mock.Mock(
            DesktopUnavailable=FakeDesktopUnavailable,
            launch=mock.Mock(
                side_effect=FakeDesktopUnavailable(
                    "Could not initialize the Qt graphical display (libxcb-cursor0; SIGABRT (-6))."
                )
            ),
        )
        stderr_en = io.StringIO()
        with mock.patch.object(device_sim_main.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"LANG": "en_US.UTF-8"}, clear=True), \
                mock.patch.dict("sys.modules", {"desktop_ui": fake_desktop}), \
                redirect_stderr(stderr_en):
            device_sim_main._try_launch_desktop([])
        en_output = stderr_en.getvalue()
        self.assertIn("libxcb-cursor0", en_output)
        self.assertIn("Continuing in terminal mode with sample media files.", en_output)
        self.assertNotIn("使用终端", en_output)

        fake_desktop_zh = mock.Mock(
            DesktopUnavailable=FakeDesktopUnavailable,
            launch=mock.Mock(side_effect=RuntimeError("无法初始化 Qt 图形界面（SIGABRT (-6)）。")),
        )
        stderr_zh = io.StringIO()
        with mock.patch.object(device_sim_main.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"LANG": "zh_CN.UTF-8"}, clear=True), \
                mock.patch.dict("sys.modules", {"desktop_ui": fake_desktop_zh}), \
                redirect_stderr(stderr_zh):
            device_sim_main._try_launch_desktop([])
        zh_output = stderr_zh.getvalue()
        self.assertIn("SIGABRT (-6)", zh_output)
        self.assertIn("使用终端和模拟音视频文件继续运行。", zh_output)
        self.assertNotIn("Continuing in terminal mode", zh_output)

        with mock.patch.object(device_sim_main.sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"LANG": "en_US.UTF-8"}, clear=True), \
                mock.patch.dict("sys.modules", {"desktop_ui": fake_desktop}), \
                self.assertRaisesRegex(SystemExit, "libxcb-cursor0"):
            device_sim_main._try_launch_desktop([])

    def test_linux_peripheral_flags_report_clear_unsupported_message(self):
        cases = [
            ["--with-mic"],
            ["--with-camera"],
            ["--headless", "--with-mic"],
            ["--mic-device", "1"],
            ["--speaker-device", "2"],
            ["--camera-index", "0"],
            ["--mic-key", "wasapi::mic::0"],
            ["--speaker-key", "wasapi::spk::0"],
            ["--camera-key", "dshow::cam::0"],
            ["--up-video-file", device_sim_main.camera_source_uri(0)],
        ]
        for flags in cases:
            with self.subTest(flags=flags), \
                    mock.patch.object(device_sim_main.sys, "platform", "linux"), \
                    mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py", *flags]), \
                    mock.patch.object(device_sim_main, "fetch_services") as discovery, \
                    redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit) as raised:
                device_sim_main.main()
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("Linux 暂不支持本机麦克风/摄像头外设采集", err.getvalue())
            self.assertNotIn("--file-media 不能与外设参数同时使用", err.getvalue())
            discovery.assert_not_called()

    def test_list_cameras_on_linux_explains_file_media_mode(self):
        import media_devices

        out = io.StringIO()
        with mock.patch.object(device_sim_main.sys, "platform", "linux"), \
                mock.patch.object(media_devices.sys, "platform", "linux"), \
                mock.patch.object(device_sim_main.sys, "argv", ["device_sim_main.py", "--list-cameras"]), \
                mock.patch.object(device_sim_main, "fetch_services") as discovery, \
                redirect_stdout(out):
            device_sim_main.main()
        rendered = out.getvalue()
        self.assertIn("Linux 暂不支持本机摄像头枚举与采集", rendered)
        self.assertIn("模拟视频文件", rendered)
        self.assertNotIn("检查系统相机权限", rendered)
        discovery.assert_not_called()


if __name__ == "__main__":
    unittest.main()
