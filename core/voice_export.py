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


def sentences(count):
    """Varied lines in BITCH's style, for training. Written by the local model; a few fixed ones if it's away."""
    from . import llm
    print('Starting the local model to write the lines (a minute or two)...')
    if not llm.start_server(wait=300):
        sys.exit('The local model would not start. Is BITCH in deep sleep? Open the app, wake it, quit, and retry.')
    lines, tries = [], 0
    while len(lines) < count and tries < count // 20 + 10:
        tries += 1
        try:
            raw = llm.chat([{'role': 'system', 'content': (
                'Write 30 different things a sassy, warm desk robot named BITCH might say out loud. Mix questions, '
                'exclamations, short and long sentences (3 to 25 words), numbers written as words, names, places, '
                'times and everyday topics, so every sound of English shows up. One per line, no numbering, no emoji.')},
                {'role': 'user', 'content': f'Batch {tries}. Make these different from usual.'}],
                max_tokens=900, temperature=1.0, timeout=240)
            for line in raw.splitlines():
                line = line.strip(' -•"').strip()
                if 3 <= len(line.split()) <= 30 and line not in lines:
                    lines.append(line)
            print(f'  written {min(len(lines), count)}/{count} lines', flush=True)
        except Exception as error:
            waited = getattr(sentences, 'waited', 0)
            if waited < 300:                     # the model server takes a minute or two to start
                if waited == 0:
                    print(f'Waiting for the local model to start ({error})...')
                time.sleep(10)
                sentences.waited = waited + 10
                tries -= 1
                continue
            sys.exit('The local model never started, so there are no lines to record. Open the BITCH app once, '
                     'quit it, and try again.')
    lines += [l for l in FALLBACK_LINES if l not in lines]
    try:
        llm.stop_server()                    # free its memory before the voice model renders the lines
    except Exception:
        pass
    random.shuffle(lines)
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
