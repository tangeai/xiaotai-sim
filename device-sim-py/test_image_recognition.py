"""Unit and local-server integration tests for AI image recognition."""

from __future__ import annotations

from contextlib import redirect_stdout
import email
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock

import numpy as np
from PIL import Image

from audio_recognition import AudioRecognition
from image_recognition import (
    DEFAULT_IMAGE_FILE_BYTES,
    ImageRecognizer,
    MAX_LOCAL_IMAGE_FILE_BYTES,
    PreparedImage,
    capture_video_frame_jpeg,
    encode_compliant_jpeg,
    extract_image_result,
    format_capture_error,
    format_image_result_text,
    prepare_image_file,
)


def _make_noise_image(width: int, height: int, seed: int = 42) -> Image.Image:
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 256, size=(height, width, 3), dtype=np.uint8)
    return Image.fromarray(arr, mode="RGB")


def _make_solid_png_bytes(width: int, height: int, color=(40, 120, 200, 180)) -> bytes:
    img = Image.new("RGBA", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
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


class _FakeCv2Capture:
    def __init__(self, frame: np.ndarray, opened: bool = True):
        self._frame = frame
        self._opened = opened
        self.released = False

    def isOpened(self):
        return self._opened

    def read(self):
        if not self._opened:
            return False, None
        return True, self._frame.copy()

    def release(self):
        self.released = True


class _FakeCv2Module:
    def __init__(self, frame: np.ndarray, opened: bool = True):
        self.last_capture = None
        self._frame = frame
        self._opened = opened

    def VideoCapture(self, _index, _backend=None):
        self.last_capture = _FakeCv2Capture(self._frame, opened=self._opened)
        return self.last_capture


class _FakeRecognitionServer:
    """In-process HTTP server speaking /v1/recognition/* for integration tests."""

    def __init__(self):
        self.token = "test-device-jwt-token"
        self.negotiate_requests: list[dict] = []
        self.upload_records: list[dict] = []
        self.poll_counts: dict[str, int] = {}
        self.storage_enabled = True
        self.effective_enabled = True
        self.max_file_bytes = 200_000
        self.config_revision = 8
        self.schemes = [
            {"scheme_id": "image-general", "scheme_version": 1, "name": "通用看图（默认）"},
            {"scheme_id": "image-wiki", "scheme_version": 1, "name": "识物百科"},
        ]
        self.accepted_containers = ["jpeg"]
        self.terminal_mode = "succeeded"  # "succeeded" | "partial_failed" | "stay_processing"
        self.tasks: dict[str, dict] = {}
        self._server = None
        self._thread = None

    def start(self) -> str:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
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
                                "enabled": parent.effective_enabled,
                                "allowed": True,
                                "monthly_limit": 100,
                                "monthly_image_limit": 300,
                                "revision": parent.config_revision,
                                "schemes": [{"scheme_id": s["scheme_id"], "scheme_version": 1} for s in parent.schemes],
                            },
                            "schemes": [
                                {**s, "pipeline": "image_batch_llm", "enabled": True}
                                for s in parent.schemes
                            ],
                            "usage": {"used": 1, "image_count": 2},
                            "effective_enabled": False,
                            "upload_limits": {"max_file_bytes": 5 << 20, "max_audio_seconds": 60},
                            "pipelines": {
                                "image_batch_llm": {
                                    "effective_enabled": parent.effective_enabled and parent.storage_enabled,
                                    "schemes": parent.schemes,
                                    "accepted_images": [
                                        {
                                            "container": c,
                                            "max_file_bytes": parent.max_file_bytes,
                                            "max_batch_files": 9,
                                            "max_batch_bytes": 24 << 20,
                                        }
                                        for c in parent.accepted_containers
                                    ],
                                }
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
                    if parent.terminal_mode == "stay_processing" or polls == 1:
                        snapshot = dict(task, status="processing", status_revision=2)
                    elif parent.terminal_mode == "partial_failed":
                        snapshot = dict(
                            task,
                            status="partial_failed",
                            status_revision=3,
                            results=[{
                                "item_id": "item_1",
                                "order": 1,
                                "scheme_id": task["primary_scheme_id"],
                                "name": "通用看图（默认）",
                                "pipeline": "image_batch_llm",
                                "overall_status": "partial_failed",
                                "status": "succeeded",
                                "result": {
                                    "summary": "",
                                    "speech_text": "",
                                    "alarm": {
                                        "level": "info",
                                        "type": "unverified",
                                        "reason": "模型输出未通过格式校验，安全警告未判定，请查看保留原文",
                                        "confidence": 0.0,
                                    },
                                    "labels": [],
                                },
                                "vision_stage": {
                                    "status": "fallback",
                                    "fallback_text": "画面中可以看到一张书桌和一台显示器。",
                                },
                                "speech": {"status": "skipped"},
                            }],
                        )
                    else:
                        snapshot = dict(
                            task,
                            status="succeeded",
                            status_revision=3,
                            results=[{
                                "item_id": "item_1",
                                "order": 1,
                                "scheme_id": task["primary_scheme_id"],
                                "name": "通用看图（默认）",
                                "pipeline": "image_batch_llm",
                                "overall_status": "succeeded",
                                "status": "succeeded",
                                "result": {
                                    "summary": "画面显示测试视频场景，灶台附近疑似有水渍",
                                    "speech_text": "画面里有测试视频内容，请注意查看台面情况。",
                                    "alarm": {
                                        "level": "warning",
                                        "type": "water",
                                        "reason": "台面有反光疑似积水",
                                        "confidence": 0.72,
                                    },
                                    "labels": ["测试画面", "台面"],
                                    "details": {"scene": "demo"},
                                },
                                "vision_stage": {
                                    "status": "succeeded",
                                    "repaired": False,
                                    "alarm_downgraded": True,
                                },
                                "speech": {"status": "skipped"},
                            }],
                        )
                    self._send_json(200, {"code": 200, "msg": "ok", "data": snapshot})
                    return
                self._send_json(404, {"code": 40400, "msg": "unknown path", "data": None})

            def do_POST(self):
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length)
                if self.path == "/v1/recognition/device/negotiate":
                    body = json.loads(raw_body.decode("utf-8"))
                    parent.negotiate_requests.append(body)
                    if not parent.storage_enabled:
                        self._send_json(503, {"code": 50300, "msg": "storage disabled", "data": None})
                        return
                    self._send_json(200, {
                        "code": 200,
                        "msg": "ok",
                        "data": {
                            "config_revision": parent.config_revision,
                            "pipelines": {
                                "image_batch_llm": {
                                    "effective_enabled": parent.effective_enabled,
                                    "schemes": parent.schemes if parent.effective_enabled else [],
                                    "accepted_images": [
                                        {
                                            "container": c,
                                            "max_file_bytes": parent.max_file_bytes,
                                            "max_batch_files": 9,
                                            "max_batch_bytes": 24 << 20,
                                        }
                                        for c in parent.accepted_containers
                                    ],
                                }
                            },
                        },
                    })
                    return
                if self.path == "/v1/recognition/requests":
                    fields, files = _parse_multipart(self.headers.get("Content-Type", ""), raw_body)
                    if fields.get("media_type") != "image" or not files:
                        self._send_json(400, {"code": 40000, "msg": "invalid media_type or files", "data": None})
                        return
                    for field_name, _fname, _mime, content in files:
                        if field_name != "files":
                            self._send_json(400, {"code": 40000, "msg": "unexpected file field", "data": None})
                            return
                        if len(content) > parent.max_file_bytes:
                            self._send_json(413, {"code": 40000, "msg": "too large", "data": None})
                            return
                        if content[:3] != b"\xff\xd8\xff":
                            self._send_json(415, {"code": 41500, "msg": "not jpeg", "data": None})
                            return
                    req_id = fields["request_id"]
                    scheme_id = fields.get("scheme_id") or parent.schemes[0]["scheme_id"]
                    task = {
                        "public_id": f"pub_{req_id[-8:]}",
                        "request_id": req_id,
                        "device_id": "DEV_TEST_01",
                        "pipeline": "image_batch_llm",
                        "primary_scheme_id": scheme_id,
                        "media_type": "image",
                        "media_count": len(files),
                        "question": fields.get("question", ""),
                        "trigger": fields.get("trigger", "manual"),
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


class ImageEncodingUnitTests(unittest.TestCase):
    def test_encode_rgba_png_to_compliant_jpeg(self):
        raw_png = _make_solid_png_bytes(320, 240)
        prepared = encode_compliant_jpeg(raw_png, max_bytes=DEFAULT_IMAGE_FILE_BYTES)
        self.assertEqual(prepared.width, 320)
        self.assertEqual(prepared.height, 240)
        self.assertEqual(prepared.mime_type, "image/jpeg")
        self.assertTrue(prepared.data.startswith(b"\xff\xd8\xff"))
        self.assertTrue(prepared.data.endswith(b"\xff\xd9"))
        with Image.open(io.BytesIO(prepared.data)) as decoded:
            self.assertEqual(decoded.format, "JPEG")
            self.assertEqual(decoded.size, (320, 240))
            self.assertEqual(len(decoded.getexif()), 0)

    def test_rejects_too_small_and_corrupt_images(self):
        tiny = Image.new("RGB", (12, 12), (255, 0, 0))
        with self.assertRaises(ValueError):
            encode_compliant_jpeg(tiny)
        with self.assertRaises(ValueError):
            encode_compliant_jpeg(b"not-a-real-image")

    def test_scales_down_long_side_and_compresses_to_tight_budget(self):
        big = _make_noise_image(1200, 900)
        prepared = encode_compliant_jpeg(big, max_bytes=18_000, max_long_side=800)
        self.assertLessEqual(max(prepared.width, prepared.height), 800)
        self.assertLessEqual(prepared.size_bytes, 18_000)
        self.assertTrue(prepared.data.startswith(b"\xff\xd8\xff"))
        self.assertTrue(prepared.data.endswith(b"\xff\xd9"))

    def test_prepare_image_file_errors_and_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            with self.assertRaises(ValueError):
                prepare_image_file(tmp_dir / "missing.jpg")
            with self.assertRaises(ValueError):
                prepare_image_file(tmp_dir)
            sample = tmp_dir / "sample photo.png"
            sample.write_bytes(_make_solid_png_bytes(160, 120))
            prepared = prepare_image_file(sample)
            self.assertEqual((prepared.width, prepared.height), (160, 120))
            self.assertTrue(prepared.filename.endswith(".jpg"))

    def test_exif_orientation_transposed_and_stripped(self):
        img = Image.new("RGB", (100, 40), (10, 150, 220))
        exif = img.getexif()
        exif[274] = 6  # Rotate 90 degrees CW -> 40x100
        buf = io.BytesIO()
        img.save(buf, format="JPEG", exif=exif)
        prepared = encode_compliant_jpeg(buf.getvalue())
        self.assertEqual((prepared.width, prepared.height), (40, 100))
        with Image.open(io.BytesIO(prepared.data)) as decoded:
            self.assertEqual(len(decoded.getexif()), 0)

    def test_decompression_bomb_and_oversized_local_file_report_image_error(self):
        with unittest.mock.patch("PIL.Image.open", side_effect=Image.DecompressionBombError("too big")):
            with self.assertRaises(ValueError) as ctx:
                encode_compliant_jpeg(b"\xff\xd8\xff\xd9")
            self.assertIn("解码安全限制", str(ctx.exception))

        with tempfile.TemporaryDirectory() as tmp:
            import stat
            sample = Path(tmp) / "huge.jpg"
            sample.write_bytes(b"\xff\xd8\xff\xd9")
            fake_stat = unittest.mock.MagicMock(st_mode=stat.S_IFREG, st_size=MAX_LOCAL_IMAGE_FILE_BYTES + 1)
            with unittest.mock.patch.object(Path, "stat", return_value=fake_stat):
                with self.assertRaises(ValueError) as ctx:
                    prepare_image_file(sample)
                self.assertIn("本地图片文件过大", str(ctx.exception))

    def test_capture_non_value_error_not_misclassified_as_audio_or_server_error(self):
        self.assertEqual(format_capture_error(ValueError("明确提示")), "明确提示")
        self.assertIn("采集或解码图片失败", format_capture_error(OSError("camera busy")))
        self.assertNotIn("语音", format_capture_error(OSError("camera busy")))
        self.assertIn("RuntimeError", format_capture_error(RuntimeError("cv2 failed")))
        self.assertNotIn("响应格式", format_capture_error(RuntimeError("cv2 failed")))


class VideoFrameCaptureUnitTests(unittest.TestCase):
    def test_capture_from_repo_h264_asset(self):
        h264 = Path(__file__).resolve().parent.parent / "assets" / "video.h264"
        self.assertTrue(h264.exists(), "expected bundled assets/video.h264")
        prepared = capture_video_frame_jpeg(str(h264), "h264", max_bytes=500_000, frame_index=2)
        self.assertEqual((prepared.width, prepared.height), (1280, 720))
        self.assertLessEqual(prepared.size_bytes, 500_000)
        self.assertTrue(prepared.data.startswith(b"\xff\xd8\xff"))

    def test_capture_from_mjpeg_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            mjpeg_path = Path(tmp) / "clip.mjpeg"
            frame1 = encode_compliant_jpeg(Image.new("RGB", (64, 48), (10, 200, 30))).data
            frame2 = encode_compliant_jpeg(Image.new("RGB", (64, 48), (200, 30, 10))).data
            mjpeg_path.write_bytes(frame1 + frame2)
            prepared = capture_video_frame_jpeg(str(mjpeg_path), "mjpeg", frame_index=1)
            self.assertEqual((prepared.width, prepared.height), (64, 48))
            with Image.open(io.BytesIO(prepared.data)) as decoded:
                r, g, b = decoded.getpixel((32, 24))
                self.assertGreater(r, 150)
                self.assertLess(b, 60)

    def test_capture_from_fake_opencv_camera_converts_bgr_to_rgb(self):
        # Pure red in BGR is (0, 0, 255)
        bgr_frame = np.zeros((120, 160, 3), dtype=np.uint8)
        bgr_frame[:, :] = (0, 0, 255)
        fake_cv2 = _FakeCv2Module(bgr_frame)
        prepared = capture_video_frame_jpeg("camera://0", "h264", cv2_module=fake_cv2)
        self.assertTrue(fake_cv2.last_capture.released)
        self.assertEqual((prepared.width, prepared.height), (160, 120))
        with Image.open(io.BytesIO(prepared.data)) as decoded:
            r, g, b = decoded.getpixel((80, 60))
            self.assertGreater(r, 200)
            self.assertLess(b, 50)

    def test_audio_only_raises_clear_error(self):
        with self.assertRaises(ValueError) as ctx:
            capture_video_frame_jpeg("", "h264")
        self.assertIn("视频源", str(ctx.exception))


class ImageRecognitionProtocolUnitTests(unittest.TestCase):
    def test_require_image_available_diagnostic_messages(self):
        with self.assertRaises(ValueError) as ctx:
            AudioRecognition.require_image_available({"policy": {"enabled": False, "allowed": True}})
        self.assertIn("开关未开启", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            AudioRecognition.require_image_available({"policy": {"enabled": True, "allowed": False}})
        self.assertIn("禁止", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            AudioRecognition.require_image_available({"policy": {"enabled": True, "allowed": True}, "schemes": []})
        self.assertIn("AI 识图方案", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            AudioRecognition.require_image_available({
                "policy": {"enabled": True, "allowed": True, "monthly_limit": 100, "monthly_image_limit": 10},
                "schemes": [{"scheme_id": "image-general", "pipeline": "image_batch_llm", "enabled": True}],
                "usage": {"used": 5, "image_count": 10},
            })
        self.assertIn("张数额度已用完", str(ctx.exception))

    def test_command_parser_supports_flags_and_free_question(self):
        client = AudioRecognition("http://127.0.0.1:1", "tok", ".")
        fake_img = MagicMock()
        client.image_recognizer = fake_img
        client.command('image --scheme image-wiki --question "这是什么花？" --trigger voice --file "/tmp/a.jpg"')
        fake_img.submit_async.assert_called_once_with(
            scheme_id="image-wiki",
            question="这是什么花？",
            trigger="voice",
            image_path="/tmp/a.jpg",
        )

        fake_img.reset_mock()
        client.command("snap 桌上有什么东西")
        fake_img.submit_async.assert_called_once_with(
            scheme_id="",
            question="桌上有什么东西",
            trigger="manual",
            image_path="",
        )

        # Windows unquoted and quoted backslash paths must stay intact.
        fake_img.reset_mock()
        client.command(r"image --file C:\Users\alice\photo.jpg --question 桌上有啥")
        fake_img.submit_async.assert_called_once_with(
            scheme_id="",
            question="桌上有啥",
            trigger="manual",
            image_path=r"C:\Users\alice\photo.jpg",
        )

        fake_img.reset_mock()
        client.command(r'image --file "C:\Users\alice\my photos\desk 01.jpg" --scheme image-general')
        fake_img.submit_async.assert_called_once_with(
            scheme_id="image-general",
            question="",
            trigger="manual",
            image_path=r"C:\Users\alice\my photos\desk 01.jpg",
        )

    def test_format_image_result_text_includes_summary_speech_and_alarm(self):
        parsed = extract_image_result({
            "request_id": "sim_img_123",
            "public_id": "pub_123",
            "status": "succeeded",
            "results": [{
                "scheme_id": "image-general",
                "name": "通用看图（默认）",
                "result": {
                    "summary": "客厅光线明亮",
                    "speech_text": "客厅一切正常。",
                    "alarm": {"level": "warning", "type": "water", "reason": "地面反光", "confidence": 0.65},
                    "labels": ["客厅", "地板"],
                },
                "vision_stage": {"alarm_downgraded": True},
            }],
        })
        text = format_image_result_text(parsed)
        self.assertIn("sim_img_123", text)
        self.assertIn("客厅光线明亮", text)
        self.assertIn("客厅一切正常", text)
        self.assertIn("已由严重警告降级", text)
        self.assertIn("客厅、地板", text)


class ImageRecognitionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fake_server = _FakeRecognitionServer()
        self.base_url = self.fake_server.start()
        self.addCleanup(self.fake_server.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_end_to_end_negotiate_capture_upload_and_poll(self):
        h264 = Path(__file__).resolve().parent.parent / "assets" / "video.h264"
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_TEST_01")
        states: list[dict] = []
        recognizer = ImageRecognizer(
            client,
            video_source=str(h264),
            video_format="h264",
            preview_dir=Path(self.tmp.name) / "preview",
            on_state=states.append,
            poll_interval=0.02,
            wait_timeout=5.0,
        )
        self.addCleanup(recognizer.shutdown)
        client.image_recognizer = recognizer

        output = io.StringIO()
        with redirect_stdout(output):
            task = recognizer.submit_sync(scheme_id="image-general", question="帮我看看画面里有什么？")

        self.assertEqual(len(self.fake_server.negotiate_requests), 1)
        self.assertEqual(self.fake_server.negotiate_requests[0]["pipelines"], ["image_batch_llm"])
        self.assertEqual(len(self.fake_server.upload_records), 1)
        rec = self.fake_server.upload_records[0]
        self.assertEqual(rec["fields"]["media_type"], "image")
        self.assertEqual(rec["fields"]["scheme_id"], "image-general")
        self.assertEqual(rec["fields"]["question"], "帮我看看画面里有什么？")
        self.assertEqual(rec["fields"]["trigger"], "manual")
        self.assertEqual(rec["fields"]["config_revision"], "8")
        self.assertEqual(len(rec["files"]), 1)
        self.assertLessEqual(len(rec["files"][0][3]), self.fake_server.max_file_bytes)

        self.assertEqual(task["status"], "succeeded")
        snap = recognizer.snapshot()
        self.assertEqual(snap["status"], "idle")
        self.assertEqual(snap["task_status"], "succeeded")
        self.assertIn("水渍", snap["summary"])
        self.assertIn("台面", snap["speech_text"])
        self.assertEqual(snap["alarm"]["level"], "warning")
        self.assertEqual(snap["alarm"]["type"], "water")
        self.assertTrue(snap["alarm_downgraded"])
        self.assertTrue(Path(snap["preview_path"]).exists())
        status_sequence = [s["status"] for s in states]
        self.assertIn("capturing", status_sequence)
        self.assertIn("uploading", status_sequence)
        self.assertIn("waiting", status_sequence)
        self.assertEqual(status_sequence[-1], "idle")

    def test_mqtt_notification_wakes_waiter_immediately(self):
        self.fake_server.terminal_mode = "stay_processing"
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_TEST_01")
        frame = _make_noise_image(160, 120)
        recognizer = ImageRecognizer(
            client,
            capture_frame=lambda max_bytes: encode_compliant_jpeg(frame, max_bytes=max_bytes),
            poll_interval=2.0,
            wait_timeout=10.0,
        )
        self.addCleanup(recognizer.shutdown)
        client.image_recognizer = recognizer

        def push_mqtt():
            deadline = time.monotonic() + 3.0
            while not self.fake_server.tasks and time.monotonic() < deadline:
                time.sleep(0.01)
            req_id = next(iter(self.fake_server.tasks))
            client.on_notification({
                "type": "recognition_result",
                "channel": "recognition",
                "payload": {
                    "code": 200,
                    "data": {
                        "device_id": "DEV_TEST_01",
                        "request_id": req_id,
                        "public_id": "pub_mqtt_01",
                        "pipeline": "image_batch_llm",
                        "status": "succeeded",
                        "status_revision": 4,
                        "results": [{
                            "item_id": "item_1",
                            "scheme_id": "image-general",
                            "name": "通用看图（默认）",
                            "result": {
                                "summary": "MQTT 推送秒级返回",
                                "speech_text": "已经收到识图结果。",
                                "alarm": {"level": "none", "type": "", "reason": "", "confidence": 0.0},
                                "labels": ["实时"],
                            },
                            "speech": {"status": "skipped"},
                        }],
                    },
                },
            })

        pusher = threading.Thread(target=push_mqtt, daemon=True)
        pusher.start()
        started = time.monotonic()
        with redirect_stdout(io.StringIO()):
            task = recognizer.submit_sync()
        elapsed = time.monotonic() - started
        pusher.join(timeout=2.0)

        self.assertLess(elapsed, 2.0, "MQTT push should wake waiter before long poll timeout")
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(recognizer.snapshot()["summary"], "MQTT 推送秒级返回")

    def test_partial_failed_fallback_and_storage_disabled(self):
        self.fake_server.terminal_mode = "partial_failed"
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_TEST_01")
        recognizer = ImageRecognizer(
            client,
            capture_frame=lambda max_bytes: encode_compliant_jpeg(Image.new("RGB", (64, 64), (1, 2, 3)), max_bytes=max_bytes),
            poll_interval=0.02,
            wait_timeout=5.0,
        )
        self.addCleanup(recognizer.shutdown)
        with redirect_stdout(io.StringIO()):
            recognizer.submit_sync()
        snap = recognizer.snapshot()
        self.assertEqual(snap["task_status"], "partial_failed")
        self.assertEqual(snap["alarm"]["level"], "info")
        self.assertEqual(snap["alarm"]["type"], "unverified")
        self.assertIn("显示器", snap["fallback_text"])

        self.fake_server.storage_enabled = False
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError) as ctx:
                recognizer.submit_sync()
        self.assertIn("对象存储", str(ctx.exception))
        self.assertFalse(recognizer.snapshot()["service_enabled"])

    def test_camera_lease_released_before_upload(self):
        events: list[str] = []
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_TEST_01")
        orig_upload = client.upload_images

        def tracked_upload(*args, **kwargs):
            events.append("upload")
            return orig_upload(*args, **kwargs)

        client.upload_images = tracked_upload

        def acquire():
            events.append("acquire")
            return ("lease-cam", threading.Event())

        def release(_lease):
            events.append("release")

        recognizer = ImageRecognizer(
            client,
            video_source="camera://0",
            acquire_lease=acquire,
            release_lease=release,
            poll_interval=0.02,
            wait_timeout=5.0,
        )
        self.addCleanup(recognizer.shutdown)

        fake_img = encode_compliant_jpeg(Image.new("RGB", (64, 64), (9, 8, 7)))
        with unittest.mock.patch("image_recognition.capture_video_frame_jpeg", return_value=fake_img):
            with redirect_stdout(io.StringIO()):
                recognizer.submit_sync()

        self.assertEqual(events, ["acquire", "release", "upload"])

    def test_pipeline_capture_runtime_and_os_errors_surface_image_message(self):
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_TEST_01")
        for exc in (OSError("v4l2 io error"), RuntimeError("cv2 backend crash")):
            recognizer = ImageRecognizer(
                client,
                capture_frame=lambda _max_bytes, err=exc: (_ for _ in ()).throw(err),
                poll_interval=0.02,
                wait_timeout=2.0,
            )
            self.addCleanup(recognizer.shutdown)
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(ValueError) as ctx:
                    recognizer.submit_sync()
            msg = str(ctx.exception)
            self.assertIn("采集或解码图片失败", msg)
            self.assertNotIn("语音文件保存失败", msg)
            self.assertNotIn("响应格式不正确", msg)

    def test_rejects_scheme_without_jpeg_and_disabled_scheme_locally(self):
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_TEST_01")
        frame = Image.new("RGB", (64, 64), (10, 20, 30))

        # S-1: Server only accepts PNG/WebP -> fail clearly before capture/upload.
        self.fake_server.accepted_containers = ["png", "webp"]
        recognizer = ImageRecognizer(
            client,
            capture_frame=lambda max_bytes: encode_compliant_jpeg(frame, max_bytes=max_bytes),
            poll_interval=0.02,
            wait_timeout=2.0,
        )
        self.addCleanup(recognizer.shutdown)
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError) as ctx:
                recognizer.submit_sync()
        self.assertIn("JPEG", str(ctx.exception))
        self.assertEqual(len(self.fake_server.upload_records), 0)

        # S-2: Selected scheme no longer enabled -> fail clearly and reset to default.
        self.fake_server.accepted_containers = ["jpeg"]
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError) as ctx:
                recognizer.submit_sync(scheme_id="removed-scheme")
        self.assertIn("不可用", str(ctx.exception))
        self.assertEqual(recognizer.snapshot()["selected_scheme_id"], "image-general")
        self.assertEqual(len(self.fake_server.upload_records), 0)

    def test_preview_uses_managed_temp_dir_and_cleans_up_on_shutdown_and_replace_error(self):
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_TEST_01")
        frame = Image.new("RGB", (64, 64), (10, 20, 30))
        recognizer = ImageRecognizer(
            client,
            capture_frame=lambda max_bytes: encode_compliant_jpeg(frame, max_bytes=max_bytes),
            poll_interval=0.02,
            wait_timeout=5.0,
        )
        with redirect_stdout(io.StringIO()):
            recognizer.submit_sync()
        preview_path = Path(recognizer.snapshot()["preview_path"])
        preview_dir = preview_path.parent
        self.assertTrue(preview_path.exists())
        self.assertIn("xiaotai-img-preview-", preview_dir.name)
        self.assertNotIn(self.tmp.name, str(preview_path))

        # Failed os.replace must not leave any .tmp orphan file behind.
        with unittest.mock.patch("image_recognition.os.replace", side_effect=OSError("disk full")):
            saved_path, saved_seq = recognizer._save_preview(b"\xff\xd8\xff\xd9")
        self.assertEqual((saved_path, saved_seq), ("", 0))
        self.assertEqual(list(preview_dir.glob("*.tmp")), [])

        recognizer.shutdown()
        self.assertFalse(preview_path.exists())
        self.assertFalse(preview_dir.exists())

    def test_shutdown_during_wait_exits_quietly_and_busy_rejects_duplicate(self):
        self.fake_server.terminal_mode = "stay_processing"
        client = AudioRecognition(self.base_url, self.fake_server.token, self.tmp.name, device_id="DEV_TEST_01")
        frame = Image.new("RGB", (64, 64), (40, 50, 60))
        recognizer = ImageRecognizer(
            client,
            capture_frame=lambda max_bytes: encode_compliant_jpeg(frame, max_bytes=max_bytes),
            poll_interval=0.5,
            wait_timeout=10.0,
        )
        self.addCleanup(recognizer.shutdown)

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(recognizer.submit_async())
            deadline = time.monotonic() + 3.0
            while recognizer.snapshot()["status"] != "waiting" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(recognizer.snapshot()["status"], "waiting")
            # Duplicate submit while busy must be rejected.
            self.assertFalse(recognizer.submit_async())
            recognizer.shutdown()

        self.assertNotIn("等待结果超时", output.getvalue())
        self.assertEqual(recognizer.snapshot()["status"], "idle")

    def test_recognition_session_conflict_distinguishes_recorder_from_calls(self):
        from session_arbiter import SessionConflict
        from session_coordinator import SessionKind
        from device_rtc_runtime import DeviceRtcRuntime

        dummy = object.__new__(DeviceRtcRuntime)
        dummy._recognition_cancel = threading.Event()
        dummy.arbiter = MagicMock()
        dummy.arbiter.begin.side_effect = SessionConflict("busy")

        dummy.arbiter.current = SessionKind.RECOGNITION
        with self.assertRaises(ValueError) as ctx:
            dummy._acquire_image_recognition_lease()
        self.assertIn("AI 录音或语音播放", str(ctx.exception))

        dummy.arbiter.current = SessionKind.CALL
        with self.assertRaises(ValueError) as ctx:
            dummy._acquire_image_recognition_lease()
        self.assertIn("通话", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
