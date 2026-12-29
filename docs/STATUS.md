# Implementation status

Where the refactoring stands. The finding IDs (S1, R1, …) come from the
[code review](CODE_REVIEW.md) and the [refactoring strategy](REFACTORING_STRATEGY.md).

Last updated: 2026-12-27, after naming the app in the sign-in requests.

## Done

| Finding | What changed |
|---|---|
| S1 | The Apple ID password is no longer stored. New and re-authenticated entries are written without it, existing entries are cleaned by a migration (entry version 2.1), and an account restored from an entry holds no password in memory. When a session expires, the user signs in again through re-authentication. |
| S2 | Config flow logs go through a central redaction; passwords, private keys, 2FA codes and upload ids never reach a log. Credentials inside an Anisette URL are stripped as well, also where aiohttp quotes the URL in an error (review M6). Since the second review this holds for the error text of a failed fetch too, and a filter on the loggers of FindMy.py and of the integration redacts them in every log line and traceback (review A-3). A URL whose password contains an unencoded `/`, `?` or `#` is refused when it is entered. |
| S3, R15 | `findmy.delete_devices` is admin-only, requires `filter` and `confirm: true`, and its `rolling` filter matches both rolling device types again. |
| S6 | Latitude and longitude sensors no longer have a state class, so coordinates are not kept as long-term statistics. Existing statistics have to be removed by hand (Developer tools → Statistics). |
| R1 | A failed sign-in starts re-authentication for the entry of that account. The account rests until its entry is reloaded; the other accounts keep being fetched. |
| R2 | Fetch failures are recorded as failures and reported as `UpdateFailed` with a short message; the traceback is kept at debug level. |
| R3 | The fetch schedule is recalculated when an account entry is unloaded. |
| R4 | The limit of one fetch per account per 15 minutes is stored (`budget.py`) and enforced at the one place a fetch starts. Restarts, reloads, re-authentication and manual refreshes can no longer exceed it. Entities no longer trigger a fetch through `homeassistant.update_entity`. |
| R5 | Session data renewed during a fetch is written back to the config entry, only when it changed. |
| R6, R7, R14 | Config flow: retryable form errors instead of tracebacks, re-authentication rejects a different account, and the flow closes its Apple account sessions. |
| R10 | Account data that cannot be restored fails the setup of that entry with a clear message; an account that is not signed in starts re-authentication. A failed setup leaves nothing behind. |
| R12 | `hacs.json` states the Home Assistant version the tests run against. |
| R16 | The "Next fetch" sensor is correct with several accounts. |
| R17 | The fetch log is gone; each account keeps the state of its latest fetch. |
| R18 (review G4) | Device entries are written by one central saver (`entry_saver.py`) instead of by every tracker after every fetch and every hour: at once only for an alignment the saved one does not lead to (at most once an hour), otherwise six hours after the first change, all waiting entries together, and when an entry is unloaded or Home Assistant stops. That is about four rewrites of `core.config_entries` a day for the devices, whatever their number, instead of an estimated 100 to 200 with four tags and an account. After a crash an entry can be up to six hours behind, which the key window of the local matching and the search range of a fetch cover. |
| R19 | The stale-tag blueprint warns once per stale period and uses the current automation syntax. |
| R20 | Derived key pairs are cached and derived outside the event loop, and every call into the FindMy library runs on a worker thread: stored accounts on a shared one (`worker.py`, `account.py`), sign-in and 2FA on one per config flow. Measured on a desktop PC: a fetch with one accessory occupies the event loop for 5 ms instead of 930 ms; 500 ms of synchronous work inside a fetch or a sign-in stalls the loop for 22 to 38 ms. |
| R21 | A fetch searches at most one week of key indices per accessory (three requests). Accessories that fell below that window are caught up on in hourly windows. |
| W5 | Dead code removed (see commit `c150e57`). |
| — | `file_upload` is declared as a dependency (found by hassfest). |
| — | A malformed nearby advertisement can no longer raise inside the Bluetooth callback. |
| — | The latest location of each device is kept in `.storage/findmy.last_reports` (`last_reports.py`) and restored when the device is set up, so trackers and location sensors have a location between a restart and the first fetch the limit allows. Only time, position, accuracy and status byte are stored, no keys. |
| review H1 | An accessory whose index fell more than a week behind the clock (a battery that was empty for a while) is recognised locally again: the Bluetooth matching also gets the keys above the last alignment, up to 90 days of indices, derived once and in steps. Before, only a location report could bring such an accessory back, which a setup without an Apple account never gets. |
| review H2 | A failed fetch no longer makes trackers, location sensors and battery entities unavailable. A device stays available while anything is known about it: a report (also a restored one) or a local sighting, including DULT-only ones. The state of the fetch is what the account sensors show. |
| review M1 | A refresh without any loaded account keeps the data instead of emptying it, so restored locations survive when the account is disabled or failed to set up. |
| review M2 | The stored password is also removed from account entries Home Assistant never migrates (disabled ones), when the integration is set up. |
| review G11 | Removing a device while the integration is not loaded still drops its stored location. |
| S4 (review M3) | The libraries of the integrated Anisette provider are downloaded once, by the integration itself with a time limit, kept under `.storage/findmy.anisette_libs` and verified against a checksum recorded at the first download (trust on first use) before every use. A damaged file is replaced only by a download that matches the recorded checksum; anything else is refused with a message naming the file to delete. |
| review A-1 | That checksum covers the files inside the bundle, not the bytes of the file, so a bundle that is packed differently (another `anisette` or Python release re-saving it) keeps matching instead of locking the account. `anisette` is pinned to `1.2.4` in the manifest as well. Records written by 2026.11.0 and 2026.11.1 are still honoured and renewed. |
| review K-1 | The checksum takes the names of the files as the archive has them. A bundle with the same files under `libs/...` instead of `./libs/...`, which the `anisette` package cannot load, no longer passes as verified. |
| review A-2 | The `anisette` package, whose debug lines dump the provisioning secrets of the emulated device, is no longer covered by "Enable debug logging" or by a default log level of debug. Only setting the `anisette` logger to debug by name shows them. The package is kept at warning level, Home Assistant's default (review K-2). |
| review K-3 | An Anisette URL whose user name or password contains an unencoded quote, angle bracket or space is refused when it is entered, like one with `/`, `?` or `#`: the redaction could not recognise such credentials. |
| review K-4 | The debug lines of a fetch and of the tracker name the device and the time of a report, not the report with its position. |
| review H3, G7 | A re-authentication signs in with the device ids and the Anisette state the entry already has instead of as a new device, and its form starts with the remote Anisette URL of the entry. FindMy.py offers nothing cheaper than a full sign-in for an expired session. |
| review M4, G6 | Key derivation runs in short slices with pauses, never for two accessories at once, and the key chain is walked from checkpoints kept in `.storage/findmy.key_checkpoints` instead of from the pairing after every restart. Each checkpoint is bound to its accessory with an HMAC and dropped if it does not verify. Measured on a desktop with four accessories paired 900 days ago: a TCP ping-pong on the event loop keeps about a third of its idle throughput during a cold refresh, instead of 0.04 %. |
| review M7 | The tracker no longer overrides the deprecated `battery_level`. The battery sensors of the device carry the value. |
| review M8 | Entities are tested through Home Assistant's real entity platforms. A contract test pins every entity id, unique id, device identifier, class, unit and attribute key; compared with the original integration, only the `state_class` of latitude/longitude and the tracker's `battery_level` attribute differ. |
| review G1 | The coordinator shuts down with Home Assistant; no refresh starts while it stops. A fetch counts against the limit once its job starts on the worker, not if it never left Home Assistant; the count is made before the fetch's result is handled, also for a job that is over before its caller starts to wait (fixed on 2026-12-06, it used to arrive after the result then). At most one fetch is prepared or running at a time. |
| review G2 | Unloading an account cancels a fetch running with that account instead of waiting up to 120 s for it. |
| review G3 | The delayed first refresh is a background task, so the start of Home Assistant does not wait for a fetch. |
| review G5 | A device entry reloaded during a fetch gets the report and the alignment of that fetch. |
| — | Found by the new entity tests: a local alignment is saved also within the first hour after the host booted; the signal strength sensor no longer sticks to an old value; a reloaded entry keeps signal strength and source. |
| review A-4 | The presence tests prepare restored states through Home Assistant's store instead of a private attribute that 2026.11 renamed. CI runs the suite against the locked Home Assistant 2026.9.3 and, in a second job, against 2026.11.2. That job resolves the integration's own requirements under the constraints of the newer release as well and ends with `uv pip check`; the workflows only have read access to the repository (review K-5, N-1). |
| review N-2 | The fix for A-5 is tested through the coordinator: a fetch keeps the checkpoints of the chains it walked, and a device removed while the fetch is held up in the executor leaves none. |
| review A-5 | A fetch that was cutting the search window of a device while the device was removed no longer brings its key chain checkpoints back. |
| review A-9, A-15, A-18, A-19 | Wording: disabled entries lose their stored password once any entry of the integration is loaded; checkpoints change hourly with an account; the event loop does take the derivation lock briefly; the checkpoint file together with one recorded advertisement is enough to recognise the accessory later. |
| — | A sign-in that Apple rejects is logged at warning level with what Apple answered (the e-mail address masked), and the form shows that answer instead of only "Invalid username or password". White space around the e-mail address is removed before it is sent. A failure inside the integrated Anisette provider (its registration of the emulated device with Apple) is a form error of its own, with the error code and message of Apple's answer, instead of "Unknown error" and a traceback. |
| review A-6 | An accessory that restarts up to a day below its last sighting (after a battery change, if it saves its index only now and then) is recognised at once. Such a match gives presence and battery and never moves the alignment backwards. No cost for an accessory heard within the last 12 hours; otherwise about 100 derivations once per alignment. |
| review A-8 | A match that cannot align (the secondary key of a tag away from its owner's phone) raises the lower bound of the local gap to the day of the match. Such a tag no longer keeps about 9,500 candidates for good and no longer leaves the 90-day reach. Nothing of this is stored; the alignment stays as it is. |
| review K-6, A-10 | Device entities never go unavailable because of a fetch: a device nothing is known about shows unknown, whatever the last refresh did. A refresh while every account waits for re-authentication keeps the data and logs at debug level instead of an error on every setup or reload. |
| review A-7 | After a reload of a device entry the tracker starts from the local sighting stored in this run, with its attributes, address and alignment, and the battery entities show the stored local status at once. |
| S5 (documentation) | The README says that local presence is not a security feature and why. |
| review G14 | The workflows pin every action by commit, with the version in a comment; the pins are raised by hand. The two validators (hassfest, HACS) still start the current image of their project, on purpose, and their jobs can only read the repository. |
| — | Local presence can be limited to chosen Bluetooth adapters and proxies (option "Bluetooth adapters and proxies" of a rolling-key device, `sources` attribute of the presence sensor): a sighting by any other scanner still gives the address, state and battery but does not make the accessory present. Based on the idea of `martinhoess/hass-FindMy@cef8364`, written for this code base with tests. The README's "Setting up" no longer says that an account is required. Not verified on the real installation. |
| — | Nothing is fetched from Apple while Home Assistant starts. The refresh that the setup of the entries asks for, and the schedule, begin when the start is over; local presence does not wait. Idea of malmeloo/hass-FindMy#80. Not verified on the real installation. |
| — | The sign-in form tells a request that Apple did not process (HTTP 429 or 5xx) apart from a wrong code and from an unexpected answer (`apple_refused`), for both Anisette backends, and asks to wait. Nothing is repeated automatically. The status is read from the text of the library's errors, which a test checks against the pinned version. The default backend's MobileMe sign-in is not covered: the library does not look at the HTTP status there. Not seen against Apple. |
| FindMy.py #275 | A location report under a secondary key no longer moves the alignment ahead of the accessory. Such a key is shared by two days of indices; the library aligns to the highest one, after which the accessory is not found until it catches up. A search window now gives the library one position per key, so it knows which range a report proves, and moves the alignment only as far as that range and the clock allow. Reproduced through the pinned library with the numbers of the upstream report (1823 instead of about 1723). Not covered: an alignment that is already ahead stays there, and a tag that uses a secondary key beyond the two the library derives per day (FindMy.py #273). Not verified against Apple. |
| — | A job on the FindMy worker that is cancelled while the job before it blocks the worker's loop no longer starts. The cancellation was queued behind the start, so a cancelled fetch could still have reached Apple. Found through a test that failed about once in several hundred runs. |
| — | A refusal of the last sign-in step (MobileMe, access to iCloud) has a form error of its own that quotes Apple (`mobileme_refused`). After a 2FA code it showed as a wrong code before. The experimental macOS backend also reads `localizedError` and `description`, treats an answer with a `localizedError` as refused, and quotes them from an HTTP error as well. The default backend only shows the status and `status-message` the library reads. Not seen against Apple. |
| — | The two requests of the password exchange name the app (`X-Apple-Client-App-Name`, `X-Apple-I-Client-Bundle-Id`), with every Anisette backend (`gsa.py`). Since 2026-12-25 Apple is reported to reject a sign-in without it with -20970 before it checks the password. Apple's error code is kept in the message, and -20970 and -29004 (the emulated device is refused) have form errors of their own (`account_not_checked`, `device_refused`) instead of "check the password". Based on FrizzleM/SideInstaller@02dea16 and juju35/ha-findmy#28, written for this code base. Not seen against Apple. |
| review G15 | The manifest carries a version of the fork's own (year.month.patch, currently `2026.12.8`), so that it can be told apart from the original integration (`v0.0.1`). |
| — | Test suite (1,300 tests), CI for tests, hassfest and HACS validation, and a check that keeps version pins consistent. |

## Partly done

| Finding | Done | Open |
|---|---|---|
| R13 | `CONFIG_SCHEMA` declared; schedule recalculated on unload; entities are unloaded before their account is closed on the worker; the worker stops with Home Assistant. | The shared storage object is never torn down, and the delayed refresh after setup can still fire after the last unload. |
| R22 | A sign-in that ends without the Find My token shows a dedicated error in the config flow and creates no entry. | No specific state or repair hint for accounts that are already set up. The handling follows upstream reports and the library source; it could not be verified against Apple. |
| S5 | Realignment refreshes are debounced and only run when the alignment really moved. The README warns that presence is not a security feature. | No plausibility check for alignments taken from Bluetooth, on purpose: the check proposed in the review (reject an index behind what the clock expects) would lock out exactly the accessory whose battery was empty for a while, which the local path has to find again. A replayed advertisement can therefore still fake presence and delay the network location by its age. |
| S7 | E-mail addresses are masked in the config flow logs. | The FindMy library logs the user name at info level; device names still contain name and e-mail. |

## Experimental macOS backend

An opt-in macOS Anisette backend adapts FindMy.py PR #279 without upgrading the
released FindMy/Anisette packages used by existing sessions. It uses a private
MIT-licensed Anisette subset and a commit-pinned macOS emulator dependency, checks
a separately supplied Apple executable before use, and stores a distinct provider
marker with the macOS device state. Legacy and remote account entries are not
migrated. See [setup and rollback](EXPERIMENTAL_MACOS.md). Live sign-in and report
fetching have not been verified by this fork.

Taken over on 2026-12-06 from PR dotC0Re/hass-FindMy#2 (myTselection), without its iCloud
Keychain import. Changed here: the emulator is installed only if the pinned archive is not
installed yet (Home Assistant never treats a URL requirement as installed, so it would otherwise
need GitHub at every start), it is no development dependency (Home Assistant's process never
imports it, the tests run a stand-in), and a failed install is forgotten so that the next
attempt installs again. Open: the emulator is GPL-2.0-only and is imported by this GPL-3.0 integration;
whether its author would allow "or later" is not asked yet. Unicorn on HAOS/aarch64 is
unverified.

Reviewed on 2026-12-06 for security and reliability: [REVIEW_MACOS_BACKEND.md](REVIEW_MACOS_BACKEND.md).
No high-severity finding; eight medium ones (E-1 to E-8). They were fixed on the same day as
far as code can fix them; the table at the top of that document says what is done and what is
left. Since 2026.12.3 the emulator runs in a child process per account, so that a crash or a
hang of it no longer reaches Home Assistant, every step writes debug lines without secrets,
and account entries offer a diagnostics download built from an allow-list
(`diagnostics.py`). Still open: on Home Assistant OS and Container the emulator has to be
installed from GitHub again after every Core update (fixable only by shipping a built package,
which depends on the licence question above), and the memory of the extra process per
experimental account is not measured. Nothing of the backend has run against
Apple, with the real binary or on a real Home Assistant.

## Open

| Finding | Summary |
|---|---|
| new, 2026-11-20/22 | **Signing in with an Apple account does not work on the one real system.** 2026-11-20 (version 2026.11.2, integrated Anisette, new entry): Apple rejected three attempts within four minutes at the first sign-in request, before the password is checked; what Apple answered was not logged then. 2026-11-22 (2026.11.4): one attempt failed earlier, while the `anisette` package registered the emulated device: Apple's answer to the request that finishes the provisioning had no `ptm` (`KeyError`), shown as "Unknown error"; the status of that answer was not visible (it is now). The same account had signed in with the original integration on 2026-11-18 and fetched reports with positions; the same credentials work on icloud.com. That makes five emulated devices registered for the account within five days. |
| new, upstream | What upstream reports (read on 2026-11-20 and 2026-11-22, nothing verified against Apple): since about 2026-10-12 Apple rejects sign-ins of FindMy.py 0.10.2 at the first request with error -80045, "This action cannot be completed at this time.", with the integrated provider and with anisette-v3 servers alike (malmeloo/FindMy.py#278, malmeloo/hass-FindMy#65, Dadoum/anisette-v3-server#61). The stated cause: the `anisette` package emulates Apple's Android library while FindMy.py presents itself as a Mac, and Apple now checks that the two match; and the token for Find My is only issued to macOS or iOS identities. A fix (a macOS backend, malmeloo/Anisette.py#6 and malmeloo/FindMy.py#279) is open and unreleased; it needs a binary taken from macOS (one commenter reported on 2026-11-05 that sign-in, 2FA and a fetch worked with it in Home Assistant on Linux x86_64). The sign-in of 2026-11-18 does not fit these reports and is not explained. Until upstream releases a fix, signing in is not expected to work; the fork will then have to follow, including the bundle handling in `anisette_libs.py`. |
| new, upstream, 2026-11-27 | The failure of 2026-11-22 is now reported by others (nothing verified against Apple). malmeloo/FindMy.py#286: since about 2026-11-20 a fresh local provisioning is rejected at `finishMachineProvisioning` with -29003 ("possible environment mismatch"), which `anisette` turns into `KeyError: 'ptm'`; the reporter says sessions provisioned earlier still fetch, and that a new sign-in through a remote Mac-based Anisette server fails at the first GSA request. malmeloo/hass-FindMy#79 shows the same `KeyError`. No release of `findmy` or `anisette` since the versions in use here. The fork malagoli/FindMy.py (2026-11-26) passes the identity headers of a remote Mac-based server through and says this fixes the remote case; it does not change the integrated provider, was only partly read and was not adopted. |
| new, upstream, 2026-12-05 | More users report the same failure (malmeloo/hass-FindMy#82, this fork's issue #1). On 2026-11-30 the maintainer wrote that it is fixable and an update will follow; nothing is released yet. Several users report sign-in, 2FA and fetching working with the unreleased macOS ADI backend (FindMy.py#279, Anisette.py#6), packaged in godric/hass-FindMy and proposed for this fork in PR dotC0Re/hass-FindMy#2. The author fixed the review points of 2026-12-05 for the macOS part but kept the iCloud Keychain import; the macOS part was taken over on 2026-12-06 (see "Experimental macOS backend"). It needs an Apple binary taken from macOS 26.7.1 and an emulator under GPL-2.0-only. What could be adopted from upstream and forks, for sign-in and otherwise, is listed in [UPSTREAM_CANDIDATES.md](UPSTREAM_CANDIDATES.md). |
| new, upstream, 2026-12-27 | Reported by others, not verified: once the app is named, Apple refuses most new emulated devices with -29004 (SideInstaller counted 27 accepted of 326 on 2026-12-25, through remote macOS servers; nothing is known about local emulation) and never accepts one it has refused. Other tools make up to 20 devices per sign-in; this integration does not, because each is registered with Apple. The reports contradict each other on which client info is accepted, so ours is unchanged. |
| R8, R9 | Device entries have no unique id; account devices are keyed by the local part of the e-mail address. |
| R11 | Bluetooth is a hard dependency although local detection is optional. |
| review H3 (rest) | Every expired session still needs a re-authentication with password and 2FA; that is the price of not storing the password. An identity Apple no longer accepts can only be replaced by removing the account and adding it again. |
| review M4 (rest) | Report decryption and the Anisette emulation run inside library code on the worker thread and are not paced. Only a separate process would isolate them; the measurements do not call for it so far. A catch-up window whose fetch was cancelled is searched again an hour later, not at once. |
| review M5 | Going back to the original integration: an entry without a password works there until the session expires, then fails with a traceback on every interval instead of asking to sign in. Documented in the README; restoring a backup is the clean way back. |
| review G10 | Session tokens remain in plain text in the config entry and in backups. Unavoidable without the password, but not documented beyond the README note. |
| review A-20, N-1 (rest) | The second CI job installs packages without hash checking, and its Home Assistant version has to be bumped by hand. Since 2026.12.8 every version gets a GitHub release (tag = version in the manifest), created by hand after the push; HACS shows and installs that release instead of a commit of `main`. |
| review A-11, A-12 | A stored Anisette state that is valid base64 but no archive, or a bundle read while another provider rewrites it, ends a sign-in with "unknown error" instead of one retry with a fresh provider. |
| review A-13, A-14 | The size limit of the bundle download does not bound the memory its conversion needs, and the first download is trusted without a reference checksum shipped with the integration. Both need a compromised server or TLS chain. |
| review A-16 | Accepted trade-off: a local gap of more than 7 days is derived step by step (672 indices per 15 minutes, 90 days at most) instead of at once, which cost up to 80 s per refresh in the original. An accessory that continues at its old index after a battery change is found at once; one whose index runs behind the clock for another reason is found later. |
| review A-17 | Accepted for now: a cancelled key derivation runs to its end in the executor; a reload during a cold start derives twice (a few seconds on a small server, results are correct). |
| W1–W4, W6–W10 | Entry type enum, shared entity base classes, Bluetooth manager, documentation, translations. |
| new | The account sensors do not show that an account waits for re-authentication. |

## Not verified

- Nothing was tested against Apple's servers. All tests use mocks of the FindMy library.
- The blueprints load and validate, but were not triggered in a running Home Assistant.
- One real installation runs the integration since 2026-11-20 on Home Assistant Core 2026.11.2, four AirTags tracked locally, no account. The download of the Anisette bundle worked there (1.4 s). A sign-in did not (see "Open"), so nothing after it has run on a real system: 2FA, re-authentication, fetching. Version 2026.11.4 with the local-path changes runs there since 2026-11-22; nothing about them has been reported back yet. Version 2026.12.5 was installed there on 2026-12-06 and becomes active with the next restart of Home Assistant, so nothing of 2026.12.x (the central saving of device entries, the worker fix, diagnostics) has run on a real system yet. Both as reported from that installation, not checked from this repository. Neither has the migration of existing entries, because the switch there went through deleting and re-adding them (see the README).
- The steps for switching through Home Assistant's integration marketplace in the README are what that one installation reported; they were not reproduced.
- Whether the integrated Anisette emulation changes its serialised state on every fetch is unknown. If it does, the config entry of such an account is rewritten after every fetch.
- The tests ran on Windows and, in CI, on Linux; never on ARM hardware.
- Whether Apple treats the identity reused in a re-authentication as the known device.
- The download and conversion of the real Anisette library bundle. The conversion uses the same code path of the `anisette` package as its own download; tests use a stand-in archive.
- The throughput numbers of the key derivation come from one Windows desktop; nothing was measured on Linux or a NAS. The same holds for the cost of the day of keys below an alignment (about 40 ms there).
- Whether an AirTag really restarts below its last index after a battery change is not measured; the day of keys below the alignment is a precaution.
- FindMy.py rewrites the Anisette bundle in place on every provider start. The checksum of its content survives another packing; a release of `anisette` that renames the files inside or stops writing a tar archive would still need the file to be deleted once. The pin keeps such a release out until the integration is tested with it.
- The log filter covers the loggers of FindMy.py by name. A module a later FindMy.py release adds is not covered until it is listed in `redaction.py`.
- The second CI job replaces Home Assistant and its pinned libraries in the locked environment; it ran on Windows locally and on Linux in CI, against 2026.11.1 and 2026.11.2 only.
