# pyright: basic, reportAttributeAccessIssue=false
"""The sign-in requests name the app and keep Apple's error code (gsa.py)."""

from __future__ import annotations

import plistlib
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from findmy import AsyncAppleAccount, InvalidCredentialsError, LoginState, UnhandledProtocolError
from findmy.util.http import HttpResponse

from custom_components.findmy import experimental_macos as mac
from custom_components.findmy import gsa

CPD = {"X-Apple-I-MD": "otp", "X-Apple-I-MD-LU": "dXNlcg==", "X-Mme-Device-Id": "DEVICE"}


def _provider():
    provider = MagicMock(client="<client>", user_agent="akd/1.0 test")
    provider.get_cpd = AsyncMock(return_value=dict(CPD))
    provider.get_headers = AsyncMock(return_value={})
    provider.close = AsyncMock()
    return provider


def _answering(account, response):
    post = AsyncMock(return_value=response)
    http = MagicMock(post=post, close=AsyncMock())
    account._http = http
    if isinstance(account, mac.MacOSAppleAccount):
        account._gsa_http = http
    return post


def _reply(status):
    return HttpResponse(200, plistlib.dumps({"Response": {"Status": status}}))


async def test_the_request_is_the_one_of_the_library_plus_the_name_of_the_app():
    sent = []
    for kind in (AsyncAppleAccount, gsa.NamedAppleAccount):
        account = kind(anisette=_provider())
        post = _answering(account, _reply({"ec": 0}))
        try:
            assert await account._gsa_request({"o": "init", "u": "x"}) == {"Status": {"ec": 0}}
        finally:
            await account.close()
        sent.append(post.call_args)
    library, ours = sent
    assert ours.args == library.args
    assert ours.kwargs["data"] == library.kwargs["data"]
    assert ours.kwargs["headers"] == {**library.kwargs["headers"], **gsa.APP_HEADERS}
    # Apple is reported to treat an empty name as none.
    assert all(gsa.APP_HEADERS.values())


@pytest.mark.parametrize("status", [429, 503])
async def test_an_http_error_is_worded_as_by_the_library(status):
    texts = []
    for kind in (AsyncAppleAccount, gsa.NamedAppleAccount):
        account = kind(anisette=_provider())
        _answering(account, HttpResponse(status, b""))
        try:
            with pytest.raises(UnhandledProtocolError) as error:
                await account._gsa_request({"o": "init"})
        finally:
            await account.close()
        texts.append(str(error.value))
    assert texts[0] == texts[1]


@pytest.mark.parametrize("kind", [gsa.NamedAppleAccount, mac.MacOSAppleAccount])
@pytest.mark.parametrize("code", [gsa.ACCOUNT_NOT_CHECKED, gsa.DEVICE_REFUSED])
async def test_the_code_of_a_rejection_survives_the_library(kind, code):
    """Through the library's own sign-in, with both backends."""
    account = kind(_provider())
    _answering(account, _reply({"ec": code, "em": "Entered incorrectly.", "hsc": 200}))
    try:
        with pytest.raises(InvalidCredentialsError, match="Entered incorrectly") as error:
            await account.login("user@example.com", "password")
        assert account.login_state is LoginState.LOGGED_OUT
    finally:
        await account.close()
    assert gsa.error_code(error.value) == code


async def test_a_restored_account_names_the_app_too():
    account = gsa.NamedAppleAccount(anisette=_provider())
    state: Any = {
        "type": "account",
        "ids": {"uid": "uid", "devid": "devid"},
        "account": {"username": None, "password": None, "info": None},
        "login": {"state": LoginState.LOGGED_OUT.value, "data": {}},
        "anisette": {"type": "aniRemote", "url": "https://anisette.invalid"},
    }
    await account.close()
    restored = gsa.NamedAppleAccount.from_json(state)
    try:
        assert type(restored) is gsa.NamedAppleAccount
    finally:
        await restored.close()


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ({"ec": -1, "em": "no"}, "no (-1)"),
        ({"ec": 0, "em": "ok"}, "ok"),
        ({"ec": "-1", "em": "no"}, "no"),
        ({"ec": -1}, None),
        ({"ec": -1, "em": 7}, 7),
    ],
)
def test_the_code_is_only_added_to_a_failure_with_a_text(status, message):
    gsa.keep_error_code(status)
    assert status.get("em") == message


def test_an_answer_without_a_status_is_left_alone():
    gsa.keep_error_code(None)


@pytest.mark.parametrize(
    "err",
    [
        InvalidCredentialsError("no code"),
        InvalidCredentialsError(),
        UnhandledProtocolError("other (-20970)"),
    ],
)
def test_other_errors_have_no_code(err):
    assert gsa.error_code(err) is None
