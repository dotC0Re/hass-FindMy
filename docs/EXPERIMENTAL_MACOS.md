# Experimental macOS Anisette backend

This opt-in backend adapts [FindMy.py PR #279](https://github.com/malmeloo/FindMy.py/pull/279)
and [Anisette.py PR #6](https://github.com/malmeloo/Anisette.py/pull/6). It emulates
Apple's macOS ADI daemon instead of the Android libraries used by the default
integrated provider. Apple can change its authentication requirements; successful
offline tests do not establish that Apple currently accepts a new sign-in.

## Install and supply the binary

1. Install this version of the integration and restart Home Assistant. The manifest
   keeps FindMy 0.10.2 and anisette 1.2.4 for existing accounts. The separately
   pinned macOS emulator is installed only when an experimental account is set up
   or restored, after the supplied binary passes validation. Legacy and remote
   accounts do not install it. Installation needs access to GitHub and PyPI;
   no Git executable is required.
2. Obtain the **x86_64 Mach-O executable** of Apple's macOS ADI daemon from a
   macOS installation/image you have access to. Upstream identifies the supported
   executable as the x86_64 slice of `/usr/libexec/adid` from macOS 26.7.1
   (25G241). The hash below is authoritative: a different version, a universal
   binary, an arm64 slice, an APK, or an Android `.so` archive will not work.
   The Apple executable is not included or downloaded by this integration.
3. On a Mac, if the source is a universal executable, inspect/extract it with:

   ```sh
   lipo -info /path/to/adid
   lipo /path/to/adid -thin x86_64 -output CoreADI.x86_64
   shasum -a 256 CoreADI.x86_64
   ```

   If it is already a thin x86_64 executable, copy it as `CoreADI.x86_64` instead.
   Required SHA-256:

   ```text
   4b6b320f08edcf5d65ed1141399b76a8d9323fee2045c577c5d2f30f35a5dae1
   ```

4. Create `.storage/findmy` inside your Home Assistant configuration directory and
   copy the file to `.storage/findmy/CoreADI.x86_64`. For HA OS and standard Docker
   installations this is `/config/.storage/findmy/CoreADI.x86_64` **inside Home
   Assistant**. For Core installations use the configuration directory passed to
   Home Assistant. Use a file-transfer method that can access hidden directories.
   The Home Assistant process must be able to read it; execute permission is not
   required because Unicorn emulates the file. This code does not use the
   `MACOS_ADI_BINARY` environment variable: the explicit configuration path wins.
5. Add a FindMy Apple Account. Under **Advanced options**, enable **Use experimental
   macOS Anisette backend** and leave **Remote Anisette URL** empty. Complete 2FA.
   A missing or wrong binary stops the flow before any contact with Apple.

The executable targets x86_64; it runs through Unicorn rather than executing
natively on the Home Assistant host. Linux x86_64 has an upstream report of
successful sign-in and location fetching. Other hosts, including ARM boards,
need testing for compatibility, memory use and sign-in time. A Mac is not needed
at runtime, but access to the supported Apple executable is required.

## Sessions, reauthentication and rollback

- Existing accounts remain on their saved legacy or remote provider. Installing
  this backend does not reprovision, sign in, or rewrite those accounts.
- Experimental accounts store a distinct `aniMacOSExperimental` provider marker,
  version, device identity, daemon filesystem, host UUID and routing information
  in the existing account config entry. The password is removed as usual.
- Restart restores that identity and existing login tokens. Reauthentication
  suggests the macOS option again and preserves the saved macOS identity. Invalid
  macOS state produces an error instead of falling back to a new machine.
- Switching an account from Android/remote to macOS at reauthentication creates
  a new emulated device. Prefer testing with a separate account entry; back up
  Home Assistant first. Existing account entries for the same Apple ID cannot
  coexist, so a separate test entry needs a different Apple ID.
- To switch back, disable the experimental option when reauthenticating, or
  remove only the experimental account entry and add it with the previous
  provider. Switching providers cannot reuse provisioning data across platforms.
  Do not delete working legacy entries or `.storage/findmy.anisette_libs`.
- Older integration versions cannot read experimental entries. Before downgrading,
  remove experimental account entries or restore a backup from before enabling
  them. Keep tracker keys and existing legacy sessions.

The binary and saved provisioning state must remain available after restart.
Config entries and `.storage` are normally included in Home Assistant backups;
protect those backups as credentials. Do not publish debug dumps of the emulator.

## Verification and troubleshooting

Offline tests mock the Apple HTTP exchanges and emulator; they must never provision
a real machine. Live acceptance requires a deliberate sign-in, 2FA, a successful
report fetch, and a restart followed by another fetch with the same identity.
Do not repeatedly retry an Apple rejection: new setup attempts create new devices.

- **Missing/unsupported binary:** check the configuration path, read permissions
  and exact SHA-256. No Apple request has been made for this failure.
- **Backend and remote URL selected together:** clear the remote URL or disable
  the experimental option.
- **Emulator installation failure:** check GitHub/PyPI access and the dependency
  installation log. During startup, Home Assistant automatically retries account
  setup after an installation failure. During a new-account setup, restart Home
  Assistant before retrying; its dependency manager remembers failed installs.
  No Apple sign-in has been attempted.
- **Provisioning rejection:** the warning includes Apple's numeric status only.
  Stop retrying and report that code, integration version and host architecture.
- **Initialization failure:** report the exception type, host and Python version.
  Do not substitute another Apple binary or disable checksum verification.
- **Missing Find My token:** the existing token validation still refuses to create
  an account without `searchPartyToken`; a successful password exchange alone is
  insufficient.

Source revisions and local adaptations are recorded in
[`SOURCES.md`](../custom_components/findmy/_vendor/SOURCES.md).
