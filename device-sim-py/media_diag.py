#!/usr/bin/env python3
from __future__ import annotations
"""media_diag.py — 实时音视频采集/编码/发送/音频链路性能诊断统计。

提供低开销线程安全计数器和 `media-diag show|on|off|reset` 命令入口。
"""

from collections import deque
from dataclasses import dataclass
import threading
import time
from typing import Callable
import weakref


DEFAULT_PERIODIC_INTERVAL_SEC = 5.0
MIN_CLI_INTERVAL_SEC = 1.0
MAX_CLI_INTERVAL_SEC = 300.0
_ROLLING_WINDOW_SEC = 5.0
_BUCKET_SEC = 0.5
_MAX_BUCKETS = 16


class _WindowBucket:
    __slots__ = (
        "bucket_id",
        "capture_frames",
        "encode_frames",
        "encode_dup_frames",
        "encode_bytes",
        "encode_key_frames",
        "encode_max_idr_bytes",
        "encode_time_ms_sum",
        "encode_time_ms_max",
        "send_video_frames",
        "send_video_bytes",
    )

    def __init__(self, bucket_id: int) -> None:
        self.bucket_id = bucket_id
        self.capture_frames = 0
        self.encode_frames = 0
        self.encode_dup_frames = 0
        self.encode_bytes = 0
        self.encode_key_frames = 0
        self.encode_max_idr_bytes = 0
        self.encode_time_ms_sum = 0.0
        self.encode_time_ms_max = 0.0
        self.send_video_frames = 0
        self.send_video_bytes = 0


@dataclass(frozen=True)
class MediaDiagSnapshot:
    now: float
    reset_gen: int
    window_sec: float
    # Camera capture
    capture_mode: str
    capture_fps: float
    capture_frames_window: int
    capture_frames_total: int
    # Video encode
    encode_width: int
    encode_height: int
    encode_target_fps: float
    encode_target_bitrate_kbps: int
    encode_codec: str
    encode_fps: float
    encode_frames_window: int
    encode_frames_total: int
    encode_dup_frames_window: int
    encode_dup_frames_total: int
    encode_dup_pct: float
    encode_bitrate_kbps: float
    encode_avg_frame_kb: float
    encode_max_idr_kb: float
    encode_avg_ms: float
    encode_max_ms: float
    bwe_update_count: int
    bwe_last_from_kbps: int
    bwe_last_to_kbps: int
    bwe_last_age_sec: float | None
    # Network send
    send_fps: float
    send_frames_window: int
    send_frames_total: int
    send_bytes_total: int
    send_buffer_kb: float
    send_busy_total: int
    keyframe_request_total: int
    viewer_count: int
    # Audio
    mic_sample_rate: int
    speaker_sample_rate: int
    mic_overflow_total: int
    speaker_underflow_total: int
    speaker_dropped_total: int
    jitter_buffer_ms: float
    aec_enabled: bool
    aec_delay_ms: int
    # Cumulative raw counters (used for periodic interval deltas)
    encode_bytes_total: int
    encode_time_ms_total: float
    encode_max_idr_bytes_total: int
    encode_time_ms_max_total: float


class MediaDiagCollector:
    """线程安全的轻量级音视频诊断统计收集器。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._reset_gen = 0
        self._reset_ts = self._clock()
        self._buckets: deque[_WindowBucket] = deque(maxlen=_MAX_BUCKETS)

        # Static/current configuration metadata (preserved across reset())
        self._capture_mode = "未启动"
        self._encode_width = 0
        self._encode_height = 0
        self._encode_target_fps = 0.0
        self._encode_target_bitrate_kbps = 0
        self._encode_codec = ""
        self._mic_sample_rate = 0
        self._speaker_sample_rate = 0
        self._aec_enabled = False
        self._aec_delay_ms = 0

        # Cumulative counters (cleared on reset())
        self._capture_frames_total = 0
        self._encode_frames_total = 0
        self._encode_dup_frames_total = 0
        self._encode_bytes_total = 0
        self._encode_key_frames_total = 0
        self._encode_max_idr_bytes_total = 0
        self._encode_time_ms_total = 0.0
        self._encode_time_ms_max_total = 0.0
        self._send_video_frames_total = 0
        self._send_video_bytes_total = 0
        self._send_busy_total = 0
        self._keyframe_request_total = 0
        self._mic_overflow_total = 0
        self._speaker_underflow_total = 0
        self._speaker_dropped_total = 0
        self._bwe_update_count = 0
        self._bwe_last_from_kbps = 0
        self._bwe_last_to_kbps = 0
        self._bwe_last_ts: float | None = None

        # Live probe hooks (invoked only when taking a snapshot)
        self._stream_live_provider: Callable[[], tuple[int, int]] | None = None
        self._speaker_ref: weakref.ReferenceType | None = None
        self._jitter_buffer_ms_fallback = 0.0

        # Periodic printer state
        self._periodic_lock = threading.Lock()
        self._periodic_stop = threading.Event()
        self._periodic_thread: threading.Thread | None = None
        self._periodic_interval = DEFAULT_PERIODIC_INTERVAL_SEC

    # ── 内部时间分桶辅助 ────────────────────────────────────────────────────

    def _current_bucket_locked(self, now: float) -> _WindowBucket:
        bucket_id = int(now / _BUCKET_SEC)
        if self._buckets and self._buckets[-1].bucket_id == bucket_id:
            return self._buckets[-1]
        bucket = _WindowBucket(bucket_id)
        self._buckets.append(bucket)
        return bucket

    def _window_range_locked(self, now: float) -> tuple[list[_WindowBucket], float]:
        elapsed = max(0.0, now - self._reset_ts)
        if elapsed <= _ROLLING_WINDOW_SEC:
            return list(self._buckets), elapsed
        cutoff_id = int((now - _ROLLING_WINDOW_SEC) / _BUCKET_SEC) + 1
        cutoff_start = cutoff_id * _BUCKET_SEC
        while self._buckets and self._buckets[0].bucket_id < cutoff_id:
            self._buckets.popleft()
        window_sec = max(0.0, now - max(self._reset_ts, cutoff_start))
        return list(self._buckets), window_sec

    # ── 记录接口（热路径零拷贝、仅改标量）──────────────────────────────────

    def record_capture_mode(self, mode: str) -> None:
        if not mode:
            return
        with self._lock:
            self._capture_mode = str(mode)

    def record_capture_frame(self) -> None:
        now = self._clock()
        with self._lock:
            self._capture_frames_total += 1
            self._current_bucket_locked(now).capture_frames += 1

    def record_video_encoder_config(
        self,
        *,
        width: int,
        height: int,
        target_fps: float,
        target_bitrate_bps: int = 0,
        codec: str = "h264",
    ) -> None:
        with self._lock:
            self._encode_width = int(width)
            self._encode_height = int(height)
            self._encode_target_fps = float(target_fps)
            self._encode_target_bitrate_kbps = int(target_bitrate_bps) // 1000
            self._encode_codec = str(codec or "h264")

    def record_video_encode(
        self,
        *,
        frame_bytes: int,
        is_key: bool = False,
        is_duplicate: bool = False,
        encode_ms: float = 0.0,
    ) -> None:
        now = self._clock()
        size = max(0, int(frame_bytes))
        ms = max(0.0, float(encode_ms))
        with self._lock:
            self._encode_frames_total += 1
            if is_duplicate:
                self._encode_dup_frames_total += 1
            self._encode_bytes_total += size
            if is_key:
                self._encode_key_frames_total += 1
                if size > self._encode_max_idr_bytes_total:
                    self._encode_max_idr_bytes_total = size
            self._encode_time_ms_total += ms
            if ms > self._encode_time_ms_max_total:
                self._encode_time_ms_max_total = ms

            bucket = self._current_bucket_locked(now)
            bucket.encode_frames += 1
            if is_duplicate:
                bucket.encode_dup_frames += 1
            bucket.encode_bytes += size
            if is_key:
                bucket.encode_key_frames += 1
                if size > bucket.encode_max_idr_bytes:
                    bucket.encode_max_idr_bytes = size
            bucket.encode_time_ms_sum += ms
            if ms > bucket.encode_time_ms_max:
                bucket.encode_time_ms_max = ms

    def record_bwe_bitrate_update(self, *, old_bps: int, new_bps: int) -> None:
        now = self._clock()
        old_kbps = max(0, int(old_bps) // 1000)
        new_kbps = max(0, int(new_bps) // 1000)
        with self._lock:
            self._encode_target_bitrate_kbps = new_kbps
            self._bwe_update_count += 1
            self._bwe_last_from_kbps = old_kbps
            self._bwe_last_to_kbps = new_kbps
            self._bwe_last_ts = now

    def register_stream_live_provider(
        self, provider: Callable[[], tuple[int, int]] | None
    ) -> None:
        """注册实时流状态回调，返回 (viewer_count, send_buffer_used_bytes)。"""
        with self._lock:
            self._stream_live_provider = provider

    def record_video_send(self, frame_bytes: int) -> None:
        now = self._clock()
        size = max(0, int(frame_bytes))
        with self._lock:
            self._send_video_frames_total += 1
            self._send_video_bytes_total += size
            bucket = self._current_bucket_locked(now)
            bucket.send_video_frames += 1
            bucket.send_video_bytes += size

    def record_send_busy(self) -> None:
        with self._lock:
            self._send_busy_total += 1

    def record_keyframe_request(self) -> None:
        with self._lock:
            self._keyframe_request_total += 1

    def record_mic_rate(self, sample_rate: int) -> None:
        with self._lock:
            self._mic_sample_rate = max(0, int(sample_rate))

    def record_mic_overflow(self) -> None:
        with self._lock:
            self._mic_overflow_total += 1

    def record_speaker_rate(self, sample_rate: int) -> None:
        with self._lock:
            self._speaker_sample_rate = max(0, int(sample_rate))

    def record_speaker_underflow(self) -> None:
        with self._lock:
            self._speaker_underflow_total += 1

    def record_speaker_dropped(self, count: int = 1) -> None:
        if count <= 0:
            return
        with self._lock:
            self._speaker_dropped_total += int(count)

    def register_speaker_playback(self, speaker) -> None:
        if speaker is None:
            ref = None
        else:
            try:
                ref = weakref.ref(speaker)
            except TypeError:
                ref = lambda s=speaker: s
        with self._lock:
            self._speaker_ref = ref

    def record_jitter_buffer_ms(self, buffered_ms: float) -> None:
        with self._lock:
            self._jitter_buffer_ms_fallback = max(0.0, float(buffered_ms))

    def record_aec_state(self, *, enabled: bool, delay_ms: int | None = None) -> None:
        with self._lock:
            self._aec_enabled = bool(enabled)
            if delay_ms is not None:
                self._aec_delay_ms = max(0, int(delay_ms))

    def record_aec_delay(self, delay_ms: int) -> None:
        with self._lock:
            self._aec_delay_ms = max(0, int(delay_ms))

    def reset(self) -> None:
        now = self._clock()
        with self._lock:
            self._reset_gen += 1
            self._reset_ts = now
            self._buckets.clear()
            self._capture_frames_total = 0
            self._encode_frames_total = 0
            self._encode_dup_frames_total = 0
            self._encode_bytes_total = 0
            self._encode_key_frames_total = 0
            self._encode_max_idr_bytes_total = 0
            self._encode_time_ms_total = 0.0
            self._encode_time_ms_max_total = 0.0
            self._send_video_frames_total = 0
            self._send_video_bytes_total = 0
            self._send_busy_total = 0
            self._keyframe_request_total = 0
            self._mic_overflow_total = 0
            self._speaker_underflow_total = 0
            self._speaker_dropped_total = 0
            self._bwe_update_count = 0
            self._bwe_last_from_kbps = 0
            self._bwe_last_to_kbps = 0
            self._bwe_last_ts = None

    # ── 快照与格式化 ────────────────────────────────────────────────────────

    def _query_live_gauges(self) -> tuple[int, int, float]:
        with self._lock:
            stream_provider = self._stream_live_provider
            speaker_ref = self._speaker_ref
            jb_fallback = self._jitter_buffer_ms_fallback
        viewer_count = 0
        send_buf_bytes = 0
        if callable(stream_provider):
            try:
                viewers, buf_bytes = stream_provider()
                viewer_count = max(0, int(viewers))
                send_buf_bytes = max(0, int(buf_bytes))
            except Exception:
                pass
        jb_ms = jb_fallback
        speaker = speaker_ref() if speaker_ref is not None else None
        if speaker is not None:
            if hasattr(speaker, "buffered_ms"):
                try:
                    jb_ms = max(0.0, float(speaker.buffered_ms))
                except Exception:
                    pass
            else:
                jb = getattr(speaker, "_jitter_buffer", None)
                if jb is not None:
                    try:
                        jb_ms = max(0.0, float(jb.buffered_ms))
                    except Exception:
                        pass
        return viewer_count, send_buf_bytes, jb_ms

    def snapshot(self) -> MediaDiagSnapshot:
        viewer_count, send_buf_bytes, jb_ms = self._query_live_gauges()
        now = self._clock()
        with self._lock:
            buckets, window_sec = self._window_range_locked(now)
            cap_w = sum(b.capture_frames for b in buckets)
            enc_w = sum(b.encode_frames for b in buckets)
            dup_w = sum(b.encode_dup_frames for b in buckets)
            enc_bytes_w = sum(b.encode_bytes for b in buckets)
            enc_ms_sum_w = sum(b.encode_time_ms_sum for b in buckets)
            enc_ms_max_w = max((b.encode_time_ms_max for b in buckets), default=0.0)
            max_idr_w = max((b.encode_max_idr_bytes for b in buckets), default=0)
            send_w = sum(b.send_video_frames for b in buckets)

            cap_fps = (cap_w / window_sec) if window_sec > 0.0 else 0.0
            enc_fps = (enc_w / window_sec) if window_sec > 0.0 else 0.0
            send_fps = (send_w / window_sec) if window_sec > 0.0 else 0.0
            dup_pct = (100.0 * dup_w / enc_w) if enc_w > 0 else 0.0
            bitrate_kbps = (enc_bytes_w * 8.0 / 1000.0 / window_sec) if window_sec > 0.0 else 0.0
            avg_frame_kb = (enc_bytes_w / enc_w / 1024.0) if enc_w > 0 else 0.0
            max_idr_bytes = max_idr_w if max_idr_w > 0 else self._encode_max_idr_bytes_total
            max_idr_kb = max_idr_bytes / 1024.0
            avg_ms = (enc_ms_sum_w / enc_w) if enc_w > 0 else 0.0
            max_ms = enc_ms_max_w if enc_w > 0 else self._encode_time_ms_max_total
            bwe_age = (
                max(0.0, now - self._bwe_last_ts)
                if self._bwe_last_ts is not None
                else None
            )

            return MediaDiagSnapshot(
                now=now,
                reset_gen=self._reset_gen,
                window_sec=window_sec,
                capture_mode=self._capture_mode,
                capture_fps=cap_fps,
                capture_frames_window=cap_w,
                capture_frames_total=self._capture_frames_total,
                encode_width=self._encode_width,
                encode_height=self._encode_height,
                encode_target_fps=self._encode_target_fps,
                encode_target_bitrate_kbps=self._encode_target_bitrate_kbps,
                encode_codec=self._encode_codec,
                encode_fps=enc_fps,
                encode_frames_window=enc_w,
                encode_frames_total=self._encode_frames_total,
                encode_dup_frames_window=dup_w,
                encode_dup_frames_total=self._encode_dup_frames_total,
                encode_dup_pct=dup_pct,
                encode_bitrate_kbps=bitrate_kbps,
                encode_avg_frame_kb=avg_frame_kb,
                encode_max_idr_kb=max_idr_kb,
                encode_avg_ms=avg_ms,
                encode_max_ms=max_ms,
                bwe_update_count=self._bwe_update_count,
                bwe_last_from_kbps=self._bwe_last_from_kbps,
                bwe_last_to_kbps=self._bwe_last_to_kbps,
                bwe_last_age_sec=bwe_age,
                send_fps=send_fps,
                send_frames_window=send_w,
                send_frames_total=self._send_video_frames_total,
                send_bytes_total=self._send_video_bytes_total,
                send_buffer_kb=send_buf_bytes / 1024.0,
                send_busy_total=self._send_busy_total,
                keyframe_request_total=self._keyframe_request_total,
                viewer_count=viewer_count,
                mic_sample_rate=self._mic_sample_rate,
                speaker_sample_rate=self._speaker_sample_rate,
                mic_overflow_total=self._mic_overflow_total,
                speaker_underflow_total=self._speaker_underflow_total,
                speaker_dropped_total=self._speaker_dropped_total,
                jitter_buffer_ms=jb_ms,
                aec_enabled=self._aec_enabled,
                aec_delay_ms=self._aec_delay_ms,
                encode_bytes_total=self._encode_bytes_total,
                encode_time_ms_total=self._encode_time_ms_total,
                encode_max_idr_bytes_total=self._encode_max_idr_bytes_total,
                encode_time_ms_max_total=self._encode_time_ms_max_total,
            )

    @staticmethod
    def _format_rate(rate_hz: int) -> str:
        if rate_hz <= 0:
            return "-"
        if rate_hz % 1000 == 0:
            return f"{rate_hz // 1000}kHz"
        return f"{rate_hz}Hz"

    def format_report(self, snap: MediaDiagSnapshot | None = None) -> str:
        s = self.snapshot() if snap is None else snap
        size_label = (
            f"{s.encode_width}x{s.encode_height}"
            if s.encode_width > 0 and s.encode_height > 0
            else "-"
        )
        target_fps_label = (
            f"{s.encode_target_fps:g}fps" if s.encode_target_fps > 0 else "-"
        )
        codec_label = f" ({s.encode_codec})" if s.encode_codec else ""
        aec_label = (
            f"启用 (延迟={s.aec_delay_ms} ms)"
            if s.aec_enabled
            else (f"未启用 (上次延迟={s.aec_delay_ms} ms)" if s.aec_delay_ms > 0 else "未启用")
        )
        mic_rate = f"{s.mic_sample_rate}Hz" if s.mic_sample_rate > 0 else "-"
        spk_rate = f"{s.speaker_sample_rate}Hz" if s.speaker_sample_rate > 0 else "-"
        target_kbps_label = (
            f"{s.encode_target_bitrate_kbps} kbps"
            if s.encode_target_bitrate_kbps > 0
            else "-"
        )
        bwe_label = (
            f"{s.bwe_last_from_kbps}->{s.bwe_last_to_kbps} kbps "
            f"({s.bwe_last_age_sec:.1f}s前, 共{s.bwe_update_count}次)"
            if s.bwe_update_count > 0 and s.bwe_last_age_sec is not None
            else "无调整"
        )
        lines = [
            f"[media-diag] ═══ 音视频实时诊断报告（窗口 {s.window_sec:.1f}s）═══",
            (
                f"  摄像头采集: 模式={s.capture_mode} | "
                f"采集FPS={s.capture_fps:.1f} | 累计帧数={s.capture_frames_total}"
            ),
            (
                f"  视频编码  : {size_label} 目标{target_fps_label}{codec_label} | "
                f"编码FPS={s.encode_fps:.1f} | "
                f"重复帧={s.encode_dup_frames_window} ({s.encode_dup_pct:.1f}%)"
            ),
            (
                f"              码率={s.encode_bitrate_kbps:.1f} kbps (目标={target_kbps_label} | BWE={bwe_label})"
            ),
            (
                f"              平均帧={s.encode_avg_frame_kb:.1f} KB | "
                f"最大IDR={s.encode_max_idr_kb:.1f} KB | "
                f"耗时={s.encode_avg_ms:.1f}/{s.encode_max_ms:.1f} ms(均/最大)"
            ),
            (
                f"  网络发送  : 发送FPS={s.send_fps:.1f} | "
                f"发送缓冲={s.send_buffer_kb:.1f} KB | "
                f"BUSY={s.send_busy_total} | "
                f"关键帧请求={s.keyframe_request_total} | "
                f"观看者={s.viewer_count}"
            ),
            (
                f"  音频链路  : 麦克风={mic_rate} (溢出={s.mic_overflow_total}) | "
                f"扬声器={spk_rate} (欠载={s.speaker_underflow_total}) | "
                f"抖动缓冲={s.jitter_buffer_ms:.1f} ms | AEC3={aec_label}"
            ),
        ]
        return "\n".join(lines)

    def format_summary_line(
        self,
        snap: MediaDiagSnapshot,
        prev: MediaDiagSnapshot | None = None,
    ) -> str:
        if prev is not None and prev.reset_gen == snap.reset_gen and snap.now > prev.now:
            dt = snap.now - prev.now
            cap_fps = (snap.capture_frames_total - prev.capture_frames_total) / dt
            enc_delta = snap.encode_frames_total - prev.encode_frames_total
            dup_delta = snap.encode_dup_frames_total - prev.encode_dup_frames_total
            bytes_delta = snap.encode_bytes_total - prev.encode_bytes_total
            ms_delta = snap.encode_time_ms_total - prev.encode_time_ms_total
            send_delta = snap.send_frames_total - prev.send_frames_total
            enc_fps = enc_delta / dt
            dup_pct = (100.0 * dup_delta / enc_delta) if enc_delta > 0 else 0.0
            kbps = bytes_delta * 8.0 / 1000.0 / dt
            avg_ms = (ms_delta / enc_delta) if enc_delta > 0 else 0.0
            send_fps = send_delta / dt
        else:
            cap_fps = snap.capture_fps
            enc_fps = snap.encode_fps
            dup_pct = snap.encode_dup_pct
            kbps = snap.encode_bitrate_kbps
            avg_ms = snap.encode_avg_ms
            send_fps = snap.send_fps

        mic_rate = self._format_rate(snap.mic_sample_rate)
        spk_rate = self._format_rate(snap.speaker_sample_rate)
        aec_text = f"{snap.aec_delay_ms}ms" if snap.aec_enabled else "off"
        bitrate_text = (
            f"{kbps:.0f}/{snap.encode_target_bitrate_kbps}kbps"
            if snap.encode_target_bitrate_kbps > 0
            else f"{kbps:.0f}kbps"
        )
        return (
            f"[media-diag] 采集={cap_fps:.1f}fps({snap.capture_mode}) | "
            f"编码={enc_fps:.1f}fps(重复{dup_pct:.1f}%) {bitrate_text} {avg_ms:.1f}ms | "
            f"发送={send_fps:.1f}fps buf={snap.send_buffer_kb:.1f}KB "
            f"busy={snap.send_busy_total} viewers={snap.viewer_count} | "
            f"音频=mic:{mic_rate}(ovf={snap.mic_overflow_total})/"
            f"spk:{spk_rate}(udf={snap.speaker_underflow_total}) "
            f"jb={snap.jitter_buffer_ms:.0f}ms aec={aec_text}"
        )

    # ── 周期打印控制 ────────────────────────────────────────────────────────

    def is_periodic_running(self) -> bool:
        with self._periodic_lock:
            return self._periodic_thread is not None and self._periodic_thread.is_alive()

    def start_periodic(
        self,
        interval_sec: float = DEFAULT_PERIODIC_INTERVAL_SEC,
        *,
        emit_fn: Callable[[str], None] | None = None,
    ) -> float:
        interval = float(interval_sec)
        if interval <= 0:
            raise ValueError("周期秒数必须大于 0")
        output = emit_fn or (lambda line: print(line, flush=True))
        self.stop_periodic()
        with self._periodic_lock:
            stop_event = threading.Event()
            self._periodic_stop = stop_event
            self._periodic_interval = interval

            def _loop() -> None:
                prev = self.snapshot()
                while not stop_event.wait(interval):
                    current = self.snapshot()
                    try:
                        output(self.format_summary_line(current, prev))
                    except Exception:
                        pass
                    prev = current

            thread = threading.Thread(
                target=_loop,
                daemon=True,
                name="media-diag-reporter",
            )
            self._periodic_thread = thread
            thread.start()
        return interval

    def stop_periodic(self) -> bool:
        with self._periodic_lock:
            stop_event = self._periodic_stop
            thread = self._periodic_thread
            self._periodic_thread = None
        stop_event.set()
        was_running = thread is not None and thread.is_alive()
        if was_running and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        return was_running

    # ── 终端命令入口 ────────────────────────────────────────────────────────

    def handle_command(
        self,
        args: list[str],
        *,
        emit_fn: Callable[[str], None] | None = None,
    ) -> str:
        usage = "用法：media-diag show | on [秒数] | off | reset"
        if not args:
            return usage
        action = args[0].lower()
        if action == "show":
            if len(args) != 1:
                return usage
            return self.format_report()
        if action == "reset":
            if len(args) != 1:
                return usage
            self.reset()
            return "[media-diag] 统计计数器已重置"
        if action == "off":
            if len(args) != 1:
                return usage
            was_running = self.stop_periodic()
            return (
                "[media-diag] 已关闭周期诊断输出"
                if was_running
                else "[media-diag] 周期诊断输出未开启"
            )
        if action == "on":
            if len(args) > 2:
                return usage
            interval = DEFAULT_PERIODIC_INTERVAL_SEC
            if len(args) == 2:
                try:
                    interval = float(args[1])
                except ValueError:
                    return f"无效的周期秒数：{args[1]}（范围 {int(MIN_CLI_INTERVAL_SEC)}–{int(MAX_CLI_INTERVAL_SEC)}）"
                if not (MIN_CLI_INTERVAL_SEC <= interval <= MAX_CLI_INTERVAL_SEC):
                    return f"无效的周期秒数：{args[1]}（范围 {int(MIN_CLI_INTERVAL_SEC)}–{int(MAX_CLI_INTERVAL_SEC)}）"
            self.start_periodic(interval, emit_fn=emit_fn)
            interval_text = (
                f"{int(interval)}" if interval == int(interval) else f"{interval:g}"
            )
            return f"[media-diag] 已开启周期诊断输出（每 {interval_text} 秒）"
        return usage


# 进程级单例
default_collector = MediaDiagCollector()

record_capture_mode = default_collector.record_capture_mode
record_capture_frame = default_collector.record_capture_frame
record_video_encoder_config = default_collector.record_video_encoder_config
record_video_encode = default_collector.record_video_encode
record_bwe_bitrate_update = default_collector.record_bwe_bitrate_update
register_stream_live_provider = default_collector.register_stream_live_provider
record_video_send = default_collector.record_video_send
record_send_busy = default_collector.record_send_busy
record_keyframe_request = default_collector.record_keyframe_request
record_mic_rate = default_collector.record_mic_rate
record_mic_overflow = default_collector.record_mic_overflow
record_speaker_rate = default_collector.record_speaker_rate
record_speaker_underflow = default_collector.record_speaker_underflow
record_speaker_dropped = default_collector.record_speaker_dropped
register_speaker_playback = default_collector.register_speaker_playback
record_jitter_buffer_ms = default_collector.record_jitter_buffer_ms
record_aec_state = default_collector.record_aec_state
record_aec_delay = default_collector.record_aec_delay
snapshot = default_collector.snapshot
format_report = default_collector.format_report
reset = default_collector.reset
start_periodic = default_collector.start_periodic
stop_periodic = default_collector.stop_periodic
is_periodic_running = default_collector.is_periodic_running
handle_command = default_collector.handle_command
