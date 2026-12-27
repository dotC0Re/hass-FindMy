# Experimental macOS backend sources

The installed `findmy==0.10.2` and `anisette==1.2.4` packages are unchanged.

The backend was contributed by myTselection in PR dotC0Re/hass-FindMy#2 (commits `06ac237`,
`9e94e1a`, `6e49072`) and taken over on 2026-12-06 without that PR's iCloud Keychain import.

- `anisette_macos/`: MIT-licensed subset of
  [sacca97/Anisette.py](https://github.com/sacca97/Anisette.py), commit
  `627c9c663062bd872182b653113759c9d66b7e13`. That commit is the only one of the open
  pull request malmeloo/Anisette.py#6; it is not merged, not reviewed upstream and not part
  of any `anisette` release.
  Includes `_device.py`, `_session.py`, `macos.py`, the BaseADI interface and data
  classes from `_adi.py`, and `apple-root.pem`. The MIT notice is in
  `anisette_macos/LICENSE`.
- `../experimental_macos.py`: account protocol changes adapted from
  [FindMy.py PR #279](https://github.com/malmeloo/FindMy.py/pull/279), commit
  `f2d24c86c3357f93cc19dd605fa9dc34d6d1b1c6` (MIT; `FindMy-LICENSE`).
- The optional `macos-adi-emulator` dependency, installed only for experimental
  accounts after binary validation, is pinned to
  [sacca97/os-findmy-e](https://github.com/sacca97/os-findmy-e), commit
  `d4d2a832baf47d1cf43d989879950ac2aec45f47`, subdirectory `macOS-ADI-emulator`.
  The requirement carries the SHA-256 of that archive
  (`427a76d56c5c180ca93b536ed958e6c0a869c110f587ad47d566adc90246b18f`, 1,653,948 bytes,
  downloaded twice on 2026-12-06), and `unicorn` is put back to 2.1.4 after its install.
  Its metadata declares GPL-2.0-only (the repository was MIT until its commit `7896dc3` of
  2026-10-27; the licence text is the `LICENSE` file at the root of the pinned commit, which
  the built package does not contain); it is not copied into this directory.

## Local adaptations

Vendored files, at the time they were taken over: private namespace; Android, remote and
synchronous provider code omitted; the emulator is not imported when `macos.py` loads;
explicit local binary path (no default path or environment variable) with mandatory
SHA-256 validation and no binary download. `LICENSE` and `apple-root.pem` are unchanged.
The upstream code in `_device.py` rewrites two client-info strings of macOS 13.1 when it
loads a state; states written by this integration never carry them. `_device.py` differs
from upstream in one point: `Device` has a repr that hides its identifiers.

`anisette_macos/_session.py`, after the review of 2026-12-06 (findings E-6, E-10, E-11):

1. `ProvisioningError` covers every failure caused by Apple's answer or the network. Its
   message is "<step> failed: <problem>" in fixed words, plus at most an HTTP status, Apple's
   numeric code, a field name or the class name of an httpx error; never a value from the
   answer or the request.
2. `_request`, `_get` and `_post` take a step label. httpx errors, redirects and non-2xx
   statuses become `ProvisioningError`, replacing `raise_for_status()`.
3. Answers are read by the helpers `_plist`, `_field`, `_response`, `_blob`, `_routing` and
   `_apple_url`: a mapping at the top, typed fields, strict base64, no empty values, and at
   most 32 KiB for each of `spim`, `ptm` and `tk`.
4. `_check_status`: a missing `Status` or `ec` is still success; a `Status` that is no
   mapping, an `ec` that is no integer or lies outside 64 bits is an error; only an integer
   code is ever shown.
5. `X-Apple-I-MD-RINFO` is parsed and range-checked before `end_provisioning`; nothing
   reaches the emulator unless the finishing answer is complete and valid.
6. The two provisioning URLs from Apple's lookup answer must be `https`, carry no user
   info and have a host of `apple.com` or below it.
7. The checked URLs are cached for the life of the session (the upstream commit checks the
   field but never sets it).
8. Debug lines per step (HTTP status, duration, sizes, Apple's numeric status, which expected
   fields are present by name), and the two network errors end with what to check.

`anisette_macos/macos.py`, after the same review (findings E-2, E-12, E-13): the file is
largely this fork's own code now; of upstream it keeps the state format and the ADI calls.
`anisette_macos/_emulator_child.py` is new and not from upstream.

1. The emulator runs in a child process per `MacOSADI` instance, started from
   `sys.executable -I _emulator_child.py` on first use. This process never imports the
   emulator. The two talk over the child's standard input and output in length-prefixed
   JSON (no pickle, 4 MiB per message); the saved daemon files, the host UUID and the call
   arguments travel there, never on the command line or in the environment. The child gets
   a reduced environment and this process's `sys.path`.
2. One call at a time, each with a deadline (`_CALL_DEADLINE`, not measured); the awaiting
   coroutine stays cancellable. On the deadline, a cancellation during a call or `close()`
   the process is killed, also while the emulated daemon boots. The child ends itself when
   its pipe closes or a job runs far past the deadline.
3. After a deadline, a cancellation, a crash or any error that is not a status of the
   emulated daemon (`AdidError` with the text `adid returned <code> (...)`, passed on as
   `EmulatorStatusError`), the emulator is discarded. The next call starts a new one from
   the last state known to be good, which is also the only state `adi_pb` hands out.
4. The child reads the binary once, checks its SHA-256 and gives the emulator a private copy
   of exactly those bytes; the copy is removed after the boot.
5. Errors of the child are reported by exception type and source position, never by their
   message; of its stderr only lines of fixed formats are kept (crash frames, its own lines).
6. New: `close()`, `diagnostics()`, `emulator_import_check()` and `emulator_import_failure()`
   (an import of the emulator in a child process), and the errors `EmulatorError`,
   `EmulatorTimeoutError`, `EmulatorBusyError`, `EmulatorClosedError`, `EmulatorStartError`,
   `EmulatorFaultError`, `EmulatorCrashedError`, `EmulatorProtocolError`,
   `EmulatorStatusError`.
7. `_IN_PROCESS_EMULATOR_FOR_TESTS` is a seam for tests only: it runs the child's code on a
   stand-in in threads of the test process. Nothing in the integration sets it.

`../experimental_macos.py` (the account side, adapted from FindMy.py PR #279): two-factor
signalling is normalised in `_gsa_request`, so that the released SRP verification stays in
use (proved by `tests/test_macos_signin.py` against a server that runs Apple's side of the
exchange). The GSA user agent follows the provider. The account uses a separate GSA HTTP
session with force-close connections and keeps normal pooling for MobileMe and reports. New
device client info uses `Mac OS X` rather than `macOS`, following SideStore issue #1745.
Beyond the pull request: `_gsa_request`, `_login_mobileme` and a thin override of
`_gsa_authenticate` check Apple's answers and raise `UnhandledProtocolError` naming the step
and the field; the MobileMe sign-in counts as successful only if the delegate's status is 0
and the top-level status is 0 or absent (FindMy 0.10.2 takes the first non-zero of the two).
`_gsa_request` also names the app (`X-Apple-Client-App-Name`, `X-Apple-I-Client-Bundle-Id`) and
keeps Apple's error code in the message, see `../gsa.py`; the released library does neither.
The locale sent to Apple is the host's only in the form language_REGION, otherwise `en_US`.
`tests/test_macos_library_pin.py` pins the source of the replaced library methods, so that an
upgrade of `findmy` forces a comparison.

Do not replace this subset with the Anisette v2 package globally: legacy
sessions require the installed v1 package. Update source revisions and tests
together. No Apple executable or credentials are distributed here.
