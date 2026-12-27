# pyright: reportExplicitAny=false

"""What this integration adds to the sign-in requests of FindMy.py (Grand Slam, "GSA").

Naming the app
--------------
Since 2026-12-25 Apple is reported to answer the first sign-in request with error -20970, "Your
account information was entered incorrectly", if the request does not say which app it comes from.
The account is not looked at then. Any name that is not empty is reported to do (measurements in
FrizzleM/SideInstaller@02dea16; the same fix in xtool-org/xtool#567, nab138/isideload@476ca11 and
juju35/ha-findmy#28). FindMy.py 0.10.2 names none, so both backends add :data:`APP_HEADERS` here.
Not verified against Apple by this fork.

As in those reports only the two requests of the password exchange carry the name, not the
requests for a 2FA code or for iCloud. The name is our own, not one of Apple's.

Keeping Apple's error code
--------------------------
The library puts Apple's message into its exception, but not the number that goes with it. The
message for -20970 reads like a wrong password, so the config flow needs the number to tell the
two apart. :func:`keep_error_code` appends it to the message before the library reads that, and
:func:`error_code` reads it back from the exception.
"""

from __future__ import annotations

import plistlib
import re
from typing import TYPE_CHECKING, Any, cast, override

from findmy import AsyncAppleAccount, InvalidCredentialsError, UnhandledProtocolError

if TYPE_CHECKING:
    from collections.abc import Mapping

APP_HEADERS: Mapping[str, str] = {
    "X-Apple-Client-App-Name": "hass-findmy",
    "X-Apple-I-Client-Bundle-Id": "hass.findmy",
}

# Apple did not accept the request as one for a known account: no app named, or a mistyped address.
ACCOUNT_NOT_CHECKED = -20970
# "Possible environment mismatch": Apple turned the (emulated) device away.
DEVICE_REFUSED = -29004

_CODE = re.compile(r" \((-?\d{1,19})\)$")


def keep_error_code(status: object) -> None:
    """Append Apple's error code to the message of a failed answer, in place."""
    if not isinstance(status, dict):
        return
    fields = cast("dict[str, object]", status)
    code, message = fields.get("ec"), fields.get("em")
    if isinstance(code, int) and code != 0 and isinstance(message, str):
        fields["em"] = f"{message} ({code})"


def error_code(err: BaseException) -> int | None:
    """Apple's error code of a rejected sign-in, or None if there is none."""
    if not isinstance(err, InvalidCredentialsError):
        return None
    match = _CODE.search(str(err))
    return int(match[1]) if match else None


class NamedAppleAccount(AsyncAppleAccount):
    """An account of the released library whose sign-in requests name the app.

    For the integrated and the remote Anisette provider; the macOS backend has a request of its
    own. The override follows ``_gsa_request`` of FindMy.py 0.10.2, whose source is pinned by
    tests/test_macos_library_pin.py. It adds the headers and the error code and nothing else.
    """

    @override
    async def _gsa_request(self, parameters: dict[str, Any]) -> dict[str, Any]:
        cpd = await self._anisette.get_cpd(self._uid, self._devid)
        response = await self._http.post(
            self._ENDPOINT_GSA,
            headers={
                "Content-Type": "text/x-xml-plist",
                "Accept": "*/*",
                "User-Agent": "akd/1.0 CFNetwork/978.0.7 Darwin/18.7.0",
                "X-MMe-Client-Info": self._anisette.client,
                **APP_HEADERS,
            },
            data=plistlib.dumps(
                {"Header": {"Version": "1.0.1"}, "Request": {"cpd": cpd, **parameters}}
            ),
        )
        if not response.ok:
            msg = f"Error response for GSA request: {response.status_code}"
            raise UnhandledProtocolError(msg)
        answer = cast("dict[str, Any]", response.plist()["Response"])
        keep_error_code(answer.get("Status"))
        return answer
