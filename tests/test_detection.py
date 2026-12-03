import unittest

from repolaris.detection.pulse_metrics import compute_qtc
from repolaris.detection.q_onset import detect_q_onset
from repolaris.detection.qrs import detect_r_peaks
from repolaris.detection.t_end import detect_t_end
from repolaris.utils.signal import generate_synthetic_ecg

class TestDetection(unittest.TestCase):
    def setUp(self):
        self.fs = 500.0
        self.hr = 60.0  # 1 beat per second
        self.t, self.sig, self.true_r = generate_synthetic_ecg(
            duration_sec=6.0, fs=self.fs, heart_rate_bpm=self.hr, noise_std=0.0
        )

    def test_r_peak_detection_count(self):
        detected_r = detect_r_peaks(self.sig, self.fs)
        # Expect ~5-6 beats in 6 seconds at 60 BPM
        self.assertGreaterEqual(len(detected_r), 5)
        self.assertLessEqual(len(detected_r), 7)

    def test_q_onset_precedes_r_peak(self):
        r_peak = self.true_r[1]
        q_onset = detect_q_onset(self.sig, r_peak, self.fs)
        self.assertLess(q_onset, r_peak)
        self.assertGreater(q_onset, r_peak - int(0.12 * self.fs))

    def test_t_end_follows_r_peak(self):
        r_peak = self.true_r[1]
        t_peak, t_end = detect_t_end(self.sig, r_peak, self.fs)
        self.assertGreater(t_peak, r_peak)
        self.assertGreater(t_end, t_peak)

    def test_qtc_calculation(self):
        qt_sec = 0.400  # 400 ms
        rr_sec = 1.000  # 60 BPM -> 1 sec RR
        qtc = compute_qtc(qt_sec, rr_sec)

        # At RR = 1.0s, QTc Bazett and Fridericia must equal raw QT
        self.assertAlmostEqual(qtc["bazett_ms"], 400.0, places=1)
        self.assertAlmostEqual(qtc["fridericia_ms"], 400.0, places=1)

    def test_t_morphology_accepts_list_and_handles_nan_post_t(self):
        import math
        from repolaris.detection.t_morphology import evaluate_beat_t_morphology

        r_peak = int(self.true_r[1])
        t_peak, t_end = detect_t_end(self.sig, r_peak, self.fs)
        j_point = r_peak + int(0.04 * self.fs)

        res_arr = evaluate_beat_t_morphology(self.sig, j_point, t_peak, t_end, self.fs)
        res_list = evaluate_beat_t_morphology(self.sig.tolist(), j_point, t_peak, t_end, self.fs)
        self.assertEqual(res_arr, res_list)

        sig_nan = self.sig.copy()
        sig_nan[t_end + 1] = float("nan")
        res_nan = evaluate_beat_t_morphology(sig_nan, j_point, t_peak, t_end, self.fs)
        self.assertTrue(math.isnan(res_nan["asymmetry_ratio"]) or res_nan["asymmetry_ratio"] == 1.0)

    def test_adaptive_threshold_float32_direct(self):
        import numpy as np
        from repolaris.detection.qrs import _apply_adaptive_threshold_and_t_guard

        sig32 = self.sig.astype(np.float32)
        env = np.abs(np.diff(sig32, prepend=sig32[0]))
        peaks64 = _apply_adaptive_threshold_and_t_guard(
            env.astype(np.float64), env.astype(np.float64), self.fs, signal=self.sig
        )
        peaks32 = _apply_adaptive_threshold_and_t_guard(env, env, self.fs, signal=sig32)
        self.assertEqual(peaks64, peaks32)

if __name__ == "__main__":
    unittest.main()
