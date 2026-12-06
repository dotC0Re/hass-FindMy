# pyright: basic, reportAttributeAccessIssue=false, reportArgumentType=false
"""The library's whole sign-in against the experimental account, with a fake Apple.

The fake runs the server half of Apple's SRP variant, so FindMy's released _gsa_authenticate
runs unchanged from the first request to the check of the server's proof (M2), through the
two-factor step and the MobileMe sign-in. This is what backs the claim in
_vendor/SOURCES.md that normalising the two-factor signal keeps the released SRP verification
in force. Nothing leaves the process.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import plistlib
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import srp._pysrp as srp
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from findmy import AsyncAppleAccount, LoginState, util
from findmy.errors import InvalidCredentialsError, UnhandledProtocolError
from findmy.util import crypto
from findmy.util.http import HttpResponse

from custom_components.findmy import config_flow
from custom_components.findmy import experimental_macos as mac
from custom_components.findmy._vendor.anisette_macos import macos

from .offline import install_network_guard

USER = "signin@example.com"
PASSWORD = "correct horse battery"
GSA = AsyncAppleAccount._ENDPOINT_GSA
MOBILEME = AsyncAppleAccount._ENDPOINT_LOGIN_MOBILEME
TD_REQUEST = AsyncAppleAccount._ENDPOINT_2FA_TD_REQUEST
TD_SUBMIT = AsyncAppleAccount._ENDPOINT_2FA_TD_SUBMIT
SECOND_FACTOR_SPD = {"adsid": "ADSID", "GsIdmsToken": "IDMS-TOKEN", "acname": USER}
SIGNED_IN_SPD = {
    "adsid": "ADSID",
    "acname": USER,
    "t": {"com.apple.gs.idms.pet": {"token": "PET"}},
}
MOBILEME_OK = {
    "status": 0,
    "dsid": "1234",
    "delegates": {
        "com.apple.mobileme": {
            "status": 0,
            "service-data": {"tokens": {"searchPartyToken": "find-my-token"}},
        }
    },
}


@pytest.fixture(autouse=True)
def network_guard(monkeypatch):
    attempts = install_network_guard(monkeypatch)
    yield
    assert not attempts


@pytest.fixture
def binary(tmp_path, monkeypatch):
    path = tmp_path / "CoreADI.x86_64"
    path.write_bytes(b"fake-macos-binary")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(mac, "BINARY_SHA256", digest)
    monkeypatch.setattr(macos, "_BINARY_SHA256", digest)
    return path


@pytest.fixture(autouse=True)
def emulator(monkeypatch):
    def create(*, binary, host_uuid):
        daemon = MagicMock()
        daemon.host_uuid = host_uuid
        daemon.stubs.files = {}
        daemon.is_machine_provisioned.return_value = True
        daemon.request_otp.return_value = (b"machine-id", b"otp")
        return daemon

    monkeypatch.setattr(
        macos, "_IN_PROCESS_EMULATOR_FOR_TESTS", lambda: SimpleNamespace(Adid=create)
    )


def _encrypt_spd(key: bytes, spd: dict[str, Any]) -> bytes:
    # The inverse of findmy.util.crypto.decrypt_spd_aes_cbc.
    ek = hmac.new(key, b"extra data key:", hashlib.sha256).digest()
    iv = hmac.new(key, b"extra data iv:", hashlib.sha256).digest()[:16]
    padder = padding.PKCS7(128).padder()
    raw = padder.update(plistlib.dumps(spd)) + padder.finalize()
    encryptor = Cipher(algorithms.AES(ek), modes.CBC(iv)).encryptor()
    return encryptor.update(raw) + encryptor.finalize()


@dataclass
class Round:
    """How the fake answers one "complete" request."""

    status: dict[str, Any]
    m2: str = "good"  # "good", "bad" or "missing"
    spd: dict[str, Any] | None = None  # None: no spd at all


@dataclass
class FakeApple:
    """Apple's sign-in endpoints, answering from a script of rounds."""

    rounds: list[Round]
    mobileme: dict[str, Any] = field(default_factory=lambda: dict(MOBILEME_OK))
    salt: bytes = b"0123456789abcdef"
    iterations: int = 1000
    calls: list[tuple[object, str, str, dict[str, Any]]] = field(default_factory=list)
    verifier: Any = None

    def __post_init__(self) -> None:
        password = crypto.encrypt_password(PASSWORD, self.salt, self.iterations, "s2k")
        # Built as the client derives x: the library's SRP user has an empty name.
        x = srp.gen_x(srp._hash_map[srp.SHA256], self.salt, USER, password)
        prime, generator = srp.get_ng(srp.NG_2048, None, None)
        self.v = srp.long_to_bytes(pow(generator, x, prime))

    async def request(self, session, method, url, **kwargs) -> HttpResponse:
        self.calls.append((session, method, url, kwargs))
        if (method, url) == ("POST", GSA):
            return self._gsa(plistlib.loads(kwargs["data"])["Request"])
        if (method, url) in {("GET", TD_REQUEST), ("GET", TD_SUBMIT)}:
            return HttpResponse(200, b"")
        if (method, url) == ("POST", MOBILEME):
            return HttpResponse(200, plistlib.dumps(self.mobileme))
        msg = f"unexpected request {method} {url}"
        raise AssertionError(msg)

    def _gsa(self, body: dict[str, Any]) -> HttpResponse:
        if body["o"] == "init":
            self.verifier = srp.Verifier(
                USER, self.salt, self.v, body["A2k"], hash_alg=srp.SHA256, ng_type=srp.NG_2048
            )
            _, challenge = self.verifier.get_challenge()
            reply = {
                "Status": {"ec": 0},
                "sp": "s2k",
                "s": self.salt,
                "i": self.iterations,
                "B": challenge,
                "c": "cookie",
            }
        else:
            hamk = self.verifier.verify_session(body["M1"])
            assert hamk is not None, "the client's proof must verify"
            script = self.rounds.pop(0)
            reply = {"Status": dict(script.status)}
            if script.m2 == "good":
                reply["M2"] = hamk
            elif script.m2 == "bad":
                reply["M2"] = bytes(len(hamk))
            if script.spd is not None:
                reply["spd"] = _encrypt_spd(self.verifier.get_session_key(), script.spd)
        return HttpResponse(200, plistlib.dumps({"Response": reply}))

    def urls(self) -> list[str]:
        return [url for _, _, url, _ in self.calls]


@pytest.fixture
def account(binary):
    return mac.MacOSAppleAccount(mac.MacOSAnisetteProvider(binary))


def _patched(apple):
    # Both of the account's sessions end in HttpSession.request: the GSA session inherits it,
    # and the main session's routing calls it for every other host.
    async def request(self, method, url, **kwargs):
        return await apple.request(self, method, url, **kwargs)

    return request


@pytest.fixture
def serve(monkeypatch):
    def start(apple: FakeApple) -> FakeApple:
        monkeypatch.setattr(util.http.HttpSession, "request", _patched(apple))
        return apple

    return start


async def test_whole_signin_with_two_factor_keeps_released_srp_and_routes_by_host(account, serve):
    apple = serve(
        FakeApple(
            rounds=[
                Round({"ec": 0, "hsc": 409}, spd=SECOND_FACTOR_SPD),  # without "au"
                Round({"ec": 0}, spd=SIGNED_IN_SPD),
            ]
        )
    )
    try:
        assert await account.login(USER, PASSWORD) is LoginState.REQUIRE_2FA
        # The normalised signal is the trusted-device kind, and the library took its data
        # from the spd it decrypted with the verified session key.
        assert account._account_info["trusted_device_2fa"] is True
        assert account._login_state_data == {"adsid": "ADSID", "idms_token": "IDMS-TOKEN"}
        await account.td_2fa_request()
        assert await account.td_2fa_submit("123456") is LoginState.LOGGED_IN
        assert account._login_state_data == {
            "dsid": "1234",
            "mobileme_data": {"tokens": {"searchPartyToken": "find-my-token"}},
        }
    finally:
        await account.close()

    assert apple.urls() == [GSA, GSA, TD_REQUEST, TD_SUBMIT, GSA, GSA, MOBILEME]
    for session, _, url, _ in apple.calls:
        # Sign-in and two-factor on the force-close GSA session, MobileMe on the main one.
        assert session is (account._http if url == MOBILEME else account._gsa_http)
    _, _, _, submit = apple.calls[3]
    assert submit["headers"]["security-code"] == "123456"
    assert (
        submit["headers"]["X-Apple-Identity-Token"]
        == base64.b64encode(b"ADSID:IDMS-TOKEN").decode()
    )
    _, _, _, mobileme = apple.calls[-1]
    assert mobileme["auth"] == (USER, "PET")
    device = account._anisette._device
    assert mobileme["headers"]["X-Mme-Device-Id"] == device.device_uuid
    assert (account._uid, account._devid) == (device.local_user_uuid, device.device_uuid.lower())


async def test_signin_without_two_factor_goes_straight_to_mobileme(account, serve):
    apple = serve(FakeApple(rounds=[Round({"ec": 0}, spd=SIGNED_IN_SPD)]))
    try:
        assert await account.login(USER, PASSWORD) is LoginState.LOGGED_IN
    finally:
        await account.close()
    assert apple.urls() == [GSA, GSA, MOBILEME]


@pytest.mark.parametrize("m2", ["bad", "missing"])
@pytest.mark.parametrize("status", [{"ec": 0, "hsc": 409}, {"ec": 0}])
async def test_wrong_or_missing_server_proof_is_rejected(account, serve, m2, status):
    apple = serve(FakeApple(rounds=[Round(status, m2=m2, spd=SECOND_FACTOR_SPD)]))
    try:
        with pytest.raises(UnhandledProtocolError, match="Failed to verify session"):
            await account.login(USER, PASSWORD)
        assert account.login_state is LoginState.LOGGED_OUT
    finally:
        await account.close()
    assert MOBILEME not in apple.urls()


@pytest.mark.parametrize("m2", ["bad", "missing"])
async def test_wrong_server_proof_after_two_factor_is_rejected(account, serve, m2):
    apple = serve(
        FakeApple(
            rounds=[
                Round({"ec": 0, "hsc": 409}, spd=SECOND_FACTOR_SPD),
                Round({"ec": 0}, m2=m2, spd=SIGNED_IN_SPD),
            ]
        )
    )
    try:
        assert await account.login(USER, PASSWORD) is LoginState.REQUIRE_2FA
        with pytest.raises(UnhandledProtocolError, match="Failed to verify session"):
            await account.td_2fa_submit("123456")
        assert account.login_state is LoginState.REQUIRE_2FA
    finally:
        await account.close()
    assert MOBILEME not in apple.urls()


async def test_two_factor_signal_with_an_error_code_is_invalid_credentials(account, serve):
    serve(FakeApple(rounds=[Round({"ec": -20101, "em": "Bad", "hsc": 409}, m2="missing")]))
    try:
        with pytest.raises(InvalidCredentialsError):
            await account.login(USER, PASSWORD)
    finally:
        await account.close()


@pytest.mark.parametrize(
    ("spd", "field"),
    [
        (None, "'spd'"),
        ({"adsid": "ADSID", "acname": USER}, "'spd.GsIdmsToken'"),
        ({"GsIdmsToken": "IDMS-TOKEN"}, "'spd.adsid'"),
    ],
)
async def test_two_factor_signal_without_its_data_is_a_protocol_error(account, serve, spd, field):
    serve(FakeApple(rounds=[Round({"ec": 0, "hsc": 409}, spd=spd)]))
    try:
        with pytest.raises(UnhandledProtocolError) as error:
            await account.login(USER, PASSWORD)
    finally:
        await account.close()
    assert field in str(error.value)
    assert "IDMS-TOKEN" not in str(error.value)
    assert "ADSID" not in str(error.value)
    assert isinstance(error.value, config_flow._FLOW_ERRORS)


async def test_signin_without_account_id_is_a_protocol_error(account, serve):
    serve(FakeApple(rounds=[Round({"ec": 0}, spd={"acname": USER})]))
    try:
        with pytest.raises(UnhandledProtocolError, match=r"'spd\.adsid'"):
            await account.login(USER, PASSWORD)
    finally:
        await account.close()


async def test_mobileme_refusal_after_two_factor_carries_apples_status(account, serve):
    apple = FakeApple(
        rounds=[
            Round({"ec": 0, "hsc": 409}, spd=SECOND_FACTOR_SPD),
            Round({"ec": 0}, spd=SIGNED_IN_SPD),
        ],
        mobileme={"status": 1, "status-message": "This Apple Account is locked"},
    )
    serve(apple)
    try:
        assert await account.login(USER, PASSWORD) is LoginState.REQUIRE_2FA
        with pytest.raises(
            UnhandledProtocolError, match="failed with status 1: This Apple Account is locked"
        ):
            await account.td_2fa_submit("123456")
        assert account.login_state is LoginState.AUTHENTICATED
    finally:
        await account.close()


# --- Debug lines ----------------------------------------------------------------------------


def _assert_log_is_clean(text: str, account) -> None:
    """No credential, token, identifier or value of an answer in the log."""
    device = account._anisette._device
    for secret in (
        USER,
        PASSWORD,
        "IDMS-TOKEN",
        "ADSID",
        "PET",
        "find-my-token",
        "cookie",
        "MARKER",
        device.device_uuid,
        device.local_user_uuid,
        device.adi_id,
        device.serial,
        base64.b64encode(device.local_user_uuid.encode()).decode(),
    ):
        assert secret not in text


async def test_debug_log_follows_the_whole_signin_by_step_and_status(account, serve, caplog):
    mobileme = {**MOBILEME_OK, "MARKER-field": "MARKER-value"}
    serve(
        FakeApple(
            rounds=[
                Round({"ec": 0, "hsc": 409}, spd=SECOND_FACTOR_SPD),
                Round({"ec": 0}, spd=SIGNED_IN_SPD),
            ],
            mobileme=mobileme,
        )
    )
    with caplog.at_level(logging.DEBUG, logger=mac.__name__):
        try:
            assert await account.login(USER, PASSWORD) is LoginState.REQUIRE_2FA
            await account.td_2fa_request()
            assert await account.td_2fa_submit("123456") is LoginState.LOGGED_IN
        finally:
            await account.close()

    text = caplog.text
    assert "The GSA sign-in starts" in text
    assert "the GSA sign-in (init): HTTP 200 after" in text
    assert "the GSA sign-in (complete): HTTP 200 after" in text
    # Apple's numeric status, and the fields of the answers by name.
    assert "the GSA sign-in (complete): Apple's status ec=0 hsc=409" in text
    assert "normalising the two-factor signal (hsc 409)" in text
    assert "fields of the answer: M2, Status, spd" in text
    assert "The GSA sign-in ended, login state REQUIRE_2FA" in text
    assert "the MobileMe sign-in: HTTP 200 after" in text
    assert "status 0, delegate status 0" in text
    assert "fields of the answer: delegates, dsid, status (+1 others)" in text
    assert "the MobileMe sign-in: accepted" in text
    _assert_log_is_clean(text, account)


async def test_debug_log_of_a_refused_signin_has_the_codes_but_not_apples_message(
    account, serve, caplog
):
    serve(
        FakeApple(rounds=[Round({"ec": -20101, "em": "MARKER message", "hsc": 409}, m2="missing")])
    )
    with caplog.at_level(logging.DEBUG, logger=mac.__name__):
        try:
            with pytest.raises(InvalidCredentialsError):
                await account.login(USER, PASSWORD)
        finally:
            await account.close()

    assert "Apple's status ec=-20101 hsc=409" in caplog.text
    assert "The GSA sign-in ended with InvalidCredentialsError" in caplog.text
    _assert_log_is_clean(caplog.text, account)


async def test_debug_log_of_a_failed_mobileme_sign_in(account, serve, caplog):
    serve(
        FakeApple(
            rounds=[Round({"ec": 0}, spd=SIGNED_IN_SPD)],
            mobileme={"status": 1, "status-message": "MARKER locked", "MARKER-field": 1},
        )
    )
    with caplog.at_level(logging.DEBUG, logger=mac.__name__):
        try:
            with pytest.raises(UnhandledProtocolError, match="status 1"):
                await account.login(USER, PASSWORD)
        finally:
            await account.close()

    assert "the MobileMe sign-in: HTTP 200 after" in caplog.text
    assert "status 1, delegate status missing" in caplog.text
    # Apple's message is in the error text for the user, not in the log.
    assert "MARKER" not in caplog.text
    _assert_log_is_clean(caplog.text, account)
