#!/usr/bin/env python3
"""MQTT 业务消息组合路由与统一终端命令入口。"""

import os
import queue
import select
import sys
import threading

from callback_work_queue import CallbackWorkQueue
from call_type_policy import CallTypeError, VideoUnavailableError, resolve_call_type
from desktop_events import emit, emit_contacts
from device_credentials import apply_serial_identity, parse_credentials_command
from endpoint_settings import handle_endpoint_command
import media_diag
from session_arbiter import IncomingDecision
from session_coordinator import SessionKind
from terminal_ui import print_box

PENDING_CALL_TTL_SEC = 45.0
TERMINAL_COMMAND_QUEUE_SIZE = 32


class SessionMessageRouter:
    """保持各协议状态机独立，只转发其所属的 MQTT 消息。"""

    def __init__(self, arbiter, voip, call, room=None, recognition=None):
        self.recognition = recognition
        self.room = room
        self.arbiter = arbiter
        self.voip = voip
        self.call = call
        self._reject_work = CallbackWorkQueue(
            "session-reject-http",
            self._run_io,
            self._warn,
            maxsize=32,
        )
        self._refresh_work = CallbackWorkQueue(
            "session-refresh-http",
            self._run_io,
            self._warn,
            maxsize=1,
        )
        self._room_ended_work = CallbackWorkQueue(
            "voip-room-ended-http", self._run_io, self._warn, maxsize=32,
        )
        self._reject_work.start()
        self._refresh_work.start()
        self._room_ended_work.start()
        self._timer_lock = threading.Lock()
        self._pending_timers = {}
        set_reject_submitter = getattr(
            self.voip, "set_reject_submitter", None)
        if callable(set_reject_submitter):
            set_reject_submitter(self._submit_voip_reject)
        set_room_ended_submitter = getattr(self.voip, "set_room_ended_submitter", None)
        if callable(set_room_ended_submitter):
            set_room_ended_submitter(
                lambda callback, room: self._submit_io(
                    self._room_ended_work, "微信房间结束确认", callback, room,
                ),
            )
        set_callers_refresh_submitter = getattr(
            self.voip, "set_callers_refresh_submitter", None)
        if callable(set_callers_refresh_submitter):
            set_callers_refresh_submitter(
                lambda callback:
                    self._submit_io(
                        self._refresh_work,
                        "VoIP 授权列表刷新",
                        callback,
                    ))

    def shutdown(self) -> None:
        with self._timer_lock:
            timers = list(self._pending_timers.values())
            self._pending_timers.clear()
        for timer in timers:
            timer.cancel()
        for timer in timers:
            if timer.is_alive() and timer is not threading.current_thread():
                timer.join()
        self._refresh_work.stop()
        self._reject_work.stop()
        self._room_ended_work.stop(discard_pending=True)

    def wait_for_idle(self) -> None:
        """测试和有序关闭使用；MQTT 回调本身不等待 HTTP。"""
        self._reject_work.drain()
        self._refresh_work.drain()
        self._room_ended_work.drain()

    @staticmethod
    def _warn(message: str) -> None:
        print(f"[router] {message}", flush=True)

    @staticmethod
    def _run_io(item) -> None:
        label, callback, args = item
        try:
            callback(*args)
        except BaseException as exc:
            print(f"[router] {label}任务失败: {exc}", flush=True)

    def _submit_io(
        self,
        work: CallbackWorkQueue,
        label: str,
        callback,
        *args,
    ) -> bool:
        submitted = work.submit((label, callback, args))
        if not submitted:
            print(f"[router] {label}任务未提交：队列已满或已停止", flush=True)
        return submitted

    def _submit_device_reject(self, payload, reason: str) -> None:
        self._submit_io(
            self._reject_work,
            "设备忙线拒接",
            self.call.reject_incoming,
            dict(payload),
            reason,
        )

    def _submit_voip_reject(self, payload, reason: int) -> None:
        self._submit_io(
            self._reject_work,
            "VoIP 忙线拒接",
            self.voip.reject_incoming,
            dict(payload),
            reason,
        )

    def _arm_pending_expiry(self, kind, session_id: str, state) -> None:
        def expire():
            try:
                if state.expire_pending(session_id):
                    self.arbiter.clear_pending(kind, session_id)
            finally:
                with self._timer_lock:
                    if self._pending_timers.get(kind) is timer:
                        self._pending_timers.pop(kind, None)

        timer = threading.Timer(PENDING_CALL_TTL_SEC, expire)
        timer.daemon = True
        with self._timer_lock:
            previous = self._pending_timers.pop(kind, None)
            self._pending_timers[kind] = timer
        if previous is not None:
            previous.cancel()
        timer.start()

    def on_recognition_notification(self, message):
        if self.recognition is not None:
            self.recognition.on_notification(message)

    def on_room_assignment_changed(self, payload=None):
        if self.room is not None:
            self.room.sync()

    def on_mqtt_connected(self):
        self.on_room_assignment_changed()

    def on_call_incoming(self, payload):
        room_id = payload.get("wx_room_id", "")
        if not room_id:
            self._submit_voip_reject(payload, 7)
            return
        admit = getattr(self.voip, "admit_room_notification", None)
        if callable(admit) and admit(payload) is False:
            return
        decision = self.arbiter.admit_incoming(
            SessionKind.VOIP, room_id, PENDING_CALL_TTL_SEC)
        if decision == IncomingDecision.DUPLICATE:
            return
        if decision == IncomingDecision.CURRENT:
            # 本设备外呼的回铃也经由同一个 MQTT 方法到达。
            matches_active_room = getattr(self.voip, "matches_active_room", None)
            if (callable(matches_active_room)
                    and matches_active_room(room_id) is True):
                return
            if self.voip.is_active():
                self.voip.on_call_incoming(payload)
            else:
                self._submit_voip_reject(payload, 5)
            return
        if decision == IncomingDecision.BUSY:
            self._submit_voip_reject(payload, 5)
            return
        try:
            self.voip.on_call_incoming(payload, replace_pending=True)
        except BaseException:
            self.arbiter.clear_pending(SessionKind.VOIP, room_id)
            raise
        if (not self.voip.has_pending()
                and self.arbiter.current != SessionKind.VOIP):
            self.arbiter.clear_pending(SessionKind.VOIP, room_id)
        else:
            self._arm_pending_expiry(SessionKind.VOIP, room_id, self.voip)
    def on_callers_update(self): self.voip.on_callers_update()
    def on_call_cancel(self, payload):
        room_id = payload.get("wx_room_id", "")
        cancellation = self.voip.on_call_cancel(payload)
        if "wx_app_id" in payload:
            if isinstance(cancellation, tuple):
                room, matched, report_now = cancellation
                if matched:
                    self.arbiter.clear_pending(SessionKind.VOIP, room_id)
                if report_now:
                    self.voip.submit_room_ended(room)
        elif room_id and not self.voip.has_pending():
            self.arbiter.clear_pending(SessionKind.VOIP, room_id)
    def on_device_call_incoming(self, payload):
        room_id = payload.get("room_id", "")
        if not room_id:
            self._submit_device_reject(payload, "invalid")
            return
        decision = self.arbiter.admit_incoming(
            SessionKind.CALL, room_id, PENDING_CALL_TTL_SEC)
        if decision == IncomingDecision.DUPLICATE:
            return
        if decision != IncomingDecision.PENDING:
            self._submit_device_reject(payload, "busy")
            return
        try:
            self.call.on_device_call_incoming(payload)
        except BaseException:
            self.arbiter.clear_pending(SessionKind.CALL, room_id)
            raise
        if not self.call.has_pending():
            self.arbiter.clear_pending(SessionKind.CALL, room_id)
        else:
            self._arm_pending_expiry(SessionKind.CALL, room_id, self.call)
    def on_room_cancel(self, payload):
        room_id = payload.get("room_id", "")
        self.call.on_room_cancel(payload)
        if not self.call.has_pending():
            self.arbiter.clear_pending(SessionKind.CALL, room_id)
    def on_device_call_reject(self, payload):
        room_id = payload.get("room_id", "")
        self.call.on_device_call_reject(payload)
        if not self.call.has_pending():
            self.arbiter.clear_pending(SessionKind.CALL, room_id)
    def on_device_callers_update(self): self.call.on_device_callers_update()
    def on_device_callers_update_payload(self, payload): self.call.on_device_callers_update(payload)
    def on_callee_answered(self, payload): self.call.on_callee_answered(payload)


class TerminalController:
    """唯一读取 stdin 的组件；命令执行仍委派给各业务状态机。"""

    # https://github.com/tangeai/xiaotai/blob/main/docs/development/SERIAL_COMMANDS.md
    _FIRMWARE_ONLY_COMMANDS = (
        ("wifi-change", "wifi-set <SSID> <密码>", "wifi-clear", "wificlear"),
        ("ntp-show", "ntp-set <域名或IPv4地址>", "ntp-reset"),
        ("task-diag", "voice-config <50..990>", "voice-diag [5..30]", "voice-test self-test"),
        ("face-animation [on|off]", "video-submit pause|resume|show"),
        ("audio-trace arm|stop|status|dump|clear", "audio-capture arm|stop|status|dump|clear"),
        ("camera-snapshot", "video-capture", "downlink-capture"),
        ("ota-check", "ota-status"),
    )
    _FIRMWARE_ONLY_NAMES = frozenset(
        syntax.split(maxsplit=1)[0] for row in _FIRMWARE_ONLY_COMMANDS for syntax in row
    )

    _COMMAND_ALIASES = {
        "w": "wxcall",
        "a": "accept",
        "r": "reject",
        "h": "hangup",
        "e": "exit",
        "quit": "exit",
        "ct": "contact",
    }

    @classmethod
    def firmware_only_message(cls, name: str) -> str:
        if name in cls._FIRMWARE_ONLY_NAMES:
            return f"模拟器不支持此命令：{name}"
        return ""

    def __init__(self, arbiter, voip, ai, call, video_capable: bool = True, room=None,
                 recognition=None, creds_file=None, log_control=None,
                 media_diag_control=None):
        self.recognition = recognition
        self.room = room
        self.arbiter = arbiter
        self.voip = voip
        self.ai = ai
        self.call = call
        self._video_capable = bool(video_capable)
        self._pending_selection = None
        self._stdin_source = None
        self._stdin_buffer = bytearray()
        self._stdin_eof = False
        self._command_state_lock = threading.Lock()
        self._commands_outstanding = 0
        self.restart_requested = False
        self.creds_file = creds_file
        self.log_control = log_control
        self.media_diag_control = (
            media_diag.handle_command if media_diag_control is None else media_diag_control
        )

    def run_cmd_loop(self, stop_event) -> None:
        self._print_help()
        commands = queue.Queue(maxsize=TERMINAL_COMMAND_QUEUE_SIZE)
        reader_done = threading.Event()
        with self._command_state_lock:
            self._commands_outstanding = 0
        reader = threading.Thread(
            target=self._read_commands,
            args=(stop_event, commands, reader_done),
            daemon=True,
            name="terminal-input",
        )
        reader.start()
        try:
            while not stop_event.is_set():
                try:
                    line = commands.get(timeout=0.2)
                except queue.Empty:
                    if reader_done.is_set():
                        break
                    continue
                try:
                    self.execute(line, stop_event)
                except Exception as exc:
                    print(f"[terminal] 命令执行失败: {exc}", flush=True)
                finally:
                    with self._command_state_lock:
                        self._commands_outstanding -= 1
                    commands.task_done()
        finally:
            if self.media_diag_control is media_diag.handle_command:
                media_diag.stop_periodic()
            reader.join(timeout=0.5)
            with self._command_state_lock:
                self._commands_outstanding = 0

    def _read_commands(self, stop_event, commands, reader_done) -> None:
        try:
            self._read_commands_until_stopped(stop_event, commands)
        except Exception as exc:
            print(f"[terminal] 输入线程失败: {exc}", flush=True)
            if self._stdin_is_tty():
                stop_event.set()
        finally:
            reader_done.set()

    def _read_commands_until_stopped(self, stop_event, commands) -> None:
        while not stop_event.is_set():
            try:
                raw_line = self._readline(stop_event)
            except EOFError:
                raw_line = ""
            if raw_line is None:
                continue
            if stop_event.is_set():
                break
            if raw_line == "":
                if os.environ.get("XIAOTAI_DESKTOP_WORKER") == "1" or self._stdin_is_tty():
                    print("[terminal] 终端输入已结束，正在退出…", flush=True)
                    stop_event.set()
                break
            line = raw_line.strip()
            if not line:
                continue
            if self._is_exit_command(line):
                stop_event.set()
                break
            with self._command_state_lock:
                queued = self._commands_outstanding > 0
                try:
                    commands.put_nowait(line)
                except queue.Full:
                    submitted = False
                else:
                    self._commands_outstanding += 1
                    submitted = True
            if not submitted:
                print("[terminal] 待执行命令过多，本条指令未提交", flush=True)
                continue
            if queued:
                print("[terminal] 前一条命令执行中，新指令已排队", flush=True)

    @classmethod
    def _is_exit_command(cls, line: str) -> bool:
        command = line.split(maxsplit=1)[0].lower()
        return cls._COMMAND_ALIASES.get(command, command) == "exit"

    @staticmethod
    def _stdin_is_tty() -> bool:
        try:
            return bool(sys.stdin.isatty())
        except (AttributeError, OSError, ValueError):
            return False

    def _readline(self, stop_event):
        """Read one command while remaining interruptible during shutdown."""
        if os.environ.get("XIAOTAI_DESKTOP_WORKER") == "1" and os.name == "nt":
            return sys.stdin.readline()
        if os.name == "nt":
            import msvcrt

            chars = []
            while not stop_event.is_set():
                if not msvcrt.kbhit():
                    stop_event.wait(0.1)
                    continue
                char = msvcrt.getwch()
                if char in ("\r", "\n"):
                    print()
                    return "".join(chars) + "\n"
                if char == "\003":
                    stop_event.set()
                    return None
                if char in ("\000", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    continue
                if char == "\b":
                    if chars:
                        chars.pop()
                        print("\b \b", end="", flush=True)
                    continue
                chars.append(char)
                print(char, end="", flush=True)
            return None

        source = sys.stdin
        if source is not self._stdin_source:
            self._stdin_source = source
            self._stdin_buffer.clear()
            self._stdin_eof = False

        line = self._pop_stdin_line(source)
        if line is not None:
            return line

        try:
            fd = source.fileno()
            ready, _, _ = select.select([fd], [], [], 0.2)
        except (AttributeError, OSError, TypeError, ValueError):
            return source.readline()
        if not ready:
            return None
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            return None
        if chunk:
            self._stdin_buffer.extend(chunk)
        else:
            self._stdin_eof = True
        return self._pop_stdin_line(source)

    def _pop_stdin_line(self, source):
        newline = self._stdin_buffer.find(b"\n")
        if newline >= 0:
            raw_line = bytes(self._stdin_buffer[:newline + 1])
            del self._stdin_buffer[:newline + 1]
            return self._decode_stdin(raw_line, source)
        if not self._stdin_eof:
            return None
        if not self._stdin_buffer:
            return ""
        raw_line = bytes(self._stdin_buffer)
        self._stdin_buffer.clear()
        return self._decode_stdin(raw_line, source)

    @staticmethod
    def _decode_stdin(raw_line: bytes, source) -> str:
        encoding = getattr(source, "encoding", None) or "utf-8"
        try:
            return raw_line.decode(encoding, errors="replace")
        except LookupError:
            return raw_line.decode("utf-8", errors="replace")

    def execute(self, line: str, stop_event) -> None:
        try:
            self._execute(line, stop_event)
        except CallTypeError as exc:
            self._pending_selection = None
            emit(call_error="video_unavailable" if isinstance(exc, VideoUnavailableError)
                 else "failed")
            print(f"[terminal] {exc}", flush=True)

    def _execute(self, line: str, stop_event) -> None:
        line = line.strip()
        words = line.split(maxsplit=1)
        if not words:
            return
        if words[0].lower() == "ap_cmd":
            if len(words) == 1:
                print("[terminal] 用法：ap_cmd <应用命令>", flush=True)
                return
            line = words[1]
            words = line.split(maxsplit=1)
        name = words[0].lower()
        if name in ("ep-show", "ep-set", "ep-reset", "restart", "tirtc-set", "tirtc-clear"):
            def report(message):
                print(f"[terminal] {message}", flush=True)

            def restart():
                self.restart_requested = True
                emit(restart_requested=True)
                stop_event.set()

            if name == "restart":
                if len(words) == 1:
                    report("正在重启。")
                    restart()
                else:
                    report("用法：restart")
            elif name in ("tirtc-set", "tirtc-clear"):
                if self.creds_file is None:
                    report("此会话没有可用的设备凭证存储。")
                else:
                    try:
                        identity = parse_credentials_command(line)
                    except ValueError as exc:
                        report(str(exc))
                    else:
                        if apply_serial_identity(identity, self.creds_file, report):
                            report("正在重启。")
                            restart()
            else:
                handle_endpoint_command(line, report, restart)
            return
        if name == "log-level" and self.log_control is not None:
            print(f"[terminal] {self.log_control(line.split()[1:])}", flush=True)
            return
        if name == "media-diag" and self.media_diag_control is not None:
            response = self.media_diag_control(line.split()[1:])
            if response:
                prefix = "" if response.startswith("[media-diag]") else "[terminal] "
                print(f"{prefix}{response}", flush=True)
            return
        firmware_only_message = self.firmware_only_message(name)
        if firmware_only_message:
            print(f"[terminal] {firmware_only_message}", flush=True)
            return
        if words[0] == "recognize" and self.recognition is not None:
            argument = words[1] if len(words) == 2 else ""
            if argument.split(maxsplit=1)[:1] == ["record"]:
                self.recognition.command(argument, stop_event=stop_event)
            else:
                self.recognition.command(argument)
            return
        parts = line.split()
        if name in ("wechat-call", "device-call"):
            import shlex
            try:
                arguments = shlex.split(line)
            except ValueError:
                arguments = []
            if len(arguments) not in ((1, 2) if name == "wechat-call" else (2,)):
                print(f'用法：{name} "联系人名称"', flush=True)
                return
            target = arguments[1] if len(arguments) == 2 else None
            contacts = (self.voip.list_callers() if name == "wechat-call"
                        else self.call.do_list_contacts())
            self._pending_selection = None
            for contact in contacts or ():
                if name == "device-call" and (contact.get("type") != "device"
                                               or not contact.get("device_id")):
                    continue
                if target is None or target in (contact.get("remark"), contact.get("device_id"),
                                                  contact.get("wx_open_id")):
                    self._dial_contact(contact, self._parse_call_type(None))
                    return
            print("[terminal] 找不到匹配的联系人", flush=True)
            return
        if name in ("status", "call-status"):
            import rtc_call, rtc_voip
            owner, pending, generation = self.arbiter.status()
            state = (rtc_call.get_state() if owner == SessionKind.CALL else
                     rtc_voip.get_state() if owner == SessionKind.VOIP else
                     "RINGING" if pending else "ACTIVE" if owner else "IDLE")
            print(f"[terminal] owner={owner.value if owner else '-'} "
                  f"pending={pending.value if pending else '-'} state={state} generation={generation}", flush=True)
            return
        if name == "version":
            from device_rtc_runtime import DEVICE_SIM_VERSION
            from tirtc_sdk import TiRtcGetVersion
            print(f"[terminal] 模拟器 {DEVICE_SIM_VERSION} TiRTC {TiRtcGetVersion().decode()}", flush=True)
            return
        if name in ("wechat-answer", "device-answer"):
            kind = SessionKind.VOIP if name == "wechat-answer" else SessionKind.CALL
            if self.arbiter.has_pending(kind):
                (self.voip.accept if kind == SessionKind.VOIP else self.call.do_accept)()
            else:
                print("[terminal] 当前没有对应类型的来电", flush=True)
            return
        if name == "ai-stop":
            if self.arbiter.current == SessionKind.AI:
                self.ai.hangup()
            return
        if name == "call-hangup":
            if self.arbiter.current == SessionKind.VOIP:
                self.voip.cancel()
            elif self.arbiter.current == SessionKind.CALL:
                self.call.end_call()
            else:
                print("[terminal] 当前没有通话", flush=True)
            return
        if name == "room-sync" and self.room is not None:
            self.room.sync()
            return
        if name == "lua-send" and len(parts) == 3:
            try:
                value = int(parts[2])
            except ValueError:
                return
            if -0x80000000 <= value <= 0x7fffffff:
                self.call.send_script_message(parts[1][:6], value)
            return
        if name == "lua-contacts":
            contacts = self.call.do_list_contacts() or []
            emit_contacts("call", contacts)
            return
        product_commands = {
            "ai-start": ["aicall"], "call-answer": ["accept"],
            "room-talk-start": ["room", "ptt", "down"], "room-talk-stop": ["room", "ptt", "up"],
            "room-join": ["room", "join"], "room-leave": ["room", "leave"], "room-status": ["room", "status"],
        }
        if name in product_commands:
            parts = product_commands[name] + parts[1:]
        if self.room is not None and self.room.command(parts):
            return
        command = self._COMMAND_ALIASES.get(parts[0].lower(), parts[0].lower())
        if command in ("mic", "volume"):
            import desktop_sound
            if command == "mic" and parts[1:] in (["on"], ["off"]):
                desktop_sound.muted = parts[1] == "off"
                emit(muted=desktop_sound.muted)
            elif (command == "volume" and len(parts) == 2 and parts[1].isascii()
                  and parts[1].isdigit() and len(parts[1]) <= 3 and int(parts[1]) <= 100):
                desktop_sound.volume = int(parts[1])
                emit(volume=desktop_sound.volume)
            else:
                print("用法：mic on/off 或 volume 0–100", flush=True)
            return
        if self._pending_selection:
            if self._try_execute_pending_selection(parts):
                return
        if command == "wxcall":
            self._pending_selection = None
            self._handle_wxcall(parts)
        elif command == "aicall":
            import desktop_sound
            if desktop_sound.muted:
                print("麦克风已关闭，请先开启麦克风。", flush=True)
                return
            self._pending_selection = None
            self.ai.call()
        elif command == "call":
            self._pending_selection = None
            self._handle_call(parts)
        elif command == "accept":
            self._pending_selection = None
            self._accept()
        elif command == "reject":
            self._pending_selection = None
            self._reject(parts[1] if len(parts) >= 2 else "decline")
        elif command == "cancel":
            self._pending_selection = None
            self._cancel()
        elif command == "hangup":
            self._pending_selection = None
            current = self.arbiter.current
            if current == SessionKind.VOIP:
                self.voip.hangup()
            elif current == SessionKind.AI:
                self.ai.hangup()
            elif current == SessionKind.CALL:
                self.call.do_hangup()
            elif current in (None, SessionKind.STREAM) and self.call.has_room():
                # 进程重启后，room 命令能恢复 call-server 房间，但此时协调器
                # 仍处于 STREAM。以房间状态兜底，确保服务端房间可以被挂断。
                self.call.do_hangup()
            else:
                print("[terminal] 当前没有通话", flush=True)
        elif command == "contact":
            self._pending_selection = None
            self._execute_contact_command(parts)
        elif command == "room":
            self._pending_selection = None
            self.call.do_query_room()
        elif command == "help":
            self._pending_selection = None
            self._print_help()
        elif command == "exit":
            self._pending_selection = None
            stop_event.set()
        else:
            self._pending_selection = None
            print("[terminal] 未知命令，输入 help 查看命令", flush=True)

    def _execute_contact_command(self, parts: list[str]) -> None:
        usage = "ct list|pending | ct add|accept|reject|del <device_id> | ct remark <peer_id> [备注]"
        if len(parts) < 2:
            print(f"[terminal] 用法: {usage}", flush=True)
            return
        action = parts[1].lower()
        if action in ("list", "ls"):
            self.call.do_list_contacts()
            return
        if action == "pending":
            self.call.do_list_pending_contacts()
            return
        if action not in ("add", "accept", "reject", "del", "delete", "remark"):
            print(f"[terminal] 用法: {usage}", flush=True)
            return
        if len(parts) < 3:
            target_name = "peer_id" if action == "remark" else "device_id"
            print(f"[terminal] 用法: contact/ct {action} <{target_name}>", flush=True)
            return
        peer_id = parts[2]
        if action == "remark":
            self.call.do_remark(peer_id, " ".join(parts[3:]))
        elif action == "add":
            self.call.do_add_contact(peer_id)
        elif action in ("accept", "reject"):
            self.call.do_respond_contact(peer_id, action == "accept")
        else:
            self.call.do_delete_contact(peer_id)

    def _dial_wxcall(self, index_text: str, call_type: str) -> None:
        callers = self.voip.list_callers()
        self.voip.do_call(callers[int(index_text)], call_type)
        self._pending_selection = None

    def _handle_wxcall(self, parts) -> None:
        call_type = self._parse_call_type(parts[2] if len(parts) >= 3 else None)
        if len(parts) == 1:
            self._show_wxcall_selection(call_type)
            return
        if len(parts) == 2 and parts[1].lower() in ("video", "audio"):
            self._show_wxcall_selection(self._parse_call_type(parts[1]))
            return
        try:
            self._dial_wxcall(parts[1], call_type)
        except (ValueError, IndexError):
            print("[terminal] 无效的 VoIP 联系人下标", flush=True)

    def _handle_call(self, parts) -> None:
        call_type = self._parse_call_type(parts[2] if len(parts) >= 3 else None)
        if len(parts) == 1:
            self._show_call_selection(call_type)
            return
        if len(parts) == 2 and parts[1].lower() in ("video", "audio"):
            self._show_call_selection(self._parse_call_type(parts[1]))
            return
        target = parts[1]
        if target.isdigit():
            if self._dial_contact_index(int(target), call_type):
                return
            print("[terminal] 无效的联系人下标，输入 call 查看列表", flush=True)
            return
        if self._dial_contact_target(target, call_type):
            return
        self.call.do_call(target, call_type)

    def _try_execute_pending_selection(self, parts) -> bool:
        if not parts[0].isdigit():
            return False
        call_type = self._pending_selection["call_type"]
        if len(parts) >= 2:
            call_type = self._parse_call_type(parts[1])
        if self._pending_selection["kind"] == "wxcall":
            try:
                self._dial_wxcall(parts[0], call_type)
                return True
            except (ValueError, IndexError):
                return False
        if self._pending_selection["kind"] == "call":
            return self._dial_contact_index(int(parts[0]), call_type)
        return False

    def _show_wxcall_selection(self, call_type: str) -> None:
        callers = self.voip.list_callers()
        self._pending_selection = {"kind": "wxcall", "call_type": call_type}
        emit_contacts("wxcall", callers)
        rows = []
        for index, caller in enumerate(callers):
            remark = caller.get("remark", "")
            openid = caller.get("wx_open_id", "?")
            if rows:
                rows.append("")
            rows.extend((
                f"[{index}] remark={remark or '未命名'}",
                f"    wx_open_id={openid}",
            ))
        print_box(f"微信联系人列表（共 {len(callers)} 条）", rows)
        print(f"[terminal] 输入序号发起{'视频' if call_type == 'video' else '语音'}呼叫，或输入其他命令取消本次选择", flush=True)

    def _show_call_selection(self, call_type: str) -> None:
        contacts = self.call.do_list_contacts()
        self._pending_selection = {"kind": "call", "call_type": call_type}
        emit_contacts("call", contacts or [])
        if contacts:
            print(f"[terminal] 输入序号发起{'视频' if call_type == 'video' else '语音'}呼叫，或输入其他命令取消本次选择", flush=True)

    def _dial_contact_index(self, index: int, call_type: str) -> bool:
        contacts = self.call.get_cached_contacts()
        if not contacts and hasattr(self.call, "do_list_contacts"):
            contacts = self.call.do_list_contacts()
        if index < 0 or index >= len(contacts):
            return False
        self._pending_selection = None
        return self._dial_contact(contacts[index], call_type)

    def _dial_contact_target(self, target: str, call_type: str) -> bool:
        contacts = self.call.get_cached_contacts()
        for contact in contacts:
            if target in (contact.get("device_id", ""), contact.get("wx_open_id", "")):
                self._pending_selection = None
                return self._dial_contact(contact, call_type)
        callers = self.voip.list_callers()
        for caller in callers:
            if target == caller.get("wx_open_id", ""):
                self._pending_selection = None
                self.voip.do_call(caller, call_type)
                return True
        return False

    def _dial_contact(self, contact: dict, call_type: str) -> bool:
        if contact.get("type") == "voip" or contact.get("wx_open_id"):
            target = {
                "wx_open_id": contact.get("wx_open_id", ""),
                "wx_app_id": contact.get("wx_app_id", ""),
                "wx_model_id": contact.get("wx_model_id", ""),
            }
            if not target["wx_open_id"]:
                print("[terminal] 该 VoIP 联系人缺少 wx_open_id，无法呼叫", flush=True)
                return False
            self.voip.do_call(target, call_type)
            return True
        self.call.do_call(contact.get("device_id", ""), call_type)
        return True

    def _parse_call_type(self, call_type: str | None) -> str:
        return resolve_call_type(
            call_type, self._video_capable, subject="通话")

    def _accept(self) -> None:
        if self.arbiter.has_pending(SessionKind.CALL):
            self.call.do_accept()
            return
        if self.arbiter.has_pending(SessionKind.VOIP):
            self.voip.accept()
            return
        print("[terminal] 当前没有待接听的来电", flush=True)

    def _reject(self, reason: str) -> None:
        if self.arbiter.has_pending(SessionKind.CALL):
            self.call.do_reject(reason, on_rejected=lambda room_id:
                                self.arbiter.clear_pending(SessionKind.CALL, room_id))
            return
        if self.arbiter.has_pending(SessionKind.VOIP):
            self.voip.reject(on_rejected=lambda room_id:
                             self.arbiter.clear_pending(SessionKind.VOIP, room_id))
            return
        print("[terminal] 当前没有待拒接的来电", flush=True)

    def _cancel(self) -> None:
        current = self.arbiter.current
        if current == SessionKind.CALL and self.call.is_outgoing():
            self.call.do_cancel()
            return
        if current == SessionKind.VOIP:
            self.voip.cancel()
            return
        print("[terminal] 当前没有可取消的外呼", flush=True)

    @classmethod
    def _print_help(cls) -> None:
        print(cls.help_text(), flush=True)

    @classmethod
    def help_text(cls) -> str:
        y = "\033[1;33m"
        r = "\033[0m"
        return "\n".join((
            f"{y}[terminal] ╔══════════════════════════════════════════════════╗{r}",
            "[terminal]   version / status / call-status / ai-start / ai-stop",
            "[terminal]   log-level / log-level app <0..4> / log-level tirtc <0..17>",
            "[terminal]   media-diag show / media-diag on [秒数] / media-diag off / media-diag reset",
            '[terminal]   wechat-call ["联系人名称"] / device-call "联系人名称"',
            "[terminal]   call-answer / wechat-answer / device-answer / call-hangup",
            "[terminal]   room-status / room-sync / room-join 房间号 [密码] / room-leave",
            "[terminal]   room-talk-start / room-talk-stop",
            "[terminal]   ep-show / ep-set <地址> / ep-reset / restart",
            "[terminal]   tirtc-set <device_id> <device_secret> [client_id] / tirtc-clear",
            "[terminal]   BK7258 写法：ap_cmd <应用命令>",
            "[terminal]   固件命令（模拟器会提示不支持）",
            *("[terminal]     " + " / ".join(row) for row in cls._FIRMWARE_ONLY_COMMANDS),
            "[terminal]   模拟器附加命令",
            f"{y}[terminal]   wxcall [N] [video|audio] 微信联系人呼叫       {r}",
            f"{y}[terminal]   recognize start|pause|resume|stop|cancel|state（AI录音笔）{r}",
            f"{y}[terminal]   recognize audio state | submit [--scheme 方案] --file 音频（AI音频识别）{r}",
            f"{y}[terminal]   recognize image|snap [--scheme 方案] [--question 提问] [--file 图片]（AI识图）{r}",
            f"{y}[terminal]   recognize record（Windows录音10秒） / 文件.pcm或.wav / pcm 16000 1 文件路径 / config / task 任务号 / audio 任务号{r}",
            f"{y}[terminal]   aicall           发起 AI 对话                {r}",
            f"{y}[terminal]   call [N|device_id|openid] [video|audio]    {r}",
            f"{y}[terminal]   accept / reject [reason] / cancel / hangup{r}",
            f"{y}[terminal]   首字母缩写: w=wxcall a=accept r=reject h=hangup e=exit{r}",
            f"{y}[terminal]   联系人管理：ct list（列表）/ ct pending（待审批）{r}",
            f"{y}[terminal]               ct add|accept|reject|del <device_id>{r}",
            f"{y}[terminal]               ct remark <peer_id> [备注]          {r}",
            "[terminal]   mic on/off / volume 0–100",
            f"{y}[terminal]   room / help / exit / quit                      {r}",
            f"{y}[terminal] ╚══════════════════════════════════════════════════╝{r}",
        ))
