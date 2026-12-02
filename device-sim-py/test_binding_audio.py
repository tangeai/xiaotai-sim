import io
import threading
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import device_sim_main


class BindingAudioTests(unittest.TestCase):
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
