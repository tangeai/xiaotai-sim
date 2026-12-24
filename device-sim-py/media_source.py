#!/usr/bin/env python3
from __future__ import annotations
"""media_source.py — 音视频数据源抽象、文件音频及可切换视频源。"""

import sys
from abc import ABC, abstractmethod

from media_file_reader import AudioFileReader
from media_formats import AUDIO_FORMATS, VIDEO_FORMATS
from camera_video_source import (
    close_video_source,
    is_camera_source,
    open_video_source,
)


class MediaSource(ABC):
    def has_video(self) -> bool:
        """是否包含可发送视频。默认认为存在视频。"""
        return True

    def video_fps(self) -> float:
        """返回视频源目标帧率（fps）。"""
        return 1000.0 / VIDEO_FRAME_MS

    def video_bitrate_bounds(self) -> "tuple[int, int, int] | None":
        """返回动态码率范围 (min_bps, max_bps, start_bps)；不支持时返回 None。"""
        return None

    def update_video_bitrate(self, target_bps: int) -> bool:
        """通知实时视频编码器调整目标码率；不支持时返回 False。"""
        del target_bps
        return False

    def release_mic(self) -> None:
        """在无音频订阅时释放硬件麦克风；默认无操作。"""
        return None

    @abstractmethod
    def get_audio_format(self):
        """返回上行音频格式描述。"""

    @abstractmethod
    def next_audio_packet(self) -> "tuple[bytes, float] | None":
        """返回 (音频帧数据, 帧时长毫秒)。"""

    @abstractmethod
    def get_video_format(self):
        """返回上行视频格式描述。"""

    @abstractmethod
    def next_audio(self) -> bytes:
        """返回一包音频编码帧。"""

    @abstractmethod
    def next_video(self, force_key: bool = False) -> "tuple[bytes, bool] | None":
        """返回 (帧数据, is_key_frame)。"""

    @abstractmethod
    def release_mic(self) -> None:
        if self._mic is not None:
            self._mic.release_mic()

    def close(self) -> None:
        """释放底层资源。"""


DEFAULT_AUDIO_PKT_MS = 40
AUDIO_PKT_MS = DEFAULT_AUDIO_PKT_MS
VIDEO_FRAME_MS = 1000 / 15


class FileMediaSource(MediaSource):
    """循环读取音频文件，并从文件或摄像头读取编码视频帧。"""

    def __init__(self, video_path: str, audio_path: str,
                 audio_format: str = "alaw_8khz",
                 video_format: str = "h264", hardware_audio: bool = False, echo=None,
                 video_profile=None) -> None:
        self._audio_format = AUDIO_FORMATS[audio_format]
        self._video_format = VIDEO_FORMATS[video_format] if video_path else None
        self._video_is_file = bool(video_path and not is_camera_source(video_path))
        self.live_video = is_camera_source(video_path) if video_path else False
        self.live_audio = hardware_audio
        self._mic = None
        if hardware_audio:
            from room_audio import RoomAudio
            self._mic = RoomAudio(audio_format, audio_format, echo=echo)
        try:
            self._audio_reader = None if hardware_audio else AudioFileReader(
                audio_path, audio_format, DEFAULT_AUDIO_PKT_MS)
            if video_path:
                self._video_reader = (
                    open_video_source(video_path, video_format, profile=video_profile)
                    if video_profile is not None
                    else open_video_source(video_path, video_format)
                )
            else:
                self._video_reader = None
        except OSError as exc:
            sys.exit(f"[media] 文件打开失败: {exc}")
        except ValueError as exc:
            sys.exit(f"[media] 文件格式无效: {exc}")
        if self._video_reader is not None and self._video_is_file and self._audio_reader:
            self._audio_reader.skip_duration(self._video_reader.first_key_index() * VIDEO_FRAME_MS)

    def has_video(self) -> bool:
        return self._video_reader is not None

    def video_fps(self) -> float:
        fps = getattr(self._video_reader, "fps", None)
        if isinstance(fps, (int, float)) and not isinstance(fps, bool) and fps > 0:
            return float(fps)
        return 1000.0 / VIDEO_FRAME_MS

    def video_bitrate_bounds(self) -> "tuple[int, int, int] | None":
        if self._video_reader is None or self._video_is_file:
            return None
        getter = getattr(self._video_reader, "bitrate_bounds", None)
        if callable(getter):
            return getter()
        return None

    def update_video_bitrate(self, target_bps: int) -> bool:
        if self._video_reader is None or self._video_is_file:
            return False
        updater = getattr(self._video_reader, "update_bitrate", None)
        if callable(updater):
            return bool(updater(target_bps))
        return False

    def get_audio_format(self):
        return self._audio_format

    def get_video_format(self):
        return self._video_format

    def next_audio(self) -> bytes:
        packet = self.next_audio_packet()
        if packet is None:
            raise RuntimeError("循环音频源不应返回空帧")
        return packet[0]

    def next_audio_packet(self) -> "tuple[bytes, float] | None":
        if self._mic is not None:
            return self._mic.capture()
        packet = self._audio_reader.next_packet()
        if packet is None:
            return None
        return packet.payload, packet.duration_ms

    def next_video(self, force_key: bool = False) -> "tuple[bytes, bool] | None":
        if self._video_reader is None:
            return None
        if not self._video_is_file:
            return self._video_reader.next_frame(force_key=force_key)
        requested_index = self._video_reader.current_index()
        result = self._video_reader.next_frame(force_key=force_key)
        selected_index = self._video_reader.last_frame_index()
        if (force_key and result is not None and selected_index is not None
                and selected_index != requested_index and self._audio_reader):
            # A pre-encoded file cannot create an IDR at the current media
            # position.  When recovery seeks video to the next IDR, move the
            # looping audio file to the same content position.  Output PTS
            # remain monotonic in the sender; only the file read positions
            # change together.
            self._audio_reader.seek_duration(selected_index * VIDEO_FRAME_MS)
        return result

    def release_mic(self) -> None:
        if self._mic is not None:
            self._mic.release_mic()

    def close(self) -> None:
        try:
            close_video_source(self._video_reader)
        finally:
            if self._mic is not None:
                self._mic.close()
