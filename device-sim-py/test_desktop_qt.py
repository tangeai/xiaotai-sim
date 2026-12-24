"""Exercise Qt Quick controls and worker events without a device or display server."""

import gc
import importlib.util
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch


WORKER = """
import json
import sys
import time

def emit(**data):
    print('@xiaotai-ui ' + json.dumps(data), flush=True)

if sys.argv[1] == 'rebinding':
    emit(binding='001234', binding_expires_at=time.time() + 60)
else:
    emit(online=True)
if sys.argv[1] == 'codec':
    emit(media={'audio':'audio.g711a','video':'video.h264','voip_up_video_format':sys.argv[2]})

for line in sys.stdin:
    command = line.strip()
    print(command, flush=True)
    if command == 'wxcall':
        emit(contacts_kind='wxcall', contacts=[{'name':'Test contact','target':'test-target'}])
    if command == 'room create':
        emit(room_result={'operation':'create','room_code':'004321'})
    if command == 'test-incoming':
        emit(session=['call',''], ringing='incoming', caller_name='Test caller')
    if command == 'call-answer':
        emit(session=['','call'], ringing='')
    if command == 'test-outgoing':
        emit(session=['','call'], ringing='outgoing')
    if command == 'test-offline':
        emit(call_error='offline')
        emit(session=['',''], ringing='')
    if command == 'test-video-unavailable':
        emit(call_error='video_unavailable')
    if command == 'call-hangup':
        emit(session=['',''], ringing='')
    if command == 'test-unbind':
        emit(rebind=True)
        break
    if command == 'exit':
        break
"""

CAPTION_WORKER = """
import importlib
import json
import sys
from types import ModuleType

from desktop_events import emit
import rtc_ai_session

# The test drives captions in both backends without opening any audio devices.
if sys.argv[1] == "rtc_ai_hw":
    sys.modules["sounddevice"] = ModuleType("sounddevice")
backend = importlib.import_module(sys.argv[1])
rtc_ai_session.rtc_ai = backend
rtc_ai_session.AiCallState("https://ai.example.test", "test-device", "test-token", "")
backend._active_hconn = 42
backend._session_state = "IN_CALL"
emit(online=True)
for line in sys.stdin:
    command = line.strip()
    if command == "show-ai":
        emit(session=["", "ai"])
    elif command == "end":
        emit(session=["", ""])
    else:
        backend._handle_ai_message(42, {"method": "caption", "params": json.loads(line)})
"""


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "PySide6 is required for the desktop")
class QtDesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtGui import QGuiApplication

        environment = patch.dict("os.environ", {"QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"})
        environment.start()
        cls.addClassCleanup(environment.stop)
        cls.app = QGuiApplication.instance() or QGuiApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        data_dir = patch("desktop_ui.user_data_dir", return_value=self.data_dir)
        data_dir.start()
        self.addCleanup(data_dir.stop)

    def tearDown(self):
        from PySide6.QtCore import QCoreApplication, QEvent

        # Drain each window's deferred deletions before Qt processes the next test's worker events.
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()

    def test_linux_without_a_display_does_not_start_qt(self):
        from desktop_ui import DesktopUnavailable, launch

        with patch("desktop_ui.sys.platform", "linux"), patch.dict("os.environ", {}, clear=True), \
                patch("desktop_ui._probe_linux_qt_platform") as probe, \
                patch("desktop_ui.QGuiApplication") as app, self.assertRaises(DesktopUnavailable):
            launch([])
        probe.assert_not_called()
        app.assert_not_called()

    def test_linux_qt_probe_failure_raises_runtime_error_without_starting_qt(self):
        import subprocess
        from types import SimpleNamespace
        from desktop_ui import DesktopUnavailable, launch

        failed_proc = SimpleNamespace(
            returncode=-6,
            stderr=(
                b"qt.qpa.plugin: From 6.5.0, xcb-cursor0 or libxcb-cursor0 is needed to load the Qt xcb platform plugin.\n"
                b'qt.qpa.plugin: Could not load the Qt platform plugin "xcb" in "" even though it was found.\n'
            ),
        )
        with patch("desktop_ui.sys.platform", "linux"), \
                patch.dict("os.environ", {"DISPLAY": ":99", "LANG": "en_US.UTF-8"}, clear=True), \
                patch("desktop_ui._probe_linux_qt_platform", return_value=failed_proc) as probe, \
                patch("desktop_ui.QGuiApplication") as app, \
                self.assertRaises(RuntimeError) as raised:
            launch([])
        probe.assert_called_once()
        app.assert_not_called()
        self.assertIsInstance(raised.exception, DesktopUnavailable)
        self.assertIn("libxcb-cursor0", str(raised.exception))
        self.assertIn("SIGABRT (-6)", str(raised.exception))

        with patch("desktop_ui.sys.platform", "linux"), \
                patch.dict("os.environ", {"WAYLAND_DISPLAY": "wayland-0", "LANG": "zh_CN.UTF-8"}, clear=True), \
                patch("desktop_ui._probe_linux_qt_platform",
                      side_effect=subprocess.TimeoutExpired("probe", 5.0)) as probe, \
                patch("desktop_ui.QGuiApplication") as app, \
                self.assertRaises(RuntimeError) as raised:
            launch([])
        probe.assert_called_once()
        app.assert_not_called()
        self.assertIsInstance(raised.exception, DesktopUnavailable)
        self.assertIn("超时", str(raised.exception))

    def test_headless_qpa_and_non_linux_skip_linux_qt_probe(self):
        from desktop_ui import ensure_linux_qt_display

        for qpa in ("offscreen", "minimal", "minimalegl"):
            with self.subTest(qpa=qpa), \
                    patch("desktop_ui.sys.platform", "linux"), \
                    patch.dict("os.environ", {"QT_QPA_PLATFORM": qpa}, clear=True), \
                    patch("desktop_ui._probe_linux_qt_platform") as probe:
                ensure_linux_qt_display()
            probe.assert_not_called()

        for platform_name in ("win32", "darwin"):
            with self.subTest(platform=platform_name), \
                    patch("desktop_ui.sys.platform", platform_name), \
                    patch.dict("os.environ", {"DISPLAY": ":99"}, clear=True), \
                    patch("desktop_ui._probe_linux_qt_platform") as probe:
                ensure_linux_qt_display()
            probe.assert_not_called()

    def test_lua_preview_exits_cleanly_when_linux_qt_probe_fails(self):
        import io
        from contextlib import redirect_stderr
        import lua_preview
        from desktop_ui import DesktopUnavailable

        stderr = io.StringIO()
        with patch("lua_preview.sys.platform", "linux"), \
                patch("desktop_ui.ensure_linux_qt_display",
                      side_effect=DesktopUnavailable("无法初始化 Qt 图形界面（libxcb-cursor0; SIGABRT (-6)）。")), \
                patch("lua_preview.QApplication") as app, \
                redirect_stderr(stderr):
            code = lua_preview.launch(Path("demo.lua"), Path("."), False, None)
        self.assertEqual(code, 1)
        app.assert_not_called()
        self.assertIn("Lua 模拟需要图形显示环境", stderr.getvalue())
        self.assertIn("libxcb-cursor0", stderr.getvalue())

    def wait_until(self, condition):
        from PySide6.QtTest import QTest

        deadline = time.monotonic() + 5
        while not condition():
            if time.monotonic() >= deadline:
                self.fail("Qt desktop did not reach the expected state")
            QTest.qWait(10)

    def test_worker_restart_waits_for_finished_signal_to_return(self):
        from desktop_ui import DeviceController

        device = DeviceController(["--file-media"], "en")
        try:
            device._restart_pending = True
            with patch.object(device, "start") as start:
                device._worker_finished(0)
                start.assert_not_called()
                self.wait_until(lambda: start.called)
                start.assert_called_once_with(rebinding=False)
        finally:
            device.dispose()

    def test_log_panel_is_visible_and_full_log_keeps_early_worker_output(self):
        from PySide6.QtCore import QObject

        from desktop_ui import DeviceController, _open_window

        worker = (
            "import sys\n"
            "print('early-output\\n')\n"
            "for i in range(4100):\n"
            "    print(f'debug-{i}')\n"
            "print('stderr-tail', file=sys.stderr)\n"
            "sys.stdout.write('final-no-newline')\n"
        )
        device = DeviceController(["--file-media"], "en")
        engine = _open_window(device)
        window = engine.rootObjects()[0]
        try:
            self.assertTrue(window.findChild(QObject, "logView").property("visible"))
            with patch("desktop_ui._worker_command", return_value=[sys.executable, "-u", "-c", worker]):
                for _ in range(2):
                    device.start()
                    self.wait_until(lambda: not device.state["running"])
            self.assertIn("stderr-tail", device.logs)
            self.assertNotIn("early-output", device.logs)
            self.assertEqual(device._logs.maxlen, 500)
            self.assertEqual(device._log_timer.interval(), 150)
            self.assertLessEqual(len(device._logs), 500)
            logs = list((self.data_dir / "logs").glob("*.log"))
            self.assertEqual(len(logs), 1)
            full_log = logs[0].read_text(encoding="utf-8")
            self.assertEqual(full_log.count("early-output\n\n"), 2)
            self.assertEqual(full_log.count("final-no-newline\n"), 2)
            self.assertEqual(full_log.count("stderr-tail\n"), 2)
            with patch("desktop_ui.QDesktopServices.openUrl", return_value=True) as opened:
                device.openFullLog()
            self.assertEqual(Path(opened.call_args.args[0].toLocalFile()), logs[0])
        finally:
            del window, engine
            device.dispose()

    def test_right_panel_fits_minimum_window_with_pending_codec_change(self):
        from PySide6.QtCore import QObject, QPointF, QMetaObject
        from PySide6.QtTest import QTest

        from desktop_ui import DeviceController, _open_window

        device = DeviceController(["--file-media"], "en")
        engine = _open_window(device)
        window = engine.rootObjects()[0]

        def find_item(item, name):
            if item.objectName() == name:
                return item
            return next((match for child in item.childItems() if (match := find_item(child, name))), None)

        def top(item):
            return item.mapToScene(QPointF()).y()

        def bottom(item):
            return item.mapToScene(QPointF(0, item.height())).y()

        try:
            window.resize(window.minimumWidth(), window.minimumHeight())
            device._set(fileMedia=False)
            device._event({"media": {"audio": None, "video": "camera://0", "voip_up_video_format": "h264"},
                           "online": True, "session": ["voip", ""]})
            QTest.qWait(50)
            mjpeg = find_item(window.contentItem(), "voipCodec_mjpeg")
            self.assertTrue(QMetaObject.invokeMethod(mjpeg, "clicked"))
            QTest.qWait(50)

            controls = window.findChild(QObject, "controlPanel")
            right_panel = window.findChild(QObject, "rightPanel")
            logs = window.findChild(QObject, "logSection")
            log_view = window.findChild(QObject, "logView")
            checked_names = [
                "openDevicesButton", "primaryButton", "endButton", "roomButton", "wechatButton",
                "callButton", "menuButton", "recorderButton", "audioRecognitionButton",
                "imageRecognitionButton", "audioControl", "videoControl", "applyVoipCodec",
                "commandField", "sendCommandButton",
            ]
            if device.supportsLuaApps:
                checked_names.append("appsButton")
            for name in checked_names:
                with self.subTest(name=name):
                    control = window.findChild(QObject, name)
                    self.assertTrue(control.property("visible"))
                    self.assertGreaterEqual(top(control), top(controls))
                    self.assertLessEqual(bottom(control), bottom(controls) + 1)
            self.assertLessEqual(bottom(controls), top(logs))
            self.assertTrue(log_view.property("visible"))
            self.assertGreaterEqual(log_view.height(), 60)
            self.assertLessEqual(bottom(log_view), bottom(right_panel))
            self.assertLessEqual(bottom(right_panel), window.height())
        finally:
            del window, engine
            device.dispose()

    def test_offline_command_field_persists_endpoint_and_restarts_worker(self):
        from PySide6.QtCore import QObject, QMetaObject

        from desktop_ui import DeviceController, _open_window
        from device_credentials import load_saved_identity
        from endpoint_settings import load_endpoint

        with tempfile.TemporaryDirectory() as directory, patch(
                "endpoint_settings.user_data_dir", return_value=Path(directory)):
            creds_file = str(Path(directory) / "creds.json")
            device = DeviceController(["--file-media", "--creds-file", creds_file], "en")
            engine = _open_window(device)
            window = engine.rootObjects()[0]
            field = window.findChild(QObject, "commandField")
            settings_at_start = []

            def worker(_args):
                settings_at_start.append((load_endpoint(), load_saved_identity(creds_file)[:3]))
                return [sys.executable, "-u", "-c", WORKER, "rebinding"]

            def submit(command):
                self.assertTrue(field.property("enabled"))
                self.assertTrue(field.property("visible"))
                field.setProperty("text", command)
                QMetaObject.invokeMethod(field, "accepted")
                self.assertEqual(field.property("text"), "")

            try:
                with patch("desktop_ui._worker_command", side_effect=worker):
                    device.start()
                    self.wait_until(lambda: device.state["code"] == "001234")
                    submit("wifi-change")
                    self.assertIn("模拟器不支持此命令：wifi-change", device.logs)
                    submit("ap_cmd ep-set https://custom.example/pre")
                    self.wait_until(lambda: len(settings_at_start) == 2 and device.state["code"] == "001234")
                    self.assertEqual(settings_at_start[-1][0], "https://custom.example/pre")

                    submit("tirtc-set test-device test-secret test-client")
                    self.wait_until(lambda: len(settings_at_start) == 3 and device.state["code"] == "001234")
                    self.assertEqual(settings_at_start[-1][1], ("test-device", "test-secret", "test-client"))
                    self.assertNotIn("test-secret", device.logs)

                    submit("ep-reset")
                    self.wait_until(lambda: len(settings_at_start) == 4)
                    self.assertEqual(settings_at_start[-1][0], "")
            finally:
                del field, window, engine
                device.dispose()

    def test_wechat_codec_picker_applies_to_next_worker_start(self):
        from PySide6.QtCore import QObject, QMetaObject
        from PySide6.QtQuick import QQuickItem

        from desktop_ui import DeviceController, _open_window

        def find(item, name):
            if item.objectName() == name:
                return item
            return next((match for child in item.childItems() if (match := find(child, name))), None)

        def worker(args):
            codec = args[-1] if "--voip-up-video-format" in args else "h264"
            return [sys.executable, "-u", "-c", WORKER, "codec", codec]

        settings = Mock()
        settings.value.return_value = ""
        with patch("desktop_ui.QSettings", return_value=settings), \
                patch("desktop_ui._worker_command", side_effect=worker) as started:
            device = DeviceController(["--file-media"], "en")
            engine = _open_window(device)
            window = engine.rootObjects()[0]
            try:
                device.start()
                self.wait_until(lambda: device.state["online"] and device.state["hasVideo"])
                mjpeg = find(window.contentItem(), "voipCodec_mjpeg")
                self.assertIsInstance(mjpeg, QQuickItem)
                apply = window.findChild(QObject, "applyVoipCodec")
                save_status = window.findChild(QObject, "voipCodecSaveStatus")
                self.assertFalse(apply.property("visible"))
                self.assertTrue(QMetaObject.invokeMethod(mjpeg, "clicked"))
                self.assertTrue(apply.property("visible"))
                self.assertEqual(apply.property("text"), "Save and restart")
                self.assertEqual(save_status.property("text"), "Unsaved. Using H.264")
                self.assertEqual(started.call_count, 1)

                device._event({"session": ["voip", ""]})
                self.wait_until(lambda: not apply.property("enabled"))
                device._event({"session": ["", "stream"]})
                self.wait_until(lambda: apply.property("enabled"))
                self.assertTrue(QMetaObject.invokeMethod(apply, "clicked"))
                self.wait_until(lambda: started.call_count == 2 and device.state["online"])
                self.wait_until(lambda: not save_status.property("visible"))
                self.assertEqual(started.call_args.args[0][-2:], ["--voip-up-video-format", "mjpeg"])
                self.assertEqual(device.state["voipUpVideoFormat"], "mjpeg")
                settings.setValue.assert_called_once_with("voip/upVideoFormat", "mjpeg")

                settings.value.return_value = "mjpeg"
                reopened = DeviceController(["--file-media"], "en")
                try:
                    self.assertEqual(reopened.state["voipUpVideoFormat"], "mjpeg")
                finally:
                    reopened.dispose()

                h264 = find(window.contentItem(), "voipCodec_h264")
                self.assertTrue(QMetaObject.invokeMethod(h264, "clicked"))
                self.assertEqual(save_status.property("text"), "Unsaved. Using MJPEG")
                self.assertTrue(QMetaObject.invokeMethod(apply, "clicked"))
                self.wait_until(lambda: started.call_count == 3 and device.state["online"])
                self.assertEqual(started.call_args.args[0][-2:], ["--voip-up-video-format", "h264"])
                self.assertEqual(device.state["voipUpVideoFormat"], "h264")
            finally:
                del window, engine
                device.dispose()

    def test_ai_captions_reach_the_device_screen(self):
        import json

        from PySide6.QtCore import QObject
        from PySide6.QtTest import QTest

        from desktop_ui import DeviceController, _open_window

        for backend in ("rtc_ai", "rtc_ai_hw"):
            with self.subTest(backend=backend):
                device = DeviceController(["--file-media"], "en")
                engine = _open_window(device)
                window = engine.rootObjects()[0]
                try:
                    with patch("desktop_ui._worker_command",
                               return_value=[sys.executable, "-u", "-c", CAPTION_WORKER, backend]):
                        device.start()
                    self.wait_until(lambda: device.state["online"] or not device.state["running"])
                    self.assertTrue(device.state["online"], device.logs)
                    first = {"caption_type": 0, "utterance_id": 11, "seq_num": 0,
                             "mode": 0, "text": "Hello"}
                    self.assertTrue(device.send(json.dumps(first)))
                    self.wait_until(lambda: "[ASR] Hello" in device.logs)
                    caption = window.findChild(QObject, "aiCaption")
                    self.assertIsNotNone(caption, "ASR reached the worker log but has no subtitle on the left screen")
                    self.assertFalse(caption.property("visible"))
                    self.assertTrue(device.send("show-ai"))
                    self.wait_until(lambda: caption.property("visible"))
                    self.assertEqual(caption.property("text"), "You: Hello")

                    self.assertTrue(device.send(json.dumps({**first, "seq_num": 1, "text": "Hi"})))
                    self.wait_until(lambda: caption.property("text") == "You: Hi")
                    self.assertTrue(device.send(json.dumps({**first, "seq_num": 2, "mode": 1,
                                                            "text": " there", "is_final": True})))
                    self.wait_until(lambda: caption.property("text") == "You: Hi there")
                    reply = {"caption_type": 1, "utterance_id": 12, "mode": 1, "text": "It's 25°C outside. " * 24}
                    self.assertTrue(device.send(json.dumps(reply)))
                    self.wait_until(lambda: caption.property("text") == "AI: " + reply["text"])
                    QTest.qWait(20)
                    self.assertEqual(caption.property("lineCount"), 2)

                    self.assertTrue(device.send("end"))
                    self.wait_until(lambda: not caption.property("visible"))
                    self.assertEqual(caption.property("text"), "")
                finally:
                    del window, engine
                    device.dispose()

    def test_incoming_screen_and_both_ringtones_follow_call_state(self):
        from PySide6.QtCore import QObject, QPointF, Qt
        from PySide6.QtTest import QTest

        from desktop_ui import DeviceController, _open_window

        device = DeviceController(["--file-media"], "en")
        engine = _open_window(device)
        window = engine.rootObjects()[0]
        rings = []

        def ring(path, _speaker, stopped, _volume):
            self.assertTrue(path.is_file())
            rings.append((path.name, stopped))

        try:
            with patch("desktop_ui._worker_command", return_value=[sys.executable, "-u", "-c", WORKER, "online"]), \
                    patch("desktop_sound.play_ringtone", side_effect=ring):
                device.start()
                self.wait_until(lambda: device.state["online"])
                self.assertTrue(device.send("test-incoming"))
                self.wait_until(lambda: len(rings) == 1)

                screen = window.findChild(QObject, "waitingCallScreen")
                self.assertTrue(screen.property("visible"))
                self.assertEqual(device.state["callerName"], "Test caller")
                self.assertEqual(rings[0][0], "kids_watch_incoming_tiny.wav")
                answer = window.findChild(QObject, "screenAnswer")
                position = answer.mapToScene(QPointF(answer.width() / 2, answer.height() / 2)).toPoint()
                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=position)
                self.wait_until(lambda: not screen.property("visible"))
                self.assertTrue(rings[0][1].is_set())

                self.assertTrue(device.send("test-outgoing"))
                self.wait_until(lambda: len(rings) == 2)
                self.assertTrue(screen.property("visible"))
                self.assertFalse(answer.property("visible"))
                self.assertEqual(rings[1][0], "kids_watch_outgoing_tiny.wav")
                device.end()
                self.wait_until(lambda: not screen.property("visible"))
                self.assertTrue(rings[1][1].is_set())

                result = window.findChild(QObject, "callResultScreen")
                feedback = window.findChild(QObject, "callFeedback")
                dismiss = window.findChild(QObject, "dismissCallResult")
                self.assertTrue(device.send("test-offline"))
                self.wait_until(lambda: result.property("visible"))
                self.assertEqual(feedback.property("text"), "Device offline")
                self.assertFalse(screen.property("visible"))
                position = dismiss.mapToScene(QPointF(dismiss.width() / 2, dismiss.height() / 2)).toPoint()
                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=position)
                self.wait_until(lambda: not result.property("visible"))
                self.assertTrue(device.send("test-video-unavailable"))
                self.wait_until(lambda: result.property("visible"))
                self.assertEqual(feedback.property("text"), "Video call unavailable")
                self.assertEqual(device.state["callFeedbackDetail"], "This device supports voice calls only.")
        finally:
            del window, engine
            device.dispose()

    def test_room_controls_and_automatic_rebind(self):
        from PySide6.QtCore import QObject, QPointF, QProcess, Qt
        from PySide6.QtGui import QImage
        from PySide6.QtTest import QTest

        from desktop_ui import DeviceController, _open_window

        device = DeviceController(["--file-media"], "en")
        engine = _open_window(device)
        window = engine.rootObjects()[0]

        def control(name):
            item = window.findChild(QObject, name)
            self.assertIsNotNone(item, name)
            return item

        def center(item):
            return item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()

        modes = iter(("online", "rebinding"))
        with patch("desktop_ui._worker_command",
                   side_effect=lambda _: [sys.executable, "-u", "-c", WORKER, next(modes)]):
            try:
                device.start()
                self.wait_until(lambda: device.state["online"])
                self.assertFalse(window.grabWindow().isNull())
                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=center(control("roomButton")))
                self.wait_until(lambda: device.state["page"] == "room")

                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=center(control("createRoomButton")))
                self.wait_until(lambda: "004321" in control("roomFeedback").property("text"))

                position = center(control("talkButton"))
                QTest.mousePress(window, Qt.MouseButton.LeftButton, pos=position)
                self.wait_until(lambda: "room-talk-start" in device.logs)
                QTest.mouseRelease(window, Qt.MouseButton.LeftButton, pos=position)
                self.wait_until(lambda: "room-talk-stop" in device.logs)

                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=center(control("wechatButton")))
                voice_call = control("voiceCallButton")
                self.wait_until(lambda: voice_call.property("visible") and voice_call.property("enabled"))
                # The controller publishes contacts before QML finishes laying out the buttons.
                self.assertFalse(window.grabWindow().isNull())
                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=center(voice_call))
                self.wait_until(lambda: "call test-target audio" in device.logs)

                frame = QImage(12, 12, QImage.Format.Format_RGB32)
                frame.fill(Qt.GlobalColor.green)
                self.assertTrue(frame.save(str(device.video_path)))
                device._event({"session": ["", "voip"]})
                self.wait_until(lambda: control("videoPreview").property("visible"))

                self.assertTrue(device.send("test-unbind"))
                self.wait_until(lambda: device.state["code"] == "001234")
                self.assertEqual(device.logs.splitlines().count("call test-target audio"), 1)
                self.assertTrue(control("pairingDigits").property("visible"))
                self.assertGreater(device.state["remaining"], 0)
                self.assertFalse(device.state["online"])

                window.close()
                self.wait_until(lambda: device._process.state() == QProcess.ProcessState.NotRunning)
            finally:
                del window, engine
                device.dispose()

    def test_image_recognition_button_and_result_display(self):
        from PySide6.QtCore import QObject, QPointF, QProcess, Qt
        from PySide6.QtTest import QTest

        from desktop_ui import DeviceController, _open_window

        device = DeviceController(["--file-media"], "zh")
        engine = _open_window(device)
        window = engine.rootObjects()[0]

        def control(name):
            item = window.findChild(QObject, name)
            self.assertIsNotNone(item, name)
            return item

        def center(item):
            return item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()

        with patch("desktop_ui._worker_command",
                   return_value=[sys.executable, "-u", "-c", WORKER, "online"]):
            try:
                device.start()
                self.wait_until(lambda: device.state["online"])
                device._event({"media": {"audio": "audio.g711a", "video": "video.h264"}})
                self.wait_until(lambda: device.state["hasVideo"])

                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=center(control("imageRecognitionButton")))
                self.wait_until(lambda: device.state["page"] == "image_recognition")
                self.wait_until(lambda: "recognize image-state" in device.logs)

                device._event({
                    "image_recognition": {
                        "status": "idle",
                        "service_enabled": True,
                        "service_reason": "",
                        "schemes": [
                            {"scheme_id": "image-general", "name": "通用看图（默认）", "scheme_version": 1},
                            {"scheme_id": "image-wiki", "name": "识物百科", "scheme_version": 1},
                        ],
                        "selected_scheme_id": "image-general",
                        "max_file_bytes": 4 << 20,
                    }
                })
                snap_btn = control("snapRecognizeButton")
                self.wait_until(lambda: snap_btn.property("enabled"))
                control("imageQuestionField").setProperty("text", "桌上有什么？")
                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=center(snap_btn))
                self.wait_until(lambda: "recognize image-json " in device.logs and "桌上有什么？" in device.logs)

                device._event({
                    "image_recognition": {
                        "status": "idle",
                        "service_enabled": True,
                        "service_reason": "",
                        "schemes": [{"scheme_id": "image-general", "name": "通用看图（默认）", "scheme_version": 1}],
                        "selected_scheme_id": "image-general",
                        "request_id": "sim_img_qt_01",
                        "public_id": "pub_qt_01",
                        "task_status": "succeeded",
                        "summary": "书桌上放着一杯水和笔记本",
                        "speech_text": "书桌上有一杯水和一本笔记本。",
                        "alarm": {"level": "warning", "type": "water", "reason": "水杯靠近电脑", "confidence": 0.78},
                        "labels": ["书桌", "水杯"],
                        "feedback": "AI 识图完成",
                    }
                })
                self.wait_until(lambda: "书桌上放着一杯水" in control("imageRecSummaryLabel").property("text"))
                self.assertIn("书桌上有一杯水", control("imageRecSpeechLabel").property("text"))
                self.assertTrue(control("imageRecAlarmBanner").property("visible"))
                self.assertIn("sim_img_qt_01", control("imageRecTaskIdLabel").property("text"))

                window.close()
                self.wait_until(lambda: device._process.state() == QProcess.ProcessState.NotRunning)
            finally:
                del window, engine
                device.dispose()

    def test_audio_recognition_button_and_result_display(self):
        from PySide6.QtCore import QObject, QPointF, QProcess, Qt, QUrl
        from PySide6.QtTest import QTest

        from desktop_ui import DeviceController, _open_window

        device = DeviceController(["--file-media"], "zh")
        engine = _open_window(device)
        window = engine.rootObjects()[0]

        def control(name):
            item = window.findChild(QObject, name)
            self.assertIsNotNone(item, name)
            return item

        def center(item):
            return item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()

        with patch("desktop_ui._worker_command",
                   return_value=[sys.executable, "-u", "-c", WORKER, "online"]):
            try:
                device.start()
                self.wait_until(lambda: device.state["online"])

                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=center(control("audioRecognitionButton")))
                self.wait_until(lambda: device.state["page"] == "audio_recognition")
                self.wait_until(lambda: "recognize audio-state" in device.logs)

                device._event({
                    "audio_recognition": {
                        "status": "idle",
                        "service_enabled": True,
                        "service_reason": "",
                        "quota_text": "本月次数 3/100 · 会议时长 120/36000s",
                        "options": [
                            {
                                "option_id": "audio_direct",
                                "pipeline": "audio_direct",
                                "scheme_id": "",
                                "name": "声音检测（哭声检测）",
                                "effective_enabled": True,
                                "reason": "",
                                "limits_label": "WAV/PCM · ≤ 5.00 MB · 1–60s",
                            },
                            {
                                "option_id": "audio_asr_llm:meeting_01",
                                "pipeline": "audio_asr_llm",
                                "scheme_id": "meeting_01",
                                "name": "AI 会议纪要",
                                "effective_enabled": True,
                                "reason": "",
                                "limits_label": "Ogg Opus ≤ 8.00 MB / WAV ≤ 24.00 MB",
                            },
                        ],
                        "selected_option_id": "audio_direct",
                        "mic_supported": False,
                        "mic_reason": "当前为模拟文件模式",
                    }
                })
                submit_btn = control("submitAudioRecButton")
                self.wait_until(lambda: submit_btn.property("enabled"))
                self.assertIn("3/100", control("audioRecQuotaLabel").property("text"))

                sample_path = str(self.data_dir / "sample.wav")
                device.selectAudioFile(QUrl.fromLocalFile(sample_path))
                self.wait_until(lambda: control("audioSelectedFileLabel").property("text") == "sample.wav")
                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=center(submit_btn))
                self.wait_until(lambda: "recognize audio-json " in device.logs and "sample.wav" in device.logs)

                device._event({
                    "audio_recognition": {
                        "status": "idle",
                        "service_enabled": True,
                        "service_reason": "",
                        "quota_text": "本月次数 4/100 · 会议时长 120/36000s",
                        "options": [
                            {
                                "option_id": "audio_direct",
                                "pipeline": "audio_direct",
                                "scheme_id": "",
                                "name": "声音检测（哭声检测）",
                                "effective_enabled": True,
                                "reason": "",
                                "limits_label": "WAV/PCM · ≤ 5.00 MB · 1–60s",
                            }
                        ],
                        "selected_option_id": "audio_direct",
                        "request_id": "sim_aud_qt_01",
                        "public_id": "pub_aud_qt_01",
                        "pipeline": "audio_direct",
                        "task_status": "succeeded",
                        "audio_info": "WAV · 2.0s · 64.0 KB",
                        "summary": "检测到持续婴儿哭声，建议及时查看",
                        "alarm_active": True,
                        "alarm_text": "触发声音异常提醒：婴儿哭声检测",
                        "speech_status": "ready",
                        "speech_hint": "合成语音已就绪（可执行 recognize audio sim_aud_qt_01 下载）",
                        "labels": ["哭声"],
                        "feedback": "AI 音频识别完成",
                    }
                })
                self.wait_until(lambda: "婴儿哭声" in control("audioRecSummaryLabel").property("text"))
                self.assertTrue(control("audioRecAlarmBanner").property("visible"))
                self.assertIn("sim_aud_qt_01", control("audioRecTaskIdLabel").property("text"))
                self.assertIn("合成语音已就绪", control("audioRecSpeechLabel").property("text"))

                window.close()
                self.wait_until(lambda: device._process.state() == QProcess.ProcessState.NotRunning)
            finally:
                del window, engine
                device.dispose()

    def test_peripherals_entry_visibility_partial_categories_busy_guard_and_persistence(self):
        from PySide6.QtCore import QMetaObject, QObject, QProcess
        from PySide6.QtTest import QTest

        from desktop_ui import DeviceController, _open_window

        single_probe = {
            "cameras": [{"key": "dshow::cam0", "name": "Built-in Camera", "display_name": "Built-in Camera", "index": 0, "hostapi": "DirectShow", "is_default": True}],
            "mics": [{"key": "wasapi::Built-in Mic::0", "name": "Built-in Mic", "display_name": "Built-in Mic", "index": 1, "hostapi": "Windows WASAPI", "is_default": True}],
            "speakers": [{"key": "wasapi::Built-in Speaker::0", "name": "Built-in Speaker", "display_name": "Built-in Speaker", "index": 2, "hostapi": "Windows WASAPI", "is_default": True}],
            "defaults": {
                "camera": {"key": "dshow::cam0", "display_name": "Built-in Camera"},
                "mic": {"key": "wasapi::Built-in Mic::0", "display_name": "Built-in Mic"},
                "speaker": {"key": "wasapi::Built-in Speaker::0", "display_name": "Built-in Speaker"},
            },
        }
        multi_probe = {
            "cameras": [
                {"key": "dshow::cam0", "name": "Built-in Camera", "display_name": "Built-in Camera", "index": 0, "hostapi": "DirectShow", "is_default": True},
                {"key": "dshow::cam1", "name": "Logitech C920", "display_name": "Logitech C920", "index": 1, "hostapi": "DirectShow", "is_default": False},
            ],
            "mics": [
                {"key": "wasapi::Built-in Mic::0", "name": "Built-in Mic", "display_name": "Built-in Mic", "index": 1, "hostapi": "Windows WASAPI", "is_default": True},
                {"key": "wasapi::USB Mic::0", "name": "USB Mic", "display_name": "USB Mic", "index": 2, "hostapi": "Windows WASAPI", "is_default": False},
            ],
            "speakers": [
                {"key": "wasapi::Built-in Speaker::0", "name": "Built-in Speaker", "display_name": "Built-in Speaker", "index": 3, "hostapi": "Windows WASAPI", "is_default": True},
            ],
            "defaults": {
                "camera": {"key": "dshow::cam0", "display_name": "Built-in Camera"},
                "mic": {"key": "wasapi::Built-in Mic::0", "display_name": "Built-in Mic"},
                "speaker": {"key": "wasapi::Built-in Speaker::0", "display_name": "Built-in Speaker"},
            },
        }

        store = {}
        settings = Mock()
        settings.value.side_effect = lambda key, default="", type=str: store.get(key, default)
        settings.setValue.side_effect = lambda key, val: store.__setitem__(key, val)

        probe_payloads = iter([single_probe, multi_probe, multi_probe, multi_probe])

        with patch("desktop_ui.sys.platform", "win32"), \
                patch("desktop_ui.QSettings", return_value=settings), \
                patch("desktop_ui._probe_peripherals", side_effect=lambda: next(probe_payloads, multi_probe)), \
                patch("desktop_ui._worker_command",
                      side_effect=lambda _args: [sys.executable, "-u", "-c", WORKER, "online"]) as started:
            device = DeviceController([], "en")
            engine = _open_window(device)
            window = engine.rootObjects()[0]
            try:
                periph_btn = window.findChild(QObject, "peripheralsButton")
                dialog = window.findChild(QObject, "peripheralsDialog")
                cam_row = window.findChild(QObject, "cameraSelectorRow")
                mic_row = window.findChild(QObject, "micSelectorRow")
                spk_row = window.findChild(QObject, "speakerSelectorRow")
                cam_combo = window.findChild(QObject, "cameraComboBox")
                mic_combo = window.findChild(QObject, "micComboBox")
                save_btn = window.findChild(QObject, "savePeripheralsButton")
                busy_label = window.findChild(QObject, "peripheralsBusyLabel")

                # 1) Single device in all categories -> header button stays hidden.
                device.start()
                self.wait_until(lambda: device.state["online"] and not device.state["peripheralsRefreshing"])
                QTest.qWait(30)
                self.assertFalse(device.state["hasSelectablePeripherals"])
                self.assertFalse(periph_btn.property("visible"))

                # Friendly device names render on media status labels.
                device._event({"media": {
                    "audio": None, "video": "camera://0",
                    "mic_name": "Built-in Mic", "speaker_name": "Built-in Speaker",
                    "camera_name": "Built-in Camera", "voip_up_video_format": "h264",
                }})
                self.wait_until(lambda: window.findChild(QObject, "mediaAudioLabel").property("text") == "Built-in Mic")
                self.assertEqual(window.findChild(QObject, "mediaVideoLabel").property("text"), "Built-in Camera")

                # 2) Refresh discovers 2 cameras, 2 mics, 1 speaker -> button visible; only camera & mic rows visible.
                device.refreshPeripherals()
                self.wait_until(lambda: device.state["hasSelectablePeripherals"] and not device.state["peripheralsRefreshing"])
                QTest.qWait(30)
                self.assertTrue(periph_btn.property("visible"))
                self.assertEqual(periph_btn.property("text"), "Devices")

                self.assertTrue(QMetaObject.invokeMethod(periph_btn, "clicked"))
                self.wait_until(lambda: dialog.property("opened"))
                self.assertTrue(cam_row.property("visible"))
                self.assertTrue(mic_row.property("visible"))
                self.assertFalse(spk_row.property("visible"))
                self.assertEqual(cam_combo.property("displayText"), "System Default (Current: Built-in Camera)")
                self.assertFalse(save_btn.property("enabled"))

                # Select camera #2 and mic #2 -> save enables while idle.
                dialog.setProperty("draftCameraKey", "dshow::cam1")
                dialog.setProperty("draftMicKey", "wasapi::USB Mic::0")
                self.wait_until(lambda: save_btn.property("enabled"))

                # 3) Busy session disables Save & Restart and displays busy notice.
                device._event({"session": ["voip", ""]})
                self.wait_until(lambda: not save_btn.property("enabled") and busy_label.property("visible"))
                self.assertEqual(busy_label.property("text"), "End the current session first")

                # Returning to stream re-enables Save & Restart.
                device._event({"session": ["", "stream"]})
                self.wait_until(lambda: save_btn.property("enabled") and not busy_label.property("visible"))

                # 4) Clicking Save persists keys to QSettings and restarts worker with --camera-key & --mic-key.
                self.assertTrue(QMetaObject.invokeMethod(save_btn, "clicked"))
                self.wait_until(lambda: started.call_count == 2 and device.state["online"])
                self.assertFalse(dialog.property("opened"))
                self.assertEqual(store["media/cameraKey"], "dshow::cam1")
                self.assertEqual(store["media/micKey"], "wasapi::USB Mic::0")
                self.assertEqual(store["media/speakerKey"], "")
                worker_args = started.call_args.args[0]
                self.assertIn("--camera-key", worker_args)
                self.assertIn("dshow::cam1", worker_args)
                self.assertIn("--mic-key", worker_args)
                self.assertIn("wasapi::USB Mic::0", worker_args)
                self.assertNotIn("--speaker-key", worker_args)

                # Re-opening controller restores saved keys from QSettings.
                reopened = DeviceController([], "en")
                try:
                    self.assertEqual(reopened.state["savedCameraKey"], "dshow::cam1")
                    self.assertEqual(reopened.state["savedMicKey"], "wasapi::USB Mic::0")
                finally:
                    reopened.dispose()

                window.close()
                self.wait_until(lambda: device._process.state() == QProcess.ProcessState.NotRunning)
            finally:
                del window, engine
                device.dispose()

    def test_probe_peripherals_uses_utf8_env_and_preserves_state_on_timeout(self):
        import json as _json
        import subprocess
        from types import SimpleNamespace

        import desktop_ui

        payload = {
            "cameras": [
                {"key": "dshow::c0", "name": "XiaoMi WebCam", "display_name": "XiaoMi WebCam", "index": 0, "hostapi": "DirectShow", "is_default": True},
                {"key": "dshow::c1", "name": "USB Cam", "display_name": "USB Cam", "index": 1, "hostapi": "DirectShow", "is_default": False},
            ],
            "mics": [{"key": "wasapi::麦克风阵列 (英特尔® 智音技术)::0", "name": "麦克风阵列 (英特尔® 智音技术)", "display_name": "麦克风阵列 (英特尔® 智音技术)", "index": 9, "hostapi": "Windows WASAPI", "is_default": True}],
            "speakers": [],
            "defaults": {"camera": None, "mic": None, "speaker": None},
        }
        fake_proc = SimpleNamespace(
            returncode=0,
            stdout=(_json.dumps(payload, ensure_ascii=True) + "\n").encode("ascii"),
            stderr=b"",
        )
        with patch("desktop_ui.subprocess.run", return_value=fake_proc) as run_mock:
            result = desktop_ui._probe_peripherals()
        self.assertEqual(result, payload)
        run_kwargs = run_mock.call_args.kwargs
        self.assertEqual(run_kwargs["env"]["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(run_kwargs["env"]["PYTHONUTF8"], "1")
        self.assertGreaterEqual(run_kwargs["timeout"], 10.0)

        with patch("desktop_ui.subprocess.run", side_effect=subprocess.TimeoutExpired("probe", 10.0)):
            self.assertIsNone(desktop_ui._probe_peripherals())

        # Transient probe failure (None) must not wipe previously known multi-device state.
        device = desktop_ui.DeviceController(["--file-media"], "zh")
        try:
            device._set(fileMedia=False)
            device._apply_peripheral_snapshot(payload)
            self.assertTrue(device.state["hasSelectablePeripherals"])
            device._on_peripherals_probed(None)
            self.assertTrue(device.state["hasSelectablePeripherals"])
            self.assertEqual(len(device.state["cameras"]), 2)
        finally:
            device.dispose()

    def test_window_activation_triggers_cooldown_throttled_silent_peripheral_refresh(self):
        from PySide6.QtCore import QObject, QProcess
        from PySide6.QtTest import QTest

        import desktop_ui
        from desktop_ui import DeviceController, _open_window

        single_probe = {
            "cameras": [{"key": "dshow::cam0", "name": "Built-in Camera", "display_name": "Built-in Camera", "index": 0, "hostapi": "DirectShow", "is_default": True}],
            "mics": [{"key": "wasapi::Built-in Mic::0", "name": "Built-in Mic", "display_name": "Built-in Mic", "index": 1, "hostapi": "Windows WASAPI", "is_default": True}],
            "speakers": [{"key": "wasapi::Built-in Speaker::0", "name": "Built-in Speaker", "display_name": "Built-in Speaker", "index": 2, "hostapi": "Windows WASAPI", "is_default": True}],
            "defaults": {
                "camera": {"key": "dshow::cam0", "display_name": "Built-in Camera"},
                "mic": {"key": "wasapi::Built-in Mic::0", "display_name": "Built-in Mic"},
                "speaker": {"key": "wasapi::Built-in Speaker::0", "display_name": "Built-in Speaker"},
            },
        }
        hotplug_probe = {
            "cameras": [
                {"key": "dshow::cam0", "name": "Built-in Camera", "display_name": "Built-in Camera", "index": 0, "hostapi": "DirectShow", "is_default": True},
                {"key": "dshow::cam1", "name": "USB Webcam", "display_name": "USB Webcam", "index": 1, "hostapi": "DirectShow", "is_default": False},
            ],
            "mics": single_probe["mics"],
            "speakers": single_probe["speakers"],
            "defaults": single_probe["defaults"],
        }

        now = [100.0]
        probe_calls = []

        def fake_probe():
            probe_calls.append(now[0])
            return single_probe if len(probe_calls) == 1 else hotplug_probe

        store = {}
        settings = Mock()
        settings.value.side_effect = lambda key, default="", type=str: store.get(key, default)
        settings.setValue.side_effect = lambda key, val: store.__setitem__(key, val)

        with patch("desktop_ui.sys.platform", "win32"), \
                patch("desktop_ui.QSettings", return_value=settings), \
                patch("desktop_ui._probe_peripherals", side_effect=fake_probe), \
                patch("desktop_ui.time.monotonic", side_effect=lambda: now[0]), \
                patch("desktop_ui.PERIPHERAL_ACTIVATE_REFRESH_COOLDOWN_SEC", 8.0), \
                patch("desktop_ui._worker_command",
                      side_effect=lambda _args: [sys.executable, "-u", "-c", WORKER, "online"]):
            device = DeviceController([], "en")
            engine = _open_window(device)
            window = engine.rootObjects()[0]
            try:
                periph_btn = window.findChild(QObject, "peripheralsButton")
                # Before start() (not running), activation refresh is suppressed.
                self.assertFalse(device.refreshPeripheralsOnActivate())
                self.assertEqual(len(probe_calls), 0)

                # Startup performs initial probe -> 1 camera, button stays hidden.
                device.start()
                self.wait_until(lambda: device.state["online"] and not device.state["peripheralsRefreshing"])
                QTest.qWait(20)
                self.assertEqual(len(probe_calls), 1)
                self.assertFalse(device.state["hasSelectablePeripherals"])
                self.assertFalse(periph_btn.property("visible"))

                # Repeated activation within 8s cooldown is throttled.
                now[0] = 104.0
                self.assertFalse(device.refreshPeripheralsOnActivate())
                self.assertEqual(len(probe_calls), 1)

                # After cooldown elapses, activation triggers silent refresh and discovers USB camera.
                now[0] = 109.0
                self.assertTrue(device.refreshPeripheralsOnActivate())
                self.wait_until(lambda: device.state["hasSelectablePeripherals"] and not device.state["peripheralsRefreshing"])
                QTest.qWait(20)
                self.assertEqual(len(probe_calls), 2)
                self.assertTrue(periph_btn.property("visible"))

                # Immediate re-activation after hotplug refresh is throttled again.
                now[0] = 112.0
                self.assertFalse(device.refreshPeripheralsOnActivate())
                self.assertEqual(len(probe_calls), 2)

                window.close()
                self.wait_until(lambda: device._process.state() == QProcess.ProcessState.NotRunning)
            finally:
                del window, engine
                device.dispose()
