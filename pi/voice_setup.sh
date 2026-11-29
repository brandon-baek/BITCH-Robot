#!/bin/bash
# One-time setup for BITCH talking on its own (pi_voice.py): speech-to-text and the Piper voice.
set -e
echo "Installing Moonshine (speech to text) and Piper (voice)... this takes a few minutes."
pip3 install --user --break-system-packages -q useful-moonshine-onnx piper-tts
mkdir -p ~/.bitch-pi/voice
cd ~/.bitch-pi/voice
V=https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium
[ -s en_US-lessac-medium.onnx ] || curl -fsSL -o en_US-lessac-medium.onnx "$V/en_US-lessac-medium.onnx"
[ -s en_US-lessac-medium.onnx.json ] || curl -fsSL -o en_US-lessac-medium.onnx.json "$V/en_US-lessac-medium.onnx.json"
python3 -c "from moonshine_onnx import MoonshineOnnxModel; MoonshineOnnxModel(model_name='moonshine/base')" >/dev/null
systemctl --user restart bitch-voice.service 2>/dev/null || true
echo "Done. BITCH can now talk on its own when the Mac is away."
echo "When the trained voice is ready, put bitch.onnx and bitch.onnx.json in ~/.bitch-pi/voice/ and run:"
echo "  systemctl --user restart bitch-voice"
