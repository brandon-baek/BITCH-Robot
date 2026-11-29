"""senses.py without the Pi: attention, the room map, sound reactions and settings.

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


def face_at(ax_deg, size=100):
    """A face box whose center is ax_deg right of the picture's center."""
    import eyes
    cx = (ax_deg / eyes.FOV_X + 0.5) * senses.W
    return (int(cx - size / 2), senses.H // 2 - size // 2, size, size)


class SensesTests(unittest.TestCase):
    def test_voice_turns_then_face_takes_over_then_lets_go_but_remembers(self):
        eyes = FakeEyes()
        a = senses.Attention(None, eyes)
        self.assertIsNone(a.step())
        a.heard(-40, 'voice')                              # toward mic A: BITCH's left, a positive base
        base, _, _ = a.step()
        self.assertAlmostEqual(base, 40 / 90, places=3)
        a.position = (base, -0.6)
        eyes.faces, eyes.at = [face_at(10)], time.time()   # a face right of center
        base2, _, _ = a.step()
        self.assertEqual(a.state, 'tracking')
        self.assertLess(base2, base)
        person = a.world.get(a.focus)
        self.assertAlmostEqual(person.yaw, 30, delta=2)    # 40 left, minus 10 right in the picture
        a.heard(60, 'glance')                              # with someone: a small sound doesn't move it
        self.assertEqual(a.state, 'tracking')
        eyes.faces = []
        a.step()
        a.track.seen_at -= 10
        self.assertIsNone(a.step())
        self.assertEqual(a.state, 'idle')
        self.assertIn('Remembers', a.label)                # out of view, still on the map
        self.assertFalse(a.world.get(person.id).gone)

    def test_talking_elsewhere_turns_to_the_remembered_person(self):
        eyes = FakeEyes()
        a = senses.Attention(None, eyes)
        a.world.see(time.time(), [(50, -20, 90)], 0, -27, 54, 41)   # someone seen earlier, 50 deg left
        a.heard(-48, 'voice')                              # a voice from about there
        base, pitch, _ = a.step()
        self.assertAlmostEqual(base, 50 / 90, places=2)    # aims at the person, not just the sound
        self.assertAlmostEqual(pitch, -20 / 45, places=2)

    def test_looking_at_an_empty_spot_marks_the_person_gone(self):
        w = senses.World()
        now = time.time()
        w.see(now, [(0, -27, 100)], 0, -27, 54, 41)
        w.see(now + 3, [], 0, -27, 54, 41)
        self.assertTrue(w.snapshot(now + 3)['people'][0]['here'] is False)

    def test_glance_is_half_a_turn_and_own_voice_is_ignored(self):
        a = senses.Attention(None, FakeEyes())
        a.heard(-60, 'glance')
        base, _, _ = a.step()
        self.assertAlmostEqual(base, 30 / 90, places=3)
        b = senses.Attention(None, FakeEyes())
        b.busy = True
        b.heard(-50, 'voice')
        self.assertEqual(b.state, 'idle')

    def test_names_from_the_mac_stick_to_the_person(self):
        eyes = FakeEyes()
        a = senses.Attention(None, eyes)
        eyes.faces, eyes.at = [face_at(0)], time.time()
        a.step()
        a.identify([{'x': 0.5, 'y': 0.5, 'name': 'Brandon'}])
        self.assertEqual(a.world.snapshot(time.time())['people'][0]['name'], 'Brandon')

    def test_habituation_to_a_repeating_sound(self):
        ears = senses.Ears(lambda *a: None)
        now = time.time()
        self.assertEqual(ears.used_to(30, now), 1)
        for _ in range(4):
            ears.got_used(30, now)
        self.assertGreater(ears.used_to(30, now), 3)
        self.assertLess(ears.used_to(30, now + 120), 1.5)   # worn off after two quiet minutes
        self.assertEqual(ears.used_to(-60, now), 1)         # other directions are still new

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
