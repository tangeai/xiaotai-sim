import unittest
from unittest import mock
import io
import os
from pathlib import Path
import sys
import tempfile
import threading
from contextlib import redirect_stdout

from desktop_events import emit_contacts
from device_credentials import load_saved_identity
from endpoint_settings import load_endpoint
from session_coordinator import SessionKind
from session_arbiter import IncomingDecision
from session_router import SessionMessageRouter, TerminalController


class SessionMessageRouterTests(unittest.TestCase):
    def _router(self, arbiter, voip, call):
        router = SessionMessageRouter(arbiter, voip, call)
        self.addCleanup(router.shutdown)
        return router

    def test_current_voip_ringback_is_routed_to_voip_state(self):
        arbiter = mock.Mock(current=SessionKind.VOIP)
        arbiter.admit_incoming.return_value = IncomingDecision.CURRENT
        voip, call = mock.Mock(), mock.Mock()
        voip.matches_active_room.return_value = False
        voip.is_active.return_value = True
        router = self._router(arbiter, voip, call)
        payload = {"wx_room_id": "own-outgoing-room"}

        router.on_call_incoming(payload)

        voip.on_call_incoming.assert_called_once_with(payload)
        voip.reject_incoming.assert_not_called()

    def test_duplicate_voip_message_is_ignored_without_reject(self):
        arbiter = mock.Mock(current=None)
        arbiter.admit_incoming.return_value = IncomingDecision.DUPLICATE
        voip, call = mock.Mock(), mock.Mock()
        router = self._router(arbiter, voip, call)
        payload = {"wx_room_id": "duplicate-room"}

        router.on_call_incoming(payload)
        router.wait_for_idle()

        voip.on_call_incoming.assert_not_called()
        voip.reject_incoming.assert_not_called()

    def test_active_outgoing_room_retransmission_is_ignored(self):
        arbiter = mock.Mock(current=SessionKind.VOIP)
        arbiter.admit_incoming.return_value = IncomingDecision.CURRENT
        voip, call = mock.Mock(), mock.Mock()
        voip.matches_active_room.return_value = True
        router = self._router(arbiter, voip, call)
        payload = {"wx_room_id": "own-outgoing-room"}

        router.on_call_incoming(payload)
        router.wait_for_idle()

        voip.on_call_incoming.assert_not_called()
        voip.reject_incoming.assert_not_called()

    def test_device_call_is_rejected_while_voip_active(self):
        arbiter = mock.Mock(current=SessionKind.VOIP)
        arbiter.offer_pending.return_value = False
        voip, call = mock.Mock(), mock.Mock()
        voip.has_pending.return_value = False
        voip.is_outgoing.return_value = False
        router = self._router(arbiter, voip, call)
        payload = {"room_id": "room-1"}
        router.on_device_call_incoming(payload)
        router.wait_for_idle()
        router.shutdown()
        call.on_device_call_incoming.assert_not_called()
        call.reject_incoming.assert_called_once_with(payload, "busy")

    def test_voip_call_is_rejected_while_ai_active(self):
        arbiter = mock.Mock(current=SessionKind.AI)
        arbiter.admit_incoming.return_value = IncomingDecision.BUSY
        voip, call = mock.Mock(), mock.Mock()
        call.has_pending.return_value = False
        call.is_outgoing.return_value = False
        router = self._router(arbiter, voip, call)
        payload = {"wx_room_id": "room-1"}
        router.on_call_incoming(payload)
        router.wait_for_idle()
        router.shutdown()
        voip.on_call_incoming.assert_not_called()
        voip.reject_incoming.assert_called_once_with(payload, 5)

    def test_voip_call_is_rejected_while_device_call_is_waiting(self):
        arbiter = mock.Mock(current=None)
        arbiter.admit_incoming.return_value = IncomingDecision.BUSY
        voip, call = mock.Mock(), mock.Mock()
        call.has_pending.return_value = False
        call.is_outgoing.return_value = True
        router = self._router(arbiter, voip, call)

        router.on_call_incoming({"wx_room_id": "wx-room"})
        router.wait_for_idle()
        router.shutdown()

        voip.on_call_incoming.assert_not_called()
        voip.reject_incoming.assert_called_once_with({"wx_room_id": "wx-room"}, 5)

    def test_fresh_voip_grant_replaces_expired_local_pending(self):
        arbiter = mock.Mock(current=None)
        arbiter.admit_incoming.return_value = IncomingDecision.PENDING
        voip, call = mock.Mock(), mock.Mock()
        voip.has_pending.return_value = True
        router = self._router(arbiter, voip, call)
        payload = {
            "wx_room_id": "new-room",
            "peer_id": "peer-1",
            "token": "token-1",
        }

        router.on_call_incoming(payload)

        voip.on_call_incoming.assert_called_once_with(
            payload, replace_pending=True)
        router.shutdown()

    def test_device_call_is_rejected_while_voip_is_waiting(self):
        arbiter = mock.Mock(current=None)
        arbiter.offer_pending.return_value = False
        voip, call = mock.Mock(), mock.Mock()
        voip.has_pending.return_value = False
        voip.is_outgoing.return_value = True
        router = self._router(arbiter, voip, call)

        router.on_device_call_incoming({"room_id": "device-room"})
        router.wait_for_idle()
        router.shutdown()

        call.on_device_call_incoming.assert_not_called()
        call.reject_incoming.assert_called_once_with(
            {"room_id": "device-room"}, "busy")

    def test_contact_update_keeps_legacy_and_payload_callbacks(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, call = mock.Mock(), mock.Mock()
        router = self._router(coordinator, voip, call)
        payload = {"action": "request", "contact_type": "device", "peer_id": "dev-peer"}

        router.on_device_callers_update()
        call.on_device_callers_update.assert_called_once_with()

        router.on_device_callers_update_payload(payload)
        call.on_device_callers_update.assert_called_with(payload)
        router.shutdown()

    def test_busy_reject_does_not_block_mqtt_callback(self):
        import threading

        arbiter = mock.Mock(current=SessionKind.VOIP)
        arbiter.offer_pending.return_value = False
        voip, call = mock.Mock(), mock.Mock()
        started = threading.Event()
        release = threading.Event()

        def slow_reject(_payload, _reason):
            started.set()
            release.wait(timeout=1)

        call.reject_incoming.side_effect = slow_reject
        router = self._router(arbiter, voip, call)
        router.on_device_call_incoming({
            "room_id": "room-async", "caller_id": "caller-1"})

        self.assertTrue(started.wait(timeout=1))
        self.assertFalse(release.is_set())
        release.set()
        router.wait_for_idle()
        router.shutdown()

    def test_voip_busy_reject_does_not_block_mqtt_callback(self):
        import threading

        arbiter = mock.Mock(current=SessionKind.AI)
        arbiter.admit_incoming.return_value = IncomingDecision.BUSY
        voip, call = mock.Mock(), mock.Mock()
        started = threading.Event()
        release = threading.Event()

        def slow_reject(_payload, _reason):
            started.set()
            release.wait(timeout=1)

        voip.reject_incoming.side_effect = slow_reject
        router = self._router(arbiter, voip, call)
        router.on_call_incoming({"wx_room_id": "wx-async"})

        self.assertTrue(started.wait(timeout=1))
        self.assertFalse(release.is_set())
        release.set()
        router.wait_for_idle()
        router.shutdown()

    def test_stale_cancel_is_forwarded_with_exact_room_ticket(self):
        arbiter = mock.Mock(current=None)
        voip, call = mock.Mock(), mock.Mock()
        call.has_pending.return_value = False
        router = self._router(arbiter, voip, call)

        router.on_room_cancel({"room_id": "stale-room"})

        arbiter.clear_pending.assert_called_once_with(
            SessionKind.CALL, "stale-room")
        router.shutdown()


class TerminalControllerTests(unittest.TestCase):
    def test_firmware_only_commands_are_listed_and_reported_as_unsupported(self):
        commands = (
            "wifi-change", 'wifi-set "Home WiFi" "test-password"', "wifi-clear", "wificlear",
            "ntp-show", "ntp-set time.example.com", "ntp-reset", "task-diag",
            "voice-config 300", "voice-diag 5", "voice-test self-test", "face-animation off",
            "video-submit show", "audio-trace status", "audio-capture status",
            "camera-snapshot", "video-capture", "downlink-capture", "ota-check", "ota-status",
        )
        terminal = TerminalController(mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock())
        stop_event = threading.Event()
        with redirect_stdout(io.StringIO()) as help_output:
            terminal.execute("help", stop_event)

        help_text = help_output.getvalue()
        self.assertIn("固件命令（模拟器会提示不支持）", help_text)
        for command in commands:
            name = command.split(maxsplit=1)[0]
            self.assertRegex(help_text, rf"(?<![\w-]){name}(?![\w-])")
            for prefix in ("", "ap_cmd "):
                with self.subTest(command=prefix + command):
                    with redirect_stdout(io.StringIO()) as output:
                        terminal.execute(prefix + command, stop_event)
                    self.assertEqual(output.getvalue(), f"[terminal] 模拟器不支持此命令：{name}\n")
        self.assertFalse(stop_event.is_set())

    def test_media_diag_commands_routed_and_listed_in_help(self):
        import media_diag

        self.addCleanup(media_diag.stop_periodic)
        terminal = TerminalController(mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock())
        stop_event = threading.Event()

        with redirect_stdout(io.StringIO()) as help_out:
            terminal.execute("help", stop_event)
        help_text = help_out.getvalue()
        fw_idx = help_text.index("固件命令（模拟器会提示不支持）")
        diag_idx = help_text.index("media-diag show")
        self.assertLess(diag_idx, fw_idx)

        for cmd in ("media-diag show", "ap_cmd media-diag show"):
            with self.subTest(cmd=cmd), redirect_stdout(io.StringIO()) as out:
                terminal.execute(cmd, stop_event)
            text = out.getvalue()
            self.assertIn("[media-diag] ═══ 音视频实时诊断报告", text)
            self.assertIn("摄像头采集", text)
            self.assertIn("视频编码", text)
            self.assertIn("网络发送", text)
            self.assertIn("音频链路", text)

        with redirect_stdout(io.StringIO()) as out:
            terminal.execute("media-diag on 2", stop_event)
        self.assertIn("已开启周期诊断输出（每 2 秒）", out.getvalue())
        self.assertTrue(media_diag.is_periodic_running())

        with redirect_stdout(io.StringIO()) as out:
            terminal.execute("media-diag off", stop_event)
        self.assertIn("已关闭周期诊断输出", out.getvalue())
        self.assertFalse(media_diag.is_periodic_running())

        with redirect_stdout(io.StringIO()) as out:
            terminal.execute("media-diag reset", stop_event)
        self.assertIn("统计计数器已重置", out.getvalue())

    def test_serial_provisioning_preserves_client_id_and_can_clear_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "creds.json")
            terminal = TerminalController(mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock(), creds_file=path)
            stop_event = threading.Event()
            with redirect_stdout(io.StringIO()) as output:
                terminal.execute('tirtc-set new-device "test secret" sdk-client', stop_event)
            self.assertNotIn("test secret", output.getvalue())
            self.assertEqual(load_saved_identity(path), ("new-device", "test secret", "sdk-client", True))
            self.assertTrue(stop_event.is_set())
            self.assertTrue(terminal.restart_requested)

            stop_event = threading.Event()
            with redirect_stdout(io.StringIO()):
                terminal.execute("tirtc-clear", stop_event)
            self.assertEqual(load_saved_identity(path), ("", "", "", True))
            self.assertTrue(stop_event.is_set())

    def test_endpoint_commands_persist_and_reset_override_before_requesting_restart(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch(
                "endpoint_settings.user_data_dir", return_value=Path(directory)):
            terminal = TerminalController(mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock())
            stop_event = threading.Event()
            with redirect_stdout(io.StringIO()) as output:
                terminal.execute("ap_cmd ep-set https://example.com:8443/pre", stop_event)
            self.assertIn("已保存", output.getvalue())
            self.assertEqual(load_endpoint(), "https://example.com:8443/pre")
            self.assertTrue(terminal.restart_requested)
            self.assertTrue(stop_event.is_set())

            reopened = TerminalController(mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock())
            stop_event = threading.Event()
            with redirect_stdout(io.StringIO()) as output:
                reopened.execute("ep-show", stop_event)
                reopened.execute("ep-set https://example.com/pre?x=1", stop_event)
            self.assertIn("https://example.com:8443/pre", output.getvalue())
            self.assertIn("地址无效", output.getvalue())
            self.assertEqual(load_endpoint(), "https://example.com:8443/pre")
            self.assertFalse(stop_event.is_set())

            with redirect_stdout(io.StringIO()):
                reopened.execute("ep-reset", stop_event)
            self.assertEqual(load_endpoint(), "")
            self.assertTrue(stop_event.is_set())

    def test_bk_prefix_preserves_quoted_arguments_and_unknown_command_feedback(self):
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        call.do_list_contacts.return_value = [
            {"remark": "家 人", "device_id": "peer", "type": "device"},
        ]
        terminal = TerminalController(mock.Mock(), voip, ai, call)
        stop_event = threading.Event()

        terminal.execute('ap_cmd device-call "家 人"', stop_event)
        call.do_call.assert_called_once_with("peer", "video")
        with redirect_stdout(io.StringIO()) as output:
            terminal.execute("ap_cmd wifi-typo", stop_event)
        self.assertIn("未知命令", output.getvalue())

    def test_desktop_device_contacts_exclude_wechat_contacts(self):
        with mock.patch("desktop_events.emit") as emit:
            emit_contacts("call", [
                {"type": "device", "device_id": "device-1", "online": False},
                {"type": "voip", "device_id": "openid-1", "wx_open_id": "openid-1"},
            ])

        emit.assert_called_once_with(
            contacts_kind="call",
            contacts=[{"name": "device-1", "target": "device-1", "offline": True}],
        )

    def test_product_call_commands_keep_contact_types_separate(self):
        voip, call = mock.Mock(), mock.Mock()
        terminal = TerminalController(mock.Mock(), voip, mock.Mock(), call)
        caller = {"remark": "家 人", "wx_open_id": "wx-user"}
        voip.list_callers.return_value = [caller]
        call.do_list_contacts.return_value = [caller, {"remark": "家 人", "device_id": "peer", "type": "device"}]
        terminal.execute("wechat-call", threading.Event())
        voip.do_call.assert_called_once()
        self.assertEqual(voip.do_call.call_args.args[0]["wx_open_id"], "wx-user")
        terminal.execute('device-call "家 人"', threading.Event())
        call.do_call.assert_called_once_with("peer", "video")

    def test_command_loop_keeps_reading_while_command_executes(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        terminal = TerminalController(
            coordinator, mock.Mock(), mock.Mock(), mock.Mock())
        stop_event = threading.Event()
        first_started = threading.Event()
        release_first = threading.Event()
        second_read = threading.Event()
        second_executed = threading.Event()
        read_index = 0
        executed = []

        def read_command(_stop_event):
            nonlocal read_index
            read_index += 1
            if read_index == 1:
                return "room\n"
            if read_index == 2:
                self.assertTrue(first_started.wait(timeout=1.0))
                second_read.set()
                return "help\n"
            if read_index == 3:
                self.assertTrue(second_executed.wait(timeout=1.0))
                return "exit\n"
            _stop_event.wait(0.01)
            return None

        def execute(command, _stop_event):
            executed.append(command)
            if command == "room":
                first_started.set()
                self.assertTrue(release_first.wait(timeout=1.0))
            elif command == "help":
                second_executed.set()

        terminal._readline = read_command
        terminal.execute = execute
        output = io.StringIO()
        with redirect_stdout(output):
            command_loop = threading.Thread(
                target=terminal.run_cmd_loop,
                args=(stop_event,),
                daemon=True,
            )
            command_loop.start()
            self.assertTrue(second_read.wait(timeout=1.0))
            self.assertFalse(second_executed.is_set())
            release_first.set()
            self.assertTrue(second_executed.wait(timeout=1.0))
            self.assertTrue(stop_event.wait(timeout=1.0))
            command_loop.join(timeout=1.0)

        self.assertFalse(command_loop.is_alive())
        self.assertEqual(executed, ["room", "help"])
        self.assertIn("新指令已排队", output.getvalue())

    def test_interactive_eof_stops_simulator(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        terminal = TerminalController(
            coordinator, mock.Mock(), mock.Mock(), mock.Mock())
        terminal._readline = mock.Mock(return_value="")
        stop_event = threading.Event()
        stdin = mock.Mock()
        stdin.isatty.return_value = True

        with mock.patch.object(sys, "stdin", stdin):
            with redirect_stdout(io.StringIO()) as output:
                terminal.run_cmd_loop(stop_event)

        self.assertTrue(stop_event.is_set())
        self.assertIn("终端输入已结束", output.getvalue())

    def test_noninteractive_eof_only_disables_command_input(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        terminal = TerminalController(
            coordinator, mock.Mock(), mock.Mock(), mock.Mock())
        terminal._readline = mock.Mock(return_value="")
        stop_event = threading.Event()
        stdin = mock.Mock()
        stdin.isatty.return_value = False

        with mock.patch.object(sys, "stdin", stdin):
            with redirect_stdout(io.StringIO()):
                terminal.run_cmd_loop(stop_event)

        self.assertFalse(stop_event.is_set())

    def test_windows_empty_enter_does_not_stop_command_input(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        terminal = TerminalController(
            coordinator, mock.Mock(), mock.Mock(), mock.Mock())
        stop_event = threading.Event()
        commands = mock.Mock()
        console = mock.Mock()
        console.kbhit.return_value = True
        console.getwch.side_effect = list("\rhelp\rexit\r")
        stdin = mock.Mock()
        stdin.isatty.return_value = True

        with mock.patch("session_router.os.name", "nt"):
            with mock.patch.dict(sys.modules, {"msvcrt": console}):
                with mock.patch.object(sys, "stdin", stdin):
                    with redirect_stdout(io.StringIO()) as output:
                        terminal._read_commands_until_stopped(
                            stop_event, commands)

        self.assertTrue(stop_event.is_set())
        commands.put_nowait.assert_called_once_with("help")
        self.assertNotIn("终端输入已结束", output.getvalue())

    def test_exit_only_signals_runtime_owner(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        terminal = TerminalController(
            coordinator, mock.Mock(), mock.Mock(), mock.Mock())
        stop_event = threading.Event()

        terminal.execute("exit", stop_event)

        self.assertTrue(stop_event.is_set())
        coordinator.shutdown.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX stdin implementation")
    def test_readline_preserves_multiple_commands_from_one_os_read(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        terminal = TerminalController(
            coordinator, mock.Mock(), mock.Mock(), mock.Mock())
        read_fd, write_fd = os.pipe()
        stdin = io.TextIOWrapper(
            os.fdopen(read_fd, "rb", buffering=0), encoding="utf-8")
        self.addCleanup(stdin.close)
        self.addCleanup(os.close, write_fd)
        os.write(write_fd, "help\nct remark peer-1 客厅\n".encode())

        with mock.patch.object(sys, "stdin", stdin):
            self.assertEqual(terminal._readline(threading.Event()), "help\n")
            self.assertEqual(
                terminal._readline(threading.Event()),
                "ct remark peer-1 客厅\n",
            )

    @unittest.skipIf(os.name == "nt", "POSIX stdin implementation")
    def test_readline_preserves_partial_command_until_newline(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        terminal = TerminalController(
            coordinator, mock.Mock(), mock.Mock(), mock.Mock())
        read_fd, write_fd = os.pipe()
        stdin = io.TextIOWrapper(
            os.fdopen(read_fd, "rb", buffering=0), encoding="utf-8")
        self.addCleanup(stdin.close)
        self.addCleanup(os.close, write_fd)

        with mock.patch.object(sys, "stdin", stdin):
            os.write(write_fd, "ct remark peer-1 客".encode())
            self.assertIsNone(terminal._readline(threading.Event()))
            os.write(write_fd, "厅\n".encode())
            self.assertEqual(
                terminal._readline(threading.Event()),
                "ct remark peer-1 客厅\n",
            )

    def test_contact_add_sends_contact_request(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("ct add dev-peer", mock.Mock())
        call.do_add_contact.assert_called_once_with("dev-peer")

    def test_contact_accept_accepts_contact_request(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("ct accept dev-peer", mock.Mock())
        call.do_respond_contact.assert_called_once_with("dev-peer", True)

    def test_contact_reject_rejects_contact_request(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("ct reject dev-peer", mock.Mock())
        call.do_respond_contact.assert_called_once_with("dev-peer", False)

    def test_contact_del_deletes_manual_contact(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("ct del dev-peer", mock.Mock())
        call.do_delete_contact.assert_called_once_with("dev-peer")

    def test_contact_remark_preserves_spaces(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("ct remark dev-peer 客厅 的 设备", mock.Mock())
        call.do_remark.assert_called_once_with("dev-peer", "客厅 的 设备")

    def test_contact_remark_can_be_cleared(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("ct remark dev-peer", mock.Mock())
        call.do_remark.assert_called_once_with("dev-peer", "")

    def test_contact_pending_lists_contact_requests(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("ct pending", mock.Mock())
        call.do_list_pending_contacts.assert_called_once_with()

    def test_old_contact_commands_are_not_supported(self):
        commands = (
            "contacts",
            "pending",
            "addcontact dev-peer",
            "acceptcontact dev-peer",
            "rejectcontact dev-peer",
            "respond dev-peer accept",
            "delcontact dev-peer",
            "remark dev-peer old-name",
        )
        for command in commands:
            with self.subTest(command=command):
                coordinator = mock.Mock(current=SessionKind.STREAM)
                voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
                terminal = TerminalController(coordinator, voip, ai, call)
                with redirect_stdout(io.StringIO()) as output:
                    terminal.execute(command, mock.Mock())
                self.assertIn("未知命令", output.getvalue())
                self.assertEqual(call.method_calls, [])

    def test_wxcall_then_plain_index_dials(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.list_callers.return_value = [{"wx_open_id": "openid-1"}]
        call.get_cached_contacts.return_value = []
        call.has_pending.return_value = False
        call.is_outgoing.return_value = False
        terminal = TerminalController(coordinator, voip, ai, call)
        with redirect_stdout(io.StringIO()):
            terminal.execute("wxcall", mock.Mock())
        terminal.execute("0", mock.Mock())
        voip.do_call.assert_called_once_with({"wx_open_id": "openid-1"}, "video")

    def test_audio_only_default_dials_audio(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.list_callers.return_value = [{"wx_open_id": "openid-1"}]
        call.get_cached_contacts.return_value = []
        terminal = TerminalController(
            coordinator, voip, ai, call, video_capable=False)

        terminal.execute("wxcall 0", mock.Mock())

        voip.do_call.assert_called_once_with(
            {"wx_open_id": "openid-1"}, "audio")

    def test_audio_only_rejects_explicit_video(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(
            coordinator, voip, ai, call, video_capable=False)

        with redirect_stdout(io.StringIO()) as output, mock.patch("session_router.emit") as feedback:
            terminal.execute("call peer-device video", mock.Mock())

        self.assertIn("未配置上行视频文件", output.getvalue())
        feedback.assert_called_once_with(call_error="video_unavailable")
        voip.do_call.assert_not_called()
        call.do_call.assert_not_called()

    def test_invalid_call_type_is_not_silently_treated_as_video(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)

        with redirect_stdout(io.StringIO()) as output:
            terminal.execute("call peer-device voice", mock.Mock())

        self.assertIn("仅支持 video 或 audio", output.getvalue())
        voip.do_call.assert_not_called()
        call.do_call.assert_not_called()

    def test_wxcall_selection_is_cleared_by_other_command(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.list_callers.return_value = [{"wx_open_id": "openid-1"}]
        call.get_cached_contacts.return_value = []
        terminal = TerminalController(coordinator, voip, ai, call)
        with redirect_stdout(io.StringIO()):
            terminal.execute("wxcall", mock.Mock())
        terminal.execute("help", mock.Mock())
        self.assertIsNone(terminal._pending_selection)

    def test_wxcall_selection_supports_audio(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.list_callers.return_value = [{"wx_open_id": "openid-1"}]
        call.get_cached_contacts.return_value = []
        call.has_pending.return_value = False
        call.is_outgoing.return_value = False
        terminal = TerminalController(coordinator, voip, ai, call)
        with redirect_stdout(io.StringIO()):
            terminal.execute("wxcall", mock.Mock())
        terminal.execute("0 audio", mock.Mock())
        voip.do_call.assert_called_once_with({"wx_open_id": "openid-1"}, "audio")

    def test_call_selection_routes_device_contact(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        call.do_list_contacts.return_value = [{"device_id": "dev-1", "type": "device"}]
        call.get_cached_contacts.return_value = [{"device_id": "dev-1", "type": "device"}]
        voip.has_pending.return_value = False
        voip.is_outgoing.return_value = False
        terminal = TerminalController(coordinator, voip, ai, call)
        with redirect_stdout(io.StringIO()):
            terminal.execute("call", mock.Mock())
        terminal.execute("0 audio", mock.Mock())
        call.do_call.assert_called_once_with("dev-1", "audio")
        voip.do_call.assert_not_called()

    def test_call_selection_routes_voip_contact(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        call.do_list_contacts.return_value = [{
            "type": "voip", "wx_open_id": "openid-1", "wx_app_id": "app-1", "wx_model_id": "model-1"
        }]
        call.get_cached_contacts.return_value = [{
            "type": "voip", "wx_open_id": "openid-1", "wx_app_id": "app-1", "wx_model_id": "model-1"
        }]
        call.has_pending.return_value = False
        call.is_outgoing.return_value = False
        terminal = TerminalController(coordinator, voip, ai, call)
        with redirect_stdout(io.StringIO()):
            terminal.execute("call", mock.Mock())
        terminal.execute("0", mock.Mock())
        voip.do_call.assert_called_once_with({
            "wx_open_id": "openid-1", "wx_app_id": "app-1", "wx_model_id": "model-1"
        }, "video")

    def test_call_openid_routes_to_wxcall(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        call.get_cached_contacts.return_value = []
        voip.list_callers.return_value = [{"wx_open_id": "openid-1", "wx_app_id": "app-1", "wx_model_id": "model-1"}]
        call.has_pending.return_value = False
        call.is_outgoing.return_value = False
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("call openid-1 audio", mock.Mock())
        voip.do_call.assert_called_once_with(
            {"wx_open_id": "openid-1", "wx_app_id": "app-1", "wx_model_id": "model-1"},
            "audio",
        )
        call.do_call.assert_not_called()

    def test_wxcall_delegates_conflict_check_to_session_state(self):
        coordinator = mock.Mock(current=None)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.list_callers.return_value = [{"wx_open_id": "openid-1"}]
        call.has_pending.return_value = False
        call.is_outgoing.return_value = True
        terminal = TerminalController(coordinator, voip, ai, call)

        with redirect_stdout(io.StringIO()):
            terminal.execute("wxcall 0", mock.Mock())

        voip.do_call.assert_called_once_with(
            {"wx_open_id": "openid-1"}, "video")

    def test_accept_routes_to_voip_pending(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        coordinator.has_pending.side_effect = (
            lambda kind: kind == SessionKind.VOIP)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.has_pending.return_value = True
        call.has_pending.return_value = False
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("accept", mock.Mock())
        voip.accept.assert_called_once_with()
        call.do_accept.assert_not_called()

    def test_accept_alias_routes_to_voip_pending(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        coordinator.has_pending.side_effect = (
            lambda kind: kind == SessionKind.VOIP)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.has_pending.return_value = True
        call.has_pending.return_value = False
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("a", mock.Mock())
        voip.accept.assert_called_once_with()
        call.do_accept.assert_not_called()

    def test_accept_routes_to_call_pending(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        coordinator.has_pending.side_effect = (
            lambda kind: kind == SessionKind.CALL)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.has_pending.return_value = False
        call.has_pending.return_value = True
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("accept", mock.Mock())
        call.do_accept.assert_called_once_with()
        voip.accept.assert_not_called()

    def test_cancel_routes_to_voip(self):
        coordinator = mock.Mock(current=SessionKind.VOIP)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.is_outgoing.return_value = False
        call.is_outgoing.return_value = False
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("cancel", mock.Mock())
        voip.cancel.assert_called_once_with()
        call.do_cancel.assert_not_called()

    def test_cancel_without_outgoing_prints_message(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.is_outgoing.return_value = False
        call.is_outgoing.return_value = False
        terminal = TerminalController(coordinator, voip, ai, call)

        with redirect_stdout(io.StringIO()) as output:
            terminal.execute("cancel", mock.Mock())

        self.assertIn("当前没有可取消的外呼", output.getvalue())
        voip.cancel.assert_not_called()
        call.do_cancel.assert_not_called()

    def test_wxcall_list_is_printed_in_highlighted_box(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.list_callers.return_value = [{
            "remark": "家人",
            "wx_open_id": "openid-full-value",
        }]
        terminal = TerminalController(coordinator, voip, ai, call)

        with redirect_stdout(io.StringIO()) as output:
            terminal.execute("wxcall", mock.Mock())

        rendered = output.getvalue()
        self.assertIn("\033[1;33m[contacts] ╔═ 微信联系人列表（共 1 条）", rendered)
        self.assertIn("[0] remark=家人", rendered)
        self.assertIn("wx_open_id=openid-full-value", rendered)
        self.assertIn("╚", rendered)

    def test_hangup_targets_only_active_session(self):
        coordinator = mock.Mock(current=SessionKind.AI)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("hangup", mock.Mock())
        ai.hangup.assert_called_once_with()
        voip.hangup.assert_not_called()
        call.do_hangup.assert_not_called()

    def test_hangup_targets_recovered_call_room_while_stream_is_active(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        call.has_room.return_value = True
        terminal = TerminalController(coordinator, voip, ai, call)

        terminal.execute("hangup", mock.Mock())

        call.do_hangup.assert_called_once_with()
        voip.hangup.assert_not_called()
        ai.hangup.assert_not_called()

    def test_reject_alias_routes_to_voip_pending(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        coordinator.has_pending.side_effect = (
            lambda kind: kind == SessionKind.VOIP)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        voip.has_pending.return_value = True
        call.has_pending.return_value = False
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("r", mock.Mock())
        voip.reject.assert_called_once()
        call.do_reject.assert_not_called()

    def test_hangup_alias_targets_only_active_session(self):
        coordinator = mock.Mock(current=SessionKind.AI)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)
        terminal.execute("h", mock.Mock())
        ai.hangup.assert_called_once_with()
        voip.hangup.assert_not_called()
        call.do_hangup.assert_not_called()

    def test_quit_alias_exits_cleanly_and_is_listed_in_help(self):
        coordinator = mock.Mock(current=SessionKind.STREAM)
        voip, ai, call = mock.Mock(), mock.Mock(), mock.Mock()
        terminal = TerminalController(coordinator, voip, ai, call)

        self.assertTrue(TerminalController._is_exit_command("quit"))
        self.assertTrue(TerminalController._is_exit_command("QUIT"))

        stop_event = threading.Event()
        with redirect_stdout(io.StringIO()) as out:
            terminal.execute("quit", stop_event)
        self.assertTrue(stop_event.is_set())
        self.assertEqual(out.getvalue(), "")

        loop_stop = threading.Event()
        terminal._readline = mock.Mock(side_effect=["quit\n", ""])
        with redirect_stdout(io.StringIO()) as loop_out:
            terminal.run_cmd_loop(loop_stop)
        self.assertTrue(loop_stop.is_set())
        self.assertIn("quit", loop_out.getvalue())
        self.assertNotIn("未知命令", loop_out.getvalue())

        # Verify Windows interactive console (msvcrt) also exits cleanly on "quit".
        win_terminal = TerminalController(coordinator, voip, ai, call)
        win_stop = threading.Event()
        console = mock.Mock()
        console.kbhit.return_value = True
        console.getwch.side_effect = list("quit\r")
        stdin = mock.Mock()
        stdin.isatty.return_value = True
        with mock.patch("session_router.os.name", "nt"), \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.dict(sys.modules, {"msvcrt": console}), \
                mock.patch.object(sys, "stdin", stdin), \
                redirect_stdout(io.StringIO()) as win_out:
            win_terminal.run_cmd_loop(win_stop)
        self.assertTrue(win_stop.is_set())
        self.assertNotIn("未知命令", win_out.getvalue())


if __name__ == "__main__":
    unittest.main()
