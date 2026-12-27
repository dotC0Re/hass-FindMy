# FindMy - Home Assistant integration

Experimental custom integration to provide device tracker entities for FindMy Network-enabled devices.

This is a fork of [malmeloo/hass-FindMy](https://github.com/malmeloo/hass-FindMy). Please report issues with
this fork at [dotC0Re/hass-FindMy](https://github.com/dotC0Re/hass-FindMy/issues).

A detailed code review with known security and stability issues is available in
[docs/CODE_REVIEW.md](docs/CODE_REVIEW.md). The verified findings, the fix strategy and the
dependency analysis are in [docs/REFACTORING_STRATEGY.md](docs/REFACTORING_STRATEGY.md). What has
been fixed so far, and what is still open, is listed in [docs/STATUS.md](docs/STATUS.md).

## Setting up

1. Add `https://github.com/dotC0Re/hass-FindMy` to HACS as a custom repository (category: Integration) and
   install the `FindMy` integration, then restart Home Assistant.
2. Add the integration under Settings, Devices & services and add your tracker devices. A device needs
   the keys of the accessory: a `.plist` or `.json` key file, which is usually exported from a Mac that
   the accessory is paired with (for example with OpenTagViewer, export-findmy or the tools of
   [FindMy.py](https://github.com/malmeloo/FindMy.py)). Tags that you flashed yourself (OpenHaystack,
   macless-haystack) have their keys at hand; pick the matching device type when you add them.
3. An Apple account is optional. Without one, rolling-key accessories such as AirTags are still
   recognised by Home Assistant Bluetooth (local presence, signal strength and battery, see below); only
   the locations reported by the Find My network need an account. Signing in with an Apple account does
   not work with the released library at the moment; see "If Apple rejects the sign-in".
   1. When adding an account, you will need to specify an anisette server, or leave the field empty to
      use the integrated provider. A public server might start throwing errors after a while, so private
      servers are preferred.

## Switching from the original integration

Both integrations use the domain `findmy`, so only one of them can be installed. Make a backup
first, and keep the key files of your devices (`.plist` or `.json`) at hand.

**Replacing the files and keeping the entries.** If the folder `custom_components/findmy` is
replaced while your entries exist (by hand, or with a store that lets you swap the repository
under existing entries), the entries are taken over on the next start: stored passwords are
removed (see below) and everything else stays. This path is covered by tests only; nobody has
reported it from a running system yet.

**Through the integration marketplace of Home Assistant 2026.11.** As observed on one
installation with Core 2026.11.2, the marketplace does not uninstall an integration while its
domain has any config entry, a disabled one included, and does not install a second repository
for a domain whose folder another repository owns. What worked there:

1. Delete all FindMy entries (devices and accounts).
2. Uninstall the original integration and remove its repository.
3. Add `https://github.com/dotC0Re/hass-FindMy` and install it.
4. Restart Home Assistant.
5. Add your devices again with the same key files, and your account if you use one.

What to expect after these steps:

- The entities of a device come back with their entity ids, their settings (such as being
  disabled) and their device, because all of these are derived from the identifier in the key
  file. Automations and dashboards keep working.
- A name you gave a device in Home Assistant is replaced by the name from the key file. Rename
  the device again.
- The entries are new, so nothing is carried over from the old ones: an account signs in again
  with password and 2FA code, as a new device.


The integration keeps the session of your Apple account, not its password. When Apple ends the
session, Home Assistant asks you to sign in again with password and 2FA code (re-authentication);
there is no silent sign-in in the background. Signing in again keeps the device identity of the
account, so Apple should not announce a new device each time; to start over with a new identity,
remove the account and add it again. Entries created by older versions are cleaned
automatically on the next start. That includes disabled entries, as soon as at least one entry of
the integration is loaded. The session tokens themselves are still
stored in the config entry, and are part of every backup.

Going back to the original integration: restore a backup made before the switch. Without one the
entries load there, but an account without a stored password fails for good once its session
expires and has to be removed and added again.

## If Apple rejects the sign-in

The form shows what Apple answered, and the log has the same text as a warning. A wrong e-mail
address or password is only one possible reason. If both are right, do not keep trying: every
attempt registers a new emulated device with Apple, and repeated failures can get an account
locked. Please open an issue with Apple's answer instead.

Since October 2026 Apple turns away sign-ins of the FindMy.py library for many accounts, whatever
Anisette provider is used ("This action cannot be completed at this time."). The library's
authors are working on it; see [FindMy.py #278](https://github.com/malmeloo/FindMy.py/issues/278).
The default Android backend remains affected. The experimental macOS option below
provides an alternative that still needs live verification. Local Bluetooth tracking
does not need an account and is not affected.

Since 2026-12-25 Apple is also reported to reject every sign-in that does not name the app it comes
from, with error -20970 ("Your account information was entered incorrectly"), before it checks the
password. The integration names itself since version 2026.12.8. A mistyped e-mail address gets the
same answer. After that many report error -29004: Apple turns away most newly made emulated devices,
whatever the account. The form has a text of its own for both. The integration does not try one new
device after the other, as some other tools do, because each one is registered with Apple.

If the form says that Apple did not process the request (HTTP 429 or 5xx), Apple's server turned the
request away without looking at it. Your password or code is probably fine: wait a while and try again
then. The integration never repeats such a request by itself.

If it says that Apple refused the access to iCloud, the password and the code were right and only the
last step failed. The form quotes what Apple says about it. Others report this for Apple accounts that
were never used on an Apple device.

## Integrated Anisette provider

Without a remote Anisette server the integration emulates one, which needs a library bundle from
the server of the `anisette` package. The bundle is downloaded once, kept as
`.storage/findmy.anisette_libs` in your configuration directory and checked before every use
against a checksum of the libraries in it, recorded at that first download. A damaged file is
repaired from a download that matches this checksum. If the check fails for good, the error names
the file; deleting it accepts a newly downloaded bundle.

## Experimental macOS Anisette backend

An opt-in implementation of FindMy.py PR #279 is available. It preserves existing
sessions and requires a separately supplied, checksum-verified Apple macOS binary.
See [setup, session handling and rollback](docs/EXPERIMENTAL_MACOS.md) before enabling
**Use experimental macOS Anisette backend** in the account's advanced options.
This backend has not been verified against Apple by this fork.

## Debug logs

"Enable debug logging" covers the integration and the FindMy.py library. The credentials of a
remote Anisette URL (`https://user:password@...`) are removed from their log lines, and the lines
about a fetch name the device and the time of a report, not its position. The `anisette`
package behind the integrated provider is left out on purpose: its debug lines contain the
provisioning secrets of the emulated device. Do not set its logger to debug for a log you share.

Every entry also offers "Download diagnostics". The file holds versions, the kind of entry and
Anisette backend, counts, the time, duration and error type of the last fetch and, for the
experimental macOS backend, the state of the binary, the emulator and its process. It is built
from an allow-list and contains no Apple ID, password, token, key, device identifier or URL.

## Increasing the update frequency

By default, the integration will only use your account to fetch for updates once per 15 minutes. This is to
reduce the risk of being banned by Apple. If you want to increase the tracker update frequency, it is possible
to add additional accounts. These accounts will divide the available time; 2 accounts will generate updates every
7.5 minutes, 3 will update every 5 minutes, etc.

Nothing is fetched while Home Assistant starts; the first fetch is planned once the start is over. Local
Bluetooth tracking does not wait for that.

The limit is kept across restarts and reloads. If Home Assistant restarts shortly after a fetch, the first
fetch waits until 15 minutes have passed since the last one of that account. Until then the trackers show
the last location known before the restart, with its original timestamp. That location is kept in
`.storage/findmy.last_reports` inside your Home Assistant configuration directory.

A fetch that fails (Apple not reachable, a session that expired) shows in the sensors of the account.
Trackers and sensors of a device stay available as long as anything is known about it. Calling
`homeassistant.update_entity` on an entity of this integration does not fetch from Apple.

## Local Bluetooth tracking

Rolling-key accessories such as official AirTags can also be detected by Home Assistant Bluetooth adapters and
ESPHome Bluetooth proxies. Local detections update independently of the 15-minute Find My network polling interval.

The tracker has no `battery_level` attribute (Home Assistant deprecated it for trackers); use the
battery sensors of the device instead.

Each rolling-key device has options (the cogwheel of its entry, "Configure"):

- **Away timeout**: the accessory is reported away when Home Assistant Bluetooth has not heard it for
  this long (default 10 minutes).
- **Bluetooth adapters and proxies**: count only advertisements heard by the chosen scanners, for
  example the proxies inside your home, so that a proxy at the far end of the garden or in a
  neighbouring flat does not report the tag as present. Leave the list empty to count them all. A proxy
  that is offline at the moment stays in the list. The presence sensor shows the chosen scanners in its
  `sources` attribute. The option applies to the presence sensor and its signal strength; the device
  tracker still follows every scanner, and a change takes effect for sightings that come in afterwards
  (an earlier sighting by a scanner you removed counts until the away timeout has passed).

The device tracker exposes the confirmed current address in `mac_address` and adds these attributes:

- `local_detected_at`
- `local_rssi`
- `local_source`
- `local_state` (`nearby` or `separated`)
- `local_battery` (`Full`, `Medium`, `Low`, or `Very Low`)
- `local_key_candidates`

An accessory that was without power for more than a week continues with the key it stopped at, far behind
the clock. It is recognised again from the keys around its last sighting: a day's worth below it and up to
90 days' worth above. These are derived in the background over a few local refreshes, so it can take a
little while until it shows up.

The entities of a device do not become unavailable when a fetch from Apple fails or no account is set up.
What is known about a device stays as it is, and what is not known shows as unknown. The state of the
Apple account is shown by the account sensors.

Local presence is not a security feature. Bluetooth advertisements are not authenticated: someone who
records an advertisement of a tag can send it again near one of your scanners up to about 36 hours later,
and the tag then counts as present although it is not. Use presence for reminders and checks, not to
unlock doors or to disarm an alarm system.

All key matching happens inside Home Assistant. Local presence tracking therefore continues without an internet
connection after the rolling-key accessory has been imported, although remote Find My network locations still
require an Apple account and internet access.
