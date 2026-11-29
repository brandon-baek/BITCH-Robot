"""BITCH talking on its own, for when the Mac is off or asleep.

Runs as the user service bitch-voice (update.sh installs it). It stays silent while the Mac's BITCH is around;
when the Mac hasn't been heard from for 20 seconds, it takes over:

    hear    the Pi's own mics (senses.py /ears), a simple voice detector, then Moonshine speech-to-text
    think   the Pi's signed-in ChatGPT (brain.py /chat_stream), streamed sentence by sentence
    speak   lines BITCH has said before play in its real cloned voice (voicecache, made on the Mac);
            everything else uses Piper, ideally a Piper voice trained on the clone (~/.bitch-pi/voice/bitch.onnx)

One-time setup on the Pi:  bash ~/BITCH-Robot/pi/voice_setup.sh
"""
import http.client
import io
import json
import os
import re
import threading
import time
import urllib.request
import wave

import numpy as np

import voicecache

HOME = os.path.expanduser(os.environ.get('BITCH_PI_HOME', '~/.bitch-pi'))
VOICE_DIR = os.path.join(HOME, 'voice')
MAC_AWAY = 20          # seconds without hearing from the Mac before the Pi talks for itself
FOLLOW_UP = 8          # seconds after BITCH speaks when you can answer without saying its name
WAKE = re.compile(r'\b(bitch|bitches|b\*+h)\b', re.I)
STYLE = ('You are BITCH, Brandon\'s sassy, warm little desk robot made of cardboard and popsicle sticks. '
         'You are talking out loud through a speaker, so answer in one to three short spoken sentences, '
         'no lists, no markdown, no emoji. Be playful and direct.')

state = {'label': 'Starting', 'mac_ago': 0.0, 'busy': False, 'spoke_at': 0.0, 'chat_at': 0.0}


def key():
    try:
        return open(os.path.join(HOME, 'robot.key')).read().strip()
    except OSError:
        return ''


def brain(path, item, timeout=1.0):
    req = urllib.request.Request('http://127.0.0.1:8765' + path, json.dumps(item).encode(),
                                 {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key()})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    except Exception:
        return None


def watch_brain():
    """Is the Mac around? Is the Pi making sound right now?"""
    while True:
        reply = brain('/gaze', {})
        if reply:
            state['mac_ago'] = reply.get('mac_ago', 0.0)
            busy = bool(reply.get('busy'))
            if state['busy'] and not busy:
                state['spoke_at'] = time.time()
            state['busy'] = busy
        time.sleep(0.5)


def alone():
    return state['mac_ago'] > MAC_AWAY


# ---------------------------------------------------------------- hearing
class Transcriber:
    def __init__(self):
        self.model = self.tokenizer = self.whisper = None
        try:
            from moonshine_onnx import MoonshineOnnxModel, load_tokenizer
            self.model = MoonshineOnnxModel(model_name='moonshine/base')
            self.tokenizer = load_tokenizer()
            self.name = 'Moonshine base'
        except Exception as moonshine_error:
            try:
                from faster_whisper import WhisperModel
                self.whisper = WhisperModel('base.en', device='cpu', compute_type='int8')
                self.name = 'Whisper base.en'
            except Exception:
                raise RuntimeError(f'no speech-to-text installed ({moonshine_error}); run pi/voice_setup.sh')

    def __call__(self, audio):
        if self.model is not None:
            tokens = self.model.generate(audio[np.newaxis, :].astype(np.float32))
            return self.tokenizer.decode_batch(tokens)[0].strip()
        segments, _ = self.whisper.transcribe(audio, language='en', beam_size=1)
        return ' '.join(s.text for s in segments).strip()


def utterances():
    """Yield each stretch of speech (16 kHz float32) heard on the Pi's mics."""
    while True:
        try:
            req = urllib.request.Request('http://127.0.0.1:8766/ears', headers={'Authorization': 'Bearer ' + key()})
            stream = urllib.request.urlopen(req, timeout=5)
        except Exception:
            state['label'] = 'Waiting for the mics (bitch-senses)'
            time.sleep(3)
            continue
        floor, voiced, quiet, buf, pre = None, 0, 0, [], []
        try:
            while True:
                block = stream.read(640)                    # 20 ms
                if len(block) < 640:
                    break
                x = np.frombuffer(block, '<i2').astype(np.float32) / 32768
                level = float(np.sqrt((x ** 2).mean())) + 1e-5
                floor = level if floor is None or level < floor else floor * 1.002
                loud = level > floor * 3.5 and level > 0.004
                if state['busy'] or time.time() - state['spoke_at'] < 0.4:
                    buf, voiced, quiet, pre = [], 0, 0, []         # its own voice and its echo
                    continue
                if not buf:
                    pre = (pre + [x])[-15:]                           # 0.3 s lead-in, so first words aren't cut
                    if loud:
                        voiced += 1
                        if voiced >= 4:
                            buf = pre[:]
                    else:
                        voiced = 0
                    continue
                buf.append(x)
                quiet = 0 if loud else quiet + 1
                if quiet >= 35 or len(buf) > 50 * 15:                # 0.7 s of quiet ends it; 15 s at most
                    if len(buf) - quiet > 20:
                        yield np.concatenate(buf)
                    buf, voiced, quiet, pre = [], 0, 0, []
        except Exception:
            pass
        time.sleep(1)


# ---------------------------------------------------------------- speaking
class Voice:
    LOUDNESS = 0.08          # speech level (RMS); Piper alone comes out much louder than BITCH's other sounds

    def __init__(self, stock=False):
        self.voice, self.rate = None, 22050
        try:
            from piper import PiperVoice
        except Exception as e:
            raise RuntimeError(f'Piper is not installed ({e}); run pi/voice_setup.sh')
        names = ('en_US-lessac-medium.onnx',) if stock else ('bitch.onnx', 'en_US-lessac-medium.onnx')
        model = next((os.path.join(VOICE_DIR, n) for n in names
                      if os.path.exists(os.path.join(VOICE_DIR, n))), None)
        if not model:
            raise RuntimeError('no Piper voice in ~/.bitch-pi/voice; run pi/voice_setup.sh')
        self.voice = PiperVoice.load(model)
        self.rate = self.voice.config.sample_rate
        self.name = 'BITCH (trained)' if model.endswith('bitch.onnx') else 'Piper Lessac (until the trained voice is in)'

    def pcm(self, text):
        """24 kHz mono 16-bit for one sentence: the real clone if cached, otherwise Piper."""
        cached = voicecache.path(text)
        if os.path.exists(cached):
            with wave.open(cached, 'rb') as w:
                return w.readframes(w.getnframes())
        if hasattr(self.voice, 'synthesize_stream_raw'):                  # piper-tts 1.2
            raw = b''.join(self.voice.synthesize_stream_raw(text))
        else:                                                             # piper-tts 1.3+
            raw = b''.join(chunk.audio_int16_bytes for chunk in self.voice.synthesize(text))
        audio = np.frombuffer(raw, '<i2').astype(np.float32)
        n = int(len(audio) * 24000 / self.rate)
        audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio)
        rms = float(np.sqrt((audio ** 2).mean())) / 32768 + 1e-6
        audio *= min(1.0, self.LOUDNESS / rms)
        return np.clip(audio, -32767, 32767).astype('<i2').tobytes()


def speak(voice, sentences):
    """Stream sentences to brain.py's speaker as each one is made, so the first words start early."""
    conn = http.client.HTTPConnection('127.0.0.1', 8765, timeout=60)
    conn.putrequest('POST', '/speak_stream')
    conn.putheader('Authorization', 'Bearer ' + key())
    conn.putheader('Content-Type', 'audio/L16; rate=24000; channels=1')
    conn.putheader('Transfer-Encoding', 'chunked')
    conn.endheaders()
    try:
        for sentence in sentences:
            data = voice.pcm(sentence)
            for i in range(0, len(data), 9600):
                part = data[i:i + 9600]
                conn.send(b'%x\r\n%s\r\n' % (len(part), part))
        conn.send(b'0\r\n\r\n')
        conn.getresponse().read()
    finally:
        conn.close()
        state['spoke_at'] = time.time()


# ---------------------------------------------------------------- thinking
def sentences_from_chatgpt(text):
    """Ask the Pi's ChatGPT and yield whole sentences as the reply streams in."""
    fresh = time.time() - state['chat_at'] > 600
    state['chat_at'] = time.time()
    prompt = (STYLE + '\n\nBrandon says: ' + text) if fresh else text
    body = json.dumps({'provider': 'chatgpt', 'prompt': prompt, 'reset': fresh, 'speaker': 'Brandon'}).encode()
    conn = http.client.HTTPConnection('127.0.0.1', 8765, timeout=60)
    conn.request('POST', '/chat_stream', body, {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key()})
    response = conn.getresponse()
    said = 0
    full = ''
    try:
        for line in response:
            line = line.strip()
            if not line:
                continue
            event = json.loads(line)
            if event.get('error'):
                raise RuntimeError(event['error'])
            full = event.get('text') or full
            clean = re.sub(r'\[MEM:[^\]]*\]', '', full)
            done = bool(event.get('done'))
            # Hand over each finished sentence; the last bit only once the reply is done.
            ends = [m.end() for m in re.finditer(r'[.!?…]+["”’)]?\s', clean)]
            cut = len(clean) if done else (ends[-1] if ends else said)
            if cut > said:
                for piece in re.split(r'(?<=[.!?…])\s+', clean[said:cut].strip()):
                    if piece.strip():
                        yield piece.strip()
                said = cut
            if done:
                break
    finally:
        conn.close()


# ---------------------------------------------------------------- the loop
def main():
    threading.Thread(target=watch_brain, daemon=True).start()
    try:
        hear, voice = Transcriber(), Voice()
    except RuntimeError as e:
        print(f'BITCH voice not ready: {e}', flush=True)
        while True:
            time.sleep(3600)
    print(f'BITCH voice ready: hearing with {hear.name}, speaking with {voice.name}', flush=True)
    for audio in utterances():
        if not alone():
            continue                                       # the Mac's BITCH is handling conversation
        t0 = time.time()
        text = hear(audio)
        heard_in = time.time() - t0
        if not text:
            continue
        follow_up = time.time() - state['spoke_at'] < FOLLOW_UP
        if not (WAKE.search(text) or follow_up):
            continue
        print(f'Heard ({heard_in:.1f}s): {text}', flush=True)
        try:
            t1 = time.time()
            first = [None]

            def timed(gen):
                for s in gen:
                    if first[0] is None:
                        first[0] = time.time() - t1
                    yield s
            speak(voice, timed(sentences_from_chatgpt(text)))
            print(f'  first sentence after {first[0] or 0:.1f}s', flush=True)
        except Exception as e:
            print(f'  could not answer: {e}', flush=True)
            try:
                speak(voice, ['Sorry, my brain glitched. Say that again?'])
            except Exception:
                pass


def say(text, stock=False):
    """Try the voice by itself:  python3 ~/pi_voice.py say "Hello there"  (plays it and saves ~/voice_test.wav)
    python3 ~/pi_voice.py compare "Hello there"   plays the stock voice, then the trained one"""
    import subprocess
    voice = Voice(stock=stock)
    print(f'Speaking with {voice.name}')
    t = time.time()
    data = voice.pcm(text)
    print(f'Made {len(data) / 48000:.1f} s of speech in {time.time() - t:.2f} s')
    out = os.path.expanduser('~/voice_test.wav')
    with wave.open(out, 'wb') as w:
        w.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
        w.writeframes(data)
    subprocess.run(['pw-play', out])


if __name__ == '__main__':
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == 'say':
        say(' '.join(sys.argv[2:]))
    elif len(sys.argv) > 2 and sys.argv[1] == 'compare':
        print('1) Before training:')
        say(' '.join(sys.argv[2:]), stock=True)
        time.sleep(0.8)
        print('2) After training:')
        say(' '.join(sys.argv[2:]))
    else:
        main()
