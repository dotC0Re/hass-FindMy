from __future__ import annotations

import base64
import logging
import plistlib
import re
import ssl
import time as _time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

import httpx

if TYPE_CHECKING:
    from ._adi import BaseADI, OneTimePassword
    from ._device import Device


# Debug lines only, and only what is safe to read in a public issue: the name of a step,
# durations, sizes, HTTP status codes, Apple's numeric status code and the NAMES of fields.
# Never a value of a request or an answer, and never a header: they carry device identifiers,
# the provisioning blobs and tokens.
_LOGGER = logging.getLogger(__name__)


def get_ssl_context() -> ssl.SSLContext:
    pem_path = Path(__file__).parent / "apple-root.pem"
    return ssl.create_default_context(cafile=pem_path)


def time() -> str:
    # Replaces Clock.currTime().stripMilliseconds().toISOExtString()
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


class UrlBag(TypedDict):
    midStartProvisioning: str
    midFinishProvisioning: str


class ProvisioningSession:
    def __init__(self, adi: BaseADI, device: Device) -> None:
        self._adi = adi
        self._device = device

        self._http = httpx.AsyncClient(verify=get_ssl_context())
        self._url_bag: UrlBag | None = None

    @property
    def adi_pb(self) -> bytes | None:
        return self._adi.adi_pb

    @property
    def device(self) -> Device:
        return self._device

    async def close(self) -> None:
        """Close the provisioning HTTP client."""
        await self._http.aclose()

    async def is_provisioned(self) -> bool:
        return await self._adi.is_machine_provisioned()

    async def provision(self) -> None:
        _LOGGER.debug("Provisioning: started")
        urls = await self._get_urls()

        extra_headers = {
            "X-Apple-I-Client-Time": time(),
        }
        start_provisioning_plist = await self._post(
            _START,
            urls["midStartProvisioning"],
            plistlib.dumps({"Header": {}, "Request": {}}).decode(),
            extra_headers,
        )

        spim = _blob(_START, _response(_START, start_provisioning_plist), "spim")

        cpim = await self._adi.start_provisioning(spim)

        extra_headers = {
            "X-Apple-I-Client-Time": time(),
        }
        end_provisioning_plist = await self._post(
            _FINISH,
            urls["midFinishProvisioning"],
            plistlib.dumps(
                {
                    "Header": {},
                    "Request": {
                        "cpim": base64.b64encode(cpim.cpim).decode("utf-8"),
                    },
                },
            ).decode(),
            extra_headers,
        )

        spim_response = _response(_FINISH, end_provisioning_plist)

        # scope ulong routingInformation;
        # routingInformation = to!ulong(spimResponse["X-Apple-I-MD-RINFO"])
        # Everything is read and checked before the emulator is touched: a damaged answer then
        # leaves it unprovisioned, and the next attempt starts over instead of half-provisioned.
        persistent_token_metadata = _blob(_FINISH, spim_response, "ptm")
        trust_key = _blob(_FINISH, spim_response, "tk")
        routing_information = _routing(_FINISH, spim_response)

        await self._adi.end_provisioning(cpim.session, persistent_token_metadata, trust_key)

        # Routing updates are an optional async capability of an ADI implementation.
        set_idms_routing = getattr(self._adi, "set_idms_routing", None)
        if routing_information is not None and set_idms_routing is not None:
            await set_idms_routing(routing_information)
        _LOGGER.debug(
            "Provisioning: finished, routing information applied: %s",
            routing_information is not None and set_idms_routing is not None,
        )

    async def request_otp(self) -> OneTimePassword:
        return await self._adi.request_otp()

    async def _get_urls(self) -> UrlBag:
        # Kept for the life of the session, as released anisette 1.2.4 did: a retry after a
        # failed start or finish then needs no second lookup. Only checked URLs are kept.
        if self._url_bag is not None:
            _LOGGER.debug("%s: kept from an earlier attempt", _LOOKUP)
            return self._url_bag

        content = await self._get(_LOOKUP, "https://gsa.apple.com/grandslam/GsService2/lookup")
        plist = _plist(_LOOKUP, content)
        _log_fields(_LOOKUP, plist, ("urls",))
        urls = _field(_LOOKUP, plist, "urls", dict)
        _log_fields(_LOOKUP, urls, ("midStartProvisioning", "midFinishProvisioning"))

        self._url_bag = {
            "midStartProvisioning": _apple_url(urls, "midStartProvisioning"),
            "midFinishProvisioning": _apple_url(urls, "midFinishProvisioning"),
        }
        return self._url_bag

    async def _get(self, step: str, url: str, extra_headers: dict[str, str] | None = None) -> bytes:
        return await self._request(
            step,
            "GET",
            url,
            extra_headers or {},
        )

    async def _post(self, step: str, url: str, data: str, extra_headers: dict[str, str] | None = None) -> bytes:
        return await self._request(
            step,
            "POST",
            url,
            extra_headers or {},
            data=data,
        )

    async def _request(
        self,
        step: str,
        method: str,
        url: str,
        extra_headers: dict[str, str],
        data: str | None = None,
    ) -> bytes:
        headers = self._base_headers | extra_headers
        started = _time.perf_counter()
        # httpx error texts carry the URL and the request; only the class name is passed on.
        try:
            response = await self._http.request(method, url, content=data, headers=headers, timeout=5.0)
        except httpx.TimeoutException as err:
            _LOGGER.debug("%s: no answer after %.2f s (%s)", step, _time.perf_counter() - started, type(err).__name__)
            raise _error(
                step,
                f"Apple did not answer in time ({type(err).__name__}); "
                "check the internet connection of Home Assistant and try again",
            ) from None
        except httpx.HTTPError as err:
            _LOGGER.debug("%s: request failed after %.2f s (%s)", step, _time.perf_counter() - started, type(err).__name__)
            raise _error(
                step,
                f"the request to Apple failed ({type(err).__name__}); "
                "check the internet connection of Home Assistant and try again",
            ) from None
        _LOGGER.debug(
            "%s: HTTP %s after %.2f s, %d bytes",
            step,
            response.status_code,
            _time.perf_counter() - started,
            len(response.content),
        )
        if response.is_redirect:
            raise _error(step, f"Apple answered with a redirect (HTTP {response.status_code})")
        if not response.is_success:
            raise _error(step, f"Apple answered with HTTP {response.status_code}")
        return response.content

    @property
    def _base_headers(self) -> dict[str, str]:
        return {
            "User-Agent": self._device.user_agent,
            # they are somehow not using the plist content-type in AuthKit
            "Content-Type": "application/x-www-form-urlencoded",
            "Connection": "keep-alive",
            "X-Mme-Device-Id": self._device.device_uuid,
            # on macOS, MMe for the Client-Info header is written with 2 caps, while on Windows it is Mme...
            # and HTTP headers are supposed to be case-insensitive in the HTTP spec...
            "X-MMe-Client-Info": self._device.client_info,
            "X-Apple-I-MD-LU": self._device.local_user_uuid,
            "X-Apple-I-SRL-NO": self._device.serial,
            # "X-Apple-I-MLB": device.logicBoardSerialNumber, // 17 letters, uppercase in Apple's base 34
            # "X-Apple-I-ROM": device.romAddress, // 6 bytes, lowercase hexadecimal
            # different apps can be used, I already saw fmfd and Setup here
            # and Reprovision uses Xcode in some requests, so maybe it is possible here too.
            "X-Apple-Client-App-Name": "Setup",
        }


class ProvisioningError(RuntimeError):
    """Provisioning failed because of Apple's answer or the network.

    The message names the step and the problem in fixed words, plus at most an HTTP status,
    Apple's numeric error code or a field name. Callers show it to the user and log it, while
    Apple's answers can carry identifiers and secrets, so no value from an answer and nothing
    from the request may ever be put into it.
    """


_LOOKUP = "Looking up the provisioning URLs"
_START = "Starting provisioning"
_FINISH = "Finishing provisioning"

# The emulator copies spim, ptm and tk into a scratch area of about 256 KiB and does no bounds
# checks of its own. These are small blobs (their real size was not measured here), so 32 KiB
# leaves them ample room and keeps a damaged or hostile answer far away from that limit.
_MAX_BLOB_SIZE = 32 * 1024

# The two provisioning URLs come from the lookup answer. The host has to be apple.com or a name
# under it, in the lower-case form httpx connects to, and made only of letters, digits and hyphens.
_APPLE_HOST = re.compile(r"(?:[a-z0-9-]+\.)*apple\.com")


def _error(step: str, problem: str) -> ProvisioningError:
    return ProvisioningError(f"{step} failed: {problem}")


def _plist(step: str, content: bytes) -> dict:
    try:
        plist = plistlib.loads(content)
    except Exception:  # noqa: BLE001  # the parser's errors on arbitrary bytes are no closed set
        raise _error(step, "Apple's answer is not a property list") from None
    if not isinstance(plist, dict):
        raise _error(step, "Apple's answer is not a dictionary")
    return plist


def _field(step: str, mapping: dict, key: str, kind: type) -> Any:
    value = mapping.get(key)
    if value is None:
        raise _error(step, f"Apple's answer has no '{key}'")
    if not isinstance(value, kind):
        raise _error(step, f"'{key}' in Apple's answer has the wrong type")
    return value


# The fields of the answer that each step reads, for the debug lines.
_EXPECTED_FIELDS = {
    _START: ("spim",),
    _FINISH: ("ptm", "tk", "X-Apple-I-MD-RINFO"),
}


def _log_fields(step: str, mapping: dict, names: tuple[str, ...]) -> None:
    """Say at debug level which of the expected fields an answer has, by name."""
    if _LOGGER.isEnabledFor(logging.DEBUG):
        found = ", ".join(f"{name}: {'present' if name in mapping else 'missing'}" for name in names)
        _LOGGER.debug("%s: expected fields: %s", step, found)


def _response(step: str, content: bytes) -> dict:
    response = _field(step, _plist(step, content), "Response", dict)
    _check_status(response, step)
    _log_fields(step, response, _EXPECTED_FIELDS.get(step, ()))
    return response


def _blob(step: str, response: dict, key: str) -> bytes:
    value = _field(step, response, key, str)
    try:
        blob = base64.b64decode(value, validate=True)
    except ValueError:  # binascii.Error, or a string that is not ASCII
        raise _error(step, f"'{key}' in Apple's answer is not valid base64") from None
    if not blob:
        raise _error(step, f"'{key}' in Apple's answer is empty")
    if len(blob) > _MAX_BLOB_SIZE:
        raise _error(step, f"'{key}' in Apple's answer is larger than {_MAX_BLOB_SIZE} bytes")
    _LOGGER.debug("%s: '%s' decoded, %d bytes", step, key, len(blob))
    return blob


def _routing(step: str, response: dict) -> int | None:
    key = "X-Apple-I-MD-RINFO"
    value = response.get(key)
    if value is None:
        return None
    # Decimal digits only (int() would also take signs, spaces and underscores), at most the 20
    # of 2**64, and in the range macos.py accepts when it restores a saved state.
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < 1 << 64:
        raise _error(step, f"'{key}' in Apple's answer is not a valid routing number")
    return value


def _apple_url(urls: dict, key: str) -> str:
    url = _field(_LOOKUP, urls, key, str)
    try:
        # Checked with the parser the client uses, so the host checked is the host contacted.
        parsed = httpx.URL(url)
    except Exception:  # noqa: BLE001  # httpx.InvalidURL and errors from IDNA encoding
        raise _error(_LOOKUP, f"'{key}' in Apple's answer is not a valid URL") from None
    if parsed.scheme != "https" or parsed.userinfo or not _APPLE_HOST.fullmatch(parsed.host):
        raise _error(_LOOKUP, f"'{key}' in Apple's answer is not an https URL on an Apple host")
    return url


def _check_status(response: dict, step: str = "Provisioning") -> None:
    status = response.get("Status")
    if status is None:
        return
    if not isinstance(status, dict):
        raise _error(step, "'Status' in Apple's answer has the wrong type")
    code = status.get("ec")
    if code is None:
        return
    # Codes only: arbitrary response text can contain identifiers and secrets. True, False and
    # floats are no codes, and a number past 64 bits would put arbitrary digits into the text.
    if not isinstance(code, int) or isinstance(code, bool):
        raise _error(step, "Apple answered with a non-numeric status")
    if not -(1 << 63) <= code < 1 << 64:
        raise _error(step, "Apple answered with a status out of range")
    _LOGGER.debug("%s: Apple's status code %d", step, code)
    if code != 0:
        raise _error(step, f"Apple rejected it (code {code})")
