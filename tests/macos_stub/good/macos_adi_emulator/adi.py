# pyright: basic, reportAttributeAccessIssue=false
"""Stand-in for ``macos_adi_emulator.adi`` that runs in the real emulator child process.

No Unicorn, no Apple binary. It has the surface the integration uses (``Adid(binary=,
host_uuid=)``, ``stubs.files``, the five ADI calls, ``AdidError``). The test chooses what it
does: the fake binary's bytes choose what the constructor (the daemon's boot) does, and the
SPIM passed to ``start_provisioning`` chooses what that call does. The child has a reduced
environment and a fixed command line, so these are the only ways in.
"""

from __future__ import annotations

import ctypes
import faulthandler
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

SECRET = "secret-text-that-must-not-leave-the-child"


class AdidError(Exception):
    """The emulator's daemon status error."""


def _act(command: bytes, files: dict) -> object:  # noqa: C901, PLR0912
    """Do what ``command`` says; return a value for a command that returns normally."""
    if command == b"ok":
        return None
    if command.startswith(b"sleep:"):
        time.sleep(float(command[6:]))
        return None
    if command == b"hang":
        files["/adi.pb"] = bytearray(b"half-written")
        while True:
            time.sleep(0.01)
    if command == b"spin":
        while True:
            pass
    if command == b"exit":
        os._exit(9)
    if command == b"abort":
        os.abort()
    if command == b"segv":
        # A read of address 0 in C code. Not through ctypes: on Windows ctypes turns an access
        # violation in a foreign call into an OSError.
        faulthandler._read_null()
    if command == b"raise":
        files["/adi.pb"] = bytearray(b"half-written")
        raise RuntimeError(SECRET)
    if command == b"status":
        files["/var/db/fpsd/adi/x"] = bytearray(b"daemon-chose-this")
        msg = "adid returned -45061 (kADIErrorNotProvisioned)"
        raise AdidError(msg)
    if command == b"status-subclass":
        msg = "adid returned -1 (x)"
        raise type("Derived", (AdidError,), {})(msg)
    if command == b"status-other-text":
        raise AdidError(SECRET)
    if command == b"print":
        print(SECRET * 100)  # noqa: T201  # the point of this command
        sys.stdout.flush()
        os.write(1, b"raw fd 1 " + SECRET.encode() + b"\n")
        sys.stderr.write(SECRET + "\n")
        sys.stderr.flush()
        _native_stdout(b"native stdout " + SECRET.encode() + b"\n")
        return None
    if command == b"huge":
        return b"x" * (5 * 1024 * 1024)
    if command == b"object":
        return object()
    msg = "unknown command"
    raise ValueError(msg)


def _native_stdout(data: bytes) -> None:
    """Write to the process's standard output the way native code does, past Python's objects."""
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        written = ctypes.c_ulong()
        kernel32.WriteFile(ctypes.c_void_p(handle), data, len(data), ctypes.byref(written), None)
    else:
        libc = ctypes.CDLL(None)
        libc.write(1, data, len(data))


class Adid:
    def __init__(self, *, binary, host_uuid) -> None:
        if not binary.is_file():
            msg = "no binary"
            raise FileNotFoundError(msg)
        data = binary.read_bytes()
        self.stubs = SimpleNamespace(files={})
        self.binary_path = str(binary)
        self.binary_sha256 = hashlib.sha256(data).hexdigest()
        self.host_uuid = host_uuid
        for line in data.splitlines():
            if line.startswith(b"boot="):
                _act(line[5:], self.stubs.files)

    def is_machine_provisioned(self, ds_id):
        return "/adi.pb" in self.stubs.files

    def start_provisioning(self, ds_id, spim):
        if spim == b"whoami":
            facts = {
                "binary_path": self.binary_path,
                "binary_sha256": self.binary_sha256,
                "host_uuid": self.host_uuid.hex(),
                "ds_id": ds_id,
                "pid": os.getpid(),
                "argv": sys.argv,
                "environment": sorted(os.environ),
                "binary_exists": Path(self.binary_path).exists(),
            }
            return json.dumps(facts).encode(), 1
        value = _act(spim, self.stubs.files)
        if value is not None:
            return value, 1
        return b"cpim", 7

    def end_provisioning(self, session, ptm, tk):
        self.stubs.files["/adi.pb"] = bytearray(ptm)

    def request_otp(self, ds_id):
        count = int(self.stubs.files.get("/otp-count", b"0")) + 1
        self.stubs.files["/otp-count"] = bytearray(str(count).encode())
        return b"machine", b"otp-%d" % count

    def set_idms_routing(self, ds_id, routing):
        self.stubs.files["/routing"] = bytearray(str(routing).encode())
