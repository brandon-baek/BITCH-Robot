"""Take BITCH's cloned voice to the Pi, for when the Pi talks on its own (pi_voice.py).

    ~/dc-venv/bin/python -m core.voice_export cache          # common lines, in the real clone, saved on the Pi
    ~/dc-venv/bin/python -m core.voice_export dataset 600    # recordings to train a Piper voice that sounds like it

Quit the BITCH app first: both load the voice model.

The dataset lands in ~/.bitch/voice_dataset (wavs/ + metadata.csv, LJSpeech style) and a zip next to it.
Upload the zip to Kaggle and run mac/train_bitch_voice.ipynb on a free GPU; it gives back bitch.onnx and
bitch.onnx.json for ~/.bitch-pi/voice/ on the Pi.
"""
import io
import json
import random
import shutil
import sys
import time
import urllib.parse
import urllib.error
import urllib.request
import wave

import numpy as np

from . import config, voice
from .devices.robot import address

# What BITCH says most when it's on its own: greetings, fillers, small answers, errors.
COMMON = [
    'Hey!', 'Hey, Brandon.', 'Yeah?', 'What’s up?', 'Mm-hm.', 'Yep.', 'Nope.', 'Okay.', 'Got it.', 'On it.',
    'Give me a sec.', 'One sec.', 'Hmm.', 'Let me think.', 'Good question.', 'Sure thing.', 'Of course.',
    'Ha!', 'Nice.', 'Wow.', 'Really?', 'No way.', 'I don’t know.', 'Say that again?', 'What?',
    'Sorry, my brain glitched. Say that again?', 'I can’t reach the internet right now.',
    'Good morning!', 'Good night.', 'See you later.', 'Thanks!', 'You’re welcome.', 'Love you too.',
    'I’m here.', 'I’m listening.', 'I’m on my own right now, so I might be a little slower.',
]

FALLBACK_LINES = [
    'The quick brown fox jumps over the lazy dog.', 'I was just about to take a nap, honestly.',
    'Do you want me to set a timer for that?', 'It looks like rain later, so maybe bring a jacket.',
    'Wait, you did what? Tell me everything.', 'My cardboard body is stronger than it looks.',
    'Thirty-seven degrees Fahrenheit is cold for Los Angeles.', 'Please put the pizza in the oven at four fifteen.',
]


def wav_bytes(signal, rate=voice.SR):
    out = io.BytesIO()
    with wave.open(out, 'wb') as w:
        w.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        w.writeframes((np.clip(signal, -1, 1) * 32767).astype('<i2').tobytes())
    return out.getvalue()


def spoken(text):
    """BITCH's finished voice for a line (the clone plus its robot effect), as float samples at 24 kHz."""
    voice.render(text, delivery='warm')
    return np.asarray(voice.render.signal, dtype=np.float32)


def cache():
    host, key = config.get('robot_host'), config.get('robot_key')
    if not host or not key:
        sys.exit('Pair the Pi in the BITCH app first.')
    lines = COMMON + [t for k, t in voice.RECORDED.items() if '{}' not in t]
    failed = []
    for i, text in enumerate(lines, 1):
        data = wav_bytes(spoken(text))
        url = f'http://{address(host)[0]}:{address(host)[1]}/voicecache?' + urllib.parse.urlencode({'text': text})
        req = urllib.request.Request(url, data, {'Authorization': 'Bearer ' + key, 'Content-Type': 'audio/wav'})
        try:
            urllib.request.urlopen(req, timeout=20).read()
            print(f'{i}/{len(lines)}  {text}')
        except urllib.error.HTTPError as error:
            print(f'{i}/{len(lines)}  {text}   (the Pi refused it: {error.read().decode(errors="replace")[:120]})')
            failed.append(text)
        except OSError as error:
            print(f'{i}/{len(lines)}  {text}   (could not reach the Pi: {error})')
            failed.append(text)
    if failed:
        print(f'\n{len(failed)} lines did not save. Send Claude the reasons above.')
    print('Saved on the Pi. These lines will sound exactly like BITCH even when the Mac is off.')


# Pieces for the training lines: everyday words, names, places, numbers and BITCH's attitude, mixed so every
# sound of English shows up many times. No language model needed.
OPENERS = ['Okay,', 'Honestly,', 'Wait,', 'Listen,', 'So,', 'Ugh,', 'Oh,', 'Hey,', 'Fine,', 'Look,', 'Well,', 'Yikes,',
           'Alright,', 'Hmm,', 'Wow,', 'Seriously,', 'Ooh,', 'Right,', 'Nope,', 'Yes,']
PEOPLE = ['Brandon', 'your mom', 'Sarah', 'Jake', 'Grandma', 'the mailman', 'your brother', 'Mister Kim', 'Olivia',
          'the neighbors', 'Professor Lee', 'Dad', 'Maya', 'Chris', 'everybody', 'nobody']
PLACES = ['the kitchen', 'Glendale', 'the library', 'New Jersey', 'the beach', 'Seoul', 'the garage', 'Pasadena',
          'the gym', 'the dentist', 'Trader Joe’s', 'the airport', 'school', 'the backyard', 'Hollywood', 'the park']
THINGS = ['the pizza', 'your keys', 'a cardboard box', 'the laptop charger', 'my googly eyes', 'the blue sweater',
          'a cup of coffee', 'the remote', 'three pencils', 'the vacuum', 'a giant pumpkin', 'the jazz playlist',
          'the yellow umbrella', 'my servo motor', 'the frozen waffles', 'a stack of homework', 'the bicycle']
VERBS = ['forgot', 'found', 'broke', 'ordered', 'cleaned', 'hid', 'borrowed', 'dropped', 'finished', 'painted',
         'fixed', 'lost', 'cooked', 'washed', 'packed', 'stole', 'returned', 'measured', 'charged', 'shipped']
TIMES = ['at seven fifteen', 'tomorrow morning', 'last Thursday', 'in twenty minutes', 'around noon', 'tonight',
         'on Saturday', 'at half past nine', 'next week', 'yesterday afternoon', 'at midnight', 'in an hour']
NUMBERS = ['two', 'eleven', 'forty-three', 'a hundred and six', 'seventeen', 'nine thousand', 'zero', 'sixty-eight',
           'three point five', 'twelve', 'ninety-nine', 'a million']
FEELINGS = ['thrilled', 'suspicious', 'exhausted', 'jealous', 'starving', 'confused', 'proud', 'annoyed', 'curious',
            'nervous', 'delighted', 'bored', 'impressed', 'sleepy', 'worried', 'smug']
TEMPLATES = [
    '{o} {p} {v} {t} {w}.', 'Did {p} really go to {l} {w}?', '{o} I need you to bring me {t} {w}.',
    'Why is {t} sitting in {l}?', 'I am {f} that {p} {v} {t}.', 'There are exactly {n} reasons I am {f} right now.',
    '{o} put {t} back in {l} before {p} notices.', 'Remind me {w} to call {p}.', 'It is {n} degrees in {l} today.',
    'Who {v} {t}? Be honest.', '{o} I would never get {f} about {t}. Okay, maybe once.',
    'You owe me {n} dollars for {t}.', 'Let us go to {l} {w}, and do not tell {p}.', 'Is it just me, or is {t} weird?',
    '{p} looked {f} when they saw {t} in {l}.', '{o} that is the most {f} I have felt all week.',
    'Turn left at {l}, and meet me there {w}.', 'I counted {n} things in {l}, and {t} was the strangest.',
    'Quick question: where did you put {t}?', 'Tell {p} I said hi, and that I am {f}.',
]


def sentences(count):
    """Varied lines in BITCH's style for training, built from the pieces above (same lines every run)."""
    rng = random.Random(7)
    lines, seen = [], set(FALLBACK_LINES)
    lines += FALLBACK_LINES
    while len(lines) < count:
        line = rng.choice(TEMPLATES).format(
            o=rng.choice(OPENERS), p=rng.choice(PEOPLE), l=rng.choice(PLACES), t=rng.choice(THINGS),
            v=rng.choice(VERBS), w=rng.choice(TIMES), n=rng.choice(NUMBERS), f=rng.choice(FEELINGS))
        line = line[0].upper() + line[1:]
        if line not in seen:
            seen.add(line)
            lines.append(line)
    rng.shuffle(lines)
    return lines[:count]


def dataset(count):
    folder = config.HOME / 'voice_dataset'
    shutil.rmtree(folder, ignore_errors=True)
    (folder / 'wavs').mkdir(parents=True)
    rows = []
    lines = sentences(count)
    print(f'Recording {len(lines)} lines in BITCH\'s voice. This takes a while.')
    for i, text in enumerate(lines, 1):
        try:
            signal = spoken(text)
        except Exception as error:
            print(f'  skipped: {error}')
            continue
        n = int(len(signal) * 22050 / voice.SR)                 # Piper trains at 22.05 kHz
        signal = np.interp(np.linspace(0, len(signal) - 1, n), np.arange(len(signal)), signal)
        name = f'bitch_{i:04d}'
        (folder / 'wavs' / f'{name}.wav').write_bytes(wav_bytes(signal, 22050))
        rows.append(f'{name}|{text}')
        print(f'{i}/{count}  {text}')
    (folder / 'metadata.csv').write_text('\n'.join(rows) + '\n')
    archive = shutil.make_archive(str(config.HOME / 'bitch_voice_dataset'), 'zip', folder)
    print(f'\n{len(rows)} recordings in {folder}\nUpload this to Kaggle: {archive}')


if __name__ == '__main__':
    what = sys.argv[1] if len(sys.argv) > 1 else ''
    if what == 'cache':
        cache()
    elif what == 'dataset':
        dataset(int(sys.argv[2]) if len(sys.argv) > 2 else 600)
    else:
        print(__doc__)
