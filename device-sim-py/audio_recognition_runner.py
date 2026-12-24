"""Unified AI audio recognition (audio_direct & audio_asr_llm) runner, transcoder, and state machine."""

from __future__ import annotations

import audioop
from dataclasses import dataclass
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable
import wave

from audio_resampler import AudioResampler

AUDIO_DIRECT_MAX_BYTES = 5 << 20
AUDIO_DIRECT_MAX_SECONDS = 60
AUDIO_ASR_DEFAULT_OGG_BYTES = 8 << 20
AUDIO_ASR_MAX_BYTES = 24 << 20
MAX_LOCAL_AUDIO_FILE_BYTES = 128 << 20
DEFAULT_AUDIO_POLL_INTERVAL_SEC = 1.5
DEFAULT_AUDIO_WAIT_TIMEOUT_SEC = 200.0
TERMINAL_TASK_STATUSES = frozenset({"succeeded", "partial_failed", "failed", "cancelled", "discarded", "unknown"})

_SAMPLE_RATE = 16000
_CHANNELS = 1
_SAMPLE_WIDTH = 2
_BYTES_PER_SECOND = _SAMPLE_RATE * _CHANNELS * _SAMPLE_WIDTH
_WAV_HEADER_BYTES = 44


@dataclass(frozen=True)
class PreparedAudio:
    """Validated audio payload ready for POST /v1/recognition/requests."""

    data: bytes
    pipeline: str          # "audio_direct" | "audio_asr_llm"
    audio_format: str      # "wav" | "pcm_s16le" | "opus"
    container: str         # "" | "wav" | "ogg"
    sample_rate: int
    channels: int
    duration_sec: float
    filename: str
    mime_type: str
    transcoded: bool = False

    @property
    def size_bytes(self) -> int:
        return len(self.data)


def format_audio_size(num_bytes: int) -> str:
    if num_bytes >= (1 << 20):
        return f"{num_bytes / (1 << 20):.2f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def format_audio_prepare_error(error: BaseException) -> str:
    """Format local audio capture/transcode errors without misclassifying them as HTTP errors."""
    if type(error) is ValueError:
        return str(error)
    return f"音频采集或转码失败（{type(error).__name__}）"


def mic_capture_support(file_media: bool = False, platform_name: str | None = None) -> tuple[bool, str]:
    """Return (supported, reason) for live microphone recording on the current platform."""
    plat = platform_name or sys.platform
    if file_media:
        return False, "当前为模拟文件模式（--file-media），不支持麦克风录音；请使用「本地音频文件」上传"
    if plat not in ("win32", "darwin"):
        return False, "当前平台（Linux）默认不支持本机麦克风录音，请使用「本地音频文件」上传（Windows / macOS 外设模式支持麦克风）"
    try:
        import sounddevice  # noqa: F401
    except Exception:
        return False, "未检测到 sounddevice 声卡依赖，请改用「本地音频文件」上传"
    return True, ""


def _inspect_wav(raw: bytes):
    """Return (sample_rate, channels, sampwidth, duration_sec) or None if not uncompressed WAV."""
    if len(raw) < 44 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return None
    try:
        with wave.open(io.BytesIO(raw), "rb") as w:
            if w.getcomptype() != "NONE":
                return None
            rate = w.getframerate()
            channels = w.getnchannels()
            width = w.getsampwidth()
            frames = w.getnframes()
            if rate <= 0 or channels <= 0 or frames <= 0:
                return None
            return rate, channels, width, frames / rate
    except (wave.Error, EOFError, ZeroDivisionError):
        return None


def _is_ogg_opus(raw: bytes) -> bool:
    return len(raw) >= 36 and raw[:4] == b"OggS" and b"OpusHead" in raw[:128]


def _pcm16_to_wav(pcm: bytes, sample_rate: int = _SAMPLE_RATE, channels: int = _CHANNELS) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        out.writeframes(pcm)
    return buf.getvalue()


def _resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int, channels: int = 1) -> bytes:
    if not pcm or src_rate == dst_rate:
        return pcm
    resampler = AudioResampler(src_rate, dst_rate, channels=channels)
    try:
        return resampler.process(pcm)
    finally:
        resampler.close()


def _resample_wav_stdlib(raw: bytes, target_rate: int = _SAMPLE_RATE, target_channels: int = _CHANNELS) -> bytes | None:
    """Convert uncompressed 8/16/24/32-bit WAV to 16-bit PCM WAV using anti-aliasing AudioResampler."""
    try:
        with wave.open(io.BytesIO(raw), "rb") as w:
            if w.getcomptype() != "NONE":
                return None
            rate = w.getframerate()
            channels = w.getnchannels()
            width = w.getsampwidth()
            pcm = w.readframes(w.getnframes())
    except (wave.Error, EOFError):
        return None
    if not pcm or width not in (1, 2, 3, 4) or channels not in (1, 2) or rate <= 0:
        return None
    if width == 1:
        pcm = audioop.bias(pcm, 1, -128)
        pcm = audioop.lin2lin(pcm, 1, 2)
    elif width != 2:
        pcm = audioop.lin2lin(pcm, width, 2)
    if channels == 2 and target_channels == 1:
        pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
    elif channels == 1 and target_channels == 2:
        pcm = audioop.tostereo(pcm, 2, 1.0, 1.0)
    if rate != target_rate:
        pcm = _resample_pcm16(pcm, rate, target_rate, channels=target_channels)
    return _pcm16_to_wav(pcm, sample_rate=target_rate, channels=target_channels)


def _transcode_with_ffmpeg(path: Path, target_container: str, max_seconds: int = 0) -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("不支持该音频格式且本机未安装 ffmpeg，请先转换为 16 位 16kHz 单声道 WAV 或安装 ffmpeg")
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000"]
    if max_seconds > 0:
        # Leave duration validation intact: do not silently truncate; convert full stream.
        pass
    if target_container == "ogg":
        cmd.extend(["-c:a", "libopus", "-b:a", "24k", "-f", "ogg", "pipe:1"])
    else:
        cmd.extend(["-c:a", "pcm_s16le", "-f", "wav", "pipe:1"])
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("本地音频转码超时，请尝试较短或已转换的 WAV/Ogg 文件") from None
    if proc.returncode != 0 or not proc.stdout:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:160]
        raise ValueError(f"本地音频转码失败：{detail or '请检查音频文件是否损坏'}")
    return proc.stdout


def _transcode_to_wav_with_av(path: Path) -> bytes | None:
    try:
        import av  # type: ignore
    except ImportError:
        return None
    try:
        container = av.open(str(path))
        resampler = av.AudioResampler(format="s16", layout="mono", rate=_SAMPLE_RATE)
        pcm = bytearray()
        try:
            for frame in container.decode(audio=0):
                for out_frame in resampler.resample(frame):
                    pcm.extend(bytes(out_frame.planes[0]))
            for out_frame in resampler.resample(None):
                pcm.extend(bytes(out_frame.planes[0]))
        finally:
            container.close()
        if not pcm:
            return None
        return _pcm16_to_wav(bytes(pcm), _SAMPLE_RATE, _CHANNELS)
    except Exception:
        return None


def _transcode_file(path: Path, raw: bytes, target_container: str) -> bytes:
    if target_container == "wav":
        wav_bytes = _resample_wav_stdlib(raw, _SAMPLE_RATE, _CHANNELS)
        if wav_bytes is not None:
            return wav_bytes
        av_wav = _transcode_to_wav_with_av(path)
        if av_wav is not None:
            return av_wav
        return _transcode_with_ffmpeg(path, "wav")
    return _transcode_with_ffmpeg(path, "ogg")


def prepare_audio_file_for_pipeline(
    path: str | Path,
    pipeline: str,
    limits: dict | None = None,
    *,
    pcm_sample_rate: int = _SAMPLE_RATE,
    pcm_channels: int = _CHANNELS,
) -> PreparedAudio:
    """Validate and (when needed) transcode a local audio file for audio_direct or audio_asr_llm."""
    file_path = Path(path)
    if not file_path.exists():
        raise ValueError(f"音频文件不存在：{path}")
    if file_path.is_dir():
        raise ValueError(f"所选路径是文件夹，请选择音频文件：{path}")
    try:
        file_size = file_path.stat().st_size
    except OSError as exc:
        raise ValueError(f"无法读取音频文件：{exc}") from None
    if file_size <= 0:
        raise ValueError("音频文件为空")
    if file_size > MAX_LOCAL_AUDIO_FILE_BYTES:
        raise ValueError(f"本地音频文件过大（上限 {format_audio_size(MAX_LOCAL_AUDIO_FILE_BYTES)}）")
    try:
        raw = file_path.read_bytes()
    except OSError as exc:
        raise ValueError(f"无法读取音频文件：{exc}") from None

    limits = limits or {}
    ext = file_path.suffix.lower()

    if pipeline == "audio_direct":
        max_bytes = min(int(limits.get("max_file_bytes") or AUDIO_DIRECT_MAX_BYTES), AUDIO_DIRECT_MAX_BYTES)
        max_seconds = min(int(limits.get("max_audio_seconds") or AUDIO_DIRECT_MAX_SECONDS), AUDIO_DIRECT_MAX_SECONDS)

        if ext == ".pcm":
            if not 8000 <= pcm_sample_rate <= 48000 or pcm_channels not in (1, 2):
                raise ValueError("PCM 采样率须为 8000–48000 Hz，声道须为 1 或 2")
            if len(raw) % (pcm_channels * 2) != 0:
                raise ValueError("裸 PCM 字节数须为声道数 × 2 的整数倍")
            duration = len(raw) / (pcm_sample_rate * pcm_channels * 2)
            if duration < 1.0 or duration > max_seconds:
                raise ValueError(f"声音检测音频时长须在 1–{max_seconds} 秒之间（当前 {duration:.1f} 秒）")
            if len(raw) + _WAV_HEADER_BYTES > max_bytes:
                raise ValueError(f"音频超过单文件上传上限（{format_audio_size(max_bytes)}）")
            return PreparedAudio(
                data=raw,
                pipeline="audio_direct",
                audio_format="pcm_s16le",
                container="",
                sample_rate=pcm_sample_rate,
                channels=pcm_channels,
                duration_sec=duration,
                filename="audio.pcm",
                mime_type="application/octet-stream",
                transcoded=False,
            )

        wav_info = _inspect_wav(raw)
        if wav_info is not None:
            rate, ch, width, dur = wav_info
            if width == 2 and 8000 <= rate <= 48000 and ch in (1, 2) and 1.0 <= dur <= max_seconds and len(raw) <= max_bytes:
                return PreparedAudio(
                    data=raw,
                    pipeline="audio_direct",
                    audio_format="wav",
                    container="",
                    sample_rate=rate,
                    channels=ch,
                    duration_sec=dur,
                    filename="audio.wav",
                    mime_type="audio/wav",
                    transcoded=False,
                )

        # Transcode arbitrary audio (or oversized/incompatible WAV) to 16 kHz mono PCM16 WAV.
        converted = _transcode_file(file_path, raw, "wav")
        wav_info = _inspect_wav(converted)
        if wav_info is None:
            raise ValueError("音频转码后格式无效，请提供 16 位 PCM WAV 文件")
        rate, ch, _width, dur = wav_info
        if dur < 1.0 or dur > max_seconds:
            raise ValueError(f"声音检测音频时长须在 1–{max_seconds} 秒之间（当前 {dur:.1f} 秒）")
        if len(converted) > max_bytes:
            raise ValueError(f"转码后音频仍超过上限（{format_audio_size(len(converted))} > {format_audio_size(max_bytes)}）")
        return PreparedAudio(
            data=converted,
            pipeline="audio_direct",
            audio_format="wav",
            container="",
            sample_rate=rate,
            channels=ch,
            duration_sec=dur,
            filename="audio.wav",
            mime_type="audio/wav",
            transcoded=True,
        )

    if pipeline == "audio_asr_llm":
        accepts_ogg = bool(limits.get("accepts_ogg_opus", True))
        accepts_wav = bool(limits.get("accepts_wav", True))
        ogg_max = min(int(limits.get("ogg_max_file_bytes") or AUDIO_ASR_DEFAULT_OGG_BYTES), AUDIO_ASR_MAX_BYTES)
        wav_max = min(int(limits.get("wav_max_file_bytes") or AUDIO_ASR_MAX_BYTES), AUDIO_ASR_MAX_BYTES)

        if not accepts_ogg and not accepts_wav:
            raise ValueError("当前 AI 会议纪要方案未协商出可用的音频格式（需要 Ogg Opus 或 16kHz 单声道 WAV）")

        if accepts_ogg and _is_ogg_opus(raw):
            if len(raw) > ogg_max:
                raise ValueError(f"Ogg Opus 文件超过上传上限（{format_audio_size(ogg_max)}）")
            return PreparedAudio(
                data=raw,
                pipeline="audio_asr_llm",
                audio_format="opus",
                container="ogg",
                sample_rate=_SAMPLE_RATE,
                channels=_CHANNELS,
                duration_sec=0.0,
                filename="audio.ogg",
                mime_type="audio/ogg",
                transcoded=False,
            )

        wav_info = _inspect_wav(raw)
        if accepts_wav and wav_info is not None:
            rate, ch, width, dur = wav_info
            if width == 2 and rate == _SAMPLE_RATE and ch == _CHANNELS and dur >= 1.0 and len(raw) <= wav_max:
                return PreparedAudio(
                    data=raw,
                    pipeline="audio_asr_llm",
                    audio_format="pcm_s16le",
                    container="wav",
                    sample_rate=rate,
                    channels=ch,
                    duration_sec=dur,
                    filename="audio.wav",
                    mime_type="audio/wav",
                    transcoded=False,
                )

        if ext == ".pcm" and accepts_wav:
            if len(raw) % 2 != 0:
                raise ValueError("裸 PCM 字节数须为偶数")
            pcm_bytes = raw
            if pcm_channels == 2:
                pcm_bytes = audioop.tomono(pcm_bytes, 2, 0.5, 0.5)
            if pcm_sample_rate != _SAMPLE_RATE:
                pcm_bytes = _resample_pcm16(pcm_bytes, pcm_sample_rate, _SAMPLE_RATE, channels=1)
            wav_bytes = _pcm16_to_wav(pcm_bytes, _SAMPLE_RATE, _CHANNELS)
            dur = len(pcm_bytes) / _BYTES_PER_SECOND
            if dur < 1.0:
                raise ValueError("音频不足 1 秒，无法提交识别")
            if len(wav_bytes) <= wav_max:
                return PreparedAudio(
                    data=wav_bytes,
                    pipeline="audio_asr_llm",
                    audio_format="pcm_s16le",
                    container="wav",
                    sample_rate=_SAMPLE_RATE,
                    channels=_CHANNELS,
                    duration_sec=dur,
                    filename="audio.wav",
                    mime_type="audio/wav",
                    transcoded=True,
                )

        # Prefer transcoding to 16 kHz mono WAV when accepted and fits limit; fall back to Ogg Opus.
        if accepts_wav:
            try:
                wav_bytes = _transcode_file(file_path, raw, "wav")
                wav_info = _inspect_wav(wav_bytes)
                if wav_info is not None:
                    rate, ch, _w, dur = wav_info
                    if dur < 1.0:
                        raise ValueError("音频不足 1 秒，无法提交识别")
                    if len(wav_bytes) <= wav_max:
                        return PreparedAudio(
                            data=wav_bytes,
                            pipeline="audio_asr_llm",
                            audio_format="pcm_s16le",
                            container="wav",
                            sample_rate=rate,
                            channels=ch,
                            duration_sec=dur,
                            filename="audio.wav",
                            mime_type="audio/wav",
                            transcoded=True,
                        )
            except ValueError:
                if not accepts_ogg:
                    raise

        if accepts_ogg:
            ogg_bytes = _transcode_file(file_path, raw, "ogg")
            if not _is_ogg_opus(ogg_bytes):
                raise ValueError("转码生成的 Ogg Opus 格式无效")
            if len(ogg_bytes) > ogg_max:
                raise ValueError(f"转码后 Ogg Opus 仍超过上传上限（{format_audio_size(ogg_max)}）")
            return PreparedAudio(
                data=ogg_bytes,
                pipeline="audio_asr_llm",
                audio_format="opus",
                container="ogg",
                sample_rate=_SAMPLE_RATE,
                channels=_CHANNELS,
                duration_sec=0.0,
                filename="audio.ogg",
                mime_type="audio/ogg",
                transcoded=True,
            )

        raise ValueError(f"音频文件超过会议纪要上传上限（WAV 上限 {format_audio_size(wav_max)}）")

    raise ValueError(f"不支持的音频识别流水线：{pipeline}")


def prepare_pcm_for_pipeline(
    pcm_data: bytes,
    pipeline: str,
    limits: dict | None = None,
    *,
    sample_rate: int = _SAMPLE_RATE,
    channels: int = _CHANNELS,
) -> PreparedAudio:
    """Package captured 16 kHz mono PCM16 bytes for audio_direct or audio_asr_llm."""
    limits = limits or {}
    frame_bytes = channels * 2
    aligned = len(pcm_data) - (len(pcm_data) % frame_bytes)
    pcm = pcm_data[:aligned]
    duration = len(pcm) / (sample_rate * frame_bytes) if sample_rate > 0 else 0.0
    if duration < 1.0:
        raise ValueError("录音不足 1 秒，未上传")

    if pipeline == "audio_direct":
        max_bytes = min(int(limits.get("max_file_bytes") or AUDIO_DIRECT_MAX_BYTES), AUDIO_DIRECT_MAX_BYTES)
        max_seconds = min(int(limits.get("max_audio_seconds") or AUDIO_DIRECT_MAX_SECONDS), AUDIO_DIRECT_MAX_SECONDS)
        if duration > max_seconds:
            raise ValueError(f"声音检测录音时长超过上限（{max_seconds} 秒）")
        if len(pcm) + _WAV_HEADER_BYTES > max_bytes:
            raise ValueError(f"录音大小超过上限（{format_audio_size(max_bytes)}）")
        return PreparedAudio(
            data=pcm,
            pipeline="audio_direct",
            audio_format="pcm_s16le",
            container="",
            sample_rate=sample_rate,
            channels=channels,
            duration_sec=duration,
            filename="recording.pcm",
            mime_type="application/octet-stream",
            transcoded=False,
        )

    if pipeline == "audio_asr_llm":
        wav_max = min(int(limits.get("wav_max_file_bytes") or AUDIO_ASR_MAX_BYTES), AUDIO_ASR_MAX_BYTES)
        wav_bytes = _pcm16_to_wav(pcm, sample_rate=sample_rate, channels=channels)
        if len(wav_bytes) > wav_max:
            raise ValueError(f"录音 WAV 超过上传上限（{format_audio_size(wav_max)}）")
        return PreparedAudio(
            data=wav_bytes,
            pipeline="audio_asr_llm",
            audio_format="pcm_s16le",
            container="wav",
            sample_rate=sample_rate,
            channels=channels,
            duration_sec=duration,
            filename="recording.wav",
            mime_type="audio/wav",
            transcoded=False,
        )

    raise ValueError(f"不支持的音频识别流水线：{pipeline}")


def build_audio_catalog(
    config_state: dict | None,
    negotiate_state: dict | None = None,
    *,
    negotiate_error: Exception | None = None,
) -> dict:
    """Merge /v1/recognition/config and /v1/recognition/device/negotiate into a unified audio catalog."""
    cfg = config_state if isinstance(config_state, dict) else {}
    neg = negotiate_state if isinstance(negotiate_state, dict) else {}

    policy = cfg.get("policy") if isinstance(cfg.get("policy"), dict) else {}
    usage = cfg.get("usage") if isinstance(cfg.get("usage"), dict) else {}
    cfg_pipelines = cfg.get("pipelines") if isinstance(cfg.get("pipelines"), dict) else {}
    neg_pipelines = neg.get("pipelines") if isinstance(neg.get("pipelines"), dict) else {}

    revision = neg.get("config_revision")
    if not isinstance(revision, int):
        revision = policy.get("revision", 0) if isinstance(policy.get("revision"), int) else 0

    used_count = int(usage.get("used") or 0)
    monthly_limit = int(policy.get("monthly_limit") if isinstance(policy.get("monthly_limit"), int) else 100)
    used_sec = int(usage.get("audio_seconds") or 0)
    monthly_sec = int(policy.get("monthly_audio_seconds") if isinstance(policy.get("monthly_audio_seconds"), int) else 36000)

    policy_enabled = policy.get("enabled")
    policy_allowed = policy.get("allowed")

    def _base_disabled_reason() -> str:
        if policy_enabled is False:
            return "设备 AI 识别开关未开启，请在设备设置中开启并保存"
        if policy_allowed is False:
            return "管理员已禁止此设备使用 AI 识别"
        if monthly_limit == 0 or used_count >= monthly_limit:
            return f"本月识别次数额度已用完（{used_count}/{monthly_limit}）"
        return ""

    options: list[dict] = []

    # 1. audio_direct (sound detection)
    direct_pipe = neg_pipelines.get("audio_direct") or cfg_pipelines.get("audio_direct") or {}
    direct_enabled = bool(direct_pipe.get("effective_enabled")) or bool(cfg.get("effective_enabled"))
    raw_direct_schemes = [s for s in (direct_pipe.get("schemes") or ()) if isinstance(s, dict)]
    if not raw_direct_schemes:
        raw_direct_schemes = [
            s for s in (cfg.get("schemes") or ())
            if isinstance(s, dict) and s.get("pipeline", "audio_direct") == "audio_direct"
            and s.get("media_type", "audio") == "audio"
        ]
    direct_limits_raw = direct_pipe.get("upload_limits") or cfg.get("upload_limits") or {}
    direct_max_bytes = min(int(direct_limits_raw.get("max_file_bytes") or AUDIO_DIRECT_MAX_BYTES), AUDIO_DIRECT_MAX_BYTES)
    direct_max_sec = min(int(direct_limits_raw.get("max_audio_seconds") or AUDIO_DIRECT_MAX_SECONDS), AUDIO_DIRECT_MAX_SECONDS)
    direct_names = [str(s.get("name") or s.get("scheme_id") or "") for s in raw_direct_schemes if s.get("name") or s.get("scheme_id")]

    if raw_direct_schemes or direct_enabled:
        reason = ""
        if not direct_enabled:
            reason = _base_disabled_reason()
            if not reason:
                if not raw_direct_schemes:
                    reason = "尚未选择声音检测类型"
                else:
                    reason = "声音检测暂不可用，请检查服务端模型 Key 配置"
        label_name = f"声音检测（{'、'.join(direct_names)}）" if direct_names else "环境声音检测"
        options.append({
            "option_id": "audio_direct",
            "pipeline": "audio_direct",
            "scheme_id": "",
            "name": label_name,
            "effective_enabled": direct_enabled,
            "reason": reason,
            "limits_label": f"WAV/PCM · ≤ {format_audio_size(direct_max_bytes)} · 1–{direct_max_sec}s",
            "limits": {
                "max_file_bytes": direct_max_bytes,
                "max_audio_seconds": direct_max_sec,
            },
        })

    # 2. audio_asr_llm (AI meeting minutes)
    asr_pipe = neg_pipelines.get("audio_asr_llm") or cfg_pipelines.get("audio_asr_llm") or {}
    asr_enabled = bool(asr_pipe.get("effective_enabled"))
    raw_asr_schemes = [s for s in (asr_pipe.get("schemes") or ()) if isinstance(s, dict) and s.get("scheme_id")]
    if not raw_asr_schemes:
        raw_asr_schemes = [
            s for s in (cfg.get("schemes") or ())
            if isinstance(s, dict) and s.get("pipeline") == "audio_asr_llm" and s.get("scheme_id")
        ]

    ogg_limit = None
    wav_limit = None
    for fmt in asr_pipe.get("accepted") or ():
        if not isinstance(fmt, dict):
            continue
        val = fmt.get("max_file_bytes")
        if not isinstance(val, int) or val <= 0:
            continue
        if fmt.get("container") == "ogg" and fmt.get("codec") == "opus":
            ogg_limit = min(val, AUDIO_ASR_MAX_BYTES)
        elif fmt.get("container") == "wav":
            wav_limit = min(val, AUDIO_ASR_MAX_BYTES)
    accepts_ogg = ogg_limit is not None or not (asr_pipe.get("accepted"))
    accepts_wav = wav_limit is not None or not (asr_pipe.get("accepted"))
    eff_ogg = ogg_limit or AUDIO_ASR_DEFAULT_OGG_BYTES
    eff_wav = wav_limit or AUDIO_ASR_MAX_BYTES
    fmt_parts = []
    if accepts_ogg:
        fmt_parts.append(f"Ogg Opus ≤ {format_audio_size(eff_ogg)}")
    if accepts_wav:
        fmt_parts.append(f"WAV ≤ {format_audio_size(eff_wav)}")
    asr_limits_label = " / ".join(fmt_parts) if fmt_parts else "16kHz 单声道 WAV/Ogg"

    for s in raw_asr_schemes:
        sid = str(s["scheme_id"])
        sname = str(s.get("name") or sid)
        scheme_active = asr_enabled and (s.get("enabled", True) is not False)
        reason = ""
        if not scheme_active:
            reason = _base_disabled_reason()
            if not reason:
                if monthly_sec == 0 or used_sec >= monthly_sec:
                    reason = f"本月会议录音时长额度已用完（{used_sec}/{monthly_sec} 秒）"
                elif negotiate_error is not None:
                    reason = str(negotiate_error)
                else:
                    reason = "AI 会议纪要暂不可用，请检查私有对象存储与 ASR/LLM 模型配置"
        options.append({
            "option_id": f"audio_asr_llm:{sid}",
            "pipeline": "audio_asr_llm",
            "scheme_id": sid,
            "name": f"{sname}（会议纪要）" if "纪要" not in sname else sname,
            "effective_enabled": scheme_active,
            "reason": reason,
            "limits_label": asr_limits_label,
            "limits": {
                "accepts_ogg_opus": accepts_ogg,
                "accepts_wav": accepts_wav,
                "ogg_max_file_bytes": eff_ogg,
                "wav_max_file_bytes": eff_wav,
            },
        })

    any_enabled = any(o["effective_enabled"] for o in options)
    overall_reason = ""
    if not any_enabled:
        overall_reason = _base_disabled_reason()
        if not overall_reason:
            if not options:
                overall_reason = "设备尚未选择音频识别方案（声音检测或 AI 会议纪要），请在设备设置中选择并保存"
            else:
                overall_reason = next((o["reason"] for o in options if o["reason"]), "AI 音频识别暂不可用")

    quota_text = f"本月次数 {used_count}/{monthly_limit} · 会议时长 {used_sec}/{monthly_sec}s"
    return {
        "config_revision": int(revision or 0),
        "any_enabled": any_enabled,
        "reason": overall_reason,
        "quota_text": quota_text,
        "used_count": used_count,
        "monthly_limit": monthly_limit,
        "used_audio_seconds": used_sec,
        "monthly_audio_seconds": monthly_sec,
        "options": options,
    }


def extract_audio_result(task: dict) -> dict:
    """Normalize an audio_direct or audio_asr_llm task snapshot for UI and CLI display."""
    if not isinstance(task, dict):
        return {
            "request_id": "",
            "public_id": "",
            "pipeline": "",
            "status": "",
            "duration_ms": 0,
            "summary": "",
            "alarm_active": False,
            "alarm_text": "",
            "speech_status": "",
            "speech_hint": "",
            "asr_status": "",
            "segment_count": 0,
            "summary_status": "",
            "labels": [],
            "error_message": "",
            "items": [],
        }

    request_id = str(task.get("request_id") or "")
    public_id = str(task.get("public_id") or "")
    pipeline = str(task.get("pipeline") or "")
    status = str(task.get("status") or "")
    duration_ms = int(task.get("duration_ms") or 0)
    results = task.get("results") if isinstance(task.get("results"), list) else []

    if not pipeline and results and isinstance(results[0], dict):
        pipeline = str(results[0].get("pipeline") or "")
    if not pipeline:
        has_asr = any(isinstance(it, dict) and isinstance(it.get("asr"), dict) for it in results)
        pipeline = "audio_asr_llm" if has_asr else "audio_direct"

    summaries: list[str] = []
    labels: list[str] = []
    alarm_names: list[str] = []
    speech_statuses: list[str] = []
    error_messages: list[str] = []
    items_out: list[dict] = []
    asr_status = ""
    segment_count = 0
    summary_status = ""

    def _fmt_err(err_obj) -> str:
        if isinstance(err_obj, dict):
            msg = str(err_obj.get("message") or err_obj.get("msg") or "").strip()
            code = err_obj.get("code")
            if msg and code is not None:
                return f"{msg}（code={code}）"
            if msg:
                return msg
            if code is not None:
                return f"失败（code={code}）"
        elif isinstance(err_obj, str) and err_obj.strip():
            return err_obj.strip()
        return ""

    for item in results:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("scheme_id") or "")
        res = item.get("result") if isinstance(item.get("result"), dict) else {}
        speech = item.get("speech") if isinstance(item.get("speech"), dict) else {}
        asr = item.get("asr") if isinstance(item.get("asr"), dict) else {}
        sum_stage = item.get("summary_stage") if isinstance(item.get("summary_stage"), dict) else {}

        summary = str(res.get("summary") or res.get("text") or "").strip()
        if summary:
            prefix = f"[{name}] " if (pipeline == "audio_direct" and len(results) > 1 and name) else ""
            summaries.append(prefix + summary)

        if res.get("alarm") is True:
            alarm_names.append(name or "声音检测")

        for lbl in res.get("labels") or ():
            if isinstance(lbl, str) and lbl.strip() and lbl.strip() not in labels:
                labels.append(lbl.strip())

        sp_st = str(speech.get("status") or "").strip()
        if sp_st:
            speech_statuses.append(sp_st)

        if asr:
            asr_status = str(asr.get("status") or asr_status)
            segment_count = int(asr.get("segment_count") or segment_count)
        if sum_stage:
            summary_status = str(sum_stage.get("status") or summary_status)

        for candidate_err in (item.get("error"), asr.get("error"), sum_stage.get("error"), speech.get("error")):
            formatted = _fmt_err(candidate_err)
            if formatted and formatted not in error_messages:
                error_messages.append(formatted)

        items_out.append({
            "name": name,
            "scheme_id": str(item.get("scheme_id") or ""),
            "status": str(item.get("overall_status") or item.get("status") or ""),
            "summary": summary,
            "alarm": bool(res.get("alarm") is True),
            "speech_status": sp_st,
        })

    top_err = _fmt_err(task.get("error"))
    if top_err and top_err not in error_messages:
        error_messages.append(top_err)

    speech_status = ""
    speech_hint = ""
    if "ready" in speech_statuses:
        speech_status = "ready"
        speech_hint = f"合成语音已就绪（可执行 recognize audio {request_id} 下载）" if request_id else "合成语音已就绪"
    elif "pending" in speech_statuses or "processing" in speech_statuses:
        speech_status = "pending"
        speech_hint = "合成语音生成中"
    elif "failed" in speech_statuses:
        speech_status = "failed"
        speech_hint = "语音合成失败"
    elif "skipped" in speech_statuses:
        speech_status = "skipped"

    alarm_active = bool(alarm_names)
    alarm_text = f"触发声音异常提醒：{'、'.join(alarm_names)}" if alarm_active else ""

    return {
        "request_id": request_id,
        "public_id": public_id,
        "pipeline": pipeline,
        "status": status,
        "duration_ms": duration_ms,
        "summary": "；".join(summaries),
        "alarm_active": alarm_active,
        "alarm_text": alarm_text,
        "speech_status": speech_status,
        "speech_hint": speech_hint,
        "asr_status": asr_status,
        "segment_count": segment_count,
        "summary_status": summary_status,
        "labels": labels,
        "error_message": "；".join(error_messages),
        "items": items_out,
    }


def format_audio_result_text(parsed: dict) -> str:
    """Format parsed audio recognition result for terminal/device logs."""
    lines = []
    pipe = parsed.get("pipeline") or "audio"
    header = f"AI 音频识别结果 [{parsed.get('status') or 'unknown'}] ({pipe})"
    if parsed.get("request_id"):
        header += f" request_id={parsed['request_id']}"
    if parsed.get("public_id"):
        header += f" public_id={parsed['public_id']}"
    lines.append(header)
    if parsed.get("alarm_active"):
        lines.append(f"  告警：{parsed['alarm_text']}")
    if parsed.get("summary"):
        lines.append(f"  摘要：{parsed['summary']}")
    if parsed.get("asr_status"):
        seg = parsed.get("segment_count") or 0
        lines.append(f"  转写：{parsed['asr_status']}（{seg} 句）")
    if parsed.get("summary_status"):
        lines.append(f"  总结：{parsed['summary_status']}")
    if parsed.get("speech_hint"):
        lines.append(f"  语音：{parsed['speech_hint']}")
    if parsed.get("labels"):
        lines.append("  标签：" + "、".join(parsed["labels"]))
    if parsed.get("error_message"):
        lines.append(f"  错误：{parsed['error_message']}")
    return "\n".join(lines)


class AudioRecognizer:
    """Unified interactive AI audio recognition controller (file upload & mic capture, direct & ASR/LLM)."""

    def __init__(
        self,
        recognition,
        *,
        file_media: bool = False,
        acquire_lease: Callable | None = None,
        release_lease: Callable | None = None,
        open_mic_source: Callable | None = None,
        on_state: Callable[[dict], None] | None = None,
        poll_interval: float = DEFAULT_AUDIO_POLL_INTERVAL_SEC,
        wait_timeout: float = DEFAULT_AUDIO_WAIT_TIMEOUT_SEC,
    ):
        self._recognition = recognition
        self._file_media = bool(file_media)
        self._acquire_lease = acquire_lease
        self._release_lease = release_lease
        self._open_mic_source = open_mic_source
        self._on_state = on_state or (lambda _state: None)
        self._poll_interval = max(0.01, float(poll_interval))
        self._wait_timeout = max(0.2, float(wait_timeout))

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._shutdown = False
        self._worker: threading.Thread | None = None
        self._config_thread: threading.Thread | None = None
        self._mic_stop_requested = False
        self._mic_cancel_requested = False

        mic_ok, mic_reason = self._check_mic_support()

        self._status = "idle"  # idle | recording | preparing | uploading | waiting
        self._service_enabled: bool | None = None
        self._service_reason = ""
        self._quota_text = ""
        self._options: list[dict] = []
        self._selected_option_id = ""
        self._mic_supported = mic_ok
        self._mic_reason = mic_reason
        self._recording_sec = 0.0
        self._audio_info = ""
        self._request_id = ""
        self._public_id = ""
        self._pipeline = ""
        self._task_status = ""
        self._summary = ""
        self._alarm_active = False
        self._alarm_text = ""
        self._speech_status = ""
        self._speech_hint = ""
        self._asr_status = ""
        self._segment_count = 0
        self._summary_status = ""
        self._labels: list[str] = []
        self._feedback = ""

        self._waiting_request_id = ""
        self._pushed_tasks: dict[str, dict] = {}

    def _check_mic_support(self) -> tuple[bool, str]:
        if self._open_mic_source is not None and not self._file_media:
            return True, ""
        return mic_capture_support(file_media=self._file_media)

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict:
        return {
            "status": self._status,
            "service_enabled": self._service_enabled,
            "service_reason": self._service_reason,
            "quota_text": self._quota_text,
            "options": [dict(o) for o in self._options],
            "selected_option_id": self._selected_option_id,
            "mic_supported": self._mic_supported,
            "mic_reason": self._mic_reason,
            "recording_sec": self._recording_sec,
            "audio_info": self._audio_info,
            "request_id": self._request_id,
            "public_id": self._public_id,
            "pipeline": self._pipeline,
            "task_status": self._task_status,
            "summary": self._summary,
            "alarm_active": self._alarm_active,
            "alarm_text": self._alarm_text,
            "speech_status": self._speech_status,
            "speech_hint": self._speech_hint,
            "asr_status": self._asr_status,
            "segment_count": self._segment_count,
            "summary_status": self._summary_status,
            "labels": list(self._labels),
            "feedback": self._feedback,
        }

    def _publish(self, snap: dict) -> None:
        try:
            self._on_state(snap)
        except Exception:
            pass

    @staticmethod
    def _pick_default_option(options: list[dict], current: str = "") -> str:
        ids = [o.get("option_id", "") for o in options if o.get("option_id")]
        if current and current in ids:
            return current
        enabled_first = next((o["option_id"] for o in options if o.get("effective_enabled")), "")
        if enabled_first:
            return enabled_first
        return ids[0] if ids else ""

    def _find_option(self, options: list[dict], selector: str) -> dict | None:
        selector = (selector or "").strip()
        if not selector:
            chosen_id = self._pick_default_option(options, self._selected_option_id)
            return next((o for o in options if o["option_id"] == chosen_id), None)
        for opt in options:
            if selector in (opt["option_id"], opt["scheme_id"], opt["pipeline"]):
                return opt
        return None

    def _fetch_catalog(self) -> dict:
        config_state = self._recognition.fetch_config()
        negotiate_state = None
        negotiate_err = None
        try:
            negotiate_state = self._recognition.negotiate_audio()
        except ValueError as exc:
            negotiate_err = exc
        return build_audio_catalog(config_state, negotiate_state, negotiate_error=negotiate_err)

    def refresh_config(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            if self._config_thread is not None and self._config_thread.is_alive():
                return
            thread = threading.Thread(target=self._run_refresh_config, daemon=True, name="audio-rec-config")
            self._config_thread = thread
        thread.start()

    def _run_refresh_config(self) -> None:
        try:
            catalog = self._fetch_catalog()
            with self._lock:
                self._service_enabled = catalog["any_enabled"]
                self._service_reason = catalog["reason"]
                self._quota_text = catalog["quota_text"]
                self._options = catalog["options"]
                self._selected_option_id = self._pick_default_option(catalog["options"], self._selected_option_id)
                if self._status == "idle":
                    if not catalog["any_enabled"]:
                        self._feedback = catalog["reason"]
                    elif not self._feedback or "未开启" in self._feedback or "不可用" in self._feedback:
                        self._feedback = ""
                snap = self._snapshot_locked()
            if catalog["any_enabled"]:
                names = "、".join(o["name"] for o in catalog["options"] if o["effective_enabled"])
                print(f"[recognition] AI 音频识别已就绪：{names}（{catalog['quota_text']}）", flush=True)
            else:
                print(f"[recognition] AI 音频识别未就绪：{catalog['reason']}", flush=True)
            self._publish(snap)
        except Exception as exc:
            reason = self._recognition.format_error(exc)
            print(f"[recognition] AI 音频识别状态检查失败：{reason}", flush=True)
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
            if not is_tracked and pipeline not in ("audio_direct", "audio_asr_llm"):
                return
            self._pushed_tasks[req_id] = task
            if len(self._pushed_tasks) > 32:
                oldest = next(iter(self._pushed_tasks))
                self._pushed_tasks.pop(oldest, None)
            self._cond.notify_all()
            if req_id == self._request_id and self._status == "idle":
                parsed = extract_audio_result(task)
                self._apply_parsed_result_locked(parsed)
                snap = self._snapshot_locked()
            else:
                snap = None
        if snap is not None:
            self._publish(snap)

    def _apply_parsed_result_locked(self, parsed: dict) -> None:
        self._request_id = parsed["request_id"] or self._request_id
        self._public_id = parsed["public_id"] or self._public_id
        self._pipeline = parsed["pipeline"] or self._pipeline
        self._task_status = parsed["status"] or self._task_status
        self._summary = parsed["summary"]
        self._alarm_active = parsed["alarm_active"]
        self._alarm_text = parsed["alarm_text"]
        self._speech_status = parsed["speech_status"]
        self._speech_hint = parsed["speech_hint"]
        self._asr_status = parsed["asr_status"]
        self._segment_count = parsed["segment_count"]
        self._summary_status = parsed["summary_status"]
        self._labels = list(parsed["labels"])

    def _begin_locked(self, status: str, option_id: str, feedback: str) -> dict:
        self._status = status
        if option_id:
            self._selected_option_id = option_id
        self._mic_stop_requested = False
        self._mic_cancel_requested = False
        self._recording_sec = 0.0
        self._audio_info = ""
        self._request_id = ""
        self._public_id = ""
        self._pipeline = ""
        self._task_status = ""
        self._summary = ""
        self._alarm_active = False
        self._alarm_text = ""
        self._speech_status = ""
        self._speech_hint = ""
        self._asr_status = ""
        self._segment_count = 0
        self._summary_status = ""
        self._labels = []
        self._feedback = feedback
        return self._snapshot_locked()

    def _is_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown

    def _reset_on_shutdown(self) -> None:
        with self._lock:
            self._status = "idle"
            self._waiting_request_id = ""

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

    def submit_file_async(self, *, file_path: str, option_id: str = "", sample_rate: int = _SAMPLE_RATE, channels: int = _CHANNELS) -> bool:
        with self._lock:
            if self._shutdown:
                return False
            if self._status != "idle":
                print("[recognition] 当前已有 AI 音频识别任务正在进行，请稍候", flush=True)
                return False
            snap = self._begin_locked("preparing", option_id, "正在检查音频识别配置与文件格式…")
            worker = threading.Thread(
                target=self._run_file_worker,
                kwargs=dict(file_path=file_path, option_id=option_id, sample_rate=sample_rate, channels=channels),
                daemon=True,
                name="audio-recognition-file",
            )
            self._worker = worker
        self._publish(snap)
        worker.start()
        return True

    def submit_file_sync(self, *, file_path: str, option_id: str = "", sample_rate: int = _SAMPLE_RATE, channels: int = _CHANNELS) -> dict:
        with self._lock:
            if self._shutdown:
                raise ValueError("设备正在关闭，无法提交音频识别任务")
            if self._status != "idle":
                raise ValueError("当前已有 AI 音频识别任务正在进行，请稍候")
            snap = self._begin_locked("preparing", option_id, "正在检查音频识别配置与文件格式…")
        self._publish(snap)
        return self._execute_file_pipeline(
            file_path=file_path,
            option_id=option_id,
            sample_rate=sample_rate,
            channels=channels,
        )

    def _run_file_worker(self, **kwargs) -> None:
        try:
            self._execute_file_pipeline(**kwargs)
        except Exception:
            pass

    def _resolve_selected_option(self, option_id: str) -> tuple[dict, dict]:
        try:
            catalog = self._fetch_catalog()
        except Exception as exc:
            message = self._recognition.format_error(exc)
            self._fail_to_idle(message, service_enabled=False, service_reason=message)
            raise ValueError(message) from None

        with self._lock:
            self._service_enabled = catalog["any_enabled"]
            self._service_reason = catalog["reason"]
            self._quota_text = catalog["quota_text"]
            self._options = catalog["options"]
            snap = self._snapshot_locked()
        self._publish(snap)

        chosen = self._find_option(catalog["options"], option_id)
        if chosen is None:
            message = (
                f"所选音频识别方案不可用（{option_id}），请刷新方案列表后重选"
                if option_id else (catalog["reason"] or "设备尚未配置可用的 AI 音频识别方案")
            )
            self._fail_to_idle(message)
            raise ValueError(message)
        if not chosen["effective_enabled"]:
            message = chosen["reason"] or f"所选方案暂不可用：{chosen['name']}"
            self._fail_to_idle(message)
            raise ValueError(message)

        with self._lock:
            self._selected_option_id = chosen["option_id"]
        return catalog, chosen

    def _execute_file_pipeline(self, *, file_path: str, option_id: str = "", sample_rate: int = _SAMPLE_RATE, channels: int = _CHANNELS) -> dict:
        if not (file_path or "").strip():
            message = "请先选择要识别的本地音频文件"
            self._fail_to_idle(message)
            raise ValueError(message)

        catalog, chosen = self._resolve_selected_option(option_id)
        if self._is_shutdown():
            self._reset_on_shutdown()
            return {}

        try:
            prepared = prepare_audio_file_for_pipeline(
                file_path.strip(),
                chosen["pipeline"],
                chosen["limits"],
                pcm_sample_rate=sample_rate,
                pcm_channels=channels,
            )
        except Exception as exc:
            message = format_audio_prepare_error(exc)
            self._fail_to_idle(message)
            raise ValueError(message) from None

        return self._upload_and_wait(catalog["config_revision"], chosen, prepared)

    def start_mic_recording(self, *, option_id: str = "") -> bool:
        """Start interactive microphone capture; stop via stop_mic_and_submit()."""
        with self._lock:
            if self._shutdown:
                return False
            if self._status != "idle":
                print("[recognition] 当前已有 AI 音频识别任务正在进行，请稍候", flush=True)
                return False
            mic_ok, mic_reason = self._check_mic_support()
            self._mic_supported = mic_ok
            self._mic_reason = mic_reason
            if not mic_ok:
                self._feedback = mic_reason
                snap = self._snapshot_locked()
                self._publish(snap)
                print(f"[recognition] {mic_reason}", flush=True)
                return False
            snap = self._begin_locked("recording", option_id, "正在检查配置并启动麦克风录音…")
            worker = threading.Thread(
                target=self._run_mic_worker,
                kwargs=dict(option_id=option_id),
                daemon=True,
                name="audio-recognition-mic",
            )
            self._worker = worker
        self._publish(snap)
        worker.start()
        return True

    def stop_mic_and_submit(self) -> bool:
        with self._lock:
            if self._status != "recording":
                return False
            self._mic_stop_requested = True
            self._cond.notify_all()
        return True

    def cancel_mic(self) -> bool:
        with self._lock:
            if self._status != "recording":
                return False
            self._mic_cancel_requested = True
            self._cond.notify_all()
        return True

    def _run_mic_worker(self, *, option_id: str = "") -> None:
        try:
            catalog, chosen = self._resolve_selected_option(option_id)
        except Exception:
            return
        if self._is_shutdown():
            self._reset_on_shutdown()
            return

        if chosen["pipeline"] == "audio_direct":
            max_sec = int(chosen["limits"].get("max_audio_seconds") or AUDIO_DIRECT_MAX_SECONDS)
            max_bytes = int(chosen["limits"].get("max_file_bytes") or AUDIO_DIRECT_MAX_BYTES)
            max_pcm = max(0, min(max_bytes - _WAV_HEADER_BYTES, max_sec * _BYTES_PER_SECOND))
        else:
            max_bytes = int(chosen["limits"].get("wav_max_file_bytes") or AUDIO_ASR_MAX_BYTES)
            max_pcm = max(0, max_bytes - _WAV_HEADER_BYTES)

        lease = None
        cancel_event = None
        if self._acquire_lease is not None and self._release_lease is not None:
            try:
                lease, cancel_event = self._acquire_lease()
            except Exception as exc:
                self._fail_to_idle(format_audio_prepare_error(exc))
                return

        source = None
        pcm = bytearray()
        cancelled = False
        capture_error = None
        try:
            if self._open_mic_source is not None:
                source = self._open_mic_source()
            else:
                from audio_device import select_mic
                from recognition_capture import MicPcmSource
                source = MicPcmSource(device=select_mic())
            source.start()
            with self._lock:
                self._feedback = f"正在麦克风录音（{chosen['name']}），点击「停止并识别」上传…"
                snap = self._snapshot_locked()
            self._publish(snap)

            last_emit = time.monotonic()
            while True:
                with self._lock:
                    if self._shutdown or self._mic_cancel_requested or (cancel_event is not None and cancel_event.is_set()):
                        cancelled = True
                        break
                    if self._mic_stop_requested:
                        break
                chunk = source.read_chunk()
                if chunk:
                    aligned = len(chunk) - (len(chunk) % 2)
                    if aligned > 0:
                        if len(pcm) + aligned >= max_pcm:
                            take = max(0, max_pcm - len(pcm))
                            take -= take % 2
                            if take > 0:
                                pcm.extend(chunk[:take])
                            break
                        pcm.extend(chunk[:aligned])
                now = time.monotonic()
                if now - last_emit >= 0.15:
                    last_emit = now
                    with self._lock:
                        self._recording_sec = round(len(pcm) / _BYTES_PER_SECOND, 1)
                        snap = self._snapshot_locked()
                    self._publish(snap)
        except Exception as exc:
            capture_error = format_audio_prepare_error(exc)
        finally:
            if source is not None:
                try:
                    source.close()
                except Exception:
                    pass
            if lease is not None:
                try:
                    self._release_lease(lease)
                except Exception:
                    pass

        if capture_error is not None:
            self._fail_to_idle(capture_error)
            return
        if self._is_shutdown():
            self._reset_on_shutdown()
            return
        if cancelled:
            self._fail_to_idle("录音已取消，未上传")
            return

        try:
            prepared = prepare_pcm_for_pipeline(bytes(pcm), chosen["pipeline"], chosen["limits"])
        except Exception as exc:
            self._fail_to_idle(format_audio_prepare_error(exc))
            return

        try:
            self._upload_and_wait(catalog["config_revision"], chosen, prepared)
        except Exception:
            pass

    def _upload_and_wait(self, config_revision: int, chosen: dict, prepared: PreparedAudio) -> dict:
        if self._is_shutdown():
            self._reset_on_shutdown()
            return {}

        dur_part = f"{prepared.duration_sec:.1f}s · " if prepared.duration_sec > 0 else ""
        fmt_label = "Ogg Opus" if prepared.audio_format == "opus" else ("WAV" if prepared.filename.endswith(".wav") else "PCM")
        trans_note = "（已转码）" if prepared.transcoded else ""
        audio_info = f"{fmt_label}{trans_note} · {dur_part}{format_audio_size(prepared.size_bytes)}"

        with self._lock:
            self._status = "uploading"
            self._audio_info = audio_info
            self._pipeline = prepared.pipeline
            self._feedback = f"正在上传音频（{audio_info}）…"
            snap = self._snapshot_locked()
        self._publish(snap)

        try:
            accepted = self._recognition.upload_prepared_audio(
                config_revision,
                prepared,
                scheme_id=chosen["scheme_id"],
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
            self._feedback = f"已受理（任务号 {request_id}），等待 AI 音频识别结果…"
            snap = self._snapshot_locked()
        print(
            f"[recognition] AI 音频识别已受理：request_id={request_id}"
            + (f" public_id={public_id}" if public_id else "")
            + f" pipeline={prepared.pipeline} status={task_status}",
            flush=True,
        )
        self._publish(snap)

        final_task = accepted
        if task_status not in TERMINAL_TASK_STATUSES and request_id:
            final_task = self._wait_for_result(request_id, accepted)

        parsed = extract_audio_result(final_task)
        final_status = parsed["status"] or task_status
        if self._is_shutdown() and final_status not in TERMINAL_TASK_STATUSES:
            self._reset_on_shutdown()
            return final_task

        if final_status == "succeeded":
            feedback = "AI 音频识别完成"
        elif final_status == "partial_failed":
            feedback = "AI 音频识别部分完成（已保留逐字稿或部分结果）"
        elif final_status in ("failed", "cancelled", "discarded"):
            feedback = parsed["error_message"] or f"AI 音频识别未成功（status={final_status}）"
        elif final_status == "unknown":
            feedback = f"AI 音频识别结果未知，可稍后查询 recognize task {request_id}"
        else:
            feedback = f"等待结果超时，可稍后查询 recognize task {request_id}"

        with self._lock:
            self._status = "idle"
            self._waiting_request_id = ""
            self._apply_parsed_result_locked(parsed)
            self._feedback = feedback
            snap = self._snapshot_locked()
        print("[recognition] " + format_audio_result_text(parsed), flush=True)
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
                parsed_mid = extract_audio_result(current)
                with self._lock:
                    changed = (
                        status != self._task_status
                        or parsed_mid["asr_status"] != self._asr_status
                        or parsed_mid["summary_status"] != self._summary_status
                    )
                    if changed:
                        self._apply_parsed_result_locked(parsed_mid)
                        self._feedback = f"AI 音频识别处理中（{status}，任务号 {request_id}）…"
                        snap = self._snapshot_locked()
                    else:
                        snap = None
                if snap is not None:
                    self._publish(snap)
            poll_interval = min(3.0, poll_interval * 1.15)

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            self._mic_cancel_requested = True
            self._cond.notify_all()
            worker = self._worker
            cfg_thread = self._config_thread
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=5.0)
        if cfg_thread is not None and cfg_thread is not threading.current_thread():
            cfg_thread.join(timeout=2.0)
