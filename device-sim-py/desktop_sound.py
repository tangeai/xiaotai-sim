"""Process-wide PCM gain shared by local microphone and speaker paths."""

import audioop
import wave

muted = False
volume = 100


def microphone_pcm(data):
    return bytes(len(data)) if muted else data


def speaker_pcm(data):
    return data if volume == 100 else audioop.mul(data, 2, volume / 100)


def play_binding(pcm, device, cancelled):
    """Play one announcement on the selected output, including native-rate devices."""
    _play_pcm(pcm, 8000, device, cancelled)


def play_ringtone(path, device, cancelled, volume_percent):
    with wave.open(str(path), "rb") as source:
        rate = source.getframerate()
        pcm = source.readframes(source.getnframes())
    _play_pcm(pcm, rate, device, cancelled, volume_percent)


def _resolve_playback_device(device):
    """Resolve a speaker key/index/None into a PortAudio output index for this process."""
    if device is None or device == "":
        return None
    if isinstance(device, int):
        return device
    from media_devices import resolve_audio_output_index
    return resolve_audio_output_index(device, refresh_on_miss=True)


def _play_pcm(pcm, source_rate, device, cancelled, volume_percent=None):
    from audio_device import open_output_stream
    from recognition_capture import _resample
    if cancelled.is_set():
        return
    resolved = _resolve_playback_device(device)
    stream, rate = open_output_stream(resolved, target_rate=source_rate, channels=1)
    try:
        data = _resample(pcm, source_rate, rate, 1)
        step = max(1, rate // 50) * 2
        with stream:
            while not cancelled.is_set():
                for start in range(0, len(data), step):
                    if cancelled.is_set():
                        stream.abort()
                        return
                    frame = data[start:start + step]
                    if volume_percent is not None:
                        frame = audioop.mul(frame, 2, volume_percent() / 100)
                    stream.write(frame)
                if volume_percent is None or cancelled.wait(0.35):
                    break
    finally:
        stream.close()
