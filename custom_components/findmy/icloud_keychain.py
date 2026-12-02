# pyright: basic
"""Per-attempt compatibility recovery, adapted from the user's find-my-tracker.

Source: server/src/find_my_tracker/integrations/apple/keychain.py.
See _vendor/find-my-tracker-LICENSE.txt. Never enabled as an automatic fallback.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ._vendor.findmy_icloud.keychain.shares import (
    NEEDED_VIEWS,
    fetch_recoverable_shares,
    unwrap_share,
    verify_share_signature,
)

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric import ec

    from ._vendor.findmy_icloud.icloud import AsyncFindMyClient
    from ._vendor.findmy_icloud.keychain.escrow import EscrowRecord

_LOGGER = logging.getLogger(__name__)


async def unlock_compatible(
    client: AsyncFindMyClient,
    record: EscrowRecord,
    passcode: str,
) -> list[ec.EllipticCurvePrivateKey]:
    session = client.session
    peer = await session.recover(record, passcode)
    directory = await session.peer_directory()
    entries = await fetch_recoverable_shares(session._cuttlefish, peer.peer_id)  # noqa: SLF001
    encryption_key = peer.encryption_key()
    alternates = {"signing": peer.signing_key()}
    shares = []
    unknown, authenticated, invalid_signatures = 0, 0, 0
    for entry in entries:
        if entry.view not in NEEDED_VIEWS:
            continue
        sender = directory.get(entry.share.sender)
        if sender is not None and not verify_share_signature(entry.share, sender):
            invalid_signatures += 1
            continue
        missing_sender = sender is None
        if missing_sender:
            unknown += 1
        share = unwrap_share(
            entry,
            encryption_key,
            None if missing_sender else directory,
            alternates=alternates,
            expected_receiver=peer.peer_id,
        )
        if missing_sender and share.plaintext is not None:
            authenticated += 1
        shares.append(share)
    _LOGGER.warning(
        "iCloud keychain compatibility: %d unknown-sender shares tried, %d authenticated; "
        "%d invalid known-sender signatures rejected",
        unknown,
        authenticated,
        invalid_signatures,
    )
    keys = await session.pcs_keys(peer, shares=shares)
    client.use_keys(keys)
    return keys
