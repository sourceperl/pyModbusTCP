"""
mbtcp-tcp2rtu: Modbus/TCP -> Modbus/RTU gateway
===============================================

Run it as "mbtcp-tcp2rtu" (pyModbusTCP-cli package) or "python -m pyModbusTCP.tools tcp2rtu".
It needs pyserial: pip install "pyModbusTCP[serial]" (installed with pyModbusTCP-cli).

WHAT IT DOES
------------
Lets Modbus/TCP clients (SCADA, PLC, Python scripts, ...) talk to Modbus/RTU
devices wired on a serial line (RS-485 / RS-232, directly or via a USB adapter).

The script is a Modbus/TCP *server* on the network side and a Modbus/RTU
*master* on the serial side. It translates each request from one protocol to
the other and returns the response to the client::

       network                  this modbus gateway              serial line
    --------------       --------------------------------       -------------
      TCP client    -->  [ModbusServer]  [TcpToRtuWorker]  -->    RTU slave
                             tcp/502      to /dev/ttyUSB0

HOW A REQUEST IS PROCESSED
--------------------------
1. A TCP client sends a request. Its "unit id" (MBAP header) is used as the
   address of the target RTU slave.
2. The gateway keeps the PDU (function code + data) unchanged, adds the slave
   address in front and a CRC16 at the end: this makes the RTU frame.
3. The frame is put in a queue. A single worker sends the frames one by one on
   the serial line (an RTU bus allows only one conversation at a time) and
   waits for the slave answer.
4. The response is checked (CRC, same slave address, same function code, and a
   content consistent with the request: the size of the data read, the echo
   of a write), the address and CRC are removed, and the PDU is sent back to
   the TCP client. An RTU frame has no transaction id: a frame that is not
   the response of the request (like a late response of a slave to a previous
   request) is ignored, and the gateway keeps listening until the timeout.
   These frames are logged (once per 10 s at most): a slave that answers
   late needs a longer timeout (-t).

BROADCAST (unit id 0, with --allow-broadcast)
---------------------------------------------
A broadcast is a write to every slave of the bus, and no slave answers it. The
gateway queues the frame for the bus and answers the TCP client at once with
the normal response of the function (like a slave would: the echo of the
request for 0x05, 0x06, 0x15 and 0x16, the address and quantity for 0x0F and
0x10). The client never waits for a timeout. After the write, the bus stays
silent for --broadcast-delay (default 0.1 s): the slaves execute the request
before the next frame. Only these write functions can be broadcast (exception
0x01 for the others: a read has no meaning without a response), and only if
they are relayed (0x15 is not in the default list of --functions).
A broadcast is checked like a slave would check it (its size, the value of
0x05, the quantity and the byte count of 0x0F and 0x10, the end of its range
of addresses, the format of 0x15): an invalid one gets the exception that a
slave would answer (0x03, or 0x02 for a range beyond 65535) and is never
written on the bus, never answered as a success.
A few broadcasts can wait for the bus (--broadcast-buffer, default 4), each
one in turn with the other requests of its client host. A broadcast that
waited more than --broadcast-max-age (default 10 s) is dropped, never written:
a slow or lost bus never applies old writes long after they were sent. With
the buffer full, the next broadcast gets exception 0x06 "Slave Device Busy" at
once (a flood of broadcasts never builds a long backlog).

ERRORS SEEN BY THE TCP CLIENT
-----------------------------
- Request refused by the gateway filters (see ACCESS CONTROL): Modbus exception
  0x01 "Illegal Function" (a function out of --functions or --read-only, an
  invalid function code: 0 or 0x80 to 0xFF, or a broadcast of a function
  that is not a write), 0x03 "Illegal Data Value" (a request of a standard
  function that is not exactly the size of its fields) or 0x0A "Gateway
  Path Unavailable" (unit id 0 without --allow-broadcast, or reserved unit id
  248 to 255).
- No valid response from the slave before the timeout (-t): Modbus exception
  0x0B "Gateway Target Device Failed To Respond".
- More than 16 requests waiting, more than 2 requests of the same client host
  waiting or in progress, or serial worker unavailable: Modbus exception 0x0A
  "Gateway Path Unavailable".
- A write that waited more than --write-max-age for the serial line: Modbus
  exception 0x0A too, the slave never received it (see OLD WRITES).
- A broadcast while --broadcast-buffer broadcasts already wait for the bus:
  Modbus exception 0x06 "Slave Device Busy".

OLD WRITES
----------
A request can wait for its turn on the serial line (up to 16 of them, each one
can hold the line for the whole timeout -t). A write executed long after its
client gave up is dangerous: the client saw a failure. Just before a request
is written on the serial line:
- if its client has closed the TCP connection, it is dropped, never written;
- if it is a write (any function that is not a read of --read-only) and it
  waited more than --write-max-age (default 10 s), it is refused with
  exception 0x0A, never written. This covers a client that gives up but keeps
  its connection open: set it close to the timeout of the clients.
With a long timeout (-t), a write behind a request to a silent slave can wait
more than the default: set a longer --write-max-age if it must be kept.
A request already on the serial line can't be cancelled: after a timeout of
the client, read the value back to know if the write was executed.

SERIAL PORT FAILURE
-------------------
If the serial port fails while running (e.g. USB adapter unplugged), the
gateway does NOT stop: the TCP server stays up, requests get exception 0x0B
while the port is down, and the port is reopened automatically (one attempt
per second, on incoming requests) as soon as the device is back. A broadcast
is the exception: it still gets its normal response (see BROADCAST), then it
is lost, and logged.
The port must however be openable at startup, otherwise the gateway exits.
Exit codes: 0 normal stop (Ctrl-C or SIGTERM), 1 serial port cannot be opened at
startup, 2 Modbus server error or invalid parameter.

STOP
----
On SIGTERM, the request in progress on the serial line has 5 s at most to end,
even with a longer timeout (-t). The waiting requests are never written on the
serial line: their clients get exception 0x0A, a waiting broadcast is dropped
and logged. Ctrl-C doesn't wait for the request in progress.

ACCESS CONTROL
--------------
Modbus has no authentication: any client that can reach the gateway can drive
every slave of the serial line. The gateway handles each request itself (it is
the fallback handler of ModbusServer), so it applies its own filters:
- By default the server only listens on localhost; use -H to listen on the
  address of the network interface that needs it (or 0.0.0.0 for all of them,
  -6 for IPv6: like -6 -H ::1, or -6 -H :: for every IPv6 interface, with
  --dual-stack to also accept the IPv4 clients on it).
- -A/--allow (repeatable) restricts the clients to some IP addresses or
  networks (like -A 192.168.1.10 -A 10.0.0.0/24), others are disconnected.
- Only the standard functions that read and write data are relayed by
  default: 0x01 to 0x06, 0x0F, 0x10, 0x16, 0x17 and read device
  identification 0x2B/0x0E. The others get exception 0x01: diagnostics 0x08
  (it can restart a slave or make it silent until a power cycle), file
  records 0x14/0x15, the other MEI types of 0x2B, the functions of a vendor
  (programming, firmware...). --functions sets this list, like
  --functions 1,2,3,4,6,16 (decimal or hexadecimal, 0x2B with its MEI type
  like 0x2B/0x0E), or --functions all to relay every function (warning at
  startup).
- --read-only only relays the read functions (0x01 to 0x04 and read device
  identification 0x2B/0x0E) and refuses the broadcasts: a shortcut for
  --functions, the two options are exclusive.
- A request with an invalid function code (0, or 0x80 to 0xFF: the exception
  flag of a response) is never written on the bus: exception 0x01.
- A request of a standard function (0x01 to 0x07, 0x0B, 0x0C, 0x0F to 0x11,
  0x14 to 0x18, 0x2B/0x0E) is written on the bus only if it has exactly the
  size of its fields (with --functions all too): exception 0x03 otherwise.
  The bytes after a request would be in the same RTU frame, and a slave that
  ends a frame by its size (instead of the silence of 3.5 chars) would take
  them for the next frame: a hidden request, to any slave, for any function
  (like a write behind a read with --read-only). The other functions
  (diagnostics 0x08, vendor functions...) have no size known to the gateway:
  only relay them to slaves that you trust with them.
- Broadcast requests (unit id 0) are a write to every slave of the bus: they
  are refused unless --allow-broadcast is set (and refused with --read-only).
  Unit ids 248 to 255 are reserved on a serial line and always refused.

FAIR SHARE OF THE SERIAL LINE
-----------------------------
The serial line serves one request at a time, and a request to a slave that
doesn't answer holds it for the whole timeout (-t). So no client host can
monopolize it alone:
- the waiting requests are served in turn by client host (an IPv4 address, or
  a /64 network for IPv6, see --ipv6-host-prefix, round robin): a request waits
  for at most one request of each other host, however many requests they send;
- a client host has at most 2 requests waiting for the serial line or in
  progress on it, its next ones get exception 0x0A at once;
- --max-connections-per-host limits its number of TCP connections (default
  16), --max-connections the total (default 128): when it's reached, a new
  client takes the place of the most idle session (--no-evict-idle: refused);
  a session without any request for --idle-timeout (default 300 s) is closed.
With N hosts that send requests at the same time, each one gets 1/N of the
serial line: a client timeout must be long enough for N requests. The queue
holds 16 requests: nine hosts that keep it full can shut the others out
(exception 0x0A), --allow and a firewall are the protection.
Refused requests are logged once, then once per 10 s at most (with their
count), so a request flood can't flood the log.

LIMITATIONS
-----------
- The response to a broadcast only means "queued for the bus": no slave
  confirms it, and a broadcast dropped by the gateway (too old) is not
  reported (a pyModbusTCP client can also send it with broadcast=True, that
  doesn't wait for this response).
- Throughput is limited by the serial line: requests are served one at a time.
- The content of a response is only checked for the standard functions (0x01
  to 0x06, 0x0F, 0x10, 0x16, 0x17, 0x2B/0x0E). A response later than the
  timeout, with exactly the shape of the response of the next request to the
  same slave (same function and same quantity), can't be told apart from
  it: set -t above the response time of the slowest slave.

USAGE
-----
The default TCP port is 502, the standard Modbus/TCP port. On Linux, a port
below 1024 needs a privilege: never run this command as root (or with sudo) to
listen on it. Use a free port (-p 5020), or give the CAP_NET_BIND_SERVICE
capability to the interpreter of a dedicated virtual environment (see "Listen
on the standard Modbus port 502 without root" in the pyModbusTCP examples
README).
The user also needs access to the serial port (on Debian: group "dialout").

Open /dev/ttyUSB0 at 115200 baud and relay Modbus/TCP requests (on localhost,
port 502) to RTU slave(s):
$ mbtcp-tcp2rtu --baudrate 115200 /dev/ttyUSB0

Same, reachable from one network only, read-only, 8E1 serial format:
$ mbtcp-tcp2rtu -H 0.0.0.0 -A 192.168.1.0/24 --read-only \\
    -b 19200 --parity E /dev/ttyUSB0

Relay the reads and the writes of registers only (no coil write):
$ mbtcp-tcp2rtu --functions 1,2,3,4,6,16 /dev/ttyUSB0

RS-485 MODE
-----------
An USB-RS485 adapter switches its transceiver by itself: nothing to set. The
UART of an embedded board often drives the transceiver with its RTS line:
--rs485 enables the RS-485 mode of the serial driver (Linux), the kernel
switches RTS around each frame with an exact timing. --rs485-rts-tx and
--rs485-rts-rx set the RTS levels, --rs485-delay-before-tx and
--rs485-delay-before-rx the delays around a frame. The levels are logical:
"high" is RTS asserted, a low voltage on the nRTS pin of most UARTs. A level
not given keeps the one of the driver if its RS-485 mode is already set (like
by the device tree), else it is high to send and low to receive.
The mode is applied again when a lost port is reopened. A driver without
RS-485 support refuses it at startup (exit code 2). On Windows, only the
default levels and delays are accepted; macOS has no RS-485 mode.
For a board whose transceiver sends while RTS is not asserted (nRTS pin wired
directly to the DE input):
$ mbtcp-tcp2rtu --rs485 --rs485-rts-tx low --rs485-rts-rx high /dev/ttyRS485

Add --frames (-x) to log every RTU frame exchanged on the serial line, as a
hex dump (Tx = gateway to slave, Rx = slave to gateway), e.g.:
    DEBUG [mbtcp-tcp2rtu.frames     ] RTU Tx [8 bytes] 01 03 00 00 00 01 84 0A
    DEBUG [mbtcp-tcp2rtu.frames     ] RTU Rx [7 bytes] 01 03 02 12 34 B5 33
and every Modbus/TCP frame of the clients (Rx = client to gateway), e.g.:
    DEBUG [pyModbusTCP.server.frames] (192.168.1.20:52318) Rx [8F 8A 00 00 00 06 01] 03 00 00 00 01
Add --debug (-d) for the other debug messages (-xd: both).

See --help for all options.
"""

import argparse
import logging
import queue
import sys
import time
from collections import deque
from collections.abc import Callable
from threading import Condition, Event, Lock

from ._common import (
    DEFAULT_FUNCTIONS,
    DUAL_STACK_HELP,
    PORT_502_HELP,
    READ_ONLY_FUNCTIONS,
    SERIAL_MISSING_MSG,
    FunctionFilter,
    add_ipv6_host_prefix_arg,
    add_log_args,
    add_rs485_args,
    add_version_arg,
    check_listen_args,
    check_rs485_args,
    eof_delay,
    function_filter,
    idle_timeout,
    ip_or_network,
    positive_float,
    positive_int,
    setup_logging,
    setup_rs485,
    stop_on_sigterm,
    tcp_port,
)

try:
    from serial import Serial, serialutil
except ModuleNotFoundError as _exc:
    # pyserial is optional: give the way to install it instead of a bare "No module named 'serial'"
    if _exc.name != 'serial':
        raise
    raise ModuleNotFoundError(SERIAL_MISSING_MSG, name='serial') from _exc

from ..constants import (
    EXP_DATA_ADDRESS,
    EXP_DATA_VALUE,
    EXP_GATEWAY_PATH_UNAVAILABLE,
    EXP_ILLEGAL_FUNCTION,
    MASK_WRITE_REGISTER,
    MAX_WRITE_BITS,
    MAX_WRITE_REGS,
    MODBUS_PORT,
    WRITE_FILE_RECORD,
    WRITE_MULTIPLE_COILS,
    WRITE_MULTIPLE_REGISTERS,
    WRITE_SINGLE_COIL,
    WRITE_SINGLE_REGISTER,
)
from ..server import (
    GatewayPathUnavailable,
    GatewayTargetFailed,
    MemoryStore,
    ModbusException,
    ModbusServer,
    Request,
    SlaveDeviceBusy,
)
from ..server._common import (
    HOST_IPV6_PREFIX,
    LogThrottle,
    flush_log_throttles,
    host_key,
)
from ..server._validators import validate_ipv6_host_prefix
from ..server.session import always_connected
from ..utils import _crc16_update
from . import _rtu
from ._rtu import (
    BROADCAST_ADDRESS,
    MAX_RTU_FRAME,
    MAX_SLAVE_ADDRESS,
    MIN_EOF_DELAY,
    PARITIES,
    SERIAL_IO_ERRORS,
    STOP_DELAY,
    STOP_POLL_DELAY,
    hexdump,
    open_serial,
    read_rtu_frame,
    request_size_ok,
    response_matches,
)

logger = logging.getLogger("mbtcp-tcp2rtu")
# the RTU frames, shown by --frames
frames_logger = logging.getLogger('mbtcp-tcp2rtu.frames')

# requests waiting for the serial line, of all the client hosts, before the "gateway overloaded" exception is returned
QUEUE_SIZE = 16
# pending requests (waiting for the serial line or in progress) of a single client host: a host can't fill the queue
MAX_PENDING_PER_HOST = 2
# the functions that can be broadcast (BROADCAST_FUNCTION_CODES: writes, no response from the slaves) -> size of their
# normal response, the start of the request (None: the whole request, an echo)
BROADCAST_FUNCTIONS: dict[int, int | None] = {
    WRITE_SINGLE_COIL: 5, WRITE_SINGLE_REGISTER: 5, WRITE_MULTIPLE_COILS: 5, WRITE_MULTIPLE_REGISTERS: 5,
    WRITE_FILE_RECORD: None, MASK_WRITE_REGISTER: 7,
}
# default silent delay of the bus after a broadcast (s): the slaves execute it before the next frame
DEFAULT_BROADCAST_DELAY = 0.1
MAX_BROADCAST_DELAY = 10.0
# broadcasts that can wait for the bus (at most half of the queue: the other requests keep their place)
DEFAULT_BROADCAST_BUFFER = 4
MAX_BROADCAST_BUFFER = QUEUE_SIZE // 2
# a broadcast that waited longer for the bus is dropped (s): an old write is never applied long after its send
DEFAULT_BROADCAST_MAX_AGE = 10.0
MAX_BROADCAST_MAX_AGE = 60.0
# the same for the other writes (s): refused, never written on the bus. The max is the one of a long serial timeout
DEFAULT_WRITE_MAX_AGE = 10.0
MAX_WRITE_MAX_AGE = 3600.0


def broadcast_error(pdu: bytes) -> int:
    """Check the content of a broadcast request PDU, like a slave would check it: 0 if it's valid, else the code of the
    exception that a slave would answer (no slave answers a broadcast: the gateway answers it in its place).

    A broadcast is answered as a success by the gateway, before it's written on the bus: a request that every slave
    refuses must never be answered as a success, nor written on the bus. Checked here: the size (see request_size_ok()),
    the value of 0x05 (0x0000 or 0xFF00), the quantity of 0x0F and 0x10 (1 to 1968 coils, 1 to 123 registers) and its
    byte count, the end of the range of addresses (65535 at most), the format of 0x15. 0x06 and 0x16 take any value.

    :param pdu: broadcast request PDU (function code first, a function of BROADCAST_FUNCTIONS)
    :returns: 0, EXP_DATA_VALUE (0x03) or EXP_DATA_ADDRESS (0x02)
    """
    if not request_size_ok(pdu):
        return EXP_DATA_VALUE
    func_code = pdu[0]
    if func_code == WRITE_SINGLE_COIL and pdu[3:5] not in (b'\x00\x00', b'\xff\x00'):
        return EXP_DATA_VALUE
    if func_code in (WRITE_MULTIPLE_COILS, WRITE_MULTIPLE_REGISTERS):
        # the byte count matches the quantity (see request_size_ok()): the range of the quantity
        address, quantity = int.from_bytes(pdu[1:3], 'big'), int.from_bytes(pdu[3:5], 'big')
        max_quantity = MAX_WRITE_BITS if func_code == WRITE_MULTIPLE_COILS else MAX_WRITE_REGS
        if not 1 <= quantity <= max_quantity:
            return EXP_DATA_VALUE
        if address + quantity > 0x10000:
            return EXP_DATA_ADDRESS
    return 0


def find_response(raw: bytes, request: 'CheckedRTUFrame') -> bytes:
    """Return the response of request in the bytes received, empty if there is none.

    Usually raw is one frame. It may also be two frames read as one (a late response of a slave followed too closely
    by the response): the cut is searched where a prefix has a valid CRC.
    """
    if CheckedRTUFrame(raw).is_response_to(request):
        return raw
    # incremental CRC of the prefixes: a cut is only tried after a prefix with a valid CRC (a frame end)
    crc = 0xFFFF
    for index, byte in enumerate(raw[:-4], start=1):
        crc = _crc16_update(crc, byte)
        if crc == 0 and index >= 4:
            for part in (raw[:index], raw[index:]):
                if CheckedRTUFrame(part).is_response_to(request):
                    return part
    return b''


class CheckedRTUFrame(_rtu.ModbusRTUFrame):
    """A Modbus/RTU frame, that can be checked against a request."""

    def is_response_to(self, request: 'CheckedRTUFrame') -> bool:
        """Check that frame is a valid response matching the given request.

        Guards against late/stray frames from another slave or another
        function (the bus is shared and a slave may answer after our timeout):
        same slave address, same function code, and a content consistent with
        the request (see response_matches()).
        """
        return (self.is_valid
                # a response has at least one byte after the function code (data, or the code of an exception)
                and len(self.raw) > _rtu.MIN_RTU_FRAME
                and self.slave_address == request.slave_address
                # exception responses set the MSB of the function code
                and (self.function_code & 0x7F) == request.function_code
                and response_matches(request.pdu, self.pdu))


class RtuQuery:
    """Request container to deal with modbus serial worker."""

    def __init__(self, host: str = '', client_connected: Callable[[], bool] = always_connected) -> None:
        # client host of the request (see host_key()): the serial line is shared in turn between the hosts
        self.host = host
        self.completed = Event()
        # set when the client session stopped waiting: the worker skips the request (the line is not used for it)
        self.cancelled = False
        # is the client still there? (see Request.client_connected)
        self.client_connected = client_connected
        # set by the worker for a request never written on the bus: a write that waited too long, or the gateway stops
        self.dropped = False
        self.request = CheckedRTUFrame()
        self.response = CheckedRTUFrame()
        # time the request was queued (a write that waited too long for the bus is never written)
        self.queued_at = time.monotonic()

    @property
    def is_broadcast(self) -> bool:
        return self.request.slave_address == BROADCAST_ADDRESS


class FairQueue:
    """Queue of the requests waiting for the serial line, served in turn by client host (round robin).

    Each host has its own FIFO, and get() takes one request of each host in turn: a request waits for at most one
    request of each other host, however many requests they send. With a single FIFO, a few hosts could fill it and
    get every turn of the serial line. Thread-safe.
    """

    def __init__(self, maxsize: int) -> None:
        self.maxsize = maxsize
        # host -> its waiting requests (dict order: the order of the hosts for the next turns)
        self._queues: dict[str, deque[RtuQuery]] = {}
        self._size = 0
        self._cond = Condition()

    def qsize(self) -> int:
        with self._cond:
            return self._size

    def put(self, query: RtuQuery) -> None:
        """Add a request (never blocks).

        :raises queue.Full: if maxsize requests are already waiting
        """
        with self._cond:
            if self._size >= self.maxsize:
                raise queue.Full
            self._queues.setdefault(query.host, deque()).append(query)
            self._size += 1
            self._cond.notify()

    def get(self, timeout: float | None = None) -> RtuQuery:
        """Return the next request: the oldest one of the next host in turn.

        :param timeout: max time to wait for a request (None: wait forever, 0: don't wait)
        :raises queue.Empty: if there is no request (after timeout)
        """
        with self._cond:
            if not self._cond.wait_for(lambda: self._size > 0, timeout=timeout):
                raise queue.Empty
            # first host of the turn: take its oldest request, and put it at the end of the turn if it has others
            host = next(iter(self._queues))
            host_queue = self._queues.pop(host)
            query = host_queue.popleft()
            if host_queue:
                self._queues[host] = host_queue
            self._size -= 1
            return query

    def get_nowait(self) -> RtuQuery:
        return self.get(timeout=0)


class TcpToRtuWorker(_rtu.SerialLink):
    """A serial worker to manage I/O with RTU devices."""

    def __init__(self, port: Serial, timeout: float = 1.0, end_of_frame: float | None = None,
                 allow_broadcast: bool = False, read_only: bool = False, functions: FunctionFilter | None = None,
                 ipv6_host_prefix: int = HOST_IPV6_PREFIX,
                 broadcast_delay: float = DEFAULT_BROADCAST_DELAY,
                 broadcast_buffer: int = DEFAULT_BROADCAST_BUFFER,
                 broadcast_max_age: float = DEFAULT_BROADCAST_MAX_AGE,
                 write_max_age: float = DEFAULT_WRITE_MAX_AGE) -> None:
        # public
        self.timeout = timeout
        # request filters (see refusal_code())
        self.allow_broadcast = allow_broadcast
        self.read_only = read_only
        # the relayed functions: read_only is a shortcut for READ_ONLY_FUNCTIONS (with the broadcast refused)
        if read_only and functions is not None:
            raise ValueError('read_only and functions are exclusive (read_only is a shortcut for a functions filter)')
        if functions is not None and not isinstance(functions, FunctionFilter):
            raise TypeError('functions must be a FunctionFilter (or None for the default one)')
        self.functions = READ_ONLY_FUNCTIONS if read_only else DEFAULT_FUNCTIONS if functions is None else functions
        # the client hosts that share the serial line in turn: IPv6 clients by network of this prefix length
        self.ipv6_host_prefix = validate_ipv6_host_prefix(ipv6_host_prefix)
        # silent delay of the bus after a broadcast
        if isinstance(broadcast_delay, bool) or not isinstance(broadcast_delay, (int, float)) \
                or not 0 <= broadcast_delay <= MAX_BROADCAST_DELAY:
            raise ValueError(f'broadcast delay must be between 0 and {MAX_BROADCAST_DELAY:g} s')
        self.broadcast_delay = float(broadcast_delay)
        # broadcasts that can wait for the bus, and the max time they wait
        if isinstance(broadcast_buffer, bool) or not isinstance(broadcast_buffer, int) \
                or not 1 <= broadcast_buffer <= MAX_BROADCAST_BUFFER:
            raise ValueError(f'broadcast buffer must be between 1 and {MAX_BROADCAST_BUFFER}')
        self.broadcast_buffer = broadcast_buffer
        if isinstance(broadcast_max_age, bool) or not isinstance(broadcast_max_age, (int, float)) \
                or not 0 < broadcast_max_age <= MAX_BROADCAST_MAX_AGE:
            raise ValueError(f'broadcast max age must be more than 0 and at most {MAX_BROADCAST_MAX_AGE:g} s')
        self.broadcast_max_age = float(broadcast_max_age)
        # max time the other writes wait for the bus
        if isinstance(write_max_age, bool) or not isinstance(write_max_age, (int, float)) \
                or not 0 < write_max_age <= MAX_WRITE_MAX_AGE:
            raise ValueError(f'write max age must be more than 0 and at most {MAX_WRITE_MAX_AGE:g} s')
        self.write_max_age = float(write_max_age)
        # the serial port, the interframe and end of frame delays
        super().__init__(port, end_of_frame, logger)
        # internal request queue: the hosts are served in turn (round robin), QUEUE_SIZE waiting requests at most
        # before the overloaded exception is returned
        self.rtu_queries_q = FairQueue(maxsize=QUEUE_SIZE)
        # pending requests of each client host (see host_key()) and its lock (session threads)
        self._host_pending: dict[str, int] = {}
        self._host_pending_lock = Lock()
        # refused requests are logged at most once per 10 s (a request flood must not flood the log)
        self._refused_log = LogThrottle(logger, level=logging.INFO)
        self._host_busy_log = LogThrottle(logger)
        self._overloaded_log = LogThrottle(logger)
        self._broadcast_busy_log = LogThrottle(logger, level=logging.INFO)
        self._broadcast_dropped_log = LogThrottle(logger)
        self._broadcast_lost_log = LogThrottle(logger)
        self._abandoned_log = LogThrottle(logger, level=logging.INFO)
        self._too_old_log = LogThrottle(logger)
        self._stray_log = LogThrottle(logger)
        self._error_log = LogThrottle(logger, level=logging.ERROR)
        self._stuck_log = LogThrottle(logger, level=logging.ERROR)
        # broadcasts in the queue (waiting for the bus), at most broadcast_buffer
        self._broadcast_lock = Lock()
        self._broadcasts_waiting = 0
        # worker stop flag: a bool, not an Event, like mbtcp-rtu2tcp. stop() is called by the SIGTERM handler: a second
        # signal during Event.set() would wait forever for the lock held by the first one
        self._stop_asked = False
        # True once the loop has ended: nobody takes the requests of the queue anymore
        self._loop_ended = False
        self._last_bus_activity = 0.0
        # time the worker took its last request from the queue (see _run_query(): a worker that takes none is stuck)
        self._last_take = time.monotonic()

    def stop(self) -> None:
        """Ask the worker loop to exit (called by a signal handler: never take a lock here).

        The exchange in progress has STOP_DELAY to end, the requests of the queue are never written on the bus.
        """
        self._stop_asked = True

    def _wait_bus_idle(self) -> bool:
        """Wait for the end of the silent interval of the bus (between frames, or after a broadcast).

        :returns: False if the stop is asked before its end: nothing must be written on the bus
        """
        # perf_counter(): the interframe delay is a few ms, monotonic() has a 15.6 ms step on Windows before
        # Python 3.13
        end = self._last_bus_activity + self.interframe_delay
        while (idle := end - time.perf_counter()) > 0:
            if self._stop_asked:
                return False
            time.sleep(min(idle, STOP_POLL_DELAY))
        return True

    def _transaction(self, request: bytes) -> bytes:
        """Send a request frame on the serial line and return the raw response.

        RTU frames have no transaction id: a frame that is not the response of this request (a late response of a
        slave to a previous request, a corrupted frame) is ignored, and the gateway keeps listening for the right one
        until the timeout (at most STOP_DELAY once the stop is asked). A late response with exactly the shape of the
        response (same function, same quantity) can't be told apart from it: the timeout must be longer than the
        response time of the slave.

        :return: raw frame of the response, empty if no valid response before timeout
        :raises serialutil.SerialException: on serial I/O error
        """
        port = self.serial_port
        # respect the silent interval between frames
        if not self._wait_bus_idle():
            return b''
        # send to serial
        port.reset_input_buffer()
        port.write(request)
        port.flush()
        frames_logger.debug('RTU Tx %s', hexdump(request))
        if request[0] == BROADCAST_ADDRESS:
            # no slave answers a broadcast: no wait for a response, the bus stays silent for broadcast_delay (the
            # interframe delay is added before the next frame)
            self._last_bus_activity = time.perf_counter() + self.broadcast_delay
            logger.debug('RTU broadcast, bus silent for %.3f s', self.broadcast_delay)
            return b''
        request_frame = CheckedRTUFrame(request)
        deadline = time.monotonic() + self.timeout
        stopping = False
        while (remaining := deadline - time.monotonic()) > 0:
            if self._stop_asked and not stopping:
                # the slave can still answer (a write is then not reported as failed), but not for a long timeout
                stopping = True
                deadline = min(deadline, time.monotonic() + STOP_DELAY)
                continue
            # wake up to check the stop flag: a signal handler doesn't end a read
            rx_raw = read_rtu_frame(self.serial_port, min(remaining, STOP_POLL_DELAY), self.end_of_frame)
            self._last_bus_activity = time.perf_counter()
            if not rx_raw:
                continue
            frames_logger.debug('RTU Rx %s', hexdump(rx_raw))
            response = find_response(rx_raw, request_frame)
            if response:
                return response
            self._stray_log.event('Frame on the serial line that is not the response of the request: %(count)d '
                                  'frame(s) ignored (a late reply of a slave? its timeout -t may be too short), '
                                  'last %(frame)s', frame=hexdump(rx_raw))
        logger.debug('RTU Rx timeout, no valid answer')
        return b''

    def loop(self) -> None:
        """Serial worker main loop (returns after stop() is called)."""
        try:
            while not self._stop_asked:
                # get next exchange from queue (periodically wake up to check the stop flag)
                try:
                    rtu_query = self.rtu_queries_q.get(timeout=STOP_POLL_DELAY)
                except queue.Empty:
                    continue
                self._last_take = time.monotonic()
                try:
                    self._process(rtu_query)
                finally:
                    # mark all as done (always, or the TCP client thread would hang)
                    rtu_query.completed.set()
        finally:
            # on exit (Ctrl-C too), release anyone still waiting; the flag first: a request queued from here on is
            # released by its own thread (see _queue())
            self._loop_ended = True
            self._drain_queue()
            # the events counted by the rate limited logs, not logged yet
            flush_log_throttles(self)

    def _process(self, rtu_query: RtuQuery) -> None:
        """Do the exchange of a request on the serial line, if it's still wanted (its response is empty on error)."""
        try:
            # port lost and not yet back: fail fast, the client gets a modbus exception
            if self._still_wanted(rtu_query):
                if self._ensure_port_open():
                    rtu_query.response.raw = self._transaction(rtu_query.request.raw)
                elif rtu_query.is_broadcast:
                    self._log_broadcast_lost()
        except SERIAL_IO_ERRORS as e:
            # typically the USB adapter was unplugged (errno 5, Input/output error).
            # Never stop: close the port, the client gets a modbus exception
            # and the port is reopened automatically on a later request
            self._on_io_error(e)
            if rtu_query.is_broadcast:
                self._log_broadcast_lost()
        except Exception:  # noqa: BLE001
            # safety net: the worker must survive, or every client would hang
            self._error_log.event('Unexpected error in serial worker: %(count)d error(s)', exc_info=True)

    def _log_broadcast_lost(self) -> None:
        """A broadcast lost with the serial port: its client already has a normal response, only the log can tell it."""
        self._broadcast_lost_log.event('Broadcast lost, the serial port is down: %(count)d request(s)')

    def _still_wanted(self, rtu_query: RtuQuery) -> bool:
        """A request taken from the queue: True if it must still be written on the bus.

        A write executed long after its client gave up is dangerous: the client saw a failure. So a request is skipped
        if its client has closed the connection, and a write (any function that is not a known read) is refused if it
        waited more than write_max_age: a client can also give up without closing its connection.
        """
        if rtu_query.is_broadcast:
            # its client already has its response, it may have closed the connection since
            return self._broadcast_on_time(rtu_query)
        # checked after the silent interval of the bus (it can be long after a broadcast), just before the write
        if not self._wait_bus_idle():
            rtu_query.dropped = True
            return False
        if rtu_query.cancelled:
            # nobody waits for its response anymore: don't hold the serial line for it
            return False
        if not rtu_query.client_connected():
            self._abandoned_log.event('Request dropped, its client closed the connection: %(count)d request(s) (last '
                                      'for unit %(unit_id)d, from %(host)s)',
                                      unit_id=rtu_query.request.slave_address, host=rtu_query.host)
            return False
        age = time.monotonic() - rtu_query.queued_at
        if age <= self.write_max_age or READ_ONLY_FUNCTIONS.allows(rtu_query.request.pdu):
            return True
        rtu_query.dropped = True
        self._too_old_log.event('Write refused, too old for the bus: %(count)d request(s) (last for unit %(unit_id)d, '
                                'waited %(age).1f s, max %(max_age)g s)', unit_id=rtu_query.request.slave_address,
                                age=age, max_age=self.write_max_age)
        return False

    def _broadcast_on_time(self, rtu_query: RtuQuery) -> bool:
        """A broadcast taken from the queue: True if it can still be written, False if it waited too long."""
        with self._broadcast_lock:
            self._broadcasts_waiting -= 1
        # the age on the bus, after its silent interval (it can be long after a previous broadcast)
        if not self._wait_bus_idle():
            logger.warning('Stop: 1 broadcast waiting for the end of the silence of the bus, dropped')
            return False
        age = time.monotonic() - rtu_query.queued_at
        if age <= self.broadcast_max_age:
            return True
        self._broadcast_dropped_log.event('Broadcast dropped, too old for the bus: %(count)d request(s) (last '
                                          'waited %(age).1f s, max %(max_age)g s)', age=age,
                                          max_age=self.broadcast_max_age)
        return False

    def _drain_queue(self) -> None:
        """Release the requests still in the queue at the stop: they are never written on the bus."""
        broadcasts = 0
        while True:
            try:
                rtu_query = self.rtu_queries_q.get_nowait()
            except queue.Empty:
                break
            broadcasts += rtu_query.is_broadcast
            rtu_query.dropped = True
            rtu_query.completed.set()
        if broadcasts:
            # their clients already have a normal response
            logger.warning('Stop: %d broadcast(s) still waiting for the bus, dropped', broadcasts)

    def refusal_code(self, unit_id: int, pdu: bytes) -> int:
        """Apply the gateway filters to a request: the exception code of a refused one, 0 if it can be relayed.

        :param unit_id: unit id of the request (the RTU slave address)
        :param pdu: request PDU (at least the function code)
        :return: 0 if the request can be relayed, else the modbus exception code to return
        """
        # function codes are 1 to 127: a code with the exception flag (0x80 to 0xFF) or 0 is not a request, it is
        # never written on the bus (a slave may take it for the response of another one, and it holds the line until
        # the timeout)
        func_code = pdu[0]
        if not 0x01 <= func_code <= 0x7F:
            return EXP_ILLEGAL_FUNCTION
        # broadcast: a write to every slave of the bus (never allowed in read-only mode), only for the functions
        # that write (no slave answers: a read has no meaning)
        if unit_id == BROADCAST_ADDRESS:
            if self.read_only or not self.allow_broadcast:
                return EXP_GATEWAY_PATH_UNAVAILABLE
            if func_code not in BROADCAST_FUNCTIONS:
                return EXP_ILLEGAL_FUNCTION
        # reserved addresses on a serial line
        if unit_id > MAX_SLAVE_ADDRESS:
            return EXP_GATEWAY_PATH_UNAVAILABLE
        # the relayed functions (--functions, --read-only): a whitelist, 0x2B by MEI type
        if not self.functions.allows(pdu):
            return EXP_ILLEGAL_FUNCTION
        # a standard function: exactly the size of its request, the bytes after it would be a hidden frame for a
        # slave that ends a frame by its size (see request_size_ok()), even with --functions all
        if not request_size_ok(pdu):
            return EXP_DATA_VALUE
        return 0

    def relay_request(self, req: Request) -> bytes:
        """Fallback handler of the Modbus server: every request is relayed to the serial line.

        :param req: the request of a client
        :returns: the response PDU of the RTU slave
        :raises ModbusException: a request refused by the gateway, or a slave that didn't answer
        """
        # gateway filters: refused requests never reach the serial line
        unit_id = req.ctx.unit_id
        client = req.ctx.client
        exp_code = self.refusal_code(unit_id, req.pdu)
        if exp_code:
            self._refused_log.event('Request refused by the gateway filters: %(count)d request(s) (last: unit '
                                    '%(unit_id)d, function 0x%(func_code)02X, exception 0x%(exp_code)02X, from '
                                    '%(client)s)', unit_id=unit_id, func_code=req.pdu[0], exp_code=exp_code,
                                    client=client.address)
            raise ModbusException(code=exp_code)
        # fair share of the serial line: a client host can't fill the queue
        host = host_key((client.address, client.port), self.ipv6_host_prefix)
        if not self._acquire_host_slot(host):
            self._host_busy_log.event('Too many pending requests from a host: %(count)d request(s) rejected '
                                      '(limit %(limit)d, last from %(host)s)', limit=MAX_PENDING_PER_HOST, host=host)
            raise GatewayPathUnavailable()
        try:
            return self._relay(req, host)
        finally:
            self._release_host_slot(host)

    def _acquire_host_slot(self, host: str) -> bool:
        """Count a new pending request of a client host, False if it already has MAX_PENDING_PER_HOST."""
        with self._host_pending_lock:
            pending = self._host_pending.get(host, 0)
            if pending >= MAX_PENDING_PER_HOST:
                return False
            self._host_pending[host] = pending + 1
            return True

    def _release_host_slot(self, host: str) -> None:
        with self._host_pending_lock:
            pending = self._host_pending.get(host, 0) - 1
            if pending > 0:
                self._host_pending[host] = pending
            else:
                self._host_pending.pop(host, None)

    def _relay(self, req: Request, host: str = '') -> bytes:
        """Relay the request to the serial line.

        :param req: request of the client, its unit id is the address of the slave
        :param host: client host of the request (see host_key()), the serial line is shared in turn between hosts
        :returns: the response PDU of the slave
        :raises ModbusException: gateway overloaded or stopped, serial worker not responding or write that waited too
            long (0x0A), no valid response (0x0B), broadcast while the broadcast buffer is full (0x06)
        """
        if req.ctx.unit_id == BROADCAST_ADDRESS:
            return self._relay_broadcast(req, host)
        rtu_query = self._run_query(req, host)
        # check receive frame status
        if rtu_query.response.is_response_to(rtu_query.request):
            return rtu_query.response.pdu
        # slave failed to respond
        logger.debug('No valid answer from unit %d', rtu_query.request.slave_address)
        raise GatewayTargetFailed()

    def _relay_broadcast(self, req: Request, host: str) -> bytes:
        """Relay a broadcast request: queued for the bus, answered at once with the normal response of its function.

        No slave answers a broadcast, so the client gets the response as soon as the request is in the queue. A few
        broadcasts can wait for the bus (broadcast_buffer): beyond, the next one gets exception 0x06 (slave device busy)
        at once. A broadcast that waited more than broadcast_max_age is dropped by the worker (see loop()): a client
        that sends broadcasts faster than the bus can take them never builds a backlog of old writes.
        """
        # checked before the bus, like a slave would check it: once queued, the broadcast is written and answered as a
        # success, a request that every slave refuses must get its exception instead (and never reach the bus)
        exp_code = broadcast_error(req.pdu)
        if exp_code:
            self._refused_log.event('Broadcast refused, invalid request: %(count)d request(s) (last: function '
                                    '0x%(func_code)02X, exception 0x%(exp_code)02X, from %(client)s)',
                                    func_code=req.pdu[0], exp_code=exp_code, client=req.ctx.client.address)
            raise ModbusException(code=exp_code)
        # the normal response of the function: the start of the request, or the whole request (an echo, for 0x15)
        size = BROADCAST_FUNCTIONS[req.pdu[0]]
        response = req.pdu if size is None else req.pdu[:size]
        with self._broadcast_lock:
            if self._broadcasts_waiting >= self.broadcast_buffer:
                self._broadcast_busy_log.event('Broadcast refused, the broadcast buffer is full: %(count)d '
                                               'request(s) (%(waiting)d waiting, last from %(client)s)',
                                               waiting=self.broadcast_buffer, client=req.ctx.client.address)
                raise SlaveDeviceBusy()
            self._broadcasts_waiting += 1
        try:
            self._queue(req, host)
        except BaseException:
            with self._broadcast_lock:
                self._broadcasts_waiting -= 1
            raise
        return response

    def max_exchange_time(self) -> float:
        """Max time the worker holds the serial line for one request of the queue: beyond, without taking the next
        request, the worker is stuck (see _run_query()).

        The silent interval before the frame (the interframe delay, or the silence after a previous broadcast), the
        request written on the line (flush() waits for its last char, the timeout starts after it: MAX_RTU_FRAME
        chars), the whole timeout, a last frame read to its end, and a margin of 1 s. The last frame is read byte by
        byte until a silence of end_of_frame: up to MAX_RTU_FRAME bytes, each one up to end_of_frame after the
        previous (a slow sender, noise), then the end of frame silence. At 1200 baud, two frames of MAX_RTU_FRAME
        chars take ~4.7 s; at any baud rate, a frame with a byte every 20 ms (the min end of frame) ~5.1 s.
        """
        # time of a char on the line (at most: above 19200 baud the interframe delay is a fixed 1.75 ms)
        char_time = self.interframe_delay / 3.5
        write_time = MAX_RTU_FRAME * char_time
        read_time = MAX_RTU_FRAME * max(char_time, self.end_of_frame) + self.end_of_frame
        return self.interframe_delay + self.broadcast_delay + write_time + self.timeout + read_time + 1.0

    def _queue(self, req: Request, host: str) -> RtuQuery:
        """Put the request in the queue of the serial line.

        :raises ModbusException: gateway overloaded, or stopped (0x0A)
        """
        # init a serial exchange from the request
        rtu_query = RtuQuery(host, req.client_connected)
        rtu_query.request.build(raw_pdu=req.pdu, slave_address=req.ctx.unit_id)
        try:
            # add a request in the serial worker queue, can raise queue.Full
            self.rtu_queries_q.put(rtu_query)
        except queue.Full:
            # overloaded gateway
            self._overloaded_log.event('Gateway overloaded: %(count)d request(s) rejected (queue full, last from '
                                       '%(client)s)', client=req.ctx.client.address)
            raise GatewayPathUnavailable() from None
        if self._loop_ended:
            # queued too late for the last _drain_queue() of the loop, maybe
            self._drain_queue()
            rtu_query.completed.wait(STOP_POLL_DELAY)
            if rtu_query.dropped:
                raise GatewayPathUnavailable()
        return rtu_query

    def _run_query(self, req: Request, host: str) -> RtuQuery:
        """Queue the request for the serial line and wait for the end of its exchange.

        :raises ModbusException: gateway overloaded or stopped, serial worker not responding or write that waited too
            long (0x0A)
        """
        rtu_query = self._queue(req, host)
        # wait result, as long as the worker goes on with the queue: the time in the queue has no useful bound (the
        # hosts are served in turn, the requests of other hosts and their broadcasts can pass this one), but the worker
        # takes a request at least every max_exchange_time() while the queue is not empty
        max_time = self.max_exchange_time()
        while not rtu_query.completed.wait(timeout=max_time):
            stalled = time.monotonic() - max(self._last_take, rtu_query.queued_at) > max_time
            # completed at the end of the wait: the response is there, don't give it up
            if stalled and not rtu_query.completed.is_set():
                # the worker must not use the serial line for a request that nobody waits for
                rtu_query.cancelled = True
                self._stuck_log.event('Serial worker not responding: %(count)d request(s) given up (last for unit '
                                      '%(unit_id)d)', unit_id=rtu_query.request.slave_address)
                raise GatewayPathUnavailable()
        if rtu_query.dropped:
            # 0x0A, not 0x0B: the client knows that the slave never received this request
            raise GatewayPathUnavailable()
        return rtu_query


def broadcast_delay(value: str) -> float:
    """argparse type: the silent delay of the bus after a broadcast (0 to MAX_BROADCAST_DELAY s)."""
    try:
        delay = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f'{value!r} is not a number') from None
    if not 0 <= delay <= MAX_BROADCAST_DELAY:
        raise argparse.ArgumentTypeError(f'{value!r} out of 0 to {MAX_BROADCAST_DELAY:g} s')
    return delay


def broadcast_buffer(value: str) -> int:
    """argparse type: the broadcasts that can wait for the bus (1 to MAX_BROADCAST_BUFFER)."""
    try:
        size = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f'{value!r} is not an integer') from None
    if not 1 <= size <= MAX_BROADCAST_BUFFER:
        raise argparse.ArgumentTypeError(f'{value!r} out of 1 to {MAX_BROADCAST_BUFFER}')
    return size


def broadcast_max_age(value: str) -> float:
    """argparse type: the max time a broadcast waits for the bus (0 excluded to MAX_BROADCAST_MAX_AGE s)."""
    try:
        age = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f'{value!r} is not a number') from None
    if not 0 < age <= MAX_BROADCAST_MAX_AGE:
        raise argparse.ArgumentTypeError(f'{value!r} out of 0 (excluded) to {MAX_BROADCAST_MAX_AGE:g} s')
    return age


def write_max_age(value: str) -> float:
    """argparse type: the max time a write waits for the bus (0 excluded to MAX_WRITE_MAX_AGE s)."""
    try:
        age = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f'{value!r} is not a number') from None
    if not 0 < age <= MAX_WRITE_MAX_AGE:
        raise argparse.ArgumentTypeError(f'{value!r} out of 0 (excluded) to {MAX_WRITE_MAX_AGE:g} s')
    return age


def log_access_settings(srv: ModbusServer, worker: TcpToRtuWorker) -> None:
    """Log the access control of the gateway at startup: the allowed clients and the relayed functions."""
    if srv.allowed_hosts is not None:
        logger.info('Allowed clients: %s', ', '.join(srv.allowed_hosts) or 'none')
    if worker.read_only:
        logger.info('Read-only mode: only read functions are relayed')
    logger.info('Relayed functions: %s', worker.functions.text())
    if worker.functions.codes is None:
        logger.warning('Every function is relayed (--functions all): diagnostics, file records and vendor '
                       'functions can restart, silence or reprogram the slaves')


def main(argv: list[str] | None = None) -> int:
    # parse args
    parser = argparse.ArgumentParser(prog='mbtcp-tcp2rtu', description='Modbus/TCP to Modbus/RTU gateway',
                                     epilog='Port 502 without root: ' + PORT_502_HELP)
    parser.add_argument('device', type=str, help='serial device (like /dev/ttyUSB0)')
    parser.add_argument('-H', '--host', type=str, default='localhost',
                        help='listen address (default: localhost), 0.0.0.0 for every IPv4 interface')
    parser.add_argument('-p', '--port', type=tcp_port, default=MODBUS_PORT, help=f'TCP port (default: {MODBUS_PORT})')
    parser.add_argument('-6', '--ipv6', action='store_true', help='use IPv6 (like -6 -H ::1)')
    parser.add_argument('--dual-stack', action='store_true', help=DUAL_STACK_HELP)
    parser.add_argument('-A', '--allow', action='append', type=ip_or_network, metavar='IP_OR_NETWORK',
                        help='allowed client IP address or network (like 10.0.0.0/24), repeatable '
                             '(default: every client)')
    functions = parser.add_mutually_exclusive_group()
    functions.add_argument('--functions', type=function_filter, default=None, metavar='CODES',
                           help='relayed functions, separated by commas, like "1,2,3,4,6,16,0x2B/0x0E" (0x2B with '
                                'its MEI type, 0x0E if not given), or "all" (default: '
                                f'{DEFAULT_FUNCTIONS.text()}); other functions get exception 0x01')
    functions.add_argument('--read-only', action='store_true',
                           help=f'only relay read functions ({READ_ONLY_FUNCTIONS.text()}), refuse broadcasts: a '
                                'shortcut for --functions')
    parser.add_argument('--max-connections', type=positive_int, default=128,
                        help='max number of simultaneous clients (default: 128), when reached a new client takes '
                             'the place of the most idle one')
    parser.add_argument('--no-evict-idle', dest='evict_idle', action='store_false',
                        help='refuse the new clients when --max-connections is reached (default: close the most '
                             'idle session for them)')
    parser.add_argument('--max-connections-per-host', type=positive_int, default=16,
                        help='max number of simultaneous connections of a client host (default: 16)')
    add_ipv6_host_prefix_arg(parser)
    parser.add_argument('--idle-timeout', type=idle_timeout, default=300.0,
                        help='close a client session without request after this delay in s, at most 14400 (4 h) '
                             '(default: 300)')
    parser.add_argument('--allow-broadcast', action='store_true',
                        help='relay broadcast requests (unit id 0, write functions only) to every slave, answered '
                             'at once')
    parser.add_argument('--broadcast-delay', type=broadcast_delay, default=DEFAULT_BROADCAST_DELAY, metavar='S',
                        help='silent delay of the bus after a broadcast, 0 to '
                             f'{MAX_BROADCAST_DELAY:g} s (default: {DEFAULT_BROADCAST_DELAY:g})')
    parser.add_argument('--broadcast-buffer', type=broadcast_buffer, default=DEFAULT_BROADCAST_BUFFER, metavar='N',
                        help='broadcasts that can wait for the bus, 1 to '
                             f'{MAX_BROADCAST_BUFFER} (default: {DEFAULT_BROADCAST_BUFFER})')
    parser.add_argument('--broadcast-max-age', type=broadcast_max_age, default=DEFAULT_BROADCAST_MAX_AGE,
                        metavar='S', help='a broadcast that waited longer for the bus is dropped, up to '
                                          f'{MAX_BROADCAST_MAX_AGE:g} s (default: {DEFAULT_BROADCAST_MAX_AGE:g})')
    parser.add_argument('--write-max-age', type=write_max_age, default=DEFAULT_WRITE_MAX_AGE, metavar='S',
                        help='a write to a slave that waited longer for the bus is refused (exception 0x0A), up to '
                             f'{MAX_WRITE_MAX_AGE:g} s (default: {DEFAULT_WRITE_MAX_AGE:g})')
    parser.add_argument('-b', '--baudrate', type=positive_int, default=9600, help='serial rate (default: 9600)')
    parser.add_argument('--bytesize', type=int, choices=(7, 8), default=8, help='data bits (default: 8)')
    parser.add_argument('--parity', choices=('N', 'E', 'O'), default='N', help='parity (default: N)')
    parser.add_argument('--stopbits', type=float, choices=(1, 1.5, 2), default=1, help='stop bits (default: 1)')
    parser.add_argument('-t', '--timeout', type=positive_float, default=1.0, help='serial timeout in s (default: 1.0)')
    parser.add_argument('-e', '--eof', type=eof_delay, default=None,
                        help='serial end of frame delay in s (default: computed from baudrate, '
                             f'min {MIN_EOF_DELAY:.3f} s)')
    add_log_args(parser)
    add_rs485_args(parser)
    add_version_arg(parser)
    args = parser.parse_args(argv)
    check_listen_args(parser, args)
    check_rs485_args(parser, args)

    setup_logging(logger, debug=args.debug, frames=args.frames)

    serial_port = None
    srv = None
    serial_worker = None
    try:
        # init serial port
        logger.info('Open serial port %s at %d baud (%d%s%s)',
                    args.device, args.baudrate, args.bytesize, args.parity, args.stopbits)
        serial_port = open_serial(args.device, baudrate=args.baudrate, bytesize=args.bytesize,
                                  parity=PARITIES[args.parity], stopbits=args.stopbits)
        rs485 = setup_rs485(serial_port, args)
        if rs485 is not None:
            logger.info('RS-485 mode: %s', rs485.text())

        # init serial worker
        serial_worker = TcpToRtuWorker(serial_port, args.timeout, args.eof,
                                       allow_broadcast=args.allow_broadcast, read_only=args.read_only,
                                       functions=args.functions, ipv6_host_prefix=args.ipv6_host_prefix,
                                       broadcast_delay=args.broadcast_delay,
                                       broadcast_buffer=args.broadcast_buffer,
                                       broadcast_max_age=args.broadcast_max_age,
                                       write_max_age=args.write_max_age)
        logger.debug('Interframe delay %.4f s, end of frame delay %.4f s',
                     serial_worker.interframe_delay, serial_worker.end_of_frame)

        # start modbus server: no local function, every request goes to the fallback that relays it
        logger.info('Start modbus server (%s, %d)', args.host, args.port)
        # note: the serial worker applies the function filter and the read-only mode itself (broadcast, MEI types...)
        srv = ModbusServer(host=args.host, port=args.port, no_block=True, ipv6=args.ipv6,
                           dual_stack=args.dual_stack, store=MemoryStore(size=0),
                           functions={}, idle_timeout=args.idle_timeout,
                           fallback=serial_worker.relay_request,
                           allowed_hosts=args.allow, max_connections=args.max_connections,
                           max_connections_per_host=args.max_connections_per_host,
                           evict_idle=args.evict_idle,
                           ipv6_host_prefix=args.ipv6_host_prefix)
        log_access_settings(srv, serial_worker)
        srv.start()

        # start serial worker loop (until Ctrl-C or SIGTERM)
        logger.info('Start serial worker')
        with stop_on_sigterm(serial_worker.stop, logger):
            serial_worker.loop()
        return 0

    except serialutil.SerialException as e:
        logger.critical('Serial device error: %r', e)
        return 1
    except ModbusServer.Error as e:
        # a failed listen: the address, the reason and the way out (see listen_error_text())
        logger.critical('Modbus server error: %s', e)
        return 2
    except ValueError as e:
        # invalid parameter value (like a baudrate or a RS-485 mode refused by the serial port)
        logger.critical('Invalid parameter: %s', e)
        return 2
    except KeyboardInterrupt:
        logger.info('Interrupted, shutting down')
        return 0
    finally:
        # clean shutdown
        if serial_worker is not None:
            serial_worker.stop()
        if srv is not None:
            try:
                srv.stop()
            except Exception as e:  # noqa: BLE001
                logger.debug('Error while stopping server: %r', e)
        if serial_port is not None and serial_port.is_open:
            try:
                serial_port.close()
            except SERIAL_IO_ERRORS as e:
                logger.debug('Error while closing serial port: %r', e)


if __name__ == '__main__':
    sys.exit(main())
