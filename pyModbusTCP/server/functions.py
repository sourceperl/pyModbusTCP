""" pyModbusTCP server: the Modbus functions, as handlers of a registry.

A function handler takes a Request and returns the response PDU (bytes, the function code first). It raises a
ModbusException (like IllegalDataAddress) for an exception response. The server routes each request to the handler
of its function code (ModbusServer.functions), or to its fallback for the other codes::

    @server.function(0x41)
    def my_function(req: Request) -> bytes:
        (address,) = req.unpack('>H', 1, 3)
        with req.transaction() as tx:
            value = tx.read(Space.HOLDING_REGISTERS, address)[0]
        return req.reply('>H', value)

Every standard function runs in one transaction of the store: it's atomic (like the write then the read of 0x17).
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..constants import (
    ENCAPSULATED_INTERFACE_TRANSPORT,
    MAX_PDU_SIZE,
    MAX_READ_BITS,
    MAX_READ_REGS,
    MAX_WRITE_BITS,
    MAX_WRITE_READ_REGS,
    MAX_WRITE_REGS,
    MEI_TYPE_READ_DEVICE_ID,
    READ_COILS,
    READ_DEVICE_ID_BASIC,
    READ_DEVICE_ID_CODES,
    READ_DEVICE_ID_EXTENDED,
    READ_DEVICE_ID_REGULAR,
    READ_DEVICE_ID_SPECIFIC,
    READ_DISCRETE_INPUTS,
    READ_HOLDING_REGISTERS,
    READ_INPUT_REGISTERS,
    WRITE_MULTIPLE_COILS,
    WRITE_MULTIPLE_REGISTERS,
    WRITE_READ_MULTIPLE_REGISTERS,
    WRITE_SINGLE_COIL,
    WRITE_SINGLE_REGISTER,
)
from ..utils import _pack_bits, _unpack_bits
from .errors import (
    DataFormatError,
    IllegalDataAddress,
    IllegalDataValue,
    IllegalFunction,
    PDUDecodeError,
)
from .session import always_connected
from .store import DataStore, RequestContext, Space, Transaction

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from .device_id import DeviceIdentification


@dataclass
class Request:
    """A request given to a function handler."""

    # the request PDU (function code first)
    pdu: bytes
    # where the request comes from (client, unit id, function code)
    ctx: RequestContext
    # the data store of the unit id of the request. Its transactions without a context (store.transaction(),
    # store.app) are the access of the application, never checked by the wrappers (ReadOnly, AccessControl, Guard):
    # a handler opens its transactions with transaction(), the context of the request
    store: DataStore
    # the device identification of the server (function 0x2B/0x0E), if any
    device_id: DeviceIdentification | None = None
    # False once the client has closed the TCP connection of the request (nobody waits for the response anymore), for a
    # handler that makes the request wait: a check without blocking, from any thread
    client_connected: Callable[[], bool] = field(default=always_connected, repr=False, compare=False)

    @property
    def function_code(self) -> int:
        """The function code of the request (the first byte of the PDU)."""
        return self.pdu[0]

    def unpack(self, fmt: str, from_byte: int | None = None, to_byte: int | None = None) -> tuple[Any, ...]:
        """Decode a part of the PDU with struct.

        :param fmt: struct format; its byte order prefix is used as is ('<' for little endian data...), a format
            without prefix is big endian (the byte order of Modbus), not the native order of struct
        :param from_byte: index in the PDU of the first byte to decode (0: the function code; default: the start)
        :param to_byte: index of the byte after the last one (default: the end of the PDU)
        :returns: the values decoded
        :raises PDUDecodeError: if this part is too short (the client gets an "illegal data value" exception)
        """
        fmt = _with_byte_order(fmt)
        raw_section = self.pdu[from_byte:to_byte]
        try:
            return struct.unpack(fmt, raw_section)
        except struct.error:
            raise PDUDecodeError(f"unable to decode PDU (fmt: '{fmt}', values: {raw_section!r})") from None

    def reply(self, fmt: str = '', *args: Any) -> bytes:
        """Build a response PDU: the function code of the request, then args packed with struct.

        :param fmt: struct format of the fields after the function code; its byte order prefix is used as is ('<'
            for little endian data...), a format without prefix is big endian (the byte order of Modbus), not the
            native order of struct
        :param args: the values of these fields
        :returns: the response PDU
        :raises DataFormatError: if a value doesn't fit its field (the client gets a "slave device failure")
        """
        fmt = _with_byte_order(fmt)
        try:
            return bytes([self.function_code]) + struct.pack(fmt, *args)
        except struct.error as e:
            raise DataFormatError(f'unable to build the response PDU (fmt: {fmt}, values: {args}): {e}') from None

    def transaction(self) -> AbstractContextManager[Transaction]:
        """A transaction of the store, with the context of this request: the one of a handler.

        The wrappers of the store (ReadOnly, AccessControl, Guard) check each access of the client, and
        MemoryStore.lock_timeout applies. req.store.transaction() and req.store.app, without the context, are the
        access of the application: never checked, whatever the client.
        """
        return self.store.transaction(self.ctx)


def _with_byte_order(fmt: str) -> str:
    """A struct format with a byte order: its own prefix if any ('<', '>', '!', '=', '@'), else big endian ('>', the
    byte order of Modbus) instead of the native order of struct."""
    return fmt if fmt[:1] in ('<', '>', '!', '=', '@') else '>' + fmt


# a function handler: returns the response PDU, raises a ModbusException for an exception response
FunctionHandler = Callable[[Request], bytes]


def _check_size(req: Request, size: int) -> None:
    """A request of a standard function has exactly the size of its fields (function code included).

    A missing byte, or a byte after the fields, is an "illegal data value" (03), never executed: a request with bytes
    after its data is not the request of the client (a bug, a frame cut or merged by a gateway, the remains of
    another request), and a gateway that relays it to a serial line would write them in the same RTU frame (a hidden
    request for a slave that ends a frame by its size, see mbtcp-tcp2rtu).

    :raises IllegalDataValue: if the PDU is not exactly size bytes
    """
    if len(req.pdu) != size:
        raise IllegalDataValue()


def read_bits(req: Request) -> bytes:
    """Functions Read Coils (0x01) and Read Discrete Inputs (0x02)."""
    _check_size(req, 5)
    (address, quantity) = req.unpack('>HH', 1, 5)
    if not 1 <= quantity <= MAX_READ_BITS:
        raise IllegalDataValue()
    space = Space.COILS if req.function_code == READ_COILS else Space.DISCRETE_INPUTS
    with req.transaction() as tx:
        bits = tx.read(space, address, quantity)
    data = _pack_bits(bits)
    return req.reply(f'>B{len(data)}s', len(data), data)


def read_words(req: Request) -> bytes:
    """Functions Read Holding Registers (0x03) and Read Input Registers (0x04)."""
    _check_size(req, 5)
    (address, quantity) = req.unpack('>HH', 1, 5)
    if not 1 <= quantity <= MAX_READ_REGS:
        raise IllegalDataValue()
    space = Space.HOLDING_REGISTERS if req.function_code == READ_HOLDING_REGISTERS else Space.INPUT_REGISTERS
    with req.transaction() as tx:
        words = tx.read(space, address, quantity)
    return req.reply(f'>B{quantity}H', quantity * 2, *words)


def write_single_coil(req: Request) -> bytes:
    """Function Write Single Coil (0x05)."""
    _check_size(req, 5)
    (address, value) = req.unpack('>HH', 1, 5)
    if value not in (0x0000, 0xFF00):
        raise IllegalDataValue()
    with req.transaction() as tx:
        tx.write(Space.COILS, address, [value == 0xFF00])
    return req.reply('>HH', address, value)


def write_single_register(req: Request) -> bytes:
    """Function Write Single Register (0x06)."""
    _check_size(req, 5)
    (address, value) = req.unpack('>HH', 1, 5)
    with req.transaction() as tx:
        tx.write(Space.HOLDING_REGISTERS, address, [value])
    return req.reply('>HH', address, value)


def write_multiple_coils(req: Request) -> bytes:
    """Function Write Multiple Coils (0x0F)."""
    (address, quantity, byte_count) = req.unpack('>HHB', 1, 6)
    # byte count must match the quantity, the data must be complete, no byte after them (see _check_size())
    if not (1 <= quantity <= MAX_WRITE_BITS and byte_count == (quantity + 7) // 8 and len(req.pdu) == 6 + byte_count):
        raise IllegalDataValue()
    bits = _unpack_bits(req.pdu[6:6 + byte_count], quantity)
    with req.transaction() as tx:
        tx.write(Space.COILS, address, bits)
    return req.reply('>HH', address, quantity)


def write_multiple_registers(req: Request) -> bytes:
    """Function Write Multiple Registers (0x10)."""
    (address, quantity, byte_count) = req.unpack('>HHB', 1, 6)
    if not (1 <= quantity <= MAX_WRITE_REGS and byte_count == quantity * 2 and len(req.pdu) == 6 + byte_count):
        raise IllegalDataValue()
    words = list(req.unpack(f'>{quantity}H', 6, 6 + byte_count))
    with req.transaction() as tx:
        tx.write(Space.HOLDING_REGISTERS, address, words)
    return req.reply('>HH', address, quantity)


def write_read_multiple_registers(req: Request) -> bytes:
    """Function Write Read Multiple Registers (0x17).

    The write is done before the read, in one transaction: no other access can occur between them, and if the read
    fails (like an invalid address), the values written in memory are restored (not what the write function of a
    mapped range did, see MemoryStore.map()).
    """
    (read_address, read_quantity, write_address, write_quantity, byte_count) = req.unpack('>HHHHB', 1, 10)
    if not (1 <= write_quantity <= MAX_WRITE_READ_REGS and byte_count == write_quantity * 2
            and len(req.pdu) == 10 + byte_count and 1 <= read_quantity <= MAX_READ_REGS):
        raise IllegalDataValue()
    words = list(req.unpack(f'>{write_quantity}H', 10, 10 + byte_count))
    with req.transaction() as tx:
        tx.write(Space.HOLDING_REGISTERS, write_address, words)
        read_words = tx.read(Space.HOLDING_REGISTERS, read_address, read_quantity)
    return req.reply(f'>B{read_quantity}H', read_quantity * 2, *read_words)


# read device identification, stream access: ReadDevId code -> last object id. The categories are cumulative, as in
# the spec ("in addition to"): regular is the basic and the regular objects (0x00 to 0x7F), extended all of them
_DEVICE_ID_STREAM_LAST_ID = {READ_DEVICE_ID_BASIC: 0x02, READ_DEVICE_ID_REGULAR: 0x7f, READ_DEVICE_ID_EXTENDED: 0xff}


def encapsulated_interface_transport(req: Request) -> bytes:
    """Modbus Encapsulated Interface transport (0x2B): only the read device identification (MEI type 0x0E).

    The spec sees each MEI type as a function of its own (43/14 for the read device identification): another MEI type,
    or 43/14 on a server without device identification, is a function the server doesn't support, an illegal function
    (0x01, the first test of the state diagram of 43/14), like the response of mbtcp-tcp2rtu to a filtered MEI type.
    """
    (mei_type,) = req.unpack('B', 1, 2)
    if mei_type != MEI_TYPE_READ_DEVICE_ID:
        raise IllegalFunction()
    _check_size(req, 4)
    (device_id_code, object_id) = req.unpack('BB', 2, 4)
    if device_id_code not in READ_DEVICE_ID_CODES:
        raise IllegalDataValue()
    device_id = req.device_id
    if device_id is None:
        raise IllegalFunction()
    if device_id_code == READ_DEVICE_ID_SPECIFIC:
        # individual access: an unknown object is an illegal data address
        if object_id not in device_id:
            raise IllegalDataAddress()
        objects = device_id.items(start=object_id, end=object_id)
    else:
        # stream access: basic, regular or extended objects (READ_DEVICE_ID_BASIC, _REGULAR, _EXTENDED)
        last_id = _DEVICE_ID_STREAM_LAST_ID[device_id_code]
        # an object id that doesn't match a known object of the requested level: the spec answers "as if object 0
        # were pointed out (restart at the beginning)"
        if not (object_id <= last_id and object_id in device_id):
            object_id = 0
        objects = device_id.items(start=object_id, end=last_id)
    conformity_level = device_id.conformity_level
    more_follows = 0
    next_object_id = 0
    head_size = 7
    data = b''
    number_of_objs = 0
    for obj_id, obj_value in objects:
        block = struct.pack(f'BB{len(obj_value)}s', obj_id, len(obj_value), obj_value)
        # stop before an object that would exceed the max PDU size: the client asks the next one
        if head_size + len(data) + len(block) > MAX_PDU_SIZE:
            more_follows = 0xff
            next_object_id = obj_id
            break
        data += block
        number_of_objs += 1
    return req.reply('>BBBBBB', mei_type, device_id_code, conformity_level, more_follows, next_object_id,
                     number_of_objs) + data


# the standard functions of the server (a copy is the default of ModbusServer.functions)
STANDARD_FUNCTIONS: dict[int, FunctionHandler] = {
    READ_COILS: read_bits,
    READ_DISCRETE_INPUTS: read_bits,
    READ_HOLDING_REGISTERS: read_words,
    READ_INPUT_REGISTERS: read_words,
    WRITE_SINGLE_COIL: write_single_coil,
    WRITE_SINGLE_REGISTER: write_single_register,
    WRITE_MULTIPLE_COILS: write_multiple_coils,
    WRITE_MULTIPLE_REGISTERS: write_multiple_registers,
    WRITE_READ_MULTIPLE_REGISTERS: write_read_multiple_registers,
    ENCAPSULATED_INTERFACE_TRANSPORT: encapsulated_interface_transport,
}
