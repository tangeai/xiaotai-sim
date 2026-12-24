"""Unit and local-server integration tests for unified AI audio recognition."""

from __future__ import annotations

from contextlib import redirect_stdout
import email
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import wave

from audio_recognition import AudioRecognition
from audio_recognition_runner import (
    AUDIO_ASR_MAX_BYTES,
    AUDIO_DIRECT_MAX_BYTES,
    AudioRecognizer,
    MAX_LOCAL_AUDIO_FILE_BYTES,
    build_audio_catalog,
    extract_audio_result,
    format_audio_prepare_error,
    format_audio_result_text,
    mic_capture_support,
    prepare_audio_file_for_pipeline,
)


def _make_wav_bytes(duration_sec: float = 2.0, sample_rate: int = 16000, channels: int = 1) -> bytes:
    frames = int(sample_rate * duration_sec)
    pcm = (b"\x01\x02" * channels) * frames
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        out.writeframes(pcm)
    return buf.getvalue()


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], list[tuple[str, str, str, bytes]]]:
    raw = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + body
    msg = email.message_from_bytes(raw, policy=email_policy)
    fields: dict[str, str] = {}
    files: list[tuple[str, str, str, bytes]] = []
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition") or ""
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename is not None:
            files.append((name, filename, part.get_content_type(), payload))
        else:
            fields[name] = payload.decode("utf-8", errors="replace")
    return fields, files


class _FakeMicSource:
    def __init__(self, chunk: bytes, delay: float = 0.005):
        self.chunk = chunk
        self.delay = delay
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def read_chunk(self):
        time.sleep(self.delay)
        return self.chunk

    def close(self):
        self.closed = True


class _FakeAudioRecognitionServer:
    """In-process HTTP server implementing /v1/recognition/* for audio_direct & audio_asr_llm."""

    def __init__(self):
        self.token = "test-audio-device-jwt"
        self.storage_enabled = True
        self.config_revision = 5
        self.upload_records: list[dict] = []
        self.poll_counts: dict[str, int] = {}
        self.terminal_mode = "succeeded"  # "succeeded" | "stay_processing"
        self.tasks: dict[str, dict] = {}
        self._server = None
        self._thread = None

    def start(self) -> str:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                pass

            def _send_json(self, status_code: int, payload: dict):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _check_auth(self) -> bool:
                if self.headers.get("Authorization") != f"Bearer {parent.token}":
                    self._send_json(401, {"code": 401, "msg": "unauthorized", "data": None})
                    return False
                return True

            def do_GET(self):
                if not self._check_auth():
                    return
                if self.path == "/v1/recognition/config":
                    self._send_json(200, {
                        "code": 200,
                        "msg": "ok",
                        "data": {
                            "policy": {
                                "enabled": True,
                                "allowed": True,
                                "monthly_limit": 100,
                                "monthly_audio_seconds": 36000,
                                "revision": parent.config_revision,
                                "schemes": [
                                    {"scheme_id": "cry_detect", "scheme_version": 1},
                                    {"scheme_id": "meeting_01", "scheme_version": 1},
                                ],
                            },
                            "schemes": [
                                {"scheme_id": "cry_detect", "name": "婴儿哭声检测", "pipeline": "audio_direct", "media_type": "audio", "enabled": True},
                                {"scheme_id": "meeting_01", "name": "AI 会议纪要", "pipeline": "audio_asr_llm", "media_type": "audio", "enabled": True},
                            ],
                            "usage": {"used": 3, "audio_seconds": 120},
                            "effective_enabled": True,
                            "upload_limits": {"max_file_bytes": AUDIO_DIRECT_MAX_BYTES, "max_audio_seconds": 60},
                            "pipelines": {
                                "audio_direct": {
                                    "effective_enabled": True,
                                    "schemes": [{"scheme_id": "cry_detect", "scheme_version": 1, "name": "婴儿哭声检测"}],
                                    "upload_limits": {"max_file_bytes": AUDIO_DIRECT_MAX_BYTES, "max_audio_seconds": 60},
                                },
                                "audio_asr_llm": {
                                    "effective_enabled": parent.storage_enabled,
                                    "schemes": [{"scheme_id": "meeting_01", "scheme_version": 1, "name": "AI 会议纪要"}],
                                    "accepted": [
                                        {"codec": "opus", "container": "ogg", "sample_rate_hz": 16000, "channels": 1, "max_file_bytes": 8 << 20},
                                        {"codec": "pcm_s16le", "container": "wav", "sample_rate_hz": 16000, "channels": 1, "max_file_bytes": AUDIO_ASR_MAX_BYTES},
                                    ],
                                },
                            },
                        },
                    })
                    return
                if self.path.startswith("/v1/recognition/requests/"):
                    req_id = self.path.removeprefix("/v1/recognition/requests/")
                    task = parent.tasks.get(req_id)
                    if task is None:
                        self._send_json(404, {"code": 40400, "msg": "not found", "data": None})
                        return
                    parent.poll_counts[req_id] = parent.poll_counts.get(req_id, 0) + 1
                    polls = parent.poll_counts[req_id]
                    if task["pipeline"] == "audio_asr_llm":
                        if parent.terminal_mode == "stay_processing" or polls == 1:
                            snap = dict(
                                task,
                                status="processing",
                                status_revision=2,
                                results=[{
                                    "item_id": "item_1",
                                    "scheme_id": task["primary_scheme_id"],
                                    "name": "AI 会议纪要",
                                    "pipeline": "audio_asr_llm",
                                    "overall_status": "processing",
                                    "status": "processing",
                                    "asr": {"status": "succeeded", "segment_count": 4, "diarization": True},
                                    "summary_stage": {"status": "processing"},
                                    "speech": {"status": "skipped"},
                                }],
                            )
                        else:
                            snap = dict(
                                task,
                                status="succeeded",
                                status_revision=3,
                                results=[{
                                    "item_id": "item_1",
                                    "scheme_id": task["primary_scheme_id"],
                                    "name": "AI 会议纪要",
                                    "pipeline": "audio_asr_llm",
                                    "overall_status": "succeeded",
                                    "status": "succeeded",
                                    "result": {"summary": "会议明确了本周发布计划与分工。"},
                                    "asr": {"status": "succeeded", "segment_count": 4, "diarization": True},
                                    "summary_stage": {"status": "succeeded", "structured_result": {"title": "周会纪要"}},
                                    "speech": {"status": "skipped"},
                                }],
                            )
                    else:
                        if parent.terminal_mode == "stay_processing" or polls == 1:
                            snap = dict(task, status="processing", status_revision=2)
                        else:
                            snap = dict(
                                task,
                                status="succeeded",
                                status_revision=3,
                                results=[{
                                    "item_id": "item_1",
                                    "scheme_id": "cry_detect",
                                    "name": "婴儿哭声检测",
                                    "pipeline": "audio_direct",
                                    "overall_status": "succeeded",
                                    "status": "succeeded",
                                    "result": {
                                        "summary": "检测到持续婴儿哭声，建议及时安抚",
                                        "alarm": True,
                                        "labels": ["哭声", "高分贝"],
                                    },
                                    "speech": {"status": "ready", "url": f"/v1/recognition/requests/{req_id}/audio/item_1"},
                                }],
                            )
                    self._send_json(200, {"code": 200, "msg": "ok", "data": snap})
                    return
                self._send_json(404, {"code": 40400, "msg": "unknown path", "data": None})

            def do_POST(self):
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length)
                if self.path == "/v1/recognition/device/negotiate":
                    if not parent.storage_enabled:
                        self._send_json(503, {"code": 50300, "msg": "storage disabled", "data": None})
                        return
                    self._send_json(200, {
                        "code": 200,
                        "msg": "ok",
                        "data": {
                            "config_revision": parent.config_revision,
                            "pipelines": {
                                "audio_direct": {
                                    "effective_enabled": True,
                                    "schemes": [{"scheme_id": "cry_detect", "scheme_version": 1, "name": "婴儿哭声检测"}],
                                    "upload_limits": {"max_file_bytes": AUDIO_DIRECT_MAX_BYTES, "max_audio_seconds": 60},
                                },
                                "audio_asr_llm": {
                                    "effective_enabled": True,
                                    "schemes": [{"scheme_id": "meeting_01", "scheme_version": 1, "name": "AI 会议纪要"}],
                                    "accepted": [
                                        {"codec": "opus", "container": "ogg", "sample_rate_hz": 16000, "channels": 1, "max_file_bytes": 8 << 20},
                                        {"codec": "pcm_s16le", "container": "wav", "sample_rate_hz": 16000, "channels": 1, "max_file_bytes": AUDIO_ASR_MAX_BYTES},
                                    ],
                                },
                            },
                        },
                    })
                    return
                if self.path == "/v1/recognition/requests":
                    fields, files = _parse_multipart(self.headers.get("Content-Type", ""), raw_body)
                    if fields.get("media_type") != "audio" or len(files) != 1:
                        self._send_json(400, {"code": 40000, "msg": "invalid audio multipart", "data": None})
                        return
                    scheme_id = fields.get("scheme_id", "")
                    pipeline = "audio_asr_llm" if scheme_id else "audio_direct"
                    req_id = fields["request_id"]
                    task = {
                        "public_id": f"pub_{req_id[-8:]}",
                        "request_id": req_id,
                        "device_id": "DEV_AUD_01",
                        "pipeline": pipeline,
                        "primary_scheme_id": scheme_id or "cry_detect",
                        "media_type": "audio",
                        "status": "queued",
                        "status_revision": 1,
                        "results": [],
                        "error": None,
                    }
                    parent.tasks[req_id] = task
                    parent.upload_records.append({"fields": fields, "files": files})
                    self._send_json(202, {"code": 200, "msg": "ok", "data": task})
                    return
                self._send_json(404, {"code": 40400, "msg": "unknown path", "data": None})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://{host}:{port}"

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


class AudioCatalogAndPrepUnitTests(unittest.TestCase):
    def test_build_audio_catalog_merges_direct_and_asr_and_storage_fallback(self):
        cfg = {
            "effective_enabled": True,
            "policy": {"enabled": True, "allowed": True, "revision": 4, "monthly_limit": 100, "monthly_audio_seconds": 3600},
            "usage": {"used": 5, "audio_seconds": 90},
            "upload_limits": {"max_file_bytes": 2 << 20, "max_audio_seconds": 30},
            "schemes": [
                {"scheme_id": "cry", "name": "哭声检测", "pipeline": "audio_direct", "enabled": True},
                {"scheme_id": "meet", "name": "AI 会议纪要", "pipeline": "audio_asr_llm", "enabled": True},
            ],
            "pipelines": {
                "audio_direct": {"effective_enabled": True, "schemes": [{"scheme_id": "cry", "name": "哭声检测"}], "upload_limits": {"max_file_bytes": 2 << 20, "max_audio_seconds": 30}},
                "audio_asr_llm": {"effective_enabled": False, "schemes": [{"scheme_id": "meet", "name": "AI 会议纪要"}]},
            },
        }
        cat = build_audio_catalog(cfg, None, negotiate_error=ValueError("私有对象存储未启用"))
        self.assertTrue(cat["any_enabled"])
        self.assertEqual(cat["config_revision"], 4)
        self.assertIn("5/100", cat["quota_text"])
        self.assertIn("90/3600s", cat["quota_text"])
        self.assertEqual(len(cat["options"]), 2)
        self.assertTrue(cat["options"][0]["effective_enabled"])
        self.assertFalse(cat["options"][1]["effective_enabled"])
        self.assertIn("私有对象存储", cat["options"][1]["reason"])

    def test_prepare_audio_direct_and_asr_with_stdlib_resample(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # Valid 16k mono WAV passes directly to audio_direct
            ok_wav = tmp_dir / "ok.wav"
            ok_wav.write_bytes(_make_wav_bytes(2.0, 16000, 1))
            prep = prepare_audio_file_for_pipeline(ok_wav, "audio_direct", {"max_file_bytes": 5 << 20, "max_audio_seconds": 60})
            self.assertEqual(prep.audio_format, "wav")
            self.assertFalse(prep.transcoded)

            # 44.1kHz stereo WAV gets resampled to 16kHz mono WAV for audio_asr_llm
            stereo_wav = tmp_dir / "stereo.wav"
            stereo_wav.write_bytes(_make_wav_bytes(2.0, 44100, 2))
            prep_asr = prepare_audio_file_for_pipeline(
                stereo_wav, "audio_asr_llm",
                {"accepts_ogg_opus": True, "accepts_wav": True, "wav_max_file_bytes": AUDIO_ASR_MAX_BYTES},
            )
            self.assertTrue(prep_asr.transcoded)
            self.assertEqual(prep_asr.audio_format, "pcm_s16le")
            self.assertEqual(prep_asr.container, "wav")
            self.assertEqual((prep_asr.sample_rate, prep_asr.channels), (16000, 1))

            # Valid Ogg Opus passes directly to audio_asr_llm
            ogg_file = tmp_dir / "meet.ogg"
            ogg_file.write_bytes(b"OggS" + b"\x00" * 24 + b"OpusHead" + b"\x00" * 40)
            prep_ogg = prepare_audio_file_for_pipeline(
                ogg_file, "audio_asr_llm",
                {"accepts_ogg_opus": True, "accepts_wav": True, "ogg_max_file_bytes": 8 << 20},
            )
            self.assertEqual((prep_ogg.audio_format, prep_ogg.container), ("opus", "ogg"))
            self.assertFalse(prep_ogg.transcoded)

            # Missing transcoder for unsupported mp3 gives clear actionable error
            mp3_file = tmp_dir / "clip.mp3"
            mp3_file.write_bytes(b"ID3" + b"\x00" * 200)
            with patch("audio_recognition_runner.shutil.which", return_value=None), \
                    patch("audio_recognition_runner._transcode_to_wav_with_av", return_value=None):
                with self.assertRaises(ValueError) as ctx:
                    prepare_audio_file_for_pipeline(mp3_file, "audio_direct")
                self.assertIn("ffmpeg", str(ctx.exception))

            # Oversized local file rejected before reading into memory
            fake_stat = MagicMock(st_mode=stat.S_IFREG, st_size=MAX_LOCAL_AUDIO_FILE_BYTES + 1)
            with patch.object(Path, "stat", return_value=fake_stat):
                with self.assertRaises(ValueError) as ctx:
                    prepare_audio_file_for_pipeline(ok_wav, "audio_direct")
                self.assertIn("本地音频文件过大", str(ctx.exception))

    def test_mic_support_and_prepare_error_formatting(self):
        ok, reason = mic_capture_support(file_media=True, platform_name="win32")
        self.assertFalse(ok)
        self.assertIn("模拟文件模式", reason)
        ok_linux, reason_linux = mic_capture_support(file_media=False, platform_name="linux")
        self.assertFalse(ok_linux)
        self.assertIn("Linux", reason_linux)
        self.assertIn("RuntimeError", format_audio_prepare_error(RuntimeError("boom")))
        self.assertEqual(format_audio_prepare_error(ValueError("自定义错误")), "自定义错误")

    def test_cli_audio_command_keeps_download_and_adds_submit_with_windows_path(self):
        client = AudioRecognition("http://127.0.0.1:1", "tok", ".")
        fake_aud = MagicMock()
        client.audio_recognizer = fake_aud

        # Backward compatible: recognize audio <task_id> still calls download()
        with patch.object(client, "download", return_value=["out.wav"]) as dl, redirect_stdout(io.StringIO()):
            client.command("audio sim_task_001")
        dl.assert_called_once_with("sim_task_001")
        fake_aud.submit_file_async.assert_not_called()

        # New: recognize audio state
        client.command("audio state")
        fake_aud.refresh_config.assert_called_once()

        # New: recognize audio submit preserves Windows backslashes
        client.command(r'audio submit --scheme meeting_01 --file "C:\Users\alice\meeting 01.wav"')
        fake_aud.submit_file_async.assert_called_once_with(
            file_path=r"C:\Users\alice\meeting 01.wav",
            option_id="meeting_01",
        )


class AudioRecognitionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fake_server = _FakeAudioRecognitionServer()
        self.base_url = self.fake_server.start()
        self.addCleanup(self.fake_server.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_end_to_end_audio_direct_and_asr_llm_file_upload_and_poll(self):
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_AUD_01")
        runner = AudioRecognizer(client, file_media=True, poll_interval=0.02, wait_timeout=5.0)
        self.addCleanup(runner.shutdown)
        client.audio_recognizer = runner

        wav_path = Path(self.tmp.name) / "cry.wav"
        wav_path.write_bytes(_make_wav_bytes(2.0, 16000, 1))

        # 1. audio_direct
        with redirect_stdout(io.StringIO()):
            task1 = runner.submit_file_sync(file_path=str(wav_path), option_id="audio_direct")
        self.assertEqual(task1["status"], "succeeded")
        rec1 = self.fake_server.upload_records[0]
        self.assertNotIn("scheme_id", rec1["fields"])
        self.assertEqual(rec1["fields"]["media_type"], "audio")
        self.assertEqual(rec1["fields"]["audio_format"], "wav")
        snap1 = runner.snapshot()
        self.assertTrue(snap1["alarm_active"])
        self.assertIn("哭声", snap1["summary"])
        self.assertEqual(snap1["speech_status"], "ready")
        self.assertIn("recognize audio", snap1["speech_hint"])

        # 2. audio_asr_llm (auto-transcoded from 44.1kHz stereo WAV)
        meeting_wav = Path(self.tmp.name) / "meeting_44k.wav"
        meeting_wav.write_bytes(_make_wav_bytes(2.0, 44100, 2))
        with redirect_stdout(io.StringIO()):
            task2 = runner.submit_file_sync(file_path=str(meeting_wav), option_id="audio_asr_llm:meeting_01")
        self.assertEqual(task2["status"], "succeeded")
        rec2 = self.fake_server.upload_records[1]
        self.assertEqual(rec2["fields"]["scheme_id"], "meeting_01")
        self.assertEqual(rec2["fields"]["audio_format"], "pcm_s16le")
        self.assertEqual(rec2["fields"]["container"], "wav")
        self.assertEqual(rec2["fields"]["sample_rate"], "16000")
        self.assertEqual(rec2["fields"]["channels"], "1")
        snap2 = runner.snapshot()
        self.assertEqual(snap2["asr_status"], "succeeded")
        self.assertEqual(snap2["segment_count"], 4)
        self.assertEqual(snap2["summary_status"], "succeeded")
        self.assertIn("发布计划", snap2["summary"])
        self.assertIn("已转码", snap2["audio_info"])

    def test_mqtt_wakeup_and_mic_recording_releases_lease_before_upload(self):
        self.fake_server.terminal_mode = "stay_processing"
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_AUD_01")
        events: list[str] = []
        orig_upload = client.upload_prepared_audio

        def tracked_upload(*args, **kwargs):
            events.append("upload")
            return orig_upload(*args, **kwargs)

        client.upload_prepared_audio = tracked_upload

        def acquire():
            events.append("acquire")
            return ("lease-mic", threading.Event())

        def release(_lease):
            events.append("release")

        # 16000 bytes/chunk -> >= 1s PCM in 3 reads
        mic_source = _FakeMicSource(b"\x10\x20" * 8000, delay=0.005)
        runner = AudioRecognizer(
            client,
            file_media=False,
            acquire_lease=acquire,
            release_lease=release,
            open_mic_source=lambda: mic_source,
            poll_interval=2.0,
            wait_timeout=10.0,
        )
        self.addCleanup(runner.shutdown)
        client.audio_recognizer = runner

        def stop_and_push_mqtt():
            deadline = time.monotonic() + 3.0
            while not mic_source.started and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.06)
            runner.stop_mic_and_submit()
            while not self.fake_server.tasks and time.monotonic() < deadline:
                time.sleep(0.01)
            req_id = next(iter(self.fake_server.tasks))
            client.on_notification({
                "type": "recognition_result",
                "channel": "recognition",
                "payload": {
                    "code": 200,
                    "data": {
                        "device_id": "DEV_AUD_01",
                        "request_id": req_id,
                        "public_id": "pub_aud_mqtt",
                        "pipeline": "audio_direct",
                        "status": "succeeded",
                        "status_revision": 4,
                        "results": [{
                            "item_id": "item_1",
                            "scheme_id": "cry_detect",
                            "name": "婴儿哭声检测",
                            "result": {"summary": "MQTT 音频结果秒达", "alarm": False, "labels": ["正常"]},
                            "speech": {"status": "skipped"},
                        }],
                    },
                },
            })

        driver = threading.Thread(target=stop_and_push_mqtt, daemon=True)
        driver.start()
        with redirect_stdout(io.StringIO()):
            self.assertTrue(runner.start_mic_recording(option_id="audio_direct"))
            deadline = time.monotonic() + 5.0
            while (runner.snapshot()["status"] != "idle" or not runner.snapshot()["summary"]) and time.monotonic() < deadline:
                time.sleep(0.02)
        driver.join(timeout=2.0)

        self.assertEqual(events, ["acquire", "release", "upload"])
        self.assertTrue(mic_source.closed)
        self.assertEqual(runner.snapshot()["summary"], "MQTT 音频结果秒达")

    def test_shutdown_during_wait_exits_quietly(self):
        self.fake_server.terminal_mode = "stay_processing"
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_AUD_01")
        runner = AudioRecognizer(client, file_media=True, poll_interval=0.5, wait_timeout=10.0)
        self.addCleanup(runner.shutdown)
        wav_path = Path(self.tmp.name) / "wait.wav"
        wav_path.write_bytes(_make_wav_bytes(1.5))

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(runner.submit_file_async(file_path=str(wav_path), option_id="audio_direct"))
            deadline = time.monotonic() + 3.0
            while runner.snapshot()["status"] != "waiting" and time.monotonic() < deadline:
                time.sleep(0.01)
            runner.shutdown()

        self.assertNotIn("等待结果超时", output.getvalue())
        self.assertEqual(runner.snapshot()["status"], "idle")

    def test_format_audio_result_text_covers_both_pipelines(self):
        parsed = extract_audio_result({
            "request_id": "sim_aud_1",
            "public_id": "pub_1",
            "pipeline": "audio_asr_llm",
            "status": "succeeded",
            "results": [{
                "scheme_id": "meeting_01",
                "name": "AI 会议纪要",
                "result": {"summary": "讨论了二期架构"},
                "asr": {"status": "succeeded", "segment_count": 8},
                "summary_stage": {"status": "succeeded"},
                "speech": {"status": "skipped"},
            }],
        })
        text = format_audio_result_text(parsed)
        self.assertIn("sim_aud_1", text)
        self.assertIn("讨论了二期架构", text)
        self.assertIn("8 句", text)

    def test_wav_and_raw_pcm_resampling_uses_anti_aliasing_resampler_without_ratecv(self):
        import inspect
        import numpy as np
        import audio_recognition_runner
        from audio_recognition_runner import _resample_wav_stdlib

        self.assertNotIn("ratecv", inspect.getsource(audio_recognition_runner))

        # 48kHz 10kHz out-of-band sine -> 16kHz must strongly attenuate aliasing (>50 dB) for mono & stereo.
        t48 = np.arange(48000 * 2, dtype=np.float64) / 48000.0
        tone_10k = (np.sin(2 * np.pi * 10000.0 * t48) * 16000).astype(np.int16)

        for target_ch in (1, 2):
            with self.subTest(target_channels=target_ch):
                src_pcm = (
                    tone_10k.tobytes()
                    if target_ch == 1
                    else np.column_stack([tone_10k, tone_10k]).reshape(-1).tobytes()
                )
                buf = io.BytesIO()
                with wave.open(buf, "wb") as w:
                    w.setnchannels(target_ch)
                    w.setsampwidth(2)
                    w.setframerate(48000)
                    w.writeframes(src_pcm)
                out_wav = _resample_wav_stdlib(buf.getvalue(), target_rate=16000, target_channels=target_ch)
                self.assertIsNotNone(out_wav)
                with wave.open(io.BytesIO(out_wav), "rb") as w:
                    self.assertEqual(w.getframerate(), 16000)
                    self.assertEqual(w.getnchannels(), target_ch)
                    self.assertEqual(w.getnframes(), 32000)
                    pcm = w.readframes(w.getnframes())
                samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)[1600 * target_ch:-1600 * target_ch]
                rms_db = 20.0 * np.log10(max(float(np.sqrt(np.mean(samples ** 2))), 1e-12) / (16000 / np.sqrt(2)))
                self.assertLess(rms_db, -50.0)

        # Bare .pcm 48kHz stereo & 8kHz mono for audio_asr_llm transcode cleanly to 16kHz mono WAV.
        pcm_48k_stereo = Path(self.tmp.name) / "raw48k_stereo.pcm"
        pcm_48k_stereo.write_bytes(np.column_stack([tone_10k, tone_10k]).reshape(-1).tobytes())
        prepared_stereo = prepare_audio_file_for_pipeline(
            pcm_48k_stereo, "audio_asr_llm", pcm_sample_rate=48000, pcm_channels=2,
        )
        self.assertTrue(prepared_stereo.transcoded)
        self.assertEqual(prepared_stereo.sample_rate, 16000)
        self.assertEqual(prepared_stereo.channels, 1)
        self.assertAlmostEqual(prepared_stereo.duration_sec, 2.0, places=2)
        with wave.open(io.BytesIO(prepared_stereo.data), "rb") as w:
            out_pcm = w.readframes(w.getnframes())
        samples = np.frombuffer(out_pcm, dtype=np.int16).astype(np.float64)[1600:-1600]
        rms_db = 20.0 * np.log10(max(float(np.sqrt(np.mean(samples ** 2))), 1e-12) / (16000 / np.sqrt(2)))
        self.assertLess(rms_db, -50.0)

        t8 = np.arange(8000 * 2, dtype=np.float64) / 8000.0
        tone_440 = (np.sin(2 * np.pi * 440.0 * t8) * 12000).astype(np.int16)
        pcm_8k_mono = Path(self.tmp.name) / "raw8k_mono.pcm"
        pcm_8k_mono.write_bytes(tone_440.tobytes())
        prepared_mono = prepare_audio_file_for_pipeline(
            pcm_8k_mono, "audio_asr_llm", pcm_sample_rate=8000, pcm_channels=1,
        )
        self.assertTrue(prepared_mono.transcoded)
        self.assertEqual(prepared_mono.sample_rate, 16000)
        self.assertAlmostEqual(prepared_mono.duration_sec, 2.0, places=2)


if __name__ == "__main__":
    unittest.main()
