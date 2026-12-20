<div align="center">

# mobpool

**Unified iOS Simulator & Android Emulator Pool, TTL Lease, and Slimming Guardrails for AI Coding Agents**

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-2ea44f)](pyproject.toml)
[![Platforms](https://img.shields.io/badge/platforms-iOS%20%7C%20Android-0A84FF)](#dependencies)
[![OS](https://img.shields.io/badge/OS-macOS-000000?logo=apple&logoColor=white)](#dependencies)
[![Agent Skill](https://img.shields.io/badge/AI%20Agent-SKILL.md%20included-8A2BE2)](skill/SKILL.md)

*Stop parallel AI agents from melting your Mac or killing each other's simulators and emulators.*

<br/>

<img src="docs/assets/gui-overview.png" alt="mobpool unified web dashboard showing a running slim iOS simulator, an externally owned device locked from takeover, and ready Android emulators" width="820" />

<p><sub>Manage iOS simulators and Android emulators in one local dashboard — one-click slim start, live RAM and cap guardrails, TTL leases, and automatic protection for devices owned by other sessions.</sub></p>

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

### 2. Launch (Humans) or Register Skill (AI Agents)

**For humans — open the local web dashboard:**

```bash
mobpool gui
```

Opens `http://127.0.0.1:8765/`. On first run, click **Auto-pick best devices** (or run `mobpool init --platform all`), then click **Start iOS** or **Start Android**.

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

### Web Dashboard (`mobpool gui`)

<div align="center">
<img src="docs/assets/gui-demo.gif" alt="mobpool web dashboard demo: starting a slim iOS simulator, extending its lease with +1h, starting an Android emulator, and hitting the 2/2 concurrency cap guardrail" width="820" />
</div>

<p align="center"><sub>One-click <strong>Start iOS</strong> (slim boot + 1h TTL) → <strong>+1h</strong> lease renewal → <strong>Start Android</strong> with live progress → automatic <strong>2 / 2</strong> concurrency cap guardrail preventing Mac overload.</sub></p>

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

`mobpool` owns **device lifecycle** (pool selection, concurrency caps, host memory floor, atomic boot locks, TTL leases, and slim booting) and hands off **UI interaction** to your driver of choice (such as Argent, Maestro, Appium, `simctl`, or `adb`). The CLI that agents use stays lifecycle-only; the dashboard additionally lets humans see a running device's screen and, for Android emulators they reserved, click, drag, and type on it.

- **One CLI for iOS + Android** — Same `init`, `audit`, `preflight`, `acquire`, `renew`, `release`, `owners`, and `slim` workflow across both platforms.
- **Unified Local Web GUI (`mobpool gui`)** — Manage iOS simulators and Android emulators together in one browser dashboard (`127.0.0.1` loopback-only, CSRF/Origin/CSP protected, zero external dependencies).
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
        GUI["mobpool GUI<br/>Local Web Dashboard (127.0.0.1)"]
        SVC["Shared Service Layer<br/>(service.py)"]
        LOCK["Atomic Boot Lock<br/>(mkdir + stale PID recovery)"]
        GUARD["Caps & Memory Floor<br/>(IOS/ANDROID/TOTAL + memory_pressure)"]
        CLAIMS["Owner & TTL Lease Resolver<br/>(TTL leases · worktrees · sim-guard · live app)"]
        POOL["Pool Store<br/>(~/.config/mobpool/pools.json)"]

        CLI --> SVC
        GUI --> SVC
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
| **iOS** | **[AXe](https://github.com/cameroncooke/AXe)** (`axe`) | Optional | Lets the dashboard's screen viewer forward clicks, drags, keys and text to iOS simulators you reserved; and gives the viewer a live screen stream; without it they stay view-only at about one frame a second (`brew install cameroncooke/axe/axe`) |
| **Android** | **Android SDK `platform-tools`** (`adb`) | Required for Android | Maps AVDs to `emulator-XXXX` serials, waits for boot, cleans apps, shuts down |
| **Android** | **Android SDK `emulator`** + ≥1 AVD | Required for Android | Lists AVDs and boots emulators (`$ANDROID_HOME/emulator/emulator`) |
| **Android** | **`avdslim`** | Optional | Applies AVD slim profile; if absent, `mobpool` falls back to lightweight boot flags (`-no-audio -no-boot-anim -gpu host -no-snapshot-save`) |
| **UI Automation** | **Argent / Maestro / Appium** | Optional | Drives UI taps, typing, and screenshots against the booted `UDID` or `emulator-XXXX` |

---

## CLI Reference

| Command | Flags | Description |
|---|---|---|
| `mobpool init` | `--platform ios\|android\|all`, `--count N` | Picks unowned devices (preferring plain `iOS-X-Y` runtimes), applies slimming, and saves pool to `~/.config/mobpool/pools.json` |
| `mobpool audit` | `--platform ios\|android\|all`, `--json` | Lists booted devices, RAM/CPU usage, slim status, active owners, and Mac free memory % |
| `mobpool preflight` | `--platform ios\|android` | Runs audit and exits non-zero if platform cap, total cap, or Mac memory floor would be exceeded |
| `mobpool acquire` | `--platform ios\|android`, `--ttl SEC`, `--owner LABEL` | Atomically acquires lock, checks caps/memory, boots a free slim pool device, and writes a TTL lease |
| `mobpool renew <id>` | `--ttl SEC`, `--force` | Extends an active TTL lease (heartbeat) by UDID, AVD name, or `emulator-XXXX` serial; refuses leases owned by another session unless `--force` |
| `mobpool release <id>` | `--keep-apps`, `--force` | Refuses to kill non-self owned devices unless `--force`; cleans user apps, shuts down, and removes lease |
| `mobpool owners` | `--platform ios\|android\|all` | Lists all currently claimed devices and their resolved owner source |
| `mobpool stale` | `--platform ios\|android\|all`, `--json` | Read-only report of booted pool devices whose lease expired and whose recorded session processes are gone; never boots, shuts down or releases anything |
| `mobpool slim <id>` | `--platform ios\|android`, `--force` | Applies the slimming profile (`simslim on` / `avdslim on`); blocks non-self owned devices unless `--force` |
| `mobpool gui` | `--host HOST`, `--port PORT`, `--no-open` | Launches the unified local web dashboard (`127.0.0.1`, `localhost`, or `::1` only; default port `8765`) |

---

## Lease Event Log & Stale Report (`mobpool stale`)

A lease file only says "who owns this device right now"; when it expires the file is deleted and the history is gone. `mobpool` therefore appends every lease state change to `~/.config/mobpool/events.jsonl` (one JSON object per line, override with `MOBPOOL_EVENTS_FILE`):

| Event | Written when |
|---|---|
| `acquire` | A lease was written; records owner, workspace, TTL, expiry, `MOBPOOL_SESSION` and the ancestor process chain of the acquiring `mobpool` process |
| `renew` | A lease was extended |
| `renew_miss` | A renew was attempted but no active lease existed |
| `release` | A device was released (records whether `--force` was used) |
| `expire` | An expired lease file was deleted; carries the full deleted lease and the observation time |
| `stale_seen` | `mobpool stale` judged a device; records the verdict (`candidate` or `keep`) with its reason |

The `acquire` event stores the ancestor processes (pid, process start time, command) of the `mobpool` process, up to but not including `launchd`. A recorded pid only counts as alive when the pid *and* its start time match, so a reused pid is never mistaken for the original process.

A newly created event log is private (`0600`), because it names workspaces and processes. An existing log keeps the permissions it already has.

`mobpool stale` is a **read-only** report over the booted pool devices. It labels each device `candidate` or `keep`:

- `candidate` — the lease expired more than `MOBPOOL_STALE_AFTER_MIN` minutes ago, the recorded ancestor processes are all gone, and nobody owns the device (no app, no external claim).
- `keep` — with the reason: `no history`, `claim active`, `app running`, `owned by another session`, `released`, `no expiry record`, `lease not expired`, `no ancestor record`, or `ancestor alive`.

Only the most recent lease of a device counts, the events from its last `acquire` on. A lease that was `release`d on purpose leaves no open lease to expire, so such a device stays `keep` (`released`) even when it was booted again outside mobpool afterwards.

The `ancestor alive` reason names the processes that are still alive (`ancestor alive (2/5: OpenMausBot Helper, OpenMausBot)`); the same list is in the `ancestors_alive_commands` field of `--json` and of the `stale_seen` event.

```bash
mobpool stale                    # human readable report
mobpool stale --platform ios     # one platform only
mobpool stale --json             # machine readable report
```

The command never boots, shuts down, releases or re-claims a device, and it changes nothing about how `acquire` behaves. Deciding to shut a candidate down stays a deliberate, human step.

---

## Unified Local Web GUI (`mobpool gui`)

Manage iOS simulators and Android emulators from one local browser dashboard instead of switching between Xcode Devices and Android Studio Device Manager. Because it runs on Python's standard library, there are no extra dependencies and no macOS code-signing or Apple Developer account requirements.

### Launch

```bash
# Start on http://127.0.0.1:8765/ and open in your default browser
mobpool gui

# Bind an automatic free port and print the URL without opening a browser
mobpool gui --port 0 --no-open

# Use a custom loopback host/port (only 127.0.0.1, localhost, or ::1 are allowed)
mobpool gui --host localhost --port 9000
```

Press `Ctrl+C` in the terminal to stop the local server.

### Dashboard Workflow

- **At-a-glance status & one-click start**: The top bar shows running slots and macOS free RAM (`0 / 2 running · 64% RAM free`) and auto-refreshes every 8 seconds while the tab is visible. Click **Start iOS** or **Start Android** to boot the next available slim device from your **Quick-start** list.
- **Running**: Always pinned at the top with plain status (`Yours · 52m left`, `In use by <owner>`, or `Started outside mobpool`), RAM usage, one-click ID copy, **View screen** (a live look at the device: iOS simulators with `axe` stream at up to 8 frames a second at half size, everything else is refreshed about once a second; hidden for devices another session is using. On a device you started from mobpool you can also click, drag, type ASCII text, and press keys: Back / Home / Recents / Delete / Enter on Android emulators, Home / Delete / Enter on iOS simulators. iOS control needs the optional `axe` CLI and types US key positions, so keep the simulator keyboard on English; iOS may auto-replace quotes and dashes. Clicks made in quick succession are sent in order, and a drag is replayed on the device after you release the mouse, in at most 0.8s. A running device with no reservation (started outside mobpool, or its reservation ran out) is view-only until you press **Control** in the viewer: after a confirmation it is reserved for you without a restart, and from then on **Stop & clean** treats it as yours. Devices another session reserved or is running the configured app on cannot be taken this way, and if the last reservation ran out while its session still looks alive you are asked once more. iOS simulators without `axe` stay view-only), **+1h** (adds one hour to your reservation), **Stop & clean** (or **Force stop** with confirmation if used by another session), and a `⋯` menu for **Stop (keep apps)**, **Optimize RAM (Slim)**, or pinning.
- **Quick-start**: Lists your pinned pool devices with simple `All / iOS / Android` tabs and a single **Start** button per device (disabled when another session owns the device or when caps/memory limits are reached). When no pool is configured yet, click **Auto-pick best devices**.
- **Other installed devices**: Collapsed by default so unused simulators stay out of the way. Expand or type in **Search devices...** to **Start** any installed device directly (with slim setup applied automatically) or **Pin** it to Quick-start.
- **No settings screen**: Devices you start are labeled `mobpool-gui` (or your configured owner) and reserved for the configured default TTL. **Recent activity** appears at the bottom only after you run an action.

### Guardrails & Localhost Security

- **Same guardrails as the CLI**: Every action goes through the shared `service.py` layer, enforcing atomic boot locks, concurrency caps, the macOS free-memory floor, and ownership checks. Foreign-owned devices (whether running or shut down) cannot be pinned or slimmed without explicit confirmation, and pinning an already-booted device never triggers a forced reboot.
- **Loopback-only & CSRF-protected**: Refuses non-loopback `--host` values, sends a strict CSP header, and validates `Host`, `Origin`, `Sec-Fetch-Site`, and a per-session `X-Mobpool-Token` header on every mutating request. Screen frames (`GET /api/screen`) require the same per-session token, are refused for devices leased by another session, and run at most one capture per device at a time without taking the boot lock. While a viewer is open on an iOS simulator, the dashboard keeps one `axe stream-video` process (frames) and one `axe serve` process (touches and keys) for it: at most two streams at once, the lease is still checked on every frame and every input, and both processes stop a few seconds after the viewer closes, when the device is released, and when the dashboard exits. If either cannot start or stops answering, the viewer falls back to screenshots and one `axe` run per input. Input (`POST /api/input`) goes through the full mutating-request checks and is accepted only for a running device this dashboard currently leases; text is limited to printable ASCII, is quoted before it reaches `adb shell` on Android, and is passed to `axe` on standard input (never as an argument) on iOS.

### macOS App (`Mobpool.app`, optional)

`Mobpool.app` hosts the same dashboard in a native window and bundles the CLI as a zipapp. No Python runtime is bundled: a Python 3.10+ interpreter is discovered at launch, and the app is ad-hoc signed (not notarized) for the host architecture (Apple Silicon).

```bash
# Build dist/mobpool.app on macOS
python3 scripts/build_macos_app.py
open dist/mobpool.app

# A copy downloaded from CI artifacts carries a Gatekeeper quarantine flag; clear it once:
xattr -dr com.apple.quarantine dist/mobpool.app

# Optional: put the bundled CLI on PATH for agents/scripts.
# This links the CLI wrapper, never the GUI binary: bare `mobpool` still means `audit`.
ln -sf "$PWD/dist/mobpool.app/Contents/Resources/bin/mobpool" ~/.local/bin/mobpool
```

- **Python discovery**: `MOBPOOL_PYTHON` override, then Homebrew (`/opt/homebrew/bin/python3`, `/usr/local/bin/python3`), the python.org framework, then `PATH`; `/usr/bin/python3` is last and only accepted when it reports 3.10+. With no qualifying interpreter the app shows an alert with install guidance instead of failing silently.
- **Lifetime**: quitting the app — even force-quit — stops the bundled GUI server, so no orphan server process is left behind.
- **CI**: `.github/workflows/macos-app.yml` builds the app for every PR and `main` push, smoke-tests the CLI wrapper and GUI server (HTTP response, `SIGTERM` shutdown, stdin-EOF shutdown), and uploads `mobpool-macos.zip` as a workflow artifact.
- **Releases**: pushing a version tag that matches `pyproject.toml` (e.g. `v0.1.0` for version `0.1.0`) runs `.github/workflows/macos-release.yml`, which rebuilds and smoke-tests the app and attaches `mobpool-macos-<tag>.zip` to a GitHub Release. Notarization is still out of scope: downloaded copies are ad-hoc signed and need the quarantine removal above.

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
| `MOBPOOL_CLAIM_TTL` | `default_ttl_sec` | `3600` | Default lease duration in seconds |
| `MOBPOOL_OWNER` | `owner_label` | workspace basename | Default owner label written into new leases |
| `MOBPOOL_ANDROID_FLAGS` | `android_flags` | `-no-audio -no-boot-anim -gpu host -no-snapshot-save` | Lightweight Android emulator boot flags |
| `SIMSLIM_EXCEPT` | `simslim_except` | `store,web` | `simslim` daemon categories kept enabled on iOS |
| `MOBPOOL_APP_ID` | `app_id` | unset | Bundle/package ID treated as an active owner while running |
| `MOBPOOL_WORKTREE_CLAIMS_DIR` | `worktree_claims_dir` | unset | Directory of `<device_id>/owner` external worktree claim files (also checks `RB_CLAIMS`) |
| `MOBPOOL_FORCE_RELEASE` | — | `0` | Set `1` to bypass non-self owner protection on `release` |
| `MOBPOOL_SESSION` | — | unset | Optional session label written into new leases and the event log |
| `MOBPOOL_EVENTS_FILE` | — | `<config_dir>/events.jsonl` | Append-only JSONL log of lease events (`acquire`, `renew`, `renew_miss`, `release`, `expire`, `stale_seen`) |
| `MOBPOOL_STALE_AFTER_MIN` | `stale_after_min` | `60` | Minutes a lease must have been expired before `mobpool stale` may call a device a candidate |

---

## Ownership & Safety Model

Before booting, selecting pool devices, or shutting anything down, `mobpool` resolves device ownership across four layers:

1. **`mobpool` TTL leases** (`~/.config/mobpool/claims/`) — Active leases with expiration timestamps and heartbeat renewal.
2. **External worktree claims** (`MOBPOOL_WORKTREE_CLAIMS_DIR` / `RB_CLAIMS`) — Respects devices claimed by build scripts or git worktrees.
3. **Legacy `sim-guard` / `agent-device` claims** — Seamlessly coexists with existing simulator guard setups.
4. **Running target app detection** (`MOBPOOL_APP_ID`) — Marks a booted device as owned if your dev app process is actively running on it.

Any device owned by another session is marked `[claimed:...]` in `audit`, skipped by `init` and `acquire`, and protected from `release` unless explicitly overridden with `--force` or `MOBPOOL_FORCE_RELEASE=1`.

A lease can only be renewed by the session that holds it: the same `MOBPOOL_OWNER`, or the workspace that acquired it (or a folder inside it). Renewing someone else's lease prints `BLOCKED` and leaves it untouched, so a dead session's lease still expires on time. `renew --force` overrides this; `MOBPOOL_FORCE_RELEASE` does not.

---

## Project Structure

```text
mobpool/
├── .githooks/pre-commit         # Blocks commits that stage this machine's device IDs
├── bin/mobpool                  # Executable CLI entrypoint
├── docs/assets/                 # README dashboard screenshot & demo GIF
├── macos/
│   ├── MobpoolApp.swift         # GUI app shell (AppKit + WKWebView)
│   └── mobpool-cli.sh           # Bundled CLI wrapper (copied into the .app)
├── pyproject.toml               # Python 3.10+ packaging (zero dependencies)
├── scripts/
│   ├── build_macos_app.py       # Builds dist/mobpool.app (zipapp + swiftc + ad-hoc sign)
│   ├── smoke_macos_app.sh       # Bundle/CLI/GUI smoke test shared by CI workflows
│   └── check_no_device_ids.py   # Device-ID check the pre-commit hook runs
├── skill/SKILL.md               # Drop-in AI agent skill instructions
├── src/mobpool/
│   ├── cli.py                   # Unified CLI subcommands
│   ├── service.py               # Shared CLI & GUI lifecycle/pool/audit logic
│   ├── gui.py                   # Localhost-only HTTP server & async job controller
│   ├── gui_assets.py            # Embedded HTML/CSS/JS dashboard assets
│   ├── config.py                # Env + local config.json loader
│   ├── claims.py                # TTL leases & external owner resolution
│   ├── lock.py                  # Atomic mkdir boot/state locks + stale recovery
│   ├── memory.py                # macOS memory_pressure check
│   ├── pool_store.py            # Pool persistence (~/.config/mobpool/pools.json)
│   └── platforms/
│       ├── base.py              # PlatformAdapter interface
│       ├── ios.py               # xcrun simctl + simslim adapter
│       └── android.py           # adb + emulator + optional avdslim adapter
└── tests/                       # Unit & CLI integration tests
```

## Development & Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v

# Once per clone: refuse commits that stage this Mac's simulator UDIDs, adb serials, or AVD names
git config core.hooksPath .githooks
```

The hook runs `scripts/check_no_device_ids.py`, which compares the paths and added lines you stage against `xcrun simctl list devices`, `adb devices`, and `emulator -list-avds` on your machine. Example IDs such as `A1B2C3D4-1111-4000-8000-000000000001` still pass, a missing tool is skipped, and `emulator-5554`-style serials are ignored because every machine shares them.
