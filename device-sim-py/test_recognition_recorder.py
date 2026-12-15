"""Unit tests for the interactive AI voice recorder (RecognitionRecorder)."""

import io
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

from audio_recognition import AudioRecognition, MAX_UPLOAD_BYTES
from recognition_capture import FilePcmSource, MicPcmSource
from recognition_recorder import (
    BYTES_PER_SECOND,
    RecognitionRecorder,
    WAV_HEADER_BYTES,
)


class _FakeAudioSource:
    def __init__(self, chunk: bytes, *, delay: float = 0.002):
        self.chunk = chunk
        self.delay = delay
        self.starts = 0
        self.stops = 0
        self.closed = False
        self.reads = 0

    def start(self):
        self.starts += 1

    def stop(self):
        self.stops += 1

    def read_chunk(self):
        self.reads += 1
        if self.delay:
            time.sleep(self.delay)
        return self.chunk

    def close(self):
        self.closed = True


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


class RecognitionRecorderTests(unittest.TestCase):
    def _make_recorder(self, config, source, *, upload_result=None, acquire_error=None):
        client = AudioRecognition("http://localhost:9006", "token", ".")
        client.fetch_config = MagicMock(return_value=config)
        client.upload_pcm = MagicMock(
            return_value=upload_result if upload_result is not None else {"request_id": "sim_req1", "status": "queued"}
        )
        cancel_event = threading.Event()
        released = []

        def acquire():
            if acquire_error is not None:
                raise acquire_error
            return ("lease-1", cancel_event)

        def release(lease):
            released.append(lease)

        states = []
        recorder = RecognitionRecorder(
            client, acquire, release, lambda: source, on_state=states.append
        )
        self.addCleanup(recorder.shutdown)
        return recorder, client, states, released, cancel_event

    def test_service_disabled_prevents_start(self):
        config = {
            "effective_enabled": False,
            "policy": {"enabled": False, "allowed": True, "schemes": []},
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 180},
        }
        source = _FakeAudioSource(b"\x01\x02" * 320)
        acquire = MagicMock()
        client = AudioRecognition("http://localhost:9006", "token", ".")
        client.fetch_config = MagicMock(return_value=config)
        client.upload_pcm = MagicMock()
        states = []
        recorder = RecognitionRecorder(
            client, acquire, MagicMock(), lambda: source, on_state=states.append
        )
        self.addCleanup(recorder.shutdown)

        self.assertTrue(recorder.start())
        _wait_until(lambda: recorder.snapshot()["status"] == "idle" and recorder.snapshot()["service_enabled"] is False)

        snap = recorder.snapshot()
        self.assertFalse(snap["service_enabled"])
        self.assertIn("开关未开启", snap["service_reason"])
        acquire.assert_not_called()
        self.assertEqual(source.starts, 0)
        client.upload_pcm.assert_not_called()

    def test_start_pause_resume_stop_uploads_audio(self):
        config = {
            "effective_enabled": True,
            "policy": {"enabled": True, "allowed": True, "revision": 4, "schemes": [{"scheme_id": "s1"}]},
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 180},
        }
        # 8000 bytes per chunk (0.25s) -> reaches >= 1s quickly
        source = _FakeAudioSource(b"\x10\x20" * 4000, delay=0.005)
        recorder, client, states, released, _ = self._make_recorder(config, source)

        self.assertTrue(recorder.start())
        _wait_until(lambda: recorder.snapshot()["status"] == "recording" and source.reads >= 3)

        self.assertTrue(recorder.pause())
        _wait_until(lambda: recorder.snapshot()["status"] == "paused" and source.stops >= 1)
        reads_at_pause = source.reads
        time.sleep(0.05)
        self.assertEqual(source.reads, reads_at_pause, "paused recorder must not read more frames")

        self.assertTrue(recorder.resume())
        _wait_until(lambda: recorder.snapshot()["status"] == "recording" and source.reads > reads_at_pause + 2)

        self.assertTrue(recorder.stop())
        _wait_until(lambda: recorder.snapshot()["status"] == "idle" and client.upload_pcm.called)

        self.assertTrue(source.closed)
        self.assertEqual(released, ["lease-1"])
        client.upload_pcm.assert_called_once()
        uploaded_pcm = client.upload_pcm.call_args.args[1]
        self.assertGreaterEqual(len(uploaded_pcm), BYTES_PER_SECOND)
        self.assertEqual(recorder.snapshot()["last_request_id"], "sim_req1")
        self.assertFalse(recorder.snapshot()["auto_stopped"])

    def test_stop_while_paused_uploads_accumulated_audio(self):
        config = {
            "effective_enabled": True,
            "policy": {"enabled": True, "allowed": True, "revision": 2, "schemes": [{"scheme_id": "s1"}]},
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 180},
        }
        source = _FakeAudioSource(b"\x05\x06" * 8000, delay=0.002)  # 16000 bytes/chunk
        recorder, client, _, released, _ = self._make_recorder(config, source)

        recorder.start()
        _wait_until(lambda: recorder.snapshot()["status"] == "recording" and source.reads >= 3)
        recorder.pause()
        _wait_until(lambda: recorder.snapshot()["status"] == "paused" and source.stops >= 1)

        recorder.stop()
        _wait_until(lambda: recorder.snapshot()["status"] == "idle" and client.upload_pcm.called)
        self.assertEqual(released, ["lease-1"])
        self.assertGreaterEqual(len(client.upload_pcm.call_args.args[1]), BYTES_PER_SECOND)

    def test_auto_stops_and_uploads_at_5mb_limit(self):
        # Even if server allows 10 MiB, client caps strictly at 5 MiB (5 << 20).
        config = {
            "effective_enabled": True,
            "policy": {"enabled": True, "allowed": True, "revision": 5, "schemes": [{"scheme_id": "s1"}]},
            "upload_limits": {"max_file_bytes": 10 << 20, "max_audio_seconds": 300},
        }
        # Large chunk so 5 MiB fills in ~11 iterations without sleeping.
        chunk = b"\x01\x02" * (256 * 1024)  # 512 KiB per chunk
        source = _FakeAudioSource(chunk, delay=0.0)
        recorder, client, _, released, _ = self._make_recorder(config, source)

        recorder.start()
        _wait_until(lambda: recorder.snapshot()["status"] == "idle" and client.upload_pcm.called)

        uploaded_pcm = client.upload_pcm.call_args.args[1]
        expected_max_pcm = MAX_UPLOAD_BYTES - WAV_HEADER_BYTES
        self.assertEqual(len(uploaded_pcm), expected_max_pcm)
        self.assertEqual(len(uploaded_pcm) + WAV_HEADER_BYTES, MAX_UPLOAD_BYTES)
        self.assertTrue(recorder.snapshot()["auto_stopped"])
        self.assertEqual(released, ["lease-1"])
        self.assertTrue(source.closed)

    def test_short_recording_under_one_second_is_not_uploaded(self):
        config = {
            "effective_enabled": True,
            "policy": {"enabled": True, "allowed": True, "revision": 1, "schemes": [{"scheme_id": "s1"}]},
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 180},
        }
        source = _FakeAudioSource(b"\x00\x01" * 160, delay=0.02)  # 320 bytes per chunk
        recorder, client, _, released, _ = self._make_recorder(config, source)

        recorder.start()
        _wait_until(lambda: recorder.snapshot()["status"] == "recording")
        recorder.stop()
        _wait_until(lambda: recorder.snapshot()["status"] == "idle" and released)

        client.upload_pcm.assert_not_called()
        self.assertIn("不足 1 秒", recorder.snapshot()["feedback"])

    def test_cancel_discards_without_upload(self):
        config = {
            "effective_enabled": True,
            "policy": {"enabled": True, "allowed": True, "revision": 1, "schemes": [{"scheme_id": "s1"}]},
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 180},
        }
        source = _FakeAudioSource(b"\x01\x02" * 8000, delay=0.005)
        recorder, client, _, released, _ = self._make_recorder(config, source)

        recorder.start()
        _wait_until(lambda: recorder.snapshot()["status"] == "recording" and source.reads >= 3)
        recorder.cancel()
        _wait_until(lambda: recorder.snapshot()["status"] == "idle" and released)

        client.upload_pcm.assert_not_called()
        self.assertIn("取消", recorder.snapshot()["feedback"])

    def test_upload_data_allows_over_60s_within_5mb_when_server_allows(self):
        client = AudioRecognition("http://localhost:9006", "token", ".")
        state = {
            "effective_enabled": True,
            "policy": {"revision": 9},
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 180},
        }
        # 120 seconds of 16 kHz mono S16LE = 3,840,000 bytes (< 5 MiB)
        pcm = b"\x00\x01" * (16000 * 120)
        with patch.object(client, "_json", return_value={"request_id": "sim_long", "status": "queued"}) as req:
            result = client.upload_pcm(state, pcm)
        self.assertEqual(result["request_id"], "sim_long")
        req.assert_called_once()

    def test_command_delegates_recorder_actions(self):
        recorder = MagicMock()
        client = AudioRecognition("http://localhost:9006", "token", ".", recorder=recorder)
        client.command("start")
        client.command("pause")
        client.command("resume")
        client.command("stop")
        client.command("cancel")
        client.command("state")
        recorder.start.assert_called_once()
        recorder.pause.assert_called_once()
        recorder.resume.assert_called_once()
        recorder.stop.assert_called_once()
        recorder.cancel.assert_called_once()
        recorder.refresh_config.assert_called_once()

    def test_mic_pcm_source_start_stop_read_close(self):
        stream = MagicMock()
        stream.read.return_value = (b"\x01\x02" * 320, False)
        with patch("audio_device.open_input_stream", return_value=(stream, 16000)) as opener:
            src = MicPcmSource(device=2)
            src.start()
            chunk = src.read_chunk()
            src.stop()
            src.close()
        opener.assert_called_once_with(2, target_rate=16000, channels=1, pkt_ms=20)
        self.assertEqual(len(chunk), 640)
        stream.start.assert_called_once()
        self.assertGreaterEqual(stream.stop.call_count, 1)
        stream.close.assert_called_once()

    def test_file_pcm_source_reads_wav(self):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav_out:
            wav_out.setnchannels(1)
            wav_out.setsampwidth(2)
            wav_out.setframerate(16000)
            wav_out.writeframes(b"\x03\x04" * 1600)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.wav"
            path.write_bytes(buf.getvalue())
            src = FilePcmSource(str(path), pkt_ms=20)
            src.start()
            chunk = src.read_chunk()
            src.stop()
            src.close()
        self.assertEqual(len(chunk), 640)

    def test_audio_asr_llm_pipeline_enabled_when_top_level_effective_enabled_is_false(self):
        config = {
            "effective_enabled": False,
            "policy": {
                "enabled": True,
                "allowed": True,
                "revision": 1,
                "schemes": [{"scheme_id": "1b827ad6c034214c8bcac1cd9bd4b84c", "scheme_version": 1}],
            },
            "schemes": [{
                "scheme_id": "1b827ad6c034214c8bcac1cd9bd4b84c",
                "scheme_version": 1,
                "name": "AI 会议纪要",
                "pipeline": "audio_asr_llm",
                "enabled": True,
            }],
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 60},
            "pipelines": {
                "audio_asr_llm": {
                    "effective_enabled": True,
                    "schemes": [{"scheme_id": "1b827ad6c034214c8bcac1cd9bd4b84c", "scheme_version": 1, "name": "AI 会议纪要"}],
                    "accepted": [
                        {"codec": "opus", "container": "ogg", "sample_rate_hz": 16000, "channels": 1, "max_file_bytes": 8388608},
                        {"codec": "pcm_s16le", "container": "wav", "sample_rate_hz": 16000, "channels": 1, "max_file_bytes": 25165824},
                    ],
                },
                "audio_direct": {"effective_enabled": False, "schemes": []},
            },
        }
        client = AudioRecognition("http://localhost:9006", "token", ".")
        client.fetch_config = MagicMock(return_value=config)
        cancel_event = threading.Event()
        chunk = b"\x01\x02" * (256 * 1024)  # 512 KiB
        source = _FakeAudioSource(chunk, delay=0.0)
        recorder = RecognitionRecorder(
            client,
            lambda: ("lease-asr", cancel_event),
            lambda _lease: None,
            lambda: source,
        )
        self.addCleanup(recorder.shutdown)

        with patch.object(recorder, "_open_opus_encoder", side_effect=RuntimeError("no opus")), \
                patch.object(client, "_json", return_value={"request_id": "sim_asr1", "status": "queued"}) as req:
            recorder.start()
            _wait_until(lambda: recorder.snapshot()["status"] == "idle" and req.called)

        kwargs = req.call_args.kwargs
        self.assertEqual(kwargs["data"]["scheme_id"], "1b827ad6c034214c8bcac1cd9bd4b84c")
        self.assertEqual(kwargs["data"]["audio_format"], "pcm_s16le")
        self.assertEqual(kwargs["data"]["container"], "wav")
        self.assertEqual(kwargs["data"]["sample_rate"], "16000")
        self.assertEqual(kwargs["data"]["channels"], "1")
        self.assertEqual(kwargs["files"]["files"][0], "audio.wav")
        uploaded_wav = kwargs["files"]["files"][1]
        self.assertEqual(uploaded_wav[:4], b"RIFF")
        self.assertEqual(len(uploaded_wav), MAX_UPLOAD_BYTES)
        self.assertTrue(recorder.snapshot()["auto_stopped"])

    def test_audio_asr_llm_prefers_ogg_opus_and_auto_stops_within_limit(self):
        from opus_recording import OggOpusBuffer

        max_ogg = 8192
        config = {
            "effective_enabled": False,
            "policy": {
                "enabled": True,
                "allowed": True,
                "revision": 3,
                "schemes": [{"scheme_id": "1b827ad6c034214c8bcac1cd9bd4b84c", "scheme_version": 1}],
            },
            "schemes": [{
                "scheme_id": "1b827ad6c034214c8bcac1cd9bd4b84c",
                "scheme_version": 1,
                "name": "AI 会议纪要",
                "pipeline": "audio_asr_llm",
                "enabled": True,
            }],
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 60},
            "pipelines": {
                "audio_asr_llm": {
                    "effective_enabled": True,
                    "schemes": [{"scheme_id": "1b827ad6c034214c8bcac1cd9bd4b84c", "scheme_version": 1, "name": "AI 会议纪要"}],
                    "accepted": [
                        {"codec": "opus", "container": "ogg", "sample_rate_hz": 16000, "channels": 1, "max_file_bytes": max_ogg},
                        {"codec": "pcm_s16le", "container": "wav", "sample_rate_hz": 16000, "channels": 1, "max_file_bytes": 25165824},
                    ],
                },
                "audio_direct": {"effective_enabled": False, "schemes": []},
            },
        }

        class _FakeOpusCodec:
            def encode(self, pcm):
                self.closed = False
                # Valid 20ms mono Opus TOC byte (config=8 -> 20ms SILK WB, mono) + 59 bytes payload
                return b"\x40" + b"\xab" * 59

            def close(self):
                self.closed = True

        client = AudioRecognition("http://localhost:9006", "token", ".")
        client.fetch_config = MagicMock(return_value=config)
        cancel_event = threading.Event()
        source = _FakeAudioSource(b"\x01\x02" * 320, delay=0.0)  # 640 bytes = 20ms
        recorder = RecognitionRecorder(
            client,
            lambda: ("lease-opus", cancel_event),
            lambda _lease: None,
            lambda: source,
        )
        self.addCleanup(recorder.shutdown)

        fake_codec = _FakeOpusCodec()
        with patch.object(recorder, "_open_opus_encoder", return_value=(fake_codec, OggOpusBuffer(16000))), \
                patch.object(client, "_json", return_value={"request_id": "sim_opus1", "status": "queued"}) as req:
            recorder.start()
            _wait_until(lambda: recorder.snapshot()["status"] == "idle" and req.called)

        kwargs = req.call_args.kwargs
        self.assertEqual(kwargs["data"]["scheme_id"], "1b827ad6c034214c8bcac1cd9bd4b84c")
        self.assertEqual(kwargs["data"]["audio_format"], "opus")
        self.assertEqual(kwargs["data"]["container"], "ogg")
        self.assertEqual(kwargs["data"]["sample_rate"], "16000")
        self.assertEqual(kwargs["data"]["channels"], "1")
        self.assertEqual(kwargs["files"]["files"][0], "audio.ogg")
        self.assertEqual(kwargs["files"]["files"][2], "audio/ogg")
        ogg_bytes = kwargs["files"]["files"][1]
        self.assertEqual(ogg_bytes[:4], b"OggS")
        self.assertIn(b"OpusHead", ogg_bytes[:64])
        self.assertIn(b"OpusTags", ogg_bytes[:128])
        self.assertLessEqual(len(ogg_bytes), max_ogg)
        self.assertTrue(recorder.snapshot()["auto_stopped"])
        self.assertTrue(fake_codec.closed)

    def test_capture_runtime_error_reports_capture_failure_and_releases_lease(self):
        config = {
            "effective_enabled": True,
            "policy": {"enabled": True, "allowed": True, "revision": 1, "schemes": [{"scheme_id": "s1"}]},
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 180},
        }
        source = _FakeAudioSource(b"\x00\x00")
        source.start = MagicMock(side_effect=RuntimeError("PortAudio device busy"))
        recorder, client, _, released, _ = self._make_recorder(config, source)

        recorder.start()
        _wait_until(lambda: recorder.snapshot()["status"] == "idle" and released)
        self.assertIn("录音采集失败", recorder.snapshot()["feedback"])
        self.assertIn("PortAudio device busy", recorder.snapshot()["feedback"])
        client.upload_pcm.assert_not_called()

    def test_on_state_callback_can_call_snapshot_on_resume_without_deadlock(self):
        config = {
            "effective_enabled": True,
            "policy": {"enabled": True, "allowed": True, "revision": 1, "schemes": [{"scheme_id": "s1"}]},
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 180},
        }
        source = _FakeAudioSource(b"\x01\x02" * 4000, delay=0.005)
        client = AudioRecognition("http://localhost:9006", "token", ".")
        client.fetch_config = MagicMock(return_value=config)
        client.upload_pcm = MagicMock(return_value={"request_id": "sim_1"})
        cancel_event = threading.Event()
        recorder_ref = []

        def on_state(_snap):
            if recorder_ref:
                recorder_ref[0].snapshot()

        recorder = RecognitionRecorder(
            client, lambda: ("lease", cancel_event), lambda _l: None, lambda: source, on_state=on_state
        )
        recorder_ref.append(recorder)
        self.addCleanup(recorder.shutdown)

        recorder.start()
        _wait_until(lambda: recorder.snapshot()["status"] == "recording")
        recorder.pause()
        _wait_until(lambda: recorder.snapshot()["status"] == "paused")
        self.assertTrue(recorder.start())  # resume via start() must not deadlock
        recorder.cancel()
        _wait_until(lambda: recorder.snapshot()["status"] == "idle")

    def test_asr_llm_unavailable_reason_distinguishes_audio_quota_and_storage(self):
        base = {
            "effective_enabled": False,
            "policy": {"enabled": True, "allowed": True, "monthly_audio_seconds": 3600,
                       "schemes": [{"scheme_id": "m1", "scheme_version": 1}]},
            "schemes": [{"scheme_id": "m1", "scheme_version": 1, "pipeline": "audio_asr_llm", "enabled": True}],
            "usage": {"audio_seconds": 0},
            "pipelines": {"audio_asr_llm": {"effective_enabled": False}, "audio_direct": {"effective_enabled": False}},
        }
        with self.assertRaisesRegex(ValueError, "私有对象存储"):
            AudioRecognition.require_recorder_available(base)
        base["usage"]["audio_seconds"] = 3600
        with self.assertRaisesRegex(ValueError, "会议录音时长额度"):
            AudioRecognition.require_recorder_available(base)

    def test_waveform_levels_track_pcm_amplitude_and_freeze_on_pause(self):
        import struct
        from recognition_recorder import _chunk_level

        quiet_noise = struct.pack("<h", 300) * 640
        self.assertEqual(_chunk_level(quiet_noise), 0.0)

        config = {
            "effective_enabled": True,
            "policy": {"enabled": True, "allowed": True, "revision": 1, "schemes": [{"scheme_id": "s1"}]},
            "upload_limits": {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 180},
        }
        loud_chunk = struct.pack("<h", 6000) * 640
        source = _FakeAudioSource(loud_chunk, delay=0.01)
        recorder, _, _, _, _ = self._make_recorder(config, source)

        recorder.start()
        _wait_until(lambda: len(recorder.snapshot()["levels"]) >= 2)
        levels = recorder.snapshot()["levels"]
        self.assertTrue(all(0.5 < lv <= 1.0 for lv in levels))

        recorder.pause()
        _wait_until(lambda: recorder.snapshot()["status"] == "paused" and source.stops >= 1)
        paused_levels = list(recorder.snapshot()["levels"])
        time.sleep(0.12)
        self.assertEqual(recorder.snapshot()["levels"], paused_levels)

        recorder.cancel()
        _wait_until(lambda: recorder.snapshot()["status"] == "idle")


if __name__ == "__main__":
    unittest.main()
