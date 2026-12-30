#!/usr/bin/env python3
"""TiRTC P2P hardware control command receiver (0x00018004) and receipt sender (0x00018005).

Follows xiaotai-server thing-connect/device-h5-live.md#硬件控制:
- Parses UTF-8 JSON commands on cmd_id 0x00018004
- Deduplicates/rejects stale seq per (conn_id, control)
- Tracks hold active state with a 600ms watchdog timeout per (conn_id, control)
- Ignores late hold_ping when the control is not active
- Immediately stops active controls and cleans up timers on disconnect or close
- Sends optional UTF-8 JSON receipts on cmd_id 0x00018005 without blocking or failing the flow
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import threading
import time
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

HARDWARE_CONTROL_CMD = 0x00018004
HARDWARE_CONTROL_RECEIPT_CMD = 0x00018005
DEFAULT_HOLD_TIMEOUT_SEC = 0.6

VALID_CONTROLS: frozenset[str] = frozenset({
    "dpad_up",
    "dpad_down",
    "dpad_left",
    "dpad_right",
    "center",
    "k1",
    "k2",
    "k3",
    "k4",
    "k5",
    "k6",
    "k7",
})

VALID_ACTIONS: frozenset[str] = frozenset({
    "click",
    "hold_start",
    "hold_ping",
    "hold_stop",
})

MAX_RAW_LOG_CHARS = 200
MAX_RAW_JSON_LOG_CHARS = 2048
_TIRTC_E_INVALID_HANDLE = -40002
_COMMAND_WORD_BYTES = 4  # uint32_t cmdw


@dataclass(frozen=True)
class HardwareControlCommand:
    req_id: str
    control: str
    action: str
    field: str
    value: str
    seq: int
    ts: int | None = None


@dataclass(frozen=True)
class HardwareControlReceipt:
    req_id: str
    control: str
    ok: bool
    code: int
    message: str
    active: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "req_id": self.req_id,
            "control": self.control,
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "active": self.active,
        }

    def to_json_bytes(self) -> bytes:
        return json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")


@dataclass(frozen=True)
class HardwareControlResult:
    status: str
    command: HardwareControlCommand | None
    receipt: HardwareControlReceipt | None
    active: bool


@dataclass
class _ControlState:
    last_seq: int | None = None
    active: bool = False
    field: str = ""
    value: str = ""
    hold_generation: int = 0
    timer: Any = None


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _format_conn_id(conn_id: Any) -> str:
    if isinstance(conn_id, int) and not isinstance(conn_id, bool):
        return f"{conn_id:#x}"
    return str(conn_id)


def _sanitize_for_log(text: str, max_chars: int = MAX_RAW_LOG_CHARS) -> str:
    parts: list[str] = []
    for ch in text:
        if ch == "\n":
            parts.append("\\n")
        elif ch == "\r":
            parts.append("\\r")
        elif ch == "\t":
            parts.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            parts.append(f"\\x{ord(ch):02x}")
        else:
            parts.append(ch)
    cleaned = "".join(parts)
    if len(cleaned) > max_chars:
        return cleaned[:max_chars] + "...(truncated)"
    return cleaned


def _format_raw_json_for_log(
    raw: bytes | bytearray | memoryview | str | None,
    max_chars: int = MAX_RAW_JSON_LOG_CHARS,
) -> str:
    if raw is None:
        return "<none>"
    text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8", errors="replace")
    return _sanitize_for_log(text, max_chars=max_chars)


def _format_raw_preview(
    raw: bytes | bytearray | memoryview | str | None,
    max_chars: int = MAX_RAW_LOG_CHARS,
) -> tuple[int, str]:
    if raw is None:
        return 0, "<none>"
    if isinstance(raw, str):
        raw_bytes = raw.encode("utf-8", errors="replace")
        text = raw
    else:
        raw_bytes = bytes(raw)
        text = raw_bytes.decode("utf-8", errors="replace")
    return len(raw_bytes), _sanitize_for_log(text, max_chars=max_chars)


def parse_hardware_control_payload(
    raw: bytes | bytearray | memoryview | str | None,
) -> tuple[HardwareControlCommand | None, str | None, str | None, str | None]:
    """Parse and validate a 0x00018004 payload.

    Returns (command, error_reason, partial_req_id, partial_control).
    When parsing fails on a JSON object that still carried valid req_id and control,
    partial_req_id and partial_control are populated so callers can send an error receipt.
    """
    if raw is None:
        return None, "empty_payload", None, None
    if isinstance(raw, str):
        text = raw
        if not text:
            return None, "empty_payload", None, None
    else:
        raw_bytes = bytes(raw)
        if not raw_bytes:
            return None, "empty_payload", None, None
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return None, "invalid_utf8", None, None

    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None, "invalid_json", None, None

    if not isinstance(payload, dict):
        return None, "payload_not_object", None, None

    raw_req_id = payload.get("req_id")
    partial_req_id = (
        raw_req_id
        if isinstance(raw_req_id, str) and raw_req_id.strip() and not _has_control_chars(raw_req_id)
        else None
    )
    raw_control = payload.get("control")
    partial_control = (
        raw_control
        if isinstance(raw_control, str) and raw_control in VALID_CONTROLS
        else None
    )

    if partial_req_id is None:
        return None, "missing_or_invalid_req_id", None, partial_control

    if raw_control is None:
        return None, "missing_control", partial_req_id, None
    if not isinstance(raw_control, str) or raw_control not in VALID_CONTROLS:
        safe_ctrl = _sanitize_for_log(str(raw_control), max_chars=32)
        return None, f"unknown_control:{safe_ctrl}", partial_req_id, None

    raw_action = payload.get("action")
    if raw_action is None:
        return None, "missing_action", partial_req_id, partial_control
    if not isinstance(raw_action, str) or raw_action not in VALID_ACTIONS:
        safe_action = _sanitize_for_log(str(raw_action), max_chars=32)
        return None, f"unknown_action:{safe_action}", partial_req_id, partial_control

    raw_field = payload.get("field")
    if not isinstance(raw_field, str) or not raw_field.strip() or _has_control_chars(raw_field):
        return None, "missing_or_invalid_field", partial_req_id, partial_control

    raw_value = payload.get("value")
    if not isinstance(raw_value, str) or _has_control_chars(raw_value):
        return None, "missing_or_invalid_value", partial_req_id, partial_control
    if raw_action == "hold_stop" and not raw_value.strip():
        value = "stop"
    elif not raw_value.strip():
        return None, "missing_or_invalid_value", partial_req_id, partial_control
    else:
        value = raw_value

    raw_seq = payload.get("seq")
    if not isinstance(raw_seq, int) or isinstance(raw_seq, bool) or raw_seq < 0:
        return None, "missing_or_invalid_seq", partial_req_id, partial_control

    ts: int | None = None
    if "ts" in payload and payload["ts"] is not None:
        raw_ts = payload["ts"]
        if not isinstance(raw_ts, int) or isinstance(raw_ts, bool) or raw_ts < 0:
            return None, "invalid_ts", partial_req_id, partial_control
        ts = raw_ts

    cmd = HardwareControlCommand(
        req_id=partial_req_id,
        control=partial_control,
        action=raw_action,
        field=raw_field,
        value=value,
        seq=raw_seq,
        ts=ts,
    )
    return cmd, None, partial_req_id, partial_control


class _WatchdogScheduler:
    """Single-thread deadline scheduler to avoid spawning a Timer thread per hold_ping."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._cond = threading.Condition()
        self._deadlines: dict[tuple[Any, str], tuple[float, int, Callable[[], None]]] = {}
        self._thread: threading.Thread | None = None
        self._closed = False

    def schedule(
        self,
        key: tuple[Any, str],
        delay_sec: float,
        token: int,
        callback: Callable[[], None],
    ) -> None:
        deadline = self._clock() + max(0.0, float(delay_sec))
        with self._cond:
            self._closed = False
            self._deadlines[key] = (deadline, token, callback)
            if self._thread is None or not self._thread.is_alive():
                thread = threading.Thread(
                    target=self._run,
                    daemon=True,
                    name="hw-control-watchdog",
                )
                self._thread = thread
                thread.start()
            self._cond.notify()

    def cancel(self, key: tuple[Any, str], token: int | None = None) -> None:
        with self._cond:
            entry = self._deadlines.get(key)
            if entry is not None and (token is None or entry[1] == token):
                del self._deadlines[key]
                self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._deadlines.clear()
            thread = self._thread
            self._cond.notify_all()
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=2.0)
        with self._cond:
            if self._thread is thread:
                self._thread = None

    def _run(self) -> None:
        while True:
            expired: list[Callable[[], None]] = []
            with self._cond:
                while not self._closed and not self._deadlines:
                    self._cond.wait()
                if self._closed:
                    return
                now = self._clock()
                next_deadline: float | None = None
                for key in list(self._deadlines):
                    deadline, _token, callback = self._deadlines[key]
                    if deadline <= now:
                        del self._deadlines[key]
                        expired.append(callback)
                    elif next_deadline is None or deadline < next_deadline:
                        next_deadline = deadline
                if not expired and next_deadline is not None:
                    wait_sec = max(0.0, next_deadline - now)
                    self._cond.wait(timeout=wait_sec)
                    continue
            for callback in expired:
                try:
                    callback()
                except Exception:
                    _LOGGER.exception("hw-control watchdog callback failed")


class HardwareControlManager:
    """Per-(conn_id, control) state machine for P2P hardware control commands."""

    def __init__(
        self,
        *,
        hold_timeout_sec: float = DEFAULT_HOLD_TIMEOUT_SEC,
        send_receipt: Callable[[Any, bytes], int] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        log_info: Callable[[str], None] | None = None,
        log_warn: Callable[[str], None] | None = None,
        log_debug: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        timer_factory: Callable[[float, Callable[[], None]], Any] | None = None,
    ) -> None:
        if hold_timeout_sec <= 0:
            raise ValueError("hold_timeout_sec must be positive")
        self._hold_timeout_sec = float(hold_timeout_sec)
        self._send_receipt = send_receipt
        self._on_event = on_event
        self._log_info_fn = log_info
        self._log_warn_fn = log_warn
        self._log_debug_fn = log_debug
        self._timer_factory = timer_factory
        self._scheduler = (
            None if timer_factory is not None else _WatchdogScheduler(clock=clock)
        )
        self._lock = threading.Lock()
        self._connections: dict[Any, dict[str, _ControlState]] = {}

    def _info(self, msg: str) -> None:
        if self._log_info_fn is not None:
            self._log_info_fn(msg)
        else:
            _LOGGER.info("%s", msg)

    def _warn(self, msg: str) -> None:
        if self._log_warn_fn is not None:
            self._log_warn_fn(msg)
        else:
            _LOGGER.warning("%s", msg)

    def _debug(self, msg: str) -> None:
        if self._log_debug_fn is not None:
            self._log_debug_fn(msg)
        else:
            _LOGGER.debug("%s", msg)

    def _emit_event(self, event: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(event)
        except Exception as exc:
            self._warn(f"[hw-control] 事件回调异常: {exc}")

    def _cancel_timer_locked(self, conn_id: Any, control: str, state: _ControlState) -> None:
        timer = state.timer
        state.timer = None
        if timer is not None:
            cancel = getattr(timer, "cancel", None)
            if callable(cancel):
                cancel()
        if self._scheduler is not None:
            self._scheduler.cancel((conn_id, control))

    def _arm_timer_locked(self, conn_id: Any, control: str, state: _ControlState) -> None:
        self._cancel_timer_locked(conn_id, control, state)
        generation = state.hold_generation

        def on_timeout() -> None:
            self._on_hold_timeout(conn_id, control, generation)

        if self._timer_factory is not None:
            timer = self._timer_factory(self._hold_timeout_sec, on_timeout)
            state.timer = timer
            timer.start()
        elif self._scheduler is not None:
            self._scheduler.schedule(
                (conn_id, control),
                self._hold_timeout_sec,
                generation,
                on_timeout,
            )

    def _dispatch_receipt(self, conn_id: Any, receipt: HardwareControlReceipt | None) -> None:
        if receipt is None or self._send_receipt is None:
            return
        payload = receipt.to_json_bytes()
        details = (
            f"conn_id={_format_conn_id(conn_id)} command_id=0x{HARDWARE_CONTROL_RECEIPT_CMD:08X} "
            f"control={receipt.control} req_id={receipt.req_id} bytes={len(payload)}"
        )
        raw_json = _format_raw_json_for_log(payload)
        try:
            rc = self._send_receipt(conn_id, payload)
        except Exception as exc:
            error = _sanitize_for_log(str(exc))
            self._warn(f"[hw-control] 回执发送异常 {details} error={error} raw_json={raw_json}")
            return

        details += f" rc={rc} raw_json={raw_json}"
        # TiRTC 2.6.3 on macOS counts cmdw too. Neither count confirms peer delivery.
        if rc in (len(payload), len(payload) + _COMMAND_WORD_BYTES):
            self._info(f"[hw-control] SDK 已接受回执 {details}")
        elif rc == _TIRTC_E_INVALID_HANDLE:
            self._debug(f"[hw-control] 回执跳过（连接句柄无效） {details}")
        elif 0 < rc < len(payload):
            self._warn(f"[hw-control] 回执短写 {details}")
        elif rc > 0:
            self._warn(f"[hw-control] 回执返回长度异常 {details}")
        else:
            self._warn(f"[hw-control] 回执发送失败 {details}")

    def handle_command(
        self,
        conn_id: Any,
        raw: bytes | bytearray | memoryview | str | None,
        *,
        is_closed: Callable[[], bool] | None = None,
    ) -> HardwareControlResult:
        cmd, error_reason, partial_req_id, partial_control = parse_hardware_control_payload(raw)
        source = f"conn_id={_format_conn_id(conn_id)} command_id=0x{HARDWARE_CONTROL_CMD:08X}"

        if error_reason is not None or cmd is None:
            byte_len, preview = _format_raw_preview(raw)
            self._warn(
                f"[hw-control] 非法硬件控制指令 {source} "
                f"reason={error_reason} bytes={byte_len} raw='{preview}'"
            )
            receipt: HardwareControlReceipt | None = None
            active = False
            if partial_req_id is not None and partial_control is not None:
                with self._lock:
                    if is_closed is not None and is_closed():
                        return HardwareControlResult("ignored_disconnected", None, None, False)
                    state = self._connections.get(conn_id, {}).get(partial_control)
                    active = state.active if state is not None else False
                receipt = HardwareControlReceipt(
                    req_id=partial_req_id,
                    control=partial_control,
                    ok=False,
                    code=400,
                    message=f"非法指令: {error_reason}",
                    active=active,
                )
                self._dispatch_receipt(conn_id, receipt)
            return HardwareControlResult(
                status=f"invalid:{error_reason}",
                command=None,
                receipt=receipt,
                active=active,
            )

        status = "ok"
        receipt = None
        last_seq_before: int | None = None
        active = False

        with self._lock:
            if is_closed is not None and is_closed():
                return HardwareControlResult("ignored_disconnected", cmd, None, False)
            controls = self._connections.setdefault(conn_id, {})
            state = controls.get(cmd.control)
            if state is None:
                state = _ControlState()
                controls[cmd.control] = state

            last_seq_before = state.last_seq
            if state.last_seq is not None and cmd.seq <= state.last_seq:
                status = "ignored_stale_seq"
                active = state.active
            else:
                state.last_seq = cmd.seq
                if cmd.action == "click":
                    if state.active:
                        state.active = False
                        state.hold_generation += 1
                        self._cancel_timer_locked(conn_id, cmd.control, state)
                    state.field = cmd.field
                    state.value = cmd.value
                    active = False
                    receipt = HardwareControlReceipt(
                        req_id=cmd.req_id,
                        control=cmd.control,
                        ok=True,
                        code=0,
                        message=f"已执行 {cmd.field}={cmd.value}",
                        active=False,
                    )
                elif cmd.action == "hold_start":
                    state.active = True
                    state.field = cmd.field
                    state.value = cmd.value
                    state.hold_generation += 1
                    self._arm_timer_locked(conn_id, cmd.control, state)
                    active = True
                    receipt = HardwareControlReceipt(
                        req_id=cmd.req_id,
                        control=cmd.control,
                        ok=True,
                        code=0,
                        message=f"已启动 {cmd.field}={cmd.value}",
                        active=True,
                    )
                elif cmd.action == "hold_ping":
                    if not state.active:
                        status = "ignored_late_ping"
                        active = False
                        receipt = HardwareControlReceipt(
                            req_id=cmd.req_id,
                            control=cmd.control,
                            ok=False,
                            code=409,
                            message="忽略未激活续期",
                            active=False,
                        )
                    else:
                        state.field = cmd.field
                        state.value = cmd.value
                        state.hold_generation += 1
                        self._arm_timer_locked(conn_id, cmd.control, state)
                        active = True
                        receipt = HardwareControlReceipt(
                            req_id=cmd.req_id,
                            control=cmd.control,
                            ok=True,
                            code=0,
                            message=f"保持中 {cmd.field}={cmd.value}",
                            active=True,
                        )
                elif cmd.action == "hold_stop":
                    state.active = False
                    state.field = cmd.field
                    state.value = cmd.value
                    state.hold_generation += 1
                    self._cancel_timer_locked(conn_id, cmd.control, state)
                    active = False
                    receipt = HardwareControlReceipt(
                        req_id=cmd.req_id,
                        control=cmd.control,
                        ok=True,
                        code=0,
                        message=f"已停止 {cmd.field}={cmd.value}",
                        active=False,
                    )

        ts_part = f" ts={cmd.ts}" if cmd.ts is not None else ""
        raw_json_log = _format_raw_json_for_log(raw)
        if status == "ignored_stale_seq":
            self._info(
                f"[hw-control] 忽略重复/迟到指令 {source} "
                f"control={cmd.control} action={cmd.action} field={cmd.field} "
                f"value={cmd.value} seq={cmd.seq} last_seq={last_seq_before} "
                f"req_id={cmd.req_id}{ts_part} active={active} status={status} "
                f"raw_json={raw_json_log}"
            )
        elif status == "ignored_late_ping":
            self._info(
                f"[hw-control] 忽略未激活续期 {source} "
                f"control={cmd.control} action={cmd.action} field={cmd.field} "
                f"value={cmd.value} seq={cmd.seq} req_id={cmd.req_id}{ts_part} "
                f"active={active} status={status} raw_json={raw_json_log}"
            )
        else:
            self._info(
                f"[hw-control] 收到硬件控制指令 {source} "
                f"control={cmd.control} action={cmd.action} field={cmd.field} "
                f"value={cmd.value} seq={cmd.seq} req_id={cmd.req_id}{ts_part} "
                f"active={active} status={status} raw_json={raw_json_log}"
            )

        self._emit_event({
            "conn_id": conn_id,
            "control": cmd.control,
            "action": cmd.action,
            "field": cmd.field,
            "value": cmd.value,
            "seq": cmd.seq,
            "req_id": cmd.req_id,
            "ts": cmd.ts,
            "active": active,
            "status": status,
        })
        self._dispatch_receipt(conn_id, receipt)
        return HardwareControlResult(
            status=status,
            command=cmd,
            receipt=receipt,
            active=active,
        )

    def _on_hold_timeout(self, conn_id: Any, control: str, generation: int) -> None:
        field = ""
        value = ""
        last_seq: int | None = None
        with self._lock:
            controls = self._connections.get(conn_id)
            if controls is None:
                return
            state = controls.get(control)
            if state is None or not state.active or state.hold_generation != generation:
                return
            state.active = False
            state.hold_generation += 1
            state.timer = None
            field = state.field
            value = state.value
            last_seq = state.last_seq

        timeout_ms = int(round(self._hold_timeout_sec * 1000))
        self._info(
            f"[hw-control] 按住超时自动停机 conn_id={_format_conn_id(conn_id)} "
            f"control={control} field={field} value={value} seq={last_seq} "
            f"timeout_ms={timeout_ms} active=False status=hold_timeout_stop"
        )
        self._emit_event({
            "conn_id": conn_id,
            "control": control,
            "action": "hold_stop",
            "field": field,
            "value": value,
            "seq": last_seq,
            "active": False,
            "status": "hold_timeout_stop",
        })

    def on_disconnect(self, conn_id: Any) -> list[str]:
        stopped: list[tuple[str, str, str, int | None]] = []
        with self._lock:
            controls = self._connections.pop(conn_id, None)
            if controls is None:
                return []
            for control, state in controls.items():
                was_active = state.active
                state.active = False
                state.hold_generation += 1
                self._cancel_timer_locked(conn_id, control, state)
                if was_active:
                    stopped.append((control, state.field, state.value, state.last_seq))

        conn_label = _format_conn_id(conn_id)
        for control, field, value, last_seq in stopped:
            self._info(
                f"[hw-control] 连接断开强制停机 conn_id={conn_label} "
                f"control={control} field={field} value={value} seq={last_seq} "
                f"active=False status=disconnect_stop"
            )
            self._emit_event({
                "conn_id": conn_id,
                "control": control,
                "action": "hold_stop",
                "field": field,
                "value": value,
                "seq": last_seq,
                "active": False,
                "status": "disconnect_stop",
            })
        return [control for control, *_ in stopped]

    def active_controls(self, conn_id: Any = None) -> dict[Any, list[str]]:
        with self._lock:
            if conn_id is not None:
                controls = self._connections.get(conn_id, {})
                return {
                    conn_id: sorted(
                        control for control, state in controls.items() if state.active
                    )
                }
            return {
                cid: sorted(
                    control for control, state in controls.items() if state.active
                )
                for cid, controls in self._connections.items()
                if any(state.active for state in controls.values())
            }

    def close(self) -> None:
        with self._lock:
            conn_ids = list(self._connections.keys())
        for conn_id in conn_ids:
            self.on_disconnect(conn_id)
        if self._scheduler is not None:
            self._scheduler.close()
