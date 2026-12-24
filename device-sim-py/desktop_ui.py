"""Qt Quick desktop shell for the Python device worker."""

import base64
import argparse
from collections import deque
from contextlib import suppress
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

from PySide6.QtCore import QObject, Property, QProcess, QProcessEnvironment, QSettings, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication, QIcon, QImage
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickImageProvider

from app_paths import user_data_dir, xiaotai_source_root
from desktop_events import PREFIX, WORKER_ENV
from desktop_i18n import desktop_language, translator
from desktop_video import FRAME_ENV
from device_credentials import apply_serial_identity, parse_credentials_command
from endpoint_settings import handle_endpoint_command
import lua_runtime as lr
from lua_screen_host import LuaFrameProvider, LuaScreenHost
from session_router import TerminalController


CALL_ERRORS = {
    "offline": ("对方设备离线", "对方上线后可重新呼叫。"),
    "video_unavailable": ("视频呼叫不可用", "当前设备仅支持语音呼叫。"),
    "existing_call": ("已有通话", "结束当前通话后再试。"),
    "contact_unavailable": ("无法呼叫此联系人", "请检查联系人或授权状态。"),
    "unanswered": ("对方未接听", ""),
    "declined": ("对方已拒接", ""),
    "busy": ("对方正忙", ""),
    "timeout": ("呼叫超时", ""),
    "failed": ("呼叫失败", "请稍后重试。"),
}


class DesktopUnavailable(RuntimeError):
    """The desktop dependencies or display are unavailable."""


_HEADLESS_QPA_PLATFORMS = frozenset({"offscreen", "minimal", "minimalegl"})
_QT_PLATFORM_PROBE_TIMEOUT_SEC = 5.0


ASSETS = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent)) / "assets"
APP_ICON = ASSETS / "app-icon.png"

ANSI = re.compile(r"\x1b\]8;;.*?\x1b\\|\x1b\[[0-9;]*[A-Za-z]")
UI_LOG_MAX_LINES = 500
UI_LOG_REFRESH_INTERVAL_MS = 150
PERIPHERAL_ACTIVATE_REFRESH_COOLDOWN_SEC = 8.0
SESSIONS = {"ai": "AI 对话", "voip": "微信通话", "call": "设备通话",
            "room": "多人对讲", "recognition": "声音识别"}
VOIP_UPLINK_CODECS = ("h264", "mjpeg")
INCOMING_CALLS = {"voip": "微信来电", "call": "设备来电"}
ROOM_ERRORS = {
    40300: "设备未绑定或没有权限，请检查绑定状态。",
    40320: "房间密码错误。",
    40400: "房间不存在或已关闭。",
    40920: "房间已满。",
    40923: "设备已在房间中，请先退出当前房间。",
}


def _worker_command(args):
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        if sys.platform == "win32":
            executable = executable.with_name("XiaoTai-Sim-Worker.exe")
        return [str(executable), *args]
    return [str(executable), "-u", "-X", "faulthandler",
            str(Path(__file__).with_name("device_sim_main.py")), *args]


def _probe_peripherals(timeout=10.0):
    """Run a short-lived worker probe to refresh camera/audio lists without PortAudio cache lag."""
    command = _worker_command(["--probe-devices-json"])
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "timeout": timeout,
        "check": False,
        "env": env,
    }
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(command, **kwargs)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
            except ValueError:
                continue
    return None


def _normalize_peripheral_items(raw_items):
    items = []
    for entry in raw_items or ():
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "").strip()
        name = str(entry.get("name") or "").strip()
        display_name = str(entry.get("displayName") or entry.get("display_name") or name).strip()
        if not key or not display_name:
            continue
        items.append({
            "key": key,
            "name": name or display_name,
            "displayName": display_name,
            "index": int(entry.get("index", 0)),
            "hostapi": str(entry.get("hostapi") or ""),
            "isDefault": bool(entry.get("isDefault", entry.get("is_default", False))),
        })
    return items


def _default_peripheral_name(items, default_entry=None):
    if isinstance(default_entry, dict):
        name = str(default_entry.get("displayName") or default_entry.get("display_name")
                   or default_entry.get("name") or "").strip()
        if name:
            return name
    for item in items:
        if item.get("isDefault"):
            return item["displayName"]
    return items[0]["displayName"] if items else ""


def _default_audio_rec_state():
    return dict(
        audioRecState="idle", audioRecServiceChecked=False,
        audioRecServiceEnabled=False, audioRecServiceReason="",
        audioRecQuotaText="", audioRecOptions=[], audioRecOptionId="",
        audioRecMicSupported=False, audioRecMicReason="",
        audioRecRecordingSec=0.0, audioRecAudioInfo="",
        audioRecSelectedFile="", audioRecSelectedFileName="",
        audioRecRequestId="", audioRecPublicId="", audioRecPipeline="",
        audioRecTaskStatus="", audioRecSummary="",
        audioRecAlarmActive=False, audioRecAlarmText="",
        audioRecSpeechStatus="", audioRecSpeechHint="",
        audioRecAsrStatus="", audioRecSegmentCount=0,
        audioRecSummaryStatus="", audioRecLabels=[],
        audioRecFeedback="",
    )


def _default_image_rec_state():
    return dict(
        imageRecState="idle", imageRecServiceChecked=False,
        imageRecServiceEnabled=False, imageRecServiceReason="",
        imageRecSchemes=[], imageRecSchemeId="",
        imageRecMaxBytes=4 << 20, imageRecRequestId="",
        imageRecPublicId="", imageRecTaskStatus="",
        imageRecSummary="", imageRecSpeechText="",
        imageRecAlarmLevel="", imageRecAlarmType="",
        imageRecAlarmReason="", imageRecAlarmConfidence=0.0,
        imageRecAlarmDowngraded=False, imageRecLabels=[],
        imageRecFallbackText="", imageRecImageInfo="",
        imageRecPreview="", imageRecFeedback="",
    )


class DeviceController(QObject):
    changed = Signal()
    logChanged = Signal()
    playbackFinished = Signal(object, str)
    ringtoneError = Signal(str)
    peripheralsProbed = Signal(object)
    quitRequested = Signal()

    def __init__(self, args, language):
        super().__init__()
        self.args = list(args)
        self.tr = translator(language)
        self.file_media = sys.platform.startswith("linux") or "--file-media" in args
        self._settings = QSettings("TangeAI", "XiaoTai-Sim")
        saved_codec = self._settings.value("voip/upVideoFormat", "", type=str)
        self._voip_video_override = saved_codec if saved_codec in VOIP_UPLINK_CODECS else ""
        self._camera_key = str(self._settings.value("media/cameraKey", "", type=str) or "").strip()
        self._mic_key = str(self._settings.value("media/micKey", "", type=str) or "").strip()
        self._speaker_key = str(self._settings.value("media/speakerKey", "", type=str) or "").strip()
        self._probe_in_flight = False
        self._last_peripheral_probe_at = 0.0
        self._state = dict(online=False, status=self.tr("正在启动"), page="home",
                           pending="", owner="", binding="", code="", remaining=-1,
                           fileMedia=self.file_media, audio="", video="", muted=False,
                           hasVideo=False, voipUpVideoFormat=self._voip_video_override or "h264",
                           volume=100, contacts=[], contactKind="", contactsReady=False,
                           roomFeedback="", voiceNote="", canReplay=False, preview="",
                           running=False, stopping=False, aiCaption="", ringing="", callerName="",
                           callFeedback="", callFeedbackDetail="",
                           cameras=[], mics=[], speakers=[],
                           defaultCameraName="", defaultMicName="", defaultSpeakerName="",
                           savedCameraKey=self._camera_key, savedMicKey=self._mic_key,
                           savedSpeakerKey=self._speaker_key,
                           activeMicName="", activeSpeakerName="", activeCameraName="",
                           hasSelectablePeripherals=False, peripheralsRefreshing=False,
                           recorderState="idle", recorderServiceEnabled=False,
                           recorderServiceChecked=False, recorderServiceReason="",
                           recorderBytes=0, recorderMaxBytes=5 << 20, recorderDuration=0.0,
                           recorderFeedback="", recorderLevels=[],
                           **_default_audio_rec_state(),
                           **_default_image_rec_state(),
                           luaRunning=False, luaLoading=False, luaAppName="",
                           luaFrame="", luaError="",
                           callRole="", callConnected=False, aiState=0,
                           deviceContacts=[])
        self._logs = deque(maxlen=UI_LOG_MAX_LINES)
        self._full_log = None
        self._log_open_attempted = False
        self._log_path = None
        self._lines = b""
        self._expiry = None
        self._caption = None
        self._last_volume = 100
        self._talking = False
        self._restart_pending = self._closing = False
        self._restart_rebinding = False
        self._disposed = False
        self._pending_serial_identity = None
        self._binding_pcm = b""
        self._speaker = None
        self._ring_speaker = None
        self._ring_cancel = threading.Event()
        self._ring_output = threading.Lock()
        self.ringtoneError.connect(self._append)
        self._play_cancel = threading.Event()
        self.playbackFinished.connect(self._on_playback_finished)
        self.peripheralsProbed.connect(self._on_peripherals_probed, Qt.ConnectionType.QueuedConnection)

        self._video_dir = tempfile.TemporaryDirectory(prefix="xiaotai-video-")
        self.video_path = Path(self._video_dir.name) / "frame.png"
        self._process = QProcess(self)
        self._process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self._process.readyReadStandardOutput.connect(self._read_worker)
        self._process.finished.connect(self._worker_finished)
        self._process.errorOccurred.connect(self._worker_error)
        self.lua_provider = LuaFrameProvider()
        self._lua_host = LuaScreenHost(
            frame_provider=self.lua_provider,
            on_state=self._set,
            on_log=self._append,
            on_execute_action=self._execute_lua_action,
            on_send_wire=self._send_lua_wire,
            on_refresh_contacts=self.luaRefreshContacts,
            parent=self,
        )
        self._log_timer = QTimer(self, singleShot=True, interval=UI_LOG_REFRESH_INTERVAL_MS)
        self._log_timer.timeout.connect(self.logChanged.emit)
        self._stop_timer = QTimer(self, singleShot=True, interval=5000)
        self._stop_timer.timeout.connect(self._process.kill)
        self._restart_timer = QTimer(self, singleShot=True, interval=0)
        self._restart_timer.timeout.connect(self._restart_worker)
        self._state_timer = QTimer(self, singleShot=True, interval=0)
        self._state_timer.timeout.connect(self.changed.emit)
        self._timer = QTimer(self, interval=50)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    @Property("QVariantMap", notify=changed)
    def state(self):
        return self._state.copy()

    @Property(str, notify=logChanged)
    def logs(self):
        return "\n".join(self._logs)

    @Property(bool, notify=logChanged)
    def hasFullLog(self):
        return self._log_path is not None

    @Property(bool, constant=True)
    def supportsLuaApps(self):
        return True

    @Property(QUrl, constant=True)
    def appIcon(self):
        return QUrl.fromLocalFile(str(APP_ICON))

    @Property(QUrl, constant=True)
    def wechatQr(self):
        return QUrl.fromLocalFile(str(ASSETS / "wx_xiaotai.png"))

    @Slot(str, result=str)
    def text(self, message):
        return self.tr(message)

    def _set(self, **fields):
        if self._disposed:
            return
        if (any(k in fields for k in ("fileMedia", "cameras", "mics", "speakers"))
                and "hasSelectablePeripherals" not in fields):
            file_media = fields.get("fileMedia", self._state["fileMedia"])
            cameras = fields.get("cameras", self._state["cameras"])
            mics = fields.get("mics", self._state["mics"])
            speakers = fields.get("speakers", self._state["speakers"])
            fields["hasSelectablePeripherals"] = (
                not file_media and (len(cameras) > 1 or len(mics) > 1 or len(speakers) > 1)
            )
        if any(self._state[key] != value for key, value in fields.items()):
            self._state.update(fields)
            # QML may reevaluate bindings and invoke slots from a notification.
            # Let the worker output handler or QML slot return first.
            if not self._state_timer.isActive():
                self._state_timer.start()

    def _append(self, message):
        if self._disposed:
            return
        if not self._log_open_attempted:
            self._log_open_attempted = True
            directory = user_data_dir() / "logs"
            try:
                directory.mkdir(parents=True, exist_ok=True)
                self._full_log = tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", buffering=1, dir=directory,
                    prefix="xiaotai-sim-", suffix=".log", delete=False,
                )
                self._log_path = Path(self._full_log.name)
            except OSError as exc:
                self._logs.append(self.tr("无法创建日志文件：{error}", error=exc))
        if self._full_log is not None:
            try:
                self._full_log.write(message + "\n")
            except OSError as exc:
                self._logs.append(self.tr("无法继续写入日志文件：{error}", error=exc))
                self._close_log()
        self._logs.append(message)
        if not self._log_timer.isActive():
            self._log_timer.start()

    def _close_log(self):
        if self._full_log is not None:
            with suppress(OSError):
                self._full_log.close()
            self._full_log = None

    @Slot()
    def openFullLog(self):
        if self._log_path and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._log_path))):
            self._append(self.tr("无法打开日志文件：{path}", path=self._log_path))

    def start(self, rebinding=False):
        if self._closing or self._disposed:
            return
        self._restart_timer.stop()
        self._lines = b""
        self._append(f"{time.strftime('%Y-%m-%d %H:%M:%S %z')} [desktop] {self.tr('正在启动')}")
        self._set_ringing("")
        self._ring_speaker = None
        self._cancel_playback()
        self._update_ai_caption(None)
        self._expiry = None
        self._last_volume = 100
        self._set(online=False, pending="", owner="", page="home", binding="fetching" if rebinding else "",
                  code="", remaining=-1, muted=False, volume=100, contacts=[], contactsReady=False,
                  roomFeedback="", preview="", audio="", video="", running=True, stopping=False,
                  hasVideo=False, activeMicName="", activeSpeakerName="", activeCameraName="",
                  callFeedback="", callFeedbackDetail="",
                  recorderState="idle", recorderServiceEnabled=False,
                  recorderServiceChecked=False, recorderServiceReason="",
                  recorderBytes=0, recorderMaxBytes=5 << 20, recorderDuration=0.0,
                  recorderFeedback="", recorderLevels=[],
                  **_default_audio_rec_state(),
                  **_default_image_rec_state(),
                  status=self.tr("等待绑定" if rebinding else "正在启动"))
        if not self._state["fileMedia"]:
            self.refreshPeripherals()
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert(WORKER_ENV, "1")
        environment.insert(FRAME_ENV, str(self.video_path))
        environment.insert("PYTHONIOENCODING", "utf-8")
        self._process.setProcessEnvironment(environment)
        args = list(self.args)
        if not self.file_media:
            if self._camera_key:
                args.extend(("--camera-key", self._camera_key))
            if self._mic_key:
                args.extend(("--mic-key", self._mic_key))
            if self._speaker_key:
                args.extend(("--speaker-key", self._speaker_key))
        if self._voip_video_override:
            args.extend(("--voip-up-video-format", self._voip_video_override))
        program, *args = _worker_command(args)
        self._process.start(program, args)

    def _read_worker(self, final=False):
        if self._disposed:
            return
        output = self._lines + bytes(self._process.readAllStandardOutput())
        lines = output.split(b"\n")
        trailing = lines.pop()
        self._lines = b"" if final else trailing
        if final and trailing:
            lines.append(trailing)
        for raw in lines:
            line = raw.rstrip(b"\r").decode("utf-8", errors="replace")
            idx = line.find(PREFIX)
            if idx >= 0:
                if idx > 0:
                    self._append(ANSI.sub("", line[:idx]))
                try:
                    message = json.loads(line[idx + len(PREFIX):])
                    if not isinstance(message, dict):
                        raise ValueError("Expected an object")
                    self._event(message)
                except (ValueError, TypeError, KeyError):
                    self._append(self.tr("收到无法读取的设备状态。"))
            else:
                self._append(ANSI.sub("", line))

    def _worker_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self._append(self._process.errorString())
            self._worker_finished(1)

    def _worker_finished(self, exit_code, *_):
        if self._disposed:
            return
        self._read_worker(final=True)
        self._append(f"[desktop] {self.tr('模拟设备已退出，退出码 {code}', code=exit_code)}")
        self._stop_timer.stop()
        self._set_ringing("")
        self._cancel_playback()
        self._update_ai_caption(None)
        self._talking = False
        self.video_path.unlink(missing_ok=True)
        self._expiry = None
        if self._closing:
            self._pending_serial_identity = None
            self.quitRequested.emit()
        elif self._pending_serial_identity is not None:
            identity, creds_file = self._pending_serial_identity
            self._pending_serial_identity = None
            self._restart_pending = False
            apply_serial_identity(identity, creds_file, self._append)
            self._restart_rebinding = False
            self._restart_timer.start()
        elif self._restart_pending:
            self._restart_pending = False
            self._restart_rebinding = self._state["binding"] == "fetching"
            self._restart_timer.start()
        else:
            self._set(running=False, stopping=False, online=False, owner="", pending="", page="home",
                      binding="", code="", remaining=-1, preview="",
                      recorderState="idle", recorderServiceEnabled=False,
                      recorderServiceChecked=False, recorderServiceReason="",
                      recorderBytes=0, recorderMaxBytes=5 << 20, recorderDuration=0.0,
                      recorderFeedback="", recorderLevels=[],
                      **_default_audio_rec_state(),
                      **_default_image_rec_state(),
                      status=self.tr("启动或运行失败" if exit_code else "设备已停止"))

    def _restart_worker(self):
        # Do not restart a QProcess from inside its previous finished signal.
        self.start(rebinding=self._restart_rebinding)

    def _write(self, command):
        return self._process.write((command + "\n").encode("utf-8")) >= 0

    @Slot(str, result=bool)
    def send(self, command):
        command = command.strip()
        return bool(self._state["online"] and command and "\n" not in command and "\r" not in command
                    and self._write(command))

    @Slot(str, result=bool)
    def submitCommand(self, command):
        command = command.strip()
        if not command or "\n" in command or "\r" in command or self._state["stopping"]:
            return False
        if handle_endpoint_command(command, self._append, self.restart):
            return True
        words = command.split(maxsplit=1)
        if len(words) == 2 and words[0].lower() == "ap_cmd":
            command = words[1]
        if command.lower() == "restart":
            self.restart()
            return True
        if not self._state["online"]:
            name = command.split(maxsplit=1)[0].lower()
            if name in ("tirtc-set", "tirtc-clear"):
                self._submit_offline_identity(command)
                return True
            if name == "help":
                self._append(ANSI.sub("", TerminalController.help_text()))
                return True
            firmware_only_message = TerminalController.firmware_only_message(name)
            if firmware_only_message:
                self._append(firmware_only_message)
                return True
            self._append(self.tr("设备尚未上线。上线前可使用 ep-show、ep-set 和 ep-reset。"))
            return True
        return self.send(command)

    def _submit_offline_identity(self, command):
        parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
        parser.add_argument("--creds-file", default=os.getenv("CREDS_FILE", ""))
        try:
            identity = parse_credentials_command(command)
            args, _ = parser.parse_known_args(self.args)
        except (ValueError, argparse.ArgumentError) as exc:
            self._append(str(exc))
            return
        if self._state["running"]:
            # Stop binding first so a late auth_grant cannot replace the new identity.
            self._pending_serial_identity = identity, args.creds_file
            self._stop()
        elif apply_serial_identity(identity, args.creds_file, self._append):
            self.start()

    def _stop(self):
        self._set_ringing("")
        self._set(stopping=True, online=False)
        self._write("exit")
        self._stop_timer.start()

    @Slot()
    def restart(self):
        if self._state["stopping"]:
            return
        if not self._state["fileMedia"]:
            self.refreshPeripherals()
        if self._state["running"]:
            self.setTalk(False)
            self._restart_pending = True
            self._stop()
        else:
            self.start()

    @Slot()
    def close(self):
        if self._closing:
            return
        self._closing = True
        self._cancel_playback()
        if self._state["running"]:
            self.setTalk(False)
            self._stop()
        else:
            self.quitRequested.emit()

    def dispose(self):
        if self._disposed:
            return
        self._disposed = True
        self._timer.stop()
        self._stop_timer.stop()
        self._restart_timer.stop()
        self._state_timer.stop()
        self._log_timer.stop()
        self._closing = True
        self._ring_cancel.set()
        self._cancel_playback()
        if self._process.state() != QProcess.ProcessState.NotRunning:
            self._process.kill()
            self._process.waitForFinished(5000)
        self._lua_host.dispose()
        self._close_log()
        self._video_dir.cleanup()

    @Slot()
    def openDevices(self):
        QDesktopServices.openUrl(QUrl("https://xiaotai.chat/devices"))

    def _lua_root(self):
        return Path(self._settings.value("lua/sourceRoot", str(xiaotai_source_root()), type=str))

    def _sync_lua_device_state(self):
        st = self._state
        ai_state = st["aiState"]
        if st["owner"] == "ai" and ai_state == 0:
            ai_state = lr.AI_STATE_ACTIVE
        self._lua_host.update_device_state(
            online=st["online"],
            owner=st["owner"],
            pending=st["pending"],
            ringing=st["ringing"],
            call_role=st["callRole"],
            call_connected=st["callConnected"],
            ai_state=ai_state,
            muted=st["muted"],
            has_video=st["hasVideo"],
            contacts=st["deviceContacts"],
        )

    def _send_lua_wire(self, app_id, value):
        self.send(f"lua-send {app_id} {int(value)}")

    def _execute_lua_action(self, action, target=""):
        if not self._state["online"]:
            return False
        if action == lr.ACTION_ACCEPT:
            self._ring_cancel.set()
            return self.send("call-answer")
        if action == lr.ACTION_REJECT:
            self._ring_cancel.set()
            return self.send("reject")
        if action in (lr.ACTION_CANCEL, lr.ACTION_LEAVE):
            self._ring_cancel.set()
            return self.send("call-hangup")
        if action == lr.ACTION_MUTE:
            return self.send("mic off")
        if action == lr.ACTION_UNMUTE:
            return self.send("mic on")
        if action == lr.ACTION_INVITE:
            if not target or any(ch.isspace() for ch in target):
                return False
            self.dismissCallFeedback()
            return self.send(f"call {target} audio")
        if action == lr.ACTION_AI_START:
            if self._state["muted"]:
                self._append(self.tr("麦克风已关闭，请先开启麦克风。"))
                return False
            return self.send("ai-start")
        if action == lr.ACTION_AI_STOP:
            return self.send("ai-stop")
        if action == lr.ACTION_TONE:
            return True
        return False

    @Slot(QUrl)
    def setLuaRoot(self, url):
        if url.isLocalFile():
            self._settings.setValue("lua/sourceRoot", url.toLocalFile())

    @Slot()
    def openAquarium(self):
        if self._closing:
            return
        self._sync_lua_device_state()
        self._lua_host.open_aquarium(xiaotai_root=self._lua_root())

    @Slot(QUrl)
    def openLuaApp(self, url):
        if url.isLocalFile():
            self._open_lua(Path(url.toLocalFile()))

    def _open_lua(self, path):
        if self._closing:
            return
        self._sync_lua_device_state()
        self._lua_host.open_app(path, xiaotai_root=self._lua_root())

    @Slot()
    def closeLuaApp(self):
        self._lua_host.close_app()

    @Slot()
    def dismissLuaError(self):
        self._set(luaError="")

    @Slot(int, int, int)
    def luaPointer(self, gesture, x, y):
        self._lua_host.pointer_event(gesture, x, y)

    @Slot(int)
    def luaKey(self, key):
        self._lua_host.key_event(key)

    @Slot(int, str)
    def luaAction(self, action, target=""):
        self._lua_host.request_action(action, target)

    @Slot()
    def luaToggleAi(self):
        ai_active = self._state["owner"] == "ai" or self._state["aiState"] > 0
        self._lua_host.request_action(lr.ACTION_AI_STOP if ai_active else lr.ACTION_AI_START)

    @Slot()
    def luaToggleMic(self):
        self._lua_host.request_action(lr.ACTION_UNMUTE if self._state["muted"] else lr.ACTION_MUTE)

    @Slot()
    def luaRefreshContacts(self):
        if self._state["online"]:
            self.send("lua-contacts")

    @Slot(str, QUrl)
    def useMedia(self, kind, url):
        path = url.toLocalFile()
        if not path or self._state["stopping"]:
            return
        option = "--up-audio-file" if kind == "audio" else "--up-video-file"
        self.args.extend([option, path])
        self.restart()

    @Slot(str, result=bool)
    def applyVoipUpVideoFormat(self, codec):
        if (codec not in VOIP_UPLINK_CODECS or codec == self._state["voipUpVideoFormat"]
                or self._state["stopping"] or not self._state["hasVideo"]
                or self._state["pending"] or self._state["owner"] not in ("", "stream")):
            return False
        self._settings.setValue("voip/upVideoFormat", codec)
        self._voip_video_override = codec
        self._set(voipUpVideoFormat=codec)
        self.restart()
        return True

    def _apply_peripheral_snapshot(self, payload):
        if not isinstance(payload, dict):
            payload = {}
        cameras = _normalize_peripheral_items(payload.get("cameras"))
        mics = _normalize_peripheral_items(payload.get("mics"))
        speakers = _normalize_peripheral_items(payload.get("speakers"))
        defaults = payload.get("defaults") if isinstance(payload.get("defaults"), dict) else {}
        self._set(
            cameras=cameras,
            mics=mics,
            speakers=speakers,
            defaultCameraName=_default_peripheral_name(cameras, defaults.get("camera")),
            defaultMicName=_default_peripheral_name(mics, defaults.get("mic")),
            defaultSpeakerName=_default_peripheral_name(speakers, defaults.get("speaker")),
        )

    @Slot()
    def refreshPeripherals(self):
        if self._disposed or self._closing or self._state["fileMedia"]:
            self._probe_in_flight = False
            self._set(peripheralsRefreshing=False, hasSelectablePeripherals=False)
            return
        if self._probe_in_flight:
            return
        self._probe_in_flight = True
        self._last_peripheral_probe_at = time.monotonic()
        self._set(peripheralsRefreshing=True)

        def probe():
            payload = _probe_peripherals()
            if not self._disposed:
                self.peripheralsProbed.emit(payload)

        threading.Thread(target=probe, daemon=True, name="peripheral-probe").start()

    @Slot(result=bool)
    def refreshPeripheralsOnActivate(self):
        """Silently refresh peripherals when window regains focus, throttled by cooldown."""
        if (self._disposed or self._closing or self._state["fileMedia"]
                or not self._state["running"] or self._state["stopping"]
                or self._probe_in_flight):
            return False
        now = time.monotonic()
        if (self._last_peripheral_probe_at > 0.0
                and now - self._last_peripheral_probe_at < PERIPHERAL_ACTIVATE_REFRESH_COOLDOWN_SEC):
            return False
        self.refreshPeripherals()
        return True

    @Slot(object)
    def _on_peripherals_probed(self, payload):
        self._probe_in_flight = False
        self._last_peripheral_probe_at = time.monotonic()
        if self._disposed:
            return
        if isinstance(payload, dict):
            self._apply_peripheral_snapshot(payload)
        self._set(peripheralsRefreshing=False)

    @Slot(str, str, str, result=bool)
    def applyPeripherals(self, camera_key, mic_key, speaker_key):
        if (self._state["fileMedia"] or self._state["stopping"]
                or self._state["pending"] or self._state["owner"] not in ("", "stream")):
            return False
        cam = str(camera_key or "").strip()
        mic = str(mic_key or "").strip()
        spk = str(speaker_key or "").strip()
        if (cam, mic, spk) == (self._camera_key, self._mic_key, self._speaker_key):
            return False
        self._settings.setValue("media/cameraKey", cam)
        self._settings.setValue("media/micKey", mic)
        self._settings.setValue("media/speakerKey", spk)
        self._camera_key = cam
        self._mic_key = mic
        self._speaker_key = spk
        self._set(savedCameraKey=cam, savedMicKey=mic, savedSpeakerKey=spk)
        self.restart()
        return True

    @Slot()
    def home(self):
        self.setTalk(False)
        self._set(page="home")

    @Slot()
    def showMenu(self):
        if self._state["online"]:
            self.home()
            self._set(page="menu")

    @Slot(str)
    def showContacts(self, kind):
        if kind in ("call", "wxcall") and self.send(kind):
            self.home()
            self._set(page="contacts", contactKind=kind, contactsReady=False, contacts=[])

    @Slot(int, str)
    def dial(self, index, mode):
        contacts = self._state["contacts"]
        if 0 <= index < len(contacts) and mode in ("audio", "video"):
            target = contacts[index]["target"]
            if target and not any(c.isspace() for c in target) and self.send(f"call {target} {mode}"):
                self.dismissCallFeedback()
                self.home()

    @Slot()
    def dismissCallFeedback(self):
        self._set(callFeedback="", callFeedbackDetail="")

    @Slot()
    def showRoom(self):
        if self.send("room-status"):
            self.home()
            self._set(page="room")

    @Slot()
    def showRecorder(self):
        if self._state["online"]:
            self.home()
            self._set(page="recorder")
            self.send("recognize state")

    @Slot()
    def refreshRecorderConfig(self):
        self.send("recognize state")

    @Slot()
    def recorderStart(self):
        if self._state["recorderState"] == "paused":
            self.send("recognize resume")
        else:
            self.send("recognize start")

    @Slot()
    def recorderPause(self):
        self.send("recognize pause")

    @Slot()
    def recorderStop(self):
        self.send("recognize stop")

    @Slot()
    def showAudioRecognition(self):
        if self._state["online"]:
            self.home()
            self._set(page="audio_recognition")
            self.send("recognize audio-state")

    @Slot()
    def refreshAudioRecognitionConfig(self):
        self.send("recognize audio-state")

    @Slot(str)
    def selectAudioOption(self, option_id):
        self._set(audioRecOptionId=str(option_id or ""))

    @Slot(QUrl)
    def selectAudioFile(self, file_url):
        path = file_url.toLocalFile() if isinstance(file_url, QUrl) else str(file_url or "")
        if not path:
            return
        self._set(audioRecSelectedFile=path, audioRecSelectedFileName=Path(path).name)

    @Slot(str, str)
    def submitAudioFileRecognition(self, option_id, file_path):
        path = str(file_path or self._state["audioRecSelectedFile"] or "").strip()
        payload = {
            "mode": "file",
            "option_id": str(option_id or self._state["audioRecOptionId"] or ""),
            "file": path,
        }
        self.send("recognize audio-json " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    @Slot(str)
    def startAudioMicRecognition(self, option_id):
        payload = {
            "mode": "mic_start",
            "option_id": str(option_id or self._state["audioRecOptionId"] or ""),
        }
        self.send("recognize audio-json " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    @Slot()
    def stopAudioMicRecognition(self):
        self.send('recognize audio-json {"mode":"mic_stop"}')

    @Slot()
    def cancelAudioMicRecognition(self):
        self.send('recognize audio-json {"mode":"mic_cancel"}')

    @Slot()
    def showImageRecognition(self):
        if self._state["online"]:
            self.home()
            self._set(page="image_recognition")
            self.send("recognize image-state")

    @Slot()
    def refreshImageRecognitionConfig(self):
        self.send("recognize image-state")

    @Slot(str)
    def selectImageScheme(self, scheme_id):
        self._set(imageRecSchemeId=str(scheme_id or ""))

    @Slot(str, str)
    def submitImageRecognition(self, scheme_id, question):
        payload = {
            "scheme_id": str(scheme_id or self._state["imageRecSchemeId"] or ""),
            "question": str(question or "").replace("\r", " ").replace("\n", " ").strip(),
            "trigger": "manual",
        }
        self.send("recognize image-json " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    @Slot(str, str, QUrl)
    def submitImageFileRecognition(self, scheme_id, question, file_url):
        path = file_url.toLocalFile() if isinstance(file_url, QUrl) else str(file_url or "")
        if not path:
            return
        payload = {
            "scheme_id": str(scheme_id or self._state["imageRecSchemeId"] or ""),
            "question": str(question or "").replace("\r", " ").replace("\n", " ").strip(),
            "trigger": "manual",
            "file": path,
        }
        self.send("recognize image-json " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    @Slot(str)
    def roomOperation(self, command):
        self._set(roomFeedback=self.tr("正在处理…" if self.send(command) else "设备尚未连接。"))

    @Slot(bool)
    def setTalk(self, pressed):
        if pressed != self._talking and (not pressed or self._state["page"] == "room"):
            self._talking = pressed and self.send("room-talk-start")
            if not pressed:
                self.send("room-talk-stop")

    @Slot()
    def primary(self):
        self.home()
        if self._state["pending"]:
            self._ring_cancel.set()
            self.send("call-answer")
        elif self._state["owner"]:
            self.end()
        elif not self._state["muted"]:
            self.send("ai-start")
        elif self._state["online"]:
            self._append(self.tr("麦克风已关闭，请先开启麦克风。"))

    @Slot()
    def end(self):
        owner = self._state["owner"]
        self._ring_cancel.set()
        self.send("reject" if self._state["pending"] else "room-leave" if owner == "room" else
                  "ai-stop" if owner == "ai" else
                  "recognize stop" if owner == "recognition" else "call-hangup")

    @Slot()
    def toggleMic(self):
        self.send("mic on" if self._state["muted"] else "mic off")

    @Slot(int)
    def setVolume(self, volume):
        self.send(f"volume {max(0, min(100, volume))}")

    @Slot()
    def toggleSpeaker(self):
        volume = self._state["volume"]
        if volume:
            self._last_volume = volume
        self.setVolume(0 if volume else self._last_volume)

    def _cancel_playback(self):
        self._play_cancel.set()
        self._binding_pcm = b""
        self._set(canReplay=False, voiceNote="")

    @Slot()
    def playCode(self, repetitions=1):
        if not self._state["canReplay"]:
            return
        pcm, speaker = self._binding_pcm, self._speaker
        self._play_cancel = cancel = threading.Event()
        self._set(canReplay=False, voiceNote=self.tr("正在播报验证码…"))

        def play():
            try:
                from desktop_sound import play_binding
                for attempt in range(repetitions):
                    if attempt and cancel.wait(0.5):
                        break
                    play_binding(pcm, speaker, cancel)
                message = self.tr("已播报，可再次收听。")
            except Exception:
                message = self.tr("播放失败，请检查扬声器后重播。")
            if not cancel.is_set():
                self.playbackFinished.emit(cancel, message)

        threading.Thread(target=play, daemon=True, name="binding-speaker").start()

    @Slot(object, str)
    def _on_playback_finished(self, cancel, message):
        if cancel is self._play_cancel and not cancel.is_set():
            self._set(canReplay=True, voiceNote=message)

    def _update_ai_caption(self, caption):
        if caption is None:
            self._caption = None
            self._set(aiCaption="")
            return
        group = (caption["caption_type"], caption["utterance_id"])
        text = caption["text"][:2048]
        if self._caption is not None and caption["mode"] == 1:
            previous_group, previous_text, final = self._caption
            if group == previous_group and not final:
                text = (previous_text + text)[:2048]
        self._caption = (group, text, caption["is_final"])
        template = "你：{text}" if group[0] == 0 else "AI：{text}"
        self._set(aiCaption=self.tr(template, text=text))

    def _set_ringing(self, phase, caller_name=""):
        prior = self._state["ringing"]
        self._set(ringing=phase, callerName=caller_name)
        if prior == phase:
            return
        self._ring_cancel.set()
        if not phase:
            return
        self.dismissCallFeedback()
        if not self._state["luaRunning"]:
            self.home()
        self._ring_cancel = cancel = threading.Event()
        speaker = self._ring_speaker
        path = ASSETS / f"kids_watch_{phase}_tiny.wav"

        def play():
            with self._ring_output:
                if cancel.is_set():
                    return
                try:
                    from desktop_sound import play_ringtone
                    play_ringtone(path, speaker, cancel, lambda: self._state["volume"])
                except Exception:
                    if not cancel.is_set():
                        self.ringtoneError.emit(self.tr("无法播放铃声，请检查扬声器。"))

        threading.Thread(target=play, daemon=True, name="call-ringtone").start()

    def _event(self, data):
        state = self._state
        if data.get("restart_requested") and not self._closing:
            self._restart_pending = True
            self._set(stopping=True, online=False)
            self._stop_timer.start()
        if "room_result" in data:
            result = data["room_result"]
            if "error" in result:
                code = result["error"]
                text = self.tr(ROOM_ERRORS.get(code, "房间操作失败（错误码 {code}）。"), code=code)
            elif result["operation"] == "leave":
                text = self.tr("已退出房间。")
            else:
                action = ("房间已创建，房间号 {room_code}" if result["operation"] == "create"
                          else "正在加入房间 {room_code}")
                text = self.tr(action, room_code=result["room_code"])
            self._set(roomFeedback=text)
            self._append(text)
        if "contacts" in data and state["online"]:
            if data.get("contacts_kind") == "call":
                self._set(deviceContacts=data["contacts"])
            if state["page"] == "contacts" and data.get("contacts_kind") == state["contactKind"]:
                self._set(contacts=data["contacts"], contactsReady=True)
        if data.get("rebind") or "binding_state" in data or "binding" in data:
            self.home()
            self._set_ringing("")
            self.dismissCallFeedback()
            self._cancel_playback()
            self._update_ai_caption(None)
            code = data.get("binding", "")
            stage = "waiting" if code else data.get("binding_state", "fetching")
            self._expiry = data.get("binding_expires_at")
            self._set(online=False, owner="", pending="", code=code, binding=stage,
                      remaining=-1, recorderState="idle", recorderServiceChecked=False,
                      recorderServiceEnabled=False, recorderServiceReason="",
                      recorderBytes=0, recorderDuration=0.0, recorderFeedback="", recorderLevels=[],
                      **_default_audio_rec_state(),
                      **_default_image_rec_state(),
                      status=self.tr("正在连接" if stage == "complete" else "等待绑定"))
            if data.get("rebind"):
                self._restart_pending = True
            if code and not self.file_media:
                self._set(voiceNote=self.tr("正在获取验证码语音…"))
            self._update_countdown()
        if state["code"] and data.get("code") == state["code"] and not self.file_media:
            if "binding_error" in data:
                self._set(voiceNote=self.tr("无法播报验证码，请使用屏幕上的数字。"))
                self._append(data["binding_error"])
            elif "binding_audio" in data:
                self._binding_pcm = base64.b64decode(data["binding_audio"], validate=True)
                self._speaker = data["speaker"]
                self._set(canReplay=True)
                self.playCode(repetitions=3)
        if "media" in data:
            media = data["media"]
            audio, video = media["audio"], media["video"]
            mic_name = str(media.get("mic_name") or "").strip()
            speaker_name = str(media.get("speaker_name") or "").strip()
            camera_name = str(media.get("camera_name") or "").strip()
            if video.startswith("camera://"):
                video_label = camera_name or self.tr("摄像头 {index}", index=video.removeprefix("camera://"))
            else:
                video_label = Path(video).name or self.tr("纯音频")
            audio_label = (mic_name or self.tr("麦克风")) if audio is None else Path(audio).name
            self._set(audio=audio_label, video=video_label,
                      activeMicName=mic_name, activeSpeakerName=speaker_name,
                      activeCameraName=camera_name,
                      hasVideo=bool(video),
                      voipUpVideoFormat=media.get("voip_up_video_format", self._state["voipUpVideoFormat"]))
        if "online" in data and not state["stopping"]:
            self._set(online=bool(data["online"]))
            if state["online"]:
                self._cancel_playback()
                self._expiry = None
                self._set(code="", binding="", remaining=-1)
            else:
                self._talking = False
                self._set_ringing("")
                self._update_ai_caption(None)
                self._set(recorderState="idle", imageRecState="idle", audioRecState="idle")
        if "session" in data and not state["binding"]:
            pending, owner = data["session"]
            if pending and not state["luaRunning"]:
                self.home()
            if state["owner"] == "ai" and owner != "ai":
                self._update_ai_caption(None)
            self._set(
                pending=pending,
                owner=owner,
                callRole=str(data.get("call_role", state["callRole"] if owner == "call" else "")),
                callConnected=bool(data.get("call_connected", owner == "call" and not data.get("ringing"))),
                aiState=int(data.get("ai_state", lr.AI_STATE_ACTIVE if owner == "ai" else 0)),
            )
        if "lua_wire" in data and isinstance(data["lua_wire"], dict):
            wire = data["lua_wire"]
            if "value" in wire:
                self._lua_host.receive_wire(str(wire.get("app_id", "")), int(wire["value"]))
        if "ringtone_speaker" in data:
            self._ring_speaker = data["ringtone_speaker"]
        if "ringing" in data and state["online"]:
            self._set_ringing(data["ringing"], data.get("caller_name", ""))
        if "call_error" in data and state["online"] and not state["binding"]:
            error = data["call_error"]
            if isinstance(error, str) and error in CALL_ERRORS:
                title, detail = CALL_ERRORS[error]
                self._set(callFeedback=self.tr(title), callFeedbackDetail=self.tr(detail) if detail else "")
        if "ai_caption" in data and state["online"]:
            self._update_ai_caption(data["ai_caption"])
        if "recorder" in data and isinstance(data["recorder"], dict):
            rec = data["recorder"]
            enabled = rec.get("service_enabled")
            self._set(
                recorderState=str(rec.get("status", "idle")),
                recorderServiceChecked=enabled is not None,
                recorderServiceEnabled=bool(enabled),
                recorderServiceReason=str(rec.get("service_reason", "")),
                recorderBytes=int(rec.get("recorded_bytes", 0)),
                recorderMaxBytes=max(1, int(rec.get("max_bytes", 5 << 20))),
                recorderDuration=float(rec.get("duration_sec", 0.0)),
                recorderFeedback=str(rec.get("feedback", "")),
                recorderLevels=list(rec.get("levels") or ()),
            )
        if "audio_recognition" in data and isinstance(data["audio_recognition"], dict):
            aud = data["audio_recognition"]
            enabled = aud.get("service_enabled")
            options = [o for o in (aud.get("options") or ()) if isinstance(o, dict)]
            selected_opt = str(aud.get("selected_option_id") or "")
            if not selected_opt and state["audioRecOptionId"]:
                ids = {o.get("option_id") for o in options}
                if state["audioRecOptionId"] in ids:
                    selected_opt = state["audioRecOptionId"]
            self._set(
                audioRecState=str(aud.get("status", "idle")),
                audioRecServiceChecked=enabled is not None,
                audioRecServiceEnabled=bool(enabled),
                audioRecServiceReason=str(aud.get("service_reason", "")),
                audioRecQuotaText=str(aud.get("quota_text", "")),
                audioRecOptions=options,
                audioRecOptionId=selected_opt,
                audioRecMicSupported=bool(aud.get("mic_supported", False)),
                audioRecMicReason=str(aud.get("mic_reason", "")),
                audioRecRecordingSec=float(aud.get("recording_sec") or 0.0),
                audioRecAudioInfo=str(aud.get("audio_info", "")),
                audioRecRequestId=str(aud.get("request_id", "")),
                audioRecPublicId=str(aud.get("public_id", "")),
                audioRecPipeline=str(aud.get("pipeline", "")),
                audioRecTaskStatus=str(aud.get("task_status", "")),
                audioRecSummary=str(aud.get("summary", "")),
                audioRecAlarmActive=bool(aud.get("alarm_active", False)),
                audioRecAlarmText=str(aud.get("alarm_text", "")),
                audioRecSpeechStatus=str(aud.get("speech_status", "")),
                audioRecSpeechHint=str(aud.get("speech_hint", "")),
                audioRecAsrStatus=str(aud.get("asr_status", "")),
                audioRecSegmentCount=int(aud.get("segment_count") or 0),
                audioRecSummaryStatus=str(aud.get("summary_status", "")),
                audioRecLabels=list(aud.get("labels") or ()),
                audioRecFeedback=str(aud.get("feedback", "")),
            )
        if "image_recognition" in data and isinstance(data["image_recognition"], dict):
            img = data["image_recognition"]
            enabled = img.get("service_enabled")
            alarm = img.get("alarm") if isinstance(img.get("alarm"), dict) else {}
            preview_path = str(img.get("preview_path") or "")
            preview_seq = int(img.get("preview_seq") or 0)
            preview_url = ""
            if preview_path:
                url = QUrl.fromLocalFile(preview_path).toString()
                preview_url = f"{url}?v={preview_seq}" if preview_seq else url
            schemes = [s for s in (img.get("schemes") or ()) if isinstance(s, dict)]
            selected_scheme = str(img.get("selected_scheme_id") or "")
            if not selected_scheme and state["imageRecSchemeId"]:
                ids = {s.get("scheme_id") for s in schemes}
                if state["imageRecSchemeId"] in ids:
                    selected_scheme = state["imageRecSchemeId"]
            self._set(
                imageRecState=str(img.get("status", "idle")),
                imageRecServiceChecked=enabled is not None,
                imageRecServiceEnabled=bool(enabled),
                imageRecServiceReason=str(img.get("service_reason", "")),
                imageRecSchemes=schemes,
                imageRecSchemeId=selected_scheme,
                imageRecMaxBytes=max(1, int(img.get("max_file_bytes", 4 << 20))),
                imageRecRequestId=str(img.get("request_id", "")),
                imageRecPublicId=str(img.get("public_id", "")),
                imageRecTaskStatus=str(img.get("task_status", "")),
                imageRecSummary=str(img.get("summary", "")),
                imageRecSpeechText=str(img.get("speech_text", "")),
                imageRecAlarmLevel=str(alarm.get("level", "")),
                imageRecAlarmType=str(alarm.get("type", "")),
                imageRecAlarmReason=str(alarm.get("reason", "")),
                imageRecAlarmConfidence=float(alarm.get("confidence") or 0.0),
                imageRecAlarmDowngraded=bool(img.get("alarm_downgraded", False)),
                imageRecLabels=list(img.get("labels") or ()),
                imageRecFallbackText=str(img.get("fallback_text", "")),
                imageRecImageInfo=str(img.get("image_info", "")),
                imageRecPreview=preview_url,
                imageRecFeedback=str(img.get("feedback", "")),
            )
        if data.get("recognition_config_changed") and state["online"]:
            self.send("recognize state")
            self.send("recognize audio-state")
            self.send("recognize image-state")
        if "recognition_result" in data and isinstance(data["recognition_result"], dict):
            res = data["recognition_result"]
            summary = res.get("summary", "")
            pipeline = res.get("pipeline", "")
            if pipeline != "image_batch_llm":
                if summary:
                    self._set(recorderFeedback=self.tr("识别结果：{summary}", summary=summary))
                elif res.get("status") == "failed":
                    self._set(recorderFeedback=self.tr("识别失败，请查看设备日志"))
        if not state["binding"] and ("online" in data or (state["online"] and "session" in data)):
            message = ("等待重新连接" if not state["online"] else
                       INCOMING_CALLS.get(state["pending"], "来电") if state["pending"] else
                       SESSIONS.get(state["owner"], "安静待机"))
            self._set(status=self.tr(message))
        self._set(**{key: data[key] for key in ("muted", "volume") if key in data})
        self._sync_lua_device_state()

    def _update_countdown(self):
        if self._expiry is None:
            return
        remaining = max(0, math.ceil(self._expiry - time.time()))
        if remaining:
            self._set(remaining=remaining)
        else:
            self._expiry = None
            self._cancel_playback()
            self._set(binding="refreshing", code="", remaining=0)

    def _tick(self):
        self._update_countdown()
        preview = ""
        if self._state["owner"] == "voip":
            try:
                preview = f"image://preview/{self.video_path.stat().st_mtime_ns}"
            except FileNotFoundError:
                pass
        self._set(preview=preview)


class PreviewProvider(QQuickImageProvider):
    def __init__(self, path):
        super().__init__(QQuickImageProvider.ImageType.Image)
        self.path = str(path)

    def requestImage(self, _id, size, requested_size):
        frame = QImage(self.path)
        if size is not None:
            size.setWidth(frame.width())
            size.setHeight(frame.height())
        return frame


def _open_window(controller):
    QGuiApplication.setWindowIcon(QIcon(str(APP_ICON)))
    engine = QQmlApplicationEngine()
    engine.addImageProvider("preview", PreviewProvider(controller.video_path))
    engine.addImageProvider("lua", controller.lua_provider)
    engine.setInitialProperties({"device": controller})
    engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name("desktop_qml") / "Main.qml")))
    if not engine.rootObjects():
        raise DesktopUnavailable(controller.tr("无法加载 Qt 界面。"))
    return engine


def _format_qt_probe_failure(returncode: int, stderr_text: str) -> str:
    lines = [line.strip() for line in (stderr_text or "").splitlines() if line.strip()]
    key_patterns = (
        "libxcb-cursor0",
        "xcb-cursor0",
        "wl_display",
        "cannot open shared object file",
        "could not connect to display",
        "could not load the qt platform plugin",
        "importerror",
        "oserror",
    )
    skip_prefixes = (
        "available platform plugins are:",
        "this application failed to start because",
    )
    selected = []
    for line in lines:
        lower = line.lower()
        if any(lower.startswith(prefix) for prefix in skip_prefixes):
            continue
        if any(pattern in lower for pattern in key_patterns):
            cleaned = line.removeprefix("qt.qpa.plugin:").strip()
            if cleaned and cleaned not in selected:
                selected.append(cleaned)
        if len(selected) >= 2:
            break
    if not selected:
        for line in lines:
            lower = line.lower()
            if any(lower.startswith(prefix) for prefix in skip_prefixes):
                continue
            cleaned = line.removeprefix("qt.qpa.plugin:").strip()
            if cleaned:
                selected.append(cleaned)
                break
    code_hint = f"SIGABRT ({returncode})" if returncode in (-6, 134) else f"exit {returncode}"
    detail = "; ".join(selected)
    if detail:
        if len(detail) > 240:
            detail = detail[:237] + "..."
        return f"{detail}; {code_hint}"
    return code_hint


def _probe_linux_qt_platform(timeout: float = _QT_PLATFORM_PROBE_TIMEOUT_SEC):
    """Run a short-lived child process to verify Qt QGuiApplication can initialize on Linux."""
    if getattr(sys, "frozen", False):
        command = [sys.executable, "--probe-qt-platform"]
    else:
        probe_code = (
            "import resource\n"
            "try:\n"
            "    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n"
            "except Exception:\n"
            "    pass\n"
            "from PySide6.QtGui import QGuiApplication\n"
            "app = QGuiApplication(['probe'])\n"
            "app.quit()\n"
        )
        command = [sys.executable, "-c", probe_code]
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def ensure_linux_qt_display(tr=None):
    """Ensure Linux has a usable Qt graphical display before constructing QGuiApplication."""
    if not sys.platform.startswith("linux"):
        return
    if tr is None:
        tr = translator(desktop_language())
    if not any(os.getenv(key) for key in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM")):
        raise DesktopUnavailable(tr("当前没有可用的图形显示。"))
    qpa = (os.getenv("QT_QPA_PLATFORM") or "").strip().lower()
    if qpa in _HEADLESS_QPA_PLATFORMS:
        return
    try:
        proc = _probe_linux_qt_platform()
    except subprocess.TimeoutExpired as exc:
        raise DesktopUnavailable(tr("Qt 图形显示探测超时。")) from exc
    except OSError as exc:
        raise DesktopUnavailable(
            tr("无法初始化 Qt 图形界面（{detail}）。", detail=str(exc))
        ) from exc
    if proc.returncode != 0:
        stderr_text = (
            proc.stderr.decode("utf-8", errors="replace")
            if isinstance(proc.stderr, (bytes, bytearray))
            else str(proc.stderr or "")
        )
        detail = _format_qt_probe_failure(proc.returncode, stderr_text)
        raise DesktopUnavailable(
            tr("无法初始化 Qt 图形界面（{detail}）。", detail=detail)
        )


def launch(args):
    ensure_linux_qt_display()
    app = QGuiApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)
    controller = DeviceController(args, desktop_language())
    controller.quitRequested.connect(app.quit)
    try:
        engine = _open_window(controller)
        window = engine.rootObjects()[0]
        try:
            controller.start()
            return app.exec()
        finally:
            controller.dispose()
            del window, engine
    finally:
        controller.dispose()


def smoke_test():
    """Load and render the bundled Qt Quick UI and Lua runtime without starting a device."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("QT_QUICK_BACKEND", "software")
    app = QGuiApplication([sys.argv[0]])
    controller = DeviceController([], "en")
    try:
        bundled_host = lr.bundled_host_library()
        bundled_aquarium = lr.bundled_aquarium_assets()
        if bundled_host is not None and bundled_aquarium is not None:
            host = lr.LuaHost(bundled_host)
            business, spk1 = bundled_aquarium
            lua_app = host.open_scene2d(business, spk1)
            try:
                lua_app.step(0)
                pixels = lua_app.rgb565_bytes()
                if len(pixels) != lr.WIDTH * lr.HEIGHT * 2 or not any(pixels):
                    raise DesktopUnavailable("Bundled pixel-art Lua aquarium did not render a frame")
            finally:
                lua_app.close()
        engine = _open_window(controller)
        try:
            app.processEvents()
            if engine.rootObjects()[0].grabWindow().isNull():
                raise DesktopUnavailable("Qt Quick did not render the desktop window")
        finally:
            del engine
    finally:
        controller.dispose()
