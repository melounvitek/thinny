"""One-shot provisioning inside the dedicated Debian guest. Secrets arrive only on stdin.
The phone service and all Asterisk configuration belong to the pinned hermes-3310 checkout.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = Path("/var/lib/hermes-3310-pbx")
ROOT = Path("/opt/hermes-3310")
SERVICE = "hermes-3310-pbx"
UNIT = Path(f"/etc/systemd/system/{SERVICE}.service")
ASTERISK = "hermes-3310-shared-asterisk"
CHANNELS = ["docker", "exec", ASTERISK, "asterisk", "-rx", "core show channels count"]
SERVER = (ROOT / "venv/bin/python", ROOT / "pbx_server.py", "--config")


def run(*cmd, **kw):
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=kw.pop("check", True), **kw)


def as_pbx(*cmd, docker=False, tokens=None, **kw):
    # Only the installer needs Docker, not the long-running service.
    return run(*cmd, user="pbx", group="pbx", extra_groups=["docker"] if docker else [], cwd=HOME, umask=0o077,
               env={"HOME": str(HOME), "HERMES_HOME": str(HOME), "PATH": "/usr/bin:/bin", **(tokens or {})}, **kw)


def write(path, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        f.write(text)
    if path != UNIT:
        run("chown", "pbx:pbx", f.name)
    else:
        os.chmod(f.name, 0o644)
    os.replace(f.name, path)


def menu_voice():
    python = SERVER[0]
    run(python, "-m", "pip", "install", "--disable-pip-version-check", "piper-tts>=1.3,<2", "numpy")
    voice = HOME / "voices/cs_CZ-jirka-medium.onnx"
    files = (voice, voice.with_suffix(".onnx.json"))
    if not all(path.is_file() for path in files):
        # Piper can report success on a short read. Load the pair before caching it for retries.
        staging = voice.parent / ".download"
        as_pbx(python, "-m", "piper.download_voices", voice.stem, "--download-dir", staging, "--force-redownload")
        as_pbx(python, "-c", "import sys; from piper import PiperVoice; PiperVoice.load(sys.argv[1])", staging / voice.name)
        for path in files:
            (staging / path.name).replace(path)
    return str(voice)


def configure(data):
    # Membership can change between a thinny update and the next PBX setup.
    revision = subprocess.check_output(["git", "-C", ROOT, "rev-parse", "HEAD"], text=True).strip()
    cert, key = HOME / "cert.pem", HOME / "key.pem"
    pending = HOME / "restart"
    # Only setup distributes a renewed certificate to every gateway.
    ips = [data["bind"], "127.0.0.1"] if data.get("remote") else [data["bind"]]
    new_cert, new_key = HOME / "cert.new", HOME / "key.new"
    if data.get("sip") and (not key.exists() or new_cert.exists()
                            or run("openssl", "x509", "-in", cert, "-checkend", "2592000", "-noout", check=False).returncode
                            or data.get("remote") and any(run("openssl", "verify", "-CAfile", cert, "-verify_ip", ip,
                                                             cert, check=False).returncode for ip in ips)):
        san = ",".join(f"IP:{ip}" for ip in ips)
        as_pbx("openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-days", "365", "-subj", "/CN=thinny-pbx",
               "-addext", f"subjectAltName={san}", "-addext", "basicConstraints=critical,CA:FALSE",
               "-keyout", new_key, "-out", new_cert)
        pending.touch()
        new_key.replace(key)
        new_cert.replace(cert)  # cert.new left between replacements forces another renewal on retry
    config = {k: data[k] for k in ("bind", "port", "instances")}
    config.update(cert=str(cert), key=str(key), audiosocket_port=9094)
    # Only setup sets or clears the identity. Route and token changes need no host secrets.
    caller_id = data.get("caller_id")
    if caller_id is None and (HOME / "pbx.json").exists():
        caller_id = json.loads((HOME / "pbx.json").read_text()).get("caller_id")
    if caller_id:
        config["caller_id"] = caller_id
    # The host includes labels only for instances that share a caller.
    if any("menu_label" in route for route in config["instances"].values()):
        config["menu_voice"] = menu_voice()
    policy = json.dumps(config, sort_keys=True) + "\n"
    tokens = "".join(f"{name}={value}\n" for name, value in sorted(data["tokens"].items()))
    if config["instances"]:
        # Validate a candidate with the actual server before replacing a working configuration.
        candidate = HOME / "candidate.json"
        write(candidate, policy)
        as_pbx(*SERVER, candidate, "--check", tokens=data["tokens"])
        candidate.unlink()

    unit = f"""[Unit]
Description=Hermes 3310 private PBX
After=network-online.target docker.service
Wants=network-online.target docker.service

[Service]
User=pbx
Group=pbx
UMask=0077
Environment=HERMES_HOME={HOME}
EnvironmentFile={HOME}/tokens.env
ExecStart={' '.join(map(str, SERVER))} {HOME}/pbx.json
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
"""
    # A call may have started during voice download/rendering. Leave live policy and tokens alone.
    if data.get("automatic") and "0 active channels" not in subprocess.check_output(CHANNELS, text=True, timeout=10).splitlines():
        raise RuntimeError("shared PBX busy; retry on the next timer tick")
    # Leave the restart owed on disk across interruptions, including a failed daemon-reload.
    for path, text in ((UNIT, unit), (HOME / "tokens.env", tokens), (HOME / "pbx.json", policy),
                       (HOME / "version", revision + "\n" + cert.read_text())):
        if not path.exists() or path.read_text() != text:
            pending.touch()
            write(path, text)
    if pending.exists():
        run("systemctl", "daemon-reload")
    if not config["instances"]:  # no valid empty route table; shut the listener down instead
        run("systemctl", "disable", "--now", SERVICE)
    else:
        run("systemctl", "enable", SERVICE)
        run("systemctl", "restart" if pending.exists() else "start", SERVICE)
    pending.unlink(missing_ok=True)

    if data.get("sip"):
        sip = "".join(f"{name}={json.dumps(value, ensure_ascii=False)}\n" for name, value in data["sip"].items())
        env, installed = HOME / ".env", HOME / "asterisk-version"
        if (not installed.exists() or installed.read_text() != revision or not env.exists() or env.read_text() != sip
                or run("docker", "exec", ASTERISK, "true", check=False).returncode):
            installed.unlink(missing_ok=True)
            write(env, sip)
            as_pbx(ROOT / "install-asterisk.sh", "--shared", "--bind-ip", config["bind"], "--name", ASTERISK,
                   "--sip-port", "5071", "--rtp-range", "16202-16402", "--audiosocket-port", "9094", docker=True)
            write(installed, revision)
    return cert.read_text()


if __name__ == "__main__":
    sys.stdout.write(configure(json.load(sys.stdin)))
