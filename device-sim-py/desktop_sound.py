"""Process-wide PCM gain shared by local microphone and speaker paths."""

import audioop

muted = False
volume = 100


def microphone_pcm(data):
    return bytes(len(data)) if muted else data


def speaker_pcm(data):
    return data if volume == 100 else audioop.mul(data, 2, volume / 100)


def play_binding(pcm, device, cancelled):
    """Play one announcement on the selected output, including native-rate devices."""
    from audio_device import open_output_stream
    from recognition_capture import _resample
    if cancelled.is_set():
        return
    stream, rate = open_output_stream(device, target_rate=8000, channels=1)
    try:
        data = _resample(pcm, 8000, rate, 1)
        step = max(1, rate // 50) * 2
        with stream:
            for start in range(0, len(data), step):
                if cancelled.is_set():
                    break
                stream.write(data[start:start + step])
    finally:
        stream.close()
