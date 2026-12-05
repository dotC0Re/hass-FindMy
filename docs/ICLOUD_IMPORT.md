# Importing accessories from iCloud

The **Import from iCloud without a Mac (experimental)** device type retrieves
keys for accessories already paired to your Apple Account. No Mac or macOS VM
is needed for this route. This integration has not been live-tested against Apple;
its tests use synthetic keys and fake network services.

## Requirements and setup

1. Pair the AirTag using Apple's Find My app first. This flow does not pair hardware.
2. Have the Apple Account password, a working second factor, and the screen-lock
   passcode or login password of an existing device with a usable iCloud Keychain
   recovery record. The selected recovery device can be an iPhone; it need not be a Mac.
3. If an Apple Account is already configured with the experimental macOS backend,
   enter the same email and leave the importer's Anisette URL blank. The importer
   restores a copy of that account's provisioned Mac identity using the already
   supplied CoreADI binary; no server or new emulator provisioning is needed.
   A blank URL also reuses a matching account's remote server. Otherwise, supply
   a trusted server compatible with FindMy.py's remote provider. An existing account
   using the default Android provider is not automatically reused by this flow.
4. Add a FindMy device and select **Import from iCloud without a Mac (experimental)**.
   Follow the sign-in, 2FA and recovery-device forms. Read and acknowledge the
   recovery-limit warning before entering a device passcode, then choose your tags.
5. Add an Apple Account entry separately for Find My network location polling.
   Bluetooth tracking can operate without that account entry.

Select one or more accessories in the final form to add them with one sign-in
and one keychain recovery. Each selected accessory becomes its own tracker entry.
Existing trackers are skipped using their master key, including trackers previously
imported by file; repeated keys in the selection are added only once. If adding a
tracker fails after others have been added, the selection can be retried within
the same open setup flow without another Apple sign-in. Already added trackers
are skipped. Cancelling setup discards any retrieved keys that were not saved.
The imported tracker
uses the ordinary rolling-key format and existing Bluetooth and location logic.
Key alignment is preserved when Apple supplies it. A nearby Bluetooth detection
can help when alignment is missing.

Apple may refuse the sign-in or key retrieval. Complete any account setup or
terms acceptance using Apple's own interface; this importer never accepts terms
automatically. Shared accessories and some device types may not be returned or
decryptable. There is no automatic passcode retry.

## Recovery-attempt history and Apple's limits

Apple limits escrow recovery attempts. A recovery failure can be a protocol or
compatibility problem even when the passcode is correct. Verify the selected
device and passcode on that Apple device first; do not guess or repeatedly retry.
Before showing the passcode field, the importer requires acknowledgement of this
warning and displays the remaining **local** submission budget.

This installation permits at most **three recovery submissions per Apple Account**,
shared across all recovery devices and import flows. The history survives cancelling
setup, removing trackers, signing in again and restarting Home Assistant. Successful,
failed, timed-out and interrupted submissions all count. There is no automatic
expiry or reset after success: Apple's reset rules are not known to this importer.
Use bulk selection to import several accessories from a single recovery.

This is a conservative local guard, **not Apple's remaining allowance**. Attempts
made before this tracking was added, through other tools, or from other Home Assistant
installations are unknown. Apple Account aliases are not linked automatically.
Three locally available submissions do not establish that any further attempt is safe.

The history is kept at `.storage/findmy.icloud_recovery_attempts`. It contains only
hashed, normalized account identifiers and UTC timestamps, not email addresses,
passcodes, authentication tokens or recovered keys. Hashes are pseudonymous: someone
who knows the email can calculate its identifier. Each submission is atomically saved
and flushed to disk **before** recovery is dispatched. Concurrent flows share one
lock; cancellation while saving cannot undo a reservation. A cancelled operation can
therefore consume a local submission even if it never reached Apple.

Recovery is blocked once the local limit is reached, or if existing history cannot
be read or a new attempt cannot be saved. Corrupt or unsupported history is preserved
for repair, rather than reset. Keep this file in backups and restore current history
alongside the integration. Deleting it, restoring an older backup or moving to a new
installation can lose local history; none of those actions resets Apple's allowance.
There is deliberately no reset button. Do not remove the history just to retry.

## Recovery succeeds but no keychain keys are returned

Some accounts contain peers whose signing keys the pinned library cannot read.
Normal recovery can then complete with a device passcode while producing no
usable Find My keys. The importer now reports this explicitly and keeps the
recovery form open, instead of trying to decrypt accessories with no keys and
showing only a generic `KeychainSessionError`.

The passcode form offers **Compatibility: allow unidentified key-share senders**,
off by default. This is adapted from the working `find-my-tracker` checkout's
`integrations/apple/keychain.py` and corresponds to its
`KEYCHAIN_ALLOW_UNVERIFIED_SENDERS=true` setting. Select it deliberately for a
recovery attempt if needed; the importer never enables it automatically.

With this option, shares whose sender cannot be identified can be tried, so their
sender authenticity is not established. Recipient matching and ciphertext
authentication under the recovered private keys still run. Known senders with
invalid signatures are rejected. Only the `Manatee` and `ProtectedCloudStorage`
views needed by Find My are considered. No keychain peer, escrow record or trust
membership is created. The option and passcode are not saved to the tracker.

Logs report the failed operation and a fixed error reason, plus numeric counts
for compatibility recovery. They never include the passcode, raw recovery
responses, sender identifiers or recovered private keys. An empty recovery is
not treated as proof of a wrong passcode; another submission still consumes a
persistent local recovery attempt and remains subject to Apple's own limit.

## Stored data and cleanup

The Apple password is kept in memory while the temporary account needs it to
request keychain tokens. The passcode is submitted only for the chosen recovery
attempt. Neither is written to storage or included in flow logs. Protocol logs
from the isolated experimental library are suppressed, including at debug level.

Reusing the experimental macOS backend copies only its device ids and Anisette
provisioning state from the matching account. The importer does not copy its
password, account details or report tokens and does not modify that account entry
or its live sessions. Keychain access still requires a temporary sign-in because
the saved report session does not provide the fresh keychain authentication needed.
The saved Mac identity is not duplicated into a separate import-identity file.

For the remote-server route, before contacting Apple a logged-out synthetic device identity is saved under
`.storage/findmy.icloud_identity_<sha256-of-normalized-email>`. It contains device
ids, a synthetic serial and the Anisette URL (including credentials if the URL has
them). It contains no Apple password, Apple account session tokens, device passcode
or keychain recovery keys. Reusing the identity and the same Anisette URL avoids
inventing a new device identity on every import; Apple may still show sign-in notices.
The importer does not announce a trusted device, join the keychain trust circle,
create an escrow recovery record, rename an accessory, or delete an Apple record.

On success the account and keychain client are closed before accessory selection.
Only the selected accessory's keys are saved in its Home Assistant config entry;
the other accessories remain in flow memory until selection or cancellation.
Cancelling setup or stopping Home Assistant closes the temporary worker and clients.
Config entries and the identity files are included in Home Assistant backups.
Treat imported accessory keys as credentials that grant access to that tag's locations.

To deliberately change Anisette servers, stop Home Assistant, back up and remove
the corresponding `findmy.icloud_identity_...` file, then restart and import again.
This creates a different synthetic identity on the next import and may add an entry
to Apple's device list. Removing local identity data does not remove any account
device registration already held by Apple. The identity file is independent of the
tracker entry and remains after removing a tracker.

## Implementation and upstream sources

The importer uses the Python iCloud implementation from
[parawanderer/FindMy.py](https://github.com/parawanderer/FindMy.py), pinned at
`37d5ca0b4ab0143e53ca158d61cf6d5e18bd6ba8`, which is also used by
[OpenTagViewer's exporter](https://github.com/parawanderer/OpenTagViewer).
The MIT source, license and provenance are under `_vendor/findmy_icloud`.
Its imports and generated protobuf module names have been relocated so it can
coexist with the installed FindMy 0.10.2. Existing account and tracker code continues
to use the installed library; the new importer only passes serialized accessory
data into that library after validation. `protobuf>=5.28.1,<8` allows Home Assistant
to select its own constrained runtime: the development lock uses 6.32.0 for the
minimum tested Core release, while newer Core releases can require 7.x.
No upstream dependency is downloaded at import time.

If setup reports `Requirements for findmy not found: ['protobuf==6.32.0']`,
replace the integration files with version 2026.11.7 or later and restart Home
Assistant. The older manifest pinned a runtime that conflicts with newer Core
constraints. Keep Home Assistant's protobuf version; do not force a downgrade.
