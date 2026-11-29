"""BITCH's own senses on the Pi: two mics and the head camera, and what to look at.

Runs as the user service bitch-senses (update.sh installs it), next to brain.py.

    Sound   two INMP441 mics (I2S, card 'googlevoicehat'): which side a sound came from, plus a
            16 kHz mono stream the Mac can listen to as BITCH's own ears.
    Sight   the Pi camera on top of the head (mounted upside down): faces with YuNet, with a
            low-light mode that trades frame rate for a brighter, cleaner picture.
    Gaze    a sound turns BITCH toward it, then the camera takes over: it finds the face, follows
            it (with momentum, so a moving face is led and a lost one is chased), holds a moment
            when it's gone, and finally lets go. brain.py blends this gaze with whatever the Mac
            is doing (talking, listening), so the body expresses and the eyes stay on the person.

HTTP on port 8766, with the same robot.key as brain.py (Authorization: Bearer <key>, or ?key=):
    GET  /state     what it hears and sees, as JSON
    GET  /frame     the latest picture (JPEG), the right way up
    GET  /stream    the picture with what it sees drawn on it (MJPEG), for the app
    GET  /ears      16 kHz mono 16-bit sound, as it arrives
    POST /settings  {"follow": bool, "sound_turn": bool, "low_light": "auto"|"on"|"off"}

Without a camera or mics it still runs and says so in /state.
"""
import hmac
import json
import math
import os
import queue
import re
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np

PORT = 8766
HOME = os.path.expanduser(os.environ.get('BITCH_PI_HOME', '~/.bitch-pi'))
KEY_FILE = os.path.join(HOME, 'robot.key')
SETTINGS_FILE = os.path.join(HOME, 'senses.json')
EARS_FILE = os.path.join(HOME, 'ears.json')          # clap calibration from ears.py
BRAIN = 'http://127.0.0.1:8765'

RATE, BLOCK = 48000, 960                              # 20 ms of sound per block
SOUND = 343.0
MAX_LAG = 64                                          # samples: mics up to about 45 cm apart
DEG_BASE, DEG_NECK = 90.0, 45.0
W, H = 640, 480


def key():
    try:
        return open(KEY_FILE).read().strip()
    except OSError:
        return ''


class Settings:
    DEFAULT = {'follow': True, 'sound_turn': True, 'low_light': 'auto'}

    def __init__(self):
        self.lock = threading.Lock()
        try:
            stored = json.load(open(SETTINGS_FILE))
        except (OSError, ValueError):
            stored = {}
        self.values = {k: stored.get(k, v) for k, v in self.DEFAULT.items()}

    def get(self, name):
        with self.lock:
            return self.values[name]

    def update(self, data):
        clean = {}
        for k, v in data.items():
            if k in ('follow', 'sound_turn') and type(v) is bool:
                clean[k] = v
            elif k == 'low_light' and v in ('auto', 'on', 'off'):
                clean[k] = v
            else:
                raise ValueError(f'unknown setting {k}')
        with self.lock:
            self.values.update(clean)
            os.makedirs(HOME, exist_ok=True)
            with open(SETTINGS_FILE, 'w') as f:
                json.dump(self.values, f)
        return dict(self.values)

    def all(self):
        with self.lock:
            return dict(self.values)


settings = Settings()


# ---------------------------------------------------------------- ears
def gcc_phat(a, b, background=None):
    """How many samples b lags a, and how clear that is. Speech band only, room background removed."""
    n = 2 * len(a)
    X = np.fft.rfft(a, n) * np.conj(np.fft.rfft(b, n))
    if background is not None:
        X = X - background
    f = np.fft.rfftfreq(n, 1 / RATE)
    X[(f < 300) | (f > 5000)] = 0
    cc = np.fft.irfft(X / (np.abs(X) + 1e-12), n)
    cc = np.concatenate((cc[-MAX_LAG:], cc[:MAX_LAG + 1]))
    i = int(np.argmax(cc))
    return i - MAX_LAG, cc[i] / (np.abs(cc).mean() * 8 + 1e-12), X


class Ears:
    """Owns the mic pair. Hands out sound to listeners and reports where sounds come from."""
    LOUD = 25                     # times louder than the quiet room before a sound counts

    def __init__(self, on_sound):
        self.on_sound = on_sound
        self.device = None
        self.status = 'Starting'
        self.listeners = []
        self.lock = threading.Lock()
        self.level = 0.0
        self.last = None           # (time, angle) of the latest located sound
        self.muted_until = 0.0     # brain.py is playing sound: don't turn toward our own speaker
        try:
            self.cal = json.load(open(EARS_FILE))
        except (OSError, ValueError):
            self.cal = {}

    def find(self):
        try:
            out = subprocess.run(['arecord', '-l'], capture_output=True, text=True, timeout=5).stdout
        except Exception:
            return None
        m = re.search(r'card (\d+):\s*\S*googlevoi', out)
        return f'plughw:{m.group(1)}' if m else None

    def listen(self):
        q = queue.Queue(maxsize=100)
        with self.lock:
            self.listeners.append(q)
        return q

    def forget(self, q):
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)

    def angle(self, lag):
        rel = lag - self.cal.get('offset', 0.0)
        reach = self.cal.get('reach_a' if rel < 0 else 'reach_b') or 0.35 / SOUND * RATE
        return float(np.degrees(np.arcsin(np.clip(rel / reach, -1, 1))))

    def run(self):
        while True:
            self.device = self.find()
            if not self.device:
                self.status = 'No mics found (is dtoverlay=googlevoicehat-soundcard set?)'
                time.sleep(10)
                continue
            cmd = ['arecord', '-q', '-D', self.device, '-c', '2', '-r', str(RATE), '-f', 'S32_LE', '-t', 'raw']
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.status = 'Listening'
            try:
                self.loop(proc)
            finally:
                proc.terminate()
            self.status = 'Mics stopped; restarting'
            time.sleep(2)

    def loop(self, proc):
        noise, burst, bg, peak = None, [], None, 0.0
        while True:
            raw = proc.stdout.read(BLOCK * 8)
            if len(raw) < BLOCK * 8:
                return
            x = np.frombuffer(raw, dtype='<i4').astype(np.float64).reshape(-1, 2)
            x -= x.mean(axis=0)
            # Speech for the Mac: both mics mixed, 48 kHz -> 16 kHz (average of 3), a little gain.
            mono = x.mean(axis=1).reshape(-1, 3).mean(axis=1) / 2 ** 31 * 6
            pcm = (np.clip(mono, -1, 1) * 32767).astype('<i2').tobytes()
            with self.lock:
                for q in self.listeners:
                    try:
                        q.put_nowait(pcm)
                    except queue.Full:
                        pass
            level = float(np.sqrt((x ** 2).mean()))
            self.level = level
            noise = level if noise is None or level < noise else noise * 1.0005
            now = time.time()
            lag, conf, X = gcc_phat(x[:, 0], x[:, 1], bg)
            if level > max(noise * self.LOUD, 1e6) and now > self.muted_until:
                if conf > 0.4:
                    burst.append(lag)
                    peak = max(peak, level / max(noise, 1))
                if len(burst) < 15:
                    continue
            elif level <= max(noise * self.LOUD, 1e6):
                bg = X if bg is None else bg * 0.9 + X * 0.1
            if burst:
                angle = self.angle(float(np.median(burst[:3])))   # the start of a sound, before echoes
                self.last = (now, angle, peak)
                self.on_sound(angle, peak)
                burst, peak = [], 0.0


# ---------------------------------------------------------------- eyes
class Eyes:
    """Owns the camera. Finds faces, and brightens the picture when the room is dark."""

    def __init__(self):
        self.status = 'Starting'
        self.frame = None          # latest picture, right way up (BGR)
        self.faces = []            # [(x, y, w, h, score)] in the full picture
        self.at = 0.0
        self.dark = False
        self.brightness = 0.0
        self.gain = 0.0
        self.fps = 0.0
        self.lock = threading.Lock()
        self.new = threading.Condition(self.lock)

    def run(self):
        try:
            import cv2
            import eyes as eyelib            # YuNet model download and face finder
            from picamera2 import Picamera2
        except Exception as e:
            self.status = f'Camera software missing: {e}'
            return
        self.cv2, self.lib = cv2, eyelib
        while True:
            try:
                cam = Picamera2()
            except Exception as e:
                self.status = f'Camera busy or missing ({e}); retrying'
                time.sleep(5)
                continue
            try:
                cam.configure(cam.create_preview_configuration(main={'size': (W, H), 'format': 'RGB888'}))
                cam.start()
                self.status = 'Seeing'
                self.loop(cam)
            except Exception as e:
                self.status = f'Camera stopped: {e}'
            finally:
                try:
                    cam.stop()
                    cam.close()
                except Exception:
                    pass
            time.sleep(2)

    def exposure(self, cam, dark):
        """Bright room: short exposures so a moving face stays sharp. Dark room: up to 1/15 s and full gain."""
        try:
            if dark:
                cam.set_controls({'AeExposureMode': 0, 'FrameDurationLimits': (33333, 66666)})
            else:
                cam.set_controls({'AeExposureMode': 1, 'FrameDurationLimits': (33333, 33333)})
        except Exception:
            pass

    def loop(self, cam):
        cv2, lib = self.cv2, self.lib
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        self.exposure(cam, False)
        mode_dark, t_last, checked = False, time.time(), 0.0
        while True:
            request = cam.capture_request()
            try:
                frame = request.make_array('main')
                meta = request.get_metadata()
            finally:
                request.release()
            frame = cv2.rotate(frame, cv2.ROTATE_180)            # mounted upside down
            now = time.time()
            self.fps = 0.8 * self.fps + 0.2 / max(now - t_last, 1e-3)
            t_last = now
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            self.brightness = float(gray[::8, ::8].mean())
            self.gain = float(meta.get('AnalogueGain', 0.0))
            want_dark = {'on': True, 'off': False}.get(settings.get('low_light'))
            if want_dark is None:                                # auto, with a gap so it doesn't flip back and forth
                want_dark = (self.brightness < 55 and self.gain > 6) if not mode_dark else not (self.brightness > 95 and self.gain < 4)
            if want_dark != mode_dark and now - checked > 2:
                mode_dark, checked = want_dark, now
                self.exposure(cam, mode_dark)
            small = cv2.resize(frame, (W // 2, H // 2))
            if mode_dark:                                        # lift shadows so the face finder has something to see
                lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB)
                lab[:, :, 0] = clahe.apply(lab[:, :, 0])
                small = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
            faces = [tuple(int(v) * 2 for v in f[:4]) for f in lib.find_faces(small)]
            with self.lock:
                self.frame, self.faces, self.at, self.dark = frame, faces, now, mode_dark
                self.new.notify_all()

    def latest(self):
        with self.lock:
            return self.frame, list(self.faces), self.at


# ---------------------------------------------------------------- attention
class Attention:
    """Decides where BITCH looks: sound first, then the camera, with memory of where you were."""
    SEARCH = 2.5         # after turning to a sound, look for a face this long
    HOLD = 6.0

    def __init__(self, ears_status, eyes):
        self.eyes = eyes
        self.lock = threading.Lock()
        self.state = 'idle'
        self.since = time.time()
        self.sound_target = None   # (time, base)
        self.track = None
        self.position = (0.0, -0.6)
        self.busy = False          # brain.py is making sound (its own voice must not pull the head around)
        self.quiet_at = 0.0        # when that sound ended; echoes ring on a little longer
        self.label = 'Waiting'

    def heard(self, angle, loudness):
        if not settings.get('sound_turn') or self.busy or time.time() - self.quiet_at < 0.6:
            return
        with self.lock:
            if self.state in ('tracking',):
                return               # already with someone: one sound doesn't steal the gaze
            # Mic A is on BITCH's left, so a sound toward A (negative angle) is a positive base.
            base = max(-0.9, min(0.9, -angle / DEG_BASE))
            self.sound_target = (time.time(), base)
            self._set('turning', f'Heard something {"left" if angle < 0 else "right"} ({abs(angle):.0f}°)')

    def _set(self, state, label):
        if state != self.state:
            self.since = time.time()
        self.state, self.label = state, label

    def step(self):
        """One decision. Returns (base, pitch, lean) to look at, or None to leave the body to brain.py."""
        import eyes as eyelib
        frame, faces, at = self.eyes.latest()
        now = time.time()
        with self.lock:
            fresh = faces and now - at < 0.3
            if self.track is None:
                self.track = eyelib.Tracker()
            self.track.moved_to(*self.position)
            if fresh and settings.get('follow'):
                x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
                ax = ((x + w / 2) / W - 0.5) * eyelib.FOV_X
                ay = ((y + h / 2) / H - 0.5) * eyelib.FOV_Y
                self.track.saw(now, ax, ay, w)
                self._set('tracking', 'Following a face' + (' (low light)' if self.eyes.dark else ''))
                return self.track.base, self.track.neck, self.track.lean
            if self.state == 'turning':
                t, base = self.sound_target
                if now - t < self.SEARCH:
                    self.track.base = base
                    return base, -0.6, 0.0
                self._set('idle', 'Waiting')
                return None
            if self.state in ('tracking', 'coasting') and self.track.lost(now):
                self._set('coasting', 'Lost the face: looking where it went')
                return self.track.base, self.track.neck, self.track.lean
            if self.state != 'idle':
                self._set('idle', 'Waiting')
                self.track = None
            return None

    def run(self):
        """Send the gaze to brain.py about 15 times a second while there's something to look at."""
        asked = 0.0
        while True:
            gaze = self.step()
            reply = None
            if gaze is not None:
                reply = post_brain('/gaze', {'base': round(gaze[0], 4), 'neck': round(gaze[1], 4),
                                            'lean': round(gaze[2], 4)})
            elif time.time() - asked > 0.25:          # nothing to look at: still ask whether it's talking
                asked = time.time()
                reply = post_brain('/gaze', {})
            if reply:
                busy = bool(reply.get('busy'))
                if self.busy and not busy:
                    self.quiet_at = time.time()
                self.busy = busy
                if 'base' in reply:
                    self.position = (reply['base'], reply['neck'])
            time.sleep(1 / 15)


def post_brain(path, item):
    req = urllib.request.Request(BRAIN + path, json.dumps(item).encode(),
                                 {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key()})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=0.5).read())
    except Exception:
        return None


# ---------------------------------------------------------------- what the app sees
def draw(eyes, attention, ears):
    """The picture with faces, the followed face and the last sound drawn on it."""
    import cv2
    frame, faces, _ = eyes.latest()
    if frame is None:
        return None
    view = frame.copy()
    for i, (x, y, w, h) in enumerate(sorted(faces, key=lambda f: -f[2] * f[3])):
        color = (75, 145, 196) if i == 0 and attention.state == 'tracking' else (190, 190, 190)   # kraft / grey
        cv2.rectangle(view, (x, y), (x + w, y + h), color, 2)
    cv2.drawMarker(view, (W // 2, H // 2), (255, 255, 255), cv2.MARKER_CROSS, 16, 1)
    if ears.last and time.time() - ears.last[0] < 1.5:
        angle = ears.last[1]
        cx = int(W / 2 + angle / 90 * W / 2)
        cv2.arrowedLine(view, (W // 2, H - 14), (max(8, min(W - 8, cx)), H - 14), (255, 255, 255), 2, tipLength=0.15)
    cv2.putText(view, attention.label, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
    ok, jpg = cv2.imencode('.jpg', view, [cv2.IMWRITE_JPEG_QUALITY, 70])
    return jpg.tobytes() if ok else None


def serve(ears, eyes, attention):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def allowed(self):
            given = self.headers.get('Authorization', '')
            q = parse_qs(urlparse(self.path).query).get('key', [''])[0]
            k = key()
            if k and (hmac.compare_digest(given.encode(), ('Bearer ' + k).encode()) or hmac.compare_digest(q.encode(), k.encode())):
                return True
            self.send_response(401)
            self.end_headers()
            return False

        def reply(self, code, body, kind='application/json'):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.allowed():
                return
            path = urlparse(self.path).path
            if path == '/state':
                frame, faces, at = eyes.latest()
                last = ears.last
                self.reply(200, {
                    'ears': ears.status, 'eyes': eyes.status, 'attention': attention.state,
                    'label': attention.label, 'faces': len(faces) if time.time() - at < 0.5 else 0,
                    'sound': ({'angle': round(last[1], 1), 'ago': round(time.time() - last[0], 1)} if last else None),
                    'level': round(ears.level / 2 ** 31, 4), 'dark': eyes.dark,
                    'brightness': round(eyes.brightness), 'gain': round(eyes.gain, 1), 'fps': round(eyes.fps, 1),
                    'settings': settings.all(),
                })
            elif path == '/frame':
                import cv2
                frame, _, at = eyes.latest()
                if frame is None or time.time() - at > 1:
                    self.reply(204, b'')
                    return
                ok, jpg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
                self.reply(200, jpg.tobytes(), 'image/jpeg')
            elif path == '/stream':
                self.send_response(200)
                self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=f')
                self.end_headers()
                try:
                    while True:
                        jpg = draw(eyes, attention, ears)
                        if jpg:
                            self.wfile.write(b'--f\r\nContent-Type: image/jpeg\r\n\r\n' + jpg + b'\r\n')
                        time.sleep(0.1)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            elif path == '/ears':
                q = ears.listen()
                self.send_response(200)
                self.send_header('Content-Type', 'application/octet-stream')
                self.end_headers()
                try:
                    while True:
                        self.wfile.write(q.get(timeout=5))
                except (BrokenPipeError, ConnectionResetError, queue.Empty):
                    pass
                finally:
                    ears.forget(q)
            else:
                self.reply(404, {'error': 'unknown'})

        def do_POST(self):
            if not self.allowed():
                return
            if urlparse(self.path).path != '/settings':
                self.reply(404, {'error': 'unknown'})
                return
            try:
                n = int(self.headers.get('Content-Length', '0'))
                data = json.loads(self.rfile.read(n)) if 0 < n < 2000 else {}
                self.reply(200, settings.update(data if isinstance(data, dict) else {}))
            except ValueError as e:
                self.reply(400, {'error': str(e)})

    server = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    server.daemon_threads = True
    server.serve_forever()


def main():
    eyes = Eyes()
    attention = Attention(None, eyes)
    ears = Ears(attention.heard)
    for job in (ears.run, eyes.run, attention.run):
        threading.Thread(target=job, daemon=True).start()
    print(f'BITCH senses on port {PORT}', flush=True)
    serve(ears, eyes, attention)


if __name__ == '__main__':
    main()
