from __future__ import annotations
from abc import ABC, abstractmethod
from ctypes import c_ulonglong
from dataclasses import dataclass
from typing import Protocol, TypeVar
from typing_extensions import Self
@dataclass(frozen=True, slots=True)
class CPIM:
    """Client provisioning intermediate metadata."""

    cpim: bytes
    session: int


@dataclass(frozen=True)
class OneTimePassword:
    otp: bytes
    machine_id: bytes


_T0_co = TypeVar("_T0_co", bound="BaseADI", covariant=True)


class ADIFactory(Protocol[_T0_co]):
    def __call__(self, identifier: str, adi_pb: bytes | None) -> _T0_co: ...


class BaseADI(ABC):
    def __init__(self) -> None:
        raise NotImplementedError

    @classmethod
    @abstractmethod
    def create(cls, url: str | None = None, /) -> ADIFactory[Self]:
        raise NotImplementedError

    @property
    @abstractmethod
    def adi_pb(self) -> bytes | None:
        raise NotImplementedError

    @abstractmethod
    async def start_provisioning(
        self,
        spim: bytes,
        ds_id: int = c_ulonglong(-2).value,
    ) -> CPIM:
        raise NotImplementedError

    @abstractmethod
    async def end_provisioning(
        self,
        session: int,
        persistent_token_metadata: bytes,
        trust_key: bytes,
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    async def is_machine_provisioned(self, ds_id: int = c_ulonglong(-2).value) -> bool:
        raise NotImplementedError

    @abstractmethod
    async def request_otp(self, ds_id: int = c_ulonglong(-2).value) -> OneTimePassword:
        raise NotImplementedError


