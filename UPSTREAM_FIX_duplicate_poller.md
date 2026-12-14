# Upstream fix proposal: duplicate platform poller for a multiplexed profile

> **RESOLUTION (plugin-first):** the load-bearing fix now lives in THIS plugin,
> shipped in v1.1.0 — a machine-wide single-poller flock keyed by the Status
> account keyUID (`adapter.py::acquire_poller_lock`, taken first thing in
> `connect()`; a loser fails fast as a non-retryable fatal and never touches
> the backend). That makes a duplicate poller impossible regardless of config
> timing or rescan behavior, so core fixes A/B below are downgraded to
> *optional generic hardening* — worth filing for OTHER platform plugins that
> share a bot identity, not required for Status. Fix C remains analysis only;
> the lock supersedes it as the backstop. Regression test:
> `test_poller_lock.py`.

Target repos:
- **hermes-agent core** (`gateway/`): https://github.com/NousResearch/hermes-agent — official Hermes upstream (fixes A, B, D).
- **status plugin** (this repo, `plugins/status/`): https://github.com/jelly-claw/hermes-plugin-status — fixes C + plugin-side test.
Local install verified at core commit `ae2a81ccc0`, gateway code_version 0.23.2.
Version context: Hermes gateway 0.23.2 (`code_sha ae2a81cc…`), `multiplex_profiles: true`,
status plugin with per-group agent profiles (status-backend on 127.0.0.1:21405).

## Incident summary

A multiplexed profile got its **own platform adapter** for a platform the default
profile already owns, and it ran for 3 days before anyone noticed. Every inbound
message was dispatched twice (~8 ms apart, two adapter instances); one copy was
rejected at ingress (`Unauthorized user` warning per message), the other answered.
Both adapters also kept a WebSocket to the backend's `/signals` endpoint, which
apparently tolerates only one client well — both reconnects synchronized every
~50 s (constant connect/close churn).

Timeline (from `logs/gateway.log`, Dec 11):

```
13:44:56.139  hermes_plugins.status__home_<hash>.adapter: WebSocket connecting   ← 2nd adapter starting
13:44:56.147  ✓ status connected (profile: belly-the-librarian)                  ← multiplex starts it
13:44:56.147  [MULTIPLEX] Now serving profile 'belly-the-librarian' (1 adapter(s) connected)
13:44:56.166  group_agents: created group agent profile 'belly-the-librarian'    ← plugin safeguard runs AFTER
13:44:56.168  group_agents: config.yaml profile_routes: … -> belly-the-librarian
13:45:19.628  [MULTIPLEX] Re-scanned profile … after config/.env change (0 adapter(s) connected)
              ← rescan saw the corrected config but stopped nothing
```

## Root causes — two independent gaps

### Gap 1: serve-vs-safeguard ordering race (plugin + reconcile watcher)

The plugin creates a group-agent profile lazily on the group's first triggered
turn (`group_agents.ensure_profile_dir()`):

1. `create_profile(clone_config=True)` — clones the default profile's config.yaml
   (no `platforms.status.enabled: false` in it) → **the profile dir is now visible
   to the reconcile watcher**.
2. `_disable_status_platform()` appends the disable block — milliseconds later.

The watcher fires on step 1, loads the intermediate config, and the plugin-platform
env sweep auto-enables status (`STATUS_KEY_UID`/`STATUS_PASSWORD`/`STATUS_DATA_DIR`
are in scope, `check_fn()` passes) → second adapter connects. The guard in
`config_env._enable_plugin_platform` ("never re-enable a platform the user
explicitly disabled", `_enabled_explicit` marker) can't help: at load time there
was no explicit disable anywhere yet.

### Gap 2: rescan is additive-only (core)

`GatewayRunner._start_one_profile_adapters()` (gateway/run_adapters.py ~L1296)
skips platforms whose loaded config says `enabled: false`:

```python
for platform, platform_config in profile_cfg.platforms.items():
    if not platform_config.enabled:
        continue
```

…but nothing in the rescan path ever **stops** an adapter already live in
`_profile_adapters[profile]` for a platform that has since become disabled (or
vanished from the config). A wrongly-started adapter therefore runs until the
next full gateway restart. The 13:45:19 rescan above is exactly this: config
change observed, live duplicate adapter untouched.

Secondary: the same-token duplicate-poll refusal (`_claim_secondary_platform`,
"refuse a duplicate poll or bind") did not fire because status presents no token —
its bot identity is the account pubkey, which is identical for both adapters by
construction. The claim keying had nothing to compare.

## Proposed fixes

### A. Core — rescan tears down now-disabled profile adapters (the self-healing fix)

In the profile rescan path (`_apply_profile_changes` →
`_start_one_profile_adapters`, or a small pass right after `profile_cfg` is
loaded), diff live vs. wanted and stop the surplus:

```python
# after profile_cfg is loaded in _start_one_profile_adapters (or in its caller):
live = self._profile_adapters.setdefault(profile_name, {})
for platform in list(live):
    cfg = profile_cfg.platforms.get(platform)
    if cfg is None or not cfg.enabled:
        adapter = live.pop(platform)
        logger.info("✗ %s stopped (profile: %s) — disabled in this profile's config",
                    platform.value, profile_name)
        await self._safe_adapter_disconnect(adapter, platform)
        self._release_secondary_claims(profile_name, platform, owner)  # run_adapters_recovery.py
        self._disown_secondary_platform(profile_name, platform)
        self._drop_stale_platform_verdicts(profile_name)
```

Same treatment for platforms that disappeared from the profile's config entirely.
This makes any config correction — including the plugin's late disable append —
take effect on the next reconcile scan (seconds), instead of "whenever someone
restores the gateway".

### B. Core — key the duplicate-poll refusal on bot identity, not tokens

Let platform adapters expose an optional `bot_identity` (account pubkey for
status, bot id for telegram/discord, phone for whatsapp…). When a second adapter
in the same gateway resolves the same identity on the same platform:

- default: refuse to build/connect it and log a loud, actionable warning
  ("profile X would poll <platform> as the same bot <id> that profile Y already
  polls — set <opt-in> if this is a deliberate shared-inbox");
- opt-in flag for legitimate shared-inbox setups.

This is the invariant that actually protects the user: "one bot identity, one
poller, one gateway" — independent of config timing, plugin bugs, or races.
It would have prevented this incident outright.

### C. Plugin — never expose a servable intermediate profile state

In `group_agents.ensure_profile_dir()`, make the disable block part of the
profile's *initial* materialization rather than a post-clone append:

- preferred: pass a config-transform to `create_profile()` (if the core API grows
  one), or write the cloned config.yaml with the `platforms.status.enabled: false`
  block in the same pass that creates the dir, before returning;
- and only after the dir + config are final, record the chat→profile mapping
  (`record_mapping`) / persist `profile_routes`. Note the reconcile watcher also
  self-ticks on an interval and can be triggered by other events (the initial
  serve here arrived via control-socket), so deferring the record narrows the
  window but does not close it — the atomic materialization half of this fix is
  the load-bearing one; A remains the backstop either way.

With A in place this race becomes a seconds-long window that self-heals; with C
as well it closes entirely.

### D. Regression test

Simulate the incident: create a profile dir with a cloned config (status
env-enabled), let the reconcile serve it, then append
`platforms: {status: {enabled: false}}` and trigger a rescan.

Assert:

1. exactly one status adapter polls the shared backend at any time;
2. after the rescan, the profile's adapter is stopped (and a "stopped —
   disabled" line is logged);
3. with two adapters forced live (race replay), the `bot_identity` refusal (B)
   blocks the second connect.

## Impact notes (why this matters)

- Duplicate dispatch = duplicate gateway admissions per user message; on the
  DM path both copies ran full agent turns in two different sessions
  (double model cost, double replies) until routing settled.
- The surviving "Unauthorized user" warning per group message is noise that
  masks real auth problems.
- Two `/signals` clients on a single-client backend produce a permanent
  reconnect churn (observed ~50 s cadence for days) — wasted battery/network
  and delayed inbound delivery whenever the Wrong adapter held the socket.

## Local workaround until upstream ships

`platforms.status.enabled: false` is already persisted in the affected profile's
config.yaml; a gateway restart (`hermes gateway restart` — from outside the
gateway process) starts the profile with the platform disabled and the duplicate
poller never comes back. After restart, verify: one `✓ status connected` line
only (no `(profile: …)` variant), no dual `WebSocket connecting` churn, and no
per-message `Unauthorized user` warnings.
