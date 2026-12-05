# pyright: basic
"""Use the integration's provisioned Mac identity with the iCloud import client.

Everything here lives on the import worker. The existing account's live objects,
password and report tokens are never used or modified.
"""

from __future__ import annotations

import copy
import plistlib
import re
from typing import TYPE_CHECKING, Any, Self

from ._vendor import findmy_icloud as cloud
from .experimental_macos import MacOSAnisetteProvider, MacOSBackendError

if TYPE_CHECKING:
    from pathlib import Path

_2FA_REQUIRED = 409


class ImportMacOSAnisetteProvider(cloud.BaseAnisetteProvider):
    """Adapt the saved provider without creating a new emulated device."""

    def __init__(self, state: dict, binary: Path) -> None:
        device = state["device"]
        platform = re.fullmatch(r"<([^>]+)> <([^;]+);([^;]+);([^>]+)> <.+>", device["clientInfo"])
        agent = re.fullmatch(r"\S+ CFNetwork/(\S+) Darwin/(\S+)", device["userAgent"])
        if platform is None or agent is None or not state.get("adi_pb"):
            message = "The saved Mac backend has no usable provisioned identity"
            raise ValueError(message)
        model, os_name, os_version, os_build = platform.groups()
        cfnetwork, darwin = agent.groups()
        super().__init__(
            serial=device["serial"],
            identity=cloud.DeviceIdentity(model, os_name, os_version, os_build, cfnetwork, darwin),
        )
        self.provider = MacOSAnisetteProvider.from_json(copy.deepcopy(state), binary=binary)

    @classmethod
    def from_json(cls, val: dict, /, *, binary: Path | None = None) -> Self:
        if binary is None:
            message = "Restoring the import provider requires the validated binary"
            raise ValueError(message)
        return cls(val, binary)

    @property
    def client(self) -> str:
        return self.provider.client

    @property
    def user_agent(self) -> str:
        return self.provider.user_agent

    @property
    def otp(self) -> str:
        return self.provider.otp

    @property
    def machine(self) -> str:
        return self.provider.machine

    async def get_headers(
        self,
        user_id: str,
        device_id: str,
        serial: str | None = None,
        with_client_info: bool = False,  # noqa: FBT001, FBT002 - provider interface
    ) -> dict[str, str]:
        session = self.provider._session  # noqa: SLF001 - bridge owns this provider
        if session is None or not await session.is_provisioned():
            message = (
                "The saved Mac identity is no longer provisioned; sign in to that account again"
            )
            raise MacOSBackendError(message)
        return await self.provider.get_headers(
            user_id, device_id, serial or self.serial, with_client_info
        )

    def to_json(self) -> dict:
        return self.provider.to_json()

    async def close(self) -> None:
        await self.provider.close()


class ImportMacOSAccount(cloud.AsyncAppleAccount):
    """Keep the working backend's GSA headers and the fork's keychain APIs."""

    async def _gsa_request(self, parameters: dict[str, Any]) -> dict[str, Any]:
        # Match experimental_macos.MacOSAppleAccount's working GSA request.
        # The fork's transport already closes GSA connections between requests.
        cpd = await self._anisette.get_cpd(self._uid, self._devid)
        response = await self._http.post(
            self._ENDPOINT_GSA,
            headers={
                "Content-Type": "text/x-xml-plist",
                "Accept": "*/*",
                "User-Agent": self.identity.user_agent("akd/1.0"),
                "X-MMe-Client-Info": self._anisette.client,
            },
            data=plistlib.dumps(
                {"Header": {"Version": "1.0.1"}, "Request": {"cpd": cpd, **parameters}}
            ),
        )
        if not response.ok:
            message = f"GSA returned HTTP {response.status_code}"
            raise cloud.UnhandledProtocolError(message)
        result = response.plist()["Response"]
        status = result["Status"]
        if (
            parameters.get("o") == "complete"
            and status.get("hsc") == _2FA_REQUIRED
            and not status.get("au")
        ):
            status["au"] = "trustedDeviceSecondaryAuth"
        return result
