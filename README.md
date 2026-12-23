<div align="center">

# mobpool

**Unified iOS Simulator & Android Emulator Pool, TTL Lease, and Slimming Guardrails for AI Coding Agents**

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-2ea44f)](pyproject.toml)
[![Platforms](https://img.shields.io/badge/platforms-iOS%20%7C%20Android-0A84FF)](#dependencies)
[![OS](https://img.shields.io/badge/OS-macOS-000000?logo=apple&logoColor=white)](#dependencies)
[![Agent Skill](https://img.shields.io/badge/AI%20Agent-SKILL.md%20included-8A2BE2)](skill/SKILL.md)

*Stop parallel AI agents from melting your Mac or killing each other's simulators and emulators.*

</div>

---

## 30-Second Quick Start

### 1. Install `mobpool`

```bash
# Required for iOS simulators (macOS)
brew install mobai-app/tap/simslim

# Install mobpool (pick one)
uv tool install git+https://github.com/zereight/mobpool.git
# or: pipx install git+https://github.com/zereight/mobpool.git
```

<details>
<summary>Alternative: zero-build symlink or editable pip install</summary>

```bash
# Option A: Symlink to PATH (zero build step)
git clone https://github.com/zereight/mobpool.git ~/Documents/mobpool
mkdir -p ~/.local/bin
ln -sf ~/Documents/mobpool/bin/mobpool ~/.local/bin/mobpool
# Make sure ~/.local/bin is in your PATH (default macOS zsh does not include it):
export PATH="$HOME/.local/bin:$PATH"

# Option B: Editable pip install
git clone https://github.com/zereight/mobpool.git
cd mobpool && pip install -e .
```

</details>

### 2. Set Up a Pool and Register the Skill

```bash
mobpool init --platform all   # pick and slim pool devices once
mobpool audit                 # see what is running and who owns it
```

**For AI coding agents — register [`skill/SKILL.md`](skill/SKILL.md):**

```bash
git clone https://github.com/zereight/mobpool.git ~/Documents/mobpool
mkdir -p ~/.agents/skills ~/.claude/skills
ln -sfn ~/Documents/mobpool/skill ~/.agents/skills/mobpool
ln -sfn ~/.agents/skills/mobpool ~/.claude/skills/mobpool
```

Once linked, agents (Codex, Claude Code, Cursor, OpenMyBot, etc.) automatically call `mobpool preflight` / `acquire` / `renew` / `release` before booting or stopping any virtual device.

---

## See It in Action

### CLI Multi-Agent Guardrail

```bash
# 1. Agent A acquires a slim iOS simulator (1h TTL by default)
mobpool acquire --platform ios --owner feat-login
# → A1B2C3D4-1111-4000-8000-000000000001

# 2. Inspect running devices, RAM/CPU, slim status, leases, and Mac free memory
mobpool audit

# 3. Agent B cannot accidentally kill Agent A's simulator
mobpool release A1B2C3D4-1111-4000-8000-000000000001
# → BLOCKED: owned by feat-login (pass --force to override)

# 4. Agent A extends the lease during long runs, then releases cleanly
mobpool renew A1B2C3D4-1111-4000-8000-000000000001 --ttl 3600
mobpool release A1B2C3D4-1111-4000-8000-000000000001
```

Example `mobpool audit` output (use `--json` for scripts and agent pipelines):

```text
Booted devices: 1/2 (iOS 1/2, Android 0/1), total RAM 2.41 GB
  [ios] A1B2C3D4-1111-4000-8000-000000000001  iPhone 17 Pro (iOS 26.2)  2.41 GB RAM  11.8% CPU  slim (163/173)  [claimed:feat-login]
Mac memory free: 61% (floor 25%)
```

---

## The Problem

When multiple AI coding agents (Claude Code, Codex, Cursor, OpenMyBot, etc.) run mobile builds and UI verifications in parallel on one Mac:

- **Thermal & RAM meltdown**: Agents independently call `xcrun simctl boot` or `emulator -avd`, stacking 4–6 full virtual devices until macOS thrashes swap.
- **Friendly fire**: Agent B shuts down or wipes Agent A's active simulator mid-test because there is no shared ownership model.
- **Broken PID locks**: Traditional PID-based claims vanish immediately when an agent's short-lived shell tool call exits.
- **Fragmented workflows**: iOS (`simctl` / `simslim`) and Android (`adb` / `emulator` / `avdslim`) require completely different commands, IDs, and boot flags.

## Why `mobpool`?

`mobpool` owns **device lifecycle** (pool selection, concurrency caps, host memory floor, atomic boot locks, TTL leases, and slim booting) and hands off **UI interaction** to your driver of choice (such as Argent, Maestro, Appium, `simctl`, or `adb`).

- **One CLI for iOS + Android** — Same `init`, `audit`, `preflight`, `acquire`, `renew`, `release`, `owners`, and `slim` workflow across both platforms.
- **TTL + heartbeat leases** — Leases persist across transient agent subprocesses and auto-expire if a session crashes without cleanup.
- **Atomic boot lock** — `mkdir`-based lock with dead-PID stale-lock recovery prevents concurrent agents from racing past your device caps.
- **Host memory & cap guardrails** — Enforces per-platform caps (`IOS_CAP`, `ANDROID_CAP`), machine-wide `TOTAL_CAP`, and a macOS `memory_pressure` free-memory floor before booting.
- **External owner awareness** — Detects external worktree claims, legacy `sim-guard` / `agent-device` claims, and live app processes (`MOBPOOL_APP_ID`) so agents never touch someone else's device.
- **Slim by default** — Uses `simslim` on iOS and `avdslim` (or lightweight emulator flags when `avdslim` is absent) on Android.
- **Zero Python dependencies** — Pure Python 3.10+ standard library. Ships with an agent-ready [`skill/SKILL.md`](skill/SKILL.md).

---

## Architecture

```mermaid
flowchart LR
    A1["AI Agent A<br/>(Claude / Codex / Cursor)"] --> CLI
    A2["AI Agent B<br/>(Parallel Session)"] --> CLI

    subgraph Core["mobpool Core (Python stdlib)"]
        CLI["mobpool CLI<br/>init · audit · preflight · acquire · renew · release"]
        SVC["Service Layer<br/>(service.py)"]
        LOCK["Atomic Boot Lock<br/>(reserve, then boot outside it)"]
        GUARD["Caps & Memory Floor<br/>(IOS/ANDROID/TOTAL + memory_pressure)"]
        CLAIMS["Owner & TTL Lease Resolver<br/>(TTL leases · worktrees · sim-guard · live app)"]
        POOL["Pool Store<br/>(~/.config/mobpool/pools.json)"]

        CLI --> SVC
        SVC --> LOCK
        SVC --> GUARD
        SVC --> CLAIMS
        SVC --> POOL
    end

    subgraph Platforms["Platform Adapters"]
        IOS["iOSAdapter<br/>xcrun simctl + simslim"]
        AND["AndroidAdapter<br/>adb + emulator + optional avdslim"]
    end

    Core --> IOS
    Core --> AND

    IOS --> ID1["Booted iOS UDID"]
    AND --> ID2["Booted emulator-XXXX"]

    ID1 --> UI["UI Driver<br/>(Argent / Maestro / Appium / simctl / adb)"]
    ID2 --> UI
```

## Multi-Agent Lease Lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent A (feat-login)
    participant B as Agent B (feat-pay)
    participant M as mobpool
    participant D as Simulator / Emulator Pool

    A->>M: mobpool acquire --platform ios --owner feat-login
    M->>M: Acquire atomic mkdir lock & check caps + Mac free RAM
    M->>D: simslim boot <UDID-1> & write TTL lease (3600s)
    M-->>A: <UDID-1> (claimed: feat-login)

    B->>M: mobpool acquire --platform ios --owner feat-pay
    M->>M: Skip <UDID-1> ([claimed:feat-login]), check cap
    M->>D: simslim boot <UDID-2> & write TTL lease (3600s)
    M-->>B: <UDID-2> (claimed: feat-pay)

    Note over A,B: Agents run builds & UI automation (e.g. Argent) safely in parallel

    A->>M: mobpool renew <UDID-1> --ttl 3600
    M-->>A: Lease extended (heartbeat)

    B->>M: mobpool release <UDID-1>
    M-->>B: Blocked! Owned by feat-login (use --force to override)

    A->>M: mobpool release <UDID-1>
    M->>D: Uninstall test apps, reset keychain, shutdown & drop lease
    M-->>A: Released <UDID-1>
```

---

## Dependencies

`mobpool` itself has **zero external Python package dependencies** (standard library only). Platform features rely on the native SDK tools installed on your Mac:

| Layer | Dependency | Required? | Purpose & Install |
|---|---|---|---|
| **Core Runtime** | **Python 3.10+** | Required | Runs `mobpool` using stdlib only (`pyproject.toml`) |
| **Host Guard** | **macOS `memory_pressure`** | Built-in (macOS) | Checks free memory % before booting (gracefully skipped if unavailable) |
| **iOS** | **Xcode Command Line Tools** (`xcrun simctl`, `plutil`) | Required for iOS | Lists, inspects, cleans apps, resets keychain on iOS simulators |
| **iOS** | **[`simslim`](https://github.com/mobai-app/simslim)** | Required for iOS | Boots simulators in slim mode, disables background daemons, reports RAM/CPU (`brew install mobai-app/tap/simslim`) |
| **Android** | **Android SDK `platform-tools`** (`adb`) | Required for Android | Maps AVDs to `emulator-XXXX` serials, waits for boot, cleans apps, shuts down |
| **Android** | **Android SDK `emulator`** + ≥1 AVD | Required for Android | Lists AVDs and boots emulators (`$ANDROID_HOME/emulator/emulator`) |
| **Android** | **`avdslim`** | Optional | Applies AVD slim profile; if absent, `mobpool` falls back to lightweight boot flags (`-no-audio -no-boot-anim -gpu host -no-snapshot-save`) |
| **UI Automation** | **Argent / Maestro / Appium** | Optional | Drives UI taps, typing, and screenshots against the booted `UDID` or `emulator-XXXX` |

---

## CLI Reference

| Command | Flags | Description |
|---|---|---|
| `mobpool init` | `--platform ios\|android\|all`, `--count N`, `--json` | Picks unowned devices (preferring plain `iOS-X-Y` runtimes), applies slimming, and saves pool to `~/.config/mobpool/pools.json` |
| `mobpool audit` | `--platform ios\|android\|all`, `--json` | Lists booted devices, RAM/CPU usage, slim status, active owners, and Mac free memory % |
| `mobpool preflight` | `--platform ios\|android`, `--json` | Runs audit and exits non-zero if platform cap, total cap, or Mac memory floor would be exceeded |
| `mobpool acquire` | `--platform ios\|android`, `--ttl SEC`, `--owner LABEL`, `--wait TIME`, `--reuse-booted`, `--priority N`, `--clone-of DEVICE`, `--os VERSION`, `--form FORM`, `--tag TAG`, `--keep NAMES`, `--request-id ID`, `--json` | Takes back a running pool device whose session died, or reserves a free one under the lock, checks caps/memory, boots it slim, and writes a TTL lease ([details](#how-acquire-picks-a-device)) |
| `mobpool run -- <command>` | `--platform ios\|android`, `--ttl SEC`, `--owner LABEL`, `--wait TIME`, `--reuse-booted`, `--priority N`, `--clone-of DEVICE`, `--os VERSION`, `--form FORM`, `--tag TAG`, `--keep NAMES`, `--keep-apps`, `--allow-sleep` | Leases a device, runs the command on it, renews the lease meanwhile and releases the device at the end ([details](#a-device-for-one-command-mobpool-run)) |
| `mobpool renew <id>` | `--ttl SEC`, `--force`, `--json` | Extends an active TTL lease (heartbeat) by UDID, AVD name, or `emulator-XXXX` serial; refuses leases owned by another session unless `--force` |
| `mobpool release <id>` | `--keep-apps`, `--force`, `--json` | Refuses to kill non-self owned devices unless `--force`; cleans user apps, shuts down, and removes lease |
| `mobpool owners` | `--platform ios\|android\|all`, `--json` | Lists all currently claimed devices and their resolved owner source |
| `mobpool stale` | `--platform ios\|android\|all`, `--json`, `--apply`, `--clean` | Reports booted pool devices whose lease expired and whose recorded session processes are gone. Read-only unless `--apply` is given, which shuts those candidates down |
| `mobpool clones` | `--prune`, `--include-kept`, `--json` | Lists the copies made by `--clone-of`; `--prune` deletes those no lease uses |
| `mobpool tag [<id> <tag>...]` | `--remove TAG`, `--json` | Adds tags to a device or removes them; without arguments lists the pool with OS, form and tags ([details](#asking-for-a-kind-of-device)) |
| `mobpool doctor` | `--platform ios\|android\|all`, `--json` | Finds what does not fit together (tools, settings, pool, leases, copies) and prints the fix. Changes nothing; exits `1` when something is broken |
| `mobpool stats` | `--platform ios\|android\|all`, `--since TIME`, `--json` | Leases, wait and boot times (p50/p90), failed boots and refusals of the last 7 days |
| `mobpool config list` / `check` | `--json` | Shows every setting and whether it comes from the environment, the file or the default; `check` exits `1` on invalid values and unknown keys |
| `mobpool drain` | `--reason TEXT`, `--json` | Stops handing out devices, for example before maintenance; running leases, `renew` and `release` go on |
| `mobpool resume` | `--json` | Hands out devices again |
| `mobpool slim <id>` | `--platform ios\|android`, `--force`, `--json` | Applies the slimming profile (`simslim on` / `avdslim on`); blocks non-self owned devices unless `--force` |

---

### Output for Programs (`--json`)

Every command except `run` takes `--json` and prints one object to stdout; progress goes to stderr. Exit codes are the same with and without it: `0` done, `1` refused or failed, `2` wrong usage, unknown device or missing tools.

```json
{"ok": false, "code": "no_capacity", "retryable": true, "exit_code": 1, "message": "BLOCKED: ios cap reached (2/2 booted)", "reasons": ["ios cap reached (2/2 booted)"]}
```

`retryable` is true when the same command can work later without anyone changing anything. `audit`, `stale` and `owners` print their report instead. Codes: `ok`, `no_capacity`, `starting`, `queued`, `draining`, `owner_limit`, `no_device`, `lock_timeout`, `booting` (these are retryable), `no_pool`, `no_match`, `invalid_config`, `problems_found`, `not_owner`, `no_lease`, `device_stopped`, `boot_failed`, `tool_failed`, `request_id_conflict`, `unknown_device`, `unavailable`, `invalid_request`, `failed`.

`acquire --request-id ID` makes a repeat safe: while the lease of the first call lasts, the same ID returns the same device instead of a second one.

### Asking for a Kind of Device

```bash
mobpool tag                                         # the pool with OS, form and tags
mobpool tag <id> ci payment                         # add tags; --remove TAG takes one off
mobpool acquire --platform ios --os 27.2 --form phone --tag ci
mobpool acquire --platform ios --keep push,photos   # services slimming normally turns off
```

- `--os` compares the iOS version or, on Android, the API level. `27` also accepts `27.2`.
- `--form` is `phone`, `tablet` or `foldable` (foldables are recognised on Android only). Watches and TVs have no form.
- `--tag` can be repeated; the device needs every tag. Tags only choose: a request without `--tag` may still get a tagged device.
- If no pool device fits, the answer is `no_match` at once, even with `--wait`. A request that waits for one kind of device does not keep others from devices it cannot use.
- `--keep` (iOS) takes `simslim` categories (`simslim profiles`), `push`, `links` or a daemon's label. It needs a fresh boot, so running devices are not reused for it. The next boot goes back to the usual profile; a device taken back while still running keeps the extra services until then.

**Services on demand.** With `ios_slim_mode` set to `auto`, simulators boot with [`simslim auto`](https://github.com/mobai-app/simslim#services-on-demand-ios): a service that slimming turned off starts when an installed app first asks for it, and stops when idle. It needs `simslim` 0.19.0 and iOS 18.5 or newer. The first call to a heavy service can take 10 to 25 seconds, so try your app with it before you switch.

### A Device for One Command (`mobpool run`)

```bash
mobpool run --platform ios --wait 5m -- maestro test flow.yaml
mobpool run --platform android -- sh -c 'maestro --device "$MOBPOOL_TARGET_ID" test flow.yaml'
```

The command gets `MOBPOOL_DEVICE_ID`, `MOBPOOL_TARGET_ID` (the UDID or `emulator-XXXX`), `MOBPOOL_PLATFORM` and, on Android, `ANDROID_SERIAL`. `mobpool` renews the lease while it runs, keeps the Mac awake (`caffeinate`, unless `--allow-sleep`), and releases the device when the command ends, fails or is interrupted. The exit status is the command's own, `128 + n` if signal `n` ended it, or `125` if `mobpool` itself failed, such as when no device was free. If the lease is lost, for example through `release --force`, the command is stopped and the device is left alone.

### A Fresh Copy per Lease (`--clone-of`)

When every run needs the same app, test account or settings, set a device up once, shut it down, and lease copies of it:

```bash
mobpool run --platform ios --clone-of <UDID> --wait 5m -- ./ui-tests.sh
mobpool acquire --platform android --clone-of Test_AVD
mobpool clones            # copies, their source, state and lease
mobpool clones --prune    # delete what a killed session left behind
```

- The source must be shut down, and its apps and data are not changed. On iOS `simslim` starts it for a moment while copying, to read which services it runs, and shuts it down again. It does not have to be in the pool; keep it out, so nobody changes it.
- `release` (and the end of `mobpool run`) deletes the copy. `--keep-apps` keeps it, and `clones --prune` then skips it unless you add `--include-kept`.
- `mobpool` deletes only copies it registered itself in `clones.json`, and only while the name still matches and the device is shut down, not in the pool and not a source.
- All copies share the accounts, keychain and identifiers of the source, so a server sees them as one device. Use test accounts.
- iOS copies are made by `simslim clone`. Android copies are file copies of the AVD, sharing disk blocks on APFS until something changes.

### How `acquire` Picks a Device

1. **A running pool device left behind by a dead session** is leased again without a reboot. It needs no new slot, so it works at the cap too. This only happens when `mobpool stale` would call the device a `candidate` *and* it has not been started again since that lease. A running device mobpool cannot place (for example one you booted from Xcode) is left alone; `--reuse-booted` accepts it if nothing shows it is in use: no owner, no running `MOBPOOL_APP_ID` app, no live session.
2. **A free pool device** is reserved first and booted afterwards. The reservation shows as `(booting)` in `audit` and `owners`, counts towards the caps, and ends by itself if the booting process dies. `MOBPOOL_STARTS_AT_ONCE` says how many devices may boot at the same time.
3. **If a boot fails or times out**, the device is shut down (apps and data stay) and the next pool device is tried, at most three.

`--wait 5m` keeps trying while the caps, the memory floor, another boot or busy devices stand in the way (`90s`, `5m`, `1h`, `1d`; plain numbers are seconds). Without it `acquire` answers at once, except that it queues up to 10 seconds behind another boot.

Waiting requests for a platform are served in order: highest `--priority` first (default 0), then the oldest. Each full minute of waiting adds 100, so a low priority delays a request but never starves it. A request without `--wait` does not pass waiting ones either. A request held back only by its own `MOBPOOL_OWNER_CAP` lets the others pass.

A new device also needs room on the Mac: no memory pressure (`MOBPOOL_PRESSURE_BLOCK`), enough free disk (`MOBPOOL_MIN_FREE_DISK_GB`) and, if you set `MOBPOOL_RESERVE_MEMORY_GB`, a place in the memory budget, where every running device counts with its estimated size.

A lease also ends when the Mac restarts, because its device is no longer running.

---

## Lease Event Log & Stale Report (`mobpool stale`)

A lease file only says "who owns this device right now"; when it expires the file is deleted and the history is gone. `mobpool` therefore appends every lease state change to `~/.config/mobpool/events.jsonl` (one JSON object per line, override with `MOBPOOL_EVENTS_FILE`):

| Event | Written when |
|---|---|
| `boot_start` | A device was reserved and its boot began; same fields as `acquire` |
| `boot_fail` | That boot failed; records the reason and whether the device was `stopped` |
| `acquire` | A lease was written; records owner, workspace, TTL, expiry, `MOBPOOL_SESSION` and the ancestor process chain of the acquiring `mobpool` process |
| `renew` | A lease was extended |
| `renew_miss` | A renew was attempted but no active lease existed |
| `release` | A device was released (records whether `--force` was used) |
| `expire` | An expired lease file was deleted; carries the full deleted lease and the observation time |
| `stale_seen` | `mobpool stale` judged a device; records the verdict (`candidate` or `keep`) with its reason |
| `refused` | An `acquire` or `run` got no device; records the code and how long it waited |

The `acquire` event stores the ancestor processes (pid, process start time, command) of the `mobpool` process, up to but not including `launchd`. A recorded pid only counts as alive when the pid *and* its start time match, so a reused pid is never mistaken for the original process.

`acquire` events also hold the device's OS, `waited_sec` and, after a boot, `boot_sec`. `mobpool stats` reads them; leases from before these fields existed count as leases but not in the times.

A newly created event log is private (`0600`), because it names workspaces and processes. An existing log keeps the permissions it already has.

`mobpool stale` is a report, **read-only** without `--apply`, over the booted pool devices. It labels each device `candidate` or `keep`:

- `candidate` — the lease expired more than `MOBPOOL_STALE_AFTER_MIN` minutes ago, the recorded ancestor processes are all gone, and nobody owns the device (no app, no external claim).
- `keep` — with the reason: `no history`, `claim active`, `app running`, `owned by another session`, `released`, `no expiry record`, `lease not expired`, `no ancestor record`, `ancestor alive`, `app state unknown`, or `mac restarted`.

Only the most recent lease of a device counts, the events from its last `acquire` on. A lease that was `release`d on purpose leaves no open lease to expire, so such a device stays `keep` (`released`) even when it was booted again outside mobpool afterwards.

The `ancestor alive` reason names the processes that are still alive (`ancestor alive (2/5: OpenMausBot Helper, OpenMausBot)`); the same list is in the `ancestors_alive_commands` field of `--json` and of the `stale_seen` event.

```bash
mobpool stale                    # human readable report
mobpool stale --platform ios     # one platform only
mobpool stale --json             # machine readable report
mobpool stale --apply            # shut the candidates down, keep their apps
```

Without `--apply` the command changes nothing, but `acquire` uses the same verdict to take back a dead session's device. `mobpool stale --apply` shuts the candidates down. It judges each one again first and leaves alone what is in use or was started again since. Apps and data stay on the device unless you add `--clean`. This is meant for people; agents should not run it on their own.

---

## Seeing a Device's Screen

`mobpool` has no screen viewer. To look at a device you acquired, open the Simulator app (`open -a Simulator`) or the Android emulator window; for automated taps and screenshots use a UI driver such as Argent, Maestro or Appium against the acquired `UDID` or `emulator-XXXX`.

The web dashboard (`mobpool gui`) and the macOS app were removed after `v0.1.0`; that release still carries the last app build.

---

## Configuration

`mobpool` resolves settings in the following precedence order:

1. **Environment variables** (highest priority)
2. **Local config file**: `~/.config/mobpool/config.json` (override path via `MOBPOOL_CONFIG_FILE`)
3. **Built-in defaults**

### Example `~/.config/mobpool/config.json`

```json
{
  "ios_cap": 2,
  "android_cap": 1,
  "total_cap": 2,
  "min_free_pct": 25,
  "default_ttl_sec": 3600,
  "simslim_except": "store,web",
  "app_id": "com.example.app.dev",
  "worktree_claims_dir": "~/.cache/worktree-claims"
}
```

### All Settings

| Env Variable | `config.json` Key | Default | Purpose |
|---|---|---|---|
| `MOBPOOL_CONFIG_DIR` | — | `~/.config/mobpool` | Base directory for config, pools, claims, and locks |
| `MOBPOOL_CONFIG_FILE` | — | `<config_dir>/config.json` | Path to local JSON config file |
| `MOBPOOL_IOS_CAP` | `ios_cap` | `2` | Max concurrently booted iOS simulators |
| `MOBPOOL_ANDROID_CAP` | `android_cap` | `1` | Max concurrently booted Android emulators |
| `MOBPOOL_TOTAL_CAP` | `total_cap` | `2` | Max concurrently booted virtual devices machine-wide |
| `MOBPOOL_MIN_FREE_PCT` | `min_free_pct` | `25` | Minimum macOS free memory % required before booting |
| `MOBPOOL_PRESSURE_BLOCK` | `pressure_block` | `warning` | macOS memory pressure at which nothing boots: `warning`, `critical` or `off` |
| `MOBPOOL_MIN_FREE_DISK_GB` | `min_free_disk_gb` | `4` | Free disk space in GB required before booting |
| `MOBPOOL_RESERVE_MEMORY_GB` | `reserve_memory_gb` | `0` (off) | Memory in GB that all devices together must leave free, by the estimates below |
| `MOBPOOL_IOS_DEVICE_GB` | `ios_device_gb` | `3` | Estimated memory of one simulator |
| `MOBPOOL_ANDROID_DEVICE_GB` | `android_device_gb` | `4` | Estimated memory of one emulator |
| `MOBPOOL_OWNER_CAP` | `owner_cap` | `0` (off) | Devices one session may hold at once |
| `MOBPOOL_CLAIM_TTL` | `default_ttl_sec` | `3600` | Default lease duration in seconds |
| `MOBPOOL_OWNER` | `owner_label` | workspace basename | Default owner label written into new leases |
| `MOBPOOL_ANDROID_FLAGS` | `android_flags` | `-no-audio -no-boot-anim -gpu host -no-snapshot-save` | Lightweight Android emulator boot flags |
| `MOBPOOL_IOS_SLIM_MODE` | `ios_slim_mode` | `on` | `auto` starts slimmed services when an app asks for them ([details](#asking-for-a-kind-of-device)) |
| `MOBPOOL_NOTIFY` | `notify` | `off` | `macos` shows a notification when a request waits long or memory is too low to boot |
| `MOBPOOL_NOTIFY_WEBHOOK` | `notify_webhook` | unset | URL that gets the same notices as JSON (`event`, `platform`, `text`; no owner or folder) |
| `MOBPOOL_NOTIFY_WAIT_MIN` | `notify_wait_min` | `5` | Minutes a request waits before a notice; each kind is sent at most once per 10 minutes |
| `SIMSLIM_EXCEPT` | `simslim_except` | `store,web` | `simslim` daemon categories kept enabled on iOS |
| `MOBPOOL_APP_ID` | `app_id` | unset | Bundle/package ID treated as an active owner while running |
| `MOBPOOL_WORKTREE_CLAIMS_DIR` | `worktree_claims_dir` | unset | Directory of `<device_id>/owner` external worktree claim files (also checks `RB_CLAIMS`) |
| `MOBPOOL_FORCE_RELEASE` | — | `0` | Set `1` to bypass non-self owner protection on `release` |
| `MOBPOOL_MAX_TTL` | `max_ttl_sec` | `43200` | Longest TTL a lease or renewal may get; more is cut to this |
| `MOBPOOL_SESSION` | — | detected | Session id written into new leases and the event log; [decides who holds a lease](#ownership--safety-model) |
| `MOBPOOL_EVENTS_FILE` | — | `<config_dir>/events.jsonl` | Append-only JSONL log of lease events (`boot_start`, `boot_fail`, `acquire`, `renew`, `renew_miss`, `release`, `expire`, `stale_seen`, `refused`) |
| `MOBPOOL_STALE_AFTER_MIN` | `stale_after_min` | `60` | Minutes a lease must have been expired before `mobpool stale` may call a device a candidate (and `acquire` may take it back) |
| `MOBPOOL_STARTS_AT_ONCE` | `starts_at_once` | `1` | Devices that may boot at the same time (1-4) |
| `MOBPOOL_IOS_BOOT_TIMEOUT` | `ios_boot_timeout_sec` | `120` | Seconds one iOS boot step may take (30-900) |
| `MOBPOOL_ANDROID_BOOT_TIMEOUT` | `android_boot_timeout_sec` | `120` | Seconds an Android boot may take (30-900) |

---

## Ownership & Safety Model

Before booting, selecting pool devices, or shutting anything down, `mobpool` resolves device ownership across four layers:

1. **`mobpool` TTL leases** (`~/.config/mobpool/claims/`) — Active leases with expiration timestamps and heartbeat renewal.
2. **External worktree claims** (`MOBPOOL_WORKTREE_CLAIMS_DIR` / `RB_CLAIMS`) — Respects devices claimed by build scripts or git worktrees.
3. **Legacy `sim-guard` / `agent-device` claims** — Seamlessly coexists with existing simulator guard setups.
4. **Running target app detection** (`MOBPOOL_APP_ID`) — Marks a booted device as owned if your dev app process is actively running on it.

Any device owned by another session is marked `[claimed:...]` in `audit`, skipped by `init` and `acquire`, and protected from `release` unless explicitly overridden with `--force` or `MOBPOOL_FORCE_RELEASE=1`.

A lease belongs to the session that took it. `mobpool` decides in this order:

1. **Session id.** `MOBPOOL_SESSION`, or else the id Claude Code, Codex or Pi gives its shell commands. The same id is always the same session, in any folder. Two different `MOBPOOL_SESSION` values are always different sessions. A detected id can change when a conversation is resumed, so it only blocks while the other session's own process is still running.
2. **`MOBPOOL_OWNER`.** The label of the lease, or of the session that took it.
3. **Workspace.** The folder that acquired the lease, or one inside it.

`renew`, `release` and `slim` from another session print `BLOCKED` and leave the lease untouched, so a dead session's lease still expires on time. `--force` overrides this; `MOBPOOL_FORCE_RELEASE` does so for `release` and `slim` only.

`renew` also refuses when the device is no longer running, and `audit` lists such leases; `release` it and acquire again.

---

## Project Structure

```text
mobpool/
├── .githooks/pre-commit         # Blocks commits that stage this machine's device IDs
├── bin/mobpool                  # Executable CLI entrypoint
├── pyproject.toml               # Python 3.10+ packaging (zero dependencies)
├── scripts/
│   └── check_no_device_ids.py   # Device-ID check the pre-commit hook runs
├── skill/SKILL.md               # Drop-in AI agent skill instructions
├── src/mobpool/
│   ├── cli.py                   # Unified CLI subcommands
│   ├── service.py               # Lifecycle/pool/audit logic behind the CLI
│   ├── config.py                # Env + local config.json loader
│   ├── claims.py                # TTL leases & external owner resolution
│   ├── lock.py                  # Atomic mkdir boot/state locks + stale recovery
│   ├── memory.py                # macOS memory_pressure check
│   ├── host.py                  # Memory pressure, disk floor, memory budget
│   ├── queue.py                 # Who waits for a device and who is next
│   ├── drain.py                 # Maintenance switch
│   ├── runner.py                # `mobpool run`
│   ├── selection.py             # OS, form and tag matching
│   ├── doctor.py                # `mobpool doctor`
│   ├── stats.py                 # `mobpool stats`
│   ├── notify.py                # Optional macOS notifications & webhook
│   ├── jsonfile.py              # Atomic JSON writes & pid check
│   ├── pool_store.py            # Pool persistence (~/.config/mobpool/pools.json)
│   ├── clones.py                # Registry and deletion rules for --clone-of copies
│   ├── events.py                # Append-only lease event log (events.jsonl)
│   ├── procs.py                 # Process table & recorded session ancestors
│   ├── stale.py                 # Stale device report
│   └── platforms/
│       ├── base.py              # PlatformAdapter interface
│       ├── ios.py               # xcrun simctl + simslim adapter
│       ├── android.py           # adb + emulator + optional avdslim adapter
│       └── avd_files.py         # Copying and deleting AVD files
└── tests/                       # Unit & CLI integration tests
```

## Development & Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v

# Once per clone: refuse commits that stage this Mac's simulator UDIDs, adb serials, or AVD names
git config core.hooksPath .githooks
```

The hook runs `scripts/check_no_device_ids.py`, which compares the paths and added lines you stage against `xcrun simctl list devices`, `adb devices`, and `emulator -list-avds` on your machine. Example IDs such as `A1B2C3D4-1111-4000-8000-000000000001` still pass, a missing tool is skipped, and `emulator-5554`-style serials are ignored because every machine shares them.
