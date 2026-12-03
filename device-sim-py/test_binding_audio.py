import base64
import io
import json
import threading
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import device_sim_main


class BindingAudioTests(unittest.TestCase):
    def test_desktop_refreshes_expired_binding_code_and_keeps_device_identity(self):
        args = SimpleNamespace(mac="test", device_id="", device_key="", with_mic=False,
                               creds_file="", timeout=190)

        def report(code, expiry):
            claims = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode()
            return {"code": code, "temp_token": f"header.{claims}.signature", "temp_client_id": "test"}

        with patch.dict("os.environ", {device_sim_main.WORKER_ENV: "1"}), \
                patch.object(device_sim_main, "emit") as emit, \
                patch.object(device_sim_main, "report_device",
                             side_effect=[report("000001", 110), report("000002", 300)]) as request, \
                patch.object(device_sim_main, "connect_temp_mqtt",
                             side_effect=[device_sim_main.BindingTimeout, {}]) as mqtt, \
                patch.object(device_sim_main.time, "time", side_effect=[100.2, 111.1]), \
                patch.object(device_sim_main.time, "sleep"), redirect_stdout(io.StringIO()):
            credentials = device_sim_main._bind_via_scan(
                args, "https://example.test", "localhost", 1883, False, "test-device", "test-key")

        self.assertEqual(credentials, ("test-device", "test-key"))
        self.assertEqual([call.args[2:] for call in request.call_args_list], [credentials, credentials])
        self.assertEqual([call.kwargs["timeout_sec"] for call in mqtt.call_args_list], [10, 189])
        self.assertEqual([call.kwargs for call in emit.call_args_list], [
            {"binding_state": "fetching"},
            {"binding": "000001", "binding_expires_at": 110},
            {"binding_state": "refreshing"},
            {"binding": "000002", "binding_expires_at": 300},
            {"binding_state": "complete"},
        ])

    def bind(self, file_mode):
        args = SimpleNamespace(mac="test", device_id="", device_key="", with_mic=not file_mode,
                               creds_file="", timeout=1)
        received = threading.Event()
        events = []

        def receive(**event):
            events.append(event)
            if "binding_audio" in event:
                received.set()

        response = MagicMock()
        response.status_code = 200
        response.headers = {"Content-Type": "audio/pcm;rate=8000"}
        response.iter_content.return_value = [b"\x01\x02" * 160]
        response.__enter__.return_value = response
        report = {"code": "012345", "temp_token": "fixture", "temp_client_id": "test"}
        def wait_for_binding(**kwargs):
            if not file_mode:
                received.wait(1)

        with patch("requests.get", return_value=response) as get, \
                patch.object(device_sim_main, "emit", side_effect=receive), \
                patch("audio_device.select_speaker", return_value=3), \
                patch.object(device_sim_main, "report_device", return_value=report), \
                patch.object(device_sim_main, "connect_temp_mqtt",
                             side_effect=wait_for_binding), \
                redirect_stdout(io.StringIO()):
            device_sim_main._bind_via_scan(args, "https://example.test", "localhost", 1883, False)
        return events, get

    def test_peripheral_binding_requests_audio_for_current_code(self):
        events, get = self.bind(False)
        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs["params"], {"code": "012345"})
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer fixture")
        self.assertTrue(any(event.get("binding_audio") for event in events))
        self.assertNotIn("fixture", repr(events))

    def test_file_binding_does_not_request_speaker_audio(self):
        _, get = self.bind(True)
        get.assert_not_called()
