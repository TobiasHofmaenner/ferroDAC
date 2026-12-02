"""In-memory Modbus RTU temperature module for the modbus_temp driver suite.

No captured frames exist for the boards, so this models the wire protocol the driver
implements (function 0x03 over RTU framing) and nothing it does not rely on:

- ``FakeModbusSerial``: the slice of ``serial.Serial`` the driver touches (write /
  flush / read / reset_input_buffer / close / is_open / in_waiting) with a Modbus
  slave behind it: a register table and an address. A host frame is answered at
  once; the reply lands in the receive buffer and ``read(n)`` hands out at most
  ``n`` bytes of it (fewer than asked = pyserial's read timeout). The CRC here is
  written independently of the driver's, so a framing test is not tautological.
- ``MuteSerial``: an open port with nothing speaking Modbus behind it.
- ``FakePort``: a stand-in for the driver's ``_open_serial(port, baud, parity, timeout)``.

Fault hooks, armed before the exchange they should hit:

- ``drop_next(n=1)``: the module misses the next ``n`` host frames (no reply).
- ``corrupt_crc_next()``: the next reply's CRC is wrong.
- ``truncate_next(keep)``: only the first ``keep`` bytes of the next reply arrive.
- ``exception_next(code)``: the next request is answered with a Modbus exception.
- ``answer_as(slave)``: the next reply carries another slave address.
- ``fail_writes(exc)``: every host write raises ``exc`` (the adapter is gone).

Import with ``from modbus_fake import ...`` (pytest puts tests/ on sys.path).
"""

from __future__ import annotations

import threading
from typing import Optional

FC_READ_HOLDING = 0x03


def _crc(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            lsb = crc & 1
            crc >>= 1
            if lsb:
                crc ^= 0xA001
    return crc


def _frame(slave: int, function: int, payload: bytes) -> bytes:
    body = bytes((slave, function)) + payload
    return body + bytes((_crc(body) & 0xFF, _crc(body) >> 8))


class FakeModbusSerial:
    """A serial port with a Modbus RTU slave at the far end."""

    def __init__(self, registers: Optional[dict] = None, slave: int = 1):
        self.registers: dict = dict(registers if registers is not None
                                    else {0x0000: 235, 0x000A: 231})
        self.slave = slave
        self.is_open = True
        self.timeout = 0.6
        self.requests: list = []           # every host frame, in order
        self.resets = 0
        self._rx = bytearray()
        self._lock = threading.Lock()
        self._drop = 0
        self._corrupt = 0
        self._truncate: Optional[int] = None
        self._exception: Optional[int] = None
        self._as: Optional[int] = None
        self._write_exc: Optional[BaseException] = None

    # -- fault hooks ------------------------------------------------------------
    def drop_next(self, n: int = 1) -> None:
        self._drop += n

    def corrupt_crc_next(self) -> None:
        self._corrupt += 1

    def truncate_next(self, keep: int) -> None:
        self._truncate = keep

    def exception_next(self, code: int) -> None:
        self._exception = code

    def answer_as(self, slave: int) -> None:
        self._as = slave

    def fail_writes(self, exc: Optional[BaseException]) -> None:
        self._write_exc = exc

    # -- the module -------------------------------------------------------------
    def _reply(self, req: bytes) -> Optional[bytes]:
        """The module's answer to one host frame; None = silence (a frame with a bad
        CRC or for another slave is ignored on a real bus)."""
        if len(req) < 4 or _crc(req[:-2]) != int.from_bytes(req[-2:], "little"):
            return None
        addr, fc = req[0], req[1]
        if addr != self.slave:
            return None
        if self._exception is not None:
            code, self._exception = self._exception, None
            return _frame(addr, fc | 0x80, bytes((code,)))
        if fc != FC_READ_HOLDING:
            return _frame(addr, fc | 0x80, b"\x01")
        start = int.from_bytes(req[2:4], "big")
        count = int.from_bytes(req[4:6], "big")
        regs = range(start, start + count)
        if not count or any(r not in self.registers for r in regs):
            return _frame(addr, fc | 0x80, b"\x02")
        payload = bytes((2 * count,)) + b"".join(
            (self.registers[r] & 0xFFFF).to_bytes(2, "big") for r in regs)
        return _frame(addr, fc, payload)

    # -- the pyserial surface -----------------------------------------------------
    @property
    def in_waiting(self) -> int:
        with self._lock:
            return len(self._rx)

    def write(self, data) -> int:
        data = bytes(data)
        with self._lock:
            if not self.is_open:
                raise OSError("write to a closed port")
            if self._write_exc is not None:
                raise self._write_exc
            self.requests.append(data)
            if self._drop > 0:
                self._drop -= 1
                return len(data)
            reply = self._reply(data)
            if reply is None:
                return len(data)
            if self._as is not None:
                reply, self._as = _frame(self._as, reply[1], reply[2:-2]), None
            if self._corrupt > 0:
                self._corrupt -= 1
                reply = reply[:-1] + bytes((reply[-1] ^ 0xFF,))
            if self._truncate is not None:
                reply, self._truncate = reply[:self._truncate], None
            self._rx += reply
        return len(data)

    def flush(self) -> None:
        pass

    def read(self, size: int = 1) -> bytes:
        with self._lock:
            if not self.is_open:
                raise OSError("read from a closed port")
            out = bytes(self._rx[:size])
            del self._rx[:size]
            return out

    def reset_input_buffer(self) -> None:
        with self._lock:
            self.resets += 1
            self._rx.clear()

    def close(self) -> None:
        self.is_open = False


class MuteSerial(FakeModbusSerial):
    """An open port with nothing (or nothing speaking Modbus) behind it."""

    def _reply(self, req: bytes) -> Optional[bytes]:
        return None


class ChattySerial(FakeModbusSerial):
    """A port with some other instrument behind it that answers every line."""

    def _reply(self, req: bytes) -> Optional[bytes]:
        return b"\x15\r\n"             # a Pfeiffer NAK


class FakePort:
    """A patchable ``_open_serial(port, baud, parity, timeout)``.

    Hands out ``fake`` (re-opened) when the host opens it at ``baud`` / ``parity``
    (``None``: any) and a ``MuteSerial`` otherwise, the way a wrong line setting
    leaves the host hearing nothing it can parse. ``opens`` logs every
    ``(port, baud, parity)``; set ``fail = True`` to make opening raise, or to an
    exception instance to raise that (e.g. ``winserial_fake.access_denied``).
    """

    def __init__(self, fake: FakeModbusSerial, baud: Optional[int] = None,
                 parity: Optional[str] = None):
        self.fake = fake
        self.baud = baud
        self.parity = parity
        self.fail: "bool | BaseException" = False
        self.opens: list = []

    def __call__(self, port: str, baud: int, parity: str = "N", timeout: float = 0.6):
        self.opens.append((port, baud, parity))
        if isinstance(self.fail, BaseException):
            raise self.fail
        if self.fail:
            raise OSError(f"could not open port {port!r}")
        if (self.baud is not None and baud != self.baud) or \
                (self.parity is not None and parity != self.parity):
            return MuteSerial()
        self.fake.is_open = True
        return self.fake
