import io
from contextlib import closing, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from requests import Timeout, request

from rtc_voip import VoipMediaEnd
from rtc_voip_session import VoipCallState
from session_arbiter import SessionArbiter
from session_coordinator import SessionKind
from session_router import SessionMessageRouter, TerminalController
from sim_version import DEVICE_SIM_VERSION
from tirtc_sdk import TiRtcGetVersion
from voip_room_history import VoipRoomHistory


class VoipRoomEndedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.history = Path(temp.name) / "voip_rooms.sqlite3"
        self.media = self.enterContext(mock.patch("rtc_voip_session.rtc_voip"))
        self.media._LOG_LEVEL = 40
        self.media.is_active.return_value = False
        self.media.get_state.return_value = "IDLE"
        self.report = self.enterContext(mock.patch("rtc_voip_session.http_trace.request"))
        self.report.return_value.status_code = 200
        self.report.return_value.json.return_value = {"code": 0}

    def session(self, url="https://voip.example.test"):
        coordinator = mock.Mock()
        coordinator.begin.side_effect = lambda _kind, start: start()
        arbiter = SessionArbiter(coordinator)
        self.addCleanup(arbiter.shutdown)
        state = VoipCallState(
            url, "fixture-device", "fixture-jwt", "",
            room_history=VoipRoomHistory(
                self.history, url, "fixture-device"),
            before_accept_ticket=lambda start, room_id: arbiter.begin(
                SessionKind.VOIP, start, consume_pending=True, session_id=room_id),
            after_stop=lambda: arbiter.finish(SessionKind.VOIP),
        )
        router = SessionMessageRouter(arbiter, state, mock.Mock())
        self.addCleanup(router.shutdown)
        return router, state, arbiter

    @staticmethod
    def identity(room, app="fixture-app"):
        return {"wx_app_id": app, "wx_room_id": room}

    def incoming(self, room, app="fixture-app"):
        return {**self.identity(room, app), "peer_id": "fixture-peer", "token": "fixture-token"}

    def assert_reported_rooms(self, *rooms):
        self.assertEqual([call.kwargs["json"] for call in self.report.call_args_list], list(rooms))
        for call in self.report.call_args_list:
            self.assertEqual(call.args, ("POST", "https://voip.example.test/v1/voip/device/call-ended"))
            self.assertEqual(call.kwargs["headers"], {"Authorization": "Bearer fixture-jwt"})
            self.assertEqual(call.kwargs["timeout"], 5)

    def test_offline_and_reconnect_ack_both_rooms_without_reopening(self):
        rooms = {
            ("fixture-app", "first-share-room"): {"share": 16, "ended": False},
            ("fixture-app", "second-share-room"): {"share": 16, "ended": False},
            ("fixture-app", "unrelated-room"): {"share": 17, "ended": False},
        }

        class AcknowledgementHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                key = payload["wx_app_id"], payload["wx_room_id"]
                if self.path == "/v1/voip/device/call-ended" and (
                        self.headers["Authorization"] == "Bearer fixture-jwt" and key in rooms):
                    rooms[key]["ended"] = True
                    self.send_response(200)
                    body = b'{"code":0}'
                else:
                    self.send_response(400)
                    body = b'{"code":40000}'
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), AcknowledgementHandler)
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.start()
        self.addCleanup(server_thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        self.report.side_effect = request
        original, _, _ = self.session(url)
        original.on_call_incoming(self.incoming("first-share-room"))
        original.shutdown()  # It never sees either cancellation while offline.

        restarted, state, _ = self.session(url)
        restarted.on_call_incoming(self.incoming("first-share-room"))
        self.assertFalse(state.has_pending())  # A replay precedes the cancellation.

        second = self.identity("second-share-room")
        first = self.identity("first-share-room")
        restarted.on_call_cancel(first)
        restarted.on_call_cancel(second)
        restarted.wait_for_idle()
        self.assertEqual([call.kwargs["json"] for call in self.report.call_args_list], [first, second])
        self.assertEqual([room["ended"] for room in rooms.values()], [True, True, False])
        restarted.on_call_incoming(self.incoming("second-share-room"))
        self.assertFalse(state.has_pending())
        self.media.stop_session.assert_not_called()

    def test_reboot_after_failed_ack_retries_and_blocks_late_join(self):
        router, state, arbiter = self.session()
        identity = self.identity("room-old")
        router.on_call_incoming(self.incoming("room-old"))
        self.report.return_value.json.return_value = {"code": 50000}
        router.on_call_cancel(identity)
        router.wait_for_idle()
        self.assertFalse(state.has_pending())
        self.assertFalse(arbiter.has_pending(SessionKind.VOIP))
        router.shutdown()

        after_reboot, state, _ = self.session()
        after_reboot.on_call_incoming(self.incoming("room-old"))
        self.assertFalse(state.has_pending())
        self.report.return_value.json.return_value = {"code": 0}
        after_reboot.on_call_cancel(identity)
        after_reboot.wait_for_idle()
        after_reboot.on_call_cancel(identity)
        after_reboot.wait_for_idle()
        self.assert_reported_rooms(identity, identity, identity)
        self.media.stop_session.assert_not_called()

    def test_ack_waits_for_media_and_old_cancels_preserve_current_call(self):
        router, state, _ = self.session()
        old = self.identity("room-old")
        media_end = VoipMediaEnd()
        self.media.start_session.return_value = media_end
        router.on_call_incoming(self.incoming("room-old"))
        state.accept()
        self.media.get_state.return_value = "CONNECTING"
        self.media.stop_session.side_effect = media_end.mark_media_stopped
        router.on_call_cancel(old)
        router.wait_for_idle()
        self.report.assert_not_called()  # The pending WHIP attempt has not resolved.

        new_end = VoipMediaEnd()
        self.media.start_session.return_value = new_end
        router.on_call_incoming(self.incoming("room-new"))
        state.accept()
        wrong_app = self.identity("room-new", "other-app")
        router.on_call_cancel(wrong_app)
        media_end.mark_handle_closed()
        router.wait_for_idle()
        self.assert_reported_rooms(wrong_app, old)
        self.assertTrue(state.matches_active_room("room-new"))
        self.media.stop_session.assert_called_once()
        self.assertFalse(new_end.is_set())

    def test_normal_hangup_and_remote_end_report_without_cancel_notification(self):
        for end_locally in (True, False):
            with self.subTest(end_locally=end_locally):
                router, state, _ = self.session()
                self.report.reset_mock()
                room = self.identity(f"normal-end-{end_locally}")
                media_end = VoipMediaEnd()
                self.media.start_session.return_value = media_end
                router.on_call_incoming(self.incoming(room["wx_room_id"]))
                state.accept()

                def finish_media():
                    media_end.mark_media_stopped()
                    self.report.assert_not_called()
                    media_end.mark_handle_closed()

                if end_locally:
                    self.media.is_active.return_value = True
                    self.media.stop_session.side_effect = finish_media
                    state.hangup()
                    self.media.is_active.return_value = False
                else:
                    finish_media()
                    state.on_session_end()
                router.wait_for_idle()
                self.assert_reported_rooms(room)
                self.assertFalse(state.matches_active_room(room["wx_room_id"]))

    def test_expired_room_is_rejected_but_live_duplicate_is_ignored(self):
        router, state, _ = self.session()
        message = {
            **self.incoming("expired"),
            "wx_model_id": "fixture-model", "wx_server_token": "fixture-server-token",
            "wx_payload": "fixture-payload",
        }
        router.on_call_incoming(message)
        router.on_call_incoming(message)
        router.wait_for_idle()
        self.media.reject_session.assert_not_called()
        self.assertTrue(state.expire_pending("expired"))
        router.wait_for_idle()
        self.media.reject_session.assert_called_once_with(
            "fixture-app", "fixture-model", "fixture-server-token", "expired", "fixture-payload", 7)
        router.on_call_incoming(message)
        router.wait_for_idle()
        self.assertEqual(self.media.reject_session.call_count, 2)
        self.assertFalse(state.has_pending())

    def test_failed_disconnect_does_not_ack_either_hangup_or_cancel_replay(self):
        router, state, _ = self.session()
        room = self.identity("disconnect-failed")
        media_end = VoipMediaEnd()
        self.media.start_session.return_value = media_end
        router.on_call_incoming(self.incoming(room["wx_room_id"]))
        state.accept()
        self.media.is_active.return_value = True
        self.media.stop_session.side_effect = media_end.mark_media_stopped
        state.hangup()
        router.on_call_cancel(room)
        router.on_call_cancel(room)
        router.wait_for_idle()
        self.report.assert_not_called()
        router.shutdown()

        self.media.is_active.return_value = False
        restarted, _, _ = self.session()
        restarted.on_call_cancel(room)
        restarted.wait_for_idle()
        self.assert_reported_rooms(room)

    def test_repeated_notifications_do_not_add_history_rows(self):
        router, state, _ = self.session()
        for index in range(24):
            room = self.identity(f"unseen-{index}")
            router.on_call_cancel(room)
            router.on_call_cancel(room)
        router.wait_for_idle()
        with closing(sqlite3.connect(self.history)) as history:
            count, = history.execute("SELECT COUNT(*) FROM voip_rooms").fetchone()
        self.assertEqual(count, 24)
        self.assertEqual(state._ending_reports, set())
        self.assertEqual(state._room_media, {})

    def test_duplicate_inflight_ack_coalesces_and_network_error_can_retry(self):
        router, _, _ = self.session()
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def fail(*_args, **_kwargs):
            entered.set()
            release.wait(3)
            raise Timeout()

        self.report.side_effect = fail
        identity = self.identity("duplicate")
        router.on_call_cancel(identity)
        self.assertTrue(entered.wait(2))
        router.on_call_cancel(identity)
        release.set()
        router.wait_for_idle()
        self.assert_reported_rooms(identity)

        self.report.side_effect = None
        router.on_call_cancel(identity)
        router.wait_for_idle()
        self.assert_reported_rooms(identity, identity)

    def test_cancel_between_pending_consumption_and_sdk_start_blocks_start(self):
        router, state, _ = self.session()
        identity = self.identity("starting")

        def cancel_during_start(start, _room_id):
            router.on_call_cancel(identity)
            start()

        state._before_accept_ticket = cancel_during_start
        router.on_call_incoming(self.incoming("starting"))
        state.accept()
        router.wait_for_idle()
        self.assertFalse(state.has_pending())
        self.media.start_session.assert_not_called()
        self.assert_reported_rooms(identity)

    def test_version_command_uses_installed_sdk_and_reported_simulator_version(self):
        terminal = TerminalController(mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock())
        with redirect_stdout(io.StringIO()) as output:
            terminal.execute("version", threading.Event())
        self.assertIn(
            f"模拟器 {DEVICE_SIM_VERSION} TiRTC {TiRtcGetVersion().decode()}",
            output.getvalue(),
        )
