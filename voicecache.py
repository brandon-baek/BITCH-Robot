"""Lines BITCH has said before, saved on the Pi in its real cloned voice (made on the Mac).

pi_voice.py plays one of these instead of the Piper voice when the exact line is cached."""
import hashlib
import os
import re

FOLDER = os.path.join(os.path.expanduser(os.environ.get('BITCH_PI_HOME', '~/.bitch-pi')), 'voicecache')


def key(text):
    """Lines match even if the punctuation, spacing or capitals differ."""
    return re.sub(r'[^a-z0-9 ]+', '', re.sub(r'\s+', ' ', text.casefold().replace('’', "'"))).strip()


def path(text):
    return os.path.join(FOLDER, hashlib.sha1(key(text).encode()).hexdigest()[:16] + '.wav')
