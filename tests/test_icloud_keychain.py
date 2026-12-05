"""Real encrypted shares reproduce the working find-my-tracker recovery path."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from custom_components.findmy import icloud_keychain as recovery_module
from custom_components.findmy._vendor.findmy_icloud.cloudkit.proto import cuttlefish_pb2 as cf
from custom_components.findmy._vendor.findmy_icloud.keychain.peers import Peer, PeerDirectory
from custom_components.findmy._vendor.findmy_icloud.keychain.shares import (
    ShareEntry,
    ShareRecord,
    archive_sfies,
    sfies_encrypt,
    share_signed_data,
    unwrap_share,
)
from custom_components.findmy.icloud_import import CloudImportSession

from .offline import install_network_guard


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts = install_network_guard(monkeypatch)
    yield
    assert not attempts


@pytest.fixture
def recovery():
    receiver = ec.generate_private_key(ec.SECP384R1())
    signer = ec.generate_private_key(ec.SECP384R1())
    known = Peer(
        hash="known-sender",
        signing_key=signer.public_key().public_bytes(
            Encoding.DER, PublicFormat.SubjectPublicKeyInfo
        ),
        encryption_key=b"",
        machine_id="",
        model_id="",
    )
    peer = SimpleNamespace(
        peer_id="recovered-device",
        encryption_key=lambda: receiver,
        signing_key=lambda: signer,
    )
    keys = [ec.generate_private_key(ec.SECP384R1())]
    session = SimpleNamespace(
        recover=AsyncMock(return_value=peer),
        peer_directory=AsyncMock(return_value=PeerDirectory(peers={known.hash: known})),
        pcs_keys=AsyncMock(return_value=keys),
        _cuttlefish=object(),
    )
    client = SimpleNamespace(
        session=session,
        use_keys=Mock(),
        unlock=AsyncMock(return_value=keys),
        accessories=AsyncMock(return_value=[]),
        close=AsyncMock(),
    )
    return SimpleNamespace(
        client=client,
        session=session,
        peer=peer,
        receiver=receiver,
        signer=signer,
        keys=keys,
        record=object(),
    )


def encrypted_share(
    recovery, *, sender="unreadable-sender", receiver="recovered-device", view="Manatee"
):
    material = cf.TlkKeyMaterial(uuid="tlk-id", zone_name=view, key_class="tlk", key=b"t" * 64)
    target = recovery.receiver
    share = ShareRecord(
        sender=sender,
        receiver=receiver,
        receiver_public_encryption_key=target.public_key().public_bytes(
            Encoding.X962,
            PublicFormat.UncompressedPoint,
        ),
        wrapped_key=archive_sfies(sfies_encrypt(target.public_key(), material.SerializeToString())),
        signature=b"",
        curve=1,
        epoch=1,
        poisoned=0,
        version=0,
    )
    signature = recovery.signer.sign(share_signed_data(share), ec.ECDSA(hashes.SHA256()))
    return ShareEntry(view=view, share=replace(share, signature=signature), view_keys=[])


async def test_default_path_does_not_use_compatibility(recovery, monkeypatch):
    compatible = AsyncMock(side_effect=AssertionError("must be opt-in"))
    monkeypatch.setattr("custom_components.findmy.icloud_import.unlock_compatible", compatible)
    session = CloudImportSession()
    session.client = recovery.client
    session.records = [recovery.record]
    await session.accessories(0, "PRIVATE-PIN")
    recovery.client.unlock.assert_awaited_once_with(recovery.record, "PRIVATE-PIN")
    recovery.session.recover.assert_not_called()
    compatible.assert_not_called()
    await session.close()


async def test_unknown_sender_compatibility_keeps_cipher_authentication(
    recovery, monkeypatch, caplog
):
    entries = [
        encrypted_share(recovery, view=view) for view in ("Manatee", "ProtectedCloudStorage")
    ]
    directory = await recovery.session.peer_directory()
    assert unwrap_share(entries[0], recovery.receiver, directory).plaintext is None
    monkeypatch.setattr(
        recovery_module, "fetch_recoverable_shares", AsyncMock(return_value=entries)
    )
    session = CloudImportSession()
    session.client = recovery.client
    session.records = [recovery.record]
    await session.accessories(0, "PRIVATE-PIN", True)
    shares = recovery.session.pcs_keys.call_args.kwargs["shares"]
    assert len(shares) == 2
    assert all(s.plaintext is not None and s.view_keys.get("tlk-id") == b"t" * 64 for s in shares)
    assert all(not s.sender_known and not s.sender_verified for s in shares)
    recovery.client.unlock.assert_not_called()
    recovery.session.recover.assert_awaited_once_with(recovery.record, "PRIVATE-PIN")
    recovery.client.use_keys.assert_called_once_with(recovery.keys)
    assert "2 authenticated" in caplog.text
    assert "PRIVATE-PIN" not in caplog.text
    assert "unreadable-sender" not in caplog.text
    await session.close()


@pytest.mark.parametrize("failure", ["other-receiver", "wrong-private-key", "damaged-ciphertext"])
async def test_compatibility_rejects_mismatched_or_unauthenticated_shares(
    recovery, monkeypatch, failure
):
    entry = encrypted_share(recovery)
    if failure == "other-receiver":
        entry = replace(entry, share=replace(entry.share, receiver="other-device"))
    elif failure == "wrong-private-key":
        wrong_key = ec.generate_private_key(ec.SECP384R1())
        recovery.peer.encryption_key = lambda: wrong_key
    else:
        entry = replace(entry, share=replace(entry.share, wrapped_key=b"invalid-ciphertext"))
    monkeypatch.setattr(
        recovery_module, "fetch_recoverable_shares", AsyncMock(return_value=[entry])
    )
    await recovery_module.unlock_compatible(recovery.client, recovery.record, "PRIVATE-PIN")
    shares = recovery.session.pcs_keys.call_args.kwargs["shares"]
    assert len(shares) == 1
    assert shares[0].plaintext is None
    assert not shares[0].view_keys
    assert shares[0].error


@pytest.mark.parametrize("valid_signature", [True, False])
async def test_known_sender_signature_must_verify(recovery, monkeypatch, valid_signature):
    entry = encrypted_share(recovery, sender="known-sender")
    if not valid_signature:
        entry = replace(entry, share=replace(entry.share, signature=b"bad-signature"))
    monkeypatch.setattr(
        recovery_module, "fetch_recoverable_shares", AsyncMock(return_value=[entry])
    )
    await recovery_module.unlock_compatible(recovery.client, recovery.record, "PRIVATE-PIN")
    shares = recovery.session.pcs_keys.call_args.kwargs["shares"]
    if valid_signature:
        assert len(shares) == 1
        assert shares[0].sender_verified
    else:
        assert shares == []


async def test_unrelated_views_are_not_used(recovery, monkeypatch):
    monkeypatch.setattr(
        recovery_module,
        "fetch_recoverable_shares",
        AsyncMock(return_value=[encrypted_share(recovery, view="Passwords")]),
    )
    await recovery_module.unlock_compatible(recovery.client, recovery.record, "PRIVATE-PIN")
    assert recovery.session.pcs_keys.call_args.kwargs["shares"] == []
