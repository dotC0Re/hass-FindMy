# Experimental macOS backend sources

The installed `findmy==0.10.2` and `anisette==1.2.4` packages are unchanged.

The backend was contributed by myTselection in PR dotC0Re/hass-FindMy#2 (commits `06ac237`,
`9e94e1a`, `6e49072`) and taken over on 2026-12-06 without that PR's iCloud Keychain import.

- `anisette_macos/`: MIT-licensed subset of
  [sacca97/Anisette.py](https://github.com/sacca97/Anisette.py), commit
  `627c9c663062bd872182b653113759c9d66b7e13` (upstream PR #6).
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
  Its metadata declares GPL-2.0-only; it is not copied into this directory.

Local adaptations: private namespace; Android/remote/synchronous provider code
omitted; the emulator is imported on first use, not when `macos.py` loads;
explicit local binary path (no default path or environment variable) with
mandatory SHA-256 validation and no binary downloads; provisioning status checked before reading secrets; account
2FA normalization performed in `_gsa_request` so released SRP verification stays
in use. The account GSA user agent follows the provider instead of remaining
hardcoded. The account uses a separate GSA HTTP session with force-close
connections, retaining normal pooling for MobileMe and reports. New device client
info uses `Mac OS X` rather than `macOS` following
SideStore issue #1745. Existing saved identities are not rewritten.

Do not replace this subset with the Anisette v2 package globally: legacy
sessions require the installed v1 package. Update source revisions and tests
together. No Apple executable or credentials are distributed here.
