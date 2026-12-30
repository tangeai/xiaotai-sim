#!/usr/bin/env python3
"""Unit and integration tests for P2P hardware control (0x00018004 / 0x00018005)."""

from __future__ import annotations

import ctypes
import json
import re
import threading
import unittest
from unittest import mock

import hardware_control as hc
from hardware_control import (
    DEFAULT_HOLD_TIMEOUT_SEC,
    HARDWARE_CONTROL_CMD,
    HARDWARE_CONTROL_RECEIPT_CMD,
    HardwareControlManager,
    parse_hardware_control_payload,
)
import rtc_stream
from sdk_callback_guard import SdkCallbackGuard
from tirtc_runtime import ServiceKind, TiRtcRuntime
import tirtc_sdk


class _FakeTimer:
    def __init__(self, scheduler: "_FakeTimerScheduler", fire_at: float, callback) -> None:
        self._scheduler = scheduler
        self.fire_at = fire_at
        self.callback = callback
        self.cancelled = False
        self.started = False
        self.fired = False

    def start(self) -> None:
        self.started = True
        self._scheduler.register(self)

    def cancel(self) -> None:
        self.cancelled = True


class _FakeTimerScheduler:
    """Deterministic virtual-clock timer factory for flake-free CI tests."""

    def __init__(self) -> None:
        self.now = 0.0
        self.timers: list[_FakeTimer] = []

    def clock(self) -> float:
        return self.now

    def factory(self, delay_sec: float, callback) -> _FakeTimer:
        return _FakeTimer(self, self.now + delay_sec, callback)

    def register(self, timer: _FakeTimer) -> None:
        self.timers.append(timer)

    def advance(self, seconds: float) -> None:
        target = self.now + seconds
        while True:
            due = [
                t for t in self.timers
                if t.started and not t.cancelled and not t.fired and t.fire_at <= target + 1e-12
            ]
            if not due:
                break
            due.sort(key=lambda t: t.fire_at)
            timer = due[0]
            self.now = timer.fire_at
            timer.fired = True
            timer.callback()
        self.now = target

    def active_timer_count(self) -> int:
        return sum(
            1 for t in self.timers
            if t.started and not t.cancelled and not t.fired
        )


def _cmd_bytes(**overrides) -> bytes:
    payload = {
        "req_id": "ctl-1-1735000000000",
        "control": "dpad_up",
        "action": "click",
        "field": "dpad",
        "value": "up",
        "seq": 1,
        "ts": 1735000000000,
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class HardwareControlUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scheduler = _FakeTimerScheduler()
        self.infos: list[str] = []
        self.warns: list[str] = []
        self.debugs: list[str] = []
        self.receipts: list[tuple[int, dict]] = []
        self.events: list[dict] = []

        def send_receipt(conn_id: int, raw: bytes) -> int:
            self.receipts.append((conn_id, json.loads(raw.decode("utf-8"))))
            return len(raw)

        self.manager = HardwareControlManager(
            hold_timeout_sec=DEFAULT_HOLD_TIMEOUT_SEC,
            send_receipt=send_receipt,
            on_event=self.events.append,
            log_info=self.infos.append,
            log_warn=self.warns.append,
            log_debug=self.debugs.append,
            clock=self.scheduler.clock,
            timer_factory=self.scheduler.factory,
        )

    def tearDown(self) -> None:
        self.manager.close()

    def test_click_command_logs_all_fields_and_sends_receipt(self) -> None:
        for idx, control in enumerate(
            ("dpad_up", "dpad_down", "dpad_left", "dpad_right", "center",
             "k1", "k2", "k3", "k4", "k5", "k6", "k7"),
            start=1,
        ):
            req_id = f"ctl-{idx}-1735000000000"
            res = self.manager.handle_command(
                0x101,
                _cmd_bytes(
                    req_id=req_id,
                    control=control,
                    action="click",
                    field="light",
                    value="on",
                    seq=idx,
                    ts=1735000000000 + idx,
                ),
            )
            self.assertEqual(res.status, "ok")
            self.assertFalse(res.active)
            self.assertIsNotNone(res.receipt)

        self.assertEqual(self.scheduler.active_timer_count(), 0)
        self.assertEqual(self.manager.active_controls(), {})
        self.assertEqual(len(self.receipts), 12)
        conn_id, receipt = self.receipts[0]
        self.assertEqual(conn_id, 0x101)
        self.assertEqual(receipt["req_id"], "ctl-1-1735000000000")
        self.assertEqual(receipt["control"], "dpad_up")
        self.assertIs(receipt["ok"], True)
        self.assertEqual(receipt["code"], 0)
        self.assertIs(receipt["active"], False)
        self.assertIn("light=on", receipt["message"])

        expected_raw = _cmd_bytes(
            req_id="ctl-1-1735000000000",
            control="dpad_up",
            action="click",
            field="light",
            value="on",
            seq=1,
            ts=1735000000001,
        ).decode("utf-8")
        log_line = self.infos[0]
        for token in (
            "conn_id=0x101",
            "control=dpad_up",
            "action=click",
            "field=light",
            "value=on",
            "seq=1",
            "req_id=ctl-1-1735000000000",
            "ts=1735000000001",
            "active=False",
            "status=ok",
            f"raw_json={expected_raw}",
        ):
            self.assertIn(token, log_line)

    def test_logs_include_raw_json_with_chinese_utf8_and_all_command_statuses(self) -> None:
        raw_click = json.dumps(
            {
                "req_id": "ctl-cn-1",
                "control": "k1",
                "action": "click",
                "field": "light",
                "value": "开灯",
                "seq": 1,
                "ts": 1735000000100,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        raw_start = json.dumps(
            {
                "req_id": "ctl-cn-2",
                "control": "dpad_up",
                "action": "hold_start",
                "field": "move",
                "value": "向前走",
                "seq": 1,
                "ts": 1735000000200,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        raw_ping = json.dumps(
            {
                "req_id": "ctl-cn-3",
                "control": "dpad_up",
                "action": "hold_ping",
                "field": "move",
                "value": "向前走",
                "seq": 2,
                "ts": 1735000000450,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        raw_stale = json.dumps(
            {
                "req_id": "ctl-cn-3-dup",
                "control": "dpad_up",
                "action": "hold_ping",
                "field": "move",
                "value": "向前走",
                "seq": 2,
                "ts": 1735000000460,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        raw_stop = json.dumps(
            {
                "req_id": "ctl-cn-4",
                "control": "dpad_up",
                "action": "hold_stop",
                "field": "move",
                "value": "停下",
                "seq": 3,
                "ts": 1735000000700,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        raw_late_ping = json.dumps(
            {
                "req_id": "ctl-cn-5",
                "control": "dpad_up",
                "action": "hold_ping",
                "field": "move",
                "value": "向前走",
                "seq": 4,
                "ts": 1735000000900,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

        expectations = [
            (raw_click, ("control=k1", "action=click", "field=light", "value=开灯", "status=ok")),
            (raw_start, ("control=dpad_up", "action=hold_start", "field=move", "value=向前走", "status=ok")),
            (raw_ping, ("control=dpad_up", "action=hold_ping", "field=move", "value=向前走", "status=ok")),
            (raw_stale, ("control=dpad_up", "action=hold_ping", "field=move", "value=向前走", "status=ignored_stale_seq")),
            (raw_stop, ("control=dpad_up", "action=hold_stop", "field=move", "value=停下", "status=ok")),
            (raw_late_ping, ("control=dpad_up", "action=hold_ping", "field=move", "value=向前走", "status=ignored_late_ping")),
        ]
        for raw_text, tokens in expectations:
            before = len(self.infos)
            result = self.manager.handle_command(0x101, raw_text.encode("utf-8"))
            line = self.infos[before]
            self.assertIn("command_id=0x00018004", line)
            if result.receipt is None:
                self.assertEqual(len(self.infos), before + 1)
            else:
                payload = result.receipt.to_json_bytes()
                sent = self.infos[before + 1]
                self.assertIn("SDK 已接受回执 conn_id=0x101 command_id=0x00018005", sent)
                self.assertIn(f"rc={len(payload)} raw_json={payload.decode('utf-8')}", sent)
            for token in tokens:
                self.assertIn(token, line)
            self.assertIn(f"raw_json={raw_text}", line)
            self.assertNotIn("\\u", line)

    def test_logs_sanitize_newlines_and_bound_oversized_valid_json(self) -> None:
        pretty_json = json.dumps(
            {
                "req_id": "ctl-pretty-1",
                "control": "center",
                "action": "click",
                "field": "center",
                "value": "重置",
                "seq": 1,
                "ts": 1735000001000,
            },
            ensure_ascii=False,
            indent=2,
        )
        self.manager.handle_command(0x101, pretty_json.encode("utf-8"))
        line = self.infos[-2]
        self.assertNotIn("\n", line)
        self.assertNotIn("\r", line)
        self.assertIn("value=重置", line)
        self.assertIn("raw_json={\\n", line)
        self.assertIn('"value": "重置"', line)

        oversized = json.dumps(
            {
                "req_id": "ctl-big-1",
                "control": "k2",
                "action": "click",
                "field": "k2",
                "value": "1",
                "seq": 1,
                "ts": 1735000001001,
                "extra": "X" * (hc.MAX_RAW_JSON_LOG_CHARS + 200),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        self.manager.handle_command(0x101, oversized.encode("utf-8"))
        big_line = self.infos[-2]
        self.assertIn("control=k2", big_line)
        self.assertIn("raw_json={", big_line)
        self.assertIn("...(truncated)", big_line)

    def test_hold_start_ping_stop_lifecycle(self) -> None:
        r1 = self.manager.handle_command(
            0x201,
            _cmd_bytes(
                req_id="ctl-1-1",
                control="dpad_up",
                action="hold_start",
                field="move",
                value="up",
                seq=1,
            ),
        )
        self.assertEqual(r1.status, "ok")
        self.assertTrue(r1.active)
        self.assertEqual(self.manager.active_controls(0x201), {0x201: ["dpad_up"]})
        self.assertEqual(self.receipts[-1][1]["active"], True)
        self.assertEqual(self.receipts[-1][1]["ok"], True)

        # 250ms later -> send hold_ping to refresh 600ms watchdog.
        self.scheduler.advance(0.25)
        self.assertEqual(self.manager.active_controls(0x201), {0x201: ["dpad_up"]})

        r2 = self.manager.handle_command(
            0x201,
            _cmd_bytes(
                req_id="ctl-2-2",
                control="dpad_up",
                action="hold_ping",
                field="move",
                value="up",
                seq=2,
            ),
        )
        self.assertEqual(r2.status, "ok")
        self.assertTrue(r2.active)
        self.assertEqual(self.receipts[-1][1]["active"], True)
        self.assertEqual(self.receipts[-1][1]["req_id"], "ctl-2-2")

        # 500ms after ping (750ms after start) -> still active because ping refreshed watchdog.
        self.scheduler.advance(0.50)
        self.assertEqual(self.manager.active_controls(0x201), {0x201: ["dpad_up"]})

        r3 = self.manager.handle_command(
            0x201,
            _cmd_bytes(
                req_id="ctl-3-3",
                control="dpad_up",
                action="hold_stop",
                field="move",
                value="brake",
                seq=3,
            ),
        )
        self.assertEqual(r3.status, "ok")
        self.assertFalse(r3.active)
        self.assertEqual(self.manager.active_controls(0x201), {0x201: []})
        self.assertEqual(self.scheduler.active_timer_count(), 0)
        self.assertEqual(self.receipts[-1][1]["active"], False)
        self.assertIn("value=brake", self.infos[-2])
        self.assertIn("action=hold_stop", self.infos[-2])

        # Advancing further produces no spurious timeout.
        info_count = len(self.infos)
        self.scheduler.advance(5.0)
        self.assertEqual(len(self.infos), info_count)

    def test_hold_stop_empty_value_normalizes_to_stop(self) -> None:
        self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="ctl-1", control="k1", action="hold_start", field="motor", value="1", seq=1),
        )
        res = self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="ctl-2", control="k1", action="hold_stop", field="motor", value="", seq=2),
        )
        self.assertEqual(res.status, "ok")
        self.assertIsNotNone(res.command)
        self.assertEqual(res.command.value, "stop")
        self.assertIn("value=stop", self.infos[-2])

    def test_duplicate_and_out_of_order_seq_filtered_and_isolated(self) -> None:
        self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="r2", control="dpad_up", action="hold_start", field="dpad", value="up", seq=2),
        )
        receipts_after_start = len(self.receipts)

        # Duplicate seq=2 and stale seq=1 on (0x101, dpad_up) are ignored.
        dup = self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="r2-dup", control="dpad_up", action="hold_stop", field="dpad", value="stop", seq=2),
        )
        stale = self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="r1-stale", control="dpad_up", action="hold_stop", field="dpad", value="stop", seq=1),
        )
        self.assertEqual(dup.status, "ignored_stale_seq")
        self.assertEqual(stale.status, "ignored_stale_seq")
        self.assertTrue(dup.active)
        self.assertTrue(stale.active)
        self.assertEqual(len(self.receipts), receipts_after_start)
        self.assertIn("ignored_stale_seq", self.infos[-2])
        self.assertIn("ignored_stale_seq", self.infos[-1])
        self.assertEqual(self.manager.active_controls(0x101), {0x101: ["dpad_up"]})

        # Same connection, different control accepts seq=1 independently.
        other_ctrl = self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="r1-down", control="dpad_down", action="click", field="dpad", value="down", seq=1),
        )
        self.assertEqual(other_ctrl.status, "ok")

        # Different connection, same control accepts seq=1 independently.
        other_conn = self.manager.handle_command(
            0x202,
            _cmd_bytes(req_id="r1-c2", control="dpad_up", action="hold_start", field="dpad", value="up", seq=1),
        )
        self.assertEqual(other_conn.status, "ok")
        self.assertEqual(self.manager.active_controls(), {0x101: ["dpad_up"], 0x202: ["dpad_up"]})

    def test_late_hold_ping_never_restarts_inactive_control(self) -> None:
        # 1) Never started
        res_unstarted = self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="p1", control="k2", action="hold_ping", field="k2", value="1", seq=1),
        )
        self.assertEqual(res_unstarted.status, "ignored_late_ping")
        self.assertFalse(res_unstarted.active)
        self.assertEqual(self.scheduler.active_timer_count(), 0)
        self.assertIn("ignored_late_ping", self.infos[-2])
        self.assertEqual(self.receipts[-1][1]["ok"], False)
        self.assertEqual(self.receipts[-1][1]["active"], False)

        # 2) After hold_stop
        self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="s1", control="dpad_left", action="hold_start", field="dpad", value="left", seq=1),
        )
        self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="s2", control="dpad_left", action="hold_stop", field="dpad", value="stop", seq=2),
        )
        res_after_stop = self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="s3", control="dpad_left", action="hold_ping", field="dpad", value="left", seq=3),
        )
        self.assertEqual(res_after_stop.status, "ignored_late_ping")
        self.assertFalse(res_after_stop.active)
        self.assertEqual(self.scheduler.active_timer_count(), 0)

        # 3) After 600ms timeout
        self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="t1", control="dpad_right", action="hold_start", field="dpad", value="right", seq=1),
        )
        self.scheduler.advance(0.60)
        self.assertEqual(self.manager.active_controls(0x101), {0x101: []})
        res_after_timeout = self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="t2", control="dpad_right", action="hold_ping", field="dpad", value="right", seq=2),
        )
        self.assertEqual(res_after_timeout.status, "ignored_late_ping")
        self.assertFalse(res_after_timeout.active)
        self.assertEqual(self.scheduler.active_timer_count(), 0)

    def test_hold_600ms_timeout_auto_stops_only_expired_control(self) -> None:
        self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="u1", control="dpad_up", action="hold_start", field="move", value="up", seq=1),
        )
        self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="k1", control="k1", action="hold_start", field="horn", value="on", seq=1),
        )
        self.scheduler.advance(0.30)
        # Renew only k1; let dpad_up expire at t=0.60.
        self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="k2", control="k1", action="hold_ping", field="horn", value="on", seq=2),
        )
        self.scheduler.advance(0.29)
        self.assertEqual(self.manager.active_controls(0x101), {0x101: ["dpad_up", "k1"]})

        self.scheduler.advance(0.01)
        self.assertEqual(self.manager.active_controls(0x101), {0x101: ["k1"]})
        timeout_log = self.infos[-1]
        for token in (
            "conn_id=0x101",
            "control=dpad_up",
            "field=move",
            "value=up",
            "timeout_ms=600",
            "active=False",
            "status=hold_timeout_stop",
        ):
            self.assertIn(token, timeout_log)

        # k1 expires at t=0.90 (0.30s after t=0.60).
        self.scheduler.advance(0.30)
        self.assertEqual(self.manager.active_controls(0x101), {0x101: []})
        self.assertIn("control=k1", self.infos[-1])
        self.assertIn("status=hold_timeout_stop", self.infos[-1])

    def test_disconnect_immediately_stops_active_controls_and_resets_seq(self) -> None:
        self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="a1", control="dpad_up", action="hold_start", field="dpad", value="up", seq=5),
        )
        self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="a2", control="k3", action="hold_start", field="pump", value="high", seq=2),
        )
        self.manager.handle_command(
            0x202,
            _cmd_bytes(req_id="b1", control="dpad_down", action="hold_start", field="dpad", value="down", seq=1),
        )

        stopped = self.manager.on_disconnect(0x101)
        self.assertEqual(sorted(stopped), ["dpad_up", "k3"])
        self.assertEqual(self.manager.active_controls(), {0x202: ["dpad_down"]})
        self.assertEqual(self.scheduler.active_timer_count(), 1)
        disconnect_logs = [m for m in self.infos if "disconnect_stop" in m]
        self.assertEqual(len(disconnect_logs), 2)
        self.assertTrue(any("control=dpad_up" in m and "conn_id=0x101" in m for m in disconnect_logs))
        self.assertTrue(any("control=k3" in m and "field=pump" in m and "value=high" in m for m in disconnect_logs))

        # Reconnecting with reused handle 0x101 accepts seq=1 cleanly.
        reconnected = self.manager.handle_command(
            0x101,
            _cmd_bytes(req_id="c1", control="dpad_up", action="click", field="dpad", value="up", seq=1),
        )
        self.assertEqual(reconnected.status, "ok")

    def test_invalid_payloads_log_warning_and_never_crash(self) -> None:
        cases = [
            (b"", "empty_payload"),
            (None, "empty_payload"),
            (b"\xff\xfe\xfd", "invalid_utf8"),
            (b"{broken json", "invalid_json"),
            (b"[1, 2, 3]", "payload_not_object"),
            (_cmd_bytes(req_id=""), "missing_or_invalid_req_id"),
            (_cmd_bytes(control="k8"), "unknown_control"),
            (_cmd_bytes(control="K1"), "unknown_control"),
            (_cmd_bytes(action="double_click"), "unknown_action"),
            (_cmd_bytes(field=""), "missing_or_invalid_field"),
            (_cmd_bytes(value=""), "missing_or_invalid_value"),
            (_cmd_bytes(seq=-1), "missing_or_invalid_seq"),
            (_cmd_bytes(seq=True), "missing_or_invalid_seq"),
            (_cmd_bytes(ts="bad"), "invalid_ts"),
        ]
        for raw, expected_prefix in cases:
            with self.subTest(expected=expected_prefix):
                res = self.manager.handle_command(0x303, raw)
                self.assertTrue(res.status.startswith(f"invalid:{expected_prefix}"), res.status)
                self.assertIn(expected_prefix, self.warns[-1])
                self.assertIn("conn_id=0x303 command_id=0x00018004", self.warns[-1])

        # Missing required fields (e.g. no seq / no control / no action)
        for missing_key in ("req_id", "control", "action", "field", "value", "seq"):
            data = json.loads(_cmd_bytes().decode("utf-8"))
            del data[missing_key]
            res = self.manager.handle_command(0x303, json.dumps(data).encode("utf-8"))
            self.assertTrue(res.status.startswith("invalid:"), (missing_key, res.status))

        # Long invalid payload with control characters is safely escaped and truncated.
        long_bad = (b"{" + b"A\n\r" * 150)
        self.manager.handle_command(0x303, long_bad)
        self.assertIn("...(truncated)", self.warns[-1])
        self.assertNotIn("\n", self.warns[-1])

        # Valid req_id + valid control with bad action still sends error receipt.
        self.receipts.clear()
        res = self.manager.handle_command(0x303, _cmd_bytes(req_id="bad-act-1", control="k1", action="spin"))
        self.assertEqual(len(self.receipts), 1)
        self.assertEqual(self.receipts[0][1]["req_id"], "bad-act-1")
        self.assertEqual(self.receipts[0][1]["control"], "k1")
        self.assertIs(self.receipts[0][1]["ok"], False)
        self.assertEqual(self.receipts[0][1]["code"], 400)
        self.assertIn("SDK 已接受回执 conn_id=0x303 command_id=0x00018005", self.infos[-1])
        self.assertIn('"code":400', self.infos[-1])
        self.assertIs(self.receipts[0][1]["active"], False)

    def test_utf8_error_receipt_sdk_byte_counts(self) -> None:
        for extra in (0, 4, 1, 5):
            with self.subTest(extra=extra):
                send = mock.Mock(side_effect=lambda conn, raw: len(raw) + extra)
                mgr = HardwareControlManager(
                    send_receipt=send,
                    log_info=self.infos.append,
                    log_warn=self.warns.append,
                    timer_factory=self.scheduler.factory,
                )
                self.infos.clear()
                self.warns.clear()
                try:
                    result = mgr.handle_command(0x404, _cmd_bytes(req_id="测试", action="spin"))
                finally:
                    mgr.close()
                self.assertFalse(result.receipt.ok)
                raw = result.receipt.to_json_bytes()
                self.assertGreater(len(raw), len(raw.decode("utf-8")))
                send.assert_called_once_with(0x404, raw)
                logs = [line for line in self.infos + self.warns if "command_id=0x00018005" in line]
                self.assertEqual(len(logs), 1)
                self.assertIn(f"bytes={len(raw)} rc={len(raw) + extra} ", logs[0])
                if extra in (0, 4):
                    self.assertIn("SDK 已接受回执", logs[0])
                    self.assertIn(logs[0], self.infos)
                else:
                    self.assertIn("回执返回长度异常", logs[0])
                    self.assertIn(logs[0], self.warns)

    def test_receipt_send_failure_is_logged_and_never_raises(self) -> None:
        warns: list[str] = []
        debugs: list[str] = []
        infos: list[str] = []
        outcomes = [-40006, -40002, RuntimeError("boom\nretry"), 0, 1, -1]

        def flaky_send(_conn_id, _raw):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        mgr = HardwareControlManager(
            send_receipt=flaky_send,
            log_info=infos.append,
            log_warn=warns.append,
            log_debug=debugs.append,
            timer_factory=self.scheduler.factory,
        )
        try:
            for seq in range(1, len(outcomes) + 1):
                res = mgr.handle_command(
                    0x404,
                    _cmd_bytes(req_id=f"r-{seq}", control="center", action="click", seq=seq),
                )
                self.assertEqual(res.status, "ok")
        finally:
            mgr.close()

        self.assertEqual(len(infos), 6)
        self.assertTrue(all("command_id=0x00018004" in line for line in infos))
        self.assertEqual(len(warns), 5)
        self.assertEqual(len(debugs), 1)
        for line in warns + debugs:
            self.assertIn("conn_id=0x404 command_id=0x00018005", line)
            self.assertIn("control=center req_id=r-", line)
            self.assertIn("raw_json=", line)
        self.assertIn("rc=0 ", warns[2])
        self.assertIn("rc=1 ", warns[3])
        self.assertIn("回执短写", warns[3])
        self.assertIn("rc=-1 ", warns[4])
        self.assertIn("rc=-40006", warns[0])
        self.assertIn(r"error=boom\nretry raw_json=", warns[1])
        self.assertNotIn("\n", warns[1])
        self.assertIn("rc=-40002", debugs[0])

    def test_default_python_logger_fallback(self) -> None:
        mgr = HardwareControlManager(timer_factory=self.scheduler.factory)
        try:
            with self.assertLogs("hardware_control", level="INFO") as captured:
                mgr.handle_command(0x123, _cmd_bytes(control="k4", field="fan", value="fast"))
                mgr.handle_command(0x123, b"{bad")
            joined = "\n".join(captured.output)
            self.assertIn("control=k4", joined)
            self.assertIn("field=fan", joined)
            self.assertIn("value=fast", joined)
            self.assertIn("invalid_json", joined)
        finally:
            mgr.close()

    def test_real_watchdog_scheduler_fires_and_joins_cleanly(self) -> None:
        timed_out = threading.Event()
        events: list[dict] = []

        def on_event(ev: dict) -> None:
            events.append(ev)
            if ev.get("status") == "hold_timeout_stop":
                timed_out.set()

        mgr = HardwareControlManager(
            hold_timeout_sec=0.04,
            on_event=on_event,
            log_info=self.infos.append,
            log_warn=self.warns.append,
            log_debug=self.debugs.append,
        )
        try:
            mgr.handle_command(
                0x707,
                _cmd_bytes(req_id="real-1", control="dpad_up", action="hold_start", field="dpad", value="up", seq=1),
            )
            self.assertTrue(timed_out.wait(timeout=2.0), "watchdog should fire hold_timeout_stop")
            self.assertEqual(mgr.active_controls(0x707), {0x707: []})
        finally:
            mgr.close()

        # Verify watchdog thread exited cleanly and manager can be reused after close().
        self.assertIsNone(mgr._scheduler._thread)
        timed_out.clear()
        try:
            mgr.handle_command(
                0x707,
                _cmd_bytes(req_id="real-2", control="k1", action="hold_start", field="k1", value="1", seq=1),
            )
            self.assertTrue(timed_out.wait(timeout=2.0))
        finally:
            mgr.close()
        self.assertIsNone(mgr._scheduler._thread)


class HardwareControlStreamIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_active = rtc_stream._service_active
        self._old_connections = rtc_stream._connections.copy()
        self._old_thread = rtc_stream._active_thread
        self._old_factory = rtc_stream._media_factory
        self._old_talkback_work = rtc_stream._talkback_work
        self._old_control_work = rtc_stream._control_work
        self._old_hw_control = rtc_stream._hardware_control

    def tearDown(self) -> None:
        rtc_stream.stop_service()
        rtc_stream._hardware_control.close()
        rtc_stream._service_active = self._old_active
        rtc_stream._connections.clear()
        rtc_stream._connections.update(self._old_connections)
        rtc_stream._active_thread = self._old_thread
        rtc_stream._media_factory = self._old_factory
        rtc_stream._talkback_work = self._old_talkback_work
        rtc_stream._control_work = self._old_control_work
        rtc_stream._hardware_control = self._old_hw_control

    def test_tirtc_sdk_exposes_hardware_control_constants_and_symbols(self) -> None:
        self.assertEqual(tirtc_sdk.TIRTC_CMD_HARDWARE_CONTROL, 0x00018004)
        self.assertEqual(tirtc_sdk.TIRTC_CMD_HARDWARE_CONTROL_RECEIPT, 0x00018005)
        self.assertTrue(callable(tirtc_sdk.TiRtcSendCommand))
        self.assertIn("on_command", [name for name, _ in tirtc_sdk.TIRTCCALLBACKS._fields_])

    def test_runtime_command_callback_end_to_end_and_disconnect_cleanup(self) -> None:
        scheduler = _FakeTimerScheduler()
        sent_commands: list[tuple[int, int, bytes]] = []
        info_logs: list[str] = []
        warn_logs: list[str] = []

        def fake_send_cmd(hconn, cmdw, data, length):
            self.assertEqual(length, len(data))
            sent_commands.append((hconn.value, int(cmdw), bytes(data)))
            return length + 4

        rtc_stream._hardware_control = HardwareControlManager(
            send_receipt=rtc_stream._send_hardware_control_receipt,
            log_info=lambda msg: rtc_stream._info(msg),
            log_warn=lambda msg: rtc_stream._warn(msg),
            log_debug=lambda msg: rtc_stream._log(msg),
            clock=scheduler.clock,
            timer_factory=scheduler.factory,
        )

        runtime = TiRtcRuntime()
        guard = SdkCallbackGuard()
        guard.start()
        self.addCleanup(guard.close)

        with mock.patch.object(rtc_stream, "_callback_guard", guard), \
                mock.patch.object(rtc_stream, "_info", side_effect=info_logs.append), \
                mock.patch.object(rtc_stream, "_warn", side_effect=warn_logs.append), \
                mock.patch.object(rtc_stream.sdk, "TiRtcSendCommand", side_effect=fake_send_cmd), \
                mock.patch.object(rtc_stream.sdk, "TiRtcDisconnect", return_value=0):
            callbacks = rtc_stream._build_callbacks()
            runtime.register_service(
                ServiceKind.STREAM,
                callbacks,
                accepts_inbound=True,
                callback_guard=guard,
            )
            runtime._test_mark_started()
            runtime.activate(ServiceKind.STREAM)
            rtc_stream.start_service(lambda: mock.Mock())

            # Simulate an accepted active stream connection (0x505).
            hconn = ctypes.c_void_p(0x505)
            rtc_stream._connections[0x505] = rtc_stream._StreamConnection(pending=False)
            runtime.bind_active_connection(ServiceKind.STREAM, hconn)

            # Deliver hold_start -> hold_ping -> hold_stop via TiRtcRuntime._on_command.
            for payload in (
                _cmd_bytes(req_id="ctl-1", control="dpad_up", action="hold_start", field="dpad", value="up", seq=1),
                _cmd_bytes(req_id="ctl-2", control="dpad_up", action="hold_ping", field="dpad", value="up", seq=2),
                _cmd_bytes(req_id="ctl-3", control="dpad_up", action="hold_stop", field="dpad", value="stop", seq=3),
            ):
                buf = ctypes.create_string_buffer(payload, len(payload))
                runtime._on_command(hconn, HARDWARE_CONTROL_CMD, ctypes.cast(buf, ctypes.c_void_p), len(payload))

            # Unknown cmdw is safely ignored without sending any receipt.
            other = b'{"hello":"world"}'
            other_buf = ctypes.create_string_buffer(other, len(other))
            runtime._on_command(hconn, 0x00019999, ctypes.cast(other_buf, ctypes.c_void_p), len(other))

            # Start a new hold on k1, then disconnect the viewer.
            hold_k1 = _cmd_bytes(req_id="ctl-4", control="k1", action="hold_start", field="light", value="on", seq=1)
            k1_buf = ctypes.create_string_buffer(hold_k1, len(hold_k1))
            runtime._on_command(hconn, HARDWARE_CONTROL_CMD, ctypes.cast(k1_buf, ctypes.c_void_p), len(hold_k1))

            rtc_stream._control_work.drain()
            self.assertEqual(rtc_stream._hardware_control.active_controls(0x505), {0x505: ["k1"]})

            runtime._on_disconnected(hconn)
            guard.wait_for_all()
            self.assertEqual(rtc_stream._hardware_control.active_controls(), {})
            self.assertEqual(scheduler.active_timer_count(), 0)

            rtc_stream.stop_service()

        self.assertEqual(len(sent_commands), 4)
        receipt_logs = [line for line in info_logs if "command_id=0x00018005" in line]
        self.assertEqual(len(receipt_logs), len(sent_commands))
        for (conn_val, cmdw, raw), line in zip(sent_commands, receipt_logs):
            self.assertIn(f"SDK 已接受回执 conn_id={conn_val:#x} command_id=0x{cmdw:08X}", line)
            self.assertTrue(line.endswith(f"bytes={len(raw)} rc={len(raw) + 4} raw_json={raw.decode('utf-8')}"))
            self.assertEqual(conn_val, 0x505)
            self.assertEqual(cmdw, HARDWARE_CONTROL_RECEIPT_CMD)
            parsed = json.loads(raw.decode("utf-8"))
            self.assertIs(parsed["ok"], True)
            self.assertEqual(parsed["code"], 0)
        self.assertEqual(
            [json.loads(raw.decode("utf-8"))["active"] for _, _, raw in sent_commands],
            [True, True, False, True],
        )
        self.assertTrue(any("control=dpad_up" in m and "action=hold_start" in m for m in info_logs))
        self.assertTrue(any("control=k1" in m and "status=disconnect_stop" in m for m in info_logs))
        self.assertEqual(warn_logs, [])

    def test_stop_service_cleans_active_holds_and_supports_restart(self) -> None:
        scheduler = _FakeTimerScheduler()
        info_logs: list[str] = []
        rtc_stream._hardware_control = HardwareControlManager(
            send_receipt=rtc_stream._send_hardware_control_receipt,
            log_info=lambda msg: rtc_stream._info(msg),
            log_warn=lambda msg: rtc_stream._warn(msg),
            log_debug=lambda msg: rtc_stream._log(msg),
            clock=scheduler.clock,
            timer_factory=scheduler.factory,
        )

        with mock.patch.object(rtc_stream, "_info", side_effect=info_logs.append), \
                mock.patch.object(rtc_stream.sdk, "TiRtcSendCommand", side_effect=lambda conn, cmd, data, length: length), \
                mock.patch.object(rtc_stream.sdk, "TiRtcDisconnect", return_value=0):
            callbacks = rtc_stream._build_callbacks()
            rtc_stream.start_service(lambda: mock.Mock())
            rtc_stream._connections[0x606] = rtc_stream._StreamConnection(pending=False)
            payload = _cmd_bytes(req_id="stop-1", control="dpad_down", action="hold_start", field="dpad", value="down", seq=1)
            buf = ctypes.create_string_buffer(payload, len(payload))
            callbacks.on_command(ctypes.c_void_p(0x606), HARDWARE_CONTROL_CMD, ctypes.cast(buf, ctypes.c_void_p), len(payload))
            rtc_stream._control_work.drain()
            self.assertEqual(rtc_stream._hardware_control.active_controls(0x606), {0x606: ["dpad_down"]})

            rtc_stream.stop_service()
            self.assertEqual(rtc_stream._hardware_control.active_controls(), {})
            self.assertEqual(scheduler.active_timer_count(), 0)
            self.assertTrue(any("status=disconnect_stop" in m and "control=dpad_down" in m for m in info_logs))

            # Restart stream service (as happens after VoIP/AI ends) and handle another command.
            rtc_stream.start_service(lambda: mock.Mock())
            rtc_stream._connections[0x607] = rtc_stream._StreamConnection(pending=False)
            click_payload = _cmd_bytes(req_id="restart-1", control="center", action="click", field="center", value="reset", seq=1)
            cbuf = ctypes.create_string_buffer(click_payload, len(click_payload))
            callbacks.on_command(ctypes.c_void_p(0x607), HARDWARE_CONTROL_CMD, ctypes.cast(cbuf, ctypes.c_void_p), len(click_payload))
            rtc_stream._control_work.drain()
            rtc_stream.stop_service()

        self.assertTrue(any("conn_id=0x607" in m and "control=center" in m and "value=reset" in m for m in info_logs))

    def test_log_line_is_clean_for_desktop_ui_ansi_stripping(self) -> None:
        from desktop_events import PREFIX

        ansi = re.compile(r"\x1b\]8;;.*?\x1b\\|\x1b\[[0-9;]*[A-Za-z]")
        captured: list[str] = []
        with mock.patch("builtins.print", side_effect=lambda *args, **kwargs: captured.append(" ".join(str(a) for a in args))):
            old_level = rtc_stream._LOG_LEVEL
            rtc_stream.set_log_level("info")
            try:
                mgr = HardwareControlManager(
                    send_receipt=lambda conn, payload: len(payload),
                    log_info=rtc_stream._info,
                    log_warn=rtc_stream._warn,
                    log_debug=rtc_stream._log,
                )
                try:
                    mgr.handle_command(
                        0x808,
                        _cmd_bytes(req_id="ui-1", control="k2", action="click", field="lamp", value="toggle", seq=1),
                    )
                finally:
                    mgr.close()
            finally:
                rtc_stream._LOG_LEVEL = old_level

        self.assertEqual(len(captured), 2)
        for line, cmd in zip(captured, (HARDWARE_CONTROL_CMD, HARDWARE_CONTROL_RECEIPT_CMD)):
            self.assertNotIn(PREFIX, line)
            self.assertIn(f"command_id=0x{cmd:08X}", line)
        plain, sent = [ansi.sub("", line) for line in captured]
        self.assertIn("command_id=0x00018004", plain)
        self.assertIn("SDK 已接受回执 conn_id=0x808 command_id=0x00018005", sent)
        self.assertIn("control=k2 req_id=ui-1", sent)
        expected_raw = _cmd_bytes(req_id="ui-1", control="k2", action="click", field="lamp", value="toggle", seq=1).decode("utf-8")
        for token in ("[rtc_stream]", "[hw-control]", "conn_id=0x808", "control=k2", "action=click", "field=lamp", "value=toggle", f"raw_json={expected_raw}"):
            self.assertIn(token, plain)


if __name__ == "__main__":
    unittest.main()
