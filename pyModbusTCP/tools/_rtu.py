"""The Modbus/RTU side of the serial tools (gateways, mbtcp-rtu-scan, mbtcp-client --serial): frames, timings, errors.

Needs pyserial, like these tools (pip install "pyModbusTCP[serial]").
"""

import errno
import logging
import struct
import sys
import time
from typing import Any

from ._common import (
    BROADCAST_ADDRESS,
    MAX_SLAVE_ADDRESS,
    MIN_EOF_DELAY,
    SERIAL_MISSING_MSG,
)

try:
    from serial import PARITY_EVEN, PARITY_NONE, PARITY_ODD, Serial, serialutil
except ModuleNotFoundError as _exc:
    # pyserial is optional: give the way to install it instead of a bare "No module named 'serial'"
    if _exc.name != 'serial':
        raise
    raise ModuleNotFoundError(SERIAL_MISSING_MSG, name='serial') from _exc

from ..constants import (
    ENCAPSULATED_INTERFACE_TRANSPORT,
    GET_COMM_EVENT_COUNTER,
    GET_COMM_EVENT_LOG,
    MASK_WRITE_REGISTER,
    MEI_TYPE_READ_DEVICE_ID,
    READ_COILS,
    READ_DISCRETE_INPUTS,
    READ_EXCEPTION_STATUS,
    READ_FIFO_QUEUE,
    READ_FILE_RECORD,
    READ_HOLDING_REGISTERS,
    READ_INPUT_REGISTERS,
    REPORT_SERVER_ID,
    WRITE_FILE_RECORD,
    WRITE_MULTIPLE_COILS,
    WRITE_MULTIPLE_REGISTERS,
    WRITE_READ_MULTIPLE_REGISTERS,
    WRITE_SINGLE_COIL,
    WRITE_SINGLE_REGISTER,
)
from ..server._common import LogThrottle
from ..utils import crc16

# exceptions raised by the serial port when the device is lost (explicit type,
# so both branches below have the same type for mypy)
SERIAL_IO_ERRORS: tuple[type[BaseException], ...] = (serialutil.SerialException, OSError)
# a sys.platform test (not a try/except ImportError) so that mypy knows termios is POSIX only
if sys.platform != 'win32':
    import termios

    # termios.error is neither a SerialException nor an OSError: pyserial lets it
    # escape from reset_input_buffer()/flush() when the adapter is unplugged
    SERIAL_IO_ERRORS += (termios.error,)

# the parities of the serial tools (the letter of their options) -> the ones of pyserial
PARITIES = {'N': PARITY_NONE, 'E': PARITY_EVEN, 'O': PARITY_ODD}
# delay between two attempts to reopen a lost serial port (seconds)
RECONNECT_DELAY = 1.0
# max time between two checks of the stop flag of a gateway, while it waits for something (seconds)
STOP_POLL_DELAY = 0.5
# once the stop is asked, max time that a gateway gives to the exchange in progress (seconds), however long its timeout:
# less than the delay before a SIGKILL (10 s for docker stop, 90 s for systemd)
STOP_DELAY = 5.0
# max size of a modbus RTU frame (spec)
MAX_RTU_FRAME = 256
# min size of a RTU frame: slave address, function code, CRC16 (a request like "read exception status", 0x07); a
# response has at least one more byte (data, or the code of an exception)
MIN_RTU_FRAME = 4
# BROADCAST_ADDRESS (0), MAX_SLAVE_ADDRESS (247) and MIN_EOF_DELAY: from _common (without pyserial, for the argparse
# types and the help of the options)
__all__ = ['BROADCAST_ADDRESS', 'MAX_RTU_FRAME', 'MAX_SLAVE_ADDRESS', 'MIN_EOF_DELAY', 'MIN_RTU_FRAME',
           'RECONNECT_DELAY', 'SERIAL_IO_ERRORS', 'STOP_DELAY', 'STOP_POLL_DELAY', 'ModbusRTUFrame', 'SerialLink',
           'hexdump', 'open_serial', 'request_size_ok', 'response_matches', 't35']


def hexdump(data: bytes) -> str:
    """Format a raw frame for logs, like "[8 bytes] 01 03 00 00 00 01 84 0A"."""
    return f"[{len(data)} bytes] {data.hex(' ').upper()}"


def open_serial(device: str, **settings: Any) -> Serial:
    """Open a serial port for this process only: two masters on the same line would mix their frames.

    On Linux and macOS, pyserial takes a lock (flock) on the device before it changes any setting, and takes it again
    when a lost port is reopened. This lock only stops the programs that take it too (like the tools of this package).
    On Windows, a serial port is always exclusive.

    :param device: name of the serial port (like /dev/ttyUSB0 or COM3)
    :param settings: the other arguments of serial.Serial (baudrate, parity...)
    :raises serialutil.SerialException: the port can't be opened, or another program uses it
    """
    try:
        return Serial(port=device, exclusive=True, **settings)
    except serialutil.SerialException as e:
        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            raise serialutil.SerialException(e.errno, f'port {device} is already used by another program') from e
        raise


def read_rtu_frame(port: Serial, first_byte_timeout: float, end_of_frame: float) -> bytes:
    """Wait for the first byte of a frame, then read up to a silence (the end of the frame), MAX_RTU_FRAME bytes at
    most: a line that never goes silent (another master, a wrong baud rate on a busy bus) can't hold the caller.

    :param port: the serial port
    :param first_byte_timeout: max wait for the first byte (s)
    :param end_of_frame: the silence that ends a frame (s)
    :returns: the raw frame, empty if nothing is received before first_byte_timeout
    :raises serialutil.SerialException: on serial I/O error (or another one of SERIAL_IO_ERRORS)
    """
    port.timeout = first_byte_timeout
    frame = bytearray(port.read(1))
    if not frame:
        return b''
    port.timeout = end_of_frame
    # pyserial ignores inter_byte_timeout on POSIX, and read(n) waits for n bytes or the full timeout: read what is
    # already buffered (or 1 byte) in a loop
    while len(frame) < MAX_RTU_FRAME:
        chunk = port.read(min(max(port.in_waiting, 1), MAX_RTU_FRAME - len(frame)))
        if not chunk:
            break
        frame += chunk
    return bytes(frame)


def t35(baudrate: int, bytesize: int, parity: str, stopbits: float) -> float:
    """Return the modbus RTU inter-frame silent interval (3.5 chars) in seconds."""
    if baudrate <= 0:
        raise ValueError(f'invalid baud rate: {baudrate}')
    if baudrate > 19200:
        # fixed value recommended by the modbus serial line spec
        return 0.00175
    bits_per_char = 1 + bytesize + (0 if parity == PARITY_NONE else 1) + stopbits
    return 3.5 * bits_per_char / baudrate


def is_write_file_record(pdu: bytes) -> bool:
    """Check the format of a Write File Record (0x15) request PDU: a byte count of 0x09 to 0xFB that matches the
    data, then sub-requests of reference type 6, each with its record length and exactly its record data.

    A broadcast of this function is answered by the gateway with its echo, before the bus: a malformed one would be
    answered with an exception, but written on the bus anyway.
    """
    if len(pdu) < 2 or not 0x09 <= pdu[1] <= 0xFB or len(pdu) != 2 + pdu[1]:
        return False
    offset = 2
    while offset < len(pdu):
        # reference type (6), file number, record number, record length (in registers), then the record data
        if len(pdu) - offset < 7 or pdu[offset] != 0x06:
            return False
        record_length = int.from_bytes(pdu[offset + 5:offset + 7], 'big')
        offset += 7 + 2 * record_length
        if record_length == 0 or offset > len(pdu):
            return False
    return True


def is_read_file_record(pdu: bytes) -> bool:
    """Check the format of a Read File Record (0x14) request PDU: a byte count of 0x07 to 0xF5 that matches the
    data, made of sub-requests of 7 bytes, each of reference type 6."""
    if len(pdu) < 2 or not 0x07 <= pdu[1] <= 0xF5 or len(pdu) != 2 + pdu[1] or pdu[1] % 7:
        return False
    return all(pdu[offset] == 0x06 for offset in range(2, len(pdu), 7))


# the standard functions whose request PDU has a fixed size (function code included): the read and write functions,
# and the functions of the serial line without data (read exception status, comm event counter and log, report
# server id)
FIXED_SIZE_REQUESTS = {
    READ_COILS: 5, READ_DISCRETE_INPUTS: 5, READ_HOLDING_REGISTERS: 5, READ_INPUT_REGISTERS: 5,
    WRITE_SINGLE_COIL: 5, WRITE_SINGLE_REGISTER: 5, MASK_WRITE_REGISTER: 7,
    READ_EXCEPTION_STATUS: 1, GET_COMM_EVENT_COUNTER: 1, GET_COMM_EVENT_LOG: 1, REPORT_SERVER_ID: 1,
    READ_FIFO_QUEUE: 3,
}
# the standard functions whose request PDU ends with a byte count and its data -> the index of the byte count
BYTE_COUNT_REQUESTS = {WRITE_MULTIPLE_COILS: 5, WRITE_MULTIPLE_REGISTERS: 5, WRITE_READ_MULTIPLE_REGISTERS: 9}
# size of a read device identification request (0x2B/0x0E): MEI type, read device id code, object id
READ_DEVICE_ID_REQUEST_SIZE = 4


def _byte_count_of_quantity(func_code: int, quantity: int) -> int:
    """The byte count of the data of a write of quantity coils (0x0F) or registers (0x10, 0x17)."""
    return (quantity + 7) // 8 if func_code == WRITE_MULTIPLE_COILS else 2 * quantity


def request_size_ok(pdu: bytes) -> bool:
    """Check the size of a request PDU of a standard function: exactly its fields, no byte missing, no byte after them.

    Used by both gateways, for the requests they relay:

    - mbtcp-tcp2rtu: the PDU is written on the serial line as is, in one RTU frame with a valid CRC at its end. A slave
      that finds the end of a frame by its size (from the function code and the byte count), instead of the silence of
      3.5 chars, would take the bytes after the request for the next frame: a request to any slave, for any function,
      hidden behind an allowed one (like a write behind a read with --read-only, a diagnostics 0x08 behind a 0x03).
      Such a request never reaches the serial line;
    - mbtcp-rtu2tcp: the Modbus/TCP server can be a gateway to another serial line, without this check. Two frames of
      the bus received as one have a valid CRC too: the second one would be relayed behind the first one.

    For 0x0F, 0x10 and 0x17, the byte count must also match the quantity written (just before it): a slave that
    finds the end of the frame by the quantity, instead of the byte count, would also take bytes of the data for the
    next frame. Only the fields of the frame are checked against each other: their values (a quantity out of range...)
    are left to the slave, which answers its own exception.

    The functions whose size is unknown to the gateway (diagnostics 0x08, the other MEI types of 0x2B, the functions of
    a vendor...) are accepted as is: they are only relayed if --functions allows them.

    :param pdu: request PDU (function code first)
    :returns: True if the request can be relayed
    """
    func_code = pdu[0]
    if func_code in FIXED_SIZE_REQUESTS:
        return len(pdu) == FIXED_SIZE_REQUESTS[func_code]
    if func_code in BYTE_COUNT_REQUESTS:
        index = BYTE_COUNT_REQUESTS[func_code]
        if not (len(pdu) > index and len(pdu) == index + 1 + pdu[index]):
            return False
        # the quantity written: the 2 bytes before the byte count
        return pdu[index] == _byte_count_of_quantity(func_code, int.from_bytes(pdu[index - 2:index], 'big'))
    if func_code == READ_FILE_RECORD:
        return is_read_file_record(pdu)
    if func_code == WRITE_FILE_RECORD:
        return is_write_file_record(pdu)
    if func_code == ENCAPSULATED_INTERFACE_TRANSPORT and pdu[1:2] == bytes([MEI_TYPE_READ_DEVICE_ID]):
        return len(pdu) == READ_DEVICE_ID_REQUEST_SIZE
    return True


def _is_device_id_response(req_pdu: bytes, resp_pdu: bytes) -> bool:
    """Check a read device identification (0x2B/0x0E) response: the MEI type and the read device id code of the
    request echoed, then conformity level, more follows, next object id, number of objects, and exactly these objects
    ([object id, length, value]...), nothing after the last one."""
    if len(resp_pdu) < 7 or resp_pdu[1:3] != req_pdu[1:3]:
        return False
    offset = 7
    for _ in range(resp_pdu[6]):
        if offset + 2 > len(resp_pdu):
            return False
        offset += 2 + resp_pdu[offset + 1]
    return offset == len(resp_pdu)


def response_matches(req_pdu: bytes, resp_pdu: bytes) -> bool:
    """Check the content of a response PDU against its request PDU (same function code, already checked).

    Used by both gateways, for the responses they relay:

    - mbtcp-tcp2rtu: RTU frames have no transaction id, a late response of a slave (after the timeout of the previous
      request) can only be told apart from the expected one by its content;
    - mbtcp-rtu2tcp: the response of the Modbus/TCP server is written on the serial line as is, in one RTU frame with a
      valid CRC at its end. Bytes after the fields of the response would be read as the next frame by a slave that
      ends a frame by its size (from the function code and the byte count, not by the silence of 3.5 chars): a hidden
      request to any slave of the bus, from the server or from anyone on the path of the TCP connection.

    For the standard functions, the response has a size set by the request (functions 0x01 to 0x04, 0x17) or echoes a
    part of it (0x05, 0x06, 0x0F, 0x10, 0x16), and a read device identification (0x2B/0x0E) has exactly its objects.
    An exception response is the function code and the exception code, nothing else. The other functions are accepted
    as is (their content is unknown to the gateways), and so is a request too short to be decoded (never written on
    the serial line by mbtcp-tcp2rtu).

    :param req_pdu: request PDU (function code first)
    :param resp_pdu: response PDU (function code first)
    :returns: True if the response may be the one of the request
    """
    func_code = req_pdu[0]
    if resp_pdu[0] & 0x80:
        # exception response: function code + exception code, nothing else
        return len(resp_pdu) == 2
    if func_code in (READ_COILS, READ_DISCRETE_INPUTS, READ_HOLDING_REGISTERS, READ_INPUT_REGISTERS,
                     WRITE_READ_MULTIPLE_REGISTERS):
        if len(req_pdu) < 5:
            return True
        quantity = int.from_bytes(req_pdu[3:5], 'big')
        if func_code in (READ_COILS, READ_DISCRETE_INPUTS):
            byte_count = (quantity + 7) // 8
        else:
            byte_count = 2 * quantity
        return len(resp_pdu) == 2 + byte_count and resp_pdu[1] == byte_count
    if func_code in (WRITE_SINGLE_COIL, WRITE_SINGLE_REGISTER):
        # echo of the request
        return len(req_pdu) < 5 or resp_pdu == req_pdu[:5]
    if func_code in (WRITE_MULTIPLE_COILS, WRITE_MULTIPLE_REGISTERS):
        # address and quantity of the request
        return len(req_pdu) < 5 or resp_pdu == req_pdu[:5]
    if func_code == MASK_WRITE_REGISTER:
        return len(req_pdu) < 7 or resp_pdu == req_pdu[:7]
    if func_code == ENCAPSULATED_INTERFACE_TRANSPORT and req_pdu[1:2] == bytes([MEI_TYPE_READ_DEVICE_ID]):
        return _is_device_id_response(req_pdu, resp_pdu)
    return True


class ModbusRTUFrame:
    """A Modbus/RTU frame: slave address, PDU (function code first), CRC16 (little endian)."""

    def __init__(self, raw: bytes = b'') -> None:
        self.raw = raw

    def __repr__(self) -> str:
        return hexdump(self.raw)

    @property
    def pdu(self) -> bytes:
        """The PDU of the frame (without slave address and CRC)."""
        return self.raw[1:-2]

    @property
    def slave_address(self) -> int:
        """The slave address of the frame."""
        return self.raw[0]

    @property
    def function_code(self) -> int:
        """The function code of the frame."""
        return self.raw[1]

    @property
    def is_set(self) -> bool:
        """True if the frame is not empty."""
        return bool(self.raw)

    @property
    def is_valid(self) -> bool:
        """True if the frame has the min size of a frame (MIN_RTU_FRAME) and a good CRC."""
        return len(self.raw) >= MIN_RTU_FRAME and crc16(self.raw) == 0

    def build(self, raw_pdu: bytes, slave_address: int) -> None:
        """Build the frame of a PDU for a slave address: [address] + PDU + [CRC16]."""
        raw = struct.pack('B', slave_address) + raw_pdu
        self.raw = raw + struct.pack('<H', crc16(raw))


class SerialLink:
    """The serial line of a gateway: its timings, and a port reopened when it is lost (USB adapter unplugged...).

    :param port: the serial port (open)
    :param end_of_frame: the silence that ends a frame (s), None for the 3.5 chars of the baud rate (at least
        MIN_EOF_DELAY)
    :param log: the logger of the gateway
    """

    def __init__(self, port: Serial, end_of_frame: float | None, log: logging.Logger) -> None:
        self.serial_port = port
        # silent interval between two frames on the bus
        self.interframe_delay = t35(port.baudrate, port.bytesize, port.parity, port.stopbits)
        # end of frame delay: auto-computed from baudrate if not set
        if end_of_frame is None:
            end_of_frame = max(self.interframe_delay, MIN_EOF_DELAY)
        self.end_of_frame = end_of_frame
        self._log = log
        self._last_reopen_try = 0.0
        # a port lost for days, or lost and found again in a loop (a bad contact): each message once per 10 s at most
        self._io_error_log = LogThrottle(log, level=logging.ERROR)
        self._reopen_failed_log = LogThrottle(log)
        self._reopened_log = LogThrottle(log, level=logging.INFO)

    def _on_io_error(self, exc: BaseException) -> None:
        """Log an I/O error of the serial port (typically the USB adapter was unplugged) and close the port."""
        self._io_error_log.event('Serial I/O error: %(count)d error(s) (port %(port)s, last %(exc)r)',
                                 port=self.serial_port.port, exc=exc)
        self._close_port()

    def _close_port(self) -> None:
        """Close the serial port after an I/O error (never raises)."""
        try:
            self.serial_port.close()
        except SERIAL_IO_ERRORS as e:
            self._log.debug('Error while closing serial port: %r', e)
        # first reopen attempt after RECONNECT_DELAY
        self._last_reopen_try = time.monotonic()

    def _ensure_port_open(self) -> bool:
        """Reopen the serial port if it was lost (rate limited).

        :return: True if the port is usable
        """
        port = self.serial_port
        if port.is_open:
            return True
        now = time.monotonic()
        if now - self._last_reopen_try < RECONNECT_DELAY:
            return False
        self._last_reopen_try = now
        try:
            port.open()
        except SERIAL_IO_ERRORS as e:
            self._reopen_failed_log.event('Unable to reopen serial port %(port)s: %(count)d attempt(s) (last %(exc)r)',
                                          port=port.port, exc=e)
            return False
        # the failed attempts not logged yet: before the success, not up to 10 s after it
        self._reopen_failed_log.flush()
        self._reopened_log.event('Serial port %(port)s reopened: %(count)d time(s)', port=port.port)
        self._port_reopened()
        return True

    def _port_reopened(self) -> None:
        """Called after the port is reopened (a hook for the gateways)."""
