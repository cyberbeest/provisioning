#!/bin/bash
# Spoken replies: speech scripts, beeps, every voice, and the speak-replies mod.
# Run as the normal user, by cyberbeest-claude-install.sh (first install) and by
# 68-claude-code-launchers.sh (refresh on update). Leaves the user's choices
# (voice, volume, pause, muted, settings.json) alone.
set -euo pipefail
DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
TTS="$HOME/.local/share/claude-tts"
HF=https://huggingface.co/rhasspy/piper-voices/resolve/main

echo "--- Spoken replies (Piper, local) ---"
install -d "$TTS"
install -m 755 "$DIR/speak.py" "$DIR/synth.py" "$DIR/synth_sano.py" "$DIR/gen_sounds.py" "$TTS/"
python3 "$TTS/gen_sounds.py"  # message-type beeps, synthesized (no audio files in the repo)
if [ ! -x "$TTS/venv/bin/python" ]; then
	python3 -m venv "$TTS/venv"
fi
"$TTS/venv/bin/python" -c 'import piper' 2>/dev/null || "$TTS/venv/bin/pip" install --quiet 'piper-tts==1.8.0'
for v in en/en_GB/alan/medium/en_GB-alan-medium en/en_US/ryan/medium/en_US-ryan-medium \
	de/de_DE/thorsten/medium/de_DE-thorsten-medium de/de_DE/kerstin/low/de_DE-kerstin-low; do
	n="$(basename "$v")"
	for ext in onnx onnx.json; do
		if [ ! -s "$TTS/$n.$ext" ]; then
			curl -fsSL -o "$TTS/$n.$ext.part" "$HF/$v.$ext"
			mv "$TTS/$n.$ext.part" "$TTS/$n.$ext"
		fi
	done
done

# sanoTTS voices (heart, amy): optional extra, GPL-3.0, installed from PyPI at install time. A resident
# server (synth_sano.py --serve) is started by the first spoken reply and unloads itself when idle.
echo "--- Spoken replies: sanoTTS voices (heart, amy) ---"
if [ ! -x "$TTS/sano-venv/bin/python" ]; then
	python3 -m venv "$TTS/sano-venv" || echo "sanoTTS venv skipped"
fi
if [ -x "$TTS/sano-venv/bin/python" ]; then
	"$TTS/sano-venv/bin/python" -c 'import sanotts' 2>/dev/null || \
		"$TTS/sano-venv/bin/pip" install --quiet 'sanotts[piper]==0.7.1' || echo "sanoTTS install skipped (rc=$?)"
	# fetch the two voices now (into ~/.cache/sanotts) so the first spoken reply works offline
	"$TTS/sano-venv/bin/python" -c 'from sanotts import Synthesizer; [Synthesizer(v) for v in ("heart", "amy")]' \
		|| echo "sanoTTS voice download skipped (rc=$?)"
fi

echo "--- speak-replies mod ---"
MODS="$HOME/.claude/local-mods"
install -d "$MODS/.claude-plugin" "$MODS/mods"
cp -r "$DIR/mod/speak-replies" "$MODS/mods/"
sed -i "s#@HOME@#$HOME#g" "$MODS/mods/speak-replies/hooks/register.ts"
cp "$DIR/mod/marketplace.json" "$MODS/.claude-plugin/marketplace.json"
