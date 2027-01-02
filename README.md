# thinny

Turns a Debian 13 or Ubuntu server into a shared [Hermes Agent](https://github.com/NousResearch/hermes-agent)
server for a small organisation. Each instance is an [Incus](https://linuxcontainers.org/incus/)
system container with its own Hermes and a password-protected Webapp, or
[hermes-webui](https://github.com/nesquena/hermes-webui) in its place. All instances share one
central policy and one Hermes release.

Status: in development. Design notes: [`NOTES.md`](NOTES.md). Website, in Czech:
[thinny.ai](https://thinny.ai/).

- **Isolated instances:** one container each (Debian 13 with systemd), with CPU, memory,
  process and disk limits. A firewall lets it reach the internet but not mail servers on port 25,
  plus the private [shared PBX](#shared-pbx) TLS port only for instances enrolled in it. Its users have `sudo` in it.
- **One central policy** from `config.toml`, mounted read-only as each container's `/etc/hermes`
  (Hermes "managed scope"): by default, approvals are off and the terminal runs in the container.
  The policy also stops Hermes from borrowing Claude Code's or Codex CLI's sign-ins on its own
  (it could log them out) and from messaging
  users on Telegram, email or the phone at each restart, such as a nightly update or a reboot.
  It also tells the agent that it runs on a server its users reach from their own
  devices, so it does not offer to open things in their browser. The optional **model
  lock** (`policy.model_lock`) also pins the provider, model, reasoning effort and plugins, and
  allows only `allowed_models`; one instance can have its own lock, or none (`thinny instance lock`
  and `unlock`). WebUI instances have none (see WebUI).
- **Groups** of instances share Hermes settings their users cannot change, and take commands
  together (see [Groups](#groups)).
- **An access trace** tells an instance's users when the admin entered their container, and with
  what command, also off the server (see [Access trace](#access-trace)).
- **Export and move:** an instance's chats, memories and skills for its users, or the whole
  instance to another thinny server (experimental; see [Instances](#instances)).
- **Built into every instance:** [Claude Code](https://code.claude.com/) with the Claude
  subscription plugin, [local Czech speech recognition](#local-czech-speech-recognition) and the
  [hermes-3310](https://github.com/melounvitek/hermes-3310) phone and
  [hermes-mailthreads](https://github.com/melounvitek/hermes-mailthreads) email plugins. Docker
  for local phone lines is omitted with `instance add --shared-pbx`.
- **Telegram with one link:** each instance's user creates a bot of their own that only they can
  write to (optional, see [Telegram](#telegram)).
- **A mailbox per instance**, at any provider, or created for you at Purelymail, that the people you
  name can email and get replies from (optional, see [Email](#email)).
- **One Hermes release**, with an optional nightly update that moves instances one at a time by default (see
  [Updates](#updates)).
- **Nightly backups** of every instance and of the server to another machine over SSH, encrypted and
  append-only, and restores of one instance or of the server and its instances (optional, see
  [Backups](#backups)).
- **Webapp or WebUI per instance:** Hermes's built-in Webapp, or hermes-webui, with the same
  password. WebUI follows its stable releases like Hermes.
- **Four ways to open the Webapp:** office network (HTTPS), Tailscale, your own address, or an
  SSH tunnel (see [Access](#access)).
- **`thinny status`** for a quick look, **`thinny doctor`** for every isolation and health
  check, with fixes (see [Status and checks](#status-and-checks)).
- **An optional dashboard** with the history of the server's and each instance's CPU, memory,
  disk and network, and if you choose, of its users' subscription usage, turns and tokens (see
  [Dashboard](#dashboard)).

## Security

**Hermes skips approval by default for all tools**, not just the browser or scheduled jobs.
Even in a chat, a malicious instruction on a page can lead the agent to run commands, delete
files or send data without asking. To enable approvals, set `approvals = "smart"` or `"manual"`
under `[policy]` (see [Settings](#settings)).

**Protected:** instances from each other. Each container has its own uid range, filesystem,
network namespace and processes. It cannot reach other containers, the host's services,
private networks or the tailnet, except the optional shared line's TLS endpoint for enrolled instances.
It cannot change the shared policy. It cannot send mail straight
to mail servers on port 25 either, so spam sent that way cannot get the server's address blocked.

**Not protected:**

- anything from the server admin or the model provider. The [access trace](#access-trace) shows
  when the admin enters a container;
- the policy from an instance's users: they are root in their container, so the policy is a
  guardrail. `doctor` reports the bypasses it can see;
- users from their own agent: it can do whatever they can in the container, and on any
  [SSH worker](#ssh-worker) you give it;
- a little of the server, which a shared kernel shows every container: an instance sees the server's
  number of CPUs and amount of memory, the size and use of the server's disk (through the folders
  thinny mounts into it), and kernel counters of how busy the whole server is, such as its load.
  Anyone in an instance can also see the other instances' disks, how large, how full and how busy
  they are, by mounting the kernel's files elsewhere. Their names do not say whose they are, but
  their size or when they are busy can give it away. The usual files, which programs and agents
  read, show none of that;
- an instance's sign-in from other instances' users, with `lan` or `tailscale` access. Those
  instances share one address, and browsers send a site's cookies to every port of it: when
  Alice opens Bob's address in the browser she is signed in with, Bob's container gets her
  sign-in, and Bob is root there. Where users do not trust each other, give each instance an
  address of its own (`url`, see [Access](#access)).

## Requirements

- Debian 13, Ubuntu 26.04 or Ubuntu 24.04, with SSH by key, as root or as a user with sudo.
- Internet access for GitHub, the Hermes and Claude Code installers, `images.linuxcontainers.org`,
  Debian mirrors and the model provider.
- About 0.4 GB RAM and 3 GB disk per idle instance, plus what its agent, Docker and Claude Code
  use. WebUI takes about 0.3 GB RAM more, the optional dashboard about 0.3 GB RAM and 2.5 GB disk.
- Room for the instances' disks: each counts with its full size (`[container] disk_gb`, 30 GiB by
  default), and together they may take at most 80% of the server's disk (where `/var/lib/incus` is).

With a sudo account, thinny runs itself with sudo, which asks for your password. On Debian, whose
`PATH` has `/usr/local/sbin` only for root, type `sudo thinny`. Prefix other commands with `sudo`
(`sudo incus …`).

## Prerequisites

`thinny doctor` checks most of these and prints fixes.

**Key-only SSH**, reachable only from a private network. Create
`/etc/ssh/sshd_config.d/10-keys-only.conf`, then run `systemctl reload ssh`:

```
PasswordAuthentication no
KbdInteractiveAuthentication no
```

**A firewall** whose input chain drops by default, and whose forward chain lets the containers
through (thinny filters them in its own table, but a drop in any chain is final). With LAN
access, open the Webapp ports (`webapp.port_range`, 9120-9199) and port 80 (the root certificate)
to office PCs, and the [dashboard](#dashboard)'s port when it is on the LAN. Example
`/etc/nftables.conf`, loaded with `nft -f /etc/nftables.conf`:

```
#!/usr/sbin/nft -f
# No "flush ruleset": it would also remove Tailscale's, Incus's and thinny's tables.
table inet filter
delete table inet filter
table inet filter {
	chain input {
		type filter hook input priority filter; policy drop;
		ct state established,related accept
		ct state invalid drop
		iif "lo" accept
		meta l4proto { icmp, ipv6-icmp } accept
		ip saddr 192.168.1.0/24 tcp dport 22 accept         # SSH from the office network
		ip saddr 192.168.1.0/24 tcp dport 9120-9199 accept  # office PCs to the Webapps
		ip saddr 192.168.1.0/24 tcp dport 80 accept         # and to the root certificate
		ip saddr 192.168.1.0/24 tcp dport 9200 accept       # and to the dashboard (dashboard.access = "lan")
	}
	chain forward {
		type filter hook forward priority filter; policy drop;
		iifname "thinny-*" accept                           # the containers (filtered by thinny)
		oifname "thinny-*" ct state established,related accept
	}
}
```

With ufw, run `ufw route allow in on thinny-+` instead of the forward chain.

> **Never run `systemctl restart nftables` while containers run.** It flushes every table. If
> it happens, run `thinny config apply` and `systemctl restart tailscaled`, then reboot at a
> quiet time.

Every minute, thinny checks that its table is loaded and loads it again when something flushed it,
with a line in `/var/log/thinny.log` and the journal. That can take about a minute, and brings back
thinny's table only: Incus's and Tailscale's tables stay gone, so the steps above still apply.

**Unattended upgrades, with automatic reboots.** The containers share the server's kernel, so a
fixed kernel protects them only once the server reboots into it. Let unattended-upgrades reboot
**only when needed**, at a fixed time **before** `hermes.update_time` (03:00 by default). That way
the reboot won't cut the [backup](#backups) or the subsequent Hermes update short as they grow:

```sh
apt install unattended-upgrades
dpkg-reconfigure -plow unattended-upgrades
```

```
# /etc/apt/apt.conf.d/52unattended-upgrades-local
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "01:45";
```

- **Fixed time (recommended):** if upgrades finish too late, the reboot normally waits until the
  next night. Leave at least 15 minutes, preferably 30 or more, for shutdown and startup. Allow for
  clock changes too: on Debian 13 a reboot set for 03:00 can come at 04:00 when clocks go forward.
- **Immediately after upgrades:** set `Automatic-Reboot-Time` to `"now"` (the default if unset).
  This gets the new kernel running sooner, but a slow upgrade can reboot during thinny's run, and
  apt catching up after downtime can reboot during the day.

Both options are automatic. If `Automatic-Reboot-WithUsers` is off, a logged-in user can prevent
an automatic reboot. For upgrades and a reboot the same night, schedule the OS upgrades early enough.
For example, with `systemctl edit apt-daily-upgrade.timer` (the empty `OnCalendar=` clears the old schedule):

```ini
[Timer]
OnCalendar=
OnCalendar=*-*-* 00:15:00
RandomizedDelaySec=30m
```

`thinny status` and `thinny doctor` show both schedules. Check `shutdown --show` too: changing the
settings doesn't move a reboot already scheduled. `thinny doctor` warns if upgrades or automatic
reboots are off, a reboot is pending, or a fixed reboot time falls within the last run or less than
15 minutes before the configured start.

The timers are independent: thinny doesn't wait for late upgrades. If the server is down at
`hermes.update_time`, thinny waits until the next night rather than catching up during the day.
To run it sooner at a quiet time, use `systemctl start thinny-update.service`: with backups on,
the update still runs only if the backup succeeds.

## Install

As root or as a user with sudo, with `curl`:

```sh
bash -o pipefail -c 'curl -fsSL https://raw.githubusercontent.com/melounvitek/thinny/main/bin/install | bash'
```

<details>
<summary>What it does</summary>

1. Downloads and runs thinny's installer from the `main` branch. Without root, it runs the next
   steps with sudo.
2. On the first run, with a terminal, lists what it changes on the machine and asks whether to
   continue.
3. Installs Git with apt if it is missing.
4. Clones thinny to `/usr/local/src/thinny`. If a clone is already there, it uses it as it is.
5. Runs its `install.sh`, which installs the packages (Incus, btrfs-progs, nftables, curl, Git,
   Python 3, bash-completion), copies thinny to `/usr/local/lib/thinny`, links the `thinny`
   command to `/usr/local/sbin/thinny` and adds its Tab completion for bash.
6. On the first run, `thinny init` asks for the settings below and writes them into
   `/etc/thinny/config.toml`, a copy of the commented example. Without a terminal, it copies the
   example and stops.
7. Once `config.toml` exists, it runs `thinny setup`: the Incus profile, the firewall and its
   check, IP forwarding, the nightly timer and the access trace.

It does not add any instances.

</details>

On the first run, the installer asks for the Webapp language, the internet interface and
how users will open the Webapps. It
suggests the interface and LAN address it detects and the language pack it finds in Hermes's
catalog, shows a summary, and sets up the server once you confirm. Everything else keeps the
example's defaults: change them with `thinny config edit`.

Without a terminal, edit `/etc/thinny/config.toml` (at least
`network.interface` and `access.lan_address`, or `""` and another
`access.default`), then run `sudo sh /usr/local/src/thinny/install.sh`.

Rerunning `install.sh` is safe. `thinny update` updates thinny from its clone (see [Updates](#updates)).
A changed model guard loads at each gateway's next restart (`thinny instance restart`).

In bash, Tab completes thinny's commands and options. Instance names complete only in a root
shell (`sudo -i`): elsewhere, the completion runs as you, and only root reads the instances.

## Settings

Every key of `/etc/thinny/config.toml` is commented in [`config.example.toml`](config.example.toml),
also on the server at `/usr/local/lib/thinny/config.example.toml`. Settings that a later thinny adds
appear there, not in your `config.toml`: thinny uses their defaults until you add them.

```sh
thinny config edit    # edit a copy, check it, then apply it
thinny config apply   # apply after editing the file another way
```

Without root, `thinny config edit` keeps your `VISUAL` or `EDITOR` through sudo; `sudo thinny config
edit` drops them. Avoid `sudo -E`: it also keeps your `HOME`, where Incus then leaves root-owned files.

`policy.approvals` sets Hermes's `approvals.mode` for every instance. New installations start
with `"off"`. **On upgrade**, if your `config.toml` omits this key, the mode changes from
`"smart"` to `"off"` when thinny next applies the policy, including during automatic updates.
Explicit settings stay in effect. Earlier installations normally have `approvals = "smart"`
from the old template. Set it to `"off"` to skip approvals for unattended `browser_exec` calls
and all other tools.

Applying restarts gateways one by one where needed. `policy.language`, `port_range` and the
`[webapp]` starting preferences apply only to instances added afterwards; `webapp.frontend` is what
`instance add` suggests. The [Minimal plugin](#webapp-defaults) also goes to existing Webapps.
A new `language_pack` reaches existing instances with their next Hermes update.
`model_provider` and `model` count only with the model lock, which needs `model`. Without it,
`model_provider` is only the provider `instance add` suggests, `model` is ignored, and
`reasoning_effort` is where new instances start; turning the
lock on removes the models users chose, and turning it off leaves each locked instance on the
lock's model, for its users to change (as `instance unlock` does).

Tokens are not in `config.toml`, so you can show and share it. They are in `/etc/thinny/secrets.env`,
which only root can read. Never show or share it, not even in part.

```sh
thinny config edit --secrets   # edit a copy, check it, then save it (nothing to apply)
```

It takes one `NAME=value` per line, without quotes: `THINNY_TELEGRAM_MANAGER_TOKEN` (see
[Telegram](#telegram)), `THINNY_PURELYMAIL_API_TOKEN` (for Purelymail mailboxes, see
[Email](#email)) and `THINNY_BACKUP_PASSPHRASE` (set by `thinny backup init`, see
[Backups](#backups)). Commands read it when they need a token.
`sudo grep -o '^[A-Z_]*=' /etc/thinny/secrets.env` lists the names set without their tokens, and
`thinny doctor` warns when others than root can read the file.

For one run, an environment variable of the same name wins, e.g. to try a token before saving it. In a
root shell, or through sudo by name:

```sh
read -rs THINNY_PURELYMAIL_API_TOKEN && export THINNY_PURELYMAIL_API_TOKEN   # not shown, not in the history
sudo --preserve-env=THINNY_PURELYMAIL_API_TOKEN thinny doctor
```

### Webapp defaults

New Webapps start in the redesigned Simple interface with rotating tips and guided tours off.
These are starting preferences, not policy. `config apply` no longer pushes `webapp.redesign` to
existing instances. Moves and restores keep the saved preferences too, including a missing mode
key (Hermes stores Advanced by deleting it). WebUI has its own settings. Switching an existing
instance from WebUI to Webapp uses its saved Webapp preferences or, if none, Hermes's defaults.
The next apply or automatic update picks up the Webapp for Thinny Minimal.

**Upgrading from the old example?** `redesign = false` still starts new Webapps in classic.
To adopt the new defaults, remove that line or change it to `true` in the existing `[webapp]`
section with `thinny config edit`. For example:

```toml
[webapp]
redesign = true
interface = "simple"  # or "advanced"
minimal = true
tips = false
tours = false
```

Set `tips` or `tours` to `true` independently to start with that help enabled. On an existing
Webapp, users can change the look in Settings → Appearance without changing the server config.

**Thinny Minimal** hides some navigation, model and settings controls in redesigned Simple mode
only. This is presentation, not access control. Settings → Appearance stays available; switching
to Advanced or classic restores the standard controls immediately. The navigation rail starts at
Hermes's native 80 px only if the browser has no saved width or collapse choice. It stays
resizable; thinny can't seed these browser-local preferences.

**Rollout to existing Webapps:** `minimal = true` (the default, even with `redesign = false`)
installs the plugin on new Webapps and on active Webapps at `thinny config apply` or the next
[automatic update](#updates). No new Hermes release is needed. Reload an open page to pick it up.
The plugin stays inactive in classic and Advanced; users can switch to redesigned Simple later.
Thinny doesn't change existing preferences or turn a disabled plugin back on. WebUI is skipped.
A failed plugin install is logged and retried on the next apply or automatic update.
The plugin targets Hermes v1.1.2; check the controls after Hermes upgrades.

- **Server opt-out:** set `minimal = false` under `[webapp]` to skip installs and upgrades.
  This doesn't remove existing copies. Thinny upgrades only unmodified copies with their matching
  `.thinny.sha256`. It leaves manually installed plugins and occupied directories alone.
- **One Webapp:** to opt out before installation, run `touch ~/.hermes/.thinny-minimal-installed`
  as the instance account. Do this before upgrading if you previously moved the whole plugin
  directory away: older versions left no record to distinguish that from a first install.
- **Rollback:** as the instance account, move `~/.hermes/desktop-plugins/thinny-minimal` outside
  `desktop-plugins` and reload. Leave `~/.hermes/.thinny-minimal-installed` in place so thinny
  remembers the removal. To re-enable, put the directory back, or remove that marker with the
  directory absent and run `thinny config apply`.

## Instances

```sh
thinny instance add alice               # about 7 minutes; asks how users open it, Webapp or WebUI, the model provider and a phone line
thinny instance login alice             # sign in to a model provider; asks which
thinny instance login alice --provider anthropic   # or name it: openai | anthropic
thinny instance telegram alice          # a Telegram bot its user creates with a link (see Telegram)
thinny instance email alice anna@example.com   # a mailbox that anna can write to (see Email)
thinny instance list                    # with each one's CPU, RAM and disk use, mailbox and phone line
thinny instance usage [alice]           # its users' share of their 5-hour and weekly subscription limits, turns and tokens
thinny instance access alice tailscale  # lan | tailscale | url=<URL> | local
thinny instance frontend alice webui    # webapp | webui
thinny instance resize alice --cpu 4 --memory-mb 8192 --disk-gb 50
thinny instance model alice             # the model its new chats start on, and the models it can use
thinny instance model alice gpt-5.5     # new chats start on it; --provider openai | anthropic: of another provider
thinny instance lock alice [model ...]  # only these models (default: the one it uses)
thinny instance unlock alice            # its users choose, even with the server's lock
thinny instance reset-password alice
thinny instance reset-password alice --set   # to one you type in, not a random one
thinny instance export alice            # its chats, memories and skills for its users, without sign-ins
thinny instance disable alice           # stop it for good, keep its data
thinny instance remove alice            # then delete its container and data; asks you to type its name
thinny instance remove alice --purge    # also free its name and port, even once removed
thinny instance restart [alice ...]
thinny instance move alice bob --to admin@new-server   # or --all; experimental
thinny instance restart --group sales   # instead of names: resize, login, model, lock, unlock and move too (see Groups)
```

- `add` prints the address, the username (Webapp only), the password and the model it starts on.
  **The password is shown only once.** If `add` fails, fix the cause and run it again: it continues where it stopped.
- **WebUI** ([hermes-webui](https://github.com/nesquena/hermes-webui), `--frontend webui`) runs on
  the instance's port in place of the Webapp; the gateway keeps running for scheduled jobs and the
  phone. It starts in `policy.language` and `webapp.theme`, with Graphite colours, only
  Chat and Todos in the sidebar and a plain message box. Its chat list shows chats from Telegram,
  email and the like too, under CLI; then it keeps its users' settings. A
  browser shows every sidebar tab until it has opened WebUI's Settings once (WebUI v0.52.678).
  `frontend` switches an instance either way; one added before thinny had WebUI gets a new
  password when it first switches (the Webapp keeps only a hash of it).
- **WebUI has no model lock.** It reads only the instance's own config, where Hermes keeps nothing
  the policy pins, so under a lock it would start new chats on a model of its own choosing. A WebUI
  instance is not under the server's lock (`config apply` names those it leaves out), `lock`
  refuses it, and `lock --group` skips it and names it. Switching to WebUI removes the instance's
  own lock and keeps the lock's model as its own; back on the Webapp, it is under the server's
  lock, if any. Group and instance files cannot pin `model.default` or `model.provider` either: they
  are where it starts when it has no model of its own, and it does not follow their changes
  (`config apply` names it).
- Since thinny has WebUI, an instance keeps its password in plain text in
  `~/.config/hermes-webui.env`, also while it uses the Webapp. Its agent can read it there (under
  WebUI also from its environment), so it could end up in a chat, and at the model provider.
  `reset-password` signs everyone out of WebUI, but its public share links stay.
- Run `login` before the hand-over. Enter takes the provider `alice` uses; with the model lock,
  `login` signs in to the lock's provider without asking. Whoever uses `alice` signs in with their
  own account: with OpenAI's code within about 15 minutes; with Anthropic's link, they send you the
  code they get, which you type in. Signed in to another provider, they
  choose its models in the Webapp's model picker (Anthropic: *Claude Subscription DirectSDK
  (Experimental)*). For shared accounts instead of instance logins see [CLIProxyAPI](#cliproxyapi).
  Users can set up other providers in Hermes.
- `usage` shows admins how much of their ChatGPT or Claude subscription the users of each active
  instance (or of `alice`) used: the share of the 5-hour and the weekly limit, and when each
  resets, in the server's time, with the email of the account they signed in with. Hermes asks
  the provider afresh (`hermes usage`; for Claude, Claude Code answers without using any of the
  limits), for every instance at once, up to about 20 s each. `?` means no answer. The
  [dashboard](#dashboard) can keep its history.
  It also shows their turns (messages to the agent) and its tokens (input, output and cache writes,
  not cache reads) in the last 7 days, to tell who uses most of a shared subscription. They come
  from Hermes's chats in the instance only, not from Claude Code, ChatGPT or Claude.ai, and are a
  close estimate, not the provider's count.
- `add` can connect a phone line to the phone plugin. Answer `y` and it asks for the SIP account
  (Odorik's server by default), the PIN, the numbers that may call and the number Hermes calls
  back, then starts Asterisk in the container. It uses the instance's speech recognition. With
  `policy.language = "cs"` the phone speaks Czech. Every new instance gets a faster Piper voice
  (`tts.piper.length_scale` 0.65). For several instances on **one** line, see [Shared PBX](#shared-pbx).
- With approvals enabled, callers can answer a command approval on the keypad: `1` allows it
  once, `2` refuses it. A group turns that off with `approvals = "deny"` under
  `[plugins.entries.hermes-3310.settings]`.
- If the line does not register, a stateless firewall at the hosting provider (such as a netcup
  firewall policy) may drop the SIP provider's replies: let UDP from it in, from any port to any
  port (Odorik: `81.31.45.0/24`).
- Without a line, the phone plugin stays idle until it is set up in the Webapp (Messaging →
  Hermes 3310), then with `~/.hermes/plugins/hermes-3310/install-asterisk.sh` and a gateway
  restart. See its README.
- `add` takes the same `--cpu`, `--memory-mb` and `--disk-gb`. CPU and memory limits an instance was
  not given follow `[container]` in `config.toml`, also when it changes; its disk gets `disk_gb` when
  it is added. `resize` applies at once, even to a running instance. A disk can grow but not shrink.
- Building Hermes can need more memory than running it. During each install or update, thinny raises
  the container's live memory limit to at least `[container] update_memory_mb` (6144 MiB), even if
  `resize` set a lower limit. It leaves higher limits alone. Afterwards it restores the normal limit
  (`memory_mb`, 4096 MiB by default, or the instance's own). If memory is still in use, thinny logs
  a warning and retries at the next nightly update or `thinny update --all`. A container restart
  always uses the normal limit.
- Each instance's disk is a storage pool of its own, a file on the server's disk that grows as the
  instance writes, so `df` in the container shows its size. Its name does not tell whose it is, as
  every instance sees it: `incus config device get alice root pool` shows alice's. `add` and `resize`
  refuse a disk that would make the instances' disks together larger than 80% of the server's disk.
  The storage is compressed, and disk use and its size count the compressed size (about half of what
  the files take).
- `lock` keeps the provider `alice` uses and allows the models given, the first by default; it
  pins effort and plugins as the server's lock does. `unlock` leaves `alice` on the model it was
  locked to, for its users to change, and on the lock's plugins but the guard. Either stays
  whatever `policy.model_lock` says. The model picker keeps showing every model; the model guard
  refuses the others.
- `model` sets the model `alice`'s new chats start on, in its own config, at once (no restart); its
  users can still choose others. Hermes must offer it to `alice`, as its model picker does: a model
  of the provider `alice` uses, or with `--provider`, of another one it is signed in to (`login`),
  which `alice` then uses.
  Open chats keep their model, but Telegram and phone chats take the new one at their next message.
  A browser where a user picked a model in the Webapp keeps that pick for new chats, and an open
  WebUI tab keeps the old model until it is reloaded.
- Without the model lock, a new instance starts on its Hermes's default model for its provider
  (ChatGPT: the first of Hermes's list, such as `gpt-6-sol`; Claude, for which Hermes has none:
  the Claude plugin's first model); `model` changes it. On a locked instance (the server's lock,
  or its own `lock`), the lock decides where new chats start, so `model` refuses it: change its
  lock with `lock`, or `unlock` it first. Without a lock, a group or instance file can pin
  `model.default` or `model.provider` (except for WebUI), and `model` refuses too: edit that file.
- Names are 2-32 lowercase letters, digits and `-`, starting with a letter and not ending with
  `-`. Names and ports are
  not reused, and a disabled instance cannot be re-enabled.
- `remove` takes a disabled instance, or a pending one whose `add` you give up on. Its name
  stays taken and its [access trace](#access-trace) stays on the server.
- `remove --purge` frees the name and port of a removed instance too, for a new one. Old
  bookmarks and saved passwords for its address then lead to the new instance. Its access trace
  stays, renamed to `alice.purged-<time>`; rows still waiting for its Google Sheet are dropped.
- `export` saves `alice`'s Hermes data for its users, e.g. when someone leaves: their chats, memories,
  skills, settings and scheduled jobs, as its Hermes backs them up (`hermes backup`). It lands in
  `/var/lib/thinny/exports/alice-<time>.zip`, which only root can read. They load it into a Hermes of
  their own with `hermes import alice-<time>.zip`, and sign in there again.
- It leaves out the files that hold sign-ins or passwords: those Hermes counts as credentials (`.env`,
  `auth.json`, MCP servers' and other services' tokens, its credential vault, the Webapp's sign-in),
  WebUI's keys and sign-in sessions, and the phone line's Asterisk config. Some belong to you (the
  mailbox, the phone line). Chats and settings can still hold secrets users typed in:
  hand it over as you would a password. Copy it to your account
  (`sudo install -m 600 -o "$USER" /var/lib/thinny/exports/alice-<time>.zip ~/`), then e.g. with `scp`,
  and delete both copies once it is handed over. `remove` leaves it, `uninstall` deletes it.
- Export before `disable`: only an active instance's container runs. Hermes makes the archive in the
  container first, so it needs room there (`resize --disk-gb`), and the server needs the size of the
  instance's disk free on top of a tenth of its own. Files the agent made outside Hermes's home
  (`~/.hermes`) are not in it.
- Shell in a container: `sudo incus exec alice -- runuser -l alice` (or `-- bash` for root).
  Both show in the [access trace](#access-trace).
- **`move` is experimental:** so far it has moved one small instance between two servers, once,
  which was down for about ten minutes. Snapshot both servers first.
- `move` takes whole containers over SSH to another server that runs thinny, one at a time, each
  down meanwhile. Everything inside comes along: data, sign-ins, the password, Webapp or WebUI (at
  the new server's WebUI release), the model (unless the new server's model lock pins it),
  language, look and limits; its own `lock` or `unlock` does not: it follows the new server's
  `policy.model_lock`. The new server gives it its own port, address, policy and packages: `lan`,
  `tailscale` and `local` instances get a new address; for `url` ones, point your DNS or tunnel at
  the new server. The old copy stays here, disabled.
- Before a move, run `thinny update --all` on both servers: they need the same Hermes release. Each
  needs room for one container archive. The new server takes them only while its instances' disks stay
  within 80% of its own. SSH must reach the new server as root, or as an account
  with sudo without a password. It asks nothing, so connect once as root by hand to accept the
  host key (`sudo ssh admin@new-server true`). sudo hides your SSH agent: thinny uses root's key
  unless you run `sudo --preserve-env=SSH_AUTH_SOCK thinny instance move ...`.
- A moved instance arrives in no [group](#groups). Its [instance settings](#instance-settings) stay on the old server.

### Local Czech speech recognition

Every instance gets `tinyasr` as a Hermes speech-to-text (STT) provider, with or without a
phone. New instances get it on `add`; existing active ones on the next `thinny update --all` or
automatic update, even without a new Hermes release. `thinny update` alone updates only thinny.

- **Czech only**, whatever the interface language. TinyASR transcribes recordings inside the
  instance, without a key or a cloud copy. The transcript still goes to Hermes and its chat model.
- It becomes the default only where STT is enabled and no provider is selected. Thinny keeps
  explicit choices, including OpenAI set by older phone setups, and leaves their credentials alone.
  A selected cloud provider can still send audio off the server. Phone setup no longer asks for a key.
- To switch an existing phone, run `hermes config set stt.provider tinyasr` as the instance's
  account, then `hermes gateway restart`. If STT is disabled, enable it separately. For long
  utterances, `hermes config set plugins.entries.hermes-3310.settings.stt_timeout 60` before the
  restart allows 60 seconds instead of five. Thinny sets this when connecting a phone using
  TinyASR unless a timeout is already set.

The guest installs Debian's Node.js and FFmpeg and downloads about 33 MiB of pinned, SHA-256
checked files to `/usr/local/lib/tinyasr`. No speech service runs between recordings by default.
If you enable `spoken_pin` in `hermes-3310`, the plugin keeps a model loaded for Czech PINs.
It prefers local TinyASR regardless of the conversation STT provider. See the
[installer](files/tinyasr/install.sh) and the [Czech smoke test](tests/test_tinyasr.py).

## CLIProxyAPI

> **Upgrading with `access = "all"`?** The first `thinny config apply` after the upgrade also
> connects existing WebUI instances. To exclude one, run `thinny cli-proxy-api disconnect NAME`
> **before upgrading**.

The built-in **Webapp** and **WebUI** (`hermes-webui`) use the same commands and settings, whether
[CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI) runs here or on another Tailscale computer.
One proxy can hold several model accounts. Sign in once on its host, not from each instance. Check each
provider's terms first: a personal subscription may not permit proxying, automation or sharing.
Everyone you connect can use the accounts' models and quotas, including from their own programs.
A model lock is a Hermes guard, **not an access control on the proxy**. Don't connect people who
shouldn't have that access. The proxy host sees prompts and responses.

### Run it here

In `thinny config edit` (or edit `config.toml` directly, then `thinny config apply`):

```toml
[cli_proxy_api]
access = "opt-in"
web_ui = "local"
port = 8317
```

```sh
thinny cli-proxy-api status           # UI address, SSH tunnel and where to read its password
thinny cli-proxy-api login openai     # device login; repeat for another account
thinny cli-proxy-api login anthropic # follow the upstream CLI's sign-in prompts
```

Alternatively open the upstream `/management.html` (first use can download it from GitHub).
`local` uses `ssh -L 8317:127.0.0.1:8317 you@server`, then `http://localhost:8317/management.html`.
Read the password privately with `sudo cat /var/lib/thinny-proxy/management`. `off` disables both
the panel and management API. `lan` publishes the same port over HTTPS on a private `lan_address`,
for private LAN sources only, using the [office CA](#access). `tailscale` uses Tailscale Serve HTTPS.
These two publish the **entire upstream**, not just the panel. Limit access to administrators, use
a separate browser profile and don't put it on a public tunnel. Don't change the listener, client
keys, auth directory or management settings through the panel: thinny manages those. Account and
provider settings live in `/var/lib/thinny-cli-proxy-api/` and survive updates and disabling.

### Use another Tailscale computer instead

On that machine run and manage CLIProxyAPI yourself, publish it privately over HTTPS, and issue a
**dedicated inference key** for this thinny host. Set `THINNY_CLI_PROXY_API_KEY` in `thinny config
edit --secrets` (not the management password). Then set:

```toml
[cli_proxy_api]
access = "opt-in"
url = "https://machine.tailnet.ts.net:9443"  # no path, query or trailing slash; port defaults to 443
web_ui = "off"                              # or omit this line for a remote server
```

Run `thinny config apply` after a key change. The peer must appear in this host's Tailscale status
with a Tailscale IPv4 address and a trusted certificate for that name. thinny checks `/v1/models`
with and without the key before switching. If an unchanged peer is offline, thinny warns and keeps
its last verified destination so unrelated work and revocations can continue. It won't fall back
to local accounts or change, publish, update or sign in to a remote server. Switching stops the local service but keeps its sign-ins.
**Set Tailscale grants/ACLs**: allow this host to reach the remote port, and only administrators to
reach management. Deny both to instances' own independent Tailscale clients. thinny cannot control
those identities, subnet routers or their tailnet permissions.

### Give instances access

```sh
thinny cli-proxy-api connect alice
thinny instance model alice                         # asks for the current model list
thinny instance model alice MODEL --provider cli-proxy-api
thinny cli-proxy-api disconnect alice               # exclude even with access = "all"
thinny cli-proxy-api reset alice                    # follow the server default; fresh key if granted
```

- Absent or `off` installs nothing and denies everyone, keeping the choices. `opt-in` needs an
  explicit `connect`. `all` includes new and existing instances except explicit exclusions and Webapps
  locked to another provider. Connecting doesn't switch models. Selecting a model doesn't grant access.
  Switch a selected model or lock **before** disconnecting: otherwise those requests fail.
- To suggest it at `instance add`, use `policy.model_provider = "cli-proxy-api"` with `access = "all"`.
  Set `policy.model` to a model it serves, or leave it empty when unlocked to start on the first
  model. To finish an add waiting for opt-in, connect the pending name and repeat `instance add`.
  After adding accounts refresh the model picker or run `thinny instance model alice` again.
- Switching frontends keeps enrollment if access still applies. **WebUI can't enforce model locks.**
  It starts on the lock's model but users can change it. Switching back to a Webapp locked to another
  provider revokes proxy access. On the Webapp, discovery doesn't extend `allowed_models`.
- Reserve the Hermes provider name `cli-proxy-api` for thinny. WebUI reads the instance's own
  `config.yaml`, so thinny puts the loopback address and key variable name there instead of in the
  Webapp's managed policy. If `thinny doctor` reports a conflict, rename the other provider (also
  check `custom_providers`), then run `thinny config apply`.
- Reserve `port` and `port + 1` on this dedicated server. To change them, apply `off` first.
  A reverse Incus device connects guest `127.0.0.1:8317` to a separate host gate on
  `127.0.0.1:8318`, **never to management**. The guest has only its own revocable key in `.env`.
  Only `GET /v1/models` and `POST /v1/chat/completions` (including streaming) pass. No other APIs,
  query strings or WebSockets. Restarting the gate on enrollment changes can interrupt streams.
  If reconciliation fails, fix the error and rerun `thinny config apply`; check `thinny doctor`.
- Local installation uses the verified Linux amd64/arm64 no-plugin v8 build, Python YAML and
  bcrypt, and Caddy for the gate (also in remote mode). Local releases follow `[hermes]`
  `auto_update` and `min_release_age_hours`, including `thinny update --all --dry-run` and `--now`.
  Backups are private: a container snapshot can hold its old client key. Restore rotates it. A move
  disconnects first; destination access rules apply. Host OAuth sessions aren't backed up or moved.
  After a server restore, rejoin Tailscale if needed, set a new remote key or sign back in locally
  after `thinny config apply`. Uninstall deletes local accounts and data, never the remote service.

## Shared PBX

Optional. Keep using `instance add` as before for a standalone line or no phone. Several instances
can share **one** Odorik registration. Standalone lines on other accounts can run alongside it.
Do not register this SIP account anywhere else.

1. Reserve `10.78.1.1` and the Incus name `thinny-pbx`. Allow the usual `thinny-*` forwarding
   ([Prerequisites](#prerequisites)); **do not** publish or forward any ports to the PBX except
   the optional [private gateway forward](#remote-pbx-gateways) below.
2. In `thinny config edit --secrets`, set `THINNY_PBX_SIP_USER` and `THINNY_PBX_SIP_PASSWORD`.
   Use the plain values, one per line. Only root should read `/etc/thinny/secrets.env` (0600).
   To keep a standalone line's outbound `SIP_CALLER_ID`, copy its value to `THINNY_PBX_CALLER_ID`
   here, not on a gateway. Use 2–17 ASCII digits exactly as dialled, including leading zeros.
   This optional identity applies to the whole line, not to the destination each instance calls.
   To clear it, remove the line from `secrets.env` and run `thinny pbx setup` again.
3. Run these on the host:

```sh
thinny pbx setup                       # installs or reconciles the private PBX
thinny pbx status                      # SIP registration, service and enrolled names
thinny instance add alice --shared-pbx # new client: no Docker, local Asterisk or SIP prompts
thinny pbx connect alice               # asks for PIN, callers and outbound number
thinny pbx connect bob                 # or enroll an existing instance without a local line
```

`setup` provisions an unprivileged Debian 13 container (2 CPUs, 2 GiB RAM, 8 GiB disk) with its
own routed NIC, not an instance or a Webapp. The pinned **hermes-3310** installer runs Asterisk in
Docker **inside that container**. It registers outbound to `sip.odorik.cz`. Registration can take
a minute. The 3310 service is idle until the first client enrolls. `status` reports the server,
not whether a gateway has connected: check its log for `phone: connected to shared PBX`.
`instance list` marks enrolled instances `shared`. Enrolling an existing instance never removes
software already there; thinny refuses a local SIP configuration rather than migrating it.

Use international caller numbers without spaces, comma-separated. `+`, `00` and a bare country
code are equivalent. List each number only once per route. Odorik can present Czech numbers
without `420`; do not enroll the nine-digit alias as a separate number. The outbound number must
be one of that route's callers, digits as dialled (default `00` and the first number). Enter
`-` for inbound only. 3310 enforces the destination and six outbound attempts per route per
hour. A broker restart resets the counter; set a provider spending limit too.

**One mobile on several instances.** Give each a distinct public name, including any instance
already using that number. For example, enter `+420777000111` as a caller on both and accept the
default outbound number on both to let either instance call that mobile directly:

```sh
thinny pbx connect alice --menu-label Vítek
thinny pbx connect bob --menu-label Ivet
```

Anyone presenting that caller ID hears the names **before the PIN**. Never use secrets. Use
1–40 letters with single spaces or hyphens between words. Case and space vs. hyphen don't count
as differences. Omitting `--menu-label` keeps the previous name until disconnect.

- Unknown callers are hung up. With one match, the caller goes straight to that gateway's PIN.
  With two to nine matches, 3310 speaks only those names in Czech. Press one key (`1` for `alice`,
  `2` for `bob` above), then enter the selected gateway's PIN separately. Voice cannot select.
- Keys follow ascending PBX IDs, not enrollment order, labels or online status. A timeout,
  invalid key, offline choice or lost connection ends the call without fallback. The provider
  may bill even rejected calls. Outbound calls skip the menu.
- On the first overlap, thinny installs Piper and NumPy in the PBX and downloads the Czech
  `cs_CZ-jirka-medium` voice there. 3310 renders prompts locally before serving, without a speech
  service or API key. Disjoint caller lists need neither labels nor a PBX voice.

**Local Hermes profiles automatically share the line.** When the default profile is enrolled,
existing and future profiles on its multiplexed gateway inherit the **same PIN**, allowed numbers
and outbound destination. For example, create a profile `qwen` with display name Work on `alice`
above: that mobile now hears **three choices in one menu** (Work, Vítek and Ivet), no submenu.
Other callers hear only their matches. This does not apply to standalone SIP lines or remote `join`.

**Menu names are public before the PIN.** Thinny reserves explicit `--menu-label` names first,
then tries each profile's Hermes bot title (`ui_meta.hermes-bots.title` in `profile.yaml`), then
`display_name`. It skips missing, invalid or duplicate automatic names and falls back to `Profil A`,
`Profil B`, etc., never the private profile ID. Keys can change when choices change. Nine choices
per caller includes remote gateways. Existing choices keep their places when full; excess profiles
wait for capacity on every inherited number.

To override an enrolled named profile's spoken name or return to automatic naming, run while the
line is idle. The override lasts until cleared or the profile leaves the line. Neither command
changes enrollment, tokens or the PIN:

```sh
thinny pbx connect alice --profile qwen --menu-label Work
thinny pbx connect alice --profile qwen --clear-menu-label
```

`thinny setup` (also run by the installer) enables `thinny-pbx-profiles.timer`. It checks two minutes
after boot and five minutes after each run. No command is needed to pick up additions, removals,
bot titles, display names or changed phone settings. Use `thinny pbx connect alice` to change the
line's numbers or PIN. Allow a check interval for propagation. Check `thinny pbx status` and, on errors,
`journalctl -u thinny-pbx-profiles.service`. Busy or failed checks retry on the next tick.
The timer defers changes while Asterisk reports active channels. Run `thinny pbx setup` after
upgrading to install the final in-guest idle check too. There is still a race: a call starting
between the check and the shared service restart can be interrupted, even on another instance.

```sh
thinny pbx disconnect alice --profile qwen  # revoke and persist this exception by profile ID
thinny pbx connect alice --profile qwen     # include again on the next check; no PIN prompt
```

Thinny installs the pinned phone plugin and writes a **separate random token**, public certificate
and phone settings under each profile's own `~/.hermes/profiles/<id>/`. It does not copy other
credentials. Profiles share an account, container and gateway; they are not a security boundary.
Use regular profile files, not symlinks or an existing independent phone configuration. Parked
and standalone profiles are not served. Exclusions survive profile recreation and line reconnects.

Among local instances only enrolled NICs can connect to `wss://10.78.1.1:9443/phone`. They verify the PBX's own certificate
and get separate random tokens, not SIP credentials, AudioSocket access or shared files. The PIN,
speech settings, approvals, schedules and missed messages stay with each gateway. Trust the PBX with
call audio and keypad tones; the telephone network is not encrypted. A lost connection ends the
call; the gateway reconnects without falling back to a local line.

```sh
thinny pbx connect alice     # change numbers or PIN; does not rotate the token
thinny pbx rotate alice      # revoke just this token and install a new one
thinny pbx disconnect alice  # revoke route and token; keep the instance and its speech settings
```

- **Route, token and certificate changes interrupt calls on the shared line.** Use a quiet time.
  Run `thinny pbx setup` after changing SIP credentials or caller ID, after updating the 3310 pin on clients
  (`thinny update --all`), and monthly: it replaces the one-year certificate in the last 30 days
  and distributes only its public part. `thinny doctor` and `thinny pbx status` flag a version
  mismatch or upcoming expiry. Unchanged settings do not restart healthy gateways.
- Keep the host registry (`/var/lib/thinny/instances.json`), PBX home (`/var/lib/hermes-3310-pbx`
  inside `thinny-pbx`), instance `.env` files and backups private. They contain credentials.
  `instance disable` and `pbx disconnect alice` revoke **all** local routes for that instance. If the
  PBX was offline, run `thinny pbx setup` before using it again. Disconnect before moving or restoring one instance;
  reconnect afterwards. After `backup restore --all`, review the restored enrollments and secrets,
  retire the old PBX, then run `thinny pbx setup` to rebuild it. The PBX container itself is not
  in the backups. Rotate tokens restored from an old backup.
- For the protocol and operational limits, see [3310 shared mode](https://github.com/melounvitek/hermes-3310/blob/main/SHARED_PBX.md).
  To check the deployment contract offline with `openssl`, `envsubst` and `websockets>=14,<17`, run
  `THINNY_3310_CHECKOUT=/path/to/trusted/checkout python3 -m pytest tests/test_pbx.py`.
  For the menu check, also install `piper-tts>=1.3,<2` and `numpy` in the test environment and set
  `THINNY_PBX_VOICES` to the directory containing `cs_CZ-jirka-medium.onnx` and its `.onnx.json`.

### Remote PBX gateways

Optional, inbound only. One PBX can also route calls to a gateway on another Thinny PC.
Inviting an offline gateway still changes the menu immediately: for the same mobile, `jb-hermes` is key 1 and `vitek` key 2.
Selecting an offline gateway ends the call. Set a distinct `--menu-label` on the local gateway
first. Work **while the line is idle**: changes can drop calls and restart every local gateway.

1. On the PBX host reserve TCP 9443 outside the Webapp range, dashboard, CLIProxyAPI,
   inference gate, tunnel and other listeners. Use Tailscale with raw TCP Serve. **Before inviting**, restrict tailnet access to
   this server on TCP 9443 to just the intended gateway hosts. Check the effective ACL/grants,
   including broader allow rules: the default may allow everyone. Thinny cannot verify the policy.
   Verify private Serve and access from allowed and denied hosts before relying on it; the offline
   tests simulate Serve and do not test real ACLs.
2. Run these on the **PBX server**. Use a private, root-owned output directory and a new filename.

```sh
thinny pbx setup --allow-remote  # add the loopback IP SAN if absent; resync all local gateways
thinny pbx invite jb-hermes --menu-label Jana --acl-confirmed --output /root/jb.json
# Enter the mobile number(s) when prompted. No remote PIN or SIP settings.
thinny pbx status
```

The first invitation enables private raw TCP Serve → host `127.0.0.1:9443` → Incus `bind=host`
proxy on `thinny-pbx` → `10.78.1.1:9443`. No Funnel, HTTP, TLS termination, SIP forwarding or
new container firewall rules. Reserve this path exclusively for thinny, even during outages;
don't run other listeners or change Serve concurrently. The PBX authenticates by token, not IP.

The 0600 JSON file contains `version` (1), `id`, `token`, `server_ip` (server tail IPv4),
`certificate` (public PEM), `route` (allowed callers and menu label) and `revision` (3310 pin).
**This is a reusable credential**, not a one-time code. Transfer privately over an authenticated
channel, check the pin on both hosts and delete all copies after use. A leaked token lets someone
impersonate that gateway and receive its calls, audio and PIN tones. The PBX admin must also be trusted.

**On the second PC**, use an existing active instance without a standalone SIP line, Asterisk
settings or another shared line. Its local name (`alice` here) need not match `jb-hermes`. Use
Tailscale on the **host** with the PBX visible as a peer routed through `tailscale0`, and OpenSSL.
Keep guest TCP `127.0.0.1:9443` and the Incus device name `thinny-phone` free. Check the invitation
came from the intended admin: it decides the server, trust, gateway ID and allowed callers.

```sh
# Securely transfer the private file to /root/jb.json (root-owned, mode 0600).
thinny pbx join alice /root/jb.json
thinny pbx status
# After success, delete the file from both hosts.
```

First join asks only for this gateway's own keypad PIN. It uses the
usual voice settings, with no outbound number. The enabled 3310 checkout must match the exact
invitation and Thinny pin; `thinny update --all` checks dependencies on enrolled clients.
The gateway verifies `wss://127.0.0.1:9443/phone` against the single exported public leaf in
`~/.hermes/pbx.crt` (`PHONE_PBX_CA_FILE`). Incus listens only inside that guest (`bind=instance`)
and connects from the host only to the server's tail IPv4 on TCP 9443. No new Docker, SIP,
Tailscale in the guest, local PBX route or firewall exception. Anyone inside that instance can
use the proxy and read its credentials. Keep Tailscale running; disconnect before changing tailnets.

`pbx status` checks local configuration, **not** connectivity. Check the gateway log for
`phone: connected to shared PBX`. If interrupted, retry the same command. For renewed trust,
a changed server address or a rotated token, use `join` again with a fresh export for the same ID.
This preserves the local PIN and voice settings. Delete stale exports: replaying one
can roll settings back. The server alone can invalidate a leaked token.

```sh
# Second PC: remove its proxy and phone settings; keep the speech settings.
thinny pbx disconnect alice

# PBX server: choose the appropriate operation.
thinny pbx export jb-hermes --output /root/refresh.json  # same token; no restart
thinny pbx rotate jb-hermes      # invalidate old token, then export again
thinny pbx disconnect jb-hermes  # revoke without the gateway; last removal closes the forward
```

- Client disconnect, disable, removal and uninstall **do not revoke** the token or remove the menu
  choice. Revoke on the PBX server even if the second PC is offline. Stopped containers and backups
  can still hold credentials. Retry an interrupted disconnect before joining again.
- Disconnect before moving or restoring a client. Restoring an enrolled backup (also `--all`)
  detaches the proxy before boot. Retire the old client, verify ACLs, rotate on the server and
  join again with a fresh export, or disconnect locally and revoke on the server.
- After renewal, `pbx setup` names remote admins needing fresh trust. Export and securely deliver
  each new file; export records issuance, not receipt. To change callers or label, disconnect and
  invite again. Never reuse a local instance ID, even a disabled or removed one.
- If interrupted or offline, check `pbx status`, retry `pbx setup` with Tailscale running before
  using the line and verify the resulting enrollments. Revocation can temporarily disconnect **all**
  remotes. If enrollment was saved without a file, use `export`. After a full restore recheck the ACL
  before `pbx setup --allow-remote`; rotate restored credentials. After a tail IP change, check
  the new ACL, repeat `pbx setup --allow-remote` and export for every remote again. Remove the
  forward before switching tailnets or uninstalling Tailscale. If Tailscale is missing, reinstall
  and start it for cleanup: removing the CLI alone doesn't remove persistent Serve settings.
- Disconnect all remotes and finish cleanup **before downgrading**. While remote state exists the
  registry uses a wrapper that prevents older versions from silently discarding it.

## Groups

A group's instances get the same Hermes settings, and commands can take them together.

```sh
thinny config edit --group sales        # create or edit /etc/thinny/groups/sales.toml, check it, apply it
thinny instance add alice --group sales
thinny instance group set bob sales     # join or switch; none: leave
thinny instance group list              # groups and their instances
thinny instance list --group sales
thinny instance restart --group sales   # also resize, login, model, lock, unlock and move
```

- A group's file holds Hermes settings, keys of Hermes's `config.yaml` in TOML (see
  [`group.example.toml`](group.example.toml)):

  ```toml
  [display]
  language = "cs"
  ```

- They join each member's policy, so its users cannot change them. thinny's own policy
  (`approvals.mode` and the model lock) wins over them, and `webapp` is thinny's. A group's
  `agent.environment_hint` follows thinny's own. A list, such as
  `plugins.enabled`, replaces the instance's own.
- Joining a group removes the instance's own values of those settings, and leaving it does not
  bring them back: Hermes's defaults apply. WebUI instances keep their own model (see WebUI).
- Every account in a member's container can read the group's settings, MCP servers' tokens
  included.
- `--group` takes the group's active instances one after another and stops at the first failure.
  With `lock` and `model`, the names are models: `thinny instance model --group sales gpt-5.5`.
  `login` waits for each instance's users in turn.
- To remove a group, move its instances to another group or none, then delete its file. While an
  instance is in a group without a file, `config apply` changes nothing and says so.

### Instance settings

To change just one instance, with or without a group, run `thinny config edit --instance alice`.
It checks and applies `/etc/thinny/instances/alice.toml` when you save. Use the same TOML as
for a group. For example, `terminal.timeout = 90` changes only Alice's timeout, even if the
group sets other terminal options.

The instance file overrides the group file key by key. Lists replace whole lists. Thinny's
own policy still wins over both. As with groups, every account in the container can read the
settings. Remove a key to inherit it again, or clear the file to drop all overrides. This does
not recover values removed from the user's Hermes config. `instance remove --purge` deletes
this file before freeing the name.

### SSH worker

By default thinny pins the agent's terminal to `local` in each container. To use a separate
worker, install and configure `worker-ssh` in the instance first. With a model lock, thinny
adds it to the lock's plugins automatically. Without a lock, enable it before switching:

- Normally, run this on the server as root:
  `incus exec alice -- runuser -l alice -c 'hermes plugins enable worker-ssh'`.
- If thinny already pins `plugins.enabled`, include `worker-ssh` alongside all the existing
  entries in the instance file. Editing the group's list would affect everyone in it.

On the server, run `thinny config edit --instance alice` and add:

```toml
[terminal]
backend = "worker_ssh"
```

**Do not set `plugins.enabled` to just `worker-ssh`**: without a lock, that would replace the
instance's enabled plugins, including any model provider.

Removing the backend setting restores the group's backend or `local`. `thinny doctor` checks
whether Hermes lists the plugin as enabled, not whether it can connect. Check the worker's
identity from an agent chat, not the Webapp's interactive terminal, which stays in the container.

- The plugin must run inside Hermes (`plugins.isolation = "in_process"`, the default). If you
  enable approvals, check that it keeps them (`skip_container_guards = False`). Check what it
  copies to the worker. Keep keys out of group and instance files.
- Give the instance its own SSH and network access. The agent and the instance's users get that
  access too. The worker's files, processes and network are outside thinny's limits, monitoring
  and backups. Removing the settings does not revoke credentials or stop remote jobs.
- File tools and `execute_code` follow the terminal. The email gateway and its Himalaya account
  stay in the container. The browser's Python harness also runs there.

By default, Bot Screen and Chromium follow the terminal (`placement = "terminal"`).
On a worker they need a streaming backend (`supports_streams` and `exec_prefix`) and desktop
software. If the worker lacks these, Hermes refuses to start the desktop.

**For `computer_use` on the worker's screen**, set `policy.approvals` to `"smart"` or `"manual"`.
With `"off"`, Hermes v1.0.8 looks for `cua-driver` in the instance's container instead of on the
worker, even with `placement = "terminal"`.

To run the desktop in the instance's container instead, add this to the instance or group file:

```toml
[bot_desktop]
placement = "gateway"
```

This gives the desktop access to the container's files and network, not the worker's. Terminal
commands still run on the worker. `placement = "auto"` lets Hermes decide; it does not fall back
to the gateway when the worker cannot stream.

## Access

| Method      | Address users open                           | Your part |
| ----------- | -------------------------------------------- | --------- |
| `lan`       | `https://<lan_address>:<port>/`              | trust Caddy's certificate on office PCs |
| `tailscale` | `https://<machine>.<tailnet>.ts.net:<port>/` | the server and users' devices on the tailnet, with MagicDNS and HTTPS certificates |
| `url=<URL>` | your URL, on a host of its own               | a proxy or tunnel on this server, serving HTTPS and forwarding to `http://127.0.0.1:<port>`, or one tunnel for all (below) |
| `local`     | `http://<name>.localhost:<port>/`            | `ssh -L <port>:127.0.0.1:<port> <you>@<server>` |

`lan` and `tailscale` instances share one address, so one's users can get another's sign-in (see
[Security](#security)); `url` and `local` instances each have a host of their own.

Use HTTPS for network addresses: on plain HTTP, browsers turn off the Webapp's clipboard,
microphone, notifications and the Bot Screen. `<name>.localhost` through SSH keeps them.

**LAN certificate:** thinny runs Caddy with its own certificate authority and owns
`/etc/caddy/Caddyfile`. It copies the root certificate to `/etc/thinny/office-root.crt`, readable
by any account. While an instance or the dashboard uses LAN access, Caddy also serves it on the
office network at `http://<lan_address>/office-root.crt`; thinny prints the link when an instance
gets LAN access. Download it on each office PC, install it as trusted and restart the browser:

- Windows: open it, "Install Certificate", "Current User", "Trusted Root Certification Authorities"
  (or for all accounts, as administrator: `certutil -addstore Root office-root.crt`).
- macOS: `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain office-root.crt`,
  or in Keychain Access add it to the System keychain, open it and under "Trust" set "When using
  this certificate" to "Always Trust".
- Arch, Fedora: `sudo trust anchor --store office-root.crt`.
- Debian, Ubuntu: `sudo cp office-root.crt /usr/local/share/ca-certificates/` (keep the `.crt`
  extension), then `sudo update-ca-certificates`.
- Browsers that ignore the Linux store need it imported too: Chrome, Chromium and Firefox on
  Debian and Ubuntu (snaps included), and Firefox from Mozilla or Flathub. Chrome:
  `chrome://certificate-manager`, "Local certificates", "Installed by you", "Trusted Certificates",
  "Import". Firefox: in settings, "Certificates", "Manage certificates" (or "View Certificates…"),
  "Authorities", "Import…", "Trust this CA to identify websites". Opening it in GNOME's
  Certificate Viewer doesn't trust it.

Over plain HTTP, someone on the office network could swap the file; where that matters, copy it
with `scp <you>@<server>:/etc/thinny/office-root.crt .` instead.

**One tunnel for every `url` instance:** set `access.tunnel_port` (e.g. `8080`) with
`thinny config edit`. Caddy then serves every `url` instance at `http://127.0.0.1:8080`, by the
host of its address. Set up the tunnel once, e.g. with Cloudflare:

1. `cloudflared` on this server, with a tunnel route from `*.example.org` to
   `http://127.0.0.1:8080` and a proxied DNS record `*.example.org` pointing to the tunnel. The
   free certificate covers one level: `jirka.example.org`, not `jirka.hermes.example.org`.
2. Cloudflare Access in front, e.g. with an email code.

Then an instance needs only its address:

```sh
thinny instance add jirka --access url=https://jirka.example.org/
```

An address has no path, and no two instances share a host: they would share the browser's origin,
and whoever is root in one could act as the other's signed-in user.

## Telegram

Each instance's user can get a Telegram bot of their own with one link, through a manager bot
(Telegram's managed bots). Set it up once:

1. In Telegram, create the manager bot with [@BotFather](https://t.me/BotFather) (`/newbot`), e.g.
   `@acme_hermes_bot`.
2. In BotFather's app (*Open*), choose the bot, then *Bot Settings*, and turn on *Bot Management Mode*.
3. Put its token in `secrets.env` with `thinny config edit --secrets`:

   ```sh
   THINNY_TELEGRAM_MANAGER_TOKEN=123456:ABC-...
   ```

Then, after `thinny instance login alice`:

```sh
thinny instance telegram alice
```

It prints a link for alice's user, such as
`https://t.me/newbot/acme_hermes_bot/acme_hermes_alice_bot?name=Hermes`, and waits. They open it in
Telegram and tap *Create*. thinny shows who created which bot and asks whether it is alice's; with
`y`, it connects the bot and restarts alice's gateway, and the bot greets its user. Only that user
can write to it. Their chat is also Hermes's Telegram home channel, so Hermes does not ask for one.

- Anyone who knows the manager bot can create a bot through it, also with the suggested name.
  Check the name and Telegram ID before you answer `y`; `n` skips it.
- The manager token gets the token of every bot created through it. It stays in `secrets.env`.
- The bot belongs to its user: it is in their BotFather, where they can rename or delete it.
- Ctrl+C stops the wait. A bot created meanwhile waits up to 24 hours: run the command again and
  confirm it. One wait at a time per server; other thinny commands run meanwhile.
- Run it again to give an instance another bot, e.g. when its user deleted theirs. A moved
  instance keeps its bot.

## Email

Each instance can get a mailbox of its own. The people you name can email the agent and get its
replies, and its scheduled jobs can mail the first of them. Hermes reads the mailbox and sends from
it with its [email gateway](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/email).
All instances of a server use one provider, `email.provider`:

- `custom`: mailboxes you create at any provider with IMAP and SMTP, such as Gmail or your own mail
  server. thinny connects them and never deletes them.
- `purelymail`: thinny creates `alice@<your domain>` at [Purelymail](https://purelymail.com/) ($10 a
  year for any number of mailboxes) and deletes it with the instance. The least work.

thinny installs **hermes-mailthreads** on new instances and rolls it out to existing ones with
`thinny update --all`. With email connected, a new message starts a separate session even if its
subject matches an earlier one. Use Reply to continue a conversation. The plugin needs Hermes's
usual `plugins.isolation = "in_process"`.

If you used `unthread`, thinny replaces it in the enabled list, not on disk. Keep its private
`$HERMES_HOME/unthread/threads.sqlite3` in place: Mailthreads reuses it. Never enable both plugins.
An explicit `plugins.disabled` entry for either prevents automatic activation. If you already
turned `unthread` off yourself, run `hermes plugins enable hermes-mailthreads` in the instance and
restart its gateway. If you pin your own `plugins.enabled` list, replace `unthread` there after
upgrading. The model lock lists Mailthreads like the phone plugin, ready for email set up outside
thinny too. Disable it in the instance's policy with `plugins.disabled = ["hermes-mailthreads"]`.
If you installed Mailthreads from another source, thinny leaves that copy in place. It won't
turn it on automatically unless the model lock or your own policy lists it by name.

### Your own mailboxes

1. Set your provider's servers with `thinny config edit`:

   ```toml
   [email]
   provider = "custom"
   imap_host = "imap.example.org"   # port 993, TLS
   smtp_host = "smtp.example.org"   # port 587, STARTTLS
   authserv_id = "mx.example.org"
   ```

   `authserv_id` is the name your provider's mail server signs its checks of incoming mail with.
   Mail a mailbox there from another provider, open the message's headers (*Show original* or
   *View source*) and take the first word of the topmost `Authentication-Results:` line, before
   the `;`. Gmail's is `mx.google.com`. Hermes answers only mail this server says it verified, so
   with a wrong id it answers none. Check a few messages: a provider that names whichever of its
   servers took the message does not work. The provider must also remove such lines with its id
   that came with the mail: else a forged sender can bring their own. Large providers do; check a
   mail server of your own.
2. Create a mailbox for the instance. Use it only for the agent: its users can read its password.
   It must take its whole address and a password over IMAP and SMTP (Gmail: an
   [app password](https://support.google.com/accounts/answer/185833)). Providers that take only
   OAuth sign-ins, such as Microsoft 365, do not work. Then:

   ```sh
   thinny instance email alice --address alice@example.org anna@example.com boss@example.com
   ```

   It asks for the mailbox's password and signs in to both servers with it. Only then does it set
   alice's Hermes up with it and restart alice's gateway.

### Purelymail

1. Create a Purelymail account and add your domain. Add the DNS records Purelymail lists for it at
   your DNS provider: the ownership TXT record, MX, SPF, the three DKIM records and DMARC. On
   Cloudflare, keep them *DNS only*, not proxied.
2. In the domain's settings, turn off *symbolic subaddressing*. With it on, Purelymail ignores dots
   and may cut addresses at symbols such as `-`: mail for `office-sales@` could reach `office@`.
3. Set the domain with `thinny config edit`:

   ```toml
   [email]
   provider = "purelymail"
   domain = "example.org"
   ```

   Then create an API token in Purelymail and put it in `secrets.env` with `thinny config edit --secrets`:

   ```sh
   THINNY_PURELYMAIL_API_TOKEN=...
   ```

4. Then:

   ```sh
   thinny instance email alice anna@example.com boss@example.com
   ```

   It creates `alice@example.org`, sets alice's Hermes up with it and restarts alice's gateway.

### Both

The server must reach the IMAP server on port 993 and the SMTP server on 587 (Purelymail's:
`imap.purelymail.com` and `smtp.purelymail.com`). Some hosting providers block outgoing mail ports:
netcup's default firewall policy *netcup Mail block* does (ports 25, 465 and 587), so remove it from
the server. That opens port 25 too, but thinny's firewall keeps the instances from it: they send mail
through your provider. Until Hermes reaches both, it logs `email failed to connect` and tries again
every few minutes. `thinny doctor` checks that the server reaches both, and with Purelymail, that the
domain passes Purelymail's DNS checks.

Only `anna@example.com` and `boss@example.com` can write to alice.

- Name whole addresses. Hermes ignores mail from anyone else, without an answer. thinny refuses
  `*`: whoever can write to the agent can have it run commands in its container.
- Hermes answers only mail whose sender the provider could verify (DMARC, SPF or DKIM), so a forged
  sender gets nothing (but see `authserv_id` above).
- **Best effort:** Hermes skips mail that arrives while its gateway restarts (a Hermes update,
  `config apply`, `reset-password`, a reboot) or while the instance is disabled. That mail stays
  unread in the mailbox, and its sender has to write again.
- Hermes does not mail the first address about its restarts ("back online", "shutting down"):
  thinny's policy turns that off.
- Its agent can also send mail from the mailbox, attachments too, and read it, when its users ask:
  with Hermes's himalaya skill and [himalaya](https://github.com/pimalaya/himalaya) v1.2.0, which
  thinny installs in the instance. The mailbox is an account named after its address, added to its
  users' own himalaya config, if any. thinny's policy tells the agent so, and where its users'
  address is. No copy of what it sends is kept.
- Run it again to change who can write to it; without addresses it keeps them. `--new-password`
  gives a Purelymail mailbox a new password; for your own, change it at your provider, then type
  the new one with `--new-password`. The password is in the instance's `.env`, where its users can
  read it: the mailbox is theirs.
- An instance keeps its mailbox: thinny gives it no other. A new `provider` applies to instances
  without one.
- thinny never takes over a mailbox it did not create at Purelymail, and gives none to role names
  such as `postmaster`, `abuse` or `admin`. If Purelymail created one but its answer never came,
  thinny says so: delete the mailbox in Purelymail and run the command again.
- `remove` deletes a Purelymail mailbox, with all its mail, before the container. When Purelymail
  fails, nothing is deleted: run it again. `--keep-mailbox` leaves the mailbox in Purelymail.
  `uninstall` deletes every Purelymail mailbox it can and names the rest. Your own mailboxes stay,
  with their mail.
- The API token manages every mailbox of the Purelymail account. It stays in `secrets.env`. Keep
  people's mailboxes in another account, or at least on another domain.
- `move` takes the mailbox along: the new server deletes a Purelymail one when it removes the
  instance, with its own `THINNY_PURELYMAIL_API_TOKEN` (of the same Purelymail account). After the
  move, check that the instance still gets and sends mail. When a move fails after the instance may
  have reached the other server, remove the copy here with `--keep-mailbox` if it did.

## Updates

thinny manages Hermes updates for all instances. It hides the Webapp's update notification and
blocks Hermes's own updater, including `hermes update` in the terminal. The command palette may
still list “Update Hermes”, but it cannot install an update. This does not prevent someone with
shell access from changing the checkout directly.

Every night at `hermes.update_time`, after the [backup](#backups) when it is on, thinny:

1. Updates itself: it pulls the clone it was installed from (`git pull --ff-only`) and, on a new
   commit, runs its `install.sh`, which also applies `config.toml`. If that fails, the run stops
   there. If a Hermes install needs repair, thinny defers its own update so setup won't restart
   the gateway before the repair. A private clone needs read access without a password, such as a
   deploy key.
2. Installs the latest stable Hermes release that is at least `min_release_age_hours` old (a newer
   one waits for its turn without holding it back; never one out before the release the instances
   run, while GitHub lists that one), with the
   plugins from Hermes's catalog (the Claude plugin, the language pack) at the versions that
   release pins, and the built-ins a new thinny brings (packages, plugins and TinyASR for every
   instance), which do not wait for a new release. By default it updates one instance at a time
   and stops at the first failure; the next run finishes the job.
3. Does the same for WebUI's stable releases, on the instances that use it. WebUI restarts
   with every gateway restart, which a new Hermes needs. Then checks [Thinny Minimal](#webapp-defaults)
   on active Webapps, even if thinny and Hermes were already up to date.
4. Whatever came of steps 2 and 3, updates Claude Code and deletes the scheduled jobs' sessions
   older than 30 days in the active instances (Hermes's own retention, 90 days by default, still
   applies to the rest).

With `auto_update = false`, it skips step 1 and the Thinny Minimal check. Unless an update is
unfinished, steps 2 and 3 only report available releases and built-ins. The result is in
`/var/lib/thinny/update-status.json`, the log in `/var/log/thinny.log`.

```sh
thinny update                   # thinny only
thinny update --all             # steps 1-4, even with auto_update = false; no backup first
thinny update --all --now       # the same with the latest releases, whatever their age
thinny update --all --dry-run   # only report what --all would do to Hermes, WebUI and built-ins
```

- **There is no rollback.** Hermes databases cannot be downgraded. Snapshot the server before
  `update_time` (see [`extras/netcup-snapshot`](extras/netcup-snapshot/)), or turn on
  [Backups](#backups): the nightly update then runs only after a backup that worked, which `thinny
  backup restore --all` on a new server brings back as it was, at its release.
- A gateway restart waits for a reply in progress, but cuts off scheduled jobs. Keep them away
  from the nightly run.
- For the built-in Webapp, a restart and `thinny doctor` also ask the gateway whether it serves
  the Webapp. The sign-in redirect alone can work with a missing or stale build. This check
  doesn't sign in or test individual assets. After an interrupted update, run `thinny update --all`
  to finish it. If no update is unfinished but the build is missing or stale, run `hermes webapp
  --build-only` as the instance's account in its container. A restart alone won't rebuild it.
- If finishing an interrupted update needs a fix in thinny itself, as root in the trusted clone
  (normally `/usr/local/src/thinny`), run `git pull --ff-only` and then `./bin/thinny update --all`
  to repair with the new code before setup. Once that succeeds, run `sh install.sh`.
- The update never reboots the server.

### Parallel Hermes updates

**Already using `parallel_updates = true` under `[hermes]`? More than two instances can now be
interrupted at once.** Leave it off (the default) if you need one-at-a-time restarts or can't spare
CPU and disk I/O for simultaneous builds alongside normal use.

This applies only to step 2 of a **new nightly rollout**, after a successful backup when enabled.
Manual updates, repairs and separate WebUI releases stay serial. The first instance needing work
(in port order) must finish alone. Each update includes installation, restart (including WebUI),
health checks and prompt refresh. As each finishes, another can start even while a neighbour is
waiting for a reply.

- thinny allows one update per four CPUs available to the updater, rounding down. Below eight CPUs
  or if it can't determine CPU affinity, it updates one at a time.
- Before each additional start, available RAM must cover the full limits of **all** updates in
  progress and the next instance, plus 2 GiB for the host. For each, thinny counts the higher of
  its live limit and `container.update_memory_mb`. This is a check, not a reservation.
- If memory is short or a limit is unknown or unlimited, thinny waits for a completion and checks
  again, without skipping ahead. With nothing running it starts the next instance alone. A memory
  boost left over at the start or after an update keeps the rest of the rollout serial.

On failure thinny stops starting new updates and lets those already started finish. A slow failure can
be detected after several others have finished. Even a failed prompt refresh stops new starts, but
doesn't by itself cause a reinstall. The next run repairs incomplete instances first, at the same
release, before moving on. While repairs are owed, leave settings and gateways alone; thinny defers
its own update and skips maintenance on unfinished instances.

If the log names `/run/thinny-update-pool`, a command may still be running inside a container after
thinny stopped. This blocks retries and other changes to instances, not the backup. Don't remove the
file while an update or its commands may still be running.
The safest recovery is to reboot the server, then let the next nightly run finish. Only if you've
verified that all those commands have ended can you remove that file instead. **Keep**
`/var/lib/thinny/update-unfinished`: it records the release and the instances to repair.

## Backups

Every night, just before the update, thinny backs up every instance's container and its own settings to
another machine over SSH with [borg](https://www.borgbackup.org/): encrypted, and storing only what changed.
Backups are off until `[backup] target` is set. Restore one instance or bring the server's settings
and instances to a new server. Neither native nor file backups capture running processes or live connections.

**Keep the passphrase.** You need it and SSH access to the backup machine to restore on a new server.

### Setup

1. Install borg on the backup machine, a Linux server or NAS with SSH: `apt install borgbackup`, or the
   NAS's package. Debian's and Ubuntu's borg 1.2 and 1.4 work with each other.
2. Name it in `config.toml` (`thinny config edit`):

   ```toml
   [backup]
   target = "you@nas:thinny-backups"   # a relative path is in that account's home
   ```

3. Run `thinny backup init`. It logs in to the backup machine as `you`, once: with your password, or
   with your SSH key if you run `sudo --preserve-env=SSH_AUTH_SOCK thinny backup init` (sudo hides your
   SSH agent). You confirm the machine's host key. thinny keeps nothing of that login. There it:
   - adds thinny's own key to `~/.ssh/authorized_keys`, allowed only `borg serve --append-only` in that
     folder: it can add backups, and what it deletes or changes can be brought back until the monthly
     cleanup (see [Limits](#limits));
   - creates the backups, encrypted with a new **passphrase that thinny shows once**. Keep it off the
     server, e.g. in your password manager: without it, nothing can be restored. The server keeps a copy
     in `secrets.env` for its nightly runs;
   - leaves a spare copy of the backups' key beside them (`thinny-backups.key-copy`, see below);
   - adds a monthly cleanup (the 1st, at noon) to its crontab, which frees the space of old backups.
     Where there is no crontab (some NAS), it prints the line for the NAS's task scheduler.

   Run again, it changes nothing that is set up. On another SSH port, give the host a `Host` entry with
   `Port` in `/root/.ssh/config`.

A Hetzner Storage Box is not supported: its SSH cannot run init's setup, nor restrict thinny's key.

### Every night

```sh
thinny backup          # back up now
thinny backup list     # the backups: each run, with its instances
```

- thinny backs up each container (active, disabled or pending) without stopping it,
  from an instant snapshot, then the server's settings, tokens, instances and access traces, and the
  certificate authority office PCs trust. Exports stay out.
- It keeps 7 daily, 4 weekly and 6 monthly backups of each instance and of the server. A run that
  stopped before its server archive was published isn't offered for restore. The next successful run
  deletes incomplete runs and checkpoints. A removed instance's
  backups go as the server's of the same runs are pruned.
- **If the backup fails, the update waits** for one that works (`thinny update --all` does not). An
  active or disabled instance without its container fails it too. `thinny status` and `doctor` fail
  then, and when no backup worked for 36 hours. [`extras/nightly-watch`](extras/nightly-watch/) can
  watch it too (`thinny-backup`).
- By default each instance takes a few minutes, even with little changed (about 2.5 for 3 GB on a test server):
  Incus exports it whole, to the server's disk, before borg reads it. When one does not fit there above
  the disk's last tenth, the backup fails. Only what changed goes over the network.
- The [access trace](#access-trace) notes each backup as `incus export <name>`, so its users can see
  their data is backed up.

### Incremental backups (experimental)

For **large instances with few changes**. Native exports remain the default. File backups and their
restores require `python3-yaml`, GNU tar and `setpriv` (util-linux) with capability support on the
thinny server. Use the distribution packages with one of these combinations:

| Server | borg | Incus |
| --- | --- | --- |
| Debian 13 | 1.4.x | 6.0.x |
| Ubuntu 24.04 | 1.2.x from 1.2.8 | 6.0.x from 6.0.0 |
| Ubuntu 26.04 | 1.4.x from 1.4.4 | 6.0.x from 6.0.5 |

On Ubuntu, the minimum versions above were tested together. Later stable patches in the same series
are accepted, not individually tested. The Incus client and server may differ in patch level; both must
meet the minimum. Check `borg --version` and `incus version` before upgrading or rolling back:
pre-releases, other series and versions below the minimum block file backups and restores on Ubuntu.

Use the same stack for recovery. Upgrade the recovery copy of thinny **first**, even if you already
use incremental backups: eligible Docker instances can now switch from native exports to `files-v2`.
Set `incremental = true` under `[backup]`, run `thinny backup` and try a restore on a spare server
before relying on it. Check the restored containers, including files deleted from lower image layers.

- Instead of reading a whole export, borg reads the files of an Incus read-only snapshot. It uses
  inode, size and change time (rather than modification time) to reuse unchanged files. It still visits
  every path; many small files, a first run or rebuilding `/root/.cache/borg` can be slower. Each
  archive stands alone after pruning. Allow for both formats in storage until older backups age out.
- The trace shows `incus snapshot create <name> thinny-backup`. Reserve that snapshot name. A run
  interrupted by a reboot can leave the snapshot consuming space as writes continue; run `thinny backup`
  again to clean it up. Don't change snapshots during a backup. This isn't an application-level freeze.
- File backups intentionally omit Unix socket entries and their own metadata, wherever they are,
  whether live or stale. Applications or service managers must recreate them on startup. This goes by
  type, not name: parent directories, regular files named `*.sock` and even symlinks to sockets are
  still backed up. Such a symlink can point to a missing socket after restore.
- `files-v2` preserves character `0:0` nodes under `rootfs` (including linked OverlayFS whiteouts).
  These can hide deleted files. Thinny keeps them even in Docker work directories; it never opens
  them. Tested with Docker `overlay2`, `userxattr`, index and metacopy off. Device attributes,
  incomplete or excessive links (over 4096 linked whiteout names), trusted attributes and unrecognized
  overlay metadata such as file handles or redirects rule out v2. Trees without these devices still
  use the `files-v1` rules. Either file format extracts with borg unable to create other devices.
- FIFOs, other devices, unsupported special files and nested subvolumes still require a native
  export, as do deep, long or non-UTF-8 paths to back up and metadata outside staging limits. Thinny
  removes the snapshot and logs why it uses the usual export **for that instance** (a slightly later
  instant, also traced). A read error, borg warning or unsupported software version fails the run
  instead. Neither format guarantees inode flags such as immutable, append-only, nodump or no-CoW;
  don't rely on them after restore.
- Restoring either file format needs free space and inodes under `/var/lib/incus`. Budget two
  uncompressed copies (private extraction and Incus upload), file and directory overhead and pool
  growth, above the last 10% of the disk. Counting sparse files at full size can refuse a restore that
  would fit. The estimate doesn't guarantee space, especially with concurrent writes or shared extents.
  A retry removes unfinished staging first. The safety copy before a single restore is still native.
- Leave room on the instance's disk too. Restoring from files preserves sparse file contents but may
  write out empty regions that share a borg chunk with data. Compression helps, but the restored files
  can take more space.
- To go back to native backups, set `incremental = false`. No repository conversion is needed. **Don't
  downgrade thinny** during recovery or while you need file backups. A v1-only reader refuses v2;
  versions predating file backups could delete the instance before failing to import. Keep this version
  or newer for recovery. A whole-server restore stays on its chosen run and brings back the old server's
  setting too.

### Restore an instance

```sh
thinny backup restore alice                              # from the newest backup
thinny backup restore alice --from 2026-11-18T03:00:12   # a run from thinny backup list
```

- Only an active instance: it stops `alice`, backs up its state then (`before-restore.alice.<time>`,
  kept 30 days; `--from` takes it back), replaces its container with the backup's and finishes it
  like a [moved](#instances) instance, at the server's Hermes release.
- The restore brings back the instance's saved data, password, sign-ins and user settings. A sign-in
  renewed since may need `thinny instance login alice` again.
- It refuses a backup from a newer Hermes release than the server's, and runs only when no update is
  unfinished. If it stops halfway, run it again: it goes on where it stopped. Until then, every backup
  fails, and the nightly update waits. If the import keeps failing, before it is verified you can also
  pass `--from before-restore.alice.<time>` with **this restore's** fallback (see `thinny backup list`).

### Rebuild on a new server

1. [Install](#install) thinny on the new server, with the same `[backup] target`. If instances use
   Tailscale, sign the server in to it first.
2. `thinny backup init` adds the new server's key on the backup machine and asks for the passphrase.
3. `thinny backup restore --all`, or `--from <run>`. It refuses a server that has instances, even
   removed ones, a run that lacks an active or disabled instance's backup, and names that the new
   server uses for its own containers, pools or accounts.

- It brings back `config.toml`, `secrets.env`, group and instance files, access traces and the certificate
  authority, and every instance at its old port and address, at the Hermes release of the backup.
  Disabled instances stay disabled.
- If it stops halfway, run it again. A `config.toml` that names a network interface, or for `lan`
  instances a LAN address, the new server lacks stops it before the instances: correct it with `thinny
  config edit`, then run it again.
- Then point DNS or your tunnel at the new server for `url` instances, and on the backup machine
  delete the old server's line in `~/.ssh/authorized_keys` (ending in `thinny-backup@<old hostname>`).
- Not in the backups: the dashboard's history and your tunnel's settings. Mailboxes and Telegram bots
  live outside the server and work on.

### Interrupted restores

- For either restore, `thinny doctor` and `thinny status` tell you which command to repeat. Don't
  run `incus start`, remove `/var/lib/thinny/restore.json` or change the containers by hand. Instance
  changes wait for the restore. `thinny config edit` can still save corrections without applying them.
- Each import gets a temporary Incus project with autostart off. Only after Borg **and** Incus succeed
  and the stopped container moves back to the default project does thinny record it as verified and
  give it its normal name. For both file formats, tar must succeed too. thinny compares the extracted and
  imported trees with the backup's metadata (paths, types, sizes, links, ownership, permissions, mtimes
  and extended attributes). This isn't a second hash of file contents; borg checks its chunks.
  A retry discards an unfinished attempt and keeps verified imports. If Incus is still working, wait
  for the operation to finish first (`incus operation list --all-projects`).
- This assumes thinny's own profiles and containers. Backups refuse a local `boot.autostart=true`:
  an older archive with that manual override can start even in the temporary project. An unknown
  container or an old or damaged restore record needs manual inspection, not a forced retry. Finish
  any restore before upgrading; earlier versions' imports aren't protected by the temporary project.

### Limits

- **A server broken into cannot delete backups for good, until the next monthly cleanup** on the
  backup machine, which makes deletions final, possibly within minutes. After a break-in, turn that
  cleanup off at once; borg's docs on append-only mode tell how to bring deleted backups back.
- It can replace the backups' key, so that the passphrase no longer opens them. Then, on the backup
  machine: `borg key import ~/thinny-backups ~/thinny-backups.key-copy`.
- The server must hold no other way into the backup machine, such as your own SSH key or password
  there: whoever breaks into it could delete the backups with that.

## Status and checks

```sh
thinny status   # releases, last update and backup, the nightly schedule, containers, gateways
thinny doctor   # every isolation and health check, with fixes
```

Both show when thinny's nightly run, the OS upgrades and their automatic reboots come, as systemd and
apt have them, also after changes by hand:

```
OK   nightly: backup and update at 03:00 (next 2026-11-22 03:00); OS upgrades at 00:15 (+ up to 30min), reboots when needed at 01:45
```

Both exit with status 1 when a check fails (not on warnings), so monitoring can use them. Both only
read, so for a sudo account that needs a password to run them unattended over SSH, allow exactly
these two without one, with `sudo visudo -f /etc/sudoers.d/thinny-checks`:

```
<you> ALL=(root) NOPASSWD: /usr/local/sbin/thinny status, /usr/local/sbin/thinny doctor
```

## Dashboard

An optional history, kept for `retention_days`, of each instance's CPU (as a share of its limit), memory
without file cache, disk use against its size, disk reads and writes, network, processes and
out-of-memory kills, and of the server's CPU, memory and disk. It sends no alerts.

```toml
[dashboard]
enabled = true
access = "local"        # local | lan | tailscale
port = 9200             # outside webapp.port_range
retention_days = 30
subscription_usage = false   # true: also each instance's subscription usage, turns and tokens, hourly (see below)
```

Then run `thinny config apply` on a terminal (`thinny config edit` does it too). The first time, it
lists what it installs and asks: Prometheus and its node exporter from the distribution, Grafana from
Grafana's apt repository, about 450 MB to download, 2.2 GB of disk plus the history (about 10 MB a
day), and 0.3 GB of RAM. Without a terminal (`install.sh`, the nightly update) it installs nothing
and says so.

| `access`    | Address users open                           | Your part |
| ----------- | -------------------------------------------- | --------- |
| `local`     | `http://localhost:9200/`                     | `ssh -L 9200:127.0.0.1:9200 <you>@<server>` |
| `lan`       | `https://<lan_address>:9200/`                | office PCs trust Caddy's certificate (see [Access](#access)), and port 9200 is open to them |
| `tailscale` | `https://<machine>.<tailnet>.ts.net:9200/`   | as for instances |

Sign in as `admin` with the first password, in `/etc/thinny/dashboard.env` (`sudo cat` it; only root
reads it). A password changed in Grafana stays in Grafana only.

- **With `lan` or `tailscale`, open it in a browser profile of its own.** Browsers send a site's
  cookies to every port of its address, so a Webapp opened in the same profile gets the dashboard's
  sign-in, and its users are root in their container. Through the SSH tunnel, `localhost` shares
  no cookies with the instances' `<name>.localhost`.
- Everything is read on the server: Incus's metrics, with a certificate that can read nothing
  else, the server's own, and each instance's disk use, which thinny writes every 5 minutes. Only
  the subscription usage (below) runs a command in the containers, which may renew the provider's
  sign-in there, as Hermes does. Nothing else changes in them or their firewall, and they cannot
  reach the dashboard.
  Prometheus, its node exporter, Incus's metrics and Grafana listen on 127.0.0.1 only (9090, 9100,
  8444 and `port`); Caddy or Tailscale publish Grafana.
- Grafana reaches nothing but the server: no usage reports, update checks or plugin downloads.
  Plugins cannot be installed from it, and it has no snapshots or public dashboards.
- Unattended upgrades update Grafana from its repository, new major versions included. Prometheus
  and its node exporter get the distribution's updates (on Ubuntu they are in universe, whose
  security fixes come with Ubuntu Pro). The nightly update renews Grafana's signing key.
- `enabled = false` stops it and takes back its address, Incus's metrics and Grafana's repository.
  The packages (their services masked), the password and the history stay, and turning it on again
  asks nothing.
- `doctor` checks that its services run on 127.0.0.1 only and Prometheus gets every number.

**Subscription usage** (`subscription_usage = true`, off by default): once an hour, thinny runs
`hermes usage --json` in each running instance, as its account, as `thinny instance usage` does.
The dashboard then shows how much of their ChatGPT or Claude subscription's 5-hour and weekly limits
the users of the instance you choose used, and the weekly one of the 10 that used the most. Only
these two shares: no plan, credits, reset times or accounts. Next to them, their turns and tokens
of the last 5 hours and 7 days, read from Hermes's chats in the instance: only how many, nothing of
what they say.

- **Tell the instances' users before you turn it on.** Whoever can sign in to the dashboard sees
  their use hour by hour, for `retention_days`. The limits are the whole subscription's: with their
  own account, they include what they do outside Hermes too (ChatGPT, Claude.ai, Codex).
- Every check shows in each instance's [access trace](#access-trace) as `thinny metrics ran its
  commands in alice`: about 24 entries a day, also in its Google Sheet.
- ChatGPT: normally one request for the limits, no model call. Claude: Claude Code starts and asks
  Anthropic, without using any of the limits. Anthropic limits how often a sign-in can read them:
  users report that frequent reads block the readout for hours, also in their own Claude Code. Once
  an hour is far below what status-line tools ask. Each check runs within its instance's CPU and
  memory limits, four instances at a time, up to 20 s each.
- An instance that is stopped or not signed in, or whose check fails, shows a gap. Turns and
  tokens count also while it is not signed in. While thinny's file is over 2 hours old, the
  panels show nothing, and `doctor` warns.
- Turned off, the checks stop within 5 minutes. The history stays until `retention_days` ends.

## Access trace

thinny notes successful **Webapp sign-ins** (not WebUI), for example:

```text
2026-12-13T09:14:32+01:00 Webapp sign-in to alice from 192.0.2.7
```

Once a minute it reads new `login_success` entries in Hermes's `~/.hermes/logs/dashboard-auth.log`.
It uses the time of sign-in, not the time of the check. It starts without importing old sign-ins and
resumes where it left off after a restart. Opening another tab or renewing a session does not count.
Hermes also logs a desktop app's sign-in once it accepts the credentials, even if the app never
finishes connecting. The checks themselves show up as
`thinny trace ran its commands in alice` once per run of the trace, not every minute.

**The IP goes everywhere the trace goes**, including the instance's users and their Google Sheet.
It is the address Hermes reports, not proof of who signed in. It depends on what the proxy passes on;
with only a loopback address (as through SSH) the trace says `IP unavailable`. Unlike Incus events,
sign-ins come from inside the instance: its users can change the log, and entries can be lost if
Hermes rotates them out before thinny reads them.

When someone reaches into an instance's container through Incus, with `incus exec`, `incus shell`,
`incus console` (or its log), `incus file`, a snapshot or an export, thinny notes the time and the
command. thinny's own commands there are noted once per run of thinny, e.g. `thinny doctor ran its
commands in alice` (`doctor` reads the instance's `.env`, among others). Expect regular entries from
the nightly run (`thinny update --scheduled`) and its [backup](#backups) (`incus export alice`),
every `thinny status` and `doctor`, and with the dashboard's [subscription usage](#dashboard),
`thinny metrics` once an hour.

- **On the server:** `journalctl -t thinny-trace`, and per instance in
  `/var/lib/thinny/trace/<name>/admin-access.log`.
- **Inside the instance:** the same file, read-only, at `/var/log/thinny/admin-access.log`. Its
  users can ask their agent to read it.
- **Off the server**, out of reach of whoever is root on it: the entries have the syslog tag
  `thinny-trace` and the facility `authpriv`, so they can go wherever your logins go. With
  rsyslog (`apt install rsyslog`), put this in `/etc/rsyslog.d/50-thinny-trace.conf`, then run
  `systemctl restart rsyslog`:

  ```
  if $programname == "thinny-trace" then action(type="omfwd" target="logs.example.org" port="514" protocol="tcp")
  ```

- **In the instance's Google Sheet**, which its users own. Every change to it shows in its
  version history (File → Version history). See below.

**A Google Sheet per instance.** The instance's users create a sheet, open Extensions → Apps
Script, replace the code with this, put in the sheet's ID (the part of its address between `/d/`
and `/edit`), and save:

```js
function doPost(e) {
  const row = JSON.parse(e.postData.contents);
  SpreadsheetApp.openById("SHEET_ID").getSheets()[0].appendRow([row.time, row.instance, row.entry]);
  return ContentService.createTextOutput("ok");
}
```

Then Deploy → New deployment → Web app, with *Execute as* Me and *Who has access* Anyone, and
allow it access to their sheets. They send you the web app URL
(`https://script.google.com/macros/s/…/exec`), and you run:

```sh
thinny instance trace-sheet alice https://script.google.com/macros/s/…/exec
thinny instance trace-sheet alice off   # stop
```

- thinny connects a sheet only once it took a test row. A sheet that stops getting the trace (`off`
  or another URL) gets a last row saying so.
- The URL only adds rows, but anyone who has it can: keep it private. Keep yourself out of the
  sheet's editors: whoever can edit it can delete rows, and only its version history would show it.
- Rows the sheet cannot take wait on the server, and go again every 5 minutes, oldest first;
  `doctor` warns while they wait. A Google Workspace that allows no access from outside it
  refuses them all.
- A moved instance needs its sheet connected again on the new server.

It is a trace, not a lock: root on the server can stop it or change its files. It does not see
`incus copy` and `incus publish`, which files `incus file` touched, the containers' files on the
server's disk, `nsenter`, what happens in a shell after it opens, a command with the mark of a
running thinny (`env THINNY=<its process>`), or the few seconds while it restarts (e.g. with Incus).
Commands are noted in full, also in a Google Sheet: keep passwords out of them. `doctor` warns
when the trace is not running.

## Uninstall

```sh
thinny uninstall
```

It lists the instances and asks you to type the server's hostname. Then it deletes the Purelymail
mailboxes thinny created, with their mail (naming any it could not), the optional shared PBX, every instance's container with
all its data, and everything thinny set up: the nightly timer, the access trace, `tailscale serve`
of the instances' ports, thinny's Caddyfile (Caddy is disabled), the dashboard's settings, the Incus
profile and the instances' storage pools, the firewall table and its check, `/etc/thinny`,
`/etc/hermes`, `/var/lib/thinny`, the log, `/etc/sudoers.d/thinny-checks`, the clone in
`/usr/local/src/thinny` and thinny itself. **There is no undo.** If a step fails, fix the
cause and run it again: it continues.

The backups stay on the backup machine, with thinny's line in its `~/.ssh/authorized_keys` and the
monthly cleanup; the server's copy of their passphrase goes with `/etc/thinny`, so keep yours.
Storage pools that are not thinny's stay. The packages stay installed (the dashboard's with their
services masked, and their history): `apt purge` removes those nothing else uses. IP forwarding and
user namespaces stay on until the next reboot.

## Extras

Optional tools, off unless you set them up:

- [`extras/netcup-snapshot`](extras/netcup-snapshot/): a nightly snapshot of a netcup VPS
  before the update, run from another machine.
- [`extras/nightly-watch`](extras/nightly-watch/): a morning check of the nightly update, backup
  and snapshot over SSH, with a mail when one failed or did not run.

## License

MIT. See [LICENSE](LICENSE).

The separately downloaded [TinyASR runtime and `pl-cs-sk` model](https://github.com/dkaraush/tinyasr/tree/c2e03f26442ab2e4b9e14c3919a85eede2f86d84#license)
are Apache-2.0. [Silero VAD](https://github.com/snakers4/silero-vad/blob/446da2ad95fc90d67a3b12e12ea3f5410b9b3ec4/LICENSE)
is MIT (Silero Team). The installer keeps both licenses next to the files in the instance.
