---
name: mobpool
description: Guardrails and unified pool/lease manager for AI agents using iOS simulators and Android emulators. Use before booting, building to, running on, tapping through, or screenshotting any iOS simulator or Android emulator.
---

# mobpool

Use `mobpool` before booting or shutting down any iOS simulator or Android emulator, so parallel agent sessions do not melt the Mac or kill each other's devices.

## Golden rules

1. **Never boot directly** with `xcrun simctl boot`, raw `emulator -avd` or `maestro start-device`. Always go through `mobpool acquire --platform ios|android`.
2. **Always audit first** (`mobpool audit`) to see if you already own a booted device you can reuse.
3. **Never shut down `[claimed:...]` devices** owned by another session or worktree, and do not pass `--reuse-booted` unless the user says the running device is free.
4. **Renew long sessions** with `mobpool renew <id>` before the TTL expires (default 60m). Run it from the same session and workspace you acquired from; `BLOCKED` means another session holds that lease, so leave it alone. If it says the device is no longer running, `release` it and acquire again.
5. **Release when done** with `mobpool release <id>` (pass `--keep-apps` if you want installed apps preserved).
6. **Use Argent by default** for UI inspection and one-off checks against the `UDID` (iOS) or `emulator-XXXX` serial (Android) returned by `mobpool acquire`.
7. **Maestro is optional, only for existing or repeatable multi-step flows.** Pass `--device <id>` with exactly one ID you acquired to every `maestro` command that touches a device, and never use `--shards`, `--shard-all` or `--shard-split`. If `maestro` is missing or fails on the device or its OS/API level, switch back to Argent right away; do not install it or retry workarounds.
8. **Do not shut down a device just because `mobpool stale` calls it a candidate.** The report is a hint for a human. Do not run `mobpool stale --apply`, `mobpool drain` or `mobpool resume` unless the user asks for it.

## Commands

```bash
mobpool audit                                  # inspect booted devices, RAM/CPU, owners
mobpool preflight --platform ios               # check caps & Mac free memory
mobpool acquire --platform ios --owner <task>  # boot slim pool sim & record TTL lease
mobpool acquire --platform android --owner <task>
mobpool acquire --platform ios --owner <task> --wait 5m  # queue instead of failing when full
mobpool run --platform ios --wait 5m -- <command>  # one command: lease, renew, release automatically
mobpool renew <id> --ttl 3600                  # extend your own lease (heartbeat)
mobpool release <id>                           # clean apps, shut down, unclaim
mobpool owners                                 # list all claimed devices
mobpool stale                                  # read-only report of pool devices whose session died
mobpool slim <id> [--force]                    # apply slim profile (blocks foreign-owned devices without --force)
```

If the task needs a certain kind of device, add `--os <version>`, `--form phone|tablet|foldable` or `--tag <tag>` to `acquire` or `run`; `mobpool tag` lists the pool. `no_match` means the pool has none: tell the user, do not retry.

On iOS, add `--keep push` (or `photos`, `links`, ...) when the feature under test needs a service that slimming turns off.

If `mobpool` behaves oddly, run `mobpool doctor` and show the user what it finds; do not apply its fixes on your own.

If the user names a prepared device, lease a throwaway copy with `--clone-of <device>` on `acquire` or `run`; `release` deletes the copy. Never delete simulators or AVDs yourself.

Add `--json` to any command for one JSON object. Retry only when `retryable` is true; otherwise act on `code` or tell the user.

Optional, for replaying a flow on the one device you acquired:

```bash
maestro --device <id> test flow.yaml
```
