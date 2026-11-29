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
BASE_MAX, NECK_RANGE = 0.9, (-0.88, -0.43)
GAIN = 0.85                          # how much of the error to fix per step (lower = calmer)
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


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else 'watch'
    cam = Picamera2()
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
    base, neck, lean, last_face = 0.0, -0.6, 0.0, 0.0
    if mode == 'follow':
        base, neck = look(base, neck)
    server = ThreadingHTTPServer(('0.0.0.0', 8090), Live)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print('Looking for faces. Live view: http://raspberrypi.local:8090   Ctrl+C to stop.')
    seen = 0
    try:
        while True:
            frame = cam.capture_array()
            if FLIP:
                frame = cv2.rotate(frame, cv2.ROTATE_180)
            faces = find_faces(cv2.resize(frame, (W // SMALL, H // SMALL)))
            faces = [tuple(int(v) * SMALL for v in f) for f in faces]
            if len(faces) == 0:
                publish(frame, [], None)
                if seen:
                    print('  lost the face (holding the gaze)')
                seen = 0
                if mode == 'follow' and time.time() - last_face < 6:
                    look(base, neck, lean)          # hold the gaze for a moment instead of giving up
                continue
            last_face = time.time()
            chosen = max(faces, key=lambda f: f[2] * f[3])        # the closest face
            publish(frame, faces, chosen)
            x, y, w, h = chosen
            dx = (x + w / 2) / W - 0.5                         # -0.5 left .. +0.5 right of the picture
            dy = (y + h / 2) / H - 0.5                         # -0.5 top .. +0.5 bottom
            ax, ay = dx * FOV_X, dy * FOV_Y                    # degrees off center
            seen += 1
            side = 'centered' if abs(ax) < 4 else ('to its right' if ax > 0 else 'to its left')
            print(f'face {side:12s}  {ax:+5.1f}° across  {ay:+5.1f}° down   ({len(faces)} face{"s" * (len(faces) > 1)})')
            if mode == 'follow':
                if abs(ax) > 3:   # a face right of center means turn right: a lower base value
                    base = max(-BASE_MAX, min(BASE_MAX, base - GAIN * ax / DEG_BASE))
                if abs(ay) > 3:   # a face low in the picture means look down: a lower neck value
                    neck = max(NECK_RANGE[0], min(NECK_RANGE[1], neck - GAIN * ay / DEG_NECK))
                lean += (lean_for(w) - lean) * 0.2           # ease into the new distance
                base, neck = look(base, neck, lean)
    except KeyboardInterrupt:
        pass
    finally:
        cam.stop()


if __name__ == '__main__':
    main()
