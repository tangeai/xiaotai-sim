"""Windows recognition audio using the same sound-card adapters as calls."""
import desktop_sound
import sys
import io
import struct
import time


def _close(stream):
    if stream is not None:
        try:
            stream.stop()
        except Exception:
            pass  # A failed start may leave the stream already stopped.
        try:
            stream.close()
        except Exception:
            print("[recognition] 声卡释放失败，请退出模拟器后检查设备", flush=True)


def _resample(data, source_rate, target_rate, channels):
    if source_rate == target_rate:
        return data
    import numpy as np
    import soxr
    samples = np.frombuffer(data, dtype='int16')
    if channels > 1:
        samples = samples.reshape(-1, channels)
    return soxr.resample(samples, source_rate, target_rate, quality='HQ').astype('int16').tobytes()


def capture_pcm(cancelled, device=None):
    if sys.platform != "win32":
        raise ValueError("recognize record 仅支持 Windows 麦克风采集；其他平台请上传音频文件")
    from audio_device import open_input_stream
    if cancelled():
        raise ValueError("录音已取消，未上传")
    stream = None
    try:
        stream, rate = open_input_stream(device, target_rate=16000, channels=1, pkt_ms=20)
        if not 8000 <= rate <= 192000:
            raise ValueError("麦克风采样率不受支持")
        stream.start()
        print(f"[recognition] 开始录音10秒：麦克风设备={device}，声卡采样率={rate}Hz，上传PCM=16000Hz", flush=True)
        deadline = time.monotonic() + 15
        remaining = rate * 10
        data = bytearray()
        while remaining:
            if cancelled():
                raise ValueError("录音已取消，未上传")
            if time.monotonic() >= deadline:
                raise ValueError("麦克风采集超时，未上传")
            count = min(rate // 50, remaining)
            chunk, overflow = stream.read(count)
            chunk = desktop_sound.microphone_pcm(bytes(chunk))
            if overflow or len(chunk) != count * 2:
                raise ValueError("麦克风采集丢帧，未上传，请检查设备后重新触发")
            data.extend(chunk)
            remaining -= count
        if cancelled():
            raise ValueError("录音已取消，未上传")
        result = _resample(bytes(data), rate, 16000, 1)
        if len(result) != 320000:
            raise ValueError("录音长度不正确，未上传")
        return result
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"麦克风采集失败（设备={device}）：{str(exc)[:240]}") from None
    finally:
        _close(stream)


def _playback_wav_bytes(filename):
    # Some completed TTS downloads retain streaming length placeholders.
    # Normalize only known placeholder pairs; ordinary truncation remains an error.
    with open(filename, 'rb') as source:
        data = bytearray(source.read((10 << 20) + 1))
    if len(data) > 10 << 20 or len(data) < 44:
        raise ValueError('语音文件大小无效')
    if data[:4] != b'RIFF' or data[8:12] != b'WAVE':
        raise ValueError('语音文件不是 WAV')
    riff_size = struct.unpack_from('<I', data, 4)[0]
    offset = 12
    block_align = 0
    while offset + 8 <= len(data):
        size = struct.unpack_from('<I', data, offset + 4)[0]
        start = offset + 8
        if data[offset:offset + 4] == b'fmt ' and size >= 16 and start + 16 <= len(data):
            block_align = struct.unpack_from('<H', data, start + 12)[0]
        if data[offset:offset + 4] == b'data':
            if (riff_size, size) in ((2147483583, 2147483547), (0xffffffff, 0xffffffff)):
                struct.pack_into('<I', data, 4, len(data) - 8)
                struct.pack_into('<I', data, offset + 4, len(data) - start)
            elif riff_size != len(data) - 8 or size > len(data) - start:
                raise ValueError('语音文件不完整')
            actual_size = struct.unpack_from('<I', data, offset + 4)[0]
            if block_align not in (2, 4) or actual_size % block_align:
                raise ValueError('语音采样数据不完整')
            return io.BytesIO(data)
        if size > len(data) - start:
            raise ValueError('语音文件不完整')
        offset = start + size + size % 2
    raise ValueError('语音文件缺少音频数据')


def play_wav(filename, cancelled, device=None):
    import wave
    if sys.platform != 'win32':
        raise ValueError('自动播放仅支持 Windows')
    from audio_device import open_output_stream
    stream = None
    try:
        with wave.open(_playback_wav_bytes(filename), 'rb') as source:
            if source.getsampwidth() != 2 or source.getcomptype() != 'NONE' or source.getnchannels() not in (1, 2):
                raise ValueError('播放需要单/双声道 PCM16 WAV')
            rate, channels = source.getframerate(), source.getnchannels()
            frames = source.getnframes()
            if frames <= 0:
                raise ValueError('语音文件没有可播放的采样')
            if not 8000 <= rate <= 48000 or frames > rate * 180:
                raise ValueError('返回语音超过播放规格限制')
            data = source.readframes(frames)
            if len(data) != frames * channels * 2:
                raise ValueError('语音文件不完整')
        if cancelled():
            raise ValueError('播放已取消')
        stream, actual = open_output_stream(device, target_rate=rate, channels=channels, pkt_ms=20)
        data = _resample(data, rate, actual, channels)
        print(f'[recognition] 播放语音：扬声器设备={device}，音频={rate}Hz，声卡={actual}Hz', flush=True)
        stream.start()
        step = max(1, actual // 50) * channels * 2
        deadline = time.monotonic() + frames / rate + 10
        for offset in range(0, len(data), step):
            if cancelled():
                raise ValueError('播放已取消')
            if time.monotonic() >= deadline:
                raise ValueError('播放超时')
            stream.write(desktop_sound.speaker_pcm(data[offset:offset + step]))
        if cancelled():
            raise ValueError('播放已取消')
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f'语音播放失败（设备={device}）：{str(exc)[:240]}') from None
    finally:
        _close(stream)


class MicPcmSource:
    """Interactive microphone PCM source (16 kHz mono S16LE) with pause/resume."""

    def __init__(self, device=None, target_rate=16000, channels=1, pkt_ms=20):
        self.device = device
        self.target_rate = target_rate
        self.channels = channels
        self.pkt_ms = pkt_ms
        self._stream = None
        self._rate = target_rate
        self._resampler = None

    def open(self):
        from audio_device import open_input_stream
        stream, rate = open_input_stream(
            self.device, target_rate=self.target_rate,
            channels=self.channels, pkt_ms=self.pkt_ms,
        )
        if not 8000 <= rate <= 192000:
            _close(stream)
            raise ValueError("麦克风采样率不受支持")
        self._stream = stream
        self._rate = rate
        self._resampler = None
        if rate != self.target_rate:
            try:
                import soxr
                self._resampler = soxr.ResampleStream(
                    rate, self.target_rate, num_channels=self.channels, dtype="int16"
                )
            except Exception:
                self._resampler = None

    def start(self):
        if self._stream is None:
            self.open()
        self._stream.start()

    def stop(self):
        if self._stream is not None:
            try:
                self._stream.stop()
            except Exception:
                pass

    def read_chunk(self):
        if self._stream is None:
            return b""
        count = max(1, self._rate * self.pkt_ms // 1000)
        chunk, _overflow = self._stream.read(count)
        pcm = desktop_sound.microphone_pcm(bytes(chunk))
        if self._rate == self.target_rate:
            return pcm
        if self._resampler is not None:
            import numpy as np
            samples = np.frombuffer(pcm, dtype="int16")
            if self.channels > 1:
                samples = samples.reshape(-1, self.channels)
            out = self._resampler.resample_chunk(samples, last=False)
            return out.astype("int16").tobytes()
        return _resample(pcm, self._rate, self.target_rate, self.channels)

    def close(self):
        stream = self._stream
        self._stream = None
        self._resampler = None
        _close(stream)


def _resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int, channels: int = 1) -> bytes:
    if not pcm or src_rate == dst_rate:
        return pcm
    from audio_resampler import AudioResampler
    resampler = AudioResampler(src_rate, dst_rate, channels=channels)
    try:
        return resampler.process(pcm)
    finally:
        resampler.close()


class FilePcmSource:
    """Simulated real-time PCM source backed by a local audio file (--file-media)."""

    def __init__(self, audio_file, audio_format="alaw_8khz", target_rate=16000, channels=1, pkt_ms=20):
        self.audio_file = audio_file
        self.audio_format = (audio_format or "alaw_8khz").lower()
        self.target_rate = target_rate
        self.channels = channels
        self.pkt_ms = pkt_ms
        self._pcm = b""
        self._offset = 0
        self._next_time = 0.0
        self._chunk_bytes = max(1, target_rate * pkt_ms // 1000) * channels * 2

    def open(self):
        import audioop
        import wave
        from pathlib import Path
        from alaw import alaw_decode

        if not self.audio_file:
            self._pcm = bytes(self.target_rate * self.channels * 2)
            return
        path = Path(self.audio_file)
        if not path.is_file():
            raise ValueError(f"模拟音频文件不存在：{self.audio_file}")
        raw = path.read_bytes()
        if path.suffix.lower() == ".wav" or raw[:4] == b"RIFF":
            with wave.open(io.BytesIO(raw), "rb") as wav_in:
                src_rate = wav_in.getframerate()
                src_channels = wav_in.getnchannels()
                pcm = wav_in.readframes(wav_in.getnframes())
            if src_channels == 2:
                pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
            if src_rate != self.target_rate:
                pcm = _resample_pcm16(pcm, src_rate, self.target_rate, channels=1)
            self._pcm = pcm or bytes(self._chunk_bytes)
        elif "alaw" in self.audio_format or path.suffix.lower() in (".g711a", ".alaw"):
            src_rate = 16000 if "16k" in self.audio_format else 8000
            pcm = alaw_decode(raw)
            if src_rate != self.target_rate:
                pcm = _resample_pcm16(pcm, src_rate, self.target_rate, channels=1)
            self._pcm = pcm or bytes(self._chunk_bytes)
        elif "pcm" in self.audio_format or path.suffix.lower() == ".pcm":
            src_rate = 8000 if "8k" in self.audio_format else 16000
            pcm = raw[: len(raw) - (len(raw) % 2)]
            if src_rate != self.target_rate:
                pcm = _resample_pcm16(pcm, src_rate, self.target_rate, channels=1)
            self._pcm = pcm or bytes(self._chunk_bytes)
        else:
            self._pcm = bytes(self.target_rate * self.channels * 2)
        self._offset = 0

    def start(self):
        if not self._pcm:
            self.open()
        self._next_time = time.monotonic()

    def stop(self):
        self._next_time = 0.0

    def read_chunk(self):
        if not self._pcm:
            return b""
        now = time.monotonic()
        if self._next_time > now:
            time.sleep(min(self._next_time - now, self.pkt_ms / 1000.0))
        self._next_time = max(self._next_time, time.monotonic()) + self.pkt_ms / 1000.0
        needed = self._chunk_bytes
        out = bytearray()
        total = len(self._pcm)
        while len(out) < needed:
            take = min(needed - len(out), total - self._offset)
            out.extend(self._pcm[self._offset:self._offset + take])
            self._offset = (self._offset + take) % total
        return desktop_sound.microphone_pcm(bytes(out))

    def close(self):
        self._pcm = b""
        self._offset = 0
        self._next_time = 0.0
