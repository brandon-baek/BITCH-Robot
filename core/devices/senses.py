"""BITCH's own mics and head camera, from senses.py on the Pi (port 8766).

They show up in the app's Microphone and Camera menus as "BITCH's ears" and "BITCH's eyes".
Where BITCH looks is decided on the Pi itself (sound first, then faces, with momentum), so this
side only listens, recognizes people in the picture, and reports what the Pi senses to the app.
"""
import json
import threading
import time
import urllib.request

import cv2
import numpy as np

from .base import Device
from .robot import address
from .. import config

PORT = 8766
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _url(path):
    host, key = config.get('robot_host'), config.get('robot_key')
    if not host or not key:
        return None, None
    return f'http://{address(host)[0]}:{PORT}{path}', key


def call(path, data=None, timeout=2.0):
    """GET (or POST JSON) to senses.py. Returns the parsed JSON, raw bytes for pictures, or None."""
    url, key = _url(path)
    if not url:
        return None
    body = json.dumps(data).encode() if data is not None else None
    request = urllib.request.Request(url, body, {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    try:
        with _opener.open(request, timeout=timeout) as response:
            if response.status == 204:
                return None
            raw = response.read()
            return json.loads(raw) if response.headers.get('Content-Type', '').startswith('application/json') else raw
    except (OSError, ValueError):
        return None


class SensesState:
    """What the Pi hears and sees, polled twice a second for the app."""

    def __init__(self):
        self.state = None
        self.at = 0.0

    def run(self):
        while True:
            state = call('/state', timeout=1.5)
            if state is not None:
                self.state, self.at = state, time.monotonic()
            time.sleep(0.5)

    def snapshot(self):
        return self.state if self.state and time.monotonic() - self.at < 3 else None


senses_state = SensesState()


class RobotEars(Device):
    def __init__(self):
        super().__init__('robot-ears', "BITCH's ears", ('ears',), 'Waiting for the Pi')
        self.online = False

    def start(self):
        threading.Thread(target=self.capture, daemon=True).start()
        threading.Thread(target=senses_state.run, daemon=True).start()

    def capture(self):
        while True:
            state = senses_state.snapshot()
            self.online = bool(state and state.get('ears') == 'Listening')
            if not self.online:
                self.detail = (state or {}).get('ears') or 'Pi senses offline'
                time.sleep(1)
                continue
            if not self.hub.accepts(self.id, 'ears') or config.get('mic_muted'):
                self.detail = 'Muted' if config.get('mic_muted') else 'Standby'
                time.sleep(0.4)
                continue
            url, key = _url('/ears')
            try:
                request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + key})
                with _opener.open(request, timeout=5) as stream:
                    self.detail = 'Open · two mics on the Pi'
                    while self.hub.accepts(self.id, 'ears') and not config.get('mic_muted'):
                        data = stream.read(640)                 # 20 ms of 16 kHz 16-bit
                        if len(data) < 640:
                            break
                        self.hub.hearing.feed(self.id, np.frombuffer(data, '<i2').astype(np.float32) / 32768)
            except OSError as error:
                self.detail = f'Lost the Pi mics: {error}'
                time.sleep(2)


class RobotEyes(Device):
    def __init__(self):
        super().__init__('robot-eyes', "BITCH's eyes", ('eyes',), 'Waiting for the Pi')
        self.online = False
        self.shared = 0.0

    def share_names(self):
        """Tell the Pi who the Mac recognized, so its room map knows names, not just faces."""
        if time.monotonic() - self.shared < 0.7:
            return
        self.shared = time.monotonic()
        snap = self.hub.sight.people_snapshot() if self.hub.sight else None
        if not snap or snap.get('camera') != self.id:
            return
        faces = [{'x': round(p['center'][0], 3), 'y': round(p['center'][1], 3), 'name': p['name']}
                 for p in snap['people'] if p.get('name') and p.get('face_fresh')]
        if faces:
            threading.Thread(target=call, args=('/identify', {'faces': faces}), daemon=True).start()

    def start(self):
        threading.Thread(target=self.capture, daemon=True).start()

    def capture(self):
        while True:
            state = senses_state.snapshot()
            self.online = bool(state and state.get('eyes') == 'Seeing')
            if not self.online:
                self.detail = (state or {}).get('eyes') or 'Pi senses offline'
                time.sleep(1)
                continue
            if not self.hub.accepts(self.id, 'eyes'):
                self.detail = 'Standby'
                time.sleep(0.4)
                continue
            self.share_names()
            jpg = call('/frame', timeout=1.5)
            if isinstance(jpg, bytes):
                frame = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                if frame is not None:
                    self.detail = 'Camera on the head' + (' · low light' if state.get('dark') else '')
                    self.hub.sight.feed(self.id, frame)
            time.sleep(0.12)
