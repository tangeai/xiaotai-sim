"""Camera/video frame capture, JPEG compliance encoding, and AI image recognition controller."""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable

from camera_video_source import camera_index_from_uri, is_camera_source

MIN_IMAGE_DIMENSION = 16
MAX_IMAGE_DIMENSION = 8192
DEFAULT_MAX_LONG_SIDE = 4096
MAX_IMAGE_PIXELS = 36_000_000
DEFAULT_IMAGE_FILE_BYTES = 4 << 20
HARD_MAX_IMAGE_FILE_BYTES = 10 << 20
DEFAULT_IMAGE_BATCH_FILES = 9
HARD_MAX_IMAGE_BATCH_FILES = 16
DEFAULT_IMAGE_BATCH_BYTES = 24 << 20
MAX_LOCAL_IMAGE_FILE_BYTES = 64 << 20
MAX_QUESTION_CHARS = 500
VALID_TRIGGERS = ("manual", "voice", "scheduled", "motion")
TERMINAL_TASK_STATUSES = frozenset({"succeeded", "partial_failed", "failed", "cancelled", "discarded", "unknown"})
DEFAULT_POLL_INTERVAL_SEC = 1.5
DEFAULT_WAIT_TIMEOUT_SEC = 200.0

_QUALITY_STEPS = (88, 82, 75, 68, 60, 50, 40, 30)
_RESIZE_QUALITY_STEPS = (75, 60, 45, 30)


@dataclass(frozen=True)
class PreparedImage:
    """Validated, EXIF-stripped JPEG payload ready for /v1/recognition/requests."""

    data: bytes
    width: int
    height: int
    mime_type: str = "image/jpeg"
    filename: str = "snapshot.jpg"

    @property
    def size_bytes(self) -> int:
        return len(self.data)


def format_byte_size(num_bytes: int) -> str:
    if num_bytes >= (1 << 20):
        return f"{num_bytes / (1 << 20):.2f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _to_rgb_image(image):
    from PIL import Image, ImageOps

    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[3])
        return background
    if image.mode != "RGB":
        return image.convert("RGB")
    return image.copy()


def _save_jpeg_bytes(image, quality: int) -> bytes:
    buffer = io.BytesIO()
    # Intentionally omit EXIF/ICC metadata to satisfy server metadata-stripping rules.
    image.save(buffer, format="JPEG", quality=quality, optimize=True, subsampling="4:2:0")
    return buffer.getvalue()


def format_capture_error(error: BaseException) -> str:
    """Format capture/decode errors without misclassifying them as audio or HTTP errors."""
    if type(error) is ValueError:
        return str(error)
    return f"采集或解码图片失败（{type(error).__name__}）"


def _validate_jpeg_bytes(data: bytes) -> None:
    if len(data) < 4 or data[:3] != b"\xff\xd8\xff" or data[-2:] != b"\xff\xd9":
        raise ValueError("生成的 JPEG 数据不完整或格式无效")


def encode_compliant_jpeg(
    source,
    *,
    max_bytes: int = DEFAULT_IMAGE_FILE_BYTES,
    max_long_side: int = DEFAULT_MAX_LONG_SIDE,
    filename: str = "snapshot.jpg",
) -> PreparedImage:
    """Normalize a PIL Image or raw image bytes into a server-compliant baseline JPEG."""
    from PIL import Image, UnidentifiedImageError

    if not isinstance(max_bytes, int) or max_bytes <= 0:
        max_bytes = DEFAULT_IMAGE_FILE_BYTES
    effective_max_bytes = min(max_bytes, HARD_MAX_IMAGE_FILE_BYTES)
    effective_long_side = max(MIN_IMAGE_DIMENSION, min(int(max_long_side), MAX_IMAGE_DIMENSION))

    if isinstance(source, (bytes, bytearray, memoryview)):
        try:
            with Image.open(io.BytesIO(source)) as opened:
                opened.load()
                image = _to_rgb_image(opened)
        except Image.DecompressionBombError:
            raise ValueError("图片像素过大，超出解码安全限制") from None
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise ValueError(f"无法解码图片内容：{exc}") from None
    elif isinstance(source, Image.Image):
        try:
            image = _to_rgb_image(source)
        except Image.DecompressionBombError:
            raise ValueError("图片像素过大，超出解码安全限制") from None
    else:
        raise ValueError("不支持的图片输入对象")

    width, height = image.size
    if width < MIN_IMAGE_DIMENSION or height < MIN_IMAGE_DIMENSION:
        raise ValueError(
            f"图片尺寸过小（{width}×{height}），宽和高须不小于 {MIN_IMAGE_DIMENSION} 像素"
        )

    resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
    scale = 1.0
    if max(width, height) > effective_long_side:
        scale = min(scale, effective_long_side / max(width, height))
    if width * height > MAX_IMAGE_PIXELS:
        scale = min(scale, math.sqrt(MAX_IMAGE_PIXELS / (width * height)))
    if scale < 1.0:
        new_w = max(MIN_IMAGE_DIMENSION, int(round(width * scale)))
        new_h = max(MIN_IMAGE_DIMENSION, int(round(height * scale)))
        if new_w > MAX_IMAGE_DIMENSION or new_h > MAX_IMAGE_DIMENSION or new_w * new_h > MAX_IMAGE_PIXELS:
            raise ValueError(f"图片宽高比极端，缩放后仍超出尺寸限制（{width}×{height}）")
        image = image.resize((new_w, new_h), resampling)
        width, height = image.size

    for quality in _QUALITY_STEPS:
        payload = _save_jpeg_bytes(image, quality)
        if len(payload) <= effective_max_bytes:
            _validate_jpeg_bytes(payload)
            return PreparedImage(data=payload, width=width, height=height, filename=filename)

    current = image
    for _ in range(10):
        next_w = int(current.width * 0.75)
        next_h = int(current.height * 0.75)
        if next_w < MIN_IMAGE_DIMENSION or next_h < MIN_IMAGE_DIMENSION:
            break
        current = current.resize((next_w, next_h), resampling)
        for quality in _RESIZE_QUALITY_STEPS:
            payload = _save_jpeg_bytes(current, quality)
            if len(payload) <= effective_max_bytes:
                _validate_jpeg_bytes(payload)
                return PreparedImage(
                    data=payload,
                    width=current.width,
                    height=current.height,
                    filename=filename,
                )

    raise ValueError(f"图片压缩后仍超过单图大小上限（{format_byte_size(effective_max_bytes)}）")


def prepare_image_file(
    path: str | Path,
    *,
    max_bytes: int = DEFAULT_IMAGE_FILE_BYTES,
    max_long_side: int = DEFAULT_MAX_LONG_SIDE,
) -> PreparedImage:
    """Read a local image file and convert it to a compliant JPEG."""
    file_path = Path(path)
    if not file_path.exists():
        raise ValueError(f"图片文件不存在：{path}")
    if file_path.is_dir():
        raise ValueError(f"所选路径是文件夹，请选择图片文件：{path}")
    try:
        file_size = file_path.stat().st_size
    except OSError as exc:
        raise ValueError(f"无法读取图片文件：{exc}") from None
    if file_size > MAX_LOCAL_IMAGE_FILE_BYTES:
        raise ValueError(f"本地图片文件过大（上限 {format_byte_size(MAX_LOCAL_IMAGE_FILE_BYTES)}）")
    try:
        raw = file_path.read_bytes()
    except OSError as exc:
        raise ValueError(f"无法读取图片文件：{exc}") from None
    stem = file_path.stem or "snapshot"
    safe_name = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in stem)[:48] or "snapshot"
    return encode_compliant_jpeg(
        raw,
        max_bytes=max_bytes,
        max_long_side=max_long_side,
        filename=f"{safe_name}.jpg",
    )


def _grab_camera_image(camera_index: int, *, cv2_module=None):
    from PIL import Image

    if cv2_module is None and sys.platform == "darwin":
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ValueError("macOS 摄像头拍照需要 FFmpeg，请先运行 brew install ffmpeg")
        try:
            proc = subprocess.run(
                [
                    ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-f", "avfoundation", "-framerate", "30", "-i", f"{camera_index}:none",
                    "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise ValueError(f"摄像头 {camera_index} 采集超时，请检查系统相机权限") from None
        if proc.returncode != 0 or not proc.stdout:
            detail = proc.stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(f"摄像头 {camera_index} 采集失败：{detail or '请检查相机权限'}")
        return proc.stdout

    if cv2_module is None:
        try:
            import cv2 as cv2_module
        except ImportError:
            raise ValueError("当前环境未安装 opencv-python，无法采集摄像头画面") from None

    backend = getattr(cv2_module, "CAP_DSHOW", None) if sys.platform == "win32" else None
    capture = (
        cv2_module.VideoCapture(camera_index, backend)
        if backend is not None
        else cv2_module.VideoCapture(camera_index)
    )
    if not capture.isOpened():
        capture.release()
        capture = cv2_module.VideoCapture(camera_index)
    if not capture.isOpened():
        capture.release()
        raise ValueError(f"无法打开摄像头 {camera_index}；请检查设备编号和系统相机权限")

    try:
        frame = None
        for _ in range(5):
            ok, candidate = capture.read()
            if ok and candidate is not None:
                frame = candidate
            else:
                time.sleep(0.03)
        if frame is None:
            raise ValueError(f"未能从摄像头 {camera_index} 读取到视频帧")
        rgb = frame[:, :, ::-1].copy()
        return Image.fromarray(rgb, mode="RGB")
    finally:
        capture.release()


def _grab_video_file_image(video_path: str, video_format: str, frame_index: int = 0):
    path = Path(video_path)
    if not path.exists():
        raise ValueError(f"视频文件不存在：{video_path}")

    fmt = (video_format or "h264").lower()
    if fmt == "mjpeg":
        from media_file_reader import VideoFileReader

        reader = VideoFileReader(str(path), "mjpeg")
        target = max(0, int(frame_index))
        data = b""
        for _ in range(target + 1):
            data, _ = reader.next_frame()
        if not data:
            raise ValueError(f"MJPEG 视频文件中没有可用帧：{video_path}")
        return data

    if fmt in ("h264", "h265"):
        av_format = "hevc" if fmt == "h265" else "h264"
        try:
            import av  # type: ignore

            container = av.open(str(path), format=av_format)
            try:
                chosen = None
                target = max(0, int(frame_index))
                for idx, frame in enumerate(container.decode(video=0)):
                    chosen = frame
                    if idx >= target:
                        break
                if chosen is not None:
                    return chosen.to_image()
            finally:
                container.close()
        except ImportError:
            pass
        except Exception:
            # Fall back to ffmpeg CLI if PyAV fails on a stream quirk.
            pass

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ValueError("无法解码视频帧：请安装 PyAV（av）或将 ffmpeg 加入 PATH")

        def _extract_with_ffmpeg(skip_frames: int) -> bytes:
            cmd = [
                ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                "-f", av_format, "-i", str(path),
            ]
            if skip_frames > 0:
                cmd.extend(["-vf", f"select=gte(n\\,{skip_frames})"])
            cmd.extend(["-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"])
            try:
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=15,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise ValueError("视频帧解码超时") from None
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
            return b""

        payload = _extract_with_ffmpeg(max(0, int(frame_index)))
        if not payload and frame_index > 0:
            payload = _extract_with_ffmpeg(0)
        if not payload:
            raise ValueError(f"无法从视频文件解码画面：{video_path}")
        return payload

    raise ValueError(f"不支持的视频源格式：{video_format}")


def capture_video_frame_jpeg(
    video_source: str,
    video_format: str = "h264",
    *,
    max_bytes: int = DEFAULT_IMAGE_FILE_BYTES,
    max_long_side: int = DEFAULT_MAX_LONG_SIDE,
    frame_index: int = 0,
    cv2_module=None,
) -> PreparedImage:
    """Capture one frame from the configured camera or video file and encode a compliant JPEG."""
    if not video_source:
        raise ValueError("当前设备未配置摄像头或视频源，无法拍照识图；请改用选图识图或指定图片文件")
    if is_camera_source(video_source):
        raw = _grab_camera_image(camera_index_from_uri(video_source), cv2_module=cv2_module)
        return encode_compliant_jpeg(
            raw,
            max_bytes=max_bytes,
            max_long_side=max_long_side,
            filename="camera_snapshot.jpg",
        )
    raw = _grab_video_file_image(video_source, video_format, frame_index=frame_index)
    return encode_compliant_jpeg(
        raw,
        max_bytes=max_bytes,
        max_long_side=max_long_side,
        filename="video_snapshot.jpg",
    )


def extract_image_result(task: dict) -> dict:
    """Normalize a task snapshot from HTTP or MQTT into UI/CLI-friendly image result fields."""
    if not isinstance(task, dict):
        return {
            "request_id": "",
            "public_id": "",
            "status": "",
            "scheme_id": "",
            "scheme_name": "",
            "summary": "",
            "speech_text": "",
            "alarm": {"level": "", "type": "", "reason": "", "confidence": 0.0},
            "labels": [],
            "fallback_text": "",
            "alarm_downgraded": False,
            "repaired": False,
            "error_message": "",
            "details": None,
        }

    request_id = str(task.get("request_id") or "")
    public_id = str(task.get("public_id") or "")
    status = str(task.get("status") or "")
    results = task.get("results") if isinstance(task.get("results"), list) else []
    item = results[0] if results and isinstance(results[0], dict) else {}

    scheme_id = str(item.get("scheme_id") or task.get("primary_scheme_id") or "")
    scheme_name = str(item.get("name") or "")
    result = item.get("result") if isinstance(item.get("result"), dict) else {}
    vision_stage = item.get("vision_stage") if isinstance(item.get("vision_stage"), dict) else {}

    summary = str(result.get("summary") or "").strip()
    speech_text = str(result.get("speech_text") or "").strip()

    raw_alarm = result.get("alarm")
    alarm = {"level": "", "type": "", "reason": "", "confidence": 0.0}
    if isinstance(raw_alarm, dict):
        conf = raw_alarm.get("confidence", 0.0)
        try:
            conf_val = float(conf)
        except (TypeError, ValueError):
            conf_val = 0.0
        alarm = {
            "level": str(raw_alarm.get("level") or "").strip(),
            "type": str(raw_alarm.get("type") or "").strip(),
            "reason": str(raw_alarm.get("reason") or "").strip(),
            "confidence": conf_val,
        }

    raw_labels = result.get("labels")
    labels = [str(x).strip() for x in raw_labels if isinstance(x, str) and x.strip()] if isinstance(raw_labels, list) else []
    fallback_text = str(vision_stage.get("fallback_text") or "").strip()
    alarm_downgraded = bool(vision_stage.get("alarm_downgraded"))
    repaired = bool(vision_stage.get("repaired"))
    details = result.get("details")

    err_obj = item.get("error") or vision_stage.get("error") or task.get("error")
    error_message = ""
    if isinstance(err_obj, dict):
        msg = str(err_obj.get("message") or err_obj.get("msg") or "").strip()
        code = err_obj.get("code")
        if msg and code is not None:
            error_message = f"{msg}（code={code}）"
        elif msg:
            error_message = msg
        elif code is not None:
            error_message = f"识别失败（code={code}）"
    elif isinstance(err_obj, str) and err_obj.strip():
        error_message = err_obj.strip()

    return {
        "request_id": request_id,
        "public_id": public_id,
        "status": status,
        "scheme_id": scheme_id,
        "scheme_name": scheme_name,
        "summary": summary,
        "speech_text": speech_text,
        "alarm": alarm,
        "labels": labels,
        "fallback_text": fallback_text,
        "alarm_downgraded": alarm_downgraded,
        "repaired": repaired,
        "error_message": error_message,
        "details": details,
    }


def format_image_result_text(parsed: dict) -> str:
    """Format parsed image recognition result for terminal/device log output."""
    lines = []
    header = f"AI 识图结果 [{parsed.get('status') or 'unknown'}]"
    if parsed.get("request_id"):
        header += f" request_id={parsed['request_id']}"
    if parsed.get("public_id"):
        header += f" public_id={parsed['public_id']}"
    if parsed.get("scheme_name") or parsed.get("scheme_id"):
        header += f" 方案={parsed.get('scheme_name') or parsed.get('scheme_id')}"
    lines.append(header)
    if parsed.get("summary"):
        lines.append(f"  摘要：{parsed['summary']}")
    if parsed.get("speech_text"):
        lines.append(f"  播报：{parsed['speech_text']}")
    alarm = parsed.get("alarm") or {}
    level = alarm.get("level") or ""
    if level and level != "none":
        alarm_parts = [f"级别={level}"]
        if alarm.get("type"):
            alarm_parts.append(f"类型={alarm['type']}")
        if alarm.get("confidence"):
            alarm_parts.append(f"置信度={alarm['confidence']:.0%}")
        if parsed.get("alarm_downgraded"):
            alarm_parts.append("已由严重警告降级")
        if alarm.get("reason"):
            alarm_parts.append(f"原因={alarm['reason']}")
        lines.append("  告警：" + "，".join(alarm_parts))
    elif level == "none":
        lines.append("  告警：无异常（none）")
    if parsed.get("labels"):
        lines.append("  标签：" + "、".join(parsed["labels"]))
    if parsed.get("fallback_text"):
        lines.append(f"  降级原文：{parsed['fallback_text']}")
    if parsed.get("error_message"):
        lines.append(f"  错误：{parsed['error_message']}")
    return "\n".join(lines)


class ImageRecognizer:
    """Manages interactive AI image capture, upload, MQTT/polling wait, and UI state."""

    def __init__(
        self,
        recognition,
        *,
        video_source: str = "",
        video_format: str = "h264",
        acquire_lease: Callable | None = None,
        release_lease: Callable | None = None,
        capture_frame: Callable | None = None,
        preview_dir: str | Path | None = None,
        enable_preview: bool = True,
        on_state: Callable[[dict], None] | None = None,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SEC,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_SEC,
    ):
        self._recognition = recognition
        self._video_source = video_source or ""
        self._video_format = video_format or "h264"
        self._acquire_lease = acquire_lease
        self._release_lease = release_lease
        self._capture_frame = capture_frame
        self._enable_preview = bool(enable_preview)
        self._external_preview_dir = Path(preview_dir) if preview_dir else None
        self._temp_preview_dir: tempfile.TemporaryDirectory | None = None
        self._on_state = on_state or (lambda _state: None)
        self._poll_interval = max(0.01, float(poll_interval))
        self._wait_timeout = max(0.2, float(wait_timeout))

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._shutdown = False
        self._worker: threading.Thread | None = None
        self._config_thread: threading.Thread | None = None
        # Start past dark fade-in frames in bundled looping test video and step 15 frames per snap.
        self._frame_counter = 15
        self._preview_seq = 0

        self._status = "idle"
        self._service_enabled: bool | None = None
        self._service_reason = ""
        self._schemes: list[dict] = []
        self._selected_scheme_id = ""
        self._max_file_bytes = DEFAULT_IMAGE_FILE_BYTES
        self._max_batch_files = DEFAULT_IMAGE_BATCH_FILES
        self._request_id = ""
        self._public_id = ""
        self._task_status = ""
        self._summary = ""
        self._speech_text = ""
        self._alarm = {"level": "", "type": "", "reason": "", "confidence": 0.0}
        self._labels: list[str] = []
        self._fallback_text = ""
        self._alarm_downgraded = False
        self._image_info = ""
        self._preview_path = ""
        self._feedback = ""

        self._waiting_request_id = ""
        self._pushed_tasks: dict[str, dict] = {}

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict:
        return {
            "status": self._status,
            "service_enabled": self._service_enabled,
            "service_reason": self._service_reason,
            "schemes": [dict(s) for s in self._schemes],
            "selected_scheme_id": self._selected_scheme_id,
            "max_file_bytes": self._max_file_bytes,
            "max_batch_files": self._max_batch_files,
            "request_id": self._request_id,
            "public_id": self._public_id,
            "task_status": self._task_status,
            "summary": self._summary,
            "speech_text": self._speech_text,
            "alarm": dict(self._alarm),
            "labels": list(self._labels),
            "fallback_text": self._fallback_text,
            "alarm_downgraded": self._alarm_downgraded,
            "image_info": self._image_info,
            "preview_path": self._preview_path,
            "preview_seq": self._preview_seq,
            "feedback": self._feedback,
            "has_video": bool(self._video_source),
        }

    def _publish(self, snap: dict) -> None:
        try:
            self._on_state(snap)
        except Exception:
            pass

    @staticmethod
    def _pick_default_scheme(schemes: list[dict], current: str = "") -> str:
        ids = [s.get("scheme_id", "") for s in schemes if isinstance(s, dict) and s.get("scheme_id")]
        if current and current in ids:
            return current
        if "image-general" in ids:
            return "image-general"
        return ids[0] if ids else ""

    def _resolve_preview_dir(self) -> Path | None:
        if not self._enable_preview and self._external_preview_dir is None:
            return None
        if self._external_preview_dir is not None:
            return self._external_preview_dir
        with self._lock:
            if self._shutdown:
                return None
            if self._temp_preview_dir is None:
                self._temp_preview_dir = tempfile.TemporaryDirectory(prefix="xiaotai-img-preview-")
            return Path(self._temp_preview_dir.name)

    def _cleanup_preview(self) -> None:
        with self._lock:
            temp_dir, self._temp_preview_dir = self._temp_preview_dir, None
            preview_path, self._preview_path = self._preview_path, ""
        if temp_dir is not None:
            try:
                temp_dir.cleanup()
            except OSError:
                pass
        elif preview_path:
            try:
                Path(preview_path).unlink(missing_ok=True)
            except OSError:
                pass

    def _save_preview(self, jpeg_bytes: bytes) -> tuple[str, int]:
        target_dir = self._resolve_preview_dir()
        if target_dir is None:
            return "", 0
        temp_path = None
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            destination = target_dir / "last_snapshot.jpg"
            with tempfile.NamedTemporaryFile(dir=target_dir, delete=False, suffix=".tmp") as tmp:
                temp_path = Path(tmp.name)
                tmp.write(jpeg_bytes)
                tmp.flush()
            os.replace(temp_path, destination)
            temp_path = None
            with self._lock:
                self._preview_seq += 1
                return str(destination), self._preview_seq
        except OSError:
            return "", 0
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def refresh_config(self) -> None:
        """Negotiate image_batch_llm capabilities in background and publish state."""
        with self._lock:
            if self._shutdown:
                return
            if self._config_thread is not None and self._config_thread.is_alive():
                return
            thread = threading.Thread(target=self._run_refresh_config, daemon=True, name="image-rec-config")
            self._config_thread = thread
        thread.start()

    def _negotiate_and_resolve(self):
        negotiate_resp = None
        config_resp = None
        negotiate_err = None
        try:
            negotiate_resp = self._recognition.negotiate_image()
        except ValueError as exc:
            negotiate_err = exc
        if negotiate_resp is not None:
            enabled, revision, schemes, limits = self._recognition.image_pipeline(negotiate_resp)
            if enabled:
                return revision, schemes, limits
        try:
            config_resp = self._recognition.fetch_config()
        except ValueError as exc:
            if negotiate_err is not None:
                raise negotiate_err
            raise exc
        return self._recognition.require_image_available(config_resp, negotiate_resp, negotiate_error=negotiate_err)

    def _run_refresh_config(self) -> None:
        try:
            _revision, schemes, limits = self._negotiate_and_resolve()
            max_file_bytes = int(limits.get("max_file_bytes", DEFAULT_IMAGE_FILE_BYTES))
            max_batch_files = int(limits.get("max_batch_files", DEFAULT_IMAGE_BATCH_FILES))
            with self._lock:
                self._service_enabled = True
                self._service_reason = ""
                self._schemes = schemes
                self._selected_scheme_id = self._pick_default_scheme(schemes, self._selected_scheme_id)
                self._max_file_bytes = max_file_bytes
                self._max_batch_files = max_batch_files
                if self._status == "idle" and (not self._feedback or "未开启" in self._feedback or "不可用" in self._feedback):
                    self._feedback = ""
                snap = self._snapshot_locked()
            labels = "、".join(s.get("name") or s.get("scheme_id", "") for s in schemes)
            print(
                f"[recognition] AI 识图已就绪：{labels or 'image_batch_llm'}"
                f"（单图上限 {format_byte_size(max_file_bytes)}）",
                flush=True,
            )
            self._publish(snap)
        except Exception as exc:
            reason = self._recognition.format_error(exc)
            print(f"[recognition] AI 识图未就绪：{reason}", flush=True)
            with self._lock:
                self._service_enabled = False
                self._service_reason = reason
                if self._status == "idle":
                    self._feedback = reason
                snap = self._snapshot_locked()
            self._publish(snap)

    def on_task_update(self, task: dict) -> None:
        """Called from MQTT notification callback (must stay non-blocking)."""
        if not isinstance(task, dict):
            return
        req_id = task.get("request_id")
        if not isinstance(req_id, str) or not req_id:
            return
        pipeline = task.get("pipeline")
        with self._lock:
            is_tracked = (req_id == self._waiting_request_id or req_id == self._request_id)
            if not is_tracked and pipeline != "image_batch_llm":
                return
            self._pushed_tasks[req_id] = task
            if len(self._pushed_tasks) > 32:
                oldest = next(iter(self._pushed_tasks))
                self._pushed_tasks.pop(oldest, None)
            self._cond.notify_all()
            if req_id == self._request_id and self._status == "idle":
                parsed = extract_image_result(task)
                self._apply_parsed_result_locked(parsed)
                snap = self._snapshot_locked()
            else:
                snap = None
        if snap is not None:
            self._publish(snap)

    def _apply_parsed_result_locked(self, parsed: dict) -> None:
        self._request_id = parsed["request_id"] or self._request_id
        self._public_id = parsed["public_id"] or self._public_id
        self._task_status = parsed["status"] or self._task_status
        self._summary = parsed["summary"]
        self._speech_text = parsed["speech_text"]
        self._alarm = dict(parsed["alarm"])
        self._labels = list(parsed["labels"])
        self._fallback_text = parsed["fallback_text"]
        self._alarm_downgraded = parsed["alarm_downgraded"]

    def _begin_locked(self, scheme_id: str) -> dict:
        self._status = "capturing"
        if scheme_id:
            self._selected_scheme_id = scheme_id
        self._request_id = ""
        self._public_id = ""
        self._task_status = ""
        self._summary = ""
        self._speech_text = ""
        self._alarm = {"level": "", "type": "", "reason": "", "confidence": 0.0}
        self._labels = []
        self._fallback_text = ""
        self._alarm_downgraded = False
        self._feedback = "正在检查 AI 识图配置并采集画面…"
        return self._snapshot_locked()

    def _is_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown

    def _reset_on_shutdown(self) -> None:
        with self._lock:
            self._status = "idle"
            self._waiting_request_id = ""

    def submit_async(
        self,
        *,
        scheme_id: str = "",
        question: str = "",
        trigger: str = "manual",
        image_path: str = "",
    ) -> bool:
        """Start capturing, uploading, and waiting for one AI image recognition task."""
        with self._lock:
            if self._shutdown:
                return False
            if self._status != "idle":
                print("[recognition] 当前已有 AI 识图任务正在进行，请稍候", flush=True)
                return False
            snap = self._begin_locked(scheme_id)
            worker = threading.Thread(
                target=self._run_capture_and_submit,
                kwargs=dict(
                    scheme_id=scheme_id,
                    question=question,
                    trigger=trigger,
                    image_path=image_path,
                ),
                daemon=True,
                name="image-recognition",
            )
            self._worker = worker
        self._publish(snap)
        worker.start()
        return True

    def submit_sync(
        self,
        *,
        scheme_id: str = "",
        question: str = "",
        trigger: str = "manual",
        image_path: str = "",
    ) -> dict:
        """Blocking capture + upload + wait helper for CLI / integration tests."""
        with self._lock:
            if self._shutdown:
                raise ValueError("设备正在关闭，无法提交识图任务")
            if self._status != "idle":
                raise ValueError("当前已有 AI 识图任务正在进行，请稍候")
            snap = self._begin_locked(scheme_id)
        self._publish(snap)
        return self._execute_pipeline(
            scheme_id=scheme_id,
            question=question,
            trigger=trigger,
            image_path=image_path,
        )

    def _run_capture_and_submit(self, **kwargs) -> None:
        try:
            self._execute_pipeline(**kwargs)
        except Exception:
            # _execute_pipeline already records and publishes errors.
            pass

    def _capture_with_limits(self, max_bytes: int, image_path: str = "") -> PreparedImage:
        if image_path:
            return prepare_image_file(image_path, max_bytes=max_bytes)

        if self._capture_frame is not None:
            result = self._capture_frame(max_bytes)
            if isinstance(result, PreparedImage):
                return result
            return encode_compliant_jpeg(result, max_bytes=max_bytes)

        needs_lease = (
            is_camera_source(self._video_source)
            and self._acquire_lease is not None
            and self._release_lease is not None
        )
        lease = None
        if needs_lease:
            lease, _cancel = self._acquire_lease()
        try:
            with self._lock:
                frame_idx = self._frame_counter
                self._frame_counter = 15 + ((self._frame_counter + 15) % 120)
            return capture_video_frame_jpeg(
                self._video_source,
                self._video_format,
                max_bytes=max_bytes,
                frame_index=frame_idx,
            )
        finally:
            if lease is not None:
                try:
                    self._release_lease(lease)
                except Exception:
                    pass

    def _fail_to_idle(self, message: str, *, service_enabled=None, service_reason=None) -> None:
        with self._lock:
            self._status = "idle"
            self._waiting_request_id = ""
            if service_enabled is not None:
                self._service_enabled = service_enabled
            if service_reason is not None:
                self._service_reason = service_reason
            self._feedback = message
            snap = self._snapshot_locked()
        print(f"[recognition] {message}", flush=True)
        self._publish(snap)

    def _execute_pipeline(
        self,
        *,
        scheme_id: str = "",
        question: str = "",
        trigger: str = "manual",
        image_path: str = "",
    ) -> dict:
        question = (question or "").strip()
        if len(question) > MAX_QUESTION_CHARS:
            message = f"提问内容过长，最多支持 {MAX_QUESTION_CHARS} 个字符"
            self._fail_to_idle(message)
            raise ValueError(message)
        trigger = (trigger or "manual").strip() or "manual"
        if trigger not in VALID_TRIGGERS:
            message = f"不支持的触发方式：{trigger}（仅支持 manual/voice/scheduled/motion）"
            self._fail_to_idle(message)
            raise ValueError(message)

        # 1. Negotiate capabilities and limits.
        try:
            config_revision, schemes, limits = self._negotiate_and_resolve()
        except Exception as exc:
            message = self._recognition.format_error(exc)
            self._fail_to_idle(message, service_enabled=False, service_reason=message)
            raise ValueError(message) from None

        max_file_bytes = int(limits.get("max_file_bytes", DEFAULT_IMAGE_FILE_BYTES))
        max_batch_files = int(limits.get("max_batch_files", DEFAULT_IMAGE_BATCH_FILES))
        if limits.get("accepts_jpeg") is False:
            message = "当前 AI 识图方案不接受 JPEG 图片格式，请检查服务端方案配置"
            self._fail_to_idle(message, service_enabled=False, service_reason=message)
            raise ValueError(message)

        requested_scheme = scheme_id.strip()
        valid_scheme_ids = [s.get("scheme_id", "") for s in schemes if isinstance(s, dict) and s.get("scheme_id")]
        if requested_scheme and valid_scheme_ids and requested_scheme not in valid_scheme_ids:
            fallback_scheme = self._pick_default_scheme(schemes, "")
            with self._lock:
                self._schemes = schemes
                self._selected_scheme_id = fallback_scheme
            message = f"所选 AI 识图方案不可用（{requested_scheme}），请刷新方案列表后重选"
            self._fail_to_idle(message, service_enabled=True, service_reason="")
            raise ValueError(message)

        effective_scheme = requested_scheme or self._pick_default_scheme(schemes, self._selected_scheme_id)

        with self._lock:
            self._service_enabled = True
            self._service_reason = ""
            self._schemes = schemes
            if effective_scheme:
                self._selected_scheme_id = effective_scheme
            self._max_file_bytes = max_file_bytes
            self._max_batch_files = max_batch_files
            snap = self._snapshot_locked()
        self._publish(snap)

        # 2. Capture frame and compress to compliant JPEG.
        if self._is_shutdown():
            self._reset_on_shutdown()
            return {}
        try:
            prepared = self._capture_with_limits(max_file_bytes, image_path=image_path)
        except Exception as exc:
            message = format_capture_error(exc)
            self._fail_to_idle(message)
            raise ValueError(message) from None

        if self._is_shutdown():
            self._reset_on_shutdown()
            return {}

        preview_path, _seq = self._save_preview(prepared.data)
        image_info = f"{prepared.width}×{prepared.height} · {format_byte_size(prepared.size_bytes)}"

        with self._lock:
            self._status = "uploading"
            self._image_info = image_info
            if preview_path:
                self._preview_path = preview_path
            self._feedback = f"已采集画面（{image_info}），正在上传…"
            snap = self._snapshot_locked()
        self._publish(snap)

        # 3. Upload image batch.
        try:
            accepted = self._recognition.upload_images(
                config_revision,
                [prepared],
                scheme_id=effective_scheme,
                question=question,
                trigger=trigger,
                limits=limits,
            )
        except Exception as exc:
            message = self._recognition.format_error(exc)
            self._fail_to_idle(message)
            raise ValueError(message) from None

        request_id = str(accepted.get("request_id") or "")
        public_id = str(accepted.get("public_id") or "")
        task_status = str(accepted.get("status") or "queued")

        with self._lock:
            self._request_id = request_id
            self._public_id = public_id
            self._task_status = task_status
            self._waiting_request_id = request_id
            self._status = "waiting"
            self._feedback = f"已受理（任务号 {request_id}），等待 AI 识图结果…"
            snap = self._snapshot_locked()
        print(
            f"[recognition] AI 识图已受理：request_id={request_id}"
            + (f" public_id={public_id}" if public_id else "")
            + f" status={task_status}",
            flush=True,
        )
        self._publish(snap)

        # 4. Wait for terminal result (instant MQTT wakeup + HTTP polling fallback).
        final_task = accepted
        if task_status not in TERMINAL_TASK_STATUSES and request_id:
            final_task = self._wait_for_result(request_id, accepted)

        parsed = extract_image_result(final_task)
        final_status = parsed["status"] or task_status
        if self._is_shutdown() and final_status not in TERMINAL_TASK_STATUSES:
            self._reset_on_shutdown()
            return final_task
        if final_status == "succeeded":
            feedback = "AI 识图完成"
        elif final_status == "partial_failed":
            feedback = "AI 识图已降级完成（部分结构化输出未通过校验）"
        elif final_status in ("failed", "cancelled", "discarded"):
            feedback = parsed["error_message"] or f"AI 识图未成功（status={final_status}）"
        elif final_status == "unknown":
            feedback = f"AI 识图结果未知，可稍后查询 recognize task {request_id}"
        else:
            feedback = f"等待结果超时，可稍后查询 recognize task {request_id}"

        with self._lock:
            self._status = "idle"
            self._waiting_request_id = ""
            self._apply_parsed_result_locked(parsed)
            self._feedback = feedback
            snap = self._snapshot_locked()
        print("[recognition] " + format_image_result_text(parsed), flush=True)
        self._publish(snap)
        return final_task

    def _wait_for_result(self, request_id: str, latest: dict) -> dict:
        deadline = time.monotonic() + self._wait_timeout
        current = latest
        poll_interval = self._poll_interval

        while True:
            with self._lock:
                if self._shutdown:
                    return current
                pushed = self._pushed_tasks.get(request_id)
                if pushed is not None:
                    if int(pushed.get("status_revision") or 0) >= int(current.get("status_revision") or 0):
                        current = pushed
                    if str(current.get("status") or "") in TERMINAL_TASK_STATUSES:
                        return current
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return current
                self._cond.wait(timeout=min(poll_interval, remaining))
                if self._shutdown:
                    return current
                pushed = self._pushed_tasks.get(request_id)
                if pushed is not None:
                    if int(pushed.get("status_revision") or 0) >= int(current.get("status_revision") or 0):
                        current = pushed
                    if str(current.get("status") or "") in TERMINAL_TASK_STATUSES:
                        return current

            try:
                polled = self._recognition.fetch_task(request_id)
            except Exception:
                polled = None
            if isinstance(polled, dict):
                if int(polled.get("status_revision") or 0) >= int(current.get("status_revision") or 0):
                    current = polled
                status = str(current.get("status") or "")
                if status in TERMINAL_TASK_STATUSES:
                    return current
                with self._lock:
                    if status and status != self._task_status:
                        self._task_status = status
                        self._feedback = f"AI 识图处理中（{status}，任务号 {request_id}）…"
                        snap = self._snapshot_locked()
                    else:
                        snap = None
                if snap is not None:
                    self._publish(snap)
            poll_interval = min(3.0, poll_interval * 1.15)

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            self._cond.notify_all()
            worker = self._worker
            cfg_thread = self._config_thread
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=5.0)
        if cfg_thread is not None and cfg_thread is not threading.current_thread():
            cfg_thread.join(timeout=2.0)
        self._cleanup_preview()
