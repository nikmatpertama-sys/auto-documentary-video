"""MM33 Bagian D tests: relative audio levels.

The locked targets are relative, not absolute: the music bed at 20%
of the voice-over level and the accent SFX at 50% below it, measured
on the final mix. These tests pin the dB math and the QC probes
against synthetic audio with known levels.
"""

import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path

import main
import qc


def _write_wav(path, segments, rate=8000):
    """segments: list of (seconds, amplitude) sine chunks."""
    frames = bytearray()
    for seconds, amplitude in segments:
        count = int(seconds * rate)
        for i in range(count):
            value = int(amplitude * 32767 * math.sin(2 * math.pi * 220 * i / rate))
            frames += struct.pack("<h", value)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))


class RatioMathTests(unittest.TestCase):
    def test_ratio_targets(self):
        self.assertAlmostEqual(main.ratio_to_db(0.20), -13.98, places=2)
        self.assertAlmostEqual(main.ratio_to_db(0.50), -6.02, places=2)
        self.assertAlmostEqual(
            qc.MUSIC_VO_RATIO_TARGET_DB, main.ratio_to_db(0.20), places=1
        )
        self.assertAlmostEqual(
            qc.SFX_VO_RATIO_TARGET_DB, main.ratio_to_db(0.50), places=1
        )


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mix = Path(self.tmp.name) / "mix.wav"
        # 3s of "voice" (amplitude 0.5), then 3s of "bed" (0.05).
        _write_wav(self.mix, [(3.0, 0.5), (3.0, 0.05)])
        self.timeline = {
            "tracks": {
                "voiceover": {"items": [{"start": 0.0, "end": 3.0}]},
                "sound_effects": {"items": [
                    {"kind": "impact", "at": 1.0},
                    {"kind": "whoosh", "at": 2.0},
                ]},
            }
        }

    def test_measure_level_of_a_known_file(self):
        level = main.measure_audio_level_db(self.mix)
        self.assertIsNotNone(level)
        peak = main.measure_audio_level_db(self.mix, peak=True)
        self.assertAlmostEqual(peak, 20 * math.log10(0.5), delta=0.5)

    def test_vo_and_music_windows_measure_their_own_levels(self):
        vo = qc.probe_vo_level(self.mix, self.timeline, 6.0)
        bed = qc.probe_music_bed_level(self.mix, self.timeline, 6.0)
        self.assertIsNotNone(vo["vo_level_db"])
        self.assertIsNotNone(bed["music_bed_level_db"])
        ratio = bed["music_bed_level_db"] - vo["vo_level_db"]
        # amplitude 0.05 vs 0.5 -> -20 dB.
        self.assertAlmostEqual(ratio, -20.0, delta=1.5)

    def test_sfx_probe_uses_accent_windows_only(self):
        sfx = qc.probe_sfx_accent_level(self.mix, self.timeline)
        self.assertEqual(sfx["sfx_accent_windows"], 1)  # impact only
        self.assertAlmostEqual(
            sfx["sfx_accent_level_db"], 20 * math.log10(0.5), delta=0.5
        )


if __name__ == "__main__":
    unittest.main()
