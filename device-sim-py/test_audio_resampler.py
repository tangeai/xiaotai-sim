"""Unit tests for low-latency anti-aliasing AudioResampler."""
import audioop
import unittest

import numpy as np

from audio_resampler import AudioResampler, HAS_AV


def _measure_stopband_db(resampler: AudioResampler, tone_hz: float, pkt_ms: int = 20) -> float:
    sr = resampler.src_rate
    dr = resampler.dst_rate
    t = np.arange(sr, dtype=np.float64) / sr
    sig = (np.sin(2.0 * np.pi * tone_hz * t) * 20000.0).astype(np.int16)
    step = sr * pkt_ms // 1000
    outs = [np.frombuffer(resampler.process(sig[i:i + step].tobytes()), dtype=np.int16)
            for i in range(0, sr, step)]
    y = np.concatenate(outs).astype(np.float64)
    y = y[dr // 10 : -dr // 10]
    in_rms = float(np.sqrt(np.mean(sig.astype(np.float64) ** 2)))
    out_rms = float(np.sqrt(np.mean(y ** 2)))
    return 20.0 * np.log10(max(out_rms, 1e-12) / in_rms)


def _measure_imaging_db(
    resampler: AudioResampler, tone_hz: float, above_hz: float, pkt_ms: int = 20
) -> float:
    sr = resampler.src_rate
    dr = resampler.dst_rate
    t = np.arange(sr, dtype=np.float64) / sr
    sig = (np.sin(2.0 * np.pi * tone_hz * t) * 20000.0).astype(np.int16)
    step = sr * pkt_ms // 1000
    outs = [np.frombuffer(resampler.process(sig[i:i + step].tobytes()), dtype=np.int16)
            for i in range(0, sr, step)]
    y = np.concatenate(outs).astype(np.float64)
    y = y[dr // 10 : -dr // 10]
    win = np.hanning(len(y))
    spec = np.abs(np.fft.rfft(y * win))
    freqs = np.fft.rfftfreq(len(y), 1.0 / dr)
    sig_energy = float(np.sqrt(np.sum(spec[(freqs >= tone_hz - 200) & (freqs <= tone_hz + 200)] ** 2)))
    img_energy = float(np.sqrt(np.sum(spec[freqs >= above_hz] ** 2)))
    return 20.0 * np.log10(max(img_energy, 1e-12) / max(sig_energy, 1e-12))


class AudioResamplerTests(unittest.TestCase):
    def _backends(self):
        return ("av", "numpy") if HAS_AV else ("numpy",)

    def test_stopband_attenuation_48k_to_16k_and_16k_to_8k_far_exceeds_ratecv(self):
        # Baseline: audioop.ratecv has ~0 dB stopband rejection at 10 kHz (48k->16k).
        t48 = np.arange(48000, dtype=np.float64) / 48000.0
        tone_10k = (np.sin(2.0 * np.pi * 10000.0 * t48) * 20000.0).astype(np.int16)
        ratecv_out, _ = audioop.ratecv(tone_10k.tobytes(), 2, 1, 48000, 16000, None)
        ratecv_y = np.frombuffer(ratecv_out, dtype=np.int16).astype(np.float64)[1600:-1600]
        ratecv_db = 20.0 * np.log10(
            max(float(np.sqrt(np.mean(ratecv_y ** 2))), 1e-12)
            / float(np.sqrt(np.mean(tone_10k.astype(np.float64) ** 2)))
        )
        self.assertGreater(ratecv_db, -6.0)

        for backend in self._backends():
            with self.subTest(backend=backend):
                r48_16 = AudioResampler(48000, 16000, 1, backend=backend)
                db_48_16 = _measure_stopband_db(r48_16, 10000.0)
                self.assertLess(db_48_16, -70.0)

                r16_8 = AudioResampler(16000, 8000, 1, backend=backend)
                db_16_8 = _measure_stopband_db(r16_8, 5500.0)
                self.assertLess(db_16_8, -70.0)

                r48_8 = AudioResampler(48000, 8000, 1, backend=backend)
                db_48_8 = _measure_stopband_db(r48_8, 5500.0)
                self.assertLess(db_48_8, -70.0)

                r44_16 = AudioResampler(44100, 16000, 1, backend=backend)
                db_44_16 = _measure_stopband_db(r44_16, 10000.0)
                self.assertLess(db_44_16, -70.0)

    def test_upsampling_8k_to_48k_imaging_rejection_exceeds_70db(self):
        for backend in self._backends():
            with self.subTest(backend=backend):
                r = AudioResampler(8000, 48000, 1, backend=backend)
                img_db = _measure_imaging_db(r, tone_hz=3200.0, above_hz=4200.0)
                self.assertLess(img_db, -70.0)

    def test_passband_1khz_amplitude_is_preserved(self):
        for backend in self._backends():
            for sr, dr in ((48000, 16000), (16000, 8000), (8000, 48000)):
                with self.subTest(backend=backend, rates=(sr, dr)):
                    r = AudioResampler(sr, dr, 1, backend=backend)
                    gain_db = _measure_stopband_db(r, 1000.0)
                    self.assertGreater(gain_db, -0.6)
                    self.assertLess(gain_db, 0.6)

    def test_emits_exact_samples_from_first_frame_with_low_latency(self):
        pairs = [
            (48000, 16000),
            (16000, 48000),
            (8000, 48000),
            (48000, 8000),
            (16000, 8000),
            (8000, 16000),
            (44100, 16000),
            (16000, 44100),
        ]
        for backend in self._backends():
            for sr, dr in pairs:
                for pkt_ms in (10, 20):
                    with self.subTest(backend=backend, rates=(sr, dr), pkt_ms=pkt_ms):
                        r = AudioResampler(sr, dr, 1, backend=backend)
                        self.assertLessEqual(r.latency_ms, 2.5)
                        in_samples = sr * pkt_ms // 1000
                        expected_out = dr * pkt_ms // 1000
                        chunk = bytes(in_samples * 2)
                        lens = [len(r.process(chunk)) // 2 for _ in range(8)]
                        self.assertTrue(all(n == expected_out for n in lens), f"got {lens}")

    def test_chunked_streaming_matches_whole_buffer_continuity(self):
        for backend in self._backends():
            for sr, dr in ((48000, 16000), (16000, 8000), (8000, 48000), (44100, 16000)):
                with self.subTest(backend=backend, rates=(sr, dr)):
                    t = np.arange(sr // 2, dtype=np.float64) / sr
                    sig = (np.sin(2.0 * np.pi * 437.0 * t) * 12000.0).astype(np.int16)
                    whole = AudioResampler(sr, dr, 1, backend=backend).process(sig.tobytes())
                    stream = AudioResampler(sr, dr, 1, backend=backend)
                    step = sr // 50
                    chunked = b"".join(
                        stream.process(sig[i:i + step].tobytes())
                        for i in range(0, len(sig), step)
                    )
                    self.assertEqual(len(chunked), len(whole))
                    diff = np.abs(
                        np.frombuffer(chunked, dtype=np.int16).astype(np.int32)
                        - np.frombuffer(whole, dtype=np.int16).astype(np.int32)
                    )
                    self.assertLessEqual(int(np.max(diff)), 1)

    def test_passthrough_reset_odd_bytes_and_stereo(self):
        pt = AudioResampler(16000, 16000, 1)
        self.assertEqual(pt.backend, "passthrough")
        self.assertEqual(pt.latency_ms, 0.0)
        raw = b"\x01\x02\x03\x04"
        self.assertEqual(pt.process(raw), raw)
        self.assertEqual(pt.process(b""), b"")
        # Odd trailing byte is carried cleanly to next call.
        self.assertEqual(pt.process(b"\x01\x02\x03"), b"\x01\x02")
        self.assertEqual(pt.process(b"\x04"), b"\x03\x04")

        for backend in self._backends():
            with self.subTest(backend=backend):
                r = AudioResampler(48000, 16000, 2, backend=backend)
                stereo_20ms = bytes(960 * 2 * 2)
                out = r.process(stereo_20ms)
                self.assertEqual(len(out), 320 * 2 * 2)
                r.reset()
                self.assertEqual(len(r.process(stereo_20ms)), 320 * 2 * 2)
                r.close()


if __name__ == "__main__":
    unittest.main()
