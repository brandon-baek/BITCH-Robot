"""pi_voice.py without the Pi: sentence streaming, the voice detector, the clone cache and the wake word.

    python -m unittest testing.test_pi_voice
"""
import io
import json
import os
import sys
import tempfile
import unittest
import wave
from unittest import mock

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ['BITCH_PI_HOME'] = tempfile.mkdtemp()
import pi_voice  # noqa: E402
import voicecache  # noqa: E402


class FakeConn:
    def __init__(self, events):
        self.events = events

    def request(self, *a, **k):
        pass

    def getresponse(self):
        return io.BytesIO(b''.join((json.dumps(e) + '\n').encode() for e in self.events))

    def close(self):
        pass


class PiVoiceTests(unittest.TestCase):
    def test_reply_streams_out_sentence_by_sentence(self):
        events = [{'text': 'Oh hey'}, {'text': 'Oh hey. I'}, {'text': 'Oh hey. I was napping! What'},
                  {'text': 'Oh hey. I was napping! What do you want [MEM: likes naps]', 'done': True}]
        with mock.patch('http.client.HTTPConnection', return_value=FakeConn(events)):
            got = list(pi_voice.sentences_from_chatgpt('hi bitch'))
        self.assertEqual(got, ['Oh hey.', 'I was napping!', 'What do you want'])

    def test_wake_word(self):
        self.assertTrue(pi_voice.WAKE.search('Hey bitch, what time is it'))
        self.assertFalse(pi_voice.WAKE.search('pass me the pitch deck'))

    def test_voice_detector_finds_one_utterance(self):
        rate = 16000
        quiet = (np.random.default_rng(0).standard_normal(rate) * 30).astype('<i2')
        talk = (np.sin(np.arange(rate) / rate * 2 * np.pi * 220) * 6000).astype('<i2')
        audio = np.concatenate([quiet, talk, quiet, quiet]).tobytes()

        class Stream(io.BytesIO):
            pass
        calls = []

        def opener(*a, **k):
            if calls:
                raise StopIteration
            calls.append(1)
            return Stream(audio)
        pi_voice.state['busy'], pi_voice.state['spoke_at'] = False, 0.0
        with mock.patch('urllib.request.urlopen', side_effect=opener):
            gen = pi_voice.utterances()
            first = next(gen)
        self.assertGreater(len(first), rate * 0.8)            # the whole second of talking, plus lead-in
        self.assertLess(len(first), rate * 2.2)

    def test_cached_clone_line_is_used_word_for_word(self):
        os.makedirs(voicecache.FOLDER, exist_ok=True)
        with wave.open(voicecache.path('Give me a sec!'), 'wb') as w:
            w.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
            w.writeframes(b'\x01\x00' * 100)
        v = pi_voice.Voice.__new__(pi_voice.Voice)
        self.assertEqual(v.pcm('give me a sec'), b'\x01\x00' * 100)   # punctuation and capitals don't matter


if __name__ == '__main__':
    unittest.main()
