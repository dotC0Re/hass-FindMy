# Review of the experimental macOS Anisette backend

Reviewed: commit `0c44064` (2026-12-06, "feat: experimental macOS Anisette backend, taken over
from PR #2"), 25 files and about 1,870 added lines, and the third-party emulator it makes Home
Assistant install (`sacca97/os-findmy-e`, commit `d4d2a83`, directory `macOS-ADI-emulator`).
Focus: security and reliability. Date of the review: 2026-12-06.

Method: five reviewers worked in parallel on separate scopes (installer and supply chain;
vendored transport code; account adapter and sign-in protocol; wiring, logging and
documentation; the emulator's own source) and proved their findings with probe tests where
that was possible. The findings below are merged from their reports; every medium finding was
checked again against the code for this document.

Nothing was run against Apple, with the real `adid` binary, with the emulator installed, or on
a real Home Assistant. Statements about Home Assistant OS and the official container are
derived from Home Assistant's source and Dockerfile, not observed.

## Status of the findings

Fixed on 2026-12-06, after the review, in two rounds (parallel fix sessions, merged and
wired together on `main`): version 2026.12.2, then 2026.12.3 with the emulator in a child
process, debug logging along the whole path and a diagnostics download.

| Finding | State |
|---|---|
| E-1 | Fixed for the archive: the requirement carries its SHA-256. After the emulator's install `unicorn` is put back to 2.1.4 and `certifi` to the version that was installed before (reasoned from Home Assistant's source, tested with its installer mocked). Open: the setuptools that builds the archive cannot be pinned through Home Assistant's installer (it would need uv's `--build-constraint`). |
| E-2 | Fixed as far as it can be without the real emulator. Since 2026.12.3 the emulator runs in a child process per account (`_vendor/anisette_macos/_emulator_child.py`); Home Assistant's process never imports it. A fault in Unicorn's native code ends that process and is reported with its exit status; a hang, also while the emulated daemon boots, is ended by killing the process on the 90 s deadline; the child ends itself when its pipe to Home Assistant closes or a job runs far past the deadline. The import check of the preflight runs in a child too. Proved with a stand-in emulator in real child processes (Windows locally, Linux in CI). Open: nothing was measured or run against the real emulator; the memory of one more Python process with Unicorn per experimental account is unknown; the child runs as Home Assistant's user, so it contains crashes, not hostile code. |
| E-3 | Fixed: the preflight imports the emulator; a missing or unusable emulator, a wrong binary and a damaged state end as an entry error with the reason. |
| E-4 | Not fixable while the emulator comes from GitHub; the documentation now says that every Core update on Home Assistant OS and Container installs it again. |
| E-5 | Fixed: only this requirement is forgotten, the preflight is serialised, three failed installs per run at most, and the form waits a minute at most. |
| E-6 | Fixed: provisioning, sign-in and MobileMe answers that are wrong in any probed way raise errors that name the step and the field. |
| E-7 | Fixed. |
| E-8 | Fixed: error classes and form errors of their own; damaged state is reported as such everywhere. |
| E-9, E-10, E-11, E-13, E-14, E-17 | Fixed. |
| E-12 | Fixed: the child process reads the binary once, checks the SHA-256 of those bytes and hands the emulator a private copy of exactly them (owner-only directory, removed after the boot). The checks in the preflight and the constructor remain as early errors with a readable text. |
| E-16 | Fixed for the vendored loggers; the emulated device's identity no longer has a repr that lists its identifiers. `httpcore` is unchanged. |
| E-19 | Largely fixed: the sign-in runs against a fake server in the suite, the round trip fails without restored files, the provisioning has a test per failure. |
| E-15 | The locale is fixed: the host's is sent only in the form language_REGION, otherwise `en_US`. The other values (client info of macOS 26.0, Xcode headers, time zone, user agent of the report fetch) are left as the upstream pull requests send them, on purpose: users report sign-ins working with them and nothing can be tested against Apple here. |
| E-18, E-20 | Documented. |
| E-21 | `tests/test_macos_library_pin.py` pins the source of the three library methods the adapter replaces and checks the private attributes it relies on; an upgrade of `findmy` fails there with instructions. Open: `_login_mobileme` passes `auth=` through the library to aiohttp, which deprecates it (the library's own report fetch does the same); to be replaced with the next library upgrade. |

For troubleshooting (2026.12.3): with "Enable debug logging" every step writes what it did,
how long it took and how it ended (preflight, installs, emulator process, provisioning,
sign-in), with status codes and field names but no values; a config entry's diagnostics
download reports versions, the state of the binary, the emulator and its process, and the
last failure, built from an allow-list. See `docs/EXPERIMENTAL_MACOS.md`.

The recommendation below stands in a weaker form: a crash or a hang of the emulator no
longer reaches Home Assistant or the fetches of other accounts, but the backend still runs
unverified third-party emulation as Home Assistant's user, it is installed again from GitHub
after every Core update (E-4), and nothing of it has run against Apple or with the real
binary.

## Verdict

No high-severity finding. The security-relevant basics are in order: the binary check cannot be
bypassed, the vendored code is what its source note says it is, TLS to Apple is pinned to
Apple's root, the password is still never stored, and nothing secret reaches a log line or an
exception text. With the option off, every code path is the one from before the commit.

The weaknesses are in reliability and in the supply chain. Eight findings are rated medium.
The two that matter most for a production system:

- The emulator runs inside the Home Assistant process, synchronously on the worker that all
  Apple accounts share, without a time limit and without crash isolation (E-2).
- The emulator is downloaded and built at run time without an integrity check, and on Home
  Assistant OS and Container again after every Core update (E-1, E-4).

Until E-2 is dealt with, the backend should not be switched on where a stalled account fetch
or, in the worst case, a crash of Home Assistant matters.

## What was checked and found in order

- **Binary check.** `MacOSAnisetteProvider.__init__` validates the SHA-256 itself, so setup,
  restart, reload, first sign-in and re-authentication cannot build a provider on an
  unvalidated path, whatever the caller does.
- **Provenance of the vendored code.** `_vendor/anisette_macos/` equals sacca97/Anisette.py at
  `627c9c6` except for the changes `SOURCES.md` lists (status check, lazy import, explicit
  binary path; the binary download and the environment variable were removed).
  `apple-root.pem` is byte-identical to the file in the released `anisette` 1.2.4 and is Apple
  Root CA (valid 2006 to 2035).
- **TLS.** The provisioning client trusts only that root, checks host names, requires TLS 1.2
  and does not follow redirects. Both account sessions verify against Apple's trust context.
- **Secrets.** The vendored code and the emulator's library path do not log at all. Exceptions
  carry type names or Apple's numeric status only. The provider's stored state holds the
  provisioning secret (as the released provider's does); the password is removed before
  anything is stored.
- **Protocol.** The two-factor normalisation leaves the library's SRP verification in force:
  a wrong or missing server proof is still rejected (proved against a fake server that runs
  Apple's SRP variant).
- **Isolation of the option.** Stored entries of older versions and re-authentications cannot
  switch the backend on. Importing the integration imports neither the vendored code nor the
  emulator. The device identity of an experimental entry is reused on re-authentication.
- **The emulator on the integration's path.** Importing it has no side effects beyond loading
  Unicorn. It opens no network connection, starts no thread or subprocess, and touches the host
  file system only to read the binary; the emulated daemon's files live in memory.

## Findings

Severity as rated by the reviewers; "probed" means a test reproduced it, "read" means it
follows from the code.

### Medium

**E-1. The emulator is installed without an integrity check, and what it pulls in is not
pinned.** `experimental_macos.py` (`MACOS_REQUIREMENT`). Home Assistant runs
`uv pip install --upgrade` on the GitHub archive of the pinned commit, builds it with whatever
setuptools is newest, and resolves `unicorn>=2.1.4` and `certifi` freely. The commit pin
protects against a moved branch, not against a wrong answer for the URL; the result runs
in-process with access to everything Home Assistant holds. A `#sha256=` fragment on the
requirement is accepted by Home Assistant's installer and fails closed (probed with a stand-in
archive on uv 0.12.5 and 0.13.6; the hash of the real archive was not computed). Better: build
the wheel once, attach it to a release of this fork and pin that asset by hash, with
`unicorn==2.1.4` in its metadata. That makes the fork a distributor of GPL-2.0-only code, see
"Licensing".

**E-2. Emulation runs in-process on the shared worker, unbounded and not cancellable.**
`_vendor/anisette_macos/macos.py` (the `async def` methods call the emulator synchronously),
emulator `harness.py:283` (`emu_start(..., timeout=0, count=0)`). Every header request runs
Unicorn on the event loop of the one worker thread that serves all stored accounts; the
worker's timeouts cannot interrupt it (probed with a stand-in emulator). A call that does not
return holds that thread for good and stops the fetches of every account, and a fault in
Unicorn's native code ends the Home Assistant process. Whether the real binary can hang, and
how long one call takes, is unknown. Fix: run the emulator off the worker loop with a watchdog
that stops the emulation after a deadline and discards the instance; a child process would
also contain a native crash.

**E-3. An emulator that is missing or cannot be imported after the preflight passed ends in a
setup error without a reason.** `async_ensure_binary` never checks that the package imports.
With `--skip-pip`, a partial install or a native library that does not load, restore raises
`MacOSBackendError`, which is neither `ConfigEntryError` nor `ConfigEntryNotReady`: the entry
shows a generic setup error and is not retried (probed). An existing test asserts the
`skip_pip` case as correct. Fix: import the emulator as part of the preflight and say which
case applies; map `MacOSBackendError` during restore to `ConfigEntryError`.

**E-4. On Home Assistant OS and Container the emulator has to be installed again after every
Core update.** Packages installed at run time live in the container image's site-packages,
which an update replaces (read from the Dockerfile; not observed). Each update then needs
GitHub, PyPI and the continued existence of one commit in a repository that is seven weeks
old, has one author, no tags, no releases and an unprotected default branch. If any of that
fails, a working account stops until this integration ships a new release. The sentence in
`docs/EXPERIMENTAL_MACOS.md` that later starts do not need GitHub holds only between updates.
Fix: the release asset of E-1; correct the documentation.

**E-5. A failing install is retried without end, and every retry clears Home Assistant's
install-failure history for all integrations.** `async_clear_install_history` empties a
process-wide set, so other integrations' failed requirements are tried again too (probed).
Each retry runs up to three installer processes under Home Assistant's single install lock,
with no overall time limit; in the config flow the form waits on it. Fix: forget only this
requirement, bound the retries, and bound the waiting in the flow.

**E-6. Unusual answers from Apple still surface as bare exception types.** The status check
added to the provisioning covers only a non-zero error code. An answer without a status, or
with status zero and no `ptm`, still raises `KeyError`, and the adapter reduces it to
"Experimental macOS Anisette failed: KeyError": less than the message the integration now
gives for the released provider in the same situation. The same holds for HTML answers,
damaged plists and HTTP errors (15 cases probed). In the overridden sign-in methods, a
MobileMe answer with a non-2xx status or missing fields raises errors the config flow does not
expect, so the user gets "Unknown error" (probed; the released methods behave the same, but
the fork now owns them). Fix: map these to `ProvisioningError` and `UnhandledProtocolError`
with the step and the field name, never a value.

**E-7. A failed macOS attempt during re-authentication drops the stored remote Anisette URL
from the form.** `config_flow.py` (`_show_login_form`): the suggested advanced options are
replaced by the macOS flag instead of merged. A user who then unticks the option and submits
moves the account to the integrated provider without having asked for it. This reopens finding
G7 (probed). Fix: merge the flag into the suggestions.

**E-8. Local failures show a text about Apple, and a damaged experimental entry cannot be
repaired by re-authentication.** Every `MacOSBackendError` in the flow becomes
`anisette_failed`, which says a device registration with Apple failed and warns against
retrying, also when the emulator is missing or the stored state is damaged and nothing was
sent. For a damaged entry the form always fails with the option on and switches to the Android
provider with it off; nothing says that the entry has to be removed and added again. One shape
of damage (a `device` that is no mapping) raises `AttributeError` and ends as "Unknown error"
(probed). Fix: separate error keys and one type check.

### Low

**E-9. `_login_mobileme` reads the status differently from the library.** The override uses the
delegate's status and falls back to the top-level one; the library uses "first non-zero". An
answer with delegate status 0 and a top-level failure is now a successful sign-in, and Apple's
status message is dropped from the error. Neither the code nor `SOURCES.md` explains the
change, and the pull request it was adapted from does not make it (probed).

**E-10. The routing value is read after the provisioning is finished.** A value that is not a
number fails after the emulator is provisioned, and the default is then sent for good; a value
out of range is saved but rejected at the next restore, which costs a new device registration.

**E-11. Values from Apple are used without bounds.** The two provisioning URLs are taken from
Apple's lookup answer without requiring `https` or an Apple host; base64 is decoded leniently;
`spim`, `ptm` and `tk` have no size limit although the emulator copies them into a scratch area
of about 256 KiB; a non-numeric status code is copied into the message. All of this needs a
wrong answer from a TLS-authenticated Apple host.

**E-12. The bytes that are hashed are not necessarily the bytes that run.** The binary is read
four times (three hashes, then the emulator), and the size check is a `stat` before an
unbounded read. Exploiting it needs write access to `.storage`, which already means control of
Home Assistant. The emulator's Mach-O parser has no bounds checks of its own, so the exact-hash
rule must not be relaxed without adding limits.

**E-13. After an emulator error the instance is kept although its state is undefined.** A call
that fails midway leaves the emulated daemon half-updated; calls to functions the emulator does
not model return silently with a stale value. The integration keeps the instance and could
store its state. Fix: discard the instance after any error that is not a status of the daemon.

**E-14. Two close paths leak.** If closing the provider raises anything but the three errors
the library catches, the account's HTTP sessions stay open and later closes do nothing; a
restore that fails after the provider was built leaves the provider unclosed.

**E-15. The identity sent to Apple is not consistent with itself.** The client info claims
macOS 26.0 while the binary is from 26.7.1; two-factor requests name Xcode, which the released
library avoids for Grand Slam; locale and time zone come from the host (a container with
`LANG=C.UTF-8` sends `C`); the report fetch carries aiohttp's own user agent. These values come
from the upstream pull requests, and users report sign-ins working with them. Whether Apple
checks any of them is unknown; the October rejections were about such a mismatch.

**E-16. Log protection has two gaps that are not reachable today.** The redaction filter covers
the modules of the package but not those of the `_vendor` sub-packages, which would be switched
on by "Enable debug logging"; they do not log at present. `httpcore`, used by the provisioning,
logs Apple's response headers at debug level if someone sets that logger by name.

**E-17. Smaller points in the config flow.** The choice of backend sticks when the field is
missing from a later submission; switching a local or remote entry to macOS logs "holds no
device identity", which is not the reason; one error text is not passed through the function
that tames texts quoting a server; a field description hard-codes `/config/...`; an error
names a documentation file as if it were a link.

**E-18. The package installs a console script.** `macos-adi-emulator` on the command line
registers a new device with Apple and writes its secrets to the home directory of whoever runs
it. The integration never calls it; the documentation does not mention it.

**E-19. Several tests prove less than their names say.** The round-trip test would pass if no
daemon file were restored; nothing in the suite runs the library's sign-in against the
override (the reviewer's probe does); `tests/test_macos_transport.py` tests the adapter's
aiohttp sessions, not the vendored transport; the `skip_pip` test asserts the behaviour of E-3.
Untested altogether: TLS settings of the provisioning client, every failure of E-6 except a
non-zero status, the two-factor headers, concurrent setups.

**E-20. Documentation.** The way back named first ("disable the option when
reauthenticating") is not available on demand: re-authentication only starts when a session
has expired, so in practice the entry has to be removed and added again. Missing: that Apple's
binary lies under `.storage` and therefore in every backup; how to remove the backend (the
package stays installed); that every setup attempt registers a new emulated Mac with Apple;
the `--skip-pip` case. `SOURCES.md` does not say that the vendored commit belongs to an open,
unreviewed pull request, and its sentence about saved identities is broader than the code.

**E-21. For later library upgrades.** The adapter overrides two private methods and relies on
about a dozen private attributes of `findmy` 0.10.2. Some changes there would fail silently
(a renamed request parameter would stop the two-factor normalisation). Both packages are
pinned today; a test that pins the source of the two replaced methods would force a review on
upgrade. aiohttp 3.14 deprecates the `auth=` argument the library uses; the upstream pull
request replaces it, the fork did not take that over.

## Licensing

Facts only, no legal assessment. This repository is GPL-3.0. The emulator declares
`GPL-2.0-only` (its repository was MIT until 2026-10-27 and was relicensed in commit `7896dc3`);
Unicorn's own licence file is GPL-2.0. The emulator is not copied into this repository; the
user's Home Assistant downloads it and imports it into the same process. The wheel built from
the pinned subdirectory probably contains no licence text. Attaching a built wheel to a release
of this fork (E-1, E-4) would make the fork a distributor of the GPL-2.0-only package. The
emulator's README asks not to redistribute Apple's binaries; a Home Assistant backup contains
the user's copy.

## Not verified

- Anything against Apple, with the real binary, or with the emulator installed: whether
  provisioning and sign-in work, how long emulation takes (especially on aarch64), memory per
  instance, whether the emulator's internal address collisions or unmodelled calls are hit.
- Anything on a real Home Assistant: that run-time packages do not survive a Core update,
  start-up behaviour during a slow install, how the frontend shows a form again after an error.
- Linux, aarch64 and musl: all probes ran on Windows x86_64. Unicorn 2.1.4 has wheels for
  x86_64 and aarch64 on glibc and musl; loading them was not tried.
- The SHA-256 of the real emulator archive, and whether it builds and imports on Python 3.14.
- What Apple's provisioning answers and their headers contain.

## Where the details are

The five reviewer reports and their probe tests (about 80 probes) were untracked files of the
review sessions. Most probes became tests of the suite with the fixes
(`tests/test_macos_provisioning.py`, `tests/test_macos_emulator_isolation.py`,
`tests/test_macos_signin.py`, `tests/test_account_macos.py` and additions to the existing
files).
