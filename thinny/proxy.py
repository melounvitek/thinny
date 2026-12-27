"""One optional CLIProxyAPI on the host. Never run its binary or write its mutable files as root."""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import io
import ipaddress
import json
import platform
import re
import secrets
import shutil
import socket
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import host, settings, system
from .registry import Registry
from .settings import Settings
from .system import CommandError, run, write_file

REPO = 'router-for-me/CLIProxyAPI'
FIRST = 'v8.1.39'
SERVICE = 'thinny-cli-proxy-api'
GATE = 'thinny-inference'
GATE_FILE = Path('/etc/thinny/inference.json')
REMOTE_KEY = 'THINNY_CLI_PROXY_API_KEY'
STATE = Path('/var/lib/thinny-proxy')   # root-owned, outside server backups
HOME = Path('/var/lib/thinny-cli-proxy-api')   # writable by the upstream service only
BIN = Path('/usr/local/lib/thinny-cli-proxy-api')
LOGINS = {'openai': 'codex-device', 'anthropic': 'claude', 'copilot': 'copilot', 'antigravity': 'antigravity',
          'kimi': 'kimi', 'xai': 'xai'}


def token(name: str) -> str:
    path = STATE / name
    if not path.exists():
        write_file(path, secrets.token_hex(32) + '\n', 0o600)
    value = path.read_text().strip()
    if not re.fullmatch('[a-f0-9]{64}', value):
        raise CommandError(f'invalid CLIProxyAPI {name} secret')
    return value


def config(s: Settings, text: str, key: str) -> str:
    import bcrypt
    import yaml

    if not key:
        raise CommandError('missing CLIProxyAPI key')
    try:
        data = yaml.safe_load(text) if text else {}
        data['config-version'] = 8
        data.setdefault('server', {}).update(host='127.0.0.1', port=s.proxy_port, tls={'enable': False},
                                              discovery={'enabled': False}, **{'trusted-proxies': [], 'commercial-mode': True})
        data.setdefault('oauth', {})['auth-dir'] = str(HOME / 'auth')
        data.setdefault('access', {})['api-keys'] = [key]
        management = data.setdefault('management', {})
        password = ''
        if s.proxy_ui != 'off':
            secret = token('management').encode()
            password = management.get('secret-key', '')
            if not re.fullmatch(r'\$2[aby]\$12\$.{53}', password) or not bcrypt.checkpw(secret, password.encode()):
                password = bcrypt.hashpw(secret, bcrypt.gensalt()).decode()
        management.update({'secret-key': password, 'disable-control-panel': not password, 'allow-remote': False})
        obs = data.setdefault('observability', {})
        obs['pprof'] = {'enable': False}
        obs.setdefault('logs', {}).update({'debug': False, 'logging-to-file': False, 'request-log': False})
        return yaml.safe_dump(data, sort_keys=False)
    except (yaml.YAMLError, ValueError, TypeError, AttributeError):
        raise CommandError(f'invalid {HOME}/config.yaml') from None


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=90) as response:
        return response.read()


def install(tag: str, binary: Path) -> None:
    arch = {'x86_64': 'amd64', 'aarch64': 'aarch64'}.get(platform.machine())
    if not arch or not re.fullmatch(r'v8\.\d+\.\d+', tag):
        raise CommandError('CLIProxyAPI needs a stable v8 release on amd64 or arm64')
    url = f'https://github.com/{REPO}/releases/download/{tag}/'
    name = f'CLIProxyAPI_{tag[1:]}_linux_{arch}_no-plugin.tar.gz'
    try:
        checksums = download(url + 'checksums.txt').decode().splitlines()
        data = download(url + name)
        if f'{hashlib.sha256(data).hexdigest()}  {name}' not in checksums:
            raise CommandError('CLIProxyAPI checksum mismatch')
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            entry = archive.getmember('cli-proxy-api')
            if not entry.isfile():
                raise CommandError('invalid CLIProxyAPI binary')
            tmp = binary.with_suffix('.tmp')
            tmp.write_bytes(archive.extractfile(entry).read())
            tmp.chmod(0o755)
            tmp.replace(binary)
    except (OSError, KeyError, tarfile.TarError) as e:
        raise CommandError(f'cannot install CLIProxyAPI {tag}: {e}') from None


def request(origin: str, key: str, path: str = '/v1/models', *, address: str = '') -> tuple[int, bytes]:
    url = urlsplit(origin)
    client = http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection
    conn = client(url.hostname, url.port, timeout=5)  # no proxy environment or redirects
    if address:  # dial the peer IP directly, retaining the MagicDNS name for TLS and Host
        conn._create_connection = lambda target, *args: socket.create_connection((address, target[1]), *args)
    try:
        conn.request('GET', path, headers={'Authorization': 'Bearer ' + key} if key else {})
        response = conn.getresponse()
        return response.status, response.read(2_000_000)
    except (OSError, http.client.HTTPException):
        raise CommandError('CLIProxyAPI is unreachable') from None
    finally:
        conn.close()


def models(origin: str, key: str, address: str = '') -> list[str]:
    if not key or request(origin, '', address=address)[0] not in (401, 403):
        raise CommandError('CLIProxyAPI must reject anonymous requests')
    status, body = request(origin, key, address=address)
    if status != 200:
        raise CommandError(f'CLIProxyAPI /v1/models failed (HTTP {status})')
    try:
        rows = json.loads(body)['data']
        if isinstance(rows, list) and all(isinstance(row['id'], str) and row['id'].isprintable() for row in rows):
            return [row['id'] for row in rows]
    except (KeyError, TypeError, ValueError):
        pass
    raise CommandError('invalid CLIProxyAPI model list')


def unit(user: str, command: str, options: str) -> str:
    return f'''[Unit]
After=network-online.target
Wants=network-online.target

[Service]
User={user}
ExecStart={command}
Restart=on-failure
UMask=0077
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
StandardOutput=null
StandardError=null
{options}

[Install]
WantedBy=multi-user.target
'''


def account(user: str, home: str = '/nonexistent') -> None:
    if system.uid_of(user) is None:
        run(['useradd', '--system', '--home-dir', home, '--shell', '/usr/sbin/nologin', user])


def service_cmd(*args: str) -> list[str]:
    return ['runuser', '-u', SERVICE, '--', 'env', '-i', f'HOME={HOME}', 'PATH=/usr/bin:/bin', *args]


def save_config(text: str) -> None:
    run(service_cmd('sh', '-c', 'umask 077; cat > .config.new && mv -f .config.new config.yaml'), cwd=HOME, input=text)


def local(s: Settings, tag: str) -> list[str]:
    missing = ['python3-' + package for package in ('yaml', 'bcrypt') if not importlib.util.find_spec(package)]
    if missing:
        run(['apt-get', 'install', '-y', *missing])
    account(SERVICE, str(HOME))
    run(['install', '-d', '-o', SERVICE, '-m', '700', str(HOME)])
    run(service_cmd('mkdir', '-p', '-m', '700', 'auth'), cwd=HOME)
    BIN.mkdir(exist_ok=True)
    binary = BIN / tag
    if not binary.exists():
        install(tag, binary)
    key = token('upstream')
    previous = run(service_cmd('sh', '-c', 'if test -e config.yaml; then cat config.yaml; fi'), cwd=HOME).stdout
    text = config(s, previous, key)
    path = host.SYSTEMD / f'{SERVICE}.service'
    old_unit = path.read_text() if path.exists() else ''
    command = f'{binary} -config {HOME}/config.yaml'
    desired = unit(SERVICE, command, f'WorkingDirectory={HOME}\nReadWritePaths={HOME}')
    enabled = old_unit and run(['systemctl', 'is-enabled', SERVICE], check=False).returncode == 0
    changed = previous != text or desired != old_unit
    try:
        if changed:
            if old_unit:
                run(['systemctl', 'stop', SERVICE])
            save_config(text)
        report = run(service_cmd(*command.split(), '-check-config'), cwd=HOME, check=False)
        if report.returncode:
            raise CommandError('CLIProxyAPI rejected config.yaml')
        summary = json.loads(report.stdout)['summary']
        if summary['host'] != '127.0.0.1' or summary['port'] != s.proxy_port or summary['api_key_count'] != 1 or \
                summary['management_enabled'] != (s.proxy_ui != 'off') or summary['tls_enabled']:
            raise CommandError('unsafe CLIProxyAPI config.yaml')
        if write_file(path, desired):
            run(['systemctl', 'daemon-reload'])
        run(['systemctl', 'enable', '--now', SERVICE])
        for attempt in range(20):
            try:
                available = models(f'http://127.0.0.1:{s.proxy_port}', key)
                break
            except CommandError:
                if attempt == 19:
                    raise
                time.sleep(0.5)
    except BaseException:
        if changed:
            if path.exists():
                run(['systemctl', 'disable', '--now', SERVICE])
            save_config(previous)
            if old_unit:
                write_file(path, old_unit)
                run(['systemctl', 'daemon-reload'])
                if enabled:
                    run(['systemctl', 'enable', '--now', SERVICE])
            else:
                path.unlink(missing_ok=True)
        raise
    host.write_release(tag, hashlib.sha256(binary.read_bytes()).hexdigest(), STATE / 'release')
    return available


def login(s: Settings, provider: str) -> None:
    release = host.release(STATE / 'release')
    if s.proxy_access == 'off' or s.proxy_url or not release:
        raise CommandError('login needs a local CLIProxyAPI; for a remote server sign in there')
    cmd = service_cmd(str(BIN / release[0]), '-config', str(HOME / 'config.yaml'), f'-{LOGINS[provider]}-login', '-no-browser')
    if subprocess.run(cmd, cwd=HOME, umask=0o077).returncode:
        raise CommandError('CLIProxyAPI login failed')


def remote(s: Settings) -> tuple[str, str, list[str]]:
    key = settings.secret(REMOTE_KEY)
    if not re.fullmatch(r'[A-Za-z0-9._~+/=-]+', key):
        raise CommandError(f'set a dedicated {REMOTE_KEY} in secrets.env')
    name = urlsplit(s.proxy_url).hostname
    peers = (host.tailscale_status() or {}).get('Peer') or {}
    for peer in peers.values():
        if peer.get('DNSName', '').rstrip('.').lower() == name:
            for address in peer.get('TailscaleIPs', []):
                if ipaddress.ip_address(address) in ipaddress.ip_network('100.64.0.0/10'):
                    return address, key, models(s.proxy_url, key, address)
    raise CommandError('CLIProxyAPI must be a peer on this host’s Tailscale network')


def gate_config(s: Settings, address: str, count: int) -> str:
    # Caddy 2.6 (Ubuntu/Debian) can disable autosave only in its native JSON config.
    deny = {'handle': [{'handler': 'static_response', 'status_code': 403}]}
    routes = [deny]
    if count:
        url = urlsplit(s.proxy_url)
        target = f'{address}:{url.port or 443}' if address else f'127.0.0.1:{s.proxy_port}'
        allowed = {
            'header': {'Authorization': [f'Bearer {{env.CLIENT_{i}}}' for i in range(count)]},
            'not': [{'header': {name: ['*']}} for name in ('Upgrade', 'Trailer')],
            'expression': '({http.request.method} == "GET" && {http.request.orig_uri} == "/v1/models") || '
                          '({http.request.method} == "POST" && {http.request.orig_uri} == "/v1/chat/completions")',
        }
        headers = {'Host': [url.netloc or target], 'Content-Type': ['application/json'],
                   'Authorization': ['Bearer {env.UPSTREAM}']}
        reject = {'handle': [{'handler': 'static_response', 'status_code': 502}]}
        forward = {
            'handler': 'reverse_proxy', 'upstreams': [{'dial': target}],
            'headers': {'request': {'delete': ['X-*'], 'set': headers}},
            'handle_response': [{'match': {'status_code': [3]}, 'routes': [reject]}],
        }
        if address:
            forward['transport'] = {'protocol': 'http', 'tls': {'server_name': url.hostname}}
        # Match every header by substring; a single '*' panics in 2.6.2.
        strip = {'handler': 'headers', 'request': {'delete': ['**']}}
        routes.insert(0, {'match': [allowed], 'handle': [strip, forward], 'terminal': True})
    site = {'listen': [f'127.0.0.1:{s.proxy_port + 1}'], 'automatic_https': {'disable': True}, 'routes': routes}
    return json.dumps({'admin': {'disabled': True, 'config': {'persist': False}},
                       'apps': {'http': {'servers': {'inference': site}}}}, indent=2) + '\n'


def stop(user: str) -> None:
    if (host.SYSTEMD / f'{user}.service').exists():
        run(['systemctl', 'disable', '--now', user])


def gate(s: Settings, address: str, key: str, clients: list[str]) -> None:
    if not key or not all(clients):
        raise CommandError('empty inference credential')
    if not shutil.which('caddy'):
        run(['apt-get', 'install', '-y', 'caddy'])
    account(GATE)
    env = STATE / 'gate.env'
    options = f'EnvironmentFile={env}\nIPAddressDeny=any\nIPAddressAllow=localhost'
    if address:
        options += f' {address}/32'
    command = f'/usr/bin/caddy run --config {GATE_FILE}'
    path = host.SYSTEMD / f'{GATE}.service'
    values = f'UPSTREAM={key}\n' + ''.join(f'CLIENT_{i}={value}\n' for i, value in enumerate(clients))
    text = gate_config(s, address, len(clients))
    changed = write_file(env, values, 0o600)
    changed = write_file(GATE_FILE, text) or changed
    if write_file(path, unit(GATE, command, options)):
        run(['systemctl', 'daemon-reload'])
        changed = True
    if changed:
        run(['systemctl', 'restart', GATE])
    run(['systemctl', 'enable', '--now', GATE])
    ready(s, clients)


def ready(s: Settings, clients: list[str]) -> None:
    origin = f'http://127.0.0.1:{s.proxy_port + 1}'
    for attempt in range(20):
        try:
            if request(origin, '')[0] != 403:
                raise CommandError('inference gate permits anonymous access')
            if clients:
                models(origin, clients[0])
            return
        except CommandError:
            if attempt == 19:
                stop(GATE)
                raise
            time.sleep(0.25)


def publish(s: Settings, reg: Registry, desired: tuple[int, str] | None) -> None:
    published = host.proxy_access()
    if desired == published:
        return
    if published and published[1] == 'tailscale':
        if not host.tailscale_status():
            raise CommandError('start Tailscale to stop publishing CLIProxyAPI')
        if published[0] in host.tailscale_served_ports():
            run(['tailscale', 'serve', f'--https={published[0]}', 'off'])
    if desired:
        write_file(host.PROXY_PUBLICATION, f'{desired[0]} {desired[1]}\n')
    else:
        host.PROXY_PUBLICATION.unlink(missing_ok=True)
    host.reconcile_access(s, reg)


def apply(s: Settings, reg: Registry) -> None:
    if s.proxy_access == 'off':
        if STATE.exists():
            stop(GATE)
            (STATE / 'gate.env').unlink(missing_ok=True)
            stop(SERVICE)
            publish(s, reg, None)
        return
    if any(i.port in (s.proxy_port, s.proxy_port + 1) for i in reg.current()):
        raise CommandError('CLIProxyAPI port conflicts with a Webapp')
    STATE.mkdir(mode=0o700, exist_ok=True)
    if s.proxy_url:
        address, key, available = remote(s)
        gate(s, address, key, [])
        stop(SERVICE)
        publish(s, reg, None)
    else:
        desired = (s.proxy_port, s.proxy_ui) if s.proxy_ui in ('lan', 'tailscale') else None
        if s.proxy_ui == 'tailscale':
            system.tailscale_name()
        if desired != host.proxy_access():
            publish(s, reg, None)
        available = local(s, (host.release(STATE / 'release') or (FIRST,))[0])
        gate(s, '', token('upstream'), [])
        publish(s, reg, desired)
