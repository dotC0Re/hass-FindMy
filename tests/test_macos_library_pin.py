# pyright: basic, reportAttributeAccessIssue=false
"""A library upgrade must not slip past the experimental macOS adapter (review finding E-21).

`MacOSAppleAccount` replaces or wraps three private methods of FindMy.py 0.10.2 and relies on a
dozen of its private attributes. Some changes there would not fail loudly: a renamed request
parameter, say, would silently stop the two-factor normalisation. The pins below make an
upgrade of FindMy.py fail this suite until somebody has read what changed.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import inspect
from unittest.mock import MagicMock

import pytest
from findmy import AsyncAppleAccount, LoginState, util
from findmy.reports.anisette import BaseAnisetteProvider

from custom_components.findmy import experimental_macos as mac

PINNED_LIBRARY_VERSION = "0.10.2"

# SHA-256 of inspect.getsource of each method in FindMy.py 0.10.2, line endings normalised.
PINNED_SOURCE = {
    "_gsa_request": "c21be1b81b903bc5eac4f721baf21377bffd9179d88d0c726f56ba7be159ccd3",
    "_gsa_authenticate": "0b406d41fa6a3d0c016bdce0bf186fdbfdfa78ec062d1bfe3e284e304b5dae56",
    "_login_mobileme": "b8a809ec71ff498b8ed343546a40dd832a0533dd5a26f24fef558ca2afb22cdb",
}

HOW_TO_REVIEW = (
    "FindMy.py changed in a way the experimental macOS adapter has to be checked against. "
    "Compare the new source of AsyncAppleAccount.{name} (findmy/reports/account.py) with the "
    "override of MacOSAppleAccount in custom_components/findmy/experimental_macos.py: carry "
    "over what the library changed, and keep the adapter's deliberate differences listed in "
    "_vendor/SOURCES.md. Only then update PINNED_SOURCE (and PINNED_LIBRARY_VERSION) in "
    "tests/test_macos_library_pin.py."
)


def _source_hash(name: str) -> str:
    source = inspect.getsource(getattr(AsyncAppleAccount, name)).replace("\r\n", "\n")
    return hashlib.sha256(source.encode()).hexdigest()


def test_the_pinned_library_version_is_the_installed_one() -> None:
    installed = importlib.metadata.version("FindMy")
    assert installed == PINNED_LIBRARY_VERSION, HOW_TO_REVIEW.format(name="*")


@pytest.mark.parametrize("name", sorted(PINNED_SOURCE))
def test_replaced_library_methods_are_unchanged(name: str) -> None:
    assert _source_hash(name) == PINNED_SOURCE[name], HOW_TO_REVIEW.format(name=name)


def test_every_replaced_method_is_still_replaced_by_the_adapter() -> None:
    for name in PINNED_SOURCE:
        assert getattr(mac.MacOSAppleAccount, name) is not getattr(AsyncAppleAccount, name), name


# What the adapter reads or calls on the library, by kind. A name that is gone, or a parameter
# that was renamed, is a break the adapter would only meet while signing in.
CLASS_ATTRIBUTES = ("_ENDPOINT_GSA", "_ENDPOINT_LOGIN_MOBILEME")
METHODS = ("_set_login_state", "get_anisette_headers", "_gsa_request", "_login_mobileme")
INSTANCE_ATTRIBUTES = (
    "_anisette",
    "_uid",
    "_devid",
    "_username",
    "_login_state_data",
    "_http",
)


@pytest.mark.parametrize("name", CLASS_ATTRIBUTES)
def test_library_endpoints_the_adapter_uses_exist(name: str) -> None:
    assert isinstance(getattr(AsyncAppleAccount, name), str), HOW_TO_REVIEW.format(name=name)


@pytest.mark.parametrize("name", METHODS)
def test_library_methods_the_adapter_calls_exist(name: str) -> None:
    assert callable(getattr(AsyncAppleAccount, name)), HOW_TO_REVIEW.format(name=name)


def test_library_method_signatures_the_adapter_relies_on() -> None:
    assert list(inspect.signature(AsyncAppleAccount._set_login_state).parameters) == [
        "self",
        "state",
        "data",
    ], HOW_TO_REVIEW.format(name="_set_login_state")
    assert list(inspect.signature(AsyncAppleAccount._gsa_request).parameters) == [
        "self",
        "parameters",
    ], HOW_TO_REVIEW.format(name="_gsa_request")
    assert list(inspect.signature(AsyncAppleAccount._gsa_authenticate).parameters) == [
        "self",
        "username",
        "password",
    ], HOW_TO_REVIEW.format(name="_gsa_authenticate")
    assert list(inspect.signature(BaseAnisetteProvider.get_cpd).parameters)[:3] == [
        "self",
        "user_id",
        "device_id",
    ], HOW_TO_REVIEW.format(name="get_cpd")


async def test_library_account_keeps_the_instance_attributes_the_adapter_reads() -> None:
    provider = MagicMock(spec=BaseAnisetteProvider)
    account = AsyncAppleAccount(provider)
    try:
        for name in INSTANCE_ATTRIBUTES:
            assert hasattr(account, name), HOW_TO_REVIEW.format(name=f"__init__ ({name})")
        assert account._anisette is provider
        assert isinstance(account._http, util.http.HttpSession)
        assert account.login_state is LoginState.LOGGED_OUT
    finally:
        await account.close()


async def test_library_http_session_keeps_what_the_gsa_session_overrides() -> None:
    session = util.http.HttpSession()
    try:
        for name in ("_session", "_closed", "_get_session", "request", "post", "close"):
            assert hasattr(session, name), HOW_TO_REVIEW.format(name=f"HttpSession.{name}")
    finally:
        await session.close()
    # The options the adapter passes to a request.
    options = set(util.http._HttpRequestOptions.__annotations__)
    assert {"headers", "data", "auth"} <= options, HOW_TO_REVIEW.format(name="HttpSession.request")


def test_library_response_keeps_the_members_the_adapter_reads() -> None:
    response = util.http.HttpResponse(200, b"")
    assert response.ok is True
    assert response.status_code == 200
    assert callable(response.plist), HOW_TO_REVIEW.format(name="HttpResponse.plist")
