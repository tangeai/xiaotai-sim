#!/usr/bin/env python3
"""设备 RTC 主干运行时。

向入口提供少量生命周期方法；各协议状态机和媒体实现留在各自模块中。
"""

from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import platform
import re
import threading
import time

from app_paths import user_data_dir
from camera_video_source import (
    describe_video_source,
    probe_video_aspect_ratio,
    stream_camera_profile,
)
from desktop_events import emit
import media_diag
from media_formats import DEFAULT_AI_DOWN_AUDIO_FORMAT
from media_source import FileMediaSource
from rtc_ai_session import AiCallState
from rtc_call_session import CallState
from rtc_room import RoomSession
from rtc_voip_session import VoipCallState
from session_arbiter import SessionArbiter
from session_coordinator import SessionAdapter, SessionCoordinator, SessionKind
from session_router import SessionMessageRouter, TerminalController
from sim_version import DEVICE_SIM_VERSION
from tirtc_runtime import (
    ServiceKind,
    process_tirtc_runtime,
)
from voip_room_history import VoipRoomHistory

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuntimeConfig:
    device_id: str
    device_key: str
    client_id: str
    mqtt_token: str
    tirtc_endpoint: str
    voip_server: str
    ai_server: str
    call_server: str
    up_audio_file: str
    up_video_file: str
    down_media_dir: str
    up_audio_format: str = "alaw_8khz"
    down_audio_format: str = "alaw_8khz"
    up_video_format: str = "h264"
    down_video_format: str = "h264"
    hardware_audio: bool = False
    log_level: str = "info"
    device_server: str = ""
    recognition_server: str = ""
    ai_up_audio_format: str = ""
    ai_down_audio_format: str = ""
    ai_up_audio_file: str = ""
    file_media: bool = False
    voip_up_video_format: str = "h264"
    stream_video_size: str = ""


def _device_report_metadata() -> dict:
    machine = platform.machine().strip().lower() or "unknown"
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    return {
        "hardware": {
            "chip_model": machine,
            "board_model": "thingconnect-device-sim-py",
        },
        "firmware_version": DEVICE_SIM_VERSION,
    }


def _stream_presentation_env() -> dict:
    """按 STREAM_* 环境变量生成实时查看画布呈现字段；未设置或非法时省略。"""
    fields: dict = {}
    aspect = os.getenv("STREAM_ASPECT_RATIO", "").strip()
    if aspect:
        try:
            value = float(aspect)
            if math.isfinite(value) and value > 0:
                fields["aspect_ratio"] = value
            else:
                _LOGGER.warning("STREAM_ASPECT_RATIO 必须大于 0，已忽略")
        except ValueError:
            if re.fullmatch(r"[1-9][0-9]{0,3}:[1-9][0-9]{0,3}", aspect):
                fields["aspect_ratio"] = aspect
            else:
                _LOGGER.warning("STREAM_ASPECT_RATIO 仅支持正数或 宽:高，已忽略")
    object_fit = os.getenv("STREAM_OBJECT_FIT", "").strip().lower()
    if object_fit:
        if object_fit in ("fill", "contain", "cover"):
            fields["object_fit"] = object_fit
        else:
            _LOGGER.warning("STREAM_OBJECT_FIT 仅支持 fill/contain/cover，已忽略")
    rotation_env = os.getenv("STREAM_CAMERA_ROTATION", "").strip()
    if rotation_env:
        try:
            rotation = int(rotation_env)
        except ValueError:
            rotation = -1
        if rotation in (0, 90, 180, 270):
            fields["camera_rotation"] = rotation
        else:
            _LOGGER.warning("STREAM_CAMERA_ROTATION 仅支持 0/90/180/270，已忽略")
    for name, key in (("STREAM_HOR_MIRROR", "hor_mirror"),
                      ("STREAM_VERT_MIRROR", "vert_mirror")):
        value = os.getenv(name, "").strip().lower()
        if value:
            if value in ("1", "true", "yes", "on"):
                fields[key] = True
            elif value in ("0", "false", "no", "off"):
                fields[key] = False
            else:
                _LOGGER.warning("%s 必须是 true/false，已忽略", name)
    return fields


class DeviceRtcRuntime:
    """组合四个清晰模块，实现实时流被通话临时抢占的主干流程。"""

    def __init__(
        self,
        config: RuntimeConfig,
        stream,
        voip,
        ai,
        call,
        sdk_runtime=process_tirtc_runtime,
        *,
        creds_file=None,
    ):
        self.config = config
        self.stream = stream
        self.voip_module = voip
        self.ai_module = ai
        self.call_module = call
        self.sdk_runtime = sdk_runtime
        self._shutdown_lock = threading.Lock()
        self._shutdown = False
        self._lease_lock = threading.Lock()
        self._leases = {}
        self._rtc_generations = {}
        self._app_log_level = config.log_level
        for module in (stream, voip, ai, call):
            module.set_log_level(config.log_level)
        voip.configure_video(config.up_video_file)
        voip.configure_receive_dir(config.down_media_dir)
        voip.configure_media_formats(
            config.up_audio_format, config.down_audio_format,
            config.voip_up_video_format, config.down_video_format,
            input_video_format=config.up_video_format)
        configure_ai_receive_dir = getattr(ai, "configure_receive_dir", None)
        if callable(configure_ai_receive_dir):
            configure_ai_receive_dir(config.down_media_dir)
        self._ai_audio_file, self._ai_up_audio_format, self._ai_down_audio_format = \
            self._resolve_ai_defaults(config)
        self.sdk_runtime.set_log_level(config.log_level)
        self.sdk_runtime.register_service(
            ServiceKind.STREAM,
            stream.runtime_callbacks(),
            accepts_inbound=True,
            callback_guard=stream.callback_guard(),
        )
        self.sdk_runtime.register_service(
            ServiceKind.VOIP,
            voip.runtime_callbacks(),
            accepts_inbound=False,
            callback_guard=voip.callback_guard(),
        )
        self.sdk_runtime.register_service(
            ServiceKind.AI,
            ai.runtime_callbacks(),
            accepts_inbound=False,
            callback_guard=ai.callback_guard(),
        )
        self.sdk_runtime.register_service(
            ServiceKind.CALL,
            call.runtime_callbacks(),
            accepts_inbound=True,
            callback_guard=call.callback_guard(),
        )

        self._recognition_cancel = threading.Event()
        adapters = {
            SessionKind.RECOGNITION: SessionAdapter(self._recognition_cancel.clear, self._recognition_cancel.set),
            SessionKind.STREAM: SessionAdapter(self._start_stream, self._stop_stream),
            SessionKind.VOIP: SessionAdapter(self._start_voip, self._stop_voip),
            SessionKind.AI: SessionAdapter(self._start_ai, self._stop_ai),
            SessionKind.CALL: SessionAdapter(self._start_call, self._stop_call),
        }
        self.coordinator = SessionCoordinator(adapters)
        self.arbiter = SessionArbiter(self.coordinator)
        ai.set_session_end_callback(lambda: self._finish_async(SessionKind.AI))
        call.set_session_end_callback(lambda: self._finish_async(SessionKind.CALL))

        self.voip = VoipCallState(
            config.voip_server, config.device_id, config.mqtt_token,
            config.up_audio_file,
            before_start=lambda action: self._begin(
                SessionKind.VOIP, action),
            before_accept=lambda action: self._begin(
                SessionKind.VOIP, action, consume_pending=True),
            before_accept_ticket=lambda action, session_id: self._begin(
                SessionKind.VOIP, action, consume_pending=True,
                session_id=session_id),
            before_continue=lambda action: self._continue(
                SessionKind.VOIP, action),
            after_stop=lambda: self._finish_async(SessionKind.VOIP),
            video_capable=bool(config.up_video_file),
            room_history=VoipRoomHistory(
                (Path(creds_file).parent if creds_file else user_data_dir())
                / "voip_rooms.sqlite3",
                config.voip_server, config.device_id,
            ),
        )
        voip.set_session_end_callback(self.voip.on_session_end)
        self.ai = AiCallState(
            config.ai_server, config.device_id, config.mqtt_token,
            "" if config.hardware_audio else self._ai_audio_file,
            self._ai_up_audio_format, self._ai_down_audio_format,
            before_start=lambda action: self._begin(
                SessionKind.AI, action),
            after_stop=lambda: self._finish_async(SessionKind.AI),
        )
        self.call = CallState(
            config.call_server, config.device_id, config.mqtt_token,
            "" if config.hardware_audio else config.up_audio_file,
            config.up_video_file, config.down_media_dir, config.up_audio_format,
            config.up_video_format, config.down_video_format,
            before_start=lambda action: self._begin(
                SessionKind.CALL, action),
            before_accept=lambda action: self._begin(
                SessionKind.CALL, action, consume_pending=True),
            before_accept_ticket=lambda action, session_id: self._begin(
                SessionKind.CALL, action, consume_pending=True,
                session_id=session_id),
            before_continue=lambda action: self._continue(
                SessionKind.CALL, action),
            after_stop=lambda: self._finish_async(SessionKind.CALL),
        )
        self.room = RoomSession(config, sdk_runtime,
            lambda action: self._begin(SessionKind.ROOM, action),
            self._finish_room,
            lambda: self.arbiter.current in (None, SessionKind.ROOM) and self.arbiter.pending is None)
        adapters[SessionKind.ROOM] = SessionAdapter(self.room.start_service, self.room.stop_service)
        from audio_recognition import AudioRecognition
        from audio_recognition_runner import AudioRecognizer
        from image_recognition import ImageRecognizer
        from recognition_recorder import RecognitionRecorder
        rec_dir = os.path.join(config.down_media_dir, config.device_id)
        self.recognition = AudioRecognition(config.recognition_server, config.mqtt_token,
                                            rec_dir, device_id=config.device_id,
                                            capture=None if config.file_media else self._capture_recognition)
        self.recognition_recorder = RecognitionRecorder(
            self.recognition,
            self._acquire_recognition_lease,
            self._release_recognition_lease,
            self._open_recognition_audio_source,
            on_state=lambda state: emit(recorder=state),
        )
        self.recognition.recorder = self.recognition_recorder
        self.audio_recognizer = AudioRecognizer(
            self.recognition,
            file_media=config.file_media,
            acquire_lease=self._acquire_recognition_lease,
            release_lease=self._release_recognition_lease,
            on_state=lambda state: emit(audio_recognition=state),
        )
        self.recognition.audio_recognizer = self.audio_recognizer
        self.image_recognizer = ImageRecognizer(
            self.recognition,
            video_source=config.up_video_file,
            video_format=config.up_video_format,
            acquire_lease=self._acquire_image_recognition_lease,
            release_lease=self._release_recognition_lease,
            on_state=lambda state: emit(image_recognition=state),
        )
        self.recognition.image_recognizer = self.image_recognizer
        self.recognition_playback = None
        if not config.file_media and platform.system() == "Windows":
            from recognition_playback import RecognitionPlayback
            self.recognition_playback = RecognitionPlayback(self.recognition.download, self._play_recognition)
            self.recognition.audio_ready = self.recognition_playback.submit
        self.message_handler = SessionMessageRouter(
            self.arbiter, self.voip, self.call, room=self.room, recognition=self.recognition)
        self.terminal = TerminalController(
            self.arbiter, self.voip, self.ai, self.call,
            video_capable=bool(config.up_video_file), room=self.room, recognition=self.recognition,
            creds_file=creds_file, log_control=self._terminal_log_level,
            media_diag_control=media_diag.handle_command)

    def _terminal_log_level(self, args):
        from device_flow import set_log_level

        app_levels = ("off", "error", "warn", "info", "debug")
        if not args:
            return f"app={app_levels.index(self._app_log_level)} tirtc={self.sdk_runtime.sdk_log_level}"
        if len(args) == 2 and args[0] == "app" and args[1] in "0 1 2 3 4".split():
            level = app_levels[int(args[1])]
            for module in (self.stream, self.voip_module, self.ai_module, self.call_module, self.sdk_runtime):
                module.set_log_level(level)
            set_log_level(level)
            self._app_log_level = level
            return f"app={args[1]}"
        if len(args) == 2 and args[0] == "tirtc" and args[1] in map(str, range(18)):
            self.sdk_runtime.set_sdk_log_level(int(args[1]))
            return f"tirtc={args[1]}"
        return "用法：log-level / log-level app <0..4> / log-level tirtc <0..17>"

    def _play_recognition(self, filename, stop_event):
        from recognition_capture import play_wav
        from session_arbiter import SessionConflict
        from audio_device import select_speaker
        deadline = time.monotonic() + 120
        warned = False
        while not stop_event.is_set():
            try:
                lease = self.arbiter.begin(SessionKind.RECOGNITION, lambda: None,
                                           allow_room_preemption=False)
                break
            except SessionConflict:
                if not warned:
                    print("[recognition] 媒体资源忙，语音等待播放（最多120秒）", flush=True)
                    warned = True
                if time.monotonic() >= deadline:
                    raise ValueError("等待播放超时")
                stop_event.wait(0.1)
        else:
            raise ValueError("播放已取消")
        try:
            play_wav(filename, lambda: stop_event.is_set() or self._recognition_cancel.is_set(),
                     device=select_speaker())
        finally:
            self.arbiter.finish(SessionKind.RECOGNITION, lease.generation)

    def _acquire_recognition_session_lease(self, action_label: str):
        from session_arbiter import SessionConflict
        try:
            lease = self.arbiter.begin(SessionKind.RECOGNITION, lambda: None,
                                       allow_room_preemption=False)
        except SessionConflict:
            if self.arbiter.current == SessionKind.RECOGNITION:
                raise ValueError(f"AI 录音或语音播放进行中，请结束后再{action_label}") from None
            raise ValueError(f"通话、多人对讲或来电处理中，请结束后再{action_label}") from None
        return lease, self._recognition_cancel

    def _acquire_recognition_lease(self):
        return self._acquire_recognition_session_lease("录音识别")

    def _acquire_image_recognition_lease(self):
        return self._acquire_recognition_session_lease("拍照识图")

    def _release_recognition_lease(self, lease):
        self.arbiter.finish(SessionKind.RECOGNITION, lease.generation)

    def _open_recognition_audio_source(self):
        if self.config.file_media:
            from recognition_capture import FilePcmSource
            return FilePcmSource(self.config.up_audio_file, self.config.up_audio_format)
        from audio_device import select_mic
        from recognition_capture import MicPcmSource
        return MicPcmSource(device=select_mic())

    def _capture_recognition(self, stop_event):
        from recognition_capture import capture_pcm
        from session_arbiter import SessionConflict
        from audio_device import select_mic
        try:
            lease = self.arbiter.begin(SessionKind.RECOGNITION, lambda: None,
                                       allow_room_preemption=False)
        except SessionConflict:
            raise ValueError("通话、多人对讲或来电处理中，请结束后再录音识别") from None
        try:
            return capture_pcm(lambda: stop_event.is_set() or self._recognition_cancel.is_set(),
                               device=select_mic())
        finally:
            self.arbiter.finish(SessionKind.RECOGNITION, lease.generation)

    def start(self) -> None:
        self._print_media_config()
        c = self.config
        try:
            self.sdk_runtime.start(
                c.device_id,
                c.device_key,
                c.client_id,
                c.tirtc_endpoint or None,
            )
            if c.device_server:
                from device_flow import report_profiles
                metadata = _device_report_metadata()
                report_profiles(
                    c.device_server,
                    c.mqtt_token,
                    self.profiles(),
                    hardware=metadata["hardware"],
                    firmware_version=metadata["firmware_version"],
                )
            self._refresh_voip_contacts()
            self.coordinator.start_stream()
            self.room.start()
        except BaseException:
            try:
                self.shutdown()
            except BaseException as cleanup_error:
                print(
                    f"[device] 启动失败后的清理也失败: {cleanup_error}",
                    flush=True,
                )
            raise

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shutdown:
                return
            self._shutdown = True

        first_error = None
        try:
            media_diag.stop_periodic()
        except BaseException as exc:
            first_error = exc
        if getattr(self, "audio_recognizer", None) is not None:
            try:
                self.audio_recognizer.shutdown()
            except BaseException as exc:
                first_error = exc
        if getattr(self, "image_recognizer", None) is not None:
            try:
                self.image_recognizer.shutdown()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if getattr(self, "recognition_recorder", None) is not None:
            try:
                self.recognition_recorder.shutdown()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if self.recognition_playback is not None:
            self.recognition_playback.close()
        try:
            self.room.shutdown()
        except BaseException as exc:
            first_error = exc
        try:
            self.message_handler.shutdown()
        except BaseException as exc:
            if first_error is None:
                first_error = exc
        try:
            self.arbiter.shutdown()
        except BaseException as exc:
            if first_error is None:
                first_error = exc
        try:
            self.sdk_runtime.stop()
        except BaseException as exc:
            if first_error is None:
                first_error = exc
        if first_error is not None:
            raise first_error

    def run_cmd_loop(self, stop_event) -> None:
        self.terminal.run_cmd_loop(stop_event)

    def _finish_room(self):
        with self._lease_lock:
            lease = self._leases.get(SessionKind.ROOM)
        if lease is not None:
            self.arbiter.finish(SessionKind.ROOM, lease.generation)

    def _stream_camera_profile(self):
        return stream_camera_profile(self.config.stream_video_size)

    def _start_stream(self) -> None:
        c = self.config
        generation = self._activate_runtime(
            SessionKind.STREAM, ServiceKind.STREAM)
        try:
            echo = self.stream.configure_talkback(
                True, c.down_media_dir, c.device_id,
                playback=c.hardware_audio)
            video_profile = self._stream_camera_profile()
            self.stream.start_service(
                lambda: FileMediaSource(
                    c.up_video_file, c.up_audio_file,
                    audio_format=c.up_audio_format,
                    video_format=c.up_video_format, hardware_audio=c.hardware_audio, echo=echo,
                    video_profile=video_profile),
            )
        except BaseException:
            self._deactivate_runtime(
                SessionKind.STREAM, ServiceKind.STREAM, generation)
            self.stream.stop_service()
            raise

    def _print_media_config(self) -> None:
        """在首次启动时打印实际媒体源，便于确认参数覆盖。"""
        c = self.config
        video_source = describe_video_source(
            c.up_video_file, c.up_video_format, profile=self._stream_camera_profile())
        if c.hardware_audio:
            print(
                f"[device] 媒体配置: 视频={video_source}，"
                f"音频=本机麦克风/扬声器（本地 PCM 16k，"
                f"线上 {c.up_audio_format}/{c.down_audio_format}）",
                flush=True,
            )
            print(f"[device] AI 对讲: 上行={self._ai_up_audio_format}，"
                  f"下行={self._ai_down_audio_format}", flush=True)
            return

        print("[device] 媒体配置:", flush=True)
        print(
            f"[device]   推流 / VoIP / 设备互呼: "
            f"音频={c.up_audio_file} ({c.up_audio_format})，"
            f"视频={video_source}",
            flush=True,
        )
        print(
            f"[device]   AI 对讲: 音频={self._ai_audio_file} "
            f"上行={self._ai_up_audio_format}，下行={self._ai_down_audio_format}",
            flush=True,
        )

    def _stop_stream(self) -> None:
        self._deactivate_runtime(
            SessionKind.STREAM, ServiceKind.STREAM)
        self.stream.stop_service()

    def _start_voip(self) -> None:
        c = self.config
        generation = self._activate_runtime(
            SessionKind.VOIP, ServiceKind.VOIP)
        try:
            self.voip_module.start_service(c.device_id)
            self.voip_module.configure_video(c.up_video_file)
            self.voip_module.configure_receive_dir(c.down_media_dir)
            if c.hardware_audio:
                self.voip_module.configure_hardware_audio(
                    True, fmt=c.up_audio_format)
        except BaseException:
            self._deactivate_runtime(
                SessionKind.VOIP, ServiceKind.VOIP, generation)
            self.voip_module.stop_service()
            raise

    def _stop_voip(self) -> None:
        self._deactivate_runtime(
            SessionKind.VOIP, ServiceKind.VOIP)
        self.voip_module.stop_service()

    def _start_ai(self) -> None:
        generation = self._activate_runtime(
            SessionKind.AI, ServiceKind.AI)
        try:
            self.ai_module.start_service()
        except BaseException:
            self._deactivate_runtime(
                SessionKind.AI, ServiceKind.AI, generation)
            self.ai_module.stop_service()
            raise

    def _stop_ai(self) -> None:
        self._deactivate_runtime(SessionKind.AI, ServiceKind.AI)
        try:
            self.ai_module.stop_service()
        finally:
            emit(ai_caption=None)

    def _start_call(self) -> None:
        c = self.config
        generation = self._activate_runtime(
            SessionKind.CALL, ServiceKind.CALL)
        try:
            self.call_module.start_service()
            if c.hardware_audio:
                self.call_module.configure_hardware_audio(
                    True, fmt=c.up_audio_format)
        except BaseException:
            self._deactivate_runtime(
                SessionKind.CALL, ServiceKind.CALL, generation)
            self.call_module.stop_service()
            raise

    def _stop_call(self) -> None:
        self._deactivate_runtime(SessionKind.CALL, ServiceKind.CALL)
        self.call_module.stop_service()

    def _activate_runtime(
        self, kind: SessionKind, service: ServiceKind
    ) -> int:
        generation = self.sdk_runtime.activate(service)
        self._rtc_generations[kind] = generation
        return generation

    def _deactivate_runtime(
        self,
        kind: SessionKind,
        service: ServiceKind,
        generation: int | None = None,
    ) -> None:
        active_generation = self._rtc_generations.pop(kind, None)
        if generation is not None:
            active_generation = generation
        if active_generation is not None:
            self.sdk_runtime.deactivate(service, active_generation)

    def profiles(self) -> dict:
        """按实际配置生成实时流、设备互呼和微信 VoIP 场景。"""
        from media_formats import AUDIO_FORMATS, VIDEO_FORMATS
        from tirtc_sdk import AUDIO_STREAM_ID, VIDEO_STREAM_ID
        from rtc_stream import TALKBACK_STREAM_ID
        c = self.config
        up, down = AUDIO_FORMATS[c.up_audio_format], AUDIO_FORMATS[c.down_audio_format]
        video = [VIDEO_FORMATS[c.up_video_format].codec] if c.up_video_file else []
        stream = {
            "up_audio_streamid": AUDIO_STREAM_ID, "up_video_streamid": VIDEO_STREAM_ID,
            "down_audio_streamid": TALKBACK_STREAM_ID, "down_video_streamid": 15,
            "up_audio_mt": [up.codec], "up_video_mt": video,
            "down_audio_mt": ["alaw"], "down_video_mt": [],
            "audio_rate": up.sample_rate, "audio_channels": 1,
        }
        presentation = _stream_presentation_env()
        if "aspect_ratio" not in presentation:
            aspect_ratio = probe_video_aspect_ratio(
                c.up_video_file, c.up_video_format, profile=self._stream_camera_profile())
            if aspect_ratio is not None:
                stream["aspect_ratio"] = aspect_ratio
        stream.update(presentation)
        profiles = {
            "stream": stream,
            "call": {
                "up_audio_mt": [up.codec], "up_video_mt": list(video),
                "down_audio_mt": [down.codec],
                "down_video_mt": [VIDEO_FORMATS[c.down_video_format].codec] if video else [],
                "audio_rate": down.sample_rate, "audio_channels": 1,
                "no_video": not bool(video),
            },
        }
        import rtc_voip
        profiles["voip"] = rtc_voip.build_profile(
            bool(video), up_video_format=c.voip_up_video_format,
            down_video_format=c.down_video_format,
            down_audio_format=c.down_audio_format, video_source=c.up_video_file)
        return profiles

    def _refresh_voip_contacts(self) -> None:
        """统一 Profile 上报完成后刷新微信 VoIP 联系人。"""
        callers = self.voip_module.refresh_contacts(self.config.voip_server, self.config.mqtt_token)
        if callers:
            self.voip.replace_callers(callers)

    def _finish_async(self, kind: SessionKind) -> None:
        """SDK 回调线程只提交业务结束，不在回调栈中切换媒体连接。"""
        with self._lease_lock:
            lease = self._leases.get(kind)
        self.arbiter.finish_async(
            kind, lease.generation if lease is not None else None)

    def _store_lease(self, lease) -> None:
        with self._lease_lock:
            self._leases[lease.kind] = lease

    def _begin(self, kind: SessionKind, action, **kwargs):
        lease = self.arbiter.begin(
            kind, action, lease_ready=self._store_lease, **kwargs)
        self._store_lease(lease)
        return lease

    def _continue(self, kind: SessionKind, action, **kwargs):
        lease = self.arbiter.continue_session(
            kind, action, lease_ready=self._store_lease, **kwargs)
        self._store_lease(lease)
        return lease

    @staticmethod
    def _resolve_ai_defaults(config: RuntimeConfig) -> tuple[str, str, str]:
        """Resolve AI media independently of the shared downlink format."""
        from ai_audio_codec import resolve_default_ai_up_audio_format
        ai_up = resolve_default_ai_up_audio_format(
            with_mic=config.hardware_audio,
            explicit_format=config.ai_up_audio_format or None,
            up_audio_format=config.up_audio_format,
        )
        return (config.ai_up_audio_file or config.up_audio_file,
                ai_up,
                config.ai_down_audio_format or DEFAULT_AI_DOWN_AUDIO_FORMAT)
