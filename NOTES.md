# thinny: design notes

What we learned building thinny: how Hermes, Incus and the services around them behave, the options
we rejected and what is still open. The README is the user documentation; the code and `git log` say
what thinny does.

The repository is public: no personal or site data in it (IPs, hostnames, tailnet names, e-mails,
organisation names, tokens). `local/` is git-ignored and holds the hand-built prototype for reference;
it contains site data and must never be committed.

## 1. What we know

Hermes v0.23.1, Debian 13, Incus 6.0.4 unless noted. Sources are marked: **[proto]** seen on the
hand-built test server, **[tested]** tried on a test server (or where noted, a VM or this
workstation), **[src]** read in the Hermes source (also present in v0.23.1 unless noted),
**[static]** read in the source but not run, **[docs]** from the documentation.

### Hermes
Learned under the previous design (one Linux account per user on a shared install, sandboxes in
rootless Podman); it still holds unless a later subsection says otherwise.

- Managed scope (`/etc/hermes`): its `config.yaml` values win over each home's config **[src]**.
  Managed lists **replace** the home's list wholesale, so `plugins.enabled` must list every
  plugin that must be on **[src]**.
- Its `.env` is world-readable: never secrets. It loads last and wins over the home's `.env`
  **[src]**. It must pin `TERMINAL_ENV` too: otherwise a user's `.env` can beat the managed
  `terminal.backend` **[static, reproduced with throwaway homes]**.
- Ways around it for a user with a shell **[src/static]**: `HERMES_MANAGED_DIR` or
  `HERMES_BUNDLED_PLUGINS` in their own `.env` (read before the managed dir is resolved),
  `--safe-mode` (skips all plugins, model-guard included), `/yolo`, `/model` and
  `/reasoning` per session, a same-named plugin in `~/.hermes/plugins`, editing their own
  gateway unit. `doctor` looks for those that stay in files: the variables, the plugin and
  the unit.
- In the Podman prototype, `approvals.mode = "off"` made computer_use run "unrestricted"
  and look for `cua-driver` on the host instead of in the sandbox, breaking the Bot Screen
  **[proto, src]**. thinny now defaults to `"off"` because Hermes v1.0.8 can block `browser_exec`
  in unattended cron jobs. This skips approvals for all tools, including in interactive sessions.
  In v1.0.8 `computer_use` still starts its own `cua-driver` on the gateway with approvals off,
  taking precedence over the worker even with `bot_desktop.placement = "terminal"` **[src]**.
- There is no built-in model allowlist for the main agent **[src]**. model-guard's `pre_llm_call`
  hook blocks any turn whose model is not in `allowed-models.txt` (fail closed when empty)
  **[proto]**. The hook gets the model but not the provider or effort, and does not see a
  fallback model chosen mid-turn **[src]**.
- UI language: the catalog plugin `hermes-lang-cs` plus `display.language cs` per home
  **[proto]**. Some placeholder strings stay English (not in the pack).
- Webapp per home: `webapp.enabled`, `webapp.host 127.0.0.1`, `webapp.port`, `webapp.public_url`,
  basic auth via `HERMES_DASHBOARD_BASIC_AUTH_USERNAME/PASSWORD/SECRET` in the home's `.env`
  (`_PASSWORD_HASH` also exists) **[src]**. Changing `webapp.*` needs a gateway restart **[docs]**.
- **`public_url` is required** **[tested, docs]**: Hermes answers only requests for the bound
  address or `public_url` ("Invalid Host header" otherwise), and only `public_url` turns on
  username/password sign-in on a loopback bind. Without it the only way in is a one-use
  link from `hermes webapp` on the server, valid 60 s. A wrong password stays on the login
  page **[tested]**.
- A loopback `public_url` (`http://127.0.0.1:<port>/`) does **not** turn on password sign-in;
  the Webapp still asks for a one-use link. A one-use link through an SSH tunnel opened as
  root gets 403 (Hermes checks the connection belongs to the user's account). A
  `public_url` of `http://<name>.localhost:<port>/` through a root SSH tunnel works: login
  required, secure context, all features **[tested]**.
- **Plain HTTP on a non-loopback address loses** clipboard, microphone, `crypto.subtle`
  (Bot Screen), notifications **[tested, docs]**. HTTPS through Caddy with its local CA:
  login, real chat and clipboard work; after the certificate warning's "Advanced" ->
  "Proceed" too **[tested]**.
- A signed-in Webapp user can run any command as the account (its terminal) **[docs]**.
- Cookie names carry a hash of the home, so two Webapps on one hostname do not clash
  **[src]**.
- Webapp look (light mode, text size, simple interface, visible models) is server-side
  `~/.hermes/ui-preferences.json`; applied from a template through
  `hermes_cli.ui_preferences.write_preferences`, run as the user with the home's venv
  Python **[proto]**. The template must include `known-models`. Some settings (e.g. the Bots
  plugin toggle) are browser localStorage only.
- Hermes 1.0's redesigned Webapp is on unless `hermes.desktop.agentShell.v1` in that store is
  `"false"`, the classic look; its switch in Settings → Appearance writes the same key. Older
  Webapps leave the key alone **[src]**.
- Without a ChatGPT login, the Webapp's first screen invites the user to connect other
  providers **[tested]**: do the login before the hand-over.
- `hermes -p <profile> webapp` does not lock a Webapp to one profile; profiles of one gateway
  share it **[docs]**.
- ChatGPT login: `hermes auth add openai-codex --type oauth --no-browser` as the home's account;
  device code, ~15 min expiry **[proto]**. Tokens in `~/.hermes/auth.json`, mode 600 **[src]**.
  Never copy `auth.json`: refresh tokens are single-use.
- `hermes gateway restart` refuses without `--yes` when a reply, cron job or delegation is
  running and there is no terminal **[src]**. With `--yes` it still waits for a running
  reply but cuts off jobs and background tasks.
- The downgrade guard checks only the updating home **[static]**; databases cannot be
  downgraded, so the snapshot is the only way back.
- **Debian's `systemctl restart nftables` runs `nft flush ruleset`** and removes every table,
  Tailscale's included; restarting `tailscaled` restores them **[tested]**. Never restart
  `nftables.service`; load our table with `nft -f`. Elements added at runtime are gone
  after a reboot, so everything is regenerated from the registry.

### CLIProxyAPI (v8.1.39)

- The upstream Linux assets use `amd64` and `aarch64`, with `_no-plugin.tar.gz` variants and
  SHA256 `checksums.txt`. `-check-config` reports effective listener, key count, auth directory,
  TLS and management state without starting the server. `server.host`, `access.api-keys`,
  `oauth.auth-dir` and `management.secret-key` are the v8 paths. An empty management secret disables
  the API, but the panel also needs `disable-control-panel`. `MANAGEMENT_PASSWORD` overrides remote
  access, so don't use it. A fresh, keyed server returns an empty `data` list before login **[proto, src]**.
- Management and inference share a port. A reverse Incus device is a local client from the host's
  point of view. Pointing it at that listener would defeat the local-only management boundary.
  Instead the gate has its own user, no admin endpoint, no persisted Caddy config, no request logs,
  and a dedicated environment file. On Caddy 2.6.2 `persist_config` isn't a Caddyfile option;
  use JSON. Delete headers with `**`, not `*` (2.6.2 slices off both ends). Gate tests use real
  loopback HTTP and SSE when `caddy` is on PATH **[proto, src]**.
- In Hermes v1.1.1 `hermes_cli/providers.py` gives `providers.cli-proxy-api` the canonical slug
  `custom:cli-proxy-api`. `runtime_provider_custom.py` resolves `key_env` and reads `transport`
  (`chat_completions`). Ask the gate directly when listing models: a nonblocking picker cache can
  lag a new login. The provider has no access to the proxy host's credentials **[src]**.
- WebUI v0.52.797 reads `providers` from the user's `config.yaml`, not the managed scope. Its
  `api/config.py` gives legacy `custom_providers` priority. With a dummy loopback gate, the picker
  sent the `key_env` bearer to `GET /v1/models`, and saving the default also set `model.base_url`.
  Remove that route when leaving the proxy. Hermes v1.1.1 accepts the whole provider as JSON in
  `config set` once unpinned; `config unset providers.cli-proxy-api` removes the user's record
  even when the policy pins its fields **[proto, src]**.

### WebUI (hermes-webui, 2026-11-15)
- Python's standard library and plain JS, no build. `python3 server.py` with Debian's Python
  finds `~/.hermes/hermes-agent`, goes on in the Python of the instance's Hermes and imports the
  agent: chats run in WebUI's process, not the gateway's. Scheduled jobs and the phone still need
  the gateway, with `webapp.enabled false` **[tested]**. About 330 MB RSS idle **[tested]**.
- `HERMES_WEBUI_PASSWORD` (plain text) beats a hash in its `settings.json`; then its UI can neither
  change nor turn off the password **[src]**. Sessions live 30 days in memory and
  `webui/.sessions.json`, not tied to the password: delete the file while WebUI is stopped
  **[src, tested]**. Hermes does not strip the variable from the environment of the agent's tools
  **[src]**.
- Cookies `hermes_session` and a profile cookie, `Path=/`, named by
  `HERMES_WEBUI_COOKIE_NAME`/`_PROFILE_COOKIE_NAME`; `Secure` only with `HERMES_WEBUI_SECURE`
  **[src]**. Over Tailscale and `http://<name>.localhost` through SSH: sign-in, a cookie of its
  own name, Secure over HTTPS **[tested]**. Requests must come from the origin of their `Host`, which the proxy
  device, Caddy and `tailscale serve` keep **[src, tested over Tailscale]**.
- A real chat with the Claude subscription plugin, the terminal tool with Hermes's tools and
  `claude` on its `PATH` although the unit sets none **[tested]**.
- After a Hermes update, chats fail until WebUI restarts **[docs]**. Its own updater can move
  WebUI and Hermes's checkout; `check_for_updates: false` hides the offer **[src]**.
- Its model picker reads only the user's config and sends the chosen model with each chat:
  the managed model lock does not narrow it, model-guard still refuses the turn, but not WebUI's
  chat titles **[src]**.
- Theme and language: the server's `settings.json` wins in a browser without its own choice
  **[src, tested]**. Its server refuses the GitHub and Codex skins its picker offers: they stay in
  the browser, the server keeps `default` (v0.52.678, also its master) **[src, tested]**. thinny
  starts it with Graphite, only Chat and Todos in the sidebar and a plain message box
  (the look the admin chose on the test server), and with external sessions (Telegram, email) in
  its chat list but not Claude Code's. WebUI turns external sessions off itself when
  `settings.json` exists before its first start (v0.52.679) **[src]**. On a page load WebUI takes the hidden sidebar
  tabs from the browser only; the server's reach a browser once it opens Settings **[src, tested]**.
- Not addressed: 5 failed sign-ins a minute per client, and behind the proxy device every client
  is 127.0.0.1; a built-in terminal that cannot be turned off; public share links **[src]**.

### Incus containers (2026-11-12/13)
Debian 13, kernel 6.12, Incus 6.0.4 (`incus-base`), Hermes v0.23.0 -> v0.23.1. All
**[tested]**; "VM" marks what was tried in a local Debian 13 VM instead of the test server.

- Storage: a btrfs pool in a sparse loop file on the ext4 root; snapshots are instant;
  idmapped mounts, so nothing is chowned. A root disk `size` is a quota (`fallocate` of
  28 GB on 5 GB used: "Disk quota exceeded"); `limits.processes=2000` shows as `pids.max`.
  Plain `images:debian/13` + one `apt-get install --no-install-recommends` of the full
  package list: 92 s, so no template.
- Inside, no trace of others: hostname = own name, own users, processes and cgroup, `dmesg`
  blocked, lxcfs shows the container's own CPU and memory limits.
- Network: with a managed bridge (VM) containers pinged each other and resolved each other's
  names through its dnsmasq; `port_isolation` stopped the ping, but reverse DNS still leaked
  names with `dns.mode=none`. A routed NIC (`host_name` at most 15 characters) has no DHCP
  and no shared DNS. Inside, systemd-networkd needs a static file (`Address=<ip>/32`,
  `Gateway=169.254.0.1`, `GatewayOnLink=yes`, public DNS; the host's may be MagicDNS) or it
  drops the address.
- Firewall (thinny's table, eth0 hardcoded then): from inside, the internet works; another
  container, host SSH on every address, Caddy, the monitoring agent, the host's tailnet
  address, MagicDNS and private ranges are blocked. A drop in any base chain is final: the
  admin's forward chain (`policy drop`) needed `iifname "thinny-*" accept` and
  `oifname "thinny-*" ct state established,related accept`.
- Anti-spoofing: Incus adds `iif "thinny-..." fib saddr . iif oif missing drop` per routed NIC
  (table `inet incus`) and `rp_filter=2`; a spoofed source address got no reply.
- An incus.service drop-in `ExecStartPre=/usr/sbin/nft -f <file>`: `systemctl restart incus`
  keeps containers and gateways running (same PID); with the file missing incus.service
  fails (fail closed). After a reboot the tables, `ip_forward`, containers, gateways, a
  container's own Tailscale and the Webapp over `tailscale serve` came back.
- Webapp: a proxy device on the host loopback (listener owned by incusd); Hermes sees
  127.0.0.1, and a Host header mismatch is harmless (302 to /login). A real browser over
  `tailscale serve` got `__Host-` Secure cookies, the Czech UI and the seeded look.
- `incus exec --user` sets no supplementary groups, so commands run through `runuser`.
  Gateway ExecStart: `"/home/<name>/.hermes/hermes-agent/.hermes/bin/hermes" "gateway" "run"`.
- A timed-out command (2026-11-17, Incus 6.0.5 on this workstation): killing `incus exec`, as thinny's
  timeout does, leaves the command running in the container under its init (`runuser` goes, its child
  stays). Its output pipe is closed, so it dies at its next write (a shell from SIGPIPE).
- Nightly pool (Debian 13 VM, Incus 6.0.4, 2026-12-16): a synthetic installer made a file after its
  `incus exec` timed out, also after thinny was killed. The pool therefore records its work before
  dispatch and requires both an exit status from inside the container and a successful Incus client
  before allowing a same-boot retry. This confirms the direct command ended, not any detached children.
  Four real containers with synthetic installers, user services and HTTP checks: two 600 MiB allocations
  overlapped under temporary boosts, the fourth instance finished during the second's delayed restart,
  and the run fell back to serial with insufficient room for both limits. Not a Hermes benchmark.
- Combined nightly run (2026-12-17, `f821eec`): Debian 13 KVM guest, 10 vCPUs, 20.5 GiB RAM,
  Incus 6.0.4, four Debian 13 instances (4 CPUs each, three Webapps and one WebUI v0.52.797).
  Started `thinny-update.service` once each from separate overlays of the same powered-off server
  and empty encrypted borg 1.4.0 repository (second guest disk, append-only over localhost SSH).
  Both were first backups with incremental mode on: three `files-v1`, one native (a FIFO).
  With SSH stopped, the failed backup prevented the update. The thinny clone was already current
  against a local bundle. Started at Hermes v1.0.1 and set `min_release_age_hours` in the lab so
  v1.0.2 (`750c82d8`) was due. Official installer, Webapp build and built-ins, Claude Code 2.1.347
  preinstalled from the vendor's SHA-512-checked npm package.
  - Parallel first: 24:27 total, 10:42 from scheduled update through maintenance. Serial default:
    26:10 total, 12:31 updating. One pair, not a forecast: the first installer alone took 3:20 vs
    1:41. After the checked canary the next two installers overlapped for 75 s. The fourth instance
    started 6 s before the WebUI instance finished. Gateway and WebUI unit invocation IDs changed,
    HTTP 302 then 200, both plugins enabled. Synthetic data, no provider login or live replies.
  - In both runs every instance hit its temporary 6 GiB limit (`memory.peak`, `memory.events:max`),
    with no OOM kills. All returned to 4 GiB limits. Sampling every 0.5 s, the two boosted containers
    together reached 9,933 MiB (`memory.current`, including cache); guest `MemAvailable` bottomed at
    13,167 MiB. These are capped measurements, not estimates of unconstrained demand.
  - Restored the parallel run's pre-update backup on a fresh server. Losing SSH after the restore
    checkpoint blocked scheduled backup, update and instance restart until resume. All four came
    back at v1.0.1 with their files and SQLite checks intact. On the next rollout, killed the
    updater with both workers' checkouts already at v1.0.2. The interlock blocked same-boot retries.
    After reboot, single restore was still refused. The scheduled backup recorded the pinned tag
    and commit in both formats; serial repair reinstalled both workers, then updated the fourth.
- Adaptive nightly updates (2026-12-19): separate overlays of one powered-off Debian 13 KVM guest
  (12 CPUs in the updater's affinity, 21 GiB, Incus 6.0.4). Four Debian 13 Webapp instances, 4 CPUs
  each, synthetic data, no provider logins. Normal limit 4 GiB, temporarily **5 GiB during installation**:
  three updates needed 17 GiB available (about 18 GiB sampled at admission), vs 20 GiB with the default
  6 GiB boost. Ran `update.run` through maintenance, not backup or self-update, with
  `min_release_age_hours = 175` for v1.0.1 → v1.0.2. Adaptive first (`ba65f9b`): after the checked canary
  all three official installers overlapped for 104 s; the logs show no overlap of their Webapp build
  steps at one-second resolution. Previous pair limit (`78c6380`): 99 s of
  installer overlap, then the last installer. Canary success to last healthy instance: 3:12 vs 6:44;
  total 6:28 vs 14:45. One pair, not a speed estimate: the canary installer alone took 1:34 vs 6:07.
  - Sampled every 0.5 s: boosted containers together reached 15 vs 10 GiB (`memory.current` including
    cache), guest `MemAvailable` fell to 7,667 vs 10,955 MiB, peak one-minute load 6.52 vs 3.85,
    average CPU steal below 0.1% in both. All hit the cap, no OOM kills, all back at 4 GiB, new
    gateway invocation IDs, HTTP 200 and both built-ins enabled.
  - With synthetic installs, 7 and 8 CPUs allowed one and two at once; 12 CPUs with 7 and 11 GiB
    update limits allowed two and one. Two failures among three left just those two for serial repair.
- Policy: a read-only `/etc/hermes` disk (`shift=true`) was honoured ("9 managed settings
  were not saved"); model-guard mounted read-only into `hermes-agent/plugins/` plus a
  `.git/info/exclude` line was enabled. Managed `plugins.enabled` replaces the instance's
  list, so a plugin users install (e.g. hermes-3310, the phone plugin) loads only if listed.
- A disk added to a running container is not locked (2026-11-14): root inside remounted a
  read-only `shift=true` disk read-write and wrote into its host folder as the host's root.
  model-guard (one folder for all instances) was added that way at every `instance add`, and
  the policy disk when apply moved it to the instance's own folder. Without shift the remount
  was refused, and the container's root is only "others" on the folder. `incus config device
  set <name> <disk> shift=false` mounts it so in a running container, but only detaches the old
  mount: what its root bind-mounted or opened there while it was writable stays until the
  container restarts. A container started with the disk has it locked either way. Hermes checks
  no owner of plugin or managed-scope files.
- Official installer as the instance's account, `--channel stable --commit <sha>`: fresh v0.23.0
  in 191 s; rerun with the v0.23.1 sha: exit 0 in 93 s, exactly v0.23.1, git status clean,
  read-only model-guard intact. It does not build the Webapp: `hermes webapp --build-only`
  122 s fresh, 107 s after an update. `hermes update` cannot pin a tag (VM: 171 s, ~200 MB
  download, +0.8 GB disk, rebuilds the Webapp itself).
- `hermes pm gc`: 1 s, keeps the previous generation (2 environments, ~420 MB each).
  `hermes plugins install hermes-lang-cs --yes-deps --no-enable` as the instance's account
  installs the sha its catalog pins into `~/.hermes/plugins/`.
- The native installer installs neither Chromium's shared libraries nor the Bot Screen
  packages. With the official image's Dockerfile lists (v0.23.1) the browser tool, the Bot
  Screen and a real chat with terminal and browser tools worked.
- Docker inside worked (hermes-3310's `install-asterisk.sh` ran unchanged); Tailscale inside
  signed in to another tailnet and worked over a DERP relay.
- `instance add` ≈ 92 + 191 + 122 s + config ≈ 7 min; update ≈ 93 + 107 s + restart per instance.
  Idle container with Hermes ~370 MB private RAM; an empty one with Docker and Tailscale
  ~80 MB. ~2.8 GB own disk per instance for Hermes (copied from a template, so without the
  system packages).
- Compression (2026-11-15, netcup): a fresh instance's 5.9 GB of files took 5.9 GB on disk,
  3.5 GB with `compress=zstd:1` (btrfs's guess left most of Chromium and Claude Code
  uncompressed) and 2.8 GB with `compress-force=zstd:1`; the quota counts the compressed size.
  `incus storage set default btrfs.mount_options=...` remounted the pool at once with containers
  running, and the option was back after a reboot.
- One pool per instance (2026-11-19, the workstation's Incus 6.0.5 and the test server's 6.0.4 on
  Debian 13's kernel 6.12): in the shared pool, `df` and statfs in a container showed the whole pool
  (481G), not its quota. btrfs reports no qgroup in statfs, Incus intercepts no statfs (only bpf,
  mknod, mount, sched_setscheduler, setxattr and sysinfo) and LXCFS covers /proc, /sys and cgroups
  only. In a btrfs pool of its own (`size=3GiB`, thinny's mount options) both showed 3.0G. Filling it
  gave "No space left on device", the container went on, and deleting freed it.
  `incus storage set <pool> size=4GiB` grew it at once with the container running, its `df` too;
  shrinking: "Pool cannot be shrunk". Docker inside ran `hello-world` (workstation).
  `incus move <name> --storage <pool>` of a stopped fresh container took 3-7 s and kept its files.
  It took the profile's root `size` along into the container's own root disk, a qgroup quota then,
  as did `incus import --storage` of an archive whose root disk was the profile's; `incus init
  --storage` gives a root disk without one. A pool unpacks the image again (about 190 MB), and
  Incus deletes that with the pool. `/1.0/storage-pools/<pool>/resources` has the used and total
  bytes `df` shows in the container, also while it is stopped.
- What a container still saw of the server and the others (2026-11-19, the test server, LXCFS on): its
  own CPUs and memory in `/proc` (LXCFS), but the server's memory in `/sys/devices/system/node` and
  `/sys/devices/system/memory`, its 16 CPU folders in `/sys/devices/system/cpu`, its pressure in
  `/proc/pressure`, memory and CPU counters in `/proc/vmstat`, `zoneinfo`, `buddyinfo`, `schedstat`,
  `interrupts` and `softirqs`, every disk's size in `/proc/partitions` and its reads and writes in
  `/sys/block/*/stat`, and the root filesystem's writes in `/sys/fs/ext4`. With a pool each, also the
  others': their pool files (`thinny-<name>.img`) in `/sys/block`, and the pools' names (their btrfs
  labels) and use in `/sys/fs/btrfs`. `df` on `/etc/hermes` and `/var/log/thinny` showed the
  server's disk. Not what is on the others' disks: there are no `/dev/loop*` nodes. `deny <path> r,`
  lines in the profile's `raw.apparmor` hide those files, but the CPU folders and the server's disk
  size: `incus profile edit` applied them to running containers, root in a container cannot lift
  them, they log nothing, and Docker inside still ran `hello-world` (workstation).
- What a container still saw with those rules (2026-11-23, the server, thinny cc229dd, LXCFS without `-l`):
  `/proc/diskstats` as the server has it (LXCFS passes it through on cgroup v2), with every pool's loop device
  and the server's disk and their reads and writes, the server's disk's journal in `/proc/fs/jbd2` and
  `/proc/fs/ext4`, and a folder per pool in `/sys/fs/btrfs` (their contents denied). Also the server's memory
  size: in sysinfo() (Python's `os.sysconf`), LXCFS's `CommitLimit` in `/proc/meminfo`,
  `/proc/sys/kernel/threads-max`, `/proc/sys/vm/min_free_kbytes`, `/sys/firmware/memmap` and which
  `/sys/devices/system/memory/memory*` exist (denying `r` leaves `stat`), and its load and threads in
  `/proc/loadavg`; `free` and `nproc` show the container's own memory and CPUs, `top` both and the server's
  load. `deny` lines keep the disks out of the usual files; nothing safe hides the memory size or the load. Incus's `security.syscalls.intercept.sysinfo` covers sysinfo() only,
  applies at a container's next start, and by Incus's and liblxc's source falls back to the server's values on
  some errors and fails with ENOSYS while incusd is down; LXCFS's `-l` needs LXCFS restarted under running
  containers; denying `/proc/meminfo` or `/proc/loadavg` breaks `free`, `top` and `uptime`.
  The new rules on one running instance (`incus config set <name> raw.apparmor`, at once): its root and its
  user lost `/proc/diskstats`, what is in `/proc/fs` and the pools' folders; `free`, `top`, `uptime`, `df`,
  `os.getloadavg()`, the gateway, Docker (`hello-world`, `docker stats`, the phone's Asterisk) and headless
  Chromium went on, and no Hermes or WebUI code reads those files.
  None of these rules is a wall: the rules match paths, and nesting allows mounts. Root in the container read
  `/proc/partitions` in a proc mounted elsewhere or bound to another file, and the pools in a sysfs mounted
  elsewhere; its user without sudo too, in a proc mounted in a user namespace of its own (`unshare -Urmpf`).
  In a sysfs and a proc mounted elsewhere, the other instances' names were only in their pools' btrfs labels
  and loop files (`grep -r` for them; AppArmor's list of profiles is empty in a container). So a pool's name
  is since a hash of its instance's name with a key of the server's (`thinny-<12 hex digits>`, the key in
  `/var/lib/thinny/pool-key`).
- With the admin's forward-chain lines removed, `instance add` hung in apt for over 15 minutes
  (apt neither fails nor gives up without a network): now a DNS probe fails it in 40 s.
- A running gateway got the `docker` group only after `incus restart` of its container.
- The OS inside the containers is updated by their own `unattended-upgrades` with Debian's
  defaults, not by thinny.
- Reboots (2026-11-18): the containers share the host's kernel and their users are root in a user
  namespace with nesting on, so a kernel privilege escalation is the likely way out. A fixed kernel
  protects nothing until the server reboots into it: `doctor` warns when `Unattended-Upgrade::Automatic-Reboot`
  is off and whenever `/run/reboot-required` exists, also when the automatic reboot comes that night.
- The nightly run and the automatic reboot (2026-11-21): since backups, the run takes minutes per instance
  longer, so `doctor` warns when the reboot time fell within the last run. Not by the status files: `thinny
  backup` and `thinny update --all` by hand write them too. systemd has the run's start and end as
  `thinny-update.service`'s `InactiveExitTimestamp` (before `ExecStartPre`, the backup) and
  `InactiveEnterTimestamp`, which a failed run sets too **[tested, systemd 259 on this workstation]**. It keeps
  them in memory, so they are gone after a reboot, and while a run goes on the end is the run's before
  **[static]**.
- Reboot before the nightly run (2026-12-15): a run from 03:30 to 05:35 outgrew the 05:30 reboot window.
  A fixed earlier time leaves the run room to grow. `now` at the end of a late upgrade could still cut it
  short. Leave time to boot: `thinny-update.timer` has `Persistent=false` so missed runs don't start during
  the day. On Debian 13, systemd 257's `parse_shutdown_time_spec` keeps the current DST flag for `mktime`
  and adds 24 h for a time already past **[static]**. In Central Europe, 03:00 scheduled before the spring
  change can become 04:00; 01:45 comes before the change.
- `systemctl show --timestamp=unix` (systemd 251 and later) gives seconds since 1970 for the `...Timestamp`
  properties and `TimersCalendar`'s `next_elapse`, but `NextElapseUSecRealtime` only from 259 on: Debian 13's 257
  and Ubuntu 24.04's 255 give it as a date (`Sun 2026-11-22 06:33:15 UTC`) **[tested, VMs]**. A timer never started
  has `next_elapse=(null)`; a stopped one keeps its time in 257 and has `(null)` in 259, so thinny reads
  `ActiveState` too **[tested]**. One that is not there has no `TimersCalendar`, and each `OnCalendar` is a
  `TimersCalendar` line of its own, the last first **[tested]**.
- Who creates `/run/reboot-required` after a kernel upgrade, read in the packages **[static]**: on Debian 13
  only the hook of `unattended-upgrades` 2.12, `/etc/kernel/postinst.d/unattended-upgrades`, which the
  kernel's postinst runs through `linux-run-hooks` (linux-base 4.12.1, without the `touch-reboot-required`
  hook of later versions). On Ubuntu (26.04 on this workstation) that hook, linux-base's and
  update-notifier's. unattended-upgrades reboots at the end of its own run, only when the file exists, and
  `apt.systemd.daily` runs it only with `APT::Periodic::Unattended-Upgrade` on.
- On netcup (Debian 13), read there on 2026-11-18 **[tested]**: the hook is there and touches
  `/var/run/reboot-required`. `dpkg.log`: `2026-11-14 06:55:07 install linux-image-6.12.117+deb13-amd64`;
  `unattended-upgrades.log`: `2026-11-14 06:55:30 WARNING Found /var/run/reboot-required, rebooting`, then
  `Reboot scheduled for Sun 2026-11-15 04:00:00 CET`. `journalctl --list-boots`: the server was rebooted on
  Sat 2026-11-14 at 20:10, before that, and not at 04:00 on the 15th. So the file and the scheduling were
  seen, the automatic reboot itself was not. Its settings: `Automatic-Reboot "true"`,
  `Automatic-Reboot-WithUsers "true"`, `Automatic-Reboot-Time "04:00"`; no `/run/reboot-required`, running
  6.12.117+deb13-amd64, up 3 days. Neither warning would show there.
- A strict umask (2026-11-17, thinny 2a1f9a3). In a Debian 13 VM, the README's one-line
  installer as an account with sudo, without a terminal and under umask 077, then `install.sh`
  again: both exit 0, the clone 700 with 600 files, `/usr/local/lib/thinny` 755 with 644 files;
  as that account without sudo, `thinny status` and `thinny complete` worked. On this
  workstation (Incus 6.0.5), `instance add` under umask 077: the policy folder 755 with 644
  files; inside, the instance's account read `/etc/hermes/config.yaml` (its owner shows as
  `nobody`) and model-guard's files. It took 441 s.

### Ubuntu (2026-11-13)
In local Multipass VMs **[tested]**: 26.04.1 (kernel 7.0, Incus
6.0.5, Caddy 2.6.2) and 24.04.5 (kernel 6.8, Incus 6.0.0, Caddy 2.6.2). `install.sh` twice,
alice (local) and bob (lan): `doctor` all OK, Webapps answer, isolation as on Debian, Docker
inside, a reboot.

- 24.04 has no `incus-base`; its `incus` has no virtual machines either.
- Ubuntu's `kernel.apparmor_restrict_unprivileged_userns = 1` keeps the instance's account
  (not root in the container) from creating user namespaces, so Hermes's Chromium dies ("No usable
  sandbox"). Incus stacks the host's `unconfined` onto every container label, so the
  restriction applies there. A profile with `userns,` inside the container did not attach to
  Chromium; an `incusd` host profile with `userns,` broke container start (LXC wrote
  "incusd (unconfined)" as the label). Setting it to 0 works, and costs nothing that matters:
  users are root in their containers and can create user namespaces anyway, as on Debian.
  `sysctl -p` fails on Debian's missing key despite `-`; `systemd-sysctl` honors it.
- ufw's default `DEFAULT_FORWARD_POLICY="DROP"` cuts the containers off;
  `ufw route allow in on thinny-+` lets them through, and our table still filters first.

### Access trace (2026-11-14)
Debian 13, Incus 6.0.4, from Incus's stable-6.0 source and **[tested]** on the test server.

- Lifecycle events (`incus monitor --type lifecycle --format json`: a JSON line, then an empty
  line): `instance-exec` with only the argv as context, `instance-console`. `incus shell` is
  `incus exec -- su -l`. Over the unix socket the requestor is always root, so only the command
  tells thinny's own apart. `incus file` goes through SFTP and sends no event.
- (2026-11-15) Only incusd's log of API requests shows `incus file` (pull, push, edit, mount):
  `Handling API request` with `GET /1.0/instances/<name>/sftp` **[tested]**, not which files.
  `incus monitor --type logging --format json` gets every level, debug too; `--loglevel` works
  only with the pretty format. Snapshots (`instance-snapshot-created`) and exports
  (`instance-backup-created`) name the instance only in their source, `/1.0/instances/<name>/...`;
  the file API's `instance-file-retrieved`, `-pushed` and `-deleted` (other clients than `incus`)
  give the path. Neither `incus copy` nor `incus publish` names the instance it reads **[src]**.
- `systemctl restart incus` ends the monitor (websocket close 1006). Restarted 2 s later, it
  missed the execs of the first ~1.5 s after the restart.
- A disk with `required=false` whose source is missing: the container still starts, and
  `incus import` still takes it. A required one fails both.
- rsyslog is not installed on Debian 13. Installed, it gets the entries from the journal, files
  them in `/var/log/auth.log`, and `$programname == "thinny-trace"` forwarded them
  (`<86>`: authpriv.info).
- A bound Apps Script deployed as a web app has no active spreadsheet (Google's docs), so the
  README's script opens its sheet by ID.
- (2026-11-17) The installed service, on this workstation and in a Debian 13 VM **[tested]**: a
  run of thinny was noted once per instance (`thinny instance export <name> ran its commands in
  <name>`; in a move, the new server's `thinny instance receive ...`), a direct `incus exec` in
  full, `incus file push` as `incus file (pull, push, edit or mount) <name>`, and the move's
  export, in the instance's trace on the old server, as `incus export <name>`
  (`instance-backup-created`).

### Plugins and Claude Code (2026-11-13)
- `hermes plugins install` without a terminal reads `requires_env` prompts from stdin; with
  stdin at end of file (our `as_user`) it skips them and goes on. Flags: `--force`, `--ref
  <40-hex sha>` (the only way to pin a Git install), `--yes-deps`, `--enable`/`--no-enable`.
  `--no-enable` also skips the plugin's Python packages; `--enable` on an already active plugin
  leaves the selection alone, on one the users turned off turns it on again **[src]**.
- The package manager installs packages for the plugins in the instance's own `plugins.enabled`;
  managed lists replace the instance's but are not what it reads, and a bulk config save (e.g.
  `gateway install`, the Webapp's settings) drops managed keys from the instance's config. The
  next `hermes` command then finds the environment out of date and rebuilds it without those
  plugins' packages. Extras (`hermes pm install --extra <name>`) are kept through every
  rebuild, so the phone plugin's packages come from Hermes's own `piper` extra **[src]**.
- Debian 13's `docker.io` only recommends `docker-cli` **[src]**.
- A `kind: model-provider` plugin (the Claude subscription) loads without `plugins.enabled`;
  only `plugins.disabled` stops it. A `kind: platform` plugin from outside the bundle
  (hermes-3310) must be in `plugins.enabled`, and its adapter starts only once its env vars
  (`PHONE_PIN`, `PHONE_ALLOWED_CALLERS`) are set **[src]**.
- hermes-3310 is not in the plugin catalog; the Claude subscription plugin is, pinned by sha.
  `hermes plugins install <name>` takes the live catalog's sha (from Nous's docs site, built
  from `main`), not the one in the release's `plugin-catalog/`. On 2026-11-19 (v0.23.2) that
  was a Claude plugin committed the same day, 80 commits past the release's, which refused
  every Webapp chat. thinny passes the release's sha with `--ref` **[src]**.
  Hermes's own plugin auto-update (`plugins.auto_apply`) is opt-in and skips `--ref` installs
  **[src]**.
- Managed `model.*` keys: `hermes config set` and `unset` refuse them (exit 1); `/model` and the
  Webapp picker still switch per session **[src]**. `hermes config get agent.reasoning_effort`
  calls the key unrecognized, but Hermes reads it **[src]**. Without
  `hermes.desktop.visible-models` (a diff against `known-models`) the picker shows the
  provider's featured models **[src]**.
- Hermes writes a section that the managed-key stripping left empty, below the template's
  comments, as a bare `{}` line: invalid YAML, after which its package manager cannot read the
  instance's plugin selection. It happened when the lock went on for an instance that had
  `model.provider` and `model.default` of its own (setting the provider drops `base_url`,
  the section's last other key). `apply` unsets those keys before it writes a locked managed
  scope; `unset` leaves a valid file **[tested]**.
- Claude Code: the native installer puts `claude` in `~/.local/bin`, needs no Node and refuses
  to run under `sudo`. `claude auth login` works without a terminal: it prints a link and reads
  the code from stdin. The Claude subscription plugin starts `claude` with
  `DISABLE_AUTOUPDATER=1`, so it never updates itself there **[src, tested locally]**.

### Phone line (2026-11-15)
hermes-3310 on the test server **[tested]**.

- On an instance set up by hand as `instance add` does it now, Asterisk (in Docker in the
  container) registered through the container's NAT, and a call in worked: PIN, Czech speech,
  Piper's replies. Piper's own speed (`length_scale` 1.0) was too slow.
- netcup's firewall policies are stateless: the test server's dropped the replies to SIP until it
  accepted UDP from Odorik (`81.31.45.0/24`, any port).
- Keypad approvals (hermes-3310 38c638e) **[src]**: the plugin waits `approval_timeout` (120 s)
  for a key once the approval was said, but Hermes's `approvals.timeout` (300 s, left as it is)
  counts from the request and still wins. One approval needs about 140 s; a later one in a queue
  may expire before its turn, and a group with `approvals.timeout` under about 140 s shortens the
  caller's time. The plugin needs Hermes v0.23.1 or later (v0.23.0 lacks
  `restrict_gateway_approval_card_to_deny`, so the plugin would not load).

### Telegram (2026-11-15)
Hermes v0.23.1 **[src]**; managed bots tried with a real manager bot and phone **[tested]**.

- Hermes reads `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USERS` (numeric user ids only) and
  `TELEGRAM_HOME_CHANNEL` from `.env` when the gateway starts. Without an allowlist an unknown
  sender gets a pairing code and "open a terminal and run `hermes pairing approve ...`"; any
  allowlist turns pairing off. Without a home channel the first message gets a "No home channel
  is set" notice **[src]**.
- One token, one reader: a second gateway polling it gets 409 Conflict. Webhooks have one URL,
  and Hermes routes one bot to several profiles only inside one gateway process **[src]**.
- Managed bots: with *Bot Management Mode* on (BotFather's app), the link
  `https://t.me/newbot/<manager>/<suggested username>?name=<name>` opens a pre-filled "Create
  bot" window. On *Create*, the manager gets a `managed_bot` update (the creator and the new bot)
  and a `managed_bot_created` message, and `getManagedBotToken` gives the bot's token. The new
  bot could write to its creator before they opened it. A message the creator sent it before
  the token was fetched never arrived; one sent later did **[tested]**.
- `getMe` kept answering `can_manage_bots: false` with the mode on, also after the bot was
  created, so thinny does not check it **[tested]**.

### Dashboard (2026-11-16)
Incus 6.0.0, 6.0.4 and 6.0.5, Prometheus 2.45 and 2.53, node exporter 1.7 to 1.10, Grafana 13.3.1
**[src]**; on this repository's workstation (Ubuntu 26.04, Incus 6.0.5) as an unprivileged account
**[tested]**.

- Incus's `/1.0/metrics`, on `core.metrics_address` (8444 by default), takes a certificate added
  with `--type=metrics`, which reads nothing else (6.0.0 and later). Its `server.crt` names
  127.0.0.1 and is readable by any account. Answers are cached 8 s; only running instances, all
  projects, labels `project`, `name` and `type`. Per container: `incus_cpu_seconds_total` (user
  and system) and `incus_cpu_effective_total` (its `limits.cpu`); memory without file cache is
  `MemTotal - MemFree - Active_file - Inactive_file`, as `instance list` counts it;
  `incus_memory_OOM_kills_total`; `incus_procs_total` counts threads too (its `pids.current`, which
  `limits.processes` limits); network per device inside the container; disk I/O per device, the same
  bytes on each device under the pool, so the largest; on btrfs no disk use (6.0.2 and later skip
  it, 6.0.0 reports the whole pool). About 70 series per instance and 26 for the host **[tested]**.
- Debian's and Ubuntu's `prometheus` and `prometheus-node-exporter` (main on Debian, universe on
  Ubuntu; Go packages get limited security support) start at install on every address
  (0.0.0.0:9090, :9100); masked first, they do not. Their `/etc/default` files and
  `prometheus.yml` are conffiles: edited, upgrades would ask, so drop-ins replace `ExecStart`.
  A bad config stops Prometheus for good (`Restart=on-abnormal`): `promtool check config` first.
  The node exporter reads `*.prom` in `/var/lib/prometheus/node-exporter` (a Debian default) and
  sees the pool's loop mount; with only its cpu, meminfo, filesystem and textfile collectors it
  has about 420 series. Its recommended collectors package adds five root timers.
- Grafana's apt repository (`stable` also brings new major versions; its key expires 2027-08-22)
  is not in unattended upgrades' default origins; `site=apt.grafana.com` allows it. 13.3 downloads
  381 MiB and takes about 1.9 GiB with the copy of its plugins in `/var/lib/grafana`. It starts no
  service at install; an upgrade restarts it. Every start downloads plugins from grafana.com unless
  `preinstall_disabled`; analytics, update checks, the news feed, gravatar, public key retrieval
  and external snapshots reach out too. Its 14 built-in backend data sources run as processes:
  825 MiB RSS, 405 MiB with the 13 besides Prometheus disabled **[tested]**. `admin_password` counts
  only when it creates its database. CSRF and its live websocket compare `Origin` with `Host`, which
  Caddy, `tailscale serve` and an SSH tunnel keep. Its sign-in cookie is the host's, for every port.
- Subscription usage (Hermes v0.23.1 and its Claude plugin **[src]**): `hermes usage --json` without `--provider`
  asks the configured provider, the managed scope's included (`load_config` merges it). For Codex it normally
  makes one GET of `chatgpt.com/backend-api/wham/usage`, no model call; it refreshes the credential under
  `auth.lock` in the Hermes home the gateway shares, and retries once after a 401. The Claude plugin starts
  `claude -p` with `get_usage` (8 s; 10 s for the hook) and caches nothing. Codex fails with exit 1 and one line
  for every cause; the plugin with exit 0 and `unavailable_reason`. Nothing keeps the shares on disk. Node
  exporter 1.7 and 1.10 label `node_textfile_mtime_seconds` with the file's full path. From public reports,
  not tried: Codex's own TUI reads its limits every minute; Anthropic's limits readout answers few requests per
  sign-in, and a 429 can last hours, also for the user's own Claude Code.
- Usage checks during an update (Hermes v0.23.1 **[src]**): every `hermes` run first checks that its
  dependencies match the checkout (`uv.lock`, `pyproject.toml`, the Python pin; v0.23.0 to v0.23.2 each changed
  one). Started between the installer's move of the checkout and its `pm install`, `hermes usage` would find them
  stale and finish the update itself under Hermes's update lock, building for minutes, past thinny's timeout
  (see Incus containers); the installer's build step then fails at once on that lock, and the update with it. So
  the check skips the instance `update-unfinished` names: the update names it before touching it (apt and
  `git fetch` take seconds before the checkout moves), keeps it until the next instance or the end, and after a
  failure until a run finishes it. Not thinny's lock: it waits for nobody, so a check holding it at the wrong
  moment would fail the update or a command. A `hermes` started meanwhile by hand, by `thinny doctor` or
  `thinny instance usage` can still do it. The credential refresh is safe alongside: nothing in the update
  writes `auth.json`, and Hermes writes it atomically under `auth.lock`, as the gateway does.
- Grafana answers about 10 s after it starts (database migrations, provisioning): restarting all
  three at every apply left `doctor` failing and the printed address unanswered, so apply restarts
  only what changed and waits until Prometheus and Grafana answer. Memory with one instance:
  Grafana 233 MiB, Prometheus 28 MiB, the node exporter 6 MiB **[tested]**.
- Turns and tokens (Hermes v0.23.2 **[src]**): `state.db` keeps tokens per chat only (`sessions`: input without
  the cache, output, cache reads and writes; `messages.token_count` stays empty), also for the Claude plugin, which
  hands Claude Code's counts on. A subscription chat's cost is `included`, 0, so no cost to weigh models by.
  Compaction keeps the chat (`compression.in_place`, on by default): one Telegram chat can last weeks, so a chat
  counted whole in every window it was active in would count its old tokens again; thinny shares them out by its
  replies (`assistant` messages, about one per model call) instead. Every message has a time, so turns are exact:
  `user` messages without compaction summaries (`_compressed_summary`), outside subagents' chats (whose task is
  the parent agent's: source `subagent`, or the gateway's with `_delegate_from` in `model_config`). Compaction
  and branches insert the messages they keep again, with their `message_uid` and time: a turn counts once per
  uid in the instance, a reply once per uid in its chat. A branch starts without tokens, so the replies it copied
  thin out its own: a branch of an old chat counts low. Every row has a uid since v0.23.1 (an insert trigger;
  older rows get one in slices as Hermes opens the file). A cron job's prompt counts. Rewound or undone turns
  count too: they used the limits. A workstation's 850 MB `state.db` took 0.3 s, and its cache reads were 92 %
  of all tokens; a made-up 910 MB one with 310,000 messages 0.15 s **[tested]**.

### Email (2026-11-16)
Hermes v0.23.1 **[src]**; Purelymail from its API spec (`news.purelymail.com/api/`), docs and public
issues **[docs]**, not tried.

- Hermes's email gateway is a bundled platform plugin: `EMAIL_ADDRESS`, `EMAIL_PASSWORD`,
  `EMAIL_IMAP_HOST` and `EMAIL_SMTP_HOST` in `.env` turn it on, also with a managed `plugins.enabled`
  (bundled platforms load unless disabled). Ports 993 (TLS) and 587 (STARTTLS) by default **[src]**.
- It trusts a sender only through the topmost `Authentication-Results` header with the authserv-id
  `EMAIL_AUTHSERV_ID`: DMARC pass, or SPF or DKIM pass aligned with From. Without the id it drops all
  mail **[src]**. Purelymail's id is `purelymail.com`; mail between two Purelymail mailboxes carries only
  `auth=pass`, which Hermes would drop **[docs: raw headers in public issues]**.
- `EMAIL_ALLOWED_USERS` takes whole addresses (or `*`); other senders are ignored without an answer and
  marked read. `EMAIL_HOME_ADDRESS` gets scheduled jobs' mail. One conversation per sender **[src]**.
- It polls INBOX for unread mail and, at every start, takes what is already there as old (in memory):
  mail that arrives while the gateway is down is never answered **[src]**.
- Purelymail's API: `POST https://purelymail.com/api/v0/<method>` with a `Purelymail-Api-Token` header;
  errors come with HTTP 200 as `{"type": "error", ...}`. `createUser` (password reset and a welcome mail
  unless turned off), `modifyUser` (`newPassword`), `deleteUser`, `listUser`, `listDomains`
  (`dnsSummary`, `symbolicSubaddressing`); `addDomain` only once the DNS records are there **[docs]**.
  Symbolic subaddressing is on for new domains: dots ignored, addresses cut at symbols **[docs]**.
  About 3000 sends outside Purelymail a day per account **[docs]**.
- On the test server (2026-11-16) **[tested]**: a Gmail message's topmost `Authentication-Results` starts
  with `purelymail.com;` (DMARC, SPF and DKIM pass); `listUser` gives whole addresses; `modifyUser` takes
  the unchanged password; `addDomain` passed at once once the records were on Cloudflare. netcup's default
  firewall policy "netcup Mail block" drops outgoing 25, 465 and 587: Hermes then fails SMTP, takes no mail
  either and retries (1 to 4 min). On its first connect it mailed the home address a startup note, and a
  restart a "shutting down" one; `platforms.<platform>.gateway_restart_notification: false` stops both,
  also from the managed scope, where it leaves `enabled` to the instance **[src]**. thinny's policy pins it
  for email, the phone and Telegram: a block there makes Hermes load that adapter at start, but not
  turn the platform on **[src]**. The reply to the note got an answer in the thread. A reconnect within
  one gateway process takes the mail that came meanwhile; only a new process skips it.
- On the production server (2026-11-18, netcup, Debian 13, three instances) **[tested]**: with "netcup Mail
  block" removed, outgoing 25 is open too: `gmail-smtp-in.l.google.com:25` answered the host (not a
  container) with its 220 banner. `/proc/net/nf_conntrack` held no flow to 25, 465, 587 or 2525: one look,
  not a history. thinny's mail uses only 587 and 993 **[static]**, so its table drops TCP to port 25 from
  the containers: spam from one would get the server's shared address blocked.
- An older thinny refuses registry fields it does not know: going back to `main` after the test
  needed the registry's empty `mailbox` fields removed **[tested]**.

### Mailboxes at any provider (2026-11-21)
Hermes v0.23.2 **[src]**, CPython 3.13 **[src]**; not tried on a server.

- Hermes signs in to IMAP and SMTP with `EMAIL_ADDRESS` and `EMAIL_PASSWORD`: no other login name, no OAuth.
  It also takes `EMAIL_IMAP_PORT`, `EMAIL_SMTP_PORT` and `EMAIL_*_SECURITY` (tls, starttls, plain); thinny
  keeps 993 with TLS and 587 with STARTTLS, which common providers offer, and so does its himalaya account.
- `EMAIL_AUTHSERV_ID` must equal the authserv-id of the topmost `Authentication-Results` exactly: one id per
  account. The provider must replace headers with its id that came with the mail (RFC 8601). One that names
  whichever of its servers took the message cannot be pinned.
- `imaplib.IMAP4_SSL` and `smtplib.SMTP.starttls` without a context check no certificate
  (`ssl._create_stdlib_context`): thinny's sign-in check passes `ssl.create_default_context()`.
- Hermes expands `${VAR}` and `${VAR:-default}` in every `.env` value, quoted or not
  (`hermes_cli/env_loader.py`): thinny refuses a typed password with them.
- himalaya's `auth.cmd` took the password from `.env` as `set_env` writes it, quotes and backslashes still
  escaped: wrong for a password with either, which only an admin's own can have.

### Mail from the agent (2026-11-18)
Hermes v0.23.1 **[src]**; himalaya v1.2.0 and v2.2.1 **[static]**, its binary run on this workstation where
noted **[tested]**.

- Hermes has no agent tool that sends messages, on purpose (`tools/send_message_tool.py`); `hermes send
  --to email` sends over SMTP as plain text with a fixed subject, without attachments. Outside mail chats
  the prompt never mentions the mailbox, in Telegram chats only among scheduled jobs' destinations. So
  agents told users that no email was connected **[src]**.
- Hermes bundles a himalaya skill (and `email-inbox-triage`, which uses it). It lists the skill without
  checking that `himalaya` is installed, and the skill installs the latest into `~/.local/bin`, first on the
  instance's `PATH` **[src]**.
- himalaya v2 (2026-07) dropped `template`, MML and `--output`, which the skill uses; v1.2.0 has them. Its
  releases publish no checksums; GitHub's API gives each file's sha256 **[static]**.
- himalaya v1.2.0 reads one file, `~/.config/himalaya/config.toml`; `-a` goes after the last subcommand
  (`himalaya --account x ...` fails) **[tested]**. `auth.cmd` runs through `sh -c` and takes the first line.
  It saves a copy to Sent after SMTP: when that fails, it exits non-zero with the mail sent. `message read
  --preview` leaves mail unread; `read` without it, `message export`, `attachment download` and `template
  reply`/`forward` mark it read **[static]**.
- The gateway takes unread mail in INBOX every 15 s and marks it read **[src]**.
- Hermes removes `EMAIL_*` from the terminal's environment, and its file tool refuses `.env`; `grep` in the
  terminal reads it **[src]**.
- `agent.environment_hint`, also from the managed scope, is in the prompt on every platform;
  `HERMES_ENVIRONMENT_HINT` wins over it **[src]**. It follows the local backend's `Host:`, home and working
  directory lines, and nothing there says users are elsewhere **[src]**: agents told them they had opened pages
  in their browser or saved files to their Downloads. thinny's own hint, first in every instance's, says so.
- A chat reuses the prompt it started with. `hermes sessions refresh-prompts` has each chat of the profile
  rebuild it once, on its next turn, its history kept, also with the gateway running **[src]**.
- thinny's account in the v1.2.0 binary: it read the password from a `.env` as `set_env` writes it and
  reached `imap.purelymail.com`, which refused the made-up password **[tested]**.
- On the test server (2026-11-18, Hermes v0.23.2) **[tested]**: a new Purelymail mailbox has Archive, Drafts,
  INBOX, Junk, Sent and Trash. Asked in the Webapp for a short PDF by mail, the agent loaded the himalaya
  skill, read the user's address from `.env` with Python, and sent the PDF once with `/usr/local/bin/himalaya
  template send -a <address>` and an MML part; it arrived at Gmail.

### Export (2026-11-16)
Hermes v0.23.1 (3b42157) **[src]**, hermes-webui 0.52 and hermes-3310 **[src]**; run only where **[tested]**.

- `hermes backup -o <zip>` zips the Hermes root (`~/.hermes`, profiles included) without the codebase,
  venvs and dependency trees, browser profiles, `backups/`, `state-snapshots/`, `checkpoints/`, runtime roots
  (`installs`, `tools`, `models`, `runtimes`, `node`), `cache/` but its media and evidence, and secret caches.
  SQLite files go in as `sqlite3.backup()` copies staged beside the zip; symlinks and other non-regular files
  are skipped; a memory provider's state elsewhere under `~` goes in as `_external/<path>`. Exit 1 when the
  zip was written without some files, 2 while another backup runs. Its pruning (`--keep 3`) touches only
  `hermes-backup-*.zip` beside the output.
- It takes the credential stores too: `.env`, `auth.json`, the vault, `mcp-tokens/`, `webapp/session-token`,
  other services' tokens; also WebUI's `webui/.signing_key` (signs its sign-in cookies), `.pbkdf2_key`,
  `.sessions.json` and `passkeys.json`, and the phone plugin's `phone/asterisk/pjsip.conf`, with the SIP
  password. Hermes lists its own stores (`PROFILE_CREDENTIAL_PATHS`) behind
  `hermes_cli.profiles.profile_path_is_private(parts)`, relative to a profile's home and case-folded; its
  profile export also drops `auth.json`, `.env`, `.envrc`, `bot-desktop` and the OS credential folders
  (`agent.file_safety.HOME_CREDENTIAL_DIRS`) at any depth (`_EXPORT_CREDENTIAL_FILES`, private).
- `hermes import <zip>` takes a zip with any of `config.yaml`, `.env`, `state.db`, checks the CRC of every
  member it restores before writing, and asks before overwriting a home (`--force` does not). Without `.env`
  and `auth.json` its user signs in again.
- Other containers filling the storage pool during an export are not the export's to stop.
- On this workstation (2026-11-17, thinny 1ad9f29, a WebUI instance) **[tested]**: `thinny instance export`
  took 2 s, Hermes's backup 1 s of them: a 7.0 MiB zip of 488 files (17.2 MiB unpacked), every member's CRC
  right, its `state.db` 1.4 MB. Besides skills, plugins, `cron`, the databases, `config.yaml`, `SOUL.md` and
  `ui-preferences.json` it holds Hermes's logs (25 files under `logs/`) and lock files (`gateway.lock`,
  `auth.lock` and the like).
- It left out 11 files: `.env`, `auth.json`, `gateway-connections.json`, `webapp/session-token`, the vault's
  `.vault.lock`, `vault.key` and `vault.json.enc`, WebUI's `.pbkdf2_key`, `.login_attempts.json` and
  `.sessions.json`, and one more that thinny did not name. None of the instance's 11 real sign-in values was
  in any member: Claude Code's and Codex's access and refresh tokens, the Webapp's password hash and secret,
  WebUI's password and the rest of `auth.json`'s long values. Only the provider's base URL was, no secret
  (`state.db`, `context_length_cache.yaml`, `logs/agent.log`).
- `hermes import --force <zip>` as the account of a fresh Webapp instance of thinny, its gateway stopped
  first: it checked the archive, restored 485 of the 488 files in 3.2 s, kept 3 runtime files of its own
  (`gateway.lock`, `gateway_state.json`, a cached document), started the gateway service itself and exited 0.
  The instance still had its own `.env` and no `auth.json`; `state.db` and `config.yaml` had the archive's
  sizes. After `thinny config apply`, which restarted its gateway, `doctor` was all OK and the instance had
  the exported one's `model.default`. Inferred, not looked at: the archive's `config.yaml` brought the
  exported instance's `webapp` settings, and apply put its own back.

### Firewall check (2026-11-17)
**[tested]** in a VM of Ubuntu 24.04 (systemd 255) and one of Debian 13 (systemd 257), with thinny's table and
the check's two units but without Incus, unless marked.

- `nft flush ruleset`, and `nft -f` of a file that starts with it (Debian's own `/etc/nftables.conf`), remove
  thinny's table without restarting `nftables.service`, so the incus.service drop-in does not load it again.
  `thinny-firewall.timer` runs `thinny firewall-check` every minute: when `nft list tables` lacks
  `table inet thinny`, it loads `/etc/thinny/thinny.nft` as it is. After a flush the table was back within the
  minute. Only thinny's: Incus's per-NIC rules and Tailscale's tables stay gone.
- `OnBootSec=1min` with `OnUnitActiveSec=1min` ran the check every 60 to 61 s, the first time a minute after
  boot, or at once when the timer was enabled later. `AccuracySec=1s`: by default a timer may run up to a
  minute late **[docs]**.
- At boot the drop-in loads the table when incus.service starts. Where it has not by the first check (a boot
  of over a minute, or one where nothing starts incusd), the check loads the table and logs its line, once per
  boot.
- systemd logs three or four lines for each run of a oneshot service ("Starting", "Deactivated successfully",
  "Finished", "Consumed ... CPU time"), all as info. `LogLevelMax=notice` drops them, and with them what the
  command prints, logged as info by default: the check's line reached `thinny.log` but not the journal.
  `SyslogLevel=warning` logs what it prints as warnings, which pass. A failing run still shows: thinny's error,
  "Main process exited" (notice), "Failed with result" (warning) and "Failed to start" (err).
- With Incus (thinny 7a4444d): in a Debian 13 VM (Incus 6.0.4, one container running, no Tailscale, no
  firewall of its own) the timer ran every minute and wrote nothing to the journal while the table was
  loaded. At one boot incus.service started 40 s before the first check, which logged nothing. On this
  workstation (Ubuntu 26.04, Incus 6.0.5, two containers, Tailscale) the timer was active after the update
  and its service wrote no journal line in its first 25 minutes; nothing was flushed there.
- `nft flush ruleset` in that VM removed `inet thinny` and `inet incus`. Until the check ran, the container
  could not reach the internet and could open the server's SSH port at the server's own address (blocked
  before). The table was back after 52 s, the internet with it and the SSH port blocked again; one warning
  line in the journal, the same in `thinny.log`.
- `systemctl restart nftables` there (the service was disabled and inactive): incus.service restarted with
  it and loaded thinny's table, and the check logged nothing; ten seconds later the container had the
  internet and the SSH port was blocked.
- Incus's per-NIC anti-spoofing rule came back after neither, nor after `systemctl restart incus` (the
  container kept running): only after `incus restart <name>`. `thinny doctor` does not look for it:
  `checks.firewall` compares `inet thinny` only, so it says OK while the rule is gone **[static]**.

### Move (2026-11-17)
**[tested]** once, thinny 7a4444d on both servers: from this workstation (Ubuntu 26.04, Incus 6.0.5) to a
Debian 13 VM on it (QEMU/KVM, 4 CPUs, 6 GiB, Incus 6.0.4, sudo 1.9.16p2, no Tailscale, no firewall of its
own), through `sudo -n` there. The instance: Webapp, local access, no group, lock, mailbox or phone line,
2.8 GiB of disk (3.3 GiB on the new server).

- Exit 0 after 626 s, about ten and a half minutes of them down: about 7 min from the start to the end of
  `incus export` (the stop included), 25 s for the copy and the transfer over SSH, 2 min 30 s for
  `incus import`, 27 s for the setup (from both servers' logs and traces). Debian's sudo passed the 2.9 GB
  archive on stdin.
- The new server gave it another port and address and the `host_name` `thinny-<port>`; its MAC address
  stayed. `volatile.idmap.base` changed, and everything under its home was still its account's
  (model-guard's mount point `nobody`'s). systemd-networkd had the new address and the container reached
  the internet.
- Kept: `.env` (same checksum, so the password) and `SOUL.md` identical, `state.db` the same size;
  `config.yaml` had the new `webapp.port` and `public_url`. The gateway was active, the Webapp answered 302
  and its login page 200, `doctor` exit 0 with all the instance's checks OK. The new server had no release
  and got the old one's in `/var/lib/thinny/release`.
- Docker data: a busybox container (`--restart unless-stopped`, overlay2) with a named volume, made in the
  instance before the move, was up after it, with the volume's file.
- A reboot of the new server: SSH back after about 36 s; the instance running, its gateway active, the
  Docker container up, both nft tables loaded, thinny's units active, `doctor` exit 0.
- The old server afterwards: the instance disabled, its container stopped with `boot.autostart` false,
  nothing of the archive left in `/var/lib/thinny`, `doctor` all OK. It was not rebooted.
- The new server logs `resuming the unfinished setup of <name>` for the instance it just received.

### Backups (2026-11-20)
borg 1.4.4 and 1.2.8 (the static binaries of their releases), Incus 6.0.5 on this workstation, without root: a
throwaway empty container in the default btrfs pool, and in place of SSH a script that runs what the backup
machine's forced command runs, `borg serve --append-only --restrict-to-repository <repo>` from the account's home.

- Distributions: Debian 13 and Ubuntu 26.04 ship borg 1.4, Ubuntu 24.04 1.2.8 **[docs]**. A 1.2.8 client against
  1.4.4's `borg serve` and the other way round: list, create, info and extract worked **[tested]**.
- `incus export <name> -` writes the archive to stdout, but the server builds it first under
  `/var/lib/incus/backups/instances/<name>/` and then sends it; `incus import - <name>` reads stdin
  (`cmd/incus/export.go`, `import.go`, v6.0.0 and v6.0.5) **[src]**. So the server's disk needs room for the whole
  uncompressed archive either way, which `du -sb` of the container's folder in its pool tells.
- A running container exports from a read-only btrfs snapshot (`driver_btrfs_volumes.go`, `BackupVolume`,
  non-optimized; v6.0.0 and v6.0.5) **[src]**: a crash-consistent copy, without stopping it. Not tried with a running
  instance.
- `borg create --content-from-command ... -- incus export <name> - --instance-only --compression none --quiet`
  (thinny adds `--optimized-storage`, see below)
  stored the export; an export that failed (no such container) ended with exit 2 and no archive **[tested]**. A
  shell pipe into `borg create -` would have stored a cut-off stream **[docs]**. Two runs of an unchanged container
  of 9 KiB added 1.9 KiB **[tested]**.
- `--comment` takes borg's `{placeholders}`: `{"release": ...}` fails with "Invalid placeholder"; doubled braces
  come back as single ones, also from 1.2.8 **[tested]**.
- `borg init` through `borg serve --append-only` creates a repository that is not append-only (`borg serve`
  makes each session append-only) **[docs]**; a relative path from the client (`you@nas:thinny-backups`) matched the
  absolute `--restrict-to-repository`, and another path got "Repository path not allowed" **[tested]**.
- Deletes and prunes through `--append-only` work, and `borg compact` there frees nothing without a word; on the
  backup machine, `borg check --repository-only` and `borg compact` need no passphrase and freed the deleted
  archives' space (59,876 to 51,328 bytes) **[tested]**. Compaction makes a deletion by a server broken into final
  too, so the protection lasts until the next cleanup.
- The repository's key is not append-only (`Repository.save_key`, 1.4.4) **[src]**: `borg key change-passphrase`
  through `--append-only` worked, the kept passphrase then failed, and `borg key import <repo> <repo>.key-copy` on
  the backup machine made it work again. `borg key export` there needs no passphrase **[tested]**.
- A wrong passphrase: exit 2, "Passphrase supplied in BORG_PASSPHRASE, by BORG_PASSCOMMAND, or via
  BORG_PASSPHRASE_FD is incorrect." **[tested]**.
- `ssh <thinny's key> echo thinny-unrestricted` against the forced command prints nothing on stdout and exits 0
  (`borg serve` reads EOF: "Got connection close before repository was opened.") **[tested]**.
- `borg extract --stdout ::<archive> | incus import - <name> --storage <pool>` (bash, pipefail) brought back the
  container with its file **[tested]**.
- `borg --timestamp` is UTC **[docs]**; every archive of a run gets the same one, so prune keeps whole runs.

On servers (2026-11-20, thinny 0300715): Debian 13 VMs on this workstation (Incus 6.0.5 VMs, 4 CPUs, 6 GiB, the
guests' Incus 6.0.4 and borg 1.4.0), one the old server with alice (Webapp) and bob (WebUI, disabled), each about
3.2 GiB, one a fresh new server; a Debian 13 VM with sshd, cron and borg 1.4.0 as the backup machine, account
`you` with a password. The admin's answers came from `expect` **[tested]**:

- `backup init` asked for the host key and the password, showed the passphrase and set up the forced command,
  the crontab line and the key's copy. thinny's key got no shell: `borg serve` reads `SSH_ORIGINAL_COMMAND`, so
  `ssh ... id` printed borg's usage, and `echo thinny-unrestricted` exited 2 with the word on stderr only.
- `incus export` as a tarball of the files took 5 min 13 s for alice: 8.3 GB uncompressed at about 27 MB/s, while
  the VM's disk wrote 738 MB/s. With `--optimized-storage` (a btrfs stream): 1 min 23 s, 6.5 GB. Through borg,
  each instance took about 2 min 40 s per run with the stream, the first run too, against 5 min 40 s with the
  tarball, also when nothing had changed; a second stream of alice with a line changed added 74 MB. `incus import -` of such a stream into another btrfs
  pool took 89 s.
- `systemctl start thinny-update.service` ran the backup, then the update. With the backup machine's disk full,
  borg failed with "No space left on device": the service failed without updating, the status kept the last
  good run, and the run's first archive was gone.
- `backup restore alice` took 5 min 23 s (her state before it, the import, Hermes again) and brought back her
  file; her Webapp answered, `doctor` was all OK.
- `backup restore --all` on the new server took 4 min 51 s: alice active at her port and address with her file,
  bob disabled with his, the access traces back, `doctor` without a failure. With alice on `lan`, it first stopped
  at the old server's LAN address; after `config apply` with the new one, it went on, and Caddy ran with the old
  server's certificate authority (the same fingerprint): curl trusting only the old root certificate got 302
  from the new address.
- The monthly cleanup line, run as `you`, took 24 s and freed 3 of 16 GB.

Native restore retry **[tested]** in disposable KVM guests at `04238ab`. Ubuntu 24.04.5's Incus 6.0.0
rejects `--columns` on `project list` and `profile list`. At `aede98f`, retry after a reboot stopped at
`project list` with the import still isolated. On 6.0.0, 6.0.5 (Ubuntu 26.04.1) and 6.0.4 (Debian 13),
`--format json` returned arrays of objects with `name` for projects, profiles and instances, `[]` for
an empty project. Checked default and project-scoped profiles without running uninstall.

- On all three, backed up two disabled Debian 13 containers with the stock borg (1.2.8, 1.4.4 and 1.4.0
  respectively) over restricted localhost SSH. Deleted the source guest disk. Killed `restore --all` on
  a fresh guest after Incus accepted the second import in its private project, before verification.
  On 24.04 also repeated after the move into the default project, before the verification checkpoint.
- After reboot the import was stopped with autostart off and no public instance under its intended name.
  Retrying completed, removed staging and kept the first instance's UUID and a new file in it. An unrelated
  project, profiles and container survived. These tests cover native restore mechanics, not app startup.

Interrupted imports **[tested]** in disposable Debian 13 QEMU/KVM guests, Incus 6.0.4, borg 1.4.0, synthetic
BusyBox containers on separate loop btrfs pools, native `--optimized-storage` exports:

- Cutting the stream at 32 KiB failed `btrfs receive` (short read). A producer writing the whole stream and
  then failing gave pipeline statuses 2 and 0. This does **not** show Incus accepting incomplete native data.
  Restarting Incus started a control import on a profile with autostart on, but not the one in a project with
  its own profile set to false, even with `volatile.last_state.power: RUNNING`.
- With thinny's profile, a local borg repository and a synthetic start instead of Hermes setup: a late error
  after `borg extract` left a stopped import across a daemon restart. Repeating the single restore brought
  back the file and kept one fallback. Exiting `restore --all` immediately after Incus accepted a running
  instance's backup, then rebooting, left it stopped in its own project. A retry imported it again, retained
  a new file in the already verified instance and left the disabled one stopped. No staging project remained.

Incremental backups **[tested]** in disposable Debian 13 QEMU/KVM guests (Incus 6.0.4, borg 1.4.0),
synthetic BusyBox containers on separate loop btrfs pools, encrypted repository on a separate disk via
localhost SSH restricted to `borg serve --append-only`. thinny backup and restore functions with a synthetic
start instead of Hermes setup and no host config apply. Not a real server or network benchmark.

- The snapshot's `backup.yaml` could still say Stopped and `volatile.apply_template: create` for a running
  container. Use the updated one from the live volume immediately after snapshot creation; send its portable
  index to borg on stdin. The original timestamp spelling matters. No change to native archive comments.
- With 64 MiB and then 1 GiB payloads plus 1,024 small files, a same-size edit with restored mtime came back, with
  numeric ownership, ACL, xattr, capability, hardlink and sparse allocation. A disabled instance with a FIFO
  used native fallback. Incus reported both lifecycle events. The next run cleaned a simulated interrupted
  snapshot and a real borg checkpoint. Prune kept the first and last runs. After storage-side check and
  compaction and removing the source VM disk, fresh guests verified borg data and restored the mixed and
  original native runs respectively, with different idmaps, the trace and the disabled instance still stopped.
- An intentionally incomplete tar accepted by Incus but with producer exit 2, and an interruption just after
  a successful import during whole recovery, both left a stopped instance across an Incus daemon restart.
  Retrying succeeded. Restoring the native pre-restore safety copy brought back the more recent data.
- Separate backup timing passes (seconds, one sample each, warm guest caches, 3 vCPUs, 3.5 GiB RAM,
  native first/repeat vs mixed first/repeat/edit, including cleanup and borg unchanged-file reporting):
  1 GiB random + 1,024 small files: 27.19/16.68 vs 24.15/9.36/9.76; 384 MiB + 48,000 small files:
  20.91/14.66 vs 31.13/19.30/21.28. Borg reported 1,029 and 48,005 unchanged respectively, one less
  after the edit. The latter case **slowed down**. Those runs measured backup only: the larger guest
  timed out later during fault testing, and the many-file test assumed prune wouldn't keep the oldest run.
- Repeating the 1 GiB case on filesystem-backed VM scratch instead of tmpfs completed fault testing and
  both fresh restores. Native 29.53/18.36 vs mixed 26.05/13.26/12.30 seconds. Mixed restore **resume**
  after the injected interruption took 26.39 s, legacy whole restore 27.84 s (not directly comparable).
  These are synthetic data and one run per case, not a prediction for a particular instance.

Running Hermes incremental backups **[tested]** at `d5ec96c`, Debian 13.8 disposable KVM guests,
Incus 6.0.4, borg 1.4.0, PyYAML 6.0.2. In the earlier Phase 2 verification report for `7aac9fd`,
all nine running Hermes trials fell back to native; four stopped trials used `files-v1`. The gateway
creates two transient Unix sockets that borg skips by type. At `d5ec96c` only the read-only snapshot
check accepted those single-link sockets at the instance account's exact gateway and loop-tick paths.
That path restriction has since been superseded (Unix sockets below).

- Real `thinny instance add` with Hermes v1.0.2 (`750c82d8`), local Webapp and both built-in plugins.
  Used the official Hermes installer and preinstalled Claude Code 2.1.347 from the vendor's Linux x64
  npm package, checked against its published SHA-512 (the installer URL previously returned 403).
  Synthetic accounts and data, no provider login, model request or phone call. Provisioned the restricted
  SSH accounts and keys directly, not through interactive `backup init`.
- Small live smoke: two `files-v1` runs (275.53 and 56.19 s) across SessionDB writes and a same-size
  rewrite with mtime restored. Borg listed both parent directories but neither socket, and did list a
  regular file, symlink, directory and child at matching loop-tick names. Adding an unrelated socket
  forced native export with a generic reason and no filename in stderr, log or status. Same gateway
  invocation throughout. After deleting the source VM disk, fresh `backup restore --all` (455.10 s)
  and then `backup restore alice` (732.60 s, including a native safety copy) each brought back the
  changed data and lookalikes. The single restore undid a further write and left one native safety copy.
- Scale: one running gateway throughout all 14 backups, 4 vCPUs, 10 GiB RAM. Grew its btrfs pool to
  40 GiB, **20.77 GiB used** with 8,141 mostly incompressible synthetic files owned by the instance
  account, about 386k entries total. Timed the whole `thinny backup` command, including server archive
  and cleanup. Separate encrypted append-only borg repositories over localhost SSH on a separate guest
  disk. First pair native first, then alternating order each pair. Independent borg caches retained;
  synced and dropped guest filesystem caches before each run. No deliberate changes for three pairs,
  then rewrote 40 × 8 KiB and changed 4 KiB in a 1 GiB file before each of three more pairs. Normal
  background writes continued. Checked every archive comment: seven native, seven `files-v1`, no fallback.

| Full backup, seconds (repeats: median and range) | Native | `files-v1` | Speedup |
| --- | ---: | ---: | ---: |
| First, one each | 776.41 | 537.41 | 1.44× |
| Unchanged | 521.19 (519.79–534.86) | 53.30 (50.87–54.43) | 9.78× |
| Low changes | 519.07 (511.87–548.48) | 60.04 (58.27–64.68) | 8.65× |

- Median guest system-disk reads (`/proc/diskstats`, excludes repository disk): 65.64 GiB vs 69.24 MiB
  unchanged, 65.69 GiB vs 1.08 GiB edited. Median writes on that disk: 47.31 GiB vs 108.28 MiB
  unchanged, 47.31 GiB vs 125.96 MiB edited. Borg still reads the whole changed file. This is one
  local workload, not a WAN benchmark or a prediction for many small files or busy databases.
- **Slower recovery:** deleted the scale source disk, then timed `backup restore --all` from the last
  edited pair on separate fresh guests. Native 577.83 s vs `files-v1` 990.27 s (1.71× as long, one each).
  Peak loss of free space on the server disk sampled every 0.5 s: 43.66 vs 46.88 GiB; restored pools
  used 20.80 vs 21.37 GiB. Not sizing guarantees. Both verified all 8,141 SHA-256 digests and owners
  and the same Claude provider module hash as the installed copy. Both traces had the expected
  snapshot/export counts (6/7 native, 7/7 `files-v1`, taken last).
- After each restore both sockets returned, gateway active, Webapp HTTP 302 then 200, plugins enabled
  with phone modules loaded and Claude provider registered, `thinny doctor` exit 0. SQLite integrity,
  seeded conversation, memory entry, file contents and subsequent message writes passed. No full OS
  payload digest, independent `borg check` or application freeze in this pass.

Stock Incus and live incremental recovery **[tested]** in disposable KVM guests. Incus 6.0.0 also lacks
`--columns` on `snapshot list`. On all three releases below, `--format json` returned `[]` or objects
in an array with bare names (`thinny-backup`, not `alice/thinny-backup`). First tried `ac383ed` on
both Ubuntu releases: unmodified opt-in backup and mixed restore refused; changing only the installed
`require_support` OS, borg and Incus server version checks let live mixed backups and recovery pass.
Then tested **unmodified `8cdf41d`** on all three, including exact Ubuntu Incus client and server checks.
Native remained the default. Stock packages, no vendor binary replacements for Incus or borg.

| Server | Incus | borgbackup | btrfs-progs | python3-yaml |
| --- | --- | --- | --- | --- |
| Ubuntu 24.04.5 | incus 6.0.0-1ubuntu0.3 | 1.2.8-1 | 6.6.3-1.1build2 | 6.0.1-2build2 |
| Ubuntu 26.04.1 | incus-base 6.0.5-8 | 1.4.4-3 | 6.17.1-1build1 | 6.0.3-1build1 |
| Debian 13 | incus-base 6.0.4-2+deb13u12 | 1.4.0-5 | 6.14-1 | 6.0.2-1+b2 |

The Ubuntu borg and Incus versions above are the tested minimums. Tests for later stable patches in
those series, including different Incus client and server patch levels, used simulated version output,
not additional VM runs.

- Same Hermes v1.0.2 and Claude Code provisioning as above, Debian 13.8 containers, encrypted append-only
  borg over localhost SSH. In three early 24.04 guests the Webapp build timed out after 60 min, before
  backup testing. The successful 24.04 trial and all final runs used 6 vCPUs, 14 GiB guest RAM, writeback
  on the server disk and 4 CPUs, 8 GiB RAM (10 GiB during installation) for the container. Cause not isolated.
- On each final stack, checked the default native archives. Opted in, refused an unowned reserved snapshot,
  then killed a real backup with its own read-only snapshot and marker. The next run cleaned both and
  kept `thinny-backup-other`. First, repeat and edited backups all gave `files-v1` for the same running
  gateway and native fallback for a disabled sibling with a FIFO. Borg listed the index and socket parents
  but neither socket. No incomplete runs remained.
- Deleted the source guest disk. During fresh `restore --all`, killed thinny after the staged Hermes import
  moved into the default project but before the verification checkpoint. After reboot, still stopped with
  autostart off, no public instance under its intended name. Retry cleaned staging, preserved the verified
  sibling's UUID and a new file, and left unrelated projects, profiles and containers alone.
- Checked both recreated sockets, Webapp 302 then 200, loaded plugins, SQLite integrity and conversation,
  memory, new writes, access trace and `thinny doctor` exit 0. Same-size edits with mtime restored came
  back in plain and hardlinked files. Checked SHA-256, ownership, mode, nanosecond mtime, symlink, sparse
  allocation, ACL, xattr and capability. On 24.04 a single restore undid a further edit and restoring the
  native safety copy brought it back. No 24.04-to-Debian restore or new scale benchmark in this pass.

| Single observations, seconds | Native default | First mixed | Repeat | Edited | Mixed whole restore retry only |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ubuntu 24.04.5 | 218.23 | 212.50 | 71.44 | 68.70 | 455.85 |
| Ubuntu 26.04.1 | 205.87 | 218.30 | 66.25 | 67.10 | 512.19 |
| Debian 13 | 237.20 | 249.15 | 64.19 | 63.36 | 391.80 |

These are compatibility checks, not paired speed comparisons. The same repository already held native
archives and the first mixed run included cleanup. The 24.04 single restore took 641.65 s including its
safety copy, rollback 479.28 s.

Cross-OS recovery at `c88bb8f` **[tested]** on the three stock stacks above, with borg repositories on
separate VMs, `thinny backup init` and two small disabled Debian containers, one with a FIFO. After
removing the source disks, fresh hosts restored native and mixed runs in all six directions. Each mixed
run restored after pruning and compaction left just that run's three archives. Ubuntu 24.04 and Debian 13
both wrote a new backup after restoring from the other, and the original OS restored the new data.
Five `borg check --verify-data` runs passed.

- The sparse allocation checks above apply only to those fixtures. With `--sparse`, borg skips whole
  zero chunks, not every hole. A 16 MiB file with data at both ends went from 8 KiB to 16 MiB by
  `st_blocks` on file restore, with identical contents. On Debian 13, three sparse files totalling
  112 MiB went from 84 KiB to 96 MiB by `st_blocks`, but btrfs stored only 3 MiB after compression.
- A 3.25 GiB sparse file taking 4 KiB backed up successfully, but the server lacked staging space by
  thinny's estimate. Both restore commands refused before changing the registry, containers or pools.
  The check covers server space, not the instance's pool. We didn't test exhausting the pool.

Unix sockets in `files-v1` **[tested]** at `07a48bc` in disposable KVM guests with separate Incus
btrfs pools, encrypted borg repositories and synthetic data. Both borg 1.4.0 (Debian 13, Incus 6.0.4)
and 1.2.8 (Ubuntu 24.04, Incus 6.0.0) skip Unix sockets by type. Match that only on the read-only
snapshot, before checking the socket's own path and metadata limits. No borg path exclusions. Extraction
and stopped-import checks still reject sockets.

- On both stacks, two runs of thinny's backup function with a listener bound from the guest into a
  stopped container's tree, a stale socket and hardlinked aliases, including a non-UTF-8 name and
  aliases at depth 480 and path length 3,504 bytes. The listener still answered after each backup.
  Borg listed the parents but none of the six socket entries. Deleted both containers and pools,
  then used thinny's import function on fresh pools. Recovered the same-size edit with restored mtime,
  numeric owner and group, mode, nanosecond mtime, ACL, xattr, hardlink, socket lookalikes and a symlink
  to the absent socket. A separate FIFO named `private.sock` went native and came back as a FIFO.
- Debian applications: two `thinny backup` runs over localhost SSH restricted to append-only borg.
  Both running containers used `files-v1` each time. Checked the archive comments and listings, including
  the socket parents and profile symlink but not the sockets. Copied the repository to a fresh Debian VM.
  `borg check --verify-data` passed there and on Ubuntu. Ran thinny's `restore_all` on the fresh VM
  with a precreated profile instead of host setup and left the imports stopped instead of provisioning
  Hermes. Both manifests matched without sockets; the native FIFO control also restored. Started the
  containers and applications manually, without repairing files:
  - Chromium 156's scratch `SingletonSocket` was live on the first run, stale (connection refused after
    killing Chromium) on the second. With the same hostname, Chromium reopened the restored profile,
    read a localStorage marker from a local test site and accepted a second launch via a new socket.
    TigerVNC's Xvnc 1.15 recreated its live `bot-desktop/rfb.sock`; the RFB 3.8 handshake returned
    the configured 1024×768 dimensions.
  - Docker 26.1.5 `overlay2`: the restored Docker container started Asterisk 20.6 (Ubuntu 24.04 packages),
    recreated `run/asterisk/asterisk.ctl` and served CLI queries. AstDB returned the second run's
    edited value and accepted a new write. No phone traffic or test of all Asterisk modules.
  - A separate Docker fixture also had a `0:0` character device under the overlay init layer's `work/work`
    and correctly fell back to native. The file-backup trial used a new image built without `etc/hosts`,
    `etc/hostname` and `etc/resolv.conf`, which Docker supplies. No device exclusion or live tree cleanup.

These are startup and selected state checks, not a Hermes retest, an application freeze or a guarantee
that every service can recover. Neither format saves processes or live connections. File backups omit
socket entries and their own metadata; applications or service managers must recreate them.

## 2. Rejected options (and why)

- Docker: docker group = root.
- One Linux account per department with a Hermes home per user: colleagues can read each
  other's chats, ChatGPT tokens and Webapp passwords (host shell, same uid).
- Hermes profiles per user in one account: the Webapp shows all profiles; `-p` does not
  lock it. Fine for sharing an instance, not for privacy between users.
- Hermes's built-in "Web Access" (desktop app): needs a Nous account per user, plain
  HTTP on the LAN.
- Plain HTTP as the LAN default: unencrypted, and the browser turns off Webapp features.
- One shared ChatGPT subscription for several users: against the provider's terms.
- Editing Hermes source: everything works through managed scope, bundled-but-excluded
  plugins and catalog plugins. Keep it that way so updates stay safe.
- Rootless Podman with the official Hermes image per user: one 3.85 GB image copy per
  user, no `sudo` or `apt` for the user, and SSH, Tailscale and the phone plugin need
  workarounds.
- One Linux account per user on a shared `/opt/hermes` install (the previous design):
  borrowing a root-owned install needed workarounds (permissions, the environment resync,
  `pm gc`, the Webapp build as root) and a per-account loopback firewall.
- An Incus managed bridge: containers resolve each other's names through its DNS, reverse
  lookups even with `dns.mode=none`.
- Own addresses under paths of one host: the instances share the browser's origin, so whoever is
  root in one can serve a page whose script acts as another's signed-in user; `Path` on the
  cookies does not stop that. Each gets a host of its own. Sibling hosts are still one site, but
  over HTTPS Hermes names its cookies `__Host-`, which a sibling cannot set **[src]**.
- Telegram through the Webapp's "Create with QR": a Nous-hosted service creates the bot and
  passes its token on; users found it confusing. A bot from BotFather with Hermes's pairing:
  the pairing message tells users to run a command in a terminal. One bot for all instances:
  one gateway per token (section 1, Telegram).
- Mail from the agent through `hermes send`: plain text only. himalaya v2: the skill's commands are gone.
  The user's address in the policy: thinny would have to keep it, e.g. in the registry; the agent greps it.
  Copies to Sent: one that fails after sending has the agent send the mail again.
- `df` in a container showing its disk, other than with a pool each: ZFS, whose quota statfs shows,
  is DKMS on Debian (rebuilt at each kernel update; a failed build leaves every instance down after a
  reboot) and needs a signed module under Secure Boot. LVM thin gives each container a filesystem of
  its own, but without compression (about 6 GB instead of 3 GB for an idle instance), and a full
  thin pool can damage every one of them. A `df` wrapper in the containers: only `df` would see it.
- Backups with restic over SFTP: append-only needs rclone or rest-server on the backup machine; borg's own `serve
  --append-only` in authorized_keys does it. Backing up just the root filesystem would require rebuilding
  the container, its idmap and devices. The opt-in file backup keeps the Incus index too. `incus copy --refresh` to a
  standby server: a second Incus and its API port, not SSH. Plain archives over scp, like `move`: the whole of each
  container every night, unencrypted.
- Mail: a mail server on the host (inbound port 25, and mail from a VPS address lands in spam), Migadu
  (daily sending caps per account), Cloudflare's Email Routing and agent inbox (no mailboxes or IMAP,
  which Hermes needs). DNS records through Cloudflare's API in thinny: a one-time step, and sites use
  other DNS providers.
- Mailboxes at any provider: creating them through other providers' APIs (one integration each), a provider
  per instance (one per server is enough so far), and giving an instance another mailbox (its himalaya account
  keeps the old address and hosts, and Purelymail must never get another mailbox's password).

## 3. Open questions

- WebUI with Firefox and over LAN through Caddy; a chat in progress during a Hermes update.

- The Google Sheet of the access trace is tested against a stand-in only: check a real Apps
  Script web app, its "ok" after the redirect, and the answer of one not open to anyone.
- `instance move` is experimental: one small Webapp instance moved once (section 1, Move). Not
  tried: a move that fails on the way, a large instance, WebUI, `lan`, `tailscale` or `url`
  access, a phone line, a group, a lock or the new server's model lock, sudo-rs on the new
  server, and a reboot of the old one.
- Package drift: `render.PACKAGES` copies the official image's Dockerfile lists (v0.23.1).
  When Hermes adds a system dependency the list must follow; containers get the list at
  `instance add` and before each Hermes update.
- Phone line: a whole `instance add` with one, and a call from Hermes, are untested on a server.
- Telegram: `instance telegram` against a real instance is untested on a server.
- Access trace: snapshots, `incus console --show-log` and other clients' file events are
  untested with the installed service.
- Mailboxes: not yet tried are a scheduled job's mail, mail from another Purelymail mailbox (dropped?),
  `move` and `uninstall` with a mailbox, and any provider but Purelymail (`custom`: Gmail with an app password,
  a mail server of one's own).
- Mail from the agent is untried on a server outside the Webapp (Telegram, a mail chat), and so are the
  gateway answering mail while the agent reads INBOX, and `--new-password`.
- Export: not tried are its time on a large `state.db` (2 s with 1.4 MB) and `hermes import` into a Hermes
  outside thinny. It follows Hermes's list of credentials, but mirrors its private any-depth names: check
  them when Hermes changes.
- Backups are tried on Debian 13 VMs only (section 1, Backups): not on Ubuntu, nor with a NAS as the backup
  machine, nor with large or busy instances (how long a run takes, and the consistency of a running one's
  export). A Hetzner Storage Box is not supported: its restricted shell cannot run init's setup, and its key
  cannot be restricted.
- Per-instance SSH and Tailscale are left to the users; SSH needs the host as jump host.
- The firewall check: a flush with Tailscale's tables around is untried (the VM had no Tailscale, and nothing
  was flushed on the workstation).
- A disk cannot shrink (nor can a pool): a smaller one means moving the container into a new pool by
  hand.
- Instances still see the server's number of CPUs, its amount of memory, its load, and the size and use of
  its disk through the folders thinny mounts into them (the policy and the access trace), and in a proc or
  sysfs they mount themselves what the AppArmor rules hide: the other instances' disks' sizes, use and
  activity, not their names (their size or activity can still tell whose they are).
- Alerting from the server itself: the dashboard sends none, and the watchdog runs off-server.
- The dashboard on Debian 13 and Ubuntu 24.04, and a Grafana upgrade by unattended upgrades.
- Subscription usage on the dashboard is untested on a server: a day with a ChatGPT and a Claude instance
  (time and CPU per check, Anthropic's 429s). Also open: Codex's usage endpoint may answer 429 at 100 % (a gap
  where it matters most); the Claude plugin reads Claude Code's older answer (`utilization`) of 1 or less as a
  fraction, so 1 % or less could show as up to 100 % (upstream).
- Turns and tokens are untested on a server, and against the limits: how close tokens track a shared
  subscription's use (Opus weighs more than Sonnet; replies late in a long chat cost more than early ones).
- Per-instance ChatGPT seats versus one API account per organisation (a local proxy such as
  CLIProxyAPI is parked).
