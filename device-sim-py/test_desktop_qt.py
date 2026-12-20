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
