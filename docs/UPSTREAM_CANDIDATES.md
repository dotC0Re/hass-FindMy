# Upstream and fork candidates

Code in malmeloo/hass-FindMy, malmeloo/FindMy.py, malmeloo/Anisette.py and their forks that this
fork could adopt after a review. This is an inventory only: nothing listed here has been
implemented, tested against Apple or reviewed line by line. A weekly check adds new findings;
what we already fixed is in [STATUS.md](STATUS.md).

Last checked: 2026-12-27 (forks read in depth on 2026-12-23). Upstream state then: `findmy` 0.10.2 and `anisette` 1.2.4 are the latest
releases, upstream `main` of hass-FindMy is at `b2e6785` (2026-10-03), the merge base of this fork.

## Recommendation (2026-12-23)

Result of reading the diffs of every fork that is ahead of upstream, checked against our code. It
orders the candidates below by what we should take; ranks marked "done" are implemented. Effort: S under a day,
M a few days with tests. All forks are GPL-3.0 like this repo; name the author in the commit
("based on <fork>@<sha>") and rewrite instead of copying, since the code bases differ a lot.

**Take, in this order** (local Bluetooth first, as agreed)

| Rank | What | Size | Why |
|---|---|---|---|
| 1 | README "Setting up" (N2) | S, docs, **done 2026-12-23** | Our text says an account and a tracker are required, which the one real installation (four AirTags, no account) contradicts; it also lacks the restart after install and where to get keys. |
| 2 | Presence only from chosen Bluetooth proxies (N9, `martinhoess@cef8364`, `2e8025c`) | M, **done 2026-12-23** (not yet verified on the real installation; the tracker is not gated) | Fits the evening presence check: a proxy outside the home must not count as present. Read in full. Our version has to gate `_mark_seen` for live and restored observations and make `_read_history` source-aware; additive option, no migration, no entity id changes. Tests for presence and options flow. Show the active sources somewhere, since an offline chosen proxy otherwise fails silently. |
| 3 | First Apple fetch only after Home Assistant has started (N4 part 1, #80 `amiel-35@016f80a`) | S, **done 2026-12-23** | `schedule_refresh` was a plain `call_later`, and the first entity could start the schedule within a second; both wait now. Do not defer the local candidate build (part 2): our derivation is paced and presence should recover early after a restart; measure on the real installation first. |
| 4 | Distinct error for Apple refusing with 429 or 5xx (A7, idea of wanderdev0 `3c2b492`, `bcb0787`) | S, **done 2026-12-24** (status read from the error text instead of a subclass, so that the default backend is covered too) | Before, a refused 2FA submit ended as "2fa_invalid" and told the user the code was wrong (`config_flow.py:1379`), and a refused GSA request was a generic protocol error. A small `UnhandledProtocolError` subclass with the status, raised from our `_gsa_request` and a 2FA override, and a form error "wait, do not retype". No automatic retry (wasted codes and devices), no Retry-After parsing (nobody saw Apple send it). |
| 5 | Secondary-key alignment overshoot (N1, FindMy.py#275) | M, **done 2026-12-24** (own solution in `SearchWindow`, see STATUS.md) | `SearchWindow.update_alignment` had the same flaw; a user reports two tags without a location for a week. Matters once an account fetches. Reimplement rather than wait if upstream stays silent. |
| 6 | `localizedError` and `description` of the mobileme answer treated as a failure and shown (wanderdev0 `02d6d60`) | S, **done 2026-12-24** | Our `_login_mobileme` read only the status fields, and the form did not show them. Skip the terms-of-service flow of that fork: untested by its author. |
| 7 | Name the app in the sign-in requests, and form errors of their own for -20970 and -29004 (A12) | S, **done 2026-12-27** | Since 2026-12-25 Apple is reported to reject every sign-in that names no app, before the password is checked. |

**Decide first**

- `account.json` import (A8, `GlintsCraft@7d8e0de`, read in full): worth it only when a session from elsewhere keeps fetching with our stack, which is unverified. Must be rewritten: drop the password before the account object exists, upload through our redaction (their debug line logs the upload id), our restore path. Not before sign-in works.
- Pause switches per account or device (N3, `GlintsCraft@dffe564`): little value next to R1 and `budget.py`; adds two entity families to the contract test.
- Position smoothing (N10, `coxtor@c463e2b`): only as an extra, disabled-by-default entity, and it needs several stored reports (`last_reports.py`, compare N7 and S6).
- `devices.json` parser for OpenHaystack tags (N11, `coxtor@c3d5831`): small if done as a converter to our existing pre-generated rolling accessory; skip their aggregate type and the bulk flow.
- Reports as an attribute (N7) and the advertised key tail (N8): privacy decision first.
- `get_2fa_methods` guard: if the SMS method listing fails while trusted-device 2FA is available, offer only the trusted device. About 10 lines; do it only when someone reports a 403 there.
- `X-Apple-I-MD-M` on Grand Slam requests (A2): on hold at the owner's request; first thing to try on an HTTP 503 during sign-in.

**Watch**

- Resync answers (hsc 434, ec -22421, "Anisette Resync Required", `os-findmy-e` EVIDENCE.md): we have no handling; the cause there was a frozen clock. Unverified whether our emulator reads the real clock.
- OpenTagViewer#236: an accepted 2FA code followed by 2FA again; our flow would show "2fa_invalid". tellok/ha-apple-find#24 reports the same (2026-12-25), unsolved.
- A configurable HTTP timeout: widen the two sessions in `experimental_macos.py` (5 s) to about 15 s only if someone reports timeouts; keep the provisioning timeout, a retry there registers another device.
- Upstream releases of the macOS backend, `apple-auth` (A11), `anisette-native` (A10).

**Skip**

- Everything already covered (see below), `coxtor` firmware sensors, automation events and the one-tracker-per-tag rewrite (it would change pinned entity ids and attributes), `lonsdaleite` local-presence branches (earlier drafts of merged upstream PRs #56 to #58), `mk-maddin` and `declan-ruediger` (nothing beyond what we cover), the iCloud keychain import (declined, FindMy.py#173).
- Sign-in fixes of the FindMy.py forks: every one is already in `experimental_macos.py` (akd client info, hsc 409, uid/devid sync, provider headers, unpooled Grand Slam, missing token). Nothing there that our backend still lacks except the items in the first table.

## Sign-in (see STATUS.md, "Open")

The only fix reported to work (several users, Home Assistant on x86_64 including HAOS, from
2026-11-05) is the macOS ADI backend. On 2026-11-30 the maintainer wrote in
malmeloo/hass-FindMy#82 that the problem is fixable and an update will follow; he does not want to
distribute the Apple binary himself (malmeloo/FindMy.py#278).

| # | What | Source | Notes |
|---|---|---|---|
| A1 | macOS ADI backend: Apple's macOS `adid` runs under Unicorn instead of the Android libraries, with a coherent Mac identity | malmeloo/FindMy.py#279 (`sacca97/FindMy.py@f2d24c8`), malmeloo/Anisette.py#6 (`627c9c6`, built on the unreleased Anisette v2), emulator `sacca97/os-findmy-e@d4d2a83`; packaged by `godric/Anisette.py@5cd3555` and `godric/hass-FindMy@4a4cb30`; adapted in PR dotC0Re/hass-FindMy#2 and **taken over on 2026-12-06** (see below) | Needs the x86_64 slice of `adid` from macOS 26.7.1 (25G241), SHA-256 `4b6b320f…5dae1`; the macOS 27 one does not work. The binary cannot be shipped; do not use the third-party copies linked in the PRs. The emulator is GPL-2.0-only: not to be vendored, only a separate requirement. Anisette v2 stores its state as JSON, not the v1 tar blob, so existing accounts have to stay on v1 next to it. #279 refuses `libs_path` with the new API (`config_flow.py`, `anisette_libs.py`). Unicorn on ARM is unmeasured. Preferred path: wait for a release. 2026-12-22: a SideStore user (issue #1745) reports that Apple's edge rejects the client info `macOS;` with 503 and that a current identity helps: `<MacBookPro17,1> <Mac OS X;27.2.1;26B131> <com.apple.AuthKit/1 (com.apple.akd/1.0)>` with `akd/1.0 CFNetwork/3896.200.61 Darwin/27.2.0` (fork `nfrhnh/sidestore-oda-fix@9503911`, Swift, not verified on a device). Our macOS backend sends `<MacBookPro16,2> <Mac OS X;26.0;25A354>` for new identities (`experimental_macos.py`, spelling following SideStore#1745), so the spelling matches but the OS version and build are older than the one reported now. 2026-12-27: contradicted since. nab138/iloader#1648 and SideInstaller got -29004 with exactly `27.2.1;26B131`, isideload 1.0.1 still sends it; no value is clearly right. 2026-12-23: maelp reports a fresh sign-in with 2FA with the pinned commits, before Apple's change of 2026-12-25. |
| A2 | Send `X-Apple-I-MD-M` as an HTTP header on Grand Slam requests (some setups get HTTP 503 without it) | comment by borrowcheckmate on FindMy.py#279, 2026-11-29; in a branch since 2026-12-18: `bebesnake101/hass-FindMy@b63aeda`, a fork of this fork | One line in `_gsa_request`; only with A1. Checked 2026-12-19: our `_gsa_request` in `experimental_macos.py` does not send it. 2026-12-26: juju35/ha-findmy#26 sends it too, unconfirmed. |
| A3 | No pooled connections to `gsa.apple.com` (Apple answers a pooled `complete` with 429) | #279, `malagoli/FindMy.py@ad81683`, PR dotC0Re#2 | Taken over with A1 (separate GSA session that closes its connections). |
| A4 | Treat `hsc=409` without `au` as a 2FA challenge; FindMy 0.10.2 otherwise skips 2FA and mobileme fails with status 1 | #279, `malagoli/FindMy.py@7210d7f`, wanderdev0 (formerly parawanderer) `0bb62c5` | Taken over with A1 for macOS accounts (override of `_gsa_request`); other accounts still skip 2FA here. |
| A5 | Keep Apple's `ec` and the SRP step of a Grand Slam refusal, so the form can tell an identity refusal at `init` from a wrong password at `complete` | wanderdev0 `00fd962`, malagoli | Partly covered: `em` is shown, the `ec` of a provisioning failure too. |
| A6 | Pass the identity headers of a remote Mac-based Anisette server through to Apple (LU, device id, serial, RINFO, client info) and sync uid/devid from them | `malagoli/FindMy.py@ad81683` (0.10.2.post3), integration side `Uckermark/hass-FindMy@21bacd7` | Would make the remote-URL path work without a local Apple binary; unconfirmed by others, and the server sees the identity. Needs subclassing private library parts or a git dependency. 2026-12-13: `Uckermark/hass-FindMy` is no longer reachable (404). 2026-12-22: a reachable take is juju35/ha-findmy#21 (`anisette_server.py`, MIT, about 130 lines, an integration of its own, written with AI help), unconfirmed against Apple. |
| A7 | Recognise Apple refusals (5xx, 429, Retry-After) and make the HTTP timeout (5 s) configurable | wanderdev0 `3c2b492`, `bcb0787`, `23a9b8d` | Idea only. Also xtool-org/xtool#535: retry 502/503/504 with fresh Anisette data per attempt and fall back across Mac Anisette servers (only the description read). |
| A8 | Import a signed-in FindMy.py `account.json` in the config flow | `GlintsCraft/hass-FindMy@7d8e0de` (branch `import-account-json`) | Lets a user sign in where it works and bring the session over, without registering another device. The file contains the password (strip it, S1) and must go through `redaction.py`. Whether a session made with a macOS identity keeps fetching with the released library is unverified. About 60 lines plus tests. `coxtor/hass-FindMy@bda2715` (branch `feature/account-import`, 2026-07-08) is another take on the same idea: import an account from an existing session JSON. Title only. |
| A9 | Windows ADI instead of the macOS one: `CoreADI64.dll` from iCloud for Windows under Wine, with a Windows client info | report by dragosol on Dadoum/anisette-v3-server#62 and #61 | Idea only, an alternative to A1: no Python code, needs an Apple binary and Wine. Only Grand Slam is reported to pass; no fetch with it is known to us. 2026-12-08: dragosol found that `gsd.apple.com` instead of `gsa.apple.com` is a plain 403 in every combination, and that the `CoreADI64.dll` route on `gsa` works; an unrelated Linux app (Pear Passwords) ships it, built on Dadoum's `apple-crates` (MPL). |
| A10 | A remote Anisette server that runs the macOS CoreADI natively (x86_64, without Unicorn) | `koftrciali/anisette-native` (2026-12-05) | Watch, do not adopt: GPL-2.0, the Docker image carries the Apple binary, largely AI-generated and unreviewed by its own README (only that was read). Would need A6 on our side. Up to `81fc7e1` (2026-12-11): offline 2FA code over CoreADI, session device type macOS or iPhone (commit titles only). |
| A11 | macOS, Windows and Android ADI reimplemented, without emulation and without an Apple binary | `apple-auth/apple-auth@e262cd6` (v0.1.5, MIT, C++20 with a Python ctypes API) | Watch, do not adopt: the origin of its ADI data tables and the legal position are unclear, no Linux wheels, no sign that it yields a `searchPartyToken`. Only README, the platforms section and the file tree read. v0.1.6 (2026-12-27) adds a native iOS ADI, said to fix -22410 after 2FA with iPhone identities (release text only). |
| A12 | Name the app in the GSA requests `init` and `complete` | FrizzleM/SideInstaller@02dea16 (measurements), xtool-org/xtool#567, nab138/isideload@476ca11, juju35/ha-findmy#28 | **Done here 2026-12-27** (`gsa.py`). Not adopted: retrying -29004 with up to 20 new identities (xtool#568, AltStore#1925), because each registers a device with Apple. |

PR dotC0Re/hass-FindMy#2 (+25k lines) bundles A1, A3, A4 with an iCloud Keychain import of about
20k vendored lines from wanderdev0/FindMy.py, which includes escrow and keychain enrolment that
write to the Apple account. Reviewed on 2026-12-05: the macOS part is careful (opt-in, lazy
emulator import, SHA-256 check of the binary, no migration of existing entries) and could be taken
once its manifest is fixed: key order (hassfest), no `httpx==0.28.1` pin, `macos-adi-emulator`
installed for every user, `protobuf` missing in `pyproject.toml`, and a link to a third-party copy
of the binary in its docs. The iCloud import was declined for this PR: no tests for its flow, a
device passcode entered in Home Assistant for an escrow recovery whose attempts Apple limits (the
cap of three resets with every flow), an option that skips sender signature checks, and another
emulated device on the remote path. The author was asked to split the PR; upstream tracks the
import in malmeloo/FindMy.py#173. The author then fixed the manifest points and made a failed
emulator install retryable, but kept the import and added a persistent local cap of three
recovery submissions per Apple account instead. On 2026-12-06 the macOS part (`06ac237`, the
macOS parts of `9e94e1a` and `6e49072`) was taken over without the import; see STATUS.md.

## Other candidates

| # | What | Source | Notes |
|---|---|---|---|
| N1 | A report under a secondary key aligns to the highest of up to ~192 indices, so the alignment ratchets up to two days ahead | malmeloo/FindMy.py#275 (`lonsdaleite:fix/secondary-key-alignment@e12be51`), related issue #273 | **Fixed here 2026-12-24.** Our `SearchWindow.update_alignment` kept the highest index as well, so the fetch path had the same overshoot; review A-8 only covers the local side. Reimplement there (align to the lowest index of one report's range) or wait for the merge. Medium, plus tests. Relevant once an account fetches. 2026-12-18: a user of #273 reports two third-party tags without a location for a week on 0.10.2 and says a simulation shows the PR fixes it. 2026-12-22: malmeloo/FindMy.py#291 reports a tracker that returns zero reports after a battery replacement, asking whether #112 or #273 explain it; compare review A-6 (a day of keys below the alignment) and A-8 for the local side. |
| N2 | README: restart after installing, and where to get device keys (OpenTagViewer, export-findmy, FindMy.py guide) | malmeloo/hass-FindMy#74 (`olliemaller@89079c3`) | Our "Setting up" section is still the old text. Adapt, do not copy (it names the upstream URL). Trivial. |
| N3 | Switches to pause Apple fetches per account or per device; the coordinator keeps the last data | `GlintsCraft/hass-FindMy@dffe564` (branch `fetch-switches`) | Fits tags that only need local Bluetooth, saves fetch budget, pauses a broken account. New platform: touches the entity contract test, `budget.py` and the schedule. Medium. |
| N4 | Defer the first fetch and the first key-candidate build until Home Assistant has started (`async_at_started`) | malmeloo/hass-FindMy#80 (`amiel-35@016f80a`), also in #81 | We start both during bootstrap (`coordinator.py:200`). Deferring only the fetch would keep local presence fast after a restart. Small. |
| N5 | AirTag 2nd generation: match the key bits in the last payload byte instead of masking them; battery from the DULT status byte | malmeloo/FindMy.py#287 (`petrows@7626141`) | DULT and near-owner are already handled in `local_bluetooth.py`. The first cuts false prefix matches by four; the second is uncertain by the author's own account. Ideas only. |
| N6 | Ring a tag over Bluetooth (button and service) | `myTselectionPublic/hass-FindMy@09b5d6e` (`ring.py`, `button.py`, tests), built on the unfinished malmeloo/FindMy.py#211 (branch `feat/accessory-communication`) | Experimental; depends on unreleased library work. 2026-12-12: the whole integration diff read (about 230 lines in `ring.py`, `button.py`, `services.py`, `services.yaml`, `storage.py`); it builds only on hooks we still have (`local_observations`, `signal_local_observation`, `build_device_info`, the `bluetooth` dependency) and connects through Home Assistant's Bluetooth stack, so active proxies work. Not taken yet: FindMy.py#211 is a draft with one WIP commit, unchanged since 2025-12-03; neither it nor the fork was tried on a tag; it uses the non-owner control point, which by the fork's own README may be refused while the owner's Apple devices are near, which is the usual case at home. Revisit when #211 moves or someone reports it ringing a tag. Small to take, tests included (not run). |
| N7 | Offer all reports of a fetch, for example as an attribute, not only the latest | malmeloo/hass-FindMy#83; the maintainer may add it | We keep only the latest report per device (`coordinator.py`). An idea, no code. Position history in attributes ends up in the recorder, which needs a decision first (compare S6). 2026-12-06: the maintainer says backfilling the recorder is impossible but likes a property on an entity that lets people build their own cards; the requester wants timestamp, latitude, longitude and accuracy of the last fetch (or last X hours). |
| N8 | Expose bytes 6.. of the advertised key of a local match as an attribute (`local_adv_key_tail`), so a phone app can recognise a separated tag without its MAC address | `marionebl/hass-FindMy@174cf0a` (branch `claude/local-adv-key`, a fork of upstream, not of this fork) | Three small hunks in `device_tracker.py` and `local_bluetooth.py` (`adv_key` on the observation). Careful before taking it: the tail of a rotating public key is an identifier for the tag's current period, and attributes reach the recorder, logs and backups, which is what S2, K-4 and the README on local presence try to avoid. Idea; needs a privacy decision first. |
| N9 | Option to take presence only from chosen Bluetooth proxies | `martinhoess/hass-FindMy@cef8364`, `2e8025c` (branch `mh`) | Useful for the evening presence check, where a proxy outside the home would count as present. Small to medium (`local_bluetooth.py`, `device_tracker.py`, options flow). Only part of the diff read. |
| N10 | Position smoothing: trimmed centroid over recent reports, window, radius and maximum age as per-device options; an adaptive variant that detects real movement | `coxtor/hass-FindMy@c463e2b`, `dce3d6c`, `a6f46c9`, `6f5e3ce` (branches `feature/position-smoothing`, `feat/custom-bits-v2`) | Could calm jumping trackers; would change what the tracker entity reports, which our contract test pins. Idea; commit titles only. |
| N11 | OpenHaystack rotating-key device type with bulk import (for custom tags) | `coxtor/hass-FindMy@c3d5831` (branch `feature/openhaystack-rotating`), `3b4da4f` | Titles only. The same fork also carries sensors for a custom tag firmware (motion, armed, freefall, temperature) and one tracker per tag; both are specific to that author's tags. |

## Already covered here

- Key caching, limited key search, paced derivation: hass-FindMy#69, mk-maddin, WarpPL#81 (ours: `key_cache.py`, R20, R21, M4/G6, checkpoints). FindMy.py#285 and #262 likewise.
- Re-authentication on the owning entry, fetch errors as `UpdateFailed`, skipping signed-out accounts, battery from local data: hass-FindMy#66, bachjessen, Naumsede (R1, R2, H2, K-6/A-10).
- "Next fetch" with several accounts (#64, R16); interval after removing an account (#77, R3); `delete_devices` rolling filter (#76, S3/R15); 2FA step and re-authentication checks (#75, R6/R7); `battery_level` (#73, M7).
- `OverflowError` from malformed payloads (declan-ruediger `e7d29e1`, `local_bluetooth.py`).
- Apple's answer in the sign-in error, missing `searchPartyToken` as an auth error (malagoli; STATUS "Done", R22).
- Not storing the password (DoonNadie; S1).
- A form error of its own when local provisioning answers without `ptm` (malmeloo/hass-FindMy#85); ours also shows Apple's status.
- Reserved bits in a nearby advertisement (malmeloo/FindMy.py#290; still open on 2026-12-12): we drop such a payload (`local_bluetooth.py:150`); once released, the library decodes it instead.

## Not adopted

- Matcher watchdog that rebuilds candidates after 30 minutes of unmatched advertisements (declan-ruediger `aec05ef`): fires on any Apple device nearby; H1, A-6 and A-8 cover the gaps it targets.
- Per-accessory key search window option (WarpPL#81 `cc0d8af`): configuration without a clear need next to R21 and the 90-day local reach.
- Manifests pinning git commits or wheel URLs (godric, Uckermark, malagoli, ikonst): belong to A1/A6, not adoptable as they are.
- Hardware security key 2FA (Olafejs, FindMy.py#267): needs a WebAuthn front end a config flow does not have.
- `yushizhuo/Anisette.py`: only adds a binary archive.
- README of `myTselectionPublic/hass-FindMy@6baf8e2`: links a third-party copy of the Apple binary for A1. The fork's `ac82be9` (a persistent cap of three recovery submissions) belongs to the declined iCloud import.

## Read only partly

Tests of all branches; Anisette v2 (#5) beyond its description; the emulator source; the ~130
cloudkit/keychain commits of wanderdev0 (titles only); DoonNadie; Olafejs (PR text only); of PR
dotC0Re#2 the integration code in full, of its ~20k vendored lines only the escrow recovery path,
the imports and the logging, and its tests were not run (they need the emulator installed); WarpPL#81, mk-maddin and Naumsede only skimmed.
