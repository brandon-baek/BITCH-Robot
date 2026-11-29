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
    POST /identify  {"faces": [{"x": 0..1, "y": 0..1, "name": str}]}: names the Mac recognized in the picture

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
    """Owns the mic pair. Hands out sound to listeners and reports sounds worth turning toward.

    Like a person, it doesn't react to loudness alone:
      startle  a sudden sound much louder than the last second (a clap, a door, a dropped cup): full turn
      voice    someone talking (speech-band sound held for a third of a second): full turn
      glance   a smaller new sound: a half turn, and back if there's nothing there
    and it gets used to things: a sound that keeps coming from the same place (a fan, a TV, music)
    counts for less each time, and wears off after half a minute of quiet from there.
    """
    FLOOR_X = {'startle': 150, 'voice': 4.0, 'glance': 8}   # times above the quiet room (a clap is ~100-700x)
    JUMP_X = 4.0                    # a startle is also this much louder than the last second
    VOICE_BLOCKS = 15               # 0.3 s of speech-like sound
    REFRACTORY = 1.2                # seconds between reactions
    HANGOVER = 10                   # 0.2 s: the gaps between words don't end a voice

    def __init__(self, on_sound):
        self.on_sound = on_sound
        self.device = None
        self.status = 'Starting'
        self.listeners = []
        self.lock = threading.Lock()
        self.level = 0.0
        self.last = None           # (time, angle, kind) of the latest reaction-worthy sound
        self.muted_until = 0.0
        self.habit = {}            # 20-degree bin -> (count, time): what it's used to hearing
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

    def used_to(self, angle, now):
        """How familiar sounds from this direction are: 1 = new, higher = ignore more."""
        count, t = self.habit.get(int((angle + 90) // 20), (0.0, now))
        count *= 0.5 ** ((now - t) / 30)                         # half-life of 30 s
        return 1 + 0.8 * count

    def got_used(self, angle, now):
        key_ = int((angle + 90) // 20)
        count, t = self.habit.get(key_, (0.0, now))
        self.habit[key_] = (count * 0.5 ** ((now - t) / 30) + 1, now)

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
        floor, recent, bg = None, None, None
        lags, voiced, onset, event_level, quiet_run = [], 0, None, 0.0, 0
        acted = 0.0
        freqs = np.fft.rfftfreq(BLOCK, 1 / RATE)
        band = (freqs > 300) & (freqs < 3400)
        while True:
            raw = proc.stdout.read(BLOCK * 8)
            if len(raw) < BLOCK * 8:
                return
            x = np.frombuffer(raw, dtype='<i4').astype(np.float64).reshape(-1, 2)
            x -= x.mean(axis=0)
            mixed = x.mean(axis=1)
            # Speech for the Mac: 48 kHz -> 16 kHz (average of 3), a little gain.
            pcm = (np.clip(mixed.reshape(-1, 3).mean(axis=1) / 2 ** 31 * 6, -1, 1) * 32767).astype('<i2').tobytes()
            with self.lock:
                for q in self.listeners:
                    try:
                        q.put_nowait(pcm)
                    except queue.Full:
                        pass
            level = float(np.sqrt((x ** 2).mean())) + 1.0
            self.level = level
            floor = level if floor is None or level < floor else floor * 1.0004     # the quiet room
            recent = level if recent is None else recent * 0.95 + level * 0.05       # about the last second
            spectrum = np.abs(np.fft.rfft(mixed)) ** 2
            speechy = spectrum[band].sum() / (spectrum.sum() + 1e-9) > 0.6
            lag, conf, X = gcc_phat(x[:, 0], x[:, 1], bg)
            now = time.time()
            loud = level / floor
            if loud < 2:
                bg = X if bg is None else bg * 0.9 + X * 0.1                        # learn the room's hum
            if now < self.muted_until:
                lags, voiced, onset = [], 0, None
                continue
            active = loud > 2.5
            quiet_run = 0 if active else quiet_run + 1
            if active and conf > 0.35:
                if onset is None:
                    onset, event_level, lags, voiced = now, 0.0, [], 0
                lags.append(lag)
                event_level = max(event_level, loud)
                voiced = voiced + 1 if speechy else voiced
                if onset and level > recent * self.JUMP_X and loud > self.FLOOR_X['startle']:
                    kind = 'startle'
                elif voiced >= self.VOICE_BLOCKS:
                    kind = 'voice'
                else:
                    continue
            elif onset is not None and quiet_run >= self.HANGOVER:
                kind = 'glance' if event_level > self.FLOOR_X['glance'] else None   # a short sound just ended
            else:
                continue
            if kind is None or now - acted < self.REFRACTORY:
                if kind is not None or quiet_run >= self.HANGOVER:
                    lags, voiced, onset = [], 0, None
                continue
            angle = self.angle(float(np.median(lags[:4])))          # the start of a sound, before echoes
            need = self.FLOOR_X[kind] * self.used_to(angle, now)
            if event_level >= need or kind == 'voice' and event_level >= need * 0.8:
                acted = now
                self.got_used(angle, now)
                self.last = (now, angle, kind)
                self.on_sound(angle, kind)
            lags, voiced, onset = [], 0, None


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


# ---------------------------------------------------------------- the room
class Person:
    def __init__(self, pid, yaw, pitch, size, now):
        self.id, self.yaw, self.pitch, self.size = pid, yaw, pitch, size
        self.first = self.seen = now
        self.name = None
        self.spoke = 0.0           # last time a voice came from where they are
        self.gone = False          # BITCH looked at their spot and they weren't there
        self.vyaw = 0.0

    def info(self, now):
        return {'id': self.id, 'name': self.name, 'yaw': round(self.yaw, 1), 'pitch': round(self.pitch, 1),
                'seen': round(now - self.seen, 1), 'here': not self.gone, 'talking': now - self.spoke < 2}


class World:
    """BITCH's picture of the room, in directions around its base (degrees, + is its left).

    People stay where they were last seen even when the head turns away, like object permanence.
    They only leave the map when BITCH looks at their spot and finds it empty, or after a long time.
    A panorama of small pictures remembers what each direction looked like."""
    MATCH = 14.0                   # degrees: the same person if this close to where they were
    FORGET_GONE, FORGET = 600, 3 * 3600

    def __init__(self):
        self.lock = threading.Lock()
        self.people = {}
        self.next = 1
        self.panorama = {}         # 15-degree bin -> (time, jpeg)

    def see(self, now, faces, view_yaw, view_pitch, fov_x, fov_y):
        """faces: [(yaw, pitch, size)] in room directions. Returns the person id for each face."""
        with self.lock:
            ids, taken = [], set()
            for yaw, pitch, size in faces:
                best, dist = None, self.MATCH
                for p in self.people.values():
                    if p.id in taken:
                        continue
                    guess = p.yaw + p.vyaw * min(1.0, now - p.seen)
                    d = math.hypot(guess - yaw, (p.pitch - pitch) * 0.7)
                    if d < dist:
                        best, dist = p, d
                if best is None:
                    best = Person(self.next, yaw, pitch, size, now)
                    self.people[best.id] = best
                    self.next += 1
                else:
                    dt = max(1e-3, now - best.seen)
                    if dt < 0.5:
                        best.vyaw += ((yaw - best.yaw) / dt - best.vyaw) * 0.3
                    else:
                        best.vyaw = 0.0
                    best.yaw, best.pitch, best.size = yaw, pitch, size
                best.seen, best.gone = now, False
                taken.add(best.id)
                ids.append(best.id)
            # Negative evidence: looking straight at someone's spot for a while and they aren't there.
            for p in self.people.values():
                if p.id in taken or p.gone:
                    continue
                in_view = abs(p.yaw - view_yaw) < fov_x / 2 - 5 and abs(p.pitch - view_pitch) < fov_y / 2 - 4
                if in_view and now - p.seen > 2.5:
                    p.gone = True
            for pid in [p.id for p in self.people.values()
                        if now - p.seen > (self.FORGET_GONE if p.gone else self.FORGET)]:
                del self.people[pid]
            return ids

    def heard(self, now, yaw):
        """Who is probably talking: the nearest person still believed here, if close to the sound."""
        with self.lock:
            here = [p for p in self.people.values() if not p.gone]
            p = min(here, key=lambda p: abs(p.yaw - yaw), default=None)
            if p and abs(p.yaw - yaw) < 25:
                p.spoke = now
                return p
            return None

    def name(self, pid, name):
        with self.lock:
            if pid in self.people:
                for other in self.people.values():
                    if other.name == name and other.id != pid:
                        other.name = None              # one person per name
                self.people[pid].name = name

    def get(self, pid):
        with self.lock:
            return self.people.get(pid)

    def remember_view(self, yaw, jpeg, now):
        with self.lock:
            self.panorama[int(round(yaw / 15))] = (now, jpeg)

    def snapshot(self, now):
        with self.lock:
            return {'people': [p.info(now) for p in sorted(self.people.values(), key=lambda p: p.yaw)],
                    'views': sorted(k * 15 for k in self.panorama)}


# ---------------------------------------------------------------- attention
class Attention:
    """Decides where BITCH looks, using the room map:
    - a voice or a startling sound turns it there, aiming at whoever it remembers in that spot
    - a camera face becomes a person in the room; it keeps following the person it's with,
      and switches to someone else in view when they start talking
    - when the face is lost it chases its motion, holds, then lets go, but the person stays on the map
    """
    SEARCH = {'startle': 2.5, 'voice': 3.0, 'glance': 1.3}
    SWITCH_AFTER = 2.0         # seconds with one person before a talker elsewhere can pull the gaze

    def __init__(self, ears_status, eyes):
        self.eyes = eyes
        self.world = World()
        self.lock = threading.Lock()
        self.state = 'idle'
        self.since = time.time()
        self.sound_target = None   # (time, base, pitch or None, kind)
        self.focus = None          # person id BITCH is with
        self.track = None
        self.position = (0.0, -0.6)
        self.busy = False
        self.quiet_at = 0.0
        self.label = 'Waiting'
        self.last_view = 0.0

    def heard(self, angle, kind):
        """A sound worth turning toward. Mic A is on BITCH's left, so a negative angle is a positive yaw."""
        if self.busy or time.time() - self.quiet_at < 0.6:
            return
        now = time.time()
        yaw = -angle
        who = self.world.heard(now, yaw) if kind == 'voice' else None
        if not settings.get('sound_turn'):
            return
        with self.lock:
            if self.state == 'tracking':
                same = who is not None and who.id == self.focus
                if kind == 'glance' or same or (kind == 'voice' and now - self.since < self.SWITCH_AFTER):
                    return                     # with someone: small sounds and their own voice don't move it
            if kind == 'glance':
                here = self.position[0] * DEG_BASE
                yaw = here + (yaw - here) * 0.5          # a glance: half way, eyes first
            base = max(-0.9, min(0.9, (who.yaw if who else yaw) / DEG_BASE))
            pitch = (who.pitch / DEG_NECK) if who else None
            self.sound_target = (now, base, pitch, kind)
            name = (who.name or 'someone') if who else None
            side = 'left' if angle < 0 else 'right'
            self._set('turning', {'voice': f'Turning to {name}' if name else f'Someone talking on the {side}',
                                  'startle': f'Startled: a sound on the {side}',
                                  'glance': f'Glancing {side}'}[kind])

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
            view_yaw, view_pitch = self.position[0] * DEG_BASE, self.position[1] * DEG_NECK
            fresh = bool(faces) and now - at < 0.3
            ids, angles = [], []
            if fresh:
                for x, y, w, h in faces:
                    ax = ((x + w / 2) / W - 0.5) * eyelib.FOV_X
                    ay = ((y + h / 2) / H - 0.5) * eyelib.FOV_Y
                    angles.append((ax, ay, w))
                ids = self.world.see(now, [(view_yaw - ax, view_pitch - ay, w) for ax, ay, w in angles],
                                     view_yaw, view_pitch, eyelib.FOV_X, eyelib.FOV_Y)
            elif now - at < 0.3:
                self.world.see(now, [], view_yaw, view_pitch, eyelib.FOV_X, eyelib.FOV_Y)
            if frame is not None and now - self.last_view > 2 and abs(self.position[0] * DEG_BASE - view_yaw) < 1:
                self.last_view = now
                self.remember(frame, view_yaw, now)
            if self.track is None:
                self.track = eyelib.Tracker()
            self.track.moved_to(*self.position)
            if ids and settings.get('follow'):
                pick = self.choose(ids, now)
                ax, ay, w = angles[ids.index(pick)]
                if pick != self.focus:
                    self.track = eyelib.Tracker()
                    self.track.moved_to(*self.position)
                self.focus = pick
                self.track.saw(now, ax, ay, w)
                who = self.world.get(pick)
                name = who.name if who and who.name else 'someone'
                others = len(ids) - 1
                self._set('tracking', f'Looking at {name}' + (f' (+{others} more)' if others else '')
                          + (' · low light' if self.eyes.dark else ''))
                return self.track.base, self.track.neck, self.track.lean
            if self.state == 'turning':
                t, base, pitch, kind = self.sound_target
                if now - t < self.SEARCH[kind]:
                    self.track.base = base
                    return base, (pitch if pitch is not None else self.position[1]), 0.0
                self._set('idle', 'Waiting')
                return None
            if self.state in ('tracking', 'coasting') and self.track.lost(now):
                self._set('coasting', 'Lost sight: looking where they went')
                return self.track.base, self.track.neck, self.track.lean
            if self.state != 'idle':
                who = self.world.get(self.focus) if self.focus else None
                self._set('idle', f'Remembers {who.name or "someone"} at {abs(who.yaw):.0f}° '
                          f'{"left" if who.yaw > 0 else "right"}' if who and not who.gone else 'Waiting')
                self.track = None
            return None

    def choose(self, ids, now):
        """Who to look at among the faces in view: someone who just started talking, else the person
        it's already with, else the closest."""
        people = [self.world.get(i) for i in ids]
        talking = [p for p in people if p and now - p.spoke < 1.5 and p.id != self.focus]
        if talking and now - self.since > self.SWITCH_AFTER:
            return talking[0].id
        if self.focus in ids:
            return self.focus
        return max(people, key=lambda p: p.size if p else 0).id

    def remember(self, frame, yaw, now):
        try:
            import cv2
            ok, jpg = cv2.imencode('.jpg', cv2.resize(frame, (160, 120)), [cv2.IMWRITE_JPEG_QUALITY, 60])
            if ok:
                self.world.remember_view(yaw, jpg.tobytes(), now)
        except Exception:
            pass

    def identify(self, names):
        """The Mac recognized faces in the current picture: [{'x': 0..1, 'y': 0..1, 'name': str}]."""
        import eyes as eyelib
        now = time.time()
        view_yaw, view_pitch = self.position[0] * DEG_BASE, self.position[1] * DEG_NECK
        for item in names:
            yaw = view_yaw - (float(item['x']) - 0.5) * eyelib.FOV_X
            pitch = view_pitch - (float(item['y']) - 0.5) * eyelib.FOV_Y
            with self.world.lock:
                here = [p for p in self.world.people.values() if now - p.seen < 2]
                p = min(here, key=lambda p: math.hypot(p.yaw - yaw, p.pitch - pitch), default=None)
            if p and math.hypot(p.yaw - yaw, p.pitch - pitch) < 10 and isinstance(item.get('name'), str):
                self.world.name(p.id, item['name'][:40])

    def run(self):
        """Send the gaze to brain.py about 15 times a second while there's something to look at."""
        asked = 0.0
        while True:
            gaze = self.step()
            reply = None
            if gaze is not None:
                reply = post_brain('/gaze', {'base': round(gaze[0], 4), 'neck': round(gaze[1], 4),
                                            'lean': round(gaze[2], 4)})
            elif time.time() - asked > 0.25:          # nothing to look at: still ask where it is and if it's talking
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
    people = attention.world.snapshot(time.time())['people']
    here = attention.position[0] * DEG_BASE
    for p in people:                  # who it remembers, and where, along the top edge
        cx = int(W / 2 - (p['yaw'] - here) / 90 * W / 2)
        if 0 <= cx < W:
            cv2.putText(view, p['name'] or f"#{p['id']}", (max(4, cx - 20), 48), cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                        (255, 255, 255) if p['here'] else (140, 140, 140), 1)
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
                    'sound': ({'angle': round(last[1], 1), 'kind': last[2], 'ago': round(time.time() - last[0], 1)}
                              if last else None),
                    'world': attention.world.snapshot(time.time()),
                    'facing': round(attention.position[0] * DEG_BASE, 1),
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
            path = urlparse(self.path).path
            try:
                n = int(self.headers.get('Content-Length', '0'))
                data = json.loads(self.rfile.read(n)) if 0 < n < 20000 else {}
                if path == '/settings':
                    self.reply(200, settings.update(data if isinstance(data, dict) else {}))
                elif path == '/identify' and isinstance(data, dict) and isinstance(data.get('faces'), list):
                    attention.identify([f for f in data['faces'][:12] if isinstance(f, dict)])
                    self.reply(200, {'ok': True})
                else:
                    self.reply(404, {'error': 'unknown'})
            except (ValueError, TypeError, KeyError) as e:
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
