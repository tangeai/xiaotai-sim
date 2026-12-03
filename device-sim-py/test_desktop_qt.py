"""Exercise Qt Quick controls and worker events without a device or display server."""

import importlib.util
import sys
import time
import unittest
from unittest.mock import patch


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

    def test_linux_without_a_display_does_not_start_qt(self):
        from desktop_ui import DesktopUnavailable, launch

        with patch("desktop_ui.sys.platform", "linux"), patch.dict("os.environ", {}, clear=True), \
                patch("desktop_ui.QGuiApplication") as app, self.assertRaises(DesktopUnavailable):
            launch([])
        app.assert_not_called()

    def wait_until(self, condition):
        from PySide6.QtTest import QTest

        deadline = time.monotonic() + 5
        while not condition():
            if time.monotonic() >= deadline:
                self.fail("Qt desktop did not reach the expected state")
            QTest.qWait(10)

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
                self.wait_until(lambda: device.state["contactsReady"])
                QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=center(control("voiceCallButton")))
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
