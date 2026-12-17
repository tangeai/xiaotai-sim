"""Tests for the embedded xiaotai Lua host, full host.* contract, and DeviceScreen integration."""

import ctypes
import gc
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import lua_runtime as lr
from app_paths import xiaotai_source_root


XIAOTAI_ROOT = xiaotai_source_root()
HAS_XIAOTAI = (XIAOTAI_ROOT / "product" / "src" / "xiaotai_lua_app.c").is_file()


FULL_CONTRACT_SCRIPT = """
local last_ai, last_phase, last_contacts, last_wire, last_key = -1, -1, 0, -1, 0
return function()
  local api, w, h, _, _, _, _, caps = host.env()
  local ms, tx, ty, online, remote, epoch, guest, can_send, seed, role = host.input()
  local gesture, ptr, px, py, key, lifecycle, pevent, eval = host.event()
  local phase, invite, sess, mic, intent, consent, receipt, status = host.rtc.state()
  local count = host.rtc.contacts() or 0
  local ai = host.ai.state() or -1
  if key and key > 0 then last_key = key end
  if remote ~= nil then last_wire = remote end
  last_ai = ai
  last_phase = phase or -1
  last_contacts = count
  if intent and intent > 0 then
    host.request(intent, consent)
  end
  if online and can_send then
    host.send(0x123456)
  end
  host.store(1, last_phase)
  host.store(2, last_ai)
  host.store(3, last_contacts)
  host.store(4, last_wire >= 0 and last_wire or last_key)
  host.rect(0, 0, w, h, 0x102030)
  host.text(4, 4, 0xffffff, "ok")
end
"""


class LuaWireProtocolTests(unittest.TestCase):
    def test_send_and_receive_xam1_over_rtc_call(self):
        import rtc_call

        sent = []

        def fake_send_cmd(hconn, cmdw, buf, length):
            raw = ctypes.string_at(buf, length)
            sent.append((hconn.value, cmdw, raw))
            return 0

        emitted = []
        with patch.object(rtc_call, "_session_state", "IN_CALL"), \
                patch.object(rtc_call, "_active_hconn", 0x1234), \
                patch.object(rtc_call.sdk, "TiRtcSendCommand", side_effect=fake_send_cmd), \
                patch.object(rtc_call, "emit", side_effect=lambda **kw: emitted.append(kw)):
            ok = rtc_call.send_script_message("aquarm", 0x40123456)
            self.assertTrue(ok)
            self.assertEqual(len(sent), 1)
            hval, cmdw, payload = sent[0]
            self.assertEqual(hval, 0x1234)
            self.assertEqual(cmdw, rtc_call.AQUA_SCRIPT_COMMAND)
            self.assertEqual(len(payload), 14)
            self.assertEqual(payload[:4], b"XAM1")
            self.assertEqual(payload[4:10], b"aquarm")

            rtc_call._process_script_wire_after_callback(0x1234, payload)
            self.assertEqual(emitted, [{"lua_wire": {"app_id": "aquarm", "value": 0x40123456}}])

    def test_lua_contacts_command_emits_call_contacts(self):
        import threading
        import session_router

        call = Mock()
        contacts = [{"device_id": "DEV002", "remark": "m5", "online": True, "type": "device"}]
        call.do_list_contacts.return_value = contacts
        controller = session_router.TerminalController(Mock(), Mock(), Mock(), call)

        emitted = []
        with patch.object(session_router, "emit_contacts", side_effect=lambda kind, items: emitted.append((kind, items))):
            controller.execute("lua-contacts", threading.Event())

        call.do_list_contacts.assert_called_once_with()
        self.assertEqual(emitted, [("call", contacts)])


@unittest.skipUnless(
    importlib.util.find_spec("PySide6"),
    "PySide6 is required for LuaScreenHost tests",
)
class LuaScreenHostCallRoleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtGui import QGuiApplication

        cls._env = patch.dict("os.environ", {"QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"})
        cls._env.start()
        cls.app = QGuiApplication.instance() or QGuiApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    @classmethod
    def tearDownClass(cls):
        cls._env.stop()

    def test_standard_device_call_sets_role_without_legacy_guest_flag(self):
        from lua_screen_host import LuaFrameProvider, LuaScreenHost

        step_calls = []

        class FakeFrame:
            send = 0
            message = -1
            request_ticket = 0
            request_action = 0
            rect_count = 0
            text_count = 0
            rects = ()
            texts = ()

        class FakeApp:
            app_id = "aquarm"
            is_scene2d = False
            saved = [0, 0, 0, 0]

            def step(self, elapsed_ms, event=None, **kwargs):
                step_calls.append(kwargs)
                return FakeFrame()

            def close(self):
                pass

        host = LuaScreenHost(
            frame_provider=LuaFrameProvider(),
            on_state=lambda **_: None,
            on_log=lambda _: None,
            on_execute_action=lambda _a, _t: True,
            on_send_wire=lambda _id, _val: None,
            on_refresh_contacts=lambda: None,
        )
        self.addCleanup(host.dispose)
        host._app = FakeApp()

        # Caller (guest role) in active device call: guest must stay False so aquarium
        # uses standard_call_role=STANDARD_ROLE_GUEST instead of waiting for legacy kind=1.
        host.update_device_state(
            online=True, owner="call", pending="", ringing="",
            call_role="guest", call_connected=True, ai_state=0,
            muted=False, has_video=False, contacts=[],
        )
        host._step_once(33)
        self.assertFalse(step_calls[-1]["guest"])
        self.assertEqual(step_calls[-1]["standard_call_role"], lr.STANDARD_ROLE_GUEST)
        self.assertGreater(step_calls[-1]["generation"], 0)
        self.assertTrue(step_calls[-1]["can_send"])

        # Callee (host role) in active device call
        host.update_device_state(
            online=True, owner="call", pending="", ringing="",
            call_role="host", call_connected=True, ai_state=0,
            muted=False, has_video=False, contacts=[],
        )
        host._step_once(66)
        self.assertFalse(step_calls[-1]["guest"])
        self.assertEqual(step_calls[-1]["standard_call_role"], lr.STANDARD_ROLE_HOST)

        # Connecting (not yet IN_CALL): standard_call_role stays NONE
        host.update_device_state(
            online=True, owner="call", pending="", ringing="",
            call_role="guest", call_connected=False, ai_state=0,
            muted=False, has_video=False, contacts=[],
        )
        host._step_once(99)
        self.assertFalse(step_calls[-1]["guest"])
        self.assertEqual(step_calls[-1]["standard_call_role"], lr.STANDARD_ROLE_NONE)
        self.assertEqual(step_calls[-1]["generation"], 0)


@unittest.skipUnless(HAS_XIAOTAI, "xiaotai source checkout is required to compile Lua host")
class LuaRuntimeContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="xiaotai-lua-test-")
        cls.cache = Path(cls._tmp.name)
        cls.host = lr.build_host(XIAOTAI_ROOT, cls.cache)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_bundled_host_runs_without_source_or_compiler(self):
        with tempfile.TemporaryDirectory() as bundle_tmp:
            lua_dir = Path(bundle_tmp) / "lua"
            lua_dir.mkdir()
            bundled_lib = lua_dir / f"lua-host{lr.shared_library_extension()}"
            shutil.copyfile(self.host.path, bundled_lib)
            business, spk1 = lr.prepare_aquarium_assets(XIAOTAI_ROOT, self.cache)
            shutil.copyfile(business, lua_dir / "aquarium_business.lua")
            shutil.copyfile(spk1, lua_dir / "aquarium.spk1")
            with patch.object(lr, "bundled_lua_dir", return_value=lua_dir):
                host = lr.load_host(Path(bundle_tmp) / "unused-cache", xiaotai_root=None)
                b_path, s_path = lr.bundled_aquarium_assets()
                app = host.open_scene2d(b_path, s_path, scene_seed=42)
                try:
                    app.step(0)
                    pixels = app.rgb565_bytes()
                    self.assertEqual(len(pixels), lr.WIDTH * lr.HEIGHT * 2)
                    self.assertTrue(any(pixels))
                finally:
                    app.close()

    def test_full_host_contract_ai_call_visit_contacts_wire(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "contract.lua"
            script.write_text(FULL_CONTRACT_SCRIPT, encoding="utf-8")
            app = self.host.open(script)
            try:
                caps = lr.SCRIPT_HOST_PERMISSION_MASK
                # 1. Start frame with contacts and AI idle
                frame = app.step(
                    0, authorized=True, capabilities=caps,
                    contacts=["Alice", "Bob"], ai_state=lr.AI_STATE_IDLE,
                    phase=lr.PHASE_HOME, lifecycle=lr.SCRIPT_START,
                )
                self.assertEqual(frame.saved[0], lr.PHASE_HOME)
                self.assertEqual(frame.saved[1], lr.AI_STATE_IDLE)
                self.assertEqual(frame.saved[2], 2)
                self.assertGreater(frame.rect_count, 0)
                self.assertEqual(frame.text_count, 1)

                # 2. Trusted AI_START request
                frame = app.step(
                    33, authorized=True, capabilities=caps,
                    contacts=["Alice", "Bob"], ai_state=lr.AI_STATE_IDLE,
                    phase=lr.PHASE_HOME, intent=lr.ACTION_AI_START, consent=10,
                )
                self.assertEqual(frame.request_action, lr.ACTION_AI_START)
                self.assertEqual(frame.request_handle, 10)
                self.assertEqual(frame.request_ticket, 1)

                # 3. AI active + key click
                frame = app.step(
                    66, authorized=True, capabilities=caps,
                    ai_state=lr.AI_STATE_ACTIVE, key=1,
                    receipt=1, receipt_status=0,
                )
                self.assertEqual(frame.saved[1], lr.AI_STATE_ACTIVE)
                self.assertEqual(frame.saved[3], 1)

                # 4. Incoming visit approval -> ACCEPT
                frame = app.step(
                    100, authorized=True, capabilities=caps,
                    phase=lr.PHASE_PENDING, invite=21,
                    intent=lr.ACTION_ACCEPT, consent=21,
                )
                self.assertEqual(frame.saved[0], lr.PHASE_PENDING)
                self.assertEqual(frame.request_action, lr.ACTION_ACCEPT)
                self.assertEqual(frame.request_handle, 21)

                # 5. Active call wire send & receive
                frame = app.step(
                    133, authorized=True, capabilities=caps,
                    phase=lr.PHASE_ACTIVE, session=30, generation=30,
                    remote=98765, has_remote=True, can_send=True,
                )
                self.assertEqual(frame.saved[0], lr.PHASE_ACTIVE)
                self.assertEqual(frame.saved[3], 98765)
                self.assertEqual(frame.send, 1)
                self.assertEqual(frame.message, 0x123456)

                # 6. Exit lifecycle suppresses side effects
                frame = app.step(
                    166, authorized=True, capabilities=caps,
                    lifecycle=lr.SCRIPT_EXIT,
                )
                self.assertEqual(frame.rect_count, 0)
                self.assertEqual(frame.send, 0)
            finally:
                app.close()

    def test_error_script_raises_script_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "broken.lua"
            bad.write_text("return function() error('boom') end", encoding="utf-8")
            app = self.host.open(bad)
            try:
                with self.assertRaises(lr.ScriptError):
                    app.step(0)
            finally:
                app.close()


@unittest.skipUnless(
    HAS_XIAOTAI and importlib.util.find_spec("PySide6"),
    "xiaotai source checkout and PySide6 are required for DeviceScreen Lua tests",
)
class QtLuaDeviceScreenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtGui import QGuiApplication

        cls._env = patch.dict("os.environ", {"QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"})
        cls._env.start()
        cls.app = QGuiApplication.instance() or QGuiApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        cls._cache_tmp = tempfile.TemporaryDirectory(prefix="xiaotai-lua-qt-cache-")
        cls.cache = Path(cls._cache_tmp.name)
        cls.host = lr.build_host(XIAOTAI_ROOT, cls.cache)

    @classmethod
    def tearDownClass(cls):
        cls._cache_tmp.cleanup()
        cls._env.stop()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="xiaotai-lua-qt-")
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name)
        p = patch("desktop_ui.user_data_dir", return_value=self.data_dir)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        from PySide6.QtCore import QCoreApplication, QEvent

        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()

    def _wait_until(self, condition, timeout_s=4.0):
        from PySide6.QtTest import QTest

        deadline = __import__("time").monotonic() + timeout_s
        while __import__("time").monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            QTest.qWait(15)
        self.fail("Timed out waiting for Qt condition")

    def test_unbound_aquarium_blocks_error_and_device_actions_in_device_screen(self):
        from PySide6.QtCore import QSettings, QUrl
        import desktop_ui

        settings = QSettings(str(self.data_dir / "lua.ini"), QSettings.Format.IniFormat)
        controller = desktop_ui.DeviceController([], "zh")
        controller._lua_host._settings = settings
        controller._lua_host._host = self.host
        controller._lua_host._host_root = XIAOTAI_ROOT.resolve()
        controller._settings.setValue("lua/sourceRoot", str(XIAOTAI_ROOT))
        sent_commands = []
        controller._write = lambda cmd: (sent_commands.append(cmd), True)[1]

        engine = desktop_ui._open_window(controller)
        self.addCleanup(controller.dispose)
        window = engine.rootObjects()[0]
        def cleanup_qml():
            window.close()
            del engine.rootObjects()[0]
            engine.clearComponentCache()
        self.addCleanup(cleanup_qml)

        # 1. Unbound device opens Aquarium on left DeviceScreen, taps palette & feeds, exits, reopens
        controller._event({"binding": "001234", "binding_expires_at": __import__("time").time() + 60})
        controller.openAquarium()
        self._wait_until(lambda: controller.state["luaRunning"] and bool(controller.state["luaFrame"]))
        # Switch palette at top-left (10, 10)
        controller.luaPointer(lr.SCRIPT_TOUCH_DOWN, 10, 10)
        controller.luaPointer(lr.SCRIPT_TOUCH_UP, 10, 10)
        self._wait_until(lambda: list(controller._lua_host._app.saved)[2] == 1)
        controller.closeLuaApp()
        self._wait_until(lambda: not controller.state["luaRunning"])
        # Reopen -> saved palette persists
        controller.openAquarium()
        self._wait_until(lambda: controller.state["luaRunning"] and bool(controller.state["luaFrame"]))
        self.assertEqual(list(controller._lua_host._app.saved)[2], 1)

        # 2. Switch to blocks.lua directly
        blocks = XIAOTAI_ROOT / "product" / "lua_apps" / "blocks.lua"
        controller.openLuaApp(QUrl.fromLocalFile(str(blocks)))
        self._wait_until(lambda: controller.state["luaAppName"] == "blocks.lua" and bool(controller.state["luaFrame"]))

        # 3. Open broken script -> visible error, DeviceScreen remains usable
        broken = self.data_dir / "bad.lua"
        broken.write_text("return function() error('bad script') end", encoding="utf-8")
        controller.openLuaApp(QUrl.fromLocalFile(str(broken)))
        self._wait_until(lambda: not controller.state["luaRunning"] and "bad.lua" in controller.state["luaError"])
        controller.dismissLuaError()
        self._wait_until(lambda: controller.state["luaError"] == "")

        # 4. Online device with full contract script: AI start/stop, invite, accept, reject, wire send
        contract = self.data_dir / "contract.lua"
        contract.write_text(FULL_CONTRACT_SCRIPT, encoding="utf-8")
        controller._event({"online": True})
        controller._event({"contacts_kind": "call", "contacts": [{"name": "Buddy", "target": "DEV002", "offline": False}]})
        controller.openLuaApp(QUrl.fromLocalFile(str(contract)))
        self._wait_until(lambda: controller.state["luaRunning"] and bool(controller.state["luaFrame"]))

        # AI start via Lua host.request
        controller.luaToggleAi()
        self._wait_until(lambda: "ai-start" in sent_commands)
        controller._event({"session": ["", "ai"], "ai_state": lr.AI_STATE_ACTIVE})
        self._wait_until(lambda: list(controller._lua_host._app.saved)[1] == lr.AI_STATE_ACTIVE)
        controller.luaToggleAi()
        self._wait_until(lambda: "ai-stop" in sent_commands)
        controller._event({"session": ["", ""], "ai_state": lr.AI_STATE_IDLE})

        # Outgoing device invite via Lua host.request
        controller.luaAction(lr.ACTION_INVITE, "DEV002")
        self._wait_until(lambda: "call DEV002 audio" in sent_commands)

        # Incoming visit -> ACCEPT -> active call -> XAM1 wire send & receive
        controller._event({"session": ["call", ""], "ringing": "incoming", "caller_name": "Buddy"})
        self._wait_until(lambda: controller._lua_host._phase == lr.PHASE_PENDING)
        controller.luaAction(lr.ACTION_ACCEPT, "")
        self._wait_until(lambda: "call-answer" in sent_commands)

        controller._event({
            "session": ["", "call"], "ringing": "", "call_role": "host", "call_connected": True,
        })
        controller._event({"lua_wire": {"app_id": "", "value": 424242}})
        self._wait_until(lambda: any(cmd.startswith("lua-send ") for cmd in sent_commands))
        self._wait_until(lambda: list(controller._lua_host._app.saved)[3] == 424242)

        # Incoming visit -> REJECT
        controller._event({"session": ["call", ""], "ringing": "incoming", "caller_name": "Buddy"})
        self._wait_until(lambda: controller._lua_host._phase == lr.PHASE_PENDING)
        controller.luaAction(lr.ACTION_REJECT, "")
        self._wait_until(lambda: "reject" in sent_commands)

        self.assertFalse(window.grabWindow().isNull())
        controller.closeLuaApp()
        self._wait_until(lambda: not controller.state["luaRunning"])


if __name__ == "__main__":
    unittest.main()
