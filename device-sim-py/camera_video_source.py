#!/usr/bin/env python3
from __future__ import annotations
"""本机摄像头采集与实时 H.264 Annex-B 编码。"""

from collections import deque
from fractions import Fraction
import io
import math
import os
import select
import shutil
import subprocess
from typing import NamedTuple
import sys
import threading
import time
import warnings

from media_file_reader import VideoFileReader


CAMERA_URI_PREFIX = "camera://"
CAMERA_WIDTH = 1280
CAMERA_HEIGHT = 720
CAMERA_FPS = 30
WECHAT_CAMERA_FPS = 15
CAMERA_BIT_RATE = 1_200_000
CAMERA_MAX_BIT_RATE = 1_500_000
CAMERA_VBV_BUF_SIZE = 1_000_000
CAMERA_FIRST_FRAME_TIMEOUT_SEC = 6.0
_MACOS_FALLBACK_FIRST_FRAME_TIMEOUT_SEC = 1.1
_MACOS_LOW_LATENCY_INPUT_ARGS = (
    "-fflags", "nobuffer",
    "-flags", "low_delay",
    "-probesize", "32768",
    "-analyzeduration", "0",
)


class CameraProfile(NamedTuple):
    width: int
    height: int
    bitrate: int
    fps: int = CAMERA_FPS

    def frame_size(self, rotation: int = 0) -> tuple[int, int]:
        if rotation in (90, 270):
            return self.height, self.width
        return self.width, self.height


DEFAULT_CAMERA = CameraProfile(CAMERA_WIDTH, CAMERA_HEIGHT, CAMERA_BIT_RATE, CAMERA_FPS)
WECHAT_CAMERA = CameraProfile(320, 240, 200_000, WECHAT_CAMERA_FPS)


def _macos_preferred_capture_size(profile: CameraProfile | None = None) -> str:
    """Choose a standard AVFoundation capture resolution suited to the profile."""
    if profile is None:
        return f"{CAMERA_WIDTH}x{CAMERA_HEIGHT}"
    if profile.width >= 1280 and profile.height >= 720:
        return f"{profile.width}x{profile.height}"
    if profile.width >= 640 and profile.height >= 480:
        return f"{profile.width}x{profile.height}"
    if profile.width * 9 < profile.height * 14:
        return "640x480"
    return f"{CAMERA_WIDTH}x{CAMERA_HEIGHT}"


def macos_avfoundation_input_candidates(
    camera_index: int,
    *,
    profile: CameraProfile | None = None,
) -> list[list[str]]:
    """Return ordered AVFoundation input option tiers from low-latency NV12 to default fallback."""
    capture_size = _macos_preferred_capture_size(profile)
    target = f"{camera_index}:none"
    return [
        [
            *_MACOS_LOW_LATENCY_INPUT_ARGS,
            "-f", "avfoundation",
            "-pixel_format", "nv12",
            "-video_size", capture_size,
            "-framerate", "30",
            "-i", target,
        ],
        [
            *_MACOS_LOW_LATENCY_INPUT_ARGS,
            "-f", "avfoundation",
            "-pixel_format", "nv12",
            "-framerate", "30",
            "-i", target,
        ],
        [
            *_MACOS_LOW_LATENCY_INPUT_ARGS,
            "-f", "avfoundation",
            "-pixel_format", "uyvy422",
            "-video_size", f"{CAMERA_WIDTH}x{CAMERA_HEIGHT}",
            "-framerate", "30",
            "-i", target,
        ],
        [
            *_MACOS_LOW_LATENCY_INPUT_ARGS,
            "-f", "avfoundation",
            "-i", target,
        ],
    ]


def macos_avfoundation_input_args(
    camera_index: int,
    *,
    profile: CameraProfile | None = None,
) -> list[str]:
    """Return preferred FFmpeg AVFoundation input arguments for a camera index."""
    return macos_avfoundation_input_candidates(camera_index, profile=profile)[0]


def capture_macos_camera_jpeg(camera_index: int, *, timeout: float = 10.0) -> bytes:
    """Capture a single MJPEG frame from a macOS AVFoundation camera via FFmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("macOS 摄像头拍照需要 FFmpeg，请先运行 brew install ffmpeg")
    candidates = macos_avfoundation_input_candidates(camera_index)
    deadline = time.monotonic() + timeout
    last_detail = ""
    for index, input_args in enumerate(candidates):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"摄像头 {camera_index} 采集超时，请检查系统相机权限")
        attempt_timeout = (
            min(remaining, max(1.0, remaining / (len(candidates) - index)))
            if index + 1 < len(candidates)
            else remaining
        )
        try:
            proc = subprocess.run(
                [
                    ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                    *input_args,
                    "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=attempt_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            if index + 1 < len(candidates):
                continue
            raise RuntimeError(f"摄像头 {camera_index} 采集超时，请检查系统相机权限") from None
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        if detail:
            last_detail = detail
    raise RuntimeError(f"摄像头 {camera_index} 采集失败：{last_detail or '请检查相机权限'}")


def open_opencv_camera_capture(
    camera_index: int,
    *,
    cv2_module=None,
    profile: CameraProfile | None = None,
):
    """Open a local camera via OpenCV (preferring DirectShow on Windows, then default backend)."""
    if cv2_module is None:
        import cv2 as cv2_module
    backend = getattr(cv2_module, "CAP_DSHOW", None) if sys.platform == "win32" else None
    capture = (
        cv2_module.VideoCapture(camera_index, backend)
        if backend is not None
        else cv2_module.VideoCapture(camera_index)
    )
    if not capture.isOpened():
        capture.release()
        # 部分本机摄像头只在 OpenCV 默认的 MSMF 后端可用。
        capture = cv2_module.VideoCapture(camera_index)
    if not capture.isOpened():
        capture.release()
        raise RuntimeError(
            f"无法打开摄像头 {camera_index}；请检查设备编号和系统相机权限"
        )
    if profile is not None:
        fourcc = getattr(cv2_module, "VideoWriter_fourcc", None)
        if callable(fourcc):
            capture.set(cv2_module.CAP_PROP_FOURCC, fourcc(*"MJPG"))
        capture.set(cv2_module.CAP_PROP_FRAME_WIDTH, profile.width)
        capture.set(cv2_module.CAP_PROP_FRAME_HEIGHT, profile.height)
        # Most Windows UVC cameras advertise 30fps / 15fps rather than PAL 25fps,
        # so keep high-fps profiles on 30fps to avoid driver downgrade to 15fps.
        capture_fps = 30 if 25 <= profile.fps < 30 else profile.fps
        capture.set(cv2_module.CAP_PROP_FPS, capture_fps)
        buffer_size = getattr(cv2_module, "CAP_PROP_BUFFERSIZE", None)
        if buffer_size is not None:
            capture.set(buffer_size, 1)
    return capture


def _read_exact(stream, size: int, *, deadline: float | None = None) -> bytes:
    """Read exactly *size* bytes from a raw/buffered stream, returning b'' on EOF or timeout."""
    if stream is None or size <= 0:
        return b""
    fd = None
    # Windows select.select() only supports sockets, never subprocess pipes; check os.name
    # as well as sys.platform so macOS-emulating tests running on Windows never select() pipes.
    if deadline is not None and os.name != "nt" and sys.platform != "win32":
        fileno = getattr(stream, "fileno", None)
        if callable(fileno):
            try:
                candidate = fileno()
                if isinstance(candidate, int) and candidate >= 0:
                    fd = candidate
            except Exception:
                fd = None
    buf = bytearray(size)
    view = memoryview(buf)
    received = 0
    is_raw = isinstance(stream, io.RawIOBase)
    while received < size:
        if fd is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return b""
            try:
                ready, _, _ = select.select([fd], [], [], remaining)
            except (OSError, ValueError):
                return b""
            if not ready:
                return b""
        try:
            if is_raw:
                count = stream.readinto(view[received:])
                if not count:
                    return b""
                received += count
            else:
                chunk = stream.read(size - received)
                if not chunk:
                    return b""
                if received == 0 and len(chunk) == size:
                    return bytes(chunk)
                end = received + len(chunk)
                if end > size:
                    view[received:size] = chunk[:size - received]
                    return bytes(buf)
                view[received:end] = chunk
                received = end
        except (OSError, ValueError):
            return b""
    return bytes(buf)


class _MacCameraCapture:
    """Read YUV420p frames from AVFoundation in a separate FFmpeg process with ordered fallbacks."""

    def __init__(self, camera_index: int, profile: CameraProfile):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("macOS 摄像头需要 FFmpeg，请先运行 brew install ffmpeg")
        self._ffmpeg = ffmpeg
        self._camera_index = camera_index
        self._profile = profile
        self.width, self.height = profile.width, profile.height
        chroma_w = (self.width + 1) // 2
        chroma_h = (self.height + 1) // 2
        self.frame_bytes = self.width * self.height + 2 * chroma_w * chroma_h
        # Compute the fit in display pixels: dar includes the input sample aspect ratio.
        width, height = self.width, self.height
        self._filters = (
            f"fps={profile.fps},"
            f"scale=w='max(1,round(min({width},{height}*dar)))':"
            f"h='max(1,round(min({height},{width}/dar)))',"
            f"format=yuv420p,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        )
        self._candidates = macos_avfoundation_input_candidates(camera_index, profile=profile)
        self._candidate_index = 0
        self._has_delivered_frame = False
        self._interrupted = False
        self._process_lock = threading.Lock()
        self.process = self._spawn_candidate(0)

    def _spawn_candidate(self, index: int):
        return subprocess.Popen(
            [
                self._ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "warning",
                *self._candidates[index],
                "-vf", self._filters,
                "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            bufsize=0,
        )

    @staticmethod
    def _close_process(process, *, force_kill: bool = False) -> None:
        if process is None:
            return
        if process.poll() is None:
            if force_kill:
                process.kill()
            else:
                process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()

    def read(self):
        while True:
            with self._process_lock:
                process = self.process
                interrupted = self._interrupted
            if interrupted or process is None:
                raise RuntimeError("FFmpeg 摄像头采集已结束，请检查上方日志和系统相机权限")
            has_fallback = (
                not self._has_delivered_frame
                and self._candidate_index + 1 < len(self._candidates)
            )
            deadline = (
                time.monotonic() + _MACOS_FALLBACK_FIRST_FRAME_TIMEOUT_SEC
                if has_fallback
                else None
            )
            data = _read_exact(process.stdout, self.frame_bytes, deadline=deadline)
            if len(data) == self.frame_bytes:
                self._has_delivered_frame = True
                return True, data
            timed_out = deadline is not None and time.monotonic() >= deadline
            with self._process_lock:
                interrupted = self._interrupted
            if interrupted or not has_fallback:
                raise RuntimeError("FFmpeg 摄像头采集已结束，请检查上方日志和系统相机权限")
            self._close_process(process, force_kill=timed_out)
            self._candidate_index += 1
            next_process = self._spawn_candidate(self._candidate_index)
            with self._process_lock:
                if self._interrupted:
                    self.process = None
                    interrupted = True
                else:
                    self.process = next_process
            if interrupted:
                self._close_process(next_process)
                raise RuntimeError("FFmpeg 摄像头采集已结束，请检查上方日志和系统相机权限")

    def release(self):
        with self._process_lock:
            process, self.process = self.process, None
        self._close_process(process)

    def interrupt(self):
        # Stop the subprocess to unblock read(), leaving stdout to its owner.
        with self._process_lock:
            self._interrupted = True
            process = self.process
        if process is not None:
            process.kill()


def camera_source_uri(camera_index: int = 0) -> str:
    if camera_index < 0:
        raise ValueError("摄像头编号不能小于 0")
    return f"{CAMERA_URI_PREFIX}{camera_index}"


def is_camera_source(source: str) -> bool:
    return bool(source) and source.startswith(CAMERA_URI_PREFIX)


def camera_index_from_uri(source: str) -> int:
    if not is_camera_source(source):
        raise ValueError(f"不是摄像头视频源: {source}")
    value = source[len(CAMERA_URI_PREFIX):]
    try:
        camera_index = int(value)
    except ValueError as exc:
        raise ValueError(f"无效的摄像头视频源: {source}") from exc
    if camera_index < 0:
        raise ValueError(f"无效的摄像头视频源: {source}")
    return camera_index


def describe_video_source(source: str, video_format: str = "h264", *, profile=DEFAULT_CAMERA, rotation=0) -> str:
    if is_camera_source(source):
        camera_index = camera_index_from_uri(source)
        width, height = profile.frame_size(rotation)
        codec = ("MJPEG" if video_format == "mjpeg" else
                 f"H.264 目标 {profile.bitrate // 1000} kbit/s")
        return (
            f"摄像头[{camera_index}] "
            f"{width}x{height} {profile.fps}fps {codec}"
        )
    return f"{source or '未启用'} ({video_format})"


def _valid_sar(sar) -> Fraction | None:
    if sar is None:
        return None
    if hasattr(sar, "numerator") and hasattr(sar, "denominator"):
        if sar.numerator > 0 and sar.denominator > 0:
            return Fraction(sar.numerator, sar.denominator)
        return None
    if isinstance(sar, (int, float)) and math.isfinite(sar) and sar > 0:
        return Fraction(sar)
    return None


def _fit_size(width: int, height: int, sample_aspect_ratio,
              target_width: int, target_height: int) -> tuple[int, int]:
    sar = _valid_sar(sample_aspect_ratio)
    display_aspect = Fraction(width, height) * sar if sar is not None else Fraction(width, height)
    fit_width = max(1, round(min(target_width, target_height * display_aspect)))
    fit_height = max(1, round(min(target_height, target_width / display_aspect)))
    return fit_width, fit_height


def _container_display_aspect_ratio(container) -> float | None:
    if not container.streams.video:
        return None
    stream = container.streams.video[0]
    ctx = stream.codec_context
    width, height = ctx.width or 0, ctx.height or 0
    sar = _valid_sar(ctx.sample_aspect_ratio)
    frame_rotation = 0
    try:
        frame = next(container.decode(video=0), None)
    except Exception:
        frame = None
    if frame is not None:
        if frame.width > 0 and frame.height > 0:
            width, height = frame.width, frame.height
        frame_rotation = getattr(frame, "rotation", 0) or 0
        decoded_sar = _valid_sar(ctx.sample_aspect_ratio)
        if decoded_sar is not None:
            sar = decoded_sar
    if width <= 0 or height <= 0:
        return None
    aspect = Fraction(width, height)
    if sar is not None:
        aspect *= sar
    if abs(int(frame_rotation)) % 180 == 90:
        aspect = 1 / aspect
    value = float(aspect)
    return value if math.isfinite(value) and value > 0 else None


def probe_video_aspect_ratio(source: str, video_format: str = "h264", *,
                             profile: CameraProfile = DEFAULT_CAMERA,
                             rotation: int = 0) -> float | None:
    """探测视频源的真实显示宽高比（含 SAR）；无法探测时返回 None。"""
    if not source:
        return None
    if is_camera_source(source):
        width, height = profile.frame_size(rotation)
        return width / height
    if not os.path.isfile(source):
        return None
    try:
        import av
    except ImportError:
        return None
    av_format = {
        "h264": "h264",
        "h265": "hevc",
        "mjpeg": "mjpeg",
    }.get((video_format or "").strip().lower())
    candidates: list[str | None] = [None]
    if av_format:
        candidates.append(av_format)
    for fmt in candidates:
        try:
            with av.open(source, format=fmt) as container:
                ratio = _container_display_aspect_ratio(container)
                if ratio is not None:
                    return ratio
        except Exception:
            continue
    return None


def open_video_source(source: str, video_format: str, *, profile=DEFAULT_CAMERA, rotation=0, input_format=None):
    """打开视频源；为文件指定 input_format 时按目标配置转码。"""
    if is_camera_source(source):
        if video_format not in ("h264", "mjpeg"):
            raise ValueError("摄像头视频源支持 h264 或 mjpeg")
        return CameraVideoSource(camera_index_from_uri(source), profile=profile, video_format=video_format, rotation=rotation)
    if input_format:
        return _TranscodedVideoFile(source, input_format, video_format, profile, rotation=rotation)
    return VideoFileReader(source, video_format)


def close_video_source(source) -> None:
    close = getattr(source, "close", None)
    if callable(close):
        close()


def validate_camera_source(camera_index: int) -> None:
    """启动前验证摄像头可采集且本机 PyAV 可编码 H.264。"""
    source = CameraVideoSource(camera_index)
    try:
        frame = source.next_frame(force_key=True)
        if not frame[0] or not frame[1]:
            raise RuntimeError("摄像头首帧不是有效的 H.264 关键帧")
    finally:
        source.close()


def _open_video_encoder(av, video_format, profile, rotation=0):
    try:
        mjpeg = video_format == "mjpeg"
        fps = profile.fps
        codec = av.CodecContext.create("mjpeg" if mjpeg else "libx264", "w")
        codec.width, codec.height = profile.frame_size(rotation)
        codec.sample_aspect_ratio = Fraction(1)
        codec.pix_fmt = "yuvj420p" if mjpeg else "yuv420p"
        codec.time_base = Fraction(1, fps)
        codec.framerate = Fraction(fps, 1)
        if mjpeg:
            codec.qmin = codec.qmax = 6
            codec.open()
            return codec
        codec.bit_rate = profile.bitrate
        codec.gop_size = fps * 2
        codec.max_b_frames = 0
        keyint = fps * 2
        min_keyint = fps
        x264_params = f"keyint={keyint}:min-keyint={min_keyint}:scenecut=0:repeat-headers=1:annexb=1"
        if profile == WECHAT_CAMERA:
            # Use one slice per picture and avoid AUD for the WeChat media bridge.
            codec.thread_count = 1
            x264_params += ":aud=0:sliced-threads=0:slices=1"
            codec.options = {
                "preset": "veryfast",
                "tune": "zerolatency",
                "x264-params": x264_params,
                "profile": "baseline",
                "forced-idr": "1",
                "maxrate": str(profile.bitrate),
                "bufsize": str(profile.bitrate),
            }
        else:
            vbv_maxrate_kbps = (
                CAMERA_MAX_BIT_RATE // 1000
                if profile == DEFAULT_CAMERA
                else max(1, (profile.bitrate * 5 // 4) // 1000)
            )
            vbv_bufsize_kbps = (
                CAMERA_VBV_BUF_SIZE // 1000
                if profile == DEFAULT_CAMERA
                else max(1, (profile.bitrate * 5 // 6) // 1000)
            )
            x264_params += f":aud=1:vbv-maxrate={vbv_maxrate_kbps}:vbv-bufsize={vbv_bufsize_kbps}"
            codec.options = {
                "preset": "veryfast",
                "tune": "zerolatency",
                "x264-params": x264_params,
                "profile": "baseline",
                "forced-idr": "1",
            }
        codec.open()
        return codec
    except Exception as exc:
        raise RuntimeError(
            f"无法创建 {video_format} 编码器；请安装 requirements-camera.txt 中的 PyAV"
        ) from exc


def _pack_yuv420p_frame(av_module, data: bytes | bytearray | memoryview,
                        width: int, height: int, rotation: int = 0):
    """Pack raw YUV420p bytes directly into an av.VideoFrame without BGR/swscale round-trips."""
    y_size = width * height
    chroma_w = (width + 1) // 2
    chroma_h = (height + 1) // 2
    uv_size = chroma_w * chroma_h
    if rotation:
        import numpy as np

        turns = -(rotation // 90)
        y = np.ascontiguousarray(
            np.rot90(np.frombuffer(data, dtype=np.uint8, count=y_size).reshape(height, width), turns)
        )
        u = np.ascontiguousarray(
            np.rot90(np.frombuffer(data, dtype=np.uint8, count=uv_size, offset=y_size).reshape(chroma_h, chroma_w), turns)
        )
        v = np.ascontiguousarray(
            np.rot90(np.frombuffer(data, dtype=np.uint8, count=uv_size, offset=y_size + uv_size).reshape(chroma_h, chroma_w), turns)
        )
        out_h, out_w = y.shape
        out_ch, out_cw = u.shape
        planes_src = (
            (memoryview(y), out_w, out_h),
            (memoryview(u), out_cw, out_ch),
            (memoryview(v), out_cw, out_ch),
        )
    else:
        out_w, out_h = width, height
        mv = memoryview(data)
        planes_src = (
            (mv[:y_size], width, height),
            (mv[y_size:y_size + uv_size], chroma_w, chroma_h),
            (mv[y_size + uv_size:y_size + 2 * uv_size], chroma_w, chroma_h),
        )
    try:
        frame = av_module.VideoFrame(out_w, out_h, "yuv420p")
    except TypeError:
        import numpy as np

        if rotation:
            flat = np.concatenate([y.ravel(), u.ravel(), v.ravel()])
        else:
            flat = np.frombuffer(data, dtype=np.uint8)
        return av_module.VideoFrame.from_ndarray(
            flat.reshape(out_h * 3 // 2, out_w), format="yuv420p"
        )
    for plane, (src, row_w, rows) in zip(frame.planes, planes_src):
        if plane.line_size == row_w:
            plane.update(src)
        else:
            import numpy as np

            dst = np.frombuffer(plane, dtype=np.uint8).reshape(rows, plane.line_size)
            dst[:, :row_w] = np.frombuffer(src, dtype=np.uint8).reshape(rows, row_w)
    return frame


class _TranscodedVideoFile:
    """Decode and re-encode one frame at a time, looping the source on EOF."""

    def __init__(self, path, input_format, video_format, profile, rotation=0):
        import av

        self._av = av
        self._path = path
        self._input_format = "hevc" if input_format == "h265" else input_format
        self._video_format = video_format
        self._profile = profile
        self.fps = profile.fps
        self._rotation = rotation
        self._codec = None
        self._container = None
        self._stream = None
        self._frames = None
        self._pending = deque()
        self._frame_index = 0
        try:
            self._codec = _open_video_encoder(av, video_format, profile, rotation)
            self._open_file()
        except BaseException:
            self.close()
            raise

    def _open_file(self):
        self._container = self._av.open(self._path, format=self._input_format)
        self._stream = self._container.streams.video[0]
        self._frames = self._container.decode(video=0)

    def _fit_frame(self, frame):
        target_width, target_height = self._profile.frame_size()
        sar = self._stream.codec_context.sample_aspect_ratio
        fit_width, fit_height = _fit_size(
            frame.width, frame.height, sar, target_width, target_height)
        if (fit_width, fit_height) == (target_width, target_height) and not self._rotation:
            if (frame.width, frame.height) == (target_width, target_height) and frame.format.name == self._codec.pix_fmt:
                return frame
            return frame.reformat(target_width, target_height, format=self._codec.pix_fmt)

        import numpy as np

        if (frame.width, frame.height) != (fit_width, fit_height):
            image = frame.reformat(fit_width, fit_height, format="bgr24").to_ndarray()
        else:
            image = frame.to_ndarray(format="bgr24")
        if (fit_width, fit_height) != (target_width, target_height):
            canvas = np.zeros((target_height, target_width, 3), dtype=image.dtype)
            top = (target_height - fit_height) // 2
            left = (target_width - fit_width) // 2
            canvas[top:top + fit_height, left:left + fit_width] = image
            image = canvas
        if self._rotation:
            image = np.rot90(image, -(self._rotation // 90)).copy()
        return self._av.VideoFrame.from_ndarray(image, format="bgr24").reformat(
            format=self._codec.pix_fmt)

    def next_frame(self, force_key=False):
        if force_key:
            self._pending.clear()
        while not self._pending:
            frame = next(self._frames, None)
            if frame is None:
                self._container.close()
                self._open_file()
                frame = next(self._frames, None)
                if frame is None:
                    raise ValueError(f"视频文件没有可转码的帧: {self._path}")
            frame = self._fit_frame(frame)
            frame.pts = self._frame_index
            frame.time_base = self._codec.time_base
            frame.pict_type = (self._av.video.frame.PictureType.I if force_key
                               else self._av.video.frame.PictureType.NONE)
            self._frame_index += 1
            for packet in self._codec.encode(frame):
                if self._video_format == "mjpeg":
                    self._pending.append((bytes(packet), True))
                else:
                    self._pending.append((_as_annexb(bytes(packet)), bool(packet.is_keyframe)))
            force_key = False
        return self._pending.popleft()

    def close(self):
        container, self._container = self._container, None
        if container is not None:
            container.close()
        codec, self._codec = self._codec, None
        if codec is not None:
            close_codec = getattr(codec, "close", None)
            if callable(close_codec):
                close_codec()


class CameraVideoSource:
    """采集本机摄像头并按业务配置输出 H.264 Annex-B 帧。"""

    def __init__(self, camera_index: int = 0, *, profile=DEFAULT_CAMERA, video_format="h264", rotation=0, cv2_module=None,
                 av_module=None) -> None:
        if camera_index < 0:
            raise ValueError("摄像头编号不能小于 0")
        if cv2_module is None and sys.platform != "darwin":
            import cv2 as cv2_module
        if av_module is None:
            import av as av_module

        self.video_format = video_format
        self.rotation = rotation
        self.profile = profile
        self.fps = profile.fps
        self.camera_index = camera_index
        self._cv2 = cv2_module
        self._av = av_module
        self._capture = None
        self._codec = None
        self._capture_thread = None
        self._stop_event = threading.Event()
        self._frame_ready = threading.Condition()
        self._latest_frame = None
        self._latest_seq = 0
        self._last_encoded_seq = 0
        self._capture_error: "BaseException | None" = None
        self._pending_packets = deque()
        self._frame_index = 0
        try:
            self._codec = _open_video_encoder(self._av, video_format, profile, rotation)
            self._capture_thread = threading.Thread(
                target=self._capture_loop,
                daemon=True,
                name=f"camera-capture-{camera_index}",
            )
            self._capture_thread.start()
            self._wait_for_first_frame()
        except BaseException:
            self.close()
            raise

    def _open_capture(self):
        cv2 = self._cv2
        if cv2 is None:
            return _MacCameraCapture(self.camera_index, self.profile)
        return open_opencv_camera_capture(
            self.camera_index,
            cv2_module=cv2,
            profile=self.profile,
        )

    def _capture_loop(self) -> None:
        failures = 0
        capture = None
        capture_size = None
        sample_aspect_ratio = 1.0
        try:
            capture = self._open_capture()
            with self._frame_ready:
                self._capture = capture
            while not self._stop_event.is_set():
                ok, frame = capture.read()
                if not ok or frame is None:
                    failures += 1
                    if failures >= 30:
                        raise RuntimeError(
                            f"摄像头 {self.camera_index} 连续采集失败"
                        )
                    time.sleep(0.02)
                    continue
                failures = 0
                if self._cv2 is not None and frame.shape[:2] != capture_size:
                    capture_size = frame.shape[:2]
                    num = capture.get(self._cv2.CAP_PROP_SAR_NUM)
                    den = capture.get(self._cv2.CAP_PROP_SAR_DEN)
                    ratio = num / den if num > 0 and den > 0 else 1.0
                    sample_aspect_ratio = ratio if math.isfinite(ratio) and ratio > 0 else 1.0
                with self._frame_ready:
                    self._latest_frame = frame, sample_aspect_ratio
                    self._latest_seq += 1
                    self._frame_ready.notify_all()
        except Exception as exc:
            with self._frame_ready:
                self._capture_error = exc
                self._frame_ready.notify_all()
        finally:
            with self._frame_ready:
                self._capture = None
            if capture is not None:
                capture.release()

    def _wait_for_first_frame(self) -> None:
        deadline = time.monotonic() + CAMERA_FIRST_FRAME_TIMEOUT_SEC
        with self._frame_ready:
            while self._latest_frame is None and self._capture_error is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._frame_ready.wait(remaining)
            if self._capture_error is not None:
                raise RuntimeError(str(self._capture_error)) from self._capture_error
            if self._latest_frame is None:
                raise RuntimeError(
                    f"等待摄像头 {self.camera_index} 首帧超时；请检查系统相机权限"
                )

    def next_frame(self, force_key: bool = False) -> tuple[bytes, bool]:
        if self._stop_event.is_set():
            raise RuntimeError("摄像头视频源已关闭")
        if force_key:
            self._pending_packets.clear()
        elif self._pending_packets:
            return self._pending_packets.popleft()

        while not self._pending_packets:
            with self._frame_ready:
                if self._stop_event.is_set():
                    raise RuntimeError("摄像头视频源已关闭")
                if self._capture_error is not None:
                    raise RuntimeError(str(self._capture_error)) from self._capture_error
                if self._latest_frame is None:
                    raise RuntimeError("摄像头尚未产生视频帧")
                if not force_key and self._latest_seq == self._last_encoded_seq:
                    deadline = time.monotonic() + (1.0 / self.profile.fps)
                    while (
                        self._latest_seq == self._last_encoded_seq
                        and self._capture_error is None
                        and not self._stop_event.is_set()
                    ):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self._frame_ready.wait(remaining)
                    if self._stop_event.is_set():
                        raise RuntimeError("摄像头视频源已关闭")
                    if self._capture_error is not None:
                        raise RuntimeError(str(self._capture_error)) from self._capture_error
                raw_frame, sample_aspect_ratio = self._latest_frame
                self._last_encoded_seq = self._latest_seq
                is_yuv_bytes = isinstance(raw_frame, (bytes, bytearray, memoryview))
                image = raw_frame if is_yuv_bytes else raw_frame.copy()

            if is_yuv_bytes:
                frame = _pack_yuv420p_frame(
                    self._av, image, self.profile.width, self.profile.height, self.rotation
                )
            else:
                if self._cv2 is not None:
                    image = self._fit_opencv_frame(image, sample_aspect_ratio)
                if self.rotation:
                    # NumPy rotates counterclockwise. Copy for PyAV's packed input.
                    import numpy as np
                    image = np.rot90(image, -(self.rotation // 90)).copy()
                frame = self._av.VideoFrame.from_ndarray(image, format="bgr24")
            frame.pts = self._frame_index
            frame.time_base = Fraction(1, self.profile.fps)
            if force_key:
                frame.pict_type = self._av.video.frame.PictureType.I
            self._frame_index += 1
            for packet in self._codec.encode(frame):
                if self.video_format == "mjpeg":
                    self._pending_packets.append((bytes(packet), True))
                else:
                    self._pending_packets.append((_as_annexb(bytes(packet)), bool(packet.is_keyframe)))
            # zerolatency + 禁用 B 帧通常每次立即产出一帧；若编码器仍缓存，
            # 继续送入最新画面，直至拿到首个 packet。
            force_key = False
        return self._pending_packets.popleft()

    def _fit_opencv_frame(self, image, sample_aspect_ratio):
        height, width = image.shape[:2]
        target_width, target_height = self.profile.frame_size()
        fit_width, fit_height = _fit_size(
            width, height, sample_aspect_ratio, target_width, target_height)
        if (width, height) != (fit_width, fit_height):
            image = self._cv2.resize(image, (fit_width, fit_height), interpolation=self._cv2.INTER_LINEAR)
        if (fit_width, fit_height) == (target_width, target_height):
            return image

        import numpy as np

        canvas = np.zeros((target_height, target_width, 3), dtype=image.dtype)
        top, left = (target_height - fit_height) // 2, (target_width - fit_width) // 2
        canvas[top:top + fit_height, left:left + fit_width] = image
        return canvas

    def close(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        with self._frame_ready:
            capture = self._capture
            self._frame_ready.notify_all()
        if isinstance(capture, _MacCameraCapture):
            capture.interrupt()
        thread, self._capture_thread = self._capture_thread, None
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=2.0)
            if thread.is_alive():
                warnings.warn("摄像头驱动仍在读取，采集线程将在读取返回后释放摄像头", RuntimeWarning)
        codec, self._codec = self._codec, None
        if codec is not None:
            # CodecContext.close() was removed in PyAV 14.  Older releases
            # expose it, while newer releases release the context on drop.
            close_codec = getattr(codec, "close", None)
            if callable(close_codec):
                close_codec()


def _as_annexb(data: bytes) -> bytes:
    """保留 Annex-B，或将常见的 4 字节长度前缀 NAL 转为 Annex-B。"""
    if data.startswith((b"\x00\x00\x01", b"\x00\x00\x00\x01")):
        return data
    output = bytearray()
    offset = 0
    while offset + 4 <= len(data):
        nal_size = int.from_bytes(data[offset:offset + 4], "big")
        offset += 4
        if nal_size <= 0 or offset + nal_size > len(data):
            break
        output.extend(b"\x00\x00\x00\x01")
        output.extend(data[offset:offset + nal_size])
        offset += nal_size
    if output and offset == len(data):
        return bytes(output)
    raise RuntimeError("H.264 编码器没有输出有效的 Annex-B 数据")
