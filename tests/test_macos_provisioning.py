# pyright: basic, reportAttributeAccessIssue=false
"""Provisioning of the experimental macOS backend against prepared answers, offline.

`ProvisioningError` texts are shown to the user in the config flow and written to the log, so
every failure that comes from Apple's answer or the network has to say which step failed and
what was wrong, without a single value from the answer or from the request. The answers here
carry marker strings in every place a value could leak from (extra fields, Apple's message
text, headers, a redirect target, the text of an httpx error), and the tests assert that none
of them reaches the error. They run the real httpx client with a mock transport: no network.
"""

from __future__ import annotations

import base64
import logging
import plistlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from custom_components.findmy._vendor.anisette_macos import _session
from custom_components.findmy._vendor.anisette_macos._device import Device

from .offline import install_network_guard

LOOKUP_URL = "https://gsa.apple.com/grandslam/GsService2/lookup"
START_URL = "https://gsa.apple.com/grandslam/MidService/startMachineProvisioning"
FINISH_URL = "https://gsa.apple.com/grandslam/MidService/finishMachineProvisioning"

# Every marker contains this word, so one check finds any of them in an error text.
MARK = "MARKER"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def bag(start: object = START_URL, finish: object = FINISH_URL) -> dict:
    return {"urls": {"midStartProvisioning": start, "midFinishProvisioning": finish}}


def start(**response: object) -> dict:
    return {"Response": {"Status": {"ec": 0}, "spim": b64(b"SPIM"), **response}}


def finish(**response: object) -> dict:
    return {
        "Response": {
            "Status": {"ec": 0},
            "ptm": b64(b"PTM"),
            "tk": b64(b"TK"),
            "X-Apple-I-MD-RINFO": "17106176",
            **response,
        }
    }


def without(answer: dict, key: str) -> dict:
    return {"Response": {k: v for k, v in answer["Response"].items() if k != key}}


def marked(answer: Any) -> Any:
    """Add fields with marked names and values next to what the code reads."""
    if not isinstance(answer, dict):
        return answer
    answer = {f"{MARK}-key": f"{MARK}-value", **answer}
    response = answer.get("Response")
    if isinstance(response, dict):
        answer["Response"] = {f"{MARK}-field": f"{MARK}-secret", **response}
        status = response.get("Status")
        if isinstance(status, dict):
            answer["Response"]["Status"] = {"em": f"{MARK} message from Apple", **status}
    return answer


# plistlib writes integers up to 64 bits only but reads any size: larger ones are patched in.
BIG = 1 << 70
PLACEHOLDER = 424242424242


def big(answer: dict, value: int = BIG) -> bytes:
    body = plistlib.dumps(marked(answer))
    return body.replace(f"<integer>{PLACEHOLDER}<".encode(), f"<integer>{value}<".encode())


def reply(answer: Any, status: int = 200, **headers: str) -> httpx.Response:
    body = answer if isinstance(answer, bytes) else plistlib.dumps(marked(answer))
    return httpx.Response(
        status,
        content=body,
        headers={"X-Marker": f"{MARK}-header", "Set-Cookie": f"c={MARK}-cookie", **headers},
    )


@pytest.fixture(autouse=True)
def network_guard(monkeypatch):
    attempts = install_network_guard(monkeypatch)
    yield
    assert not attempts


@pytest.fixture
def adi():
    adi = MagicMock()
    adi.start_provisioning = AsyncMock(return_value=SimpleNamespace(cpim=b"CPIM", session=7))
    adi.end_provisioning = AsyncMock()
    adi.set_idms_routing = AsyncMock()
    return adi


class Apple:
    """Answers the session's requests in order and keeps the requests."""

    def __init__(self, replies: list[httpx.Response | Exception]) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.replies.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
async def session(adi):
    session = _session.ProvisioningSession(adi, Device())
    await session.close()  # the real client is replaced, never used
    yield session
    await session.close()


def connect(session, replies: list[httpx.Response | Exception]) -> Apple:
    apple = Apple(replies)
    session._http = httpx.AsyncClient(transport=httpx.MockTransport(apple))
    return apple


LOOKUP = "Looking up the provisioning URLs failed: "
START = "Starting provisioning failed: "
FINISH = "Finishing provisioning failed: "
# Said after the problem when the network is the likely cause: what the user can do.
NETWORK_HINT = "; check the internet connection of Home Assistant and try again"

# (lookup, start, finish): the replies up to the one that fails, then the expected text.
FAILURES: dict[str, tuple[list[httpx.Response | Exception], str]] = {
    # HTTP and network
    "lookup HTTP 503": ([reply(b"MARKER page", 503)], LOOKUP + "Apple answered with HTTP 503"),
    "lookup redirect": (
        [reply(b"", 302, Location=f"https://gsa.apple.com/{MARK}?token={MARK}")],
        LOOKUP + "Apple answered with a redirect (HTTP 302)",
    ),
    "lookup connection error": (
        [httpx.ConnectError(f"{MARK} connection refused")],
        LOOKUP + "the request to Apple failed (ConnectError)" + NETWORK_HINT,
    ),
    "start timeout": (
        [reply(bag()), httpx.ReadTimeout(f"{MARK} timed out")],
        START + "Apple did not answer in time (ReadTimeout)" + NETWORK_HINT,
    ),
    "finish HTTP 500": (
        [reply(bag()), reply(start()), reply(b"MARKER error page", 500)],
        FINISH + "Apple answered with HTTP 500",
    ),
    "finish protocol error": (
        [reply(bag()), reply(start()), httpx.RemoteProtocolError(f"{MARK} broken")],
        FINISH + "the request to Apple failed (RemoteProtocolError)" + NETWORK_HINT,
    ),
    # Not a property list, or not a mapping at the top
    "lookup HTML": (
        [reply(b"<html><body>MARKER Service Unavailable</body></html>")],
        LOOKUP + "Apple's answer is not a property list",
    ),
    "finish truncated": (
        [reply(bag()), reply(start()), reply(plistlib.dumps(finish(tk="MARKER"))[:150])],
        FINISH + "Apple's answer is not a property list",
    ),
    "lookup array": ([reply([MARK, 2])], LOOKUP + "Apple's answer is not a dictionary"),
    "start string": ([reply(bag()), reply(MARK)], START + "Apple's answer is not a dictionary"),
    # The URL bag
    "no urls": ([reply({})], LOOKUP + "Apple's answer has no 'urls'"),
    "urls not a mapping": (
        [reply({"urls": [MARK]})],
        LOOKUP + "'urls' in Apple's answer has the wrong type",
    ),
    "no finish URL": (
        [reply({"urls": {"midStartProvisioning": START_URL}})],
        LOOKUP + "Apple's answer has no 'midFinishProvisioning'",
    ),
    "start URL not a string": (
        [reply(bag(start=[MARK]))],
        LOOKUP + "'midStartProvisioning' in Apple's answer has the wrong type",
    ),
    "start URL invalid": (
        [reply(bag(start=f"https://{MARK}:x/"))],
        LOOKUP + "'midStartProvisioning' in Apple's answer is not a valid URL",
    ),
    # Status
    "start no Response": ([reply(bag()), reply({})], START + "Apple's answer has no 'Response'"),
    "finish no Response": (
        [reply(bag()), reply(start()), reply({})],
        FINISH + "Apple's answer has no 'Response'",
    ),
    "start Response not a mapping": (
        [reply(bag()), reply({"Response": MARK})],
        START + "'Response' in Apple's answer has the wrong type",
    ),
    "start Status not a mapping": (
        [reply(bag()), reply(start(Status=MARK))],
        START + "'Status' in Apple's answer has the wrong type",
    ),
    "start refused": (
        [reply(bag()), reply(start(Status={"ec": -29003}))],
        START + "Apple rejected it (code -29003)",
    ),
    "finish refused": (
        [reply(bag()), reply(start()), reply(finish(Status={"ec": -80045}))],
        FINISH + "Apple rejected it (code -80045)",
    ),
    "status text": (
        [reply(bag()), reply(start(Status={"ec": f"{MARK} code"}))],
        START + "Apple answered with a non-numeric status",
    ),
    "status True": (
        [reply(bag()), reply(start(Status={"ec": True}))],
        START + "Apple answered with a non-numeric status",
    ),
    "status False": (
        [reply(bag()), reply(start()), reply(finish(Status={"ec": False}))],
        FINISH + "Apple answered with a non-numeric status",
    ),
    "status float": (
        [reply(bag()), reply(start()), reply(finish(Status={"ec": 0.0}))],
        FINISH + "Apple answered with a non-numeric status",
    ),
    "status beyond 64 bits": (
        [reply(bag()), reply(big(start(Status={"ec": PLACEHOLDER})))],
        START + "Apple answered with a status out of range",
    ),
    # Missing fields, with status zero or without a status
    "no spim, status 0": (
        [reply(bag()), reply(without(start(), "spim"))],
        START + "Apple's answer has no 'spim'",
    ),
    "no spim, no status": (
        [reply(bag()), reply({"Response": {}})],
        START + "Apple's answer has no 'spim'",
    ),
    "no ptm, status 0": (
        [reply(bag()), reply(start()), reply(without(finish(), "ptm"))],
        FINISH + "Apple's answer has no 'ptm'",
    ),
    "no ptm, no status": (
        [reply(bag()), reply(start()), reply(without(without(finish(), "ptm"), "Status"))],
        FINISH + "Apple's answer has no 'ptm'",
    ),
    "no tk, status 0": (
        [reply(bag()), reply(start()), reply(without(finish(), "tk"))],
        FINISH + "Apple's answer has no 'tk'",
    ),
    # Values that are not strings or not valid base64
    "spim not a string": (
        [reply(bag()), reply(start(spim=12345))],
        START + "'spim' in Apple's answer has the wrong type",
    ),
    "spim as data": (
        [reply(bag()), reply(start(spim=b"MARKER"))],
        START + "'spim' in Apple's answer has the wrong type",
    ),
    "spim not base64": (
        [reply(bag()), reply(start(spim=f"{MARK}!!"))],
        START + "'spim' in Apple's answer is not valid base64",
    ),
    "ptm with junk characters": (
        # A lenient decoder would drop the '!' and hand b"PTM-SECRET" to the emulator.
        [reply(bag()), reply(start()), reply(finish(ptm="UFRN!!!LVNFQ1JFVA=="))],
        FINISH + "'ptm' in Apple's answer is not valid base64",
    ),
    "tk not ASCII": (
        [reply(bag()), reply(start()), reply(finish(tk="VEs" + chr(0xE9)))],
        FINISH + "'tk' in Apple's answer is not valid base64",
    ),
    "tk empty": (
        [reply(bag()), reply(start()), reply(finish(tk=""))],
        FINISH + "'tk' in Apple's answer is empty",
    ),
    "spim too large": (
        [reply(bag()), reply(start(spim=b64(b"M" * (32 * 1024 + 1))))],
        START + "'spim' in Apple's answer is larger than 32768 bytes",
    ),
    "ptm too large": (
        [reply(bag()), reply(start()), reply(finish(ptm=b64(b"M" * (32 * 1024 + 1))))],
        FINISH + "'ptm' in Apple's answer is larger than 32768 bytes",
    ),
}

# Routing values the restore in macos.py would reject, or that int() would read wrongly.
BAD_ROUTING = {
    "text": f"{MARK}",
    "negative": "-1",
    "sign": "+17106176",
    "spaces": " 17106176 ",
    "underscore": "17_106_176",
    "2**64": str(1 << 64),
    "very long": "9" * 5000,
    "negative integer": -1,
    "True": True,
    "float": 17106176.0,
    "list": [17106176],
}

# Provisioning URLs from the lookup that must not be used.
BAD_URLS = {
    "plain http": "http://gsa.apple.com/start",
    "other host": "https://evil.example/start",
    "suffix without dot": "https://notapple.com/start",
    "apple.com as a label": "https://apple.com.evil.example/start",
    "user info": "https://apple.com@evil.example/start",
    "credentials": "https://user:pw@gsa.apple.com/start",
    "backslash": "https://evil.example\\@gsa.apple.com/start",
    "trailing dot": "https://gsa.apple.com./start",
    "look-alike letter": "https://gsa." + chr(0x430) + "pple.com/start",  # Cyrillic a
    "escaped dot": "https://gsa%2eapple.com/start",
    "no scheme": "//gsa.apple.com/start",
    "no host": "https:/gsa.apple.com/start",
}


def assert_safe(error: BaseException, session) -> None:
    text = str(error)
    assert MARK not in text
    device = session.device
    for value in (device.device_uuid, device.local_user_uuid, device.serial, b64(b"CPIM")):
        assert value not in text
    assert "://" not in text
    assert "apple.com" not in text
    # The adapter drops the chain, but nothing else should have to: no cause, no context shown.
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__


@pytest.mark.parametrize(("replies", "expected"), FAILURES.values(), ids=FAILURES.keys())
async def test_failure_names_step_and_problem_only(session, adi, replies, expected):
    connect(session, replies)
    with pytest.raises(_session.ProvisioningError) as err:
        await session.provision()
    assert str(err.value) == expected
    assert_safe(err.value, session)
    adi.end_provisioning.assert_not_awaited()
    adi.set_idms_routing.assert_not_awaited()
    if expected.startswith((LOOKUP, START)):
        adi.start_provisioning.assert_not_awaited()


@pytest.mark.parametrize("value", BAD_ROUTING.values(), ids=BAD_ROUTING.keys())
async def test_bad_routing_fails_before_the_emulator_is_provisioned(session, adi, value):
    answer = finish(**{"X-Apple-I-MD-RINFO": value})
    connect(session, [reply(bag()), reply(start()), reply(answer)])
    with pytest.raises(_session.ProvisioningError) as err:
        await session.provision()
    assert (
        str(err.value)
        == FINISH + "'X-Apple-I-MD-RINFO' in Apple's answer is not a valid routing number"
    )
    assert_safe(err.value, session)
    adi.end_provisioning.assert_not_awaited()
    adi.set_idms_routing.assert_not_awaited()


@pytest.mark.parametrize("which", ["midStartProvisioning", "midFinishProvisioning"])
@pytest.mark.parametrize("url", BAD_URLS.values(), ids=BAD_URLS.keys())
async def test_provisioning_urls_must_be_https_on_an_apple_host(session, adi, which, url):
    urls = bag(start=url) if which == "midStartProvisioning" else bag(finish=url)
    apple = connect(session, [reply(urls)])
    with pytest.raises(_session.ProvisioningError) as err:
        await session.provision()
    assert (
        str(err.value)
        == LOOKUP + f"'{which}' in Apple's answer is not an https URL on an Apple host"
    )
    assert [str(request.url) for request in apple.requests] == [LOOKUP_URL]
    adi.start_provisioning.assert_not_awaited()


@pytest.mark.parametrize(
    "url",
    [
        "https://apple.com/start",
        "https://GSA.Apple.com/start",
        "https://a-b.c.apple.com:8443/s?x=1",
    ],
)
async def test_any_https_url_on_an_apple_host_is_accepted(session, adi, url):
    apple = connect(session, [reply(bag(start=url)), reply(start()), reply(finish())])
    await session.provision()
    assert apple.requests[1].url == httpx.URL(url)
    adi.end_provisioning.assert_awaited_once()


@pytest.mark.parametrize(
    ("routing", "expected"),
    [("17106176", 17106176), (17106176, 17106176), ("0", 0), (str((1 << 64) - 1), (1 << 64) - 1)],
)
async def test_complete_answer_provisions_and_passes_routing_on(session, adi, routing, expected):
    apple = connect(
        session,
        [reply(bag()), reply(start()), reply(finish(**{"X-Apple-I-MD-RINFO": routing}))],
    )
    await session.provision()
    assert [(r.method, str(r.url)) for r in apple.requests] == [
        ("GET", LOOKUP_URL),
        ("POST", START_URL),
        ("POST", FINISH_URL),
    ]
    assert plistlib.loads(apple.requests[2].content)["Request"]["cpim"] == b64(b"CPIM")
    adi.start_provisioning.assert_awaited_once_with(b"SPIM")
    adi.end_provisioning.assert_awaited_once_with(7, b"PTM", b"TK")
    adi.set_idms_routing.assert_awaited_once_with(expected)
    assert type(adi.set_idms_routing.await_args.args[0]) is int


async def test_status_may_be_absent_and_routing_is_optional(session, adi):
    connect(
        session,
        [
            reply(bag()),
            reply(without(start(), "Status")),
            reply(without(without(finish(), "Status"), "X-Apple-I-MD-RINFO")),
        ],
    )
    await session.provision()
    adi.end_provisioning.assert_awaited_once_with(7, b"PTM", b"TK")
    adi.set_idms_routing.assert_not_awaited()


async def test_checked_urls_are_kept_for_the_session(session, adi):
    apple = connect(
        session,
        [
            reply(bag()),
            reply(start()),
            reply(b"", 503),
            reply(start()),
            reply(finish()),
        ],
    )
    with pytest.raises(_session.ProvisioningError):
        await session.provision()
    await session.provision()
    assert [str(r.url) for r in apple.requests] == [
        LOOKUP_URL,
        START_URL,
        FINISH_URL,
        START_URL,
        FINISH_URL,
    ]
    adi.end_provisioning.assert_awaited_once()


async def test_rejected_urls_are_not_kept(session, adi):
    apple = connect(
        session,
        [
            reply(bag(start="http://gsa.apple.com/start")),
            reply(bag()),
            reply(start()),
            reply(finish()),
        ],
    )
    with pytest.raises(_session.ProvisioningError):
        await session.provision()
    await session.provision()
    assert [str(r.url) for r in apple.requests] == [LOOKUP_URL, LOOKUP_URL, START_URL, FINISH_URL]


@pytest.mark.parametrize("method", ["start_provisioning", "end_provisioning", "set_idms_routing"])
async def test_emulator_failures_pass_unchanged(session, adi, method):
    failure = RuntimeError("emulator failed")
    getattr(adi, method).side_effect = failure
    connect(session, [reply(bag()), reply(start()), reply(finish())])
    with pytest.raises(RuntimeError) as err:
        await session.provision()
    assert err.value is failure
    assert not isinstance(err.value, _session.ProvisioningError)


async def test_emulator_failures_outside_provision_pass_unchanged(session, adi):
    adi.is_machine_provisioned = AsyncMock(side_effect=OSError("emulator"))
    adi.request_otp = AsyncMock(side_effect=ValueError("emulator"))
    with pytest.raises(OSError, match="emulator"):
        await session.is_provisioned()
    with pytest.raises(ValueError, match="emulator"):
        await session.request_otp()


def test_rejection_code_alone_from_the_status_check():
    with pytest.raises(_session.ProvisioningError) as err:
        _session._check_status({"Status": {"ec": -29003, "em": MARK}, "tk": MARK})
    assert str(err.value) == "Provisioning failed: Apple rejected it (code -29003)"


@pytest.mark.parametrize("value", [1 << 64, BIG], ids=["2**64", "2**70"])
async def test_routing_integer_out_of_range_fails_before_the_emulator(session, adi, value):
    answer = finish(**{"X-Apple-I-MD-RINFO": PLACEHOLDER})
    connect(session, [reply(bag()), reply(start()), reply(big(answer, value))])
    with pytest.raises(_session.ProvisioningError, match="not a valid routing number"):
        await session.provision()
    adi.end_provisioning.assert_not_awaited()


# --- Debug lines ---------------------------------------------------------------------------

LOGGER = "custom_components.findmy._vendor.anisette_macos._session"


def _assert_log_is_clean(text: str, session) -> None:
    """Nothing of the requests or the answers may be in the log: no value, no URL, no header."""
    assert MARK not in text
    device = session.device
    for identifier in (
        device.device_uuid,
        device.local_user_uuid,
        device.adi_id,
        device.serial,
        device.client_info,
    ):
        assert identifier not in text
    for value in (START_URL, FINISH_URL, LOOKUP_URL, b64(b"SPIM"), b64(b"PTM"), b64(b"TK")):
        assert value not in text
    assert "17106176" not in text  # the routing value itself


async def test_debug_log_follows_the_provisioning_by_step_without_a_value(
    session, adi, caplog
) -> None:
    connect(session, [reply(bag()), reply(start()), reply(finish())])
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await session.provision()

    lines = [record.getMessage() for record in caplog.records if record.name == LOGGER]
    assert lines[0] == "Provisioning: started"
    for step in (
        "Looking up the provisioning URLs",
        "Starting provisioning",
        "Finishing provisioning",
    ):
        assert any(line.startswith(f"{step}: HTTP 200 after ") for line in lines), step
    text = " | ".join(lines)
    assert "urls: present" in text
    assert "midStartProvisioning: present, midFinishProvisioning: present" in text
    assert "Starting provisioning: expected fields: spim: present" in text
    assert (
        "Finishing provisioning: expected fields: ptm: present, tk: present, "
        "X-Apple-I-MD-RINFO: present"
    ) in text
    assert "'spim' decoded, 4 bytes" in text
    assert "Apple's status code 0" in text
    assert lines[-1] == "Provisioning: finished, routing information applied: True"
    _assert_log_is_clean(caplog.text, session)


async def test_debug_log_names_a_missing_field(session, adi, caplog) -> None:
    connect(session, [reply(bag()), reply(without(start(), "spim"))])
    with (
        caplog.at_level(logging.DEBUG, logger=LOGGER),
        pytest.raises(_session.ProvisioningError, match="no 'spim'"),
    ):
        await session.provision()
    assert "expected fields: spim: missing" in caplog.text
    _assert_log_is_clean(caplog.text, session)


@pytest.mark.parametrize(
    ("replies", "expected"),
    [
        ([httpx.ReadTimeout(f"{MARK} timed out")], "no answer after"),
        ([httpx.ConnectError(f"{MARK} refused")], "request failed after"),
        ([reply(b"MARKER page", 503)], "HTTP 503 after"),
    ],
    ids=["timeout", "connection", "http-503"],
)
async def test_debug_log_of_a_failed_request_has_the_type_and_no_text(
    session, adi, caplog, replies, expected
) -> None:
    connect(session, replies)
    with caplog.at_level(logging.DEBUG, logger=LOGGER), pytest.raises(_session.ProvisioningError):
        await session.provision()
    assert expected in caplog.text
    _assert_log_is_clean(caplog.text, session)


async def test_second_attempt_logs_that_the_urls_were_kept(session, adi, caplog) -> None:
    connect(session, [reply(bag()), httpx.ReadTimeout(MARK), reply(start()), reply(finish())])
    with pytest.raises(_session.ProvisioningError):
        await session.provision()
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        await session.provision()
    assert "kept from an earlier attempt" in caplog.text


def test_device_repr_hides_the_identifiers() -> None:
    device = Device()
    text = f"{device!r} {device}"
    for identifier in (device.device_uuid, device.local_user_uuid, device.adi_id, device.serial):
        assert identifier not in text
