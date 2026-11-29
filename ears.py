"""Two-mic direction test for BITCH (INMP441 pair on I2S).

    python3 ~/ears.py            # prints where sound comes from
    python3 ~/ears.py 18         # mic spacing in cm (default 15)

Mic A (L/R to GND) is the left channel, mic B (L/R to 3.3V) the right.
Angle: 0 = straight ahead, negative = toward mic A, positive = toward mic B.
Two mics can't tell front from back.
"""
import subprocess, sys, numpy as np

RATE, CHUNK = 48000, 4800                 # 0.1 s per reading
SPACING = float(sys.argv[1]) / 100 if len(sys.argv) > 1 else 0.15
SOUND = 343.0
MAX_LAG = int(SPACING / SOUND * RATE) + 1


def card():
    out = subprocess.run(['arecord', '-l'], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if 'googlevoi' in line:
            return line.split(':')[0].split()[-1]
    sys.exit('Mic card not found. Is dtoverlay=googlevoicehat-soundcard in /boot/firmware/config.txt?')


def delay(a, b):
    """GCC-PHAT: how many samples b lags a."""
    n = 2 * len(a)
    X = np.fft.rfft(a, n) * np.conj(np.fft.rfft(b, n))
    cc = np.fft.irfft(X / (np.abs(X) + 1e-12), n)
    cc = np.concatenate((cc[-MAX_LAG:], cc[:MAX_LAG + 1]))
    i = int(np.argmax(cc))
    return i - MAX_LAG, cc[i]


def bar(angle):
    pos = int((angle + 90) / 180 * 40)
    return 'A ' + ''.join('#' if i == pos else '-' for i in range(41)) + ' B'


def main():
    c = card()
    cmd = ['arecord', '-q', '-D', f'plughw:{c}', '-c', '2', '-r', str(RATE), '-f', 'S32_LE', '-t', 'raw']
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    print(f'Listening (mics {SPACING*100:.0f} cm apart). Talk or clap from different sides. Ctrl+C to stop.')
    noise = None
    try:
        while True:
            raw = p.stdout.read(CHUNK * 8)
            if len(raw) < CHUNK * 8:
                break
            x = np.frombuffer(raw, dtype='<i4').astype(np.float64).reshape(-1, 2)
            x -= x.mean(axis=0)
            level = np.sqrt((x ** 2).mean())
            noise = level if noise is None else min(noise * 1.01, level) if level < noise * 3 else noise
            if level < max(noise * 3, 1e6):
                continue                      # too quiet to judge
            lag, conf = delay(x[:, 0], x[:, 1])
            s = np.clip(lag / RATE * SOUND / SPACING, -1, 1)
            angle = float(np.degrees(np.arcsin(s)))
            side = 'ahead' if abs(angle) < 10 else ('toward A' if angle < 0 else 'toward B')
            print(f'{bar(angle)}  {angle:+4.0f}°  {side}')
    except KeyboardInterrupt:
        pass
    finally:
        p.terminate()


if __name__ == '__main__':
    main()
