"""Exercise the guest installer and command without Incus or an API key.

For the opt-in test on Debian 13 with nodejs, ffmpeg and curl: use the Czech recording from
Google FLEURS (CC BY 4.0, https://huggingface.co/datasets/google/fleurs). No fixture is bundled.
The archive is ~450 MB; only the one recording is extracted. From the repository root:

    rev=70bb2e84b976b7e960aa89f1c648e09c59f894dd
    url=https://huggingface.co/datasets/google/fleurs/resolve/$rev/data/cs_cz/audio/test.tar.gz
    wav=$(mktemp --suffix=.wav)
    curl -fsSL "$url" | tar -xzO test/749345020873547162.wav > "$wav"
    echo "b87d718e08e9d9df1405be75e7fbb7ce8eef14220bc983ecadf6e481acc91080  $wav" | sha256sum -c
    TINYASR_CZECH_WAV=$wav python3 -m pytest tests/test_tinyasr.py
    rm "$wav"
"""

import os
import subprocess
from pathlib import Path

import pytest

FILES = Path(__file__).resolve().parents[1] / "files/tinyasr"


def install(dest, **env):
    return subprocess.run(["sh", FILES / "install.sh", dest], input=(FILES / "transcribe.mjs").read_bytes(),
                          env=os.environ | env | {"LC_ALL": "C"}, capture_output=True)


def test_bad_download_never_replaces_working_install(tmp_path):
    curl = tmp_path / "curl"
    curl.write_text("#!/bin/sh\necho corrupt\n")
    curl.chmod(0o755)
    dest = tmp_path / "tinyasr"
    dest.mkdir()
    runtime = dest / "tinyasr.wasm"
    runtime.write_bytes(b"previous")
    result = install(dest, PATH=f"{tmp_path}:/usr/bin")
    assert result.returncode and b"checksum" in result.stderr
    assert runtime.read_bytes() == b"previous"


@pytest.mark.skipif(not os.getenv("TINYASR_CZECH_WAV"), reason="opt-in download and FLEURS Czech smoke test")
def test_czech_transcription_and_offline_reinstall(tmp_path):
    dest = tmp_path / "tinyasr"
    result = install(dest)
    assert result.returncode == 0 and b"sha256sum:" not in result.stderr, result.stderr
    curl = tmp_path / "curl"
    curl.write_text("#!/bin/sh\nexit 1\n")
    curl.chmod(0o755)
    result = install(dest, PATH=f"{tmp_path}:/usr/bin")
    assert result.returncode == 0, result.stderr
    command = ["/usr/bin/node", dest / "transcribe.mjs"]
    for suffix in ("wav", "webm"):
        clip = tmp_path / f"Příliš ' & $(false).{suffix}"
        subprocess.run(["ffmpeg", "-v", "error", "-i", os.environ["TINYASR_CZECH_WAV"], clip], check=True)
        result = subprocess.run([*command, clip], check=True, capture_output=True, text=True, timeout=30)
        assert "do velké míry" in result.stdout.lower() and "změnu směru" in result.stdout.lower()
        # FFmpeg can also report nonfatal codec diagnostics on stderr.
        assert result.stderr.endswith(".") and "do velké míry" not in result.stderr.lower()
    clip.write_bytes(b"not audio")
    result = subprocess.run([*command, clip], capture_output=True, timeout=30)
    assert result.returncode and not result.stdout
