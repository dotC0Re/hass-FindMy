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
   no Git executable is required. The archive is checked against a SHA-256 recorded in
   the integration before anything of it is unpacked or built; what the build and the
   emulator pull from PyPI (setuptools, unicorn, certifi) is not covered by that check.
   After the install, unicorn is put back to 2.1.4 and certifi to the version Home
   Assistant had before.
   Once the emulator is installed from the pinned archive, later starts do not install it
   again and do not need GitHub, as long as Home Assistant's Python environment stays the
   same. On Home Assistant OS and in the official container a Core update replaces that
   environment, so the first start after every update installs the emulator again and
   needs GitHub and PyPI once more. If Home Assistant runs with `--skip-pip`, it never
   installs the emulator; the account then fails with a message that says so.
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
- To switch back, remove the experimental account entry and add the account again
  with the previous provider. Home Assistant only offers a re-authentication, where
  the option could be unticked, once the session of an entry has expired; it cannot
  be started on demand. Switching providers cannot reuse provisioning data across
  platforms. Do not delete working legacy entries or `.storage/findmy.anisette_libs`.
- To remove the backend altogether, remove the experimental entries and delete
  `CoreADI.x86_64`. The `macos-adi-emulator` package stays in Home Assistant's Python
  environment until that is replaced; nothing imports it then.
- The emulator package also installs a command `macos-adi-emulator`. Do not run it:
  it registers a new device with Apple on its own and writes that device's secrets
  to the home directory of the user who runs it. The integration never calls it.
- Older integration versions cannot read experimental entries. Before downgrading,
  remove experimental account entries or restore a backup from before enabling
  them. Keep tracker keys and existing legacy sessions.

The binary and saved provisioning state must remain available after restart.
Config entries and `.storage` are normally included in Home Assistant backups;
protect those backups as credentials. Apple's binary lies under `.storage` too and is
therefore part of every such backup, including copies that are uploaded elsewhere.
Do not publish debug dumps of the emulator.

## How the emulator runs, and what that means

The emulator runs in a process of its own per experimental account, started by Home
Assistant when the account first needs it and stopped with the account. Each call has a
time limit of 90 seconds, a guess that nothing was measured against; after a call that runs
out of time or fails, the process is killed and a new one is started from the last state
that was known to be good. A fault in the emulator's native library (Unicorn) ends that
process, not Home Assistant; the entry then shows how the process ended. The process costs
memory: one more Python interpreter with Unicorn per experimental account, an amount that
was not measured. It runs as the same user as Home Assistant and can read what Home
Assistant can read, so it contains crashes and hangs, not hostile code. Every setup attempt
that gets as far as Apple registers a new emulated Mac for the Apple ID.

## Verification and troubleshooting

Offline tests mock the Apple HTTP exchanges and emulator; they must never provision
a real machine. Live acceptance requires a deliberate sign-in, 2FA, a successful
report fetch, and a restart followed by another fetch with the same identity.
Do not repeatedly retry an Apple rejection: new setup attempts create new devices.

Two aids show where an attempt stopped:

- **Debug logging.** Switch on "Enable debug logging" on the integration's page, repeat the
  step once, switch it off again and read the downloaded log. Every stage writes what it
  did, how long it took and how it ended: the check of the binary, the installation, the
  start of the emulator process and each of its calls, the provisioning steps with HTTP
  status and Apple's numeric status, and the sign-in steps. The lines carry status codes,
  durations, sizes and the names of fields, never their values, so the log can be attached
  to an issue. When the emulator process crashed, the frames of the crash are in the log.
- **Diagnostics.** "Download diagnostics" in the menu of the account entry gives a file with
  the versions (integration, Home Assistant, Python, FindMy, emulator, unicorn), whether the
  binary is present and matches, the state of the installation, counts and durations of the
  header requests, the last failure with its step, and what is known about the emulator
  process (started, discarded, last exit status, the last frames of a crash). It contains
  no Apple ID, password, token, device identifier or saved state.

- **Error -20970 or -29004:** Apple rejected the sign-in before it checked the password.
  Both are reported by many projects since 2026-12-25, see "If Apple rejects the sign-in"
  in the README. -29004 is about the emulated Mac; signing in again with the same one is
  reported never to help, and a new one is reported to be refused most of the time.
- **Missing/unsupported binary:** check the configuration path, read permissions
  and exact SHA-256. No Apple request has been made for this failure.
- **Backend and remote URL selected together:** clear the remote URL or disable
  the experimental option.
- **Emulator installation failure, or "not installed yet":** the form waits at
  most a minute for the installation and then says that it may still be running;
  it goes on in the background, so submit the form again a few minutes later. If
  it failed, check GitHub/PyPI access and the dependency installation log. During
  startup, Home Assistant retries the account setup by itself, three installations
  at most per run; after that the entry shows the reason and a restart tries again.
  No Apple sign-in has been attempted.
- **Emulator missing or not starting:** the emulator is not installed (for example
  with `--skip-pip`), cannot be imported on this host, or failed before anything was
  sent to Apple. The message names the case and the type of the error. Trying again
  does not help until the installation changes.
- **Emulator process crashed or ran out of time:** the message says during which call,
  and the exit status or signal (for example `SIGSEGV`, or `SIGKILL` when the system ran
  out of memory) or that the process was killed after 90 seconds. The next request starts
  a new process from the last good state, so a single occurrence heals itself. If it
  repeats, attach the diagnostics file: it shows where the process stopped.
- **Saved state cannot be used:** the stored state of the emulated Mac is damaged.
  Re-authentication cannot repair it and does not replace it on its own: remove the
  entry and add the account again, which registers a new emulated device.
- **Provisioning failure:** the message names the step (looking up the URLs,
  starting, finishing) and what was wrong with Apple's answer, with Apple's numeric
  status at most, never a value from the answer. Stop retrying and report that
  message, the integration version and the host architecture.
- **Initialization failure:** report the exception type, host and Python version.
  Do not substitute another Apple binary or disable checksum verification.
- **Missing Find My token:** the existing token validation still refuses to create
  an account without `searchPartyToken`; a successful password exchange alone is
  insufficient.

Source revisions and local adaptations are recorded in
[`SOURCES.md`](../custom_components/findmy/_vendor/SOURCES.md).
