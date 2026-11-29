"""Two-mic direction test for BITCH (INMP441 pair on I2S).

    python3 ~/ears.py 35          # mic spacing in cm (default 15)
    python3 ~/ears.py 35 40       # also: how much louder than the room a sound must be (default 30)
    python3 ~/ears.py 35 center   # 3-step clap calibration (ahead, far A side, far B side); saved for next time
    python3 ~/ears.py 35 turn     # BITCH turns toward each sound (needs the brain service running)

Mic A (L/R to GND) is the left channel, mic B (L/R to 3.3V) the right.
Angle: 0 = straight ahead, negative = toward mic A, positive = toward mic B.
Two mics can't tell front from back.
"""
import json, os, subprocess, sys, time, urllib.request, numpy as np

RATE, CHUNK = 48000, 1024                 # about 21 ms per reading, short enough to catch one clap
SPACING = float(sys.argv[1]) / 100 if len(sys.argv) > 1 else 0.15
SOUND = 343.0
MAX_LAG = int(SPACING * 1.4 / SOUND * RATE) + 1   # room for a spacing guess that is a bit short
CENTER = 'center' in sys.argv[2:]
TURN = 'turn' in sys.argv[2:]
_nums = [a for a in sys.argv[2:] if a.replace('.', '', 1).isdigit()]
LOUD = float(_nums[0]) if _nums else 30   # how much louder than the quiet room
SAVE = os.path.expanduser('~/.bitch-pi/ears.json')
try:
    CAL = json.load(open(SAVE))                        # offset: lag straight ahead; reach_a/reach_b: lag at each side
except (OSError, ValueError):
    CAL = {}
OFFSET = CAL.get('offset', 0.0)
STEPS = [('ahead', 'Stand straight in front of BITCH and clap 5 times, a second apart.'),
         ('a', 'Now go all the way to the MIC A side, in line with both mics, and clap 5 times.'),
         ('b', 'Now go all the way to the MIC B side, in line with both mics, and clap 5 times.')]
LONG = 15                                                  # a long sound reports every ~0.3 s


def card():
    out = subprocess.run(['arecord', '-l'], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if 'googlevoi' in line:
            return line.split(':')[0].split()[-1]
    sys.exit('Mic card not found. Is dtoverlay=googlevoicehat-soundcard in /boot/firmware/config.txt?')


def cross(a, b):
    n = 2 * len(a)
    return np.fft.rfft(a, n) * np.conj(np.fft.rfft(b, n))


def delay(X, background=None):
    """GCC-PHAT on the speech band: how many samples b lags a, and how sure.
    The room's steady background (hum, electrical noise that hits both mics at once) is subtracted first."""
    if background is not None:
        X = X - background
    n = 2 * (len(X) - 1)
    f = np.fft.rfftfreq(n, 1 / RATE)
    X[(f < 300) | (f > 5000)] = 0            # drop hum and hiss, which line up at zero lag
    cc = np.fft.irfft(X / (np.abs(X) + 1e-12), n)
    cc = np.concatenate((cc[-MAX_LAG:], cc[:MAX_LAG + 1]))
    i = int(np.argmax(cc))
    return i - MAX_LAG, cc[i] / (np.abs(cc).mean() * 8 + 1e-12)


def show(angle, n, loud):
    pos = int((angle + 90) / 180 * 20)
    line = ''.join('●' if i == pos else '·' for i in range(21))
    if abs(angle) < 15:
        word = 'AHEAD'
    elif angle < 0:
        word = 'MIC A side' + (' (far)' if angle < -60 else '')
    else:
        word = 'MIC B side' + (' (far)' if angle > 60 else '')
    print(f'A  {line}  B    {angle:+4.0f}°   {word}   {loud:5.0f}x louder than the room')


BASE_MAX = 0.9                        # brain.py's limit for the base (about 80 degrees)
_last_turn = [0.0]


def turn_to(angle):
    """Ask the Pi's brain to turn the base toward the sound. Mic A is on BITCH's left, and a
    positive base value turns left, so a sound toward A (negative angle) means a positive base."""
    if time.time() - _last_turn[0] < 0.8:
        return                                     # let the last turn land first
    _last_turn[0] = time.time()
    base = max(-BASE_MAX, min(BASE_MAX, -angle / 90))
    body = json.dumps({'mode': 'notice', 'base': base, 'neck': -0.6}).encode()
    headers = {'Content-Type': 'application/json'}
    try:   # the Pi's own pairing key, which only programs on this Pi can read
        headers['Authorization'] = 'Bearer ' + open(os.path.expanduser('~/.bitch-pi/robot.key')).read().strip()
    except OSError:
        pass
    req = urllib.request.Request('http://127.0.0.1:8765/look', body, headers)
    try:
        urllib.request.urlopen(req, timeout=1).read()
    except Exception as e:
        print(f'  (could not turn: {e}. Is the brain running? bash ~/BITCH-Robot/update.sh starts it)')


def report(burst, peak, centers):
    # Trust the start of a sound: the direct path arrives first, echoes off walls and the desk
    # arrive a few milliseconds later and pull later readings the wrong way.
    lag = float(np.median(burst[:3]))
    if CENTER:
        centers.append(lag)
        step = len(centers) // 5 if len(centers) % 5 else len(centers) // 5 - 1
        print(f'  clap {(len(centers) - 1) % 5 + 1}: {lag:+.0f}')
        if len(centers) % 5 == 0:
            if step + 1 < len(STEPS):
                print(STEPS[step + 1][1])
                return
            ahead, a, b = (float(np.median(centers[i * 5:i * 5 + 5])) for i in range(3))
            reach_a, reach_b = ahead - a, b - ahead
            if reach_a < 3 or reach_b < 3:
                print('The side claps did not come out on their own sides. Check you went A then B, and try again.')
                raise KeyboardInterrupt
            os.makedirs(os.path.dirname(SAVE), exist_ok=True)
            json.dump({'offset': ahead, 'reach_a': reach_a, 'reach_b': reach_b}, open(SAVE, 'w'))
            spacing_cm = (reach_a + reach_b) / 2 / RATE * SOUND * 100
            print(f'Saved. Ahead was {ahead:+.0f} off; the sides reach {reach_a:.0f} and {reach_b:.0f}.')
            print(f'That means your mics are about {spacing_cm:.0f} cm apart (as sound sees it).')
            raise KeyboardInterrupt
        return
    rel = lag - OFFSET
    if 'reach_a' in CAL:                    # measured: each side's full reach is 90 degrees
        s = np.clip(rel / (CAL['reach_a'] if rel < 0 else CAL['reach_b']), -1, 1)
        angle = float(np.degrees(np.arcsin(s)))
        show(angle, len(burst), peak)
        if TURN:
            turn_to(angle)
        return
    s = np.clip((lag - OFFSET) / RATE * SOUND / SPACING, -1, 1)
    angle = float(np.degrees(np.arcsin(s)))
    show(angle, len(burst), peak)
    if TURN:
        turn_to(angle)


def main():
    c = card()
    cmd = ['arecord', '-q', '-D', f'plughw:{c}', '-c', '2', '-r', str(RATE), '-f', 'S32_LE', '-t', 'raw']
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    print(f'Listening (mics {SPACING*100:.0f} cm apart). Talk or clap from different sides. Ctrl+C to stop.')
    noise, burst, bg, peak, centers = None, [], None, 0, []
    if CENTER:
        print('Calibrating in 3 steps. Wait 3 seconds in silence first.')
        print(STEPS[0][1])
    try:
        while True:
            raw = p.stdout.read(CHUNK * 8)
            if len(raw) < CHUNK * 8:
                break
            x = np.frombuffer(raw, dtype='<i4').astype(np.float64).reshape(-1, 2)
            x -= x.mean(axis=0)
            level = np.sqrt((x ** 2).mean())
            if noise is None or level < noise:
                noise = level
            else:
                noise *= 1.0005                   # the quiet floor drifts up slowly
            X = cross(x[:, 0], x[:, 1])
            if level > max(noise * LOUD, 1e6):
                lag, conf = delay(X, bg)
                if conf > 0.4:                    # a clear peak, not a guess
                    burst.append(lag); peak = max(peak, level / noise)
                if len(burst) >= LONG:            # talking: don't wait for a pause
                    report(burst, peak, centers)
                    burst, peak = [], 0
                continue
            bg = X if bg is None else bg * 0.9 + X * 0.1   # learn the quiet room
            if burst:                             # the sound just ended: one answer for it
                report(burst, peak, centers)
                burst, peak = [], 0
    except KeyboardInterrupt:
        pass
    finally:
        p.terminate()


if __name__ == '__main__':
    main()
