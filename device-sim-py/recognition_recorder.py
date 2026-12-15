"""Interactive AI voice recorder (start / pause / resume / stop + 5 MiB auto-stop)."""

import audioop
from collections import deque
import json
import threading
import time

from audio_recognition import MAX_UPLOAD_BYTES

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2
FRAME_BYTES = CHANNELS * SAMPLE_WIDTH
BYTES_PER_SECOND = SAMPLE_RATE * FRAME_BYTES
OPUS_FRAME_BYTES = SAMPLE_RATE * 20 // 1000 * FRAME_BYTES  # 640 bytes (20ms 16kHz mono PCM16)
WAV_HEADER_BYTES = 44
PROGRESS_EMIT_INTERVAL = 0.08
WAVEFORM_BARS = 32
NOISE_FLOOR_RMS = 450
PEAK_SPEECH_RMS = 8000.0


def _format_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1 << 20):.2f} MB"


def _chunk_level(pcm: bytes) -> float:
    if len(pcm) < FRAME_BYTES:
        return 0.0
    rms = audioop.rms(pcm, SAMPLE_WIDTH)
    if rms <= NOISE_FLOOR_RMS:
        return 0.0
    normalized = (rms - NOISE_FLOOR_RMS) / (PEAK_SPEECH_RMS - NOISE_FLOOR_RMS)
    return round(min(1.0, normalized ** 0.8), 2)


class RecognitionRecorder:
    """Manages interactive recording sessions and uploads PCM to recognition-srv."""

    def __init__(self, recognition, acquire_lease, release_lease, open_audio_source, on_state=None):
        self._recognition = recognition
        self._acquire_lease = acquire_lease
        self._release_lease = release_lease
        self._open_audio_source = open_audio_source
        self._on_state = on_state or (lambda _state: None)

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._status = "idle"
        self._service_enabled = None
        self._service_reason = ""
        self._recorded_bytes = 0
        self._max_bytes = MAX_UPLOAD_BYTES
        self._duration_sec = 0.0
        self._feedback = ""
        self._last_request_id = ""
        self._auto_stopped = False
        self._levels = deque(maxlen=WAVEFORM_BARS)

        self._paused = False
        self._stop_requested = False
        self._cancel_requested = False
        self._shutdown = False
        self._worker = None
        self._config_thread = None

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict:
        return {
            "status": self._status,
            "service_enabled": self._service_enabled,
            "service_reason": self._service_reason,
            "recorded_bytes": self._recorded_bytes,
            "max_bytes": self._max_bytes,
            "duration_sec": self._duration_sec,
            "feedback": self._feedback,
            "last_request_id": self._last_request_id,
            "auto_stopped": self._auto_stopped,
            "levels": list(self._levels),
        }

    def _emit_locked(self):
        snap = self._snapshot_locked()
        return snap

    def _publish(self, snap: dict):
        try:
            self._on_state(snap)
        except Exception:
            pass

    @staticmethod
    def _compute_limits(limits: dict) -> tuple[int, int]:
        limits = limits or {}
        raw_max_file = limits.get("max_file_bytes", MAX_UPLOAD_BYTES)
        max_file_bytes = min(int(raw_max_file), MAX_UPLOAD_BYTES)
        max_pcm_bytes = max(0, ((max_file_bytes - WAV_HEADER_BYTES) // FRAME_BYTES) * FRAME_BYTES)
        max_audio_seconds = limits.get("max_audio_seconds")
        if isinstance(max_audio_seconds, (int, float)) and max_audio_seconds > 0:
            max_by_sec = (int(max_audio_seconds * BYTES_PER_SECOND) // FRAME_BYTES) * FRAME_BYTES
            if max_by_sec < max_pcm_bytes:
                max_pcm_bytes = max_by_sec
                max_file_bytes = max_pcm_bytes + WAV_HEADER_BYTES
        return max_file_bytes, max_pcm_bytes

    def refresh_config(self) -> None:
        """Query /v1/recognition/config in background and emit availability state."""
        with self._lock:
            if self._shutdown:
                return
            if self._config_thread is not None and self._config_thread.is_alive():
                return
            thread = threading.Thread(target=self._run_refresh_config, daemon=True,
                                      name="recognition-config")
            self._config_thread = thread
        thread.start()

    def _run_refresh_config(self) -> None:
        try:
            config_state = self._recognition.fetch_config()
            try:
                pipeline, limits, names, _scheme_id = self._recognition.require_recorder_available(config_state)
                max_file_bytes, _ = self._compute_limits(limits)
                enabled, reason = True, ""
                label = "、".join(names) if names else pipeline
                print(f"[recognition] AI 录音笔已就绪：{label}（上限 {_format_mb(max_file_bytes)}）", flush=True)
            except ValueError as exc:
                max_file_bytes, _ = self._compute_limits(config_state.get("upload_limits") or {})
                enabled, reason = False, str(exc)
                print(f"[recognition] AI 录音笔未就绪：{reason}", flush=True)
            with self._lock:
                self._service_enabled = enabled
                self._service_reason = reason
                if self._status == "idle":
                    self._max_bytes = max_file_bytes
                    if not enabled:
                        self._feedback = reason
                    elif self._feedback == "" or "开关未开启" in self._feedback or "不可用" in self._feedback or "千问" in self._feedback:
                        self._feedback = ""
                snap = self._emit_locked()
            self._publish(snap)
        except Exception as exc:
            message = self._recognition.format_error(exc)
            print(f"[recognition] AI 录音笔状态检查失败：{message}", flush=True)
            with self._lock:
                self._service_enabled = False
                self._service_reason = message
                if self._status == "idle":
                    self._feedback = message
                snap = self._emit_locked()
            self._publish(snap)

    def start(self) -> bool:
        """Start recording (or resume if paused). Checks service config before capturing."""
        with self._lock:
            if self._shutdown:
                return False
            if self._status == "paused":
                self._paused = False
                self._status = "recording"
                self._feedback = "继续录音…"
                self._cond.notify_all()
                snap = self._emit_locked()
                resumed = True
                worker = None
            elif self._status in ("starting", "recording", "uploading"):
                message = "正在上传识别音频，请稍候" if self._status == "uploading" else "录音正在进行中"
                print(f"[recognition] {message}", flush=True)
                return False
            else:
                resumed = False
                self._status = "starting"
                self._paused = False
                self._stop_requested = False
                self._cancel_requested = False
                self._recorded_bytes = 0
                self._duration_sec = 0.0
                self._auto_stopped = False
                self._levels.clear()
                self._feedback = "正在检查 AI 录音笔服务状态…"
                snap = self._emit_locked()
                worker = threading.Thread(target=self._run_session, daemon=True,
                                          name="recognition-recorder")
                self._worker = worker
        if resumed:
            print("[recognition] AI 录音笔继续录音", flush=True)
            self._publish(snap)
            return True
        self._publish(snap)
        worker.start()
        return True

    def pause(self) -> bool:
        with self._lock:
            if self._status != "recording":
                print("[recognition] 当前未在录音，无法暂停", flush=True)
                return False
            self._paused = True
            self._status = "paused"
            self._feedback = "录音已暂停"
            self._cond.notify_all()
            snap = self._emit_locked()
        print("[recognition] AI 录音笔已暂停", flush=True)
        self._publish(snap)
        return True

    def resume(self) -> bool:
        with self._lock:
            if self._status != "paused":
                print("[recognition] 当前未处于暂停状态", flush=True)
                return False
            self._paused = False
            self._status = "recording"
            self._feedback = "继续录音…"
            self._cond.notify_all()
            snap = self._emit_locked()
        print("[recognition] AI 录音笔继续录音", flush=True)
        self._publish(snap)
        return True

    def stop(self) -> bool:
        with self._lock:
            if self._status == "starting":
                self._cancel_requested = True
                self._cond.notify_all()
                return True
            if self._status not in ("recording", "paused"):
                print("[recognition] 当前没有进行中的录音", flush=True)
                return False
            self._stop_requested = True
            self._paused = False
            self._cond.notify_all()
        print("[recognition] AI 录音笔停止录音，准备上报识别", flush=True)
        return True

    def cancel(self) -> bool:
        with self._lock:
            if self._status not in ("starting", "recording", "paused"):
                return False
            self._cancel_requested = True
            self._paused = False
            self._cond.notify_all()
        return True

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            self._cancel_requested = True
            self._paused = False
            self._cond.notify_all()
            worker = self._worker
            cfg_thread = self._config_thread
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=5.0)
        if cfg_thread is not None and cfg_thread is not threading.current_thread():
            cfg_thread.join(timeout=2.0)

    def _fail_to_idle(self, message: str, *, service_enabled=None, service_reason=None):
        with self._lock:
            self._status = "idle"
            self._paused = False
            self._stop_requested = False
            self._cancel_requested = False
            if service_enabled is not None:
                self._service_enabled = service_enabled
            if service_reason is not None:
                self._service_reason = service_reason
            self._feedback = message
            snap = self._emit_locked()
        print(f"[recognition] {message}", flush=True)
        self._publish(snap)

    def _open_opus_encoder(self):
        from ai_audio_codec import AudioCodec
        from opus_recording import OggOpusBuffer
        codec = AudioCodec("opus_16khz", encode=True)
        try:
            writer = OggOpusBuffer(SAMPLE_RATE)
        except BaseException:
            codec.close()
            raise
        return codec, writer

    def _run_session(self) -> None:
        # 1. Verify the device has enabled the recognition service before starting.
        try:
            config_state = self._recognition.fetch_config()
            pipeline, limits, _names, scheme_id = self._recognition.require_recorder_available(config_state)
        except Exception as exc:
            message = self._recognition.format_error(exc)
            self._fail_to_idle(message, service_enabled=False, service_reason=message)
            return

        use_opus = False
        opus_codec = None
        ogg_writer = None
        if pipeline == "audio_asr_llm" and limits.get("accepts_ogg_opus", True):
            try:
                opus_codec, ogg_writer = self._open_opus_encoder()
                use_opus = True
            except Exception as exc:
                print(f"[recognition] Opus 编码不可用，回退 WAV 录音：{exc}", flush=True)

        if use_opus:
            max_file_bytes = min(int(limits.get("ogg_max_file_bytes", MAX_UPLOAD_BYTES)), MAX_UPLOAD_BYTES)
            max_pcm_bytes = 0
        else:
            effective_limits = dict(limits or {})
            if pipeline == "audio_asr_llm" and "wav_max_file_bytes" in effective_limits:
                effective_limits["max_file_bytes"] = effective_limits["wav_max_file_bytes"]
            max_file_bytes, max_pcm_bytes = self._compute_limits(effective_limits)
            if max_pcm_bytes < BYTES_PER_SECOND:
                self._fail_to_idle("当前上传限制不足 1 秒录音，请检查识别配置",
                                   service_enabled=True, service_reason="")
                return

        early_cancel_snap = None
        with self._lock:
            if self._cancel_requested or self._shutdown:
                self._status = "idle"
                self._service_enabled = True
                self._service_reason = ""
                self._max_bytes = max_file_bytes
                self._feedback = "录音已取消，未上传"
                early_cancel_snap = self._emit_locked()
        if early_cancel_snap is not None:
            if opus_codec is not None:
                opus_codec.close()
            if ogg_writer is not None:
                ogg_writer.close()
            self._publish(early_cancel_snap)
            return

        # 2. Acquire exclusive RECOGNITION session lease.
        try:
            lease, cancel_event = self._acquire_lease()
        except Exception as exc:
            if opus_codec is not None:
                opus_codec.close()
            if ogg_writer is not None:
                ogg_writer.close()
            message = self._recognition.format_error(exc)
            self._fail_to_idle(message, service_enabled=True, service_reason="")
            return

        # 3. Capture audio until stopped, cancelled, or reaching max_file_bytes (up to 5 MiB).
        source = None
        buffer = bytearray()
        opus_pcm_pending = bytearray()
        total_pcm_bytes = 0
        auto_stopped = False
        cancelled = False
        capture_error = None
        ogg_data = b""
        try:
            source = self._open_audio_source()
            source.start()
            stream_running = True
            codec_label = "Ogg Opus" if use_opus else "WAV"
            with self._lock:
                self._status = "recording"
                self._service_enabled = True
                self._service_reason = ""
                self._max_bytes = max_file_bytes
                self._recorded_bytes = 0
                self._duration_sec = 0.0
                self._auto_stopped = False
                self._levels.clear()
                self._feedback = f"正在录音（{codec_label}）…"
                snap = self._emit_locked()
            print(f"[recognition] AI 录音笔开始录音（{codec_label}，上限 {_format_mb(max_file_bytes)}）", flush=True)
            self._publish(snap)

            last_emit = time.monotonic()
            window_level = 0.0
            while True:
                with self._lock:
                    if self._cancel_requested or self._shutdown or cancel_event.is_set():
                        cancelled = True
                        break
                    if self._stop_requested:
                        break
                    is_paused = self._paused

                if is_paused:
                    if stream_running:
                        source.stop()
                        stream_running = False
                        current_bytes = (
                            ogg_writer.total_bytes if use_opus else (len(buffer) + WAV_HEADER_BYTES if buffer else 0)
                        )
                        with self._lock:
                            self._recorded_bytes = current_bytes
                            self._duration_sec = round(total_pcm_bytes / BYTES_PER_SECOND, 1)
                            if window_level > 0.0:
                                self._levels.append(window_level)
                                window_level = 0.0
                            pause_snap = self._emit_locked()
                        self._publish(pause_snap)
                    with self._lock:
                        while (self._paused and not self._stop_requested
                               and not self._cancel_requested and not self._shutdown
                               and not cancel_event.is_set()):
                            self._cond.wait(timeout=0.05)
                    continue

                if not stream_running:
                    source.start()
                    stream_running = True

                chunk = source.read_chunk()
                if cancel_event.is_set():
                    cancelled = True
                    break
                if chunk:
                    aligned = len(chunk) - (len(chunk) % FRAME_BYTES)
                    if aligned > 0:
                        chunk_aligned = chunk[:aligned]
                        level = _chunk_level(chunk_aligned)
                        if level > window_level:
                            window_level = level
                        if use_opus:
                            opus_pcm_pending.extend(chunk_aligned)
                            while len(opus_pcm_pending) >= OPUS_FRAME_BYTES:
                                frame_pcm = bytes(opus_pcm_pending[:OPUS_FRAME_BYTES])
                                del opus_pcm_pending[:OPUS_FRAME_BYTES]
                                packet = opus_codec.encode(frame_pcm)
                                if ogg_writer.projected_bytes(len(packet)) > max_file_bytes:
                                    auto_stopped = True
                                    break
                                ogg_writer.write_packet(packet)
                                total_pcm_bytes += OPUS_FRAME_BYTES
                            if auto_stopped:
                                break
                        else:
                            remaining = max_pcm_bytes - len(buffer)
                            if aligned >= remaining:
                                take = (remaining // FRAME_BYTES) * FRAME_BYTES
                                if take > 0:
                                    buffer.extend(chunk_aligned[:take])
                                    total_pcm_bytes += take
                                auto_stopped = True
                                break
                            buffer.extend(chunk_aligned)
                            total_pcm_bytes += aligned

                now = time.monotonic()
                if now - last_emit >= PROGRESS_EMIT_INTERVAL:
                    last_emit = now
                    current_bytes = (
                        ogg_writer.total_bytes if use_opus else (len(buffer) + WAV_HEADER_BYTES if buffer else 0)
                    )
                    with self._lock:
                        self._recorded_bytes = current_bytes
                        self._duration_sec = round(total_pcm_bytes / BYTES_PER_SECOND, 1)
                        self._levels.append(window_level)
                        window_level = 0.0
                        snap = self._emit_locked()
                    self._publish(snap)

            if use_opus and not cancelled:
                if opus_pcm_pending and not auto_stopped:
                    padded = bytes(opus_pcm_pending).ljust(OPUS_FRAME_BYTES, b"\x00")
                    packet = opus_codec.encode(padded)
                    if ogg_writer.projected_bytes(len(packet)) <= max_file_bytes:
                        ogg_writer.write_packet(packet)
                        total_pcm_bytes += len(opus_pcm_pending)
                ogg_data = ogg_writer.finish()
        except ValueError as exc:
            capture_error = str(exc)
        except Exception as exc:
            capture_error = f"录音采集失败：{str(exc)[:240]}"
        finally:
            if source is not None:
                try:
                    source.close()
                except Exception:
                    pass
            if opus_codec is not None:
                try:
                    opus_codec.close()
                except Exception:
                    pass
            if ogg_writer is not None:
                try:
                    ogg_writer.close()
                except Exception:
                    pass
            try:
                self._release_lease(lease)
            except Exception:
                pass

        # 4. Handle capture outcome and upload audio after stopping.
        if capture_error is not None:
            self._fail_to_idle(capture_error)
            return

        if cancelled:
            self._fail_to_idle("录音已取消，未上传")
            return

        if total_pcm_bytes < BYTES_PER_SECOND:
            self._fail_to_idle("录音不足 1 秒，未上传")
            return

        final_file_bytes = len(ogg_data) if use_opus else len(buffer) + WAV_HEADER_BYTES
        final_duration = round(total_pcm_bytes / BYTES_PER_SECOND, 1)
        if auto_stopped:
            print(f"[recognition] 已达到上传上限（{_format_mb(max_file_bytes)}），自动停止录音并上报识别",
                  flush=True)
            uploading_msg = "已达上传上限，自动停止并正在上报识别…"
        else:
            uploading_msg = "录音已停止，正在上报识别…"

        with self._lock:
            self._status = "uploading"
            self._recorded_bytes = final_file_bytes
            self._duration_sec = final_duration
            self._auto_stopped = auto_stopped
            self._feedback = uploading_msg
            snap = self._emit_locked()
        self._publish(snap)

        try:
            if use_opus:
                result = self._recognition.upload_ogg_opus(
                    config_state, ogg_data, sample_rate=SAMPLE_RATE, channels=CHANNELS,
                    scheme_id=scheme_id,
                )
            else:
                result = self._recognition.upload_pcm(
                    config_state, bytes(buffer), sample_rate=SAMPLE_RATE, channels=CHANNELS,
                    pipeline=pipeline, scheme_id=scheme_id,
                )
            request_id = result.get("request_id", "") if isinstance(result, dict) else ""
            done_msg = (
                f"已达上限自动停止并上报识别（任务号 {request_id}）"
                if auto_stopped and request_id else
                "已达上限自动停止并上报识别" if auto_stopped else
                f"已停止并上报识别（任务号 {request_id}）" if request_id else
                "已停止并上报识别"
            )
            with self._lock:
                self._status = "idle"
                self._last_request_id = request_id
                self._feedback = done_msg
                snap = self._emit_locked()
            print("[recognition] " + json.dumps(result, ensure_ascii=False, indent=2), flush=True)
            self._publish(snap)
        except Exception as exc:
            self._fail_to_idle(self._recognition.format_error(exc))
