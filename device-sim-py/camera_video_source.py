#!/usr/bin/env python3
from __future__ import annotations
"""本机摄像头采集与实时 H.264 Annex-B 编码。"""

from collections import deque
from fractions import Fraction
import math
import os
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
CAMERA_FPS = 15
CAMERA_BIT_RATE = 2_000_000
CAMERA_FIRST_FRAME_TIMEOUT_SEC = 5.0


class CameraProfile(NamedTuple):
    width: int
    height: int
    bitrate: int

    def frame_size(self, rotation: int = 0) -> tuple[int, int]:
        if rotation in (90, 270):
            return self.height, self.width
        return self.width, self.height


DEFAULT_CAMERA = CameraProfile(CAMERA_WIDTH, CAMERA_HEIGHT, CAMERA_BIT_RATE)
WECHAT_CAMERA = CameraProfile(320, 240, 200_000)


def macos_avfoundation_input_args(camera_index: int) -> list[str]:
    """Return shared FFmpeg AVFoundation input arguments for a camera index."""
    return ["-f", "avfoundation", "-framerate", "30", "-i", f"{camera_index}:none"]


def capture_macos_camera_jpeg(camera_index: int, *, timeout: float = 10.0) -> bytes:
    """Capture a single MJPEG frame from a macOS AVFoundation camera via FFmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("macOS 摄像头拍照需要 FFmpeg，请先运行 brew install ffmpeg")
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                *macos_avfoundation_input_args(camera_index),
                "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"摄像头 {camera_index} 采集超时，请检查系统相机权限") from None
    if proc.returncode != 0 or not proc.stdout:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"摄像头 {camera_index} 采集失败：{detail or '请检查相机权限'}")
    return proc.stdout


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
        capture.set(cv2_module.CAP_PROP_FPS, CAMERA_FPS)
        buffer_size = getattr(cv2_module, "CAP_PROP_BUFFERSIZE", None)
        if buffer_size is not None:
            capture.set(buffer_size, 1)
    return capture


class _MacCameraCapture:
    """Read BGR frames from AVFoundation in a separate FFmpeg process."""

    def __init__(self, camera_index: int, profile: CameraProfile):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("macOS 摄像头需要 FFmpeg，请先运行 brew install ffmpeg")
        self.width, self.height = profile.width, profile.height
        self.frame_bytes = self.width * self.height * 3
        # Compute the fit in display pixels: dar includes the input sample aspect ratio.
        width, height = self.width, self.height
        filters = (
            f"fps={CAMERA_FPS},"
            f"scale=w='max(1,round(min({width},{height}*dar)))':"
            f"h='max(1,round(min({height},{width}/dar)))',"
            f"format=bgr24,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        )
        self.process = subprocess.Popen(
            [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "warning",
             *macos_avfoundation_input_args(camera_index),
             "-vf", filters,
             "-pix_fmt", "bgr24", "-threads", "1", "-f", "rawvideo", "pipe:1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        )

    def read(self):
        import numpy as np

        data = self.process.stdout.read(self.frame_bytes)
        if len(data) != self.frame_bytes:
            raise RuntimeError("FFmpeg 摄像头采集已结束，请检查上方日志和系统相机权限")
        return True, np.frombuffer(data, dtype=np.uint8).reshape(self.height, self.width, 3)

    def release(self):
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()

    def interrupt(self):
        # Stop the subprocess to unblock read(), leaving stdout to its owner.
        self.process.kill()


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
            f"{width}x{height} {CAMERA_FPS}fps {codec}"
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
        codec = av.CodecContext.create("mjpeg" if mjpeg else "libx264", "w")
        codec.width, codec.height = profile.frame_size(rotation)
        codec.sample_aspect_ratio = Fraction(1)
        codec.pix_fmt = "yuvj420p" if mjpeg else "yuv420p"
        codec.time_base = Fraction(1, CAMERA_FPS)
        codec.framerate = Fraction(CAMERA_FPS, 1)
        if mjpeg:
            codec.qmin = codec.qmax = 6
            codec.open()
            return codec
        codec.bit_rate = profile.bitrate
        codec.gop_size = CAMERA_FPS * 2
        codec.max_b_frames = 0
        x264_params = "keyint=30:min-keyint=15:scenecut=0:repeat-headers=1:annexb=1"
        if profile == WECHAT_CAMERA:
            # Use one slice per picture and avoid AUD for the WeChat media bridge.
            codec.thread_count = 1
            x264_params += ":aud=0:sliced-threads=0:slices=1"
        else:
            x264_params += ":aud=1"
        codec.options = {
            "preset": "veryfast",
            "tune": "zerolatency",
            "x264-params": x264_params,
        }
        if profile == WECHAT_CAMERA:
            codec.options = {**codec.options, "profile": "baseline", "forced-idr": "1",
                             "maxrate": str(profile.bitrate), "bufsize": str(profile.bitrate)}
        codec.open()
        return codec
    except Exception as exc:
        raise RuntimeError(
            f"无法创建 {video_format} 编码器；请安装 requirements-camera.txt 中的 PyAV"
        ) from exc


class _TranscodedVideoFile:
    """Decode and re-encode one frame at a time, looping the source on EOF."""

    def __init__(self, path, input_format, video_format, profile, rotation=0):
        import av

        self._av = av
        self._path = path
        self._input_format = "hevc" if input_format == "h265" else input_format
        self._video_format = video_format
        self._profile = profile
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
        self.camera_index = camera_index
        self._cv2 = cv2_module
        self._av = av_module
        self._capture = None
        self._codec = None
        self._capture_thread = None
        self._stop_event = threading.Event()
        self._frame_ready = threading.Condition()
        self._latest_frame = None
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
                if self._capture_error is not None:
                    raise RuntimeError(str(self._capture_error)) from self._capture_error
                if self._latest_frame is None:
                    raise RuntimeError("摄像头尚未产生视频帧")
                frame, sample_aspect_ratio = self._latest_frame
                image = frame.copy()

            if self._cv2 is not None:
                image = self._fit_opencv_frame(image, sample_aspect_ratio)
            if self.rotation:
                # NumPy rotates counterclockwise. Copy for PyAV's packed input.
                import numpy as np
                image = np.rot90(image, -(self.rotation // 90)).copy()
            frame = self._av.VideoFrame.from_ndarray(image, format="bgr24")
            frame.pts = self._frame_index
            frame.time_base = Fraction(1, CAMERA_FPS)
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
