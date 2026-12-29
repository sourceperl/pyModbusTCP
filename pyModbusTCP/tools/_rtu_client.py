"""The Modbus/RTU master of mbtcp-client --serial: a ModbusClient that sends its requests on a serial line.

Private to the tools: pyModbusTCP is a Modbus/TCP library. Only the transport changes (the frames on the serial line
instead of the TCP connection): the requests, their checks and the decoding of the responses are the ones of
ModbusClient, so every command of mbtcp-client works the same way on a serial line.

Needs pyserial, like the other serial tools (pip install "pyModbusTCP[serial]").
"""

import argparse
import logging
import time

from serial import Serial

from ..client import ModbusClient
from ..client._common import frames_logger, logger
from ..client._errors import ModbusExcept, RequestError
from ..constants import (
    MB_CONNECT_ERR,
    MB_CRC_ERR,
    MB_FRAME_ERR,
    MB_RECV_ERR,
    MB_SEND_ERR,
    MB_SOCK_CLOSE_ERR,
    MB_TIMEOUT_ERR,
)
from ._common import BROADCAST_ADDRESS, setup_rs485
from ._rtu import (
    MIN_EOF_DELAY,
    PARITIES,
    SERIAL_IO_ERRORS,
    ModbusRTUFrame,
    hexdump,
    open_serial,
    read_rtu_frame,
    response_matches,
    t35,
)

# a failed reopen: an I/O error, or the RS-485 mode refused by the driver (ValueError)
REOPEN_ERRORS: tuple[type[BaseException], ...] = (ValueError, *SERIAL_IO_ERRORS)


class RTUClient(ModbusClient):
    """A Modbus/RTU master on an open serial port: the unit id is the slave address (1 to 247).

    A port lost during a request (USB adapter unplugged...) is closed, the request fails, and the next one tries to
    reopen the port. A port closed by close() stays closed.

    :param port: the serial port (open), closed by close()
    :param slave_address: the address of the slave
    :param timeout: the response time of the slave (s), from the end of the request
    :param end_of_frame: the silence that ends a frame (s), None for the 3.5 chars of the baud rate (at least
        MIN_EOF_DELAY)
    :param echo: the adapter returns each frame sent (local echo of some RS-485 adapters): skipped before the
        response. False (default): no echo, nothing is skipped
    """

    def __init__(self, port: Serial, slave_address: int, timeout: float, end_of_frame: float | None = None,
                 echo: bool = False) -> None:
        super().__init__(unit_id=slave_address, timeout=timeout)
        #: the local echo of the adapter is skipped (set by the echo argument, never detected: the response of 0x05
        #: and 0x06 is a copy of the request, an echo can't be told from it)
        self.echo = echo
        self._serial = port
        # closed after an I/O error: reopened by the next request
        self._port_lost = False
        char_time = t35(port.baudrate, port.bytesize, port.parity, port.stopbits) / 3.5
        # silence of the bus between two frames, and the one that ends a frame received
        self._interframe_delay = 3.5 * char_time
        self._end_of_frame = end_of_frame if end_of_frame is not None else max(3.5 * char_time, MIN_EOF_DELAY)
        self._bus_free_at = 0.0
        self._request = ModbusRTUFrame()
        self._request_pdu = b''

    @property
    def device(self) -> str:
        """The name of the serial device."""
        return str(self._serial.port)

    @property
    def is_open(self) -> bool:
        """True if the serial port is open."""
        return bool(self._serial.is_open)

    def open(self) -> bool:
        """The serial port is opened by the caller: True if it is open."""
        self._req_init()
        return self.is_open

    def close(self) -> None:
        """Close the serial port."""
        self._port_lost = False
        port = getattr(self, '_serial', None)
        if port is not None:
            try:
                port.close()
            except SERIAL_IO_ERRORS as e:
                self._debug_msg(f'error while closing the serial port: {e!r}')

    def _io_error(self, code: int, msg: str) -> RequestError:
        """The error of a request after an I/O error: the port is closed, it can't be used anymore."""
        self.close()
        self._port_lost = True
        return RequestError(code, msg)

    def _reopen(self) -> None:
        """Reopen the port lost by a previous request, with the same settings."""
        try:
            self._serial.open()
        except REOPEN_ERRORS as e:
            raise RequestError(MB_CONNECT_ERR, f'unable to reopen the serial port: {e}') from None
        self._port_lost = False
        self._debug_msg('serial port reopened')

    def _write_frame(self, pdu: bytes, address: int) -> None:
        """Send the frame of a PDU after the silence of the bus, the response time starts at its end."""
        if self._port_lost:
            self._reopen()
        if not self.is_open:
            raise RequestError(MB_SOCK_CLOSE_ERR, 'serial port closed')
        self._request.build(pdu, address)
        self._request_pdu = pdu
        wait = self._bus_free_at - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            # a frame received out of a request (late response, noise) is not the response of this one
            self._serial.reset_input_buffer()
            self._serial.write(self._request.raw)
            self._serial.flush()
        except SERIAL_IO_ERRORS as e:
            raise self._io_error(MB_SEND_ERR, f'serial write error: {e}') from None
        self._deadline = time.monotonic() + self.timeout
        self._bus_free_at = time.monotonic() + self._interframe_delay
        self._on_tx_rx(frame=self._request.raw, is_tx=True)

    def _send_pdu(self, pdu: bytes) -> None:
        # a serial line is never "reused" like a TCP connection: a failed request is never sent again
        self._conn_reused = False
        self._write_frame(pdu, self.unit_id)

    def _send_broadcast(self, pdu: bytes) -> None:
        # never faster than broadcast_interval: the slaves execute a broadcast before the next frame
        wait = self._last_broadcast + self._broadcast_interval - time.perf_counter()
        if wait > 0:
            time.sleep(wait)
        self._write_frame(pdu, BROADCAST_ADDRESS)
        self._last_broadcast = time.perf_counter()

    def _read_frame(self) -> bytes:
        """Read a frame (see read_rtu_frame()) that starts before the deadline of the request, b'' if nothing came."""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            return b''
        try:
            frame = read_rtu_frame(self._serial, remaining, self._end_of_frame)
        except SERIAL_IO_ERRORS as e:
            raise self._io_error(MB_RECV_ERR, f'serial read error: {e}') from None
        self._bus_free_at = time.monotonic() + self._interframe_delay
        return frame

    def _recv_pdu(self, func_code: int, min_len: int = 2) -> bytes:
        """The PDU of the response of the slave: a frame of another slave, or that is not the response of the request
        (a late response to a previous one, another master), is ignored until the deadline of the request."""
        while True:
            raw = self._read_frame()
            # an adapter with a local echo (echo=True, --echo) returns the request first. Without echo, a copy of the
            # request is the response of 0x05 and 0x06: it was skipped too, these requests ended in a timeout
            if self.echo and raw.startswith(self._request.raw):
                raw = raw[len(self._request.raw):] or self._read_frame()
            if not raw:
                raise RequestError(MB_TIMEOUT_ERR, 'no response from the slave')
            self._on_tx_rx(frame=raw, is_tx=False)
            frame = ModbusRTUFrame(raw)
            if not frame.is_valid:
                raise RequestError(MB_CRC_ERR, f'bad CRC or size of the frame received: {hexdump(raw)}')
            pdu = frame.pdu
            if (frame.slave_address == self.unit_id and pdu[0] & 0x7f == func_code
                    and response_matches(self._request_pdu, pdu)):
                break
            self._debug_msg('frame ignored: not the response of the request')
        if pdu[0] & 0x80:
            raise ModbusExcept(pdu[1])
        if len(pdu) < min_len:
            raise RequestError(MB_FRAME_ERR, 'PDU length is too short for current request')
        return pdu

    def _debug_msg(self, msg: str, *, request_error: bool = False) -> None:
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(f'({self.device}:{self.unit_id}) {msg}', extra={'request_error': request_error})

    def _on_tx_rx(self, frame: bytes, is_tx: bool) -> None:
        if frames_logger.isEnabledFor(logging.DEBUG):
            frames_logger.debug(f'({self.device}:{self.unit_id}) {"Tx" if is_tx else "Rx"} {hexdump(frame)}')
        self.on_tx_rx(frame=frame, is_tx=is_tx)


def open_rtu_client(args: argparse.Namespace) -> RTUClient:
    """Open the serial port of the options of mbtcp-client (--serial, -b, --parity, --stopbits, -e, RS-485) and
    return its client.

    :raises ValueError: a RS-485 mode refused by the serial driver
    :raises OSError: a serial port that can't be opened (pyserial's SerialException)
    """
    port = open_serial(args.serial, baudrate=args.baudrate, bytesize=8, parity=PARITIES[args.parity],
                       stopbits=args.stopbits)
    try:
        setup_rs485(port, args)
        return RTUClient(port, args.unit_id, args.timeout, args.eof, echo=args.echo)
    except BaseException:
        port.close()
        raise
