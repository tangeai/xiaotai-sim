import unittest
from unittest import mock
import os
import tempfile
import threading
import time

from device_rtc_runtime import DeviceRtcRuntime, RuntimeConfig


class _FakeSdkRuntime:
    def __init__(self):
        self.registered = {}
        self.started = False
        self.stopped = False
        self.start_calls = 0
        self.stop_calls = 0
        self.generation = 0
        self.active = None

    def set_log_level(self, level):
        self.log_level = level

    def register_service(
        self, service, callbacks, *, accepts_inbound, callback_guard
    ):
        self.registered[service] = (
            callbacks, accepts_inbound, callback_guard)

    def start(self, device_id, device_key, client_id, endpoint):
        self.start_args = (device_id, device_key, client_id, endpoint)
        self.start_calls += 1
        self.started = True
        for _, _, guard in self.registered.values():
            start = getattr(guard, "start", None)
            if callable(start):
                start()

    def stop(self):
        self.stop_calls += 1
        self.stopped = True
        self.started = False
        self.active = None
        closed = set()
        for _, _, guard in self.registered.values():
            if id(guard) in closed:
                continue
            closed.add(id(guard))
            close = getattr(guard, "close", None)
            if callable(close):
                close()

    def activate(self, service):
        if self.active is not None:
            raise RuntimeError("service already active")
        self.generation += 1
        self.active = (service, self.generation)
        return self.generation

    def deactivate(self, service, generation):
        if self.active == (service, generation):
            self.active = None
            return True
        return False


def _module_mock():
    module = mock.Mock()
    module.runtime_callbacks.return_value = object()
    module.callback_guard.return_value = object()
    return module


class DeviceRtcRuntimeTests(unittest.TestCase):
    def test_terminal_log_levels_control_app_and_sdk_independently(self):
        from types import SimpleNamespace

        runtime = SimpleNamespace(
            _app_log_level="info", sdk_runtime=mock.Mock(sdk_log_level=3),
            stream=mock.Mock(), voip_module=mock.Mock(), ai_module=mock.Mock(), call_module=mock.Mock(),
        )
        self.assertEqual(DeviceRtcRuntime._terminal_log_level(runtime, []), "app=3 tirtc=3")
        with mock.patch("device_flow.set_log_level") as flow_level:
            self.assertEqual(DeviceRtcRuntime._terminal_log_level(runtime, ["app", "0"]), "app=0")
        flow_level.assert_called_once_with("off")
        runtime.stream.set_log_level.assert_called_once_with("off")
        runtime.sdk_runtime.set_sdk_log_level.assert_not_called()
        self.assertEqual(DeviceRtcRuntime._terminal_log_level(runtime, ["tirtc", "17"]), "tirtc=17")
        runtime.sdk_runtime.set_sdk_log_level.assert_called_once_with(17)
        self.assertIn("用法", DeviceRtcRuntime._terminal_log_level(runtime, ["tirtc", "18"]))

    def test_recognition_capture_uses_real_audio_selector_and_releases_lease(self):
        from types import SimpleNamespace
        from session_coordinator import SessionKind
        for fail in (False, True):
            arbiter = mock.Mock()
            arbiter.begin.return_value = SimpleNamespace(generation=7)
            runtime = SimpleNamespace(arbiter=arbiter, _recognition_cancel=threading.Event())
            stop = threading.Event()
            with mock.patch("audio_device.select_mic", return_value=3), \
                    mock.patch("recognition_capture.capture_pcm", return_value=b"pcm") as capture:
                if fail:
                    capture.side_effect = ValueError("capture failed")
                    with self.assertRaisesRegex(ValueError, "capture failed"):
                        DeviceRtcRuntime._capture_recognition(runtime, stop)
                else:
                    self.assertEqual(DeviceRtcRuntime._capture_recognition(runtime, stop), b"pcm")
                    self.assertFalse(capture.call_args.args[0]())
                    stop.set()
                    self.assertTrue(capture.call_args.args[0]())
                self.assertEqual(capture.call_args.kwargs["device"], 3)
                arbiter.finish.assert_called_once_with(SessionKind.RECOGNITION, 7)

    def test_recognition_playback_uses_real_speaker_selector_and_releases_lease(self):
        from types import SimpleNamespace
        from session_coordinator import SessionKind
        arbiter = mock.Mock()
        arbiter.begin.return_value = SimpleNamespace(generation=8)
        runtime = SimpleNamespace(arbiter=arbiter, _recognition_cancel=threading.Event())
        with mock.patch("audio_device.select_speaker", return_value=4), \
                mock.patch("recognition_capture.play_wav") as play:
            DeviceRtcRuntime._play_recognition(runtime, "audio.wav", threading.Event())
        self.assertEqual(play.call_args.args[0], "audio.wav")
        self.assertEqual(play.call_args.kwargs["device"], 4)
        arbiter.finish.assert_called_once_with(SessionKind.RECOGNITION, 8)

    def test_hardware_audio_defaults_to_opus_uplink_when_available_and_falls_back_otherwise(self):
        config = RuntimeConfig(
            device_id="dev-1",
            device_key="key-1",
            client_id="client-1",
            mqtt_token="mqtt-token",
            tirtc_endpoint="https://rtc.example.com",
            voip_server="https://voip.example.com",
            ai_server="https://ai.example.com",
            call_server="https://call.example.com",
            up_audio_file="audio.g711a",
            up_video_file="video.h264",
            down_media_dir="./received",
            hardware_audio=True,
        )

        with mock.patch("ai_audio_codec.is_opus_encode_available", return_value=True):
            self.assertEqual(
                DeviceRtcRuntime._resolve_ai_defaults(config),
                ("audio.g711a", "opus_16khz", "opus_16khz"),
            )
        with mock.patch("ai_audio_codec.is_opus_encode_available", return_value=False):
            self.assertEqual(
                DeviceRtcRuntime._resolve_ai_defaults(config),
                ("audio.g711a", "alaw_8khz", "opus_16khz"),
            )
        file_config = RuntimeConfig(
            device_id="dev-1", device_key="key-1", client_id="client-1", mqtt_token="mqtt-token",
            tirtc_endpoint="https://rtc.example.com", voip_server="https://voip.example.com",
            ai_server="https://ai.example.com", call_server="https://call.example.com",
            up_audio_file="audio.g711a", up_video_file="video.h264", down_media_dir="./received",
            hardware_audio=False,
        )
        with mock.patch("ai_audio_codec.is_opus_encode_available", return_value=True):
            self.assertEqual(
                DeviceRtcRuntime._resolve_ai_defaults(file_config),
                ("audio.g711a", "alaw_8khz", "opus_16khz"),
            )

    def test_ai_overrides_leave_other_business_formats_unchanged(self):
        config = RuntimeConfig(
            device_id="dev", device_key="key", client_id="client", mqtt_token="test",
            tirtc_endpoint="rtc", voip_server="voip", ai_server="ai", call_server="call",
            up_audio_file="shared.g711a", up_video_file="", down_media_dir="received",
            ai_up_audio_format="amr_wb", ai_down_audio_format="pcm_s16le_8khz",
            ai_up_audio_file="speech.awb")
        self.assertEqual(DeviceRtcRuntime._resolve_ai_defaults(config),
                         ("speech.awb", "amr_wb", "pcm_s16le_8khz"))
        self.assertEqual((config.up_audio_format, config.down_audio_format),
                         ("alaw_8khz", "alaw_8khz"))

    def test_start_primes_voip_profile_before_stream(self):
        stream = _module_mock()
        voip_module = _module_mock()
        ai_module = _module_mock()
        call_module = _module_mock()
        sdk_runtime = _FakeSdkRuntime()
        voip_module.refresh_contacts.return_value = [{"wx_open_id": "openid-1"}]

        runtime = DeviceRtcRuntime(
            RuntimeConfig(
                device_id="dev-1",
                device_key="key-1",
                client_id="client-1",
                mqtt_token="mqtt-token",
                tirtc_endpoint="https://rtc.example.com",
                voip_server="https://voip.example.com",
                ai_server="https://ai.example.com",
                call_server="https://call.example.com",
                up_audio_file="audio.g711a",
                up_video_file="video.h264",
                down_media_dir="./received",
            ),
            stream, voip_module, ai_module, call_module,
            sdk_runtime=sdk_runtime,
        )
        runtime.voip = mock.Mock(wraps=runtime.voip)

        runtime.start()

        voip_module.refresh_contacts.assert_called_once_with(
            "https://voip.example.com", "mqtt-token"
        )
        runtime.voip.replace_callers.assert_called_once_with([{"wx_open_id": "openid-1"}])
        stream.start_service.assert_called_once()
        self.assertTrue(sdk_runtime.started)
        runtime.shutdown()
        self.assertTrue(sdk_runtime.stopped)
        runtime.shutdown()
        self.assertEqual(sdk_runtime.stop_calls, 1)

    def test_start_failure_closes_process_runtime_once(self):
        stream = _module_mock()
        voip_module = _module_mock()
        ai_module = _module_mock()
        call_module = _module_mock()
        sdk_runtime = _FakeSdkRuntime()
        voip_module.refresh_contacts.side_effect = RuntimeError(
            "profile unavailable")
        runtime = DeviceRtcRuntime(
            RuntimeConfig(
                device_id="dev-1",
                device_key="key-1",
                client_id="client-1",
                mqtt_token="mqtt-token",
                tirtc_endpoint="http://rtc.example.com",
                voip_server="https://voip.example.com",
                ai_server="https://ai.example.com",
                call_server="https://call.example.com",
                up_audio_file="audio.g711a",
                up_video_file="",
                down_media_dir="./received",
            ),
            stream, voip_module, ai_module, call_module,
            sdk_runtime=sdk_runtime,
        )

        with self.assertRaisesRegex(RuntimeError, "profile unavailable"):
            runtime.start()

        self.assertEqual(sdk_runtime.stop_calls, 1)
        runtime.shutdown()
        self.assertEqual(sdk_runtime.stop_calls, 1)

    def test_shutdown_stops_sdk_even_when_business_stop_fails(self):
        stream = _module_mock()
        voip_module = _module_mock()
        ai_module = _module_mock()
        call_module = _module_mock()
        sdk_runtime = _FakeSdkRuntime()
        voip_module.refresh_contacts.return_value = []
        runtime = DeviceRtcRuntime(
            RuntimeConfig(
                device_id="dev-1",
                device_key="key-1",
                client_id="client-1",
                mqtt_token="mqtt-token",
                tirtc_endpoint="http://rtc.example.com",
                voip_server="https://voip.example.com",
                ai_server="https://ai.example.com",
                call_server="https://call.example.com",
                up_audio_file="audio.g711a",
                up_video_file="",
                down_media_dir="./received",
            ),
            stream, voip_module, ai_module, call_module,
            sdk_runtime=sdk_runtime,
        )
        runtime.start()
        stream.stop_service.side_effect = RuntimeError("stream stop failed")

        with self.assertRaisesRegex(RuntimeError, "stream stop failed"):
            runtime.shutdown()

        self.assertEqual(sdk_runtime.stop_calls, 1)
        self.assertFalse(runtime.arbiter._worker.is_alive())

    def test_stream_media_factory_supports_audio_only_config(self):
        stream = _module_mock()
        voip_module = _module_mock()
        ai_module = _module_mock()
        call_module = _module_mock()
        sdk_runtime = _FakeSdkRuntime()
        voip_module.refresh_contacts.return_value = []

        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            with open(audio_path, "wb") as target:
                target.write(b"\xd5" * 320)

            runtime = DeviceRtcRuntime(
                RuntimeConfig(
                    device_id="dev-1",
                    device_key="key-1",
                    client_id="client-1",
                    mqtt_token="mqtt-token",
                    tirtc_endpoint="https://rtc.example.com",
                    voip_server="https://voip.example.com",
                    ai_server="https://ai.example.com",
                    call_server="https://call.example.com",
                    up_audio_file=audio_path,
                    up_video_file="",
                    down_media_dir=root,
                ),
                stream, voip_module, ai_module, call_module,
                sdk_runtime=sdk_runtime,
            )

            ai_module.configure_receive_dir.assert_called_once_with(root)
            self.assertFalse(runtime.terminal._video_capable)
            self.assertFalse(runtime.voip._video_capable)
            self.assertFalse(runtime.call._video_capable)
            runtime.start()

            media_factory = stream.start_service.call_args.args[0]
            source = media_factory()
            try:
                self.assertFalse(source.has_video())
                packet = source.next_audio_packet()
                self.assertIsNotNone(packet)
            finally:
                source.close()
            runtime.shutdown()

    def test_real_modules_switch_repeatedly_without_sdk_restart_or_thread_leak(self):
        import rtc_ai
        import rtc_call
        import rtc_stream
        import rtc_voip
        from session_coordinator import SessionKind
        from tirtc_runtime import ServiceKind

        baseline_threads = {
            thread.ident for thread in threading.enumerate()
            if thread.ident is not None
        }
        sdk_runtime = _FakeSdkRuntime()
        runtime = None
        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            with open(audio_path, "wb") as target:
                target.write(b"\xd5" * 320)
            config = RuntimeConfig(
                device_id="dev-1",
                device_key="key-1",
                client_id="client-1",
                mqtt_token="mqtt-token",
                tirtc_endpoint="http://rtc.example.com",
                voip_server="https://voip.example.com",
                ai_server="https://ai.example.com",
                call_server="https://call.example.com",
                up_audio_file=audio_path,
                up_video_file="",
                down_media_dir=root,
                log_level="error",
            )

            try:
                with mock.patch.object(
                    rtc_voip, "refresh_contacts", return_value=[]
                ):
                    runtime = DeviceRtcRuntime(
                        config,
                        rtc_stream,
                        rtc_voip,
                        rtc_ai,
                        rtc_call,
                        sdk_runtime=sdk_runtime,
                    )
                    runtime.start()

                    service_by_session = {
                        SessionKind.VOIP: ServiceKind.VOIP,
                        SessionKind.AI: ServiceKind.AI,
                        SessionKind.CALL: ServiceKind.CALL,
                    }
                    for _ in range(20):
                        for kind, service in service_by_session.items():
                            lease = runtime._begin(kind, lambda: None)
                            self.assertEqual(runtime.coordinator.current, kind)
                            self.assertEqual(
                                sdk_runtime.active[0], service)
                            runtime.arbiter.finish(kind, lease.generation)
                            self.assertEqual(
                                runtime.coordinator.current,
                                SessionKind.STREAM,
                            )
                            self.assertEqual(
                                sdk_runtime.active[0],
                                ServiceKind.STREAM,
                            )

                    self.assertEqual(sdk_runtime.start_calls, 1)
                    self.assertEqual(sdk_runtime.stop_calls, 0)
            finally:
                if runtime is not None:
                    runtime.shutdown()
                rtc_ai.set_session_end_callback(None)
                rtc_call.set_session_end_callback(None)

        self.assertEqual(sdk_runtime.start_calls, 1)
        self.assertEqual(sdk_runtime.stop_calls, 1)
        time.sleep(0.05)
        leaked = [
            thread.name for thread in threading.enumerate()
            if (
                thread.ident is not None
                and thread.ident not in baseline_threads
                and thread.is_alive()
            )
        ]
        self.assertEqual(leaked, [])


if __name__ == "__main__":
    unittest.main()
