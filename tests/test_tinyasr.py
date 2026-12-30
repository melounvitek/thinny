"""Exercise the guest installer and command without Incus or an API key."""

import os
import subprocess
from pathlib import Path

import pytest

FILES = Path(__file__).resolve().parents[1] / "files/tinyasr"


def install(dest, **env):
    return subprocess.run(["sh", FILES / "install.sh", dest], input=(FILES / "transcribe.mjs").read_bytes(),
                          env=os.environ | env, capture_output=True)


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
    assert result.returncode == 0, result.stderr
    curl = tmp_path / "curl"
    curl.write_text("#!/bin/sh\nexit 1\n")
    curl.chmod(0o755)
    result = install(dest, PATH=f"{tmp_path}:/usr/bin")
    assert result.returncode == 0, result.stderr
    command = ["/usr/bin/node", dest / "transcribe.mjs"]
    for suffix in ("wav", "webm"):
        clip = tmp_path / f"Příliš ' & $(false).{suffix}"
        subprocess.run(["ffmpeg", "-v", "error", "-i", os.environ["TINYASR_CZECH_WAV"], clip], check=True)
        text = subprocess.check_output([*command, clip], text=True, timeout=30).lower()
        assert "do velké míry" in text and "změnu směru" in text
    clip.write_bytes(b"not audio")
    result = subprocess.run([*command, clip], capture_output=True, timeout=30)
    assert result.returncode and not result.stdout
