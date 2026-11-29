"""senses.py without the Pi: attention from sounds and faces, sound direction, settings.

    python -m unittest testing.test_senses
"""
import os
import sys
import tempfile
import time
import types
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.modules.setdefault('picamera2', types.SimpleNamespace(Picamera2=None))
os.environ['BITCH_PI_HOME'] = tempfile.mkdtemp()
import senses  # noqa: E402


class FakeEyes:
    def __init__(self):
        self.faces, self.at, self.dark = [], 0.0, False

    def latest(self):
        return None, self.faces, self.at


class SensesTests(unittest.TestCase):
    def test_sound_turns_then_face_takes_over_then_lets_go(self):
        eyes = FakeEyes()
        a = senses.Attention(None, eyes)
        self.assertIsNone(a.step())
        a.heard(-40, 100)                                  # toward mic A: BITCH's left, a positive base
        base, pitch, lean = a.step()
        self.assertAlmostEqual(base, 40 / 90, places=3)
        self.assertEqual(a.state, 'turning')
        a.position = (base, -0.6)
        eyes.faces, eyes.at = [(400, 200, 100, 100)], time.time()   # a face right of center
        base2, _, _ = a.step()
        self.assertEqual(a.state, 'tracking')
        self.assertLess(base2, base)                       # turns right toward it
        a.heard(60, 100)                                   # a sound while tracking doesn't steal the gaze
        self.assertEqual(a.state, 'tracking')
        eyes.faces = []
        self.assertIsNotNone(a.step())
        self.assertEqual(a.state, 'coasting')
        a.track.seen_at -= 10                              # long gone
        self.assertIsNone(a.step())
        self.assertEqual(a.state, 'idle')

    def test_own_voice_does_not_turn_the_head(self):
        a = senses.Attention(None, FakeEyes())
        a.busy = True
        a.heard(-50, 100)
        self.assertEqual(a.state, 'idle')

    def test_direction_from_delay(self):
        rng = np.random.default_rng(1)
        x = rng.standard_normal(senses.BLOCK)
        lag, conf, _ = senses.gcc_phat(x, np.roll(x, 20))
        self.assertEqual(lag, -20)
        ears = senses.Ears(lambda *a: None)
        ears.cal = {'offset': 0, 'reach_a': 40, 'reach_b': 40}
        self.assertAlmostEqual(ears.angle(-40), -90, places=3)
        self.assertAlmostEqual(ears.angle(20), 30, places=3)

    def test_settings_validate_and_persist(self):
        self.assertEqual(senses.settings.update({'follow': False})['follow'], False)
        with self.assertRaises(ValueError):
            senses.settings.update({'low_light': 'bright'})
        senses.settings.update({'follow': True})


if __name__ == '__main__':
    unittest.main()
