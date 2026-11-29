"""BITCH's own eyes: the Pi camera finds faces and the robot keeps looking at them.

    python3 ~/BITCH-Robot/eyes.py           # prints where the face is
    python3 ~/BITCH-Robot/eyes.py follow    # BITCH turns and nods to keep the face centered
    Live view while it runs: open http://raspberrypi.local:8090 on your phone or Mac (same Wi-Fi).
    python3 ~/BITCH-Robot/eyes.py snap      # saves one photo to ~/eyes.jpg (check the picture is the right way up)

Needs: sudo apt install -y python3-opencv opencv-data python3-picamera2
The camera sits on top of the head with its connector up, so every frame is turned 180 degrees.
"""
import json, math, os, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2
from picamera2 import Picamera2

W, H = 640, 480
FOV_X, FOV_Y = 54.0, 41.0            # OV5647 field of view, degrees
DEG_BASE, DEG_NECK = 90.0, 45.0      # degrees per desk.py unit (base, neck)
BASE_MAX, NECK_RANGE = 0.9, (-1.45, -0.2)   # in tracking, the 'neck' value is the head's pitch
FLIP = True                          # camera mounted upside down

def _model(name):
    for folder in ('/usr/share/opencv4/haarcascades/', getattr(getattr(cv2, 'data', None), 'haarcascades', '')):
        if folder and os.path.exists(folder + name):
            return cv2.CascadeClassifier(folder + name)
    return None


FRONT = _model('haarcascade_frontalface_default.xml')
SIDE = _model('haarcascade_profileface.xml')      # faces turned to the side
SMALL = 2                                         # find faces on a half-size picture: about 4x faster

# YuNet: a small neural face finder (the same one the Mac uses). Far steadier than the old cascades,
# and it still finds faces turned partly away or tilted. The model file ships in the repo.
YUNET_FILE = os.path.expanduser('~/.bitch-pi/face_detection_yunet_2023mar.onnx')
YUNET_URL = ('https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/'
             'face_detection_yunet/face_detection_yunet_2023mar.onnx')
if not os.path.exists(YUNET_FILE):           # one-time download (about 230 KB), not kept in the repo
    try:
        os.makedirs(os.path.dirname(YUNET_FILE), exist_ok=True)
        print('Downloading the face finder model (one time)...')
        urllib.request.urlretrieve(YUNET_URL, YUNET_FILE + '.part')
        os.replace(YUNET_FILE + '.part', YUNET_FILE)
    except Exception as e:
        print(f'  could not download it ({e}); using the basic face finder')
YUNET = None
if hasattr(cv2, 'FaceDetectorYN') and os.path.exists(YUNET_FILE):
    YUNET = cv2.FaceDetectorYN.create(YUNET_FILE, '', (W // SMALL, H // SMALL), 0.6, 0.3, 20)


def find_faces(small):
    if YUNET is not None:
        _, found = YUNET.detect(small)
        return [] if found is None else [tuple(int(v) for v in f[:4]) for f in found]
    gray = cv2.equalizeHist(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY))
    faces = list(FRONT.detectMultiScale(gray, 1.15, 5, minSize=(20, 20)))
    if not faces and SIDE is not None:        # turned away? try a face in profile, both ways
        faces = list(SIDE.detectMultiScale(gray, 1.15, 7, minSize=(24, 24)))
        flipped = SIDE.detectMultiScale(cv2.flip(gray, 1), 1.15, 7, minSize=(24, 24))
        faces += [(gray.shape[1] - x - w, y, w, h) for x, y, w, h in flipped]
    return faces


FACE_AT_1M = 100        # face width in pixels about 1 m away
LEAN_MAX = 0.35         # brain.py allows up to 0.5


LIVE = {'jpg': None}
PAGE = b"""<!doctype html><title>BITCH sees</title><body style="margin:0;background:#1d2433;display:grid;place-items:center;height:100vh">
<img src="/stream" style="max-width:100vw;max-height:100vh"></body>"""


class Live(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path != '/stream':
            self.send_response(200); self.send_header('Content-Type', 'text/html'); self.end_headers()
            self.wfile.write(PAGE); return
        self.send_response(200)
        self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=f')
        self.end_headers()
        try:
            while True:
                jpg = LIVE['jpg']
                if jpg:
                    self.wfile.write(b'--f\r\nContent-Type: image/jpeg\r\n\r\n' + jpg + b'\r\n')
                time.sleep(0.1)
        except (BrokenPipeError, ConnectionResetError):
            pass


def publish(frame, faces, chosen):
    """Draw what BITCH sees: green = the face it follows, grey = other faces."""
    view = frame.copy()
    for f in faces:
        x, y, w, h = f
        color = (90, 200, 90) if f == chosen else (160, 160, 160)
        cv2.rectangle(view, (x, y), (x + w, y + h), color, 2)
    cv2.drawMarker(view, (W // 2, H // 2), (255, 255, 255), cv2.MARKER_CROSS, 18, 1)
    ok, jpg = cv2.imencode('.jpg', view, [cv2.IMWRITE_JPEG_QUALITY, 70])
    if ok:
        LIVE['jpg'] = jpg.tobytes()


def lean_for(width):
    """Far away (small face): lean in. Very close (big face): lean back. Positive arm = lower = forward."""
    return max(-LEAN_MAX, min(LEAN_MAX, 0.3 * math.log2(FACE_AT_1M / max(width, 1))))


def look(base, neck, lean=0.0):
    """Ask brain.py to look this way; returns where the body actually is."""
    headers = {'Content-Type': 'application/json'}
    try:
        headers['Authorization'] = 'Bearer ' + open(os.path.expanduser('~/.bitch-pi/robot.key')).read().strip()
    except OSError:
        pass
    body = json.dumps({'mode': 'track', 'base': base, 'neck': neck, 'lean': round(lean, 3)}).encode()
    req = urllib.request.Request('http://127.0.0.1:8765/look', body, headers)
    try:
        reply = json.loads(urllib.request.urlopen(req, timeout=1).read())
        return reply.get('base', base), reply.get('neck', neck)
    except Exception as e:
        print(f'  (could not move: {e})')
        return base, neck


class Tracker:
    """Keeps the face's direction in the room (not just in the picture), with a velocity, so BITCH
    aims a little ahead of a moving face and keeps going the same way for a moment when it loses it."""
    LEAD = 0.12          # aim this many seconds ahead (covers camera delay); small, or it swings
    FAST_LEAD = 0.22     # for a face moving quickly, aim further ahead
    COAST = 1.2          # after losing the face, keep following its motion this long
    HOLD = 6.0           # then hold the gaze this long before giving up

    def __init__(self):
        self.base, self.neck, self.lean = 0.0, -0.6, 0.0
        self.body = [0.0, self.neck * DEG_NECK]      # where the head really points, as brain.py reports it
        self.yaw = self.pitch = None                 # face direction in the room, degrees
        self.vyaw = self.vpitch = 0.0
        self.t = self.seen_at = 0.0
        self.dist_lean = 0.0
        self.seen_yaw = self.seen_pitch = None

    def moved_to(self, base, neck):
        """brain.py's answer to each look: where the servos actually are right now."""
        self.body = [base * DEG_BASE, neck * DEG_NECK]

    def _body(self, now):
        return min(0.3, now - self.t) if self.t else 0.0

    def saw(self, now, ax, ay, width):
        dt = self._body(now)
        yaw, pitch = self.body[0] - ax, self.body[1] - ay     # base +left, neck +up
        gap = now - self.seen_at
        if self.yaw is not None and 0 < dt < 0.5 and gap < 0.5:
            vy, vp = (yaw - self.yaw) / dt, (pitch - self.pitch) / dt
            self.vyaw += (max(-120, min(120, vy)) - self.vyaw) * 0.35
            self.vpitch += (max(-60, min(60, vp)) - self.vpitch) * 0.35
        elif self.yaw is not None and self.seen_yaw is not None and 0.05 < gap < 2.0:
            # Found again after losing it: how far it went while unseen is its speed. Start at that
            # speed straight away instead of creeping up to it.
            self.vyaw = max(-120, min(120, (yaw - self.seen_yaw) / gap))
            self.vpitch = max(-60, min(60, (pitch - self.seen_pitch) / gap))
        self.seen_yaw, self.seen_pitch = yaw, pitch
        self.yaw, self.pitch, self.t, self.seen_at = yaw, pitch, now, now
        self.dist_lean += (lean_for(width) - self.dist_lean) * 0.2
        # Only lead a face that is clearly moving; a still face gets no prediction at all.
        speed = abs(self.vyaw)
        lead_y = self.vyaw * (self.FAST_LEAD if speed > 45 else self.LEAD) if speed > 20 else 0.0
        if abs(ax) > 0.33 * FOV_X:                    # about to leave the picture: get ahead of it
            lead_y -= 0.3 * ax
        lead_p = self.vpitch * self.LEAD if abs(self.vpitch) > 20 else 0.0
        if abs(ax) < 3 and abs(ay) < 3 and not (lead_y or lead_p):
            return                                    # close enough: stay put instead of hunting
        self._aim(yaw + lead_y, pitch + lead_p)

    def lost(self, now):
        """Returns True while it should keep moving or holding."""
        if self.yaw is None or now - self.seen_at > self.HOLD:
            return False
        dt = self._body(now)
        self.t = now
        if now - self.seen_at < self.COAST:            # keep going the way the face was moving, slowing down
            self.yaw += self.vyaw * dt
            self.pitch += self.vpitch * dt
            self.vyaw *= 0.8
            self.vpitch *= 0.8
            self._aim(self.yaw, self.pitch)
        return True

    def _aim(self, yaw, pitch):
        self.base = max(-BASE_MAX, min(BASE_MAX, yaw / DEG_BASE))
        want = pitch / DEG_NECK
        # brain.py decides how much of the pitch comes from the neck and how much from leaning the arm.
        self.neck = max(NECK_RANGE[0], min(NECK_RANGE[1], want))
        self.lean = self.dist_lean


def only_one():
    """The camera can only be open in one program. Stop an earlier eyes.py that is still running,
    even one paused with Ctrl+Z (a paused program ignores a polite stop until it is woken)."""
    me, parent = os.getpid(), os.getppid()
    def others():
        out = os.popen("pgrep -f 'python3.*eyes.py'").read().split()
        return [int(p) for p in out if p.isdigit() and int(p) not in (me, parent)]
    found = others()
    for sig in (18, 15):                     # SIGCONT wakes a paused copy, then SIGTERM stops it
        for pid in found:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
    for _ in range(30):
        if not others():
            break
        time.sleep(0.1)
    for pid in others():                     # still there after 3 s: force it
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    if found:
        print('Stopped an earlier eyes.py that still had the camera.')
        time.sleep(1.0)


def open_camera():
    for attempt in range(5):
        try:
            return Picamera2()
        except RuntimeError:
            if attempt == 4:
                sys.exit('The camera is busy in another program. Close it (or reboot the Pi) and try again.')
            time.sleep(1.0)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else 'watch'
    only_one()
    cam = open_camera()
    cam.configure(cam.create_preview_configuration(main={'size': (W, H), 'format': 'RGB888'}))
    cam.start()
    time.sleep(1.5)                                  # let exposure settle
    if mode == 'snap':
        frame = cam.capture_array()
        if FLIP:
            frame = cv2.rotate(frame, cv2.ROTATE_180)
        cv2.imwrite(os.path.expanduser('~/eyes.jpg'), frame)
        print('Saved ~/eyes.jpg')
        return
    print('Face finder:', 'YuNet' if YUNET is not None else 'basic cascades')
    if FRONT is None and YUNET is None:
        sys.exit('Face model not found. Run: sudo apt install -y opencv-data')
    try:   # short exposures, so a moving face isn't a blur (picture gets a little grainier in a dark room)
        cam.set_controls({'AeExposureMode': 1})
    except Exception:
        pass
    track = Tracker()
    if mode == 'follow':
        track.moved_to(*look(track.base, track.neck))
    server = ThreadingHTTPServer(('0.0.0.0', 8090), Live)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print('Looking for faces. Live view: http://raspberrypi.local:8090   Ctrl+C to stop.')
    seen = 0
    try:
        while True:
            frame = cam.capture_array()
            now = time.time()
            if FLIP:
                frame = cv2.rotate(frame, cv2.ROTATE_180)
            faces = find_faces(cv2.resize(frame, (W // SMALL, H // SMALL)))
            faces = [tuple(int(v) * SMALL for v in f) for f in faces]
            if len(faces) == 0:
                publish(frame, [], None)
                if seen:
                    print('  lost the face: following where it was heading')
                seen = 0
                if mode == 'follow' and track.lost(now):
                    track.moved_to(*look(track.base, track.neck, track.lean))
                continue
            chosen = max(faces, key=lambda f: f[2] * f[3])        # the closest face
            publish(frame, faces, chosen)
            x, y, w, h = chosen
            ax = ((x + w / 2) / W - 0.5) * FOV_X                 # degrees right of the picture's center
            ay = ((y + h / 2) / H - 0.5) * FOV_Y                 # degrees below it
            seen += 1
            side = 'centered' if abs(ax) < 4 else ('to its right' if ax > 0 else 'to its left')
            print(f'face {side:12s}  {ax:+5.1f}° across  {ay:+5.1f}° down   moving {track.vyaw:+4.0f}°/s')
            if mode == 'follow':
                track.saw(now, ax, ay, w)
                track.moved_to(*look(track.base, track.neck, track.lean))
    except KeyboardInterrupt:
        pass
    finally:
        cam.stop()


if __name__ == '__main__':
    main()
