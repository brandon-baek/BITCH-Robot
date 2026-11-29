"""Two-mic direction test for BITCH (INMP441 pair on I2S).

    python3 ~/ears.py            # prints where sound comes from
    python3 ~/ears.py 18         # mic spacing in cm (default 15)

Mic A (L/R to GND) is the left channel, mic B (L/R to 3.3V) the right.
Angle: 0 = straight ahead, negative = toward mic A, positive = toward mic B.
Two mics can't tell front from back.
"""
import subprocess, sys, numpy as np

RATE, CHUNK = 48000, 1024                 # about 21 ms per reading, short enough to catch one clap
SPACING = float(sys.argv[1]) / 100 if len(sys.argv) > 1 else 0.15
SOUND = 343.0
MAX_LAG = int(SPACING / SOUND * RATE) + 1
LOUD = float(sys.argv[2]) if len(sys.argv) > 2 else 12   # how much louder than the quiet room a sound must be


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


def main():
    c = card()
    cmd = ['arecord', '-q', '-D', f'plughw:{c}', '-c', '2', '-r', str(RATE), '-f', 'S32_LE', '-t', 'raw']
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    print(f'Listening (mics {SPACING*100:.0f} cm apart). Talk or clap from different sides. Ctrl+C to stop.')
    noise, burst, bg, peak = None, [], None, 0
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
                continue
            bg = X if bg is None else bg * 0.9 + X * 0.1   # learn the quiet room
            if burst:                             # the sound just ended: one answer for it
                lag = float(np.median(burst))
                s = np.clip(lag / RATE * SOUND / SPACING, -1, 1)
                show(float(np.degrees(np.arcsin(s))), len(burst), peak)
                burst, peak = [], 0
    except KeyboardInterrupt:
        pass
    finally:
        p.terminate()


if __name__ == '__main__':
    main()
