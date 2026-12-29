""" pyModbusTCP server: the ModbusServer class (configuration, start/stop and request engine). """

from __future__ import annotations

import logging
import socket
import warnings
from collections.abc import Callable, Iterable, Mapping
from threading import Lock, RLock, Thread, current_thread
from typing import TypeAlias

from ..constants import (
    ENCAPSULATED_INTERFACE_TRANSPORT,
    EXP_DATA_VALUE,
    EXP_GATEWAY_PATH_UNAVAILABLE,
    EXP_ILLEGAL_FUNCTION,
    EXP_SLAVE_DEVICE_FAILURE,
    MAX_PDU_SIZE,
    MEI_TYPE_READ_DEVICE_ID,
    MODBUS_PORT,
    READ_FUNCTION_CODES,
    WRITE_FUNCTION_CODES,
)
from ..utils import _validate_bool
from . import _transport, _validators, errors, frames, session
from ._common import (
    HOST_IPV6_PREFIX,
    LogThrottle,
    client_address_text,
    flush_log_throttles,
    logger,
)
from ._transport import CustomThreadingTCPServer
from .device_id import DeviceIdentification
from .errors import (
    DataFormatError,
    Error,
    ModbusException,
    NetworkError,
    PDUDecodeError,
)
from .functions import FunctionHandler, Request
from .store import DataStore, RequestContext


class ModbusServer:
    """ Modbus TCP server """

    # interval (in s) at which the main server loop checks for a stop request: this is the max latency of stop()
    _SERVE_POLL_INTERVAL: float = 0.05
    # max time (in s) that stop() waits for the end of the requests being processed
    _STOP_TIMEOUT: float = 2.0

    # historical nested names (ModbusServer.Error, ModbusServer.SessionData...): the classes live in submodules
    Error: TypeAlias = errors.Error
    NetworkError: TypeAlias = errors.NetworkError
    DataFormatError: TypeAlias = errors.DataFormatError
    PDUDecodeError: TypeAlias = errors.PDUDecodeError
    ClientInfo: TypeAlias = session.ClientInfo
    SessionData: TypeAlias = session.SessionData
    Frame: TypeAlias = frames.Frame
    MBAP: TypeAlias = frames.MBAP
    PDU: TypeAlias = frames.PDU
    CustomThreadingTCPServer: TypeAlias = _transport.CustomThreadingTCPServer
    ModbusRequestHandler: TypeAlias = _transport.ModbusRequestHandler

    # kept for compatibility (allowed hosts check used outside of this class)
    _validate_allowed_hosts = staticmethod(_validators.validate_allowed_hosts)

    def __init__(self, host: str = 'localhost', port: int = MODBUS_PORT, no_block: bool = False, *, ipv6: bool = False,
                 dual_stack: bool = False, store: DataStore | Mapping[int, DataStore] | None = None,
                 functions: Mapping[int, FunctionHandler] | None = None, fallback: FunctionHandler | None = None,
                 device_id: DeviceIdentification | None = None,
                 request_timeout: float | None = 30.0, idle_timeout: float | None = 300,
                 max_connections: int | None = 128, max_connections_per_host: int | None = 16, evict_idle: bool = True,
                 read_only: bool = False, allowed_hosts: Iterable[str] | None = None,
                 ipv6_host_prefix: int = HOST_IPV6_PREFIX) -> None:
        """Initialize a Modbus TCP server.

        Sets up a Modbus TCP server with configurable network parameters, data handling,
        and optional device identification. Type validation is performed on critical
        parameters to prevent silent runtime failures.

        The arguments after no_block are keyword-only (like ``ModbusServer('0.0.0.0', 5020, read_only=True)``).

        The access control and limit settings (allowed_hosts, read_only, max_connections, evict_idle,
        max_connections_per_host, ipv6_host_prefix, request_timeout and idle_timeout) are also properties: a new value
        is checked like in the constructor and applies at once to a running server (see each property). host, port,
        no_block, ipv6 and dual_stack are properties too, checked the same way, but they apply at the next start().

        :param host: hostname or IPv4/IPv6 address to listen on (default is 'localhost'), '0.0.0.0' for every IPv4
            interface, '::' with ipv6=True for every IPv6 interface (and the IPv4 ones too with dual_stack=True); an
            empty host, or an IPv4 address in a legacy form that bind() reads as another address ('0' is 0.0.0.0,
            '192.168.010.1' is 192.168.8.1), is refused (ValueError); a link-local IPv6 address with its interface
            only ('fe80::1%eth0': the server only listens on this link); a hostname is resolved by start(), once, and
            refused if it resolves to the wildcard address (0.0.0.0 or ::, write it as an IP address to listen on
            every interface)
        :type host: str
        :param port: TCP port number (default is 502), use 0 to let the OS choose a free port
        :type port: int
        :param no_block: no block mode, i.e. start() will return (default is False)
        :type no_block: bool
        :param ipv6: use ipv6 stack (default is False). A host given as an IP address of the other IP version is
            refused (ValueError)
        :type ipv6: bool
        :param dual_stack: with ipv6=True and host '::', also accept the IPv4 clients on the IPv6 socket (every IPv4
            and IPv6 interface), given as IPv4-mapped addresses (::ffff:a.b.c.d). ValueError with another host (like
            '::1' or 'localhost': no IPv4 client could reach it), but an IPv4-mapped address ('::ffff:192.168.1.10', an
            IPv4 client can reach it on Linux). Default False: an IPv6 server only
            accepts IPv6 clients, on every system (IPV6_V6ONLY is always set, never left to the system default,
            which is a dual stack on Linux). ValueError without ipv6=True
        :type dual_stack: bool
        :param store: the data store of the server (default: a new MemoryStore), or a mapping {unit id: store} to
            simulate several devices (a request for another unit id gets a "gateway path unavailable" exception)
        :type store: DataStore or dict or None
        :param functions: the function handlers, {function code: handler(request) -> response PDU} (default: a copy
            of the standard functions, see STANDARD_FUNCTIONS), also available as the functions attribute
        :type functions: dict or None
        :param fallback: the handler of the requests whose function code has no handler (default: None, an
            "illegal function" exception), like a gateway that relays every request
        :type fallback: callable or None
        :param device_id: instance of DeviceIdentification class for read device identification request (optional)
        :type device_id: DeviceIdentification
        :param request_timeout: max time in seconds to receive a whole request (MBAP header and PDU) from its first
            byte (a stalled request), on expiry the client session is closed, None to disable (default is 30.0)
        :type request_timeout: float or None
        :param idle_timeout: max time in seconds without any request from a client before closing its session,
            None to disable (default is 300.0)
        :type idle_timeout: float or None
        :param max_connections: max number of simultaneous client connections, None for no limit (default is 128).
            When it's reached, a new client takes the place of the most idle session (see evict_idle), else it's closed
            immediately
        :type max_connections: int or None
        :param max_connections_per_host: max number of simultaneous connections from the same client host (an IPv4
            address, or an IPv6 network, see ipv6_host_prefix), the next ones are closed immediately: a single host
            can't take all the connections of max_connections. Clients behind a NAT share the same address. None for
            no limit (default is 16)
        :type max_connections_per_host: int or None
        :param evict_idle: with max_connections reached, close the most idle session for a new client instead of
            refusing it: a session without any whole request first (the oldest), else the one with the oldest last
            request; never a session processing a request. The limit per host is checked before (a host at its
            limit is refused). False to refuse the new clients (default is True)
        :type evict_idle: bool
        :param read_only: refuse the standard write functions (0x05, 0x06, 0x0F, 0x10, 0x15, 0x16 and 0x17) with an
            "illegal function" exception, whatever their handler; the fallback handler only gets the read functions
            (0x01 to 0x04, 0x2B/0x0E) (default is False). A function added or replaced by the application (see
            function()) is not checked: if it writes data, it must test server.read_only itself (and raise
            IllegalFunction), or the store must be wrapped in a ReadOnly wrapper
        :type read_only: bool
        :param allowed_hosts: whitelist of the clients allowed to connect: IP addresses or networks in CIDR notation
            (like ['192.168.1.10', '10.0.0.0/24', '::1']), other connections are closed at once, None to accept
            every client (default), an empty list for no client at all, hostnames are not supported; an IPv4-mapped
            entry (::ffff:a.b.c.d) is converted to IPv4, a link-local entry (fe80::/10) is refused (an allow list
            can't tell the interface of a client)
        :type allowed_hosts: iterable of str or None
        :param ipv6_host_prefix: prefix length of the IPv6 network counted as one host by max_connections_per_host,
            1 to 128 (default is 64: a host usually gets a whole /64 and can use any address of it, so a smaller
            group is easy to bypass). 128 counts each address apart: only for a network where a host can't choose
            its addresses (static addresses, no SLAAC, source address filtering on the switches), or with
            allowed_hosts. A larger group (like 56) counts a client with a whole /56 as one host
        :type ipv6_host_prefix: int
        """
        # validate network parameters (a bad value would only be seen by start())
        host = _validators.validate_host(host)
        port = _validators.validate_port(port)
        no_block = _validate_bool(no_block, 'no_block')
        ipv6 = _validate_bool(ipv6, 'ipv6')
        dual_stack = _validate_bool(dual_stack, 'dual_stack')
        if dual_stack and not ipv6:
            raise ValueError('dual_stack needs ipv6=True (an IPv4 socket only takes IPv4 clients)')
        _validators.check_host_ipv6(host, ipv6)
        _validators.check_dual_stack_host(host, dual_stack)

        # validate complex objects (data storage and function handlers)
        stores = _validators.validate_store(store)
        checked_functions = _validators.validate_functions(functions)
        fallback = _validators.validate_fallback(fallback)
        device_id = _validators.validate_device_id(device_id)

        # ensure atomic start and stop operations, and a setting change never lost by a concurrent start()
        # (reentrant: stop() may be called from a signal handler running in the thread that is inside start())
        self._start_stop_lock = RLock()
        # a stop() that interrupts start() in its own thread is not lost: stop() changes this token (a new object at
        # each call), start() stops the server at its end if the token is not the one of its beginning
        self._stop_token = object()
        # errors of user code (function handler, fallback, store wrapper): one message per 10 s at most, a client
        # that triggers the same bug in a loop can't flood the log
        self._handler_error_log = LogThrottle(logger, level=logging.ERROR)
        # the TCP server of a running server (None when stopped): the settings below are passed to it by start(), and
        # their setters update it at once (set first, the setters read it)
        self._tcp_server: CustomThreadingTCPServer | None = None

        # store network configuration (applied by the next start())
        self.host = host
        self.port = port
        self.no_block = no_block
        self.ipv6 = ipv6
        self.dual_stack = dual_stack

        # access control and limits: properties, checked by their setters and applied at once to a running server
        # (validated in this order: a constructor with a bad value raises before anything else is changed)
        self.request_timeout = request_timeout
        self.idle_timeout = idle_timeout
        self.max_connections = max_connections
        self.max_connections_per_host = max_connections_per_host
        self.evict_idle = evict_idle
        self.ipv6_host_prefix = ipv6_host_prefix
        self.read_only = read_only
        self.allowed_hosts = allowed_hosts

        # data stores: unit id -> store (the key None: the store of every unit id)
        self._stores = stores
        #: unit id -> data store, when the server has one store per unit id (else empty)
        self.stores: dict[int, DataStore] = {unit_id: unit_store for unit_id, unit_store in stores.items()
                                             if unit_id is not None}
        #: function code -> handler, can be changed at any time (see function())
        self.functions: dict[int, FunctionHandler] = checked_functions
        #: handler of the other function codes (None: "illegal function" exception)
        self.fallback = fallback
        self.device_id = device_id

        # initialize internal state for server operation
        # server thread handle
        self._srv_thread: Thread | None = None

    @property
    def store(self) -> DataStore:
        """The data store of the server (application access: server.store.app).

        :raises AttributeError: if the server has one store per unit id (see stores)
        """
        store = self._stores.get(None)
        if store is None:
            raise AttributeError('this server has one store per unit id: use server.stores[unit_id]')
        return store

    @property
    def host(self) -> str:
        """Get or set the address to listen on (applied by the next start()).

        An empty host is refused (ValueError): for bind(), it is every interface. Use '0.0.0.0' (or '::' with
        ipv6=True) for that. So is an IPv4 address in a legacy form, read by bind() as another address ('0', '127.1',
        '192.168.010.1'...).
        """
        return self._host

    @host.setter
    def host(self, value: str) -> None:
        self._host = _validators.validate_host(value)

    @property
    def port(self) -> int:
        """Get or set the TCP port to listen on (applied by the next start()), 0 to let the OS choose a free port.

        With 0, the port chosen is returned by start(), this property stays 0.
        """
        return self._port

    @port.setter
    def port(self, value: int) -> None:
        self._port = _validators.validate_port(value)

    @property
    def no_block(self) -> bool:
        """Get or set the no block mode: start() returns once the server runs (applied by the next start())."""
        return self._no_block

    @no_block.setter
    def no_block(self, value: bool) -> None:
        self._no_block = _validate_bool(value, 'no_block')

    @property
    def ipv6(self) -> bool:
        """Get or set the use of IPv6 (applied by the next start()).

        host, ipv6 and dual_stack can be changed one by one: start() checks them together (NetworkError if they don't
        match, like ipv6=True with an IPv4 host).
        """
        return self._ipv6

    @ipv6.setter
    def ipv6(self, value: bool) -> None:
        self._ipv6 = _validate_bool(value, 'ipv6')

    @property
    def dual_stack(self) -> bool:
        """Get or set the dual stack mode of an IPv6 server (applied by the next start(), see ipv6)."""
        return self._dual_stack

    @dual_stack.setter
    def dual_stack(self, value: bool) -> None:
        self._dual_stack = _validate_bool(value, 'dual_stack')

    # --- access control and limits: checked, and applied at once to a running server ---

    @property
    def allowed_hosts(self) -> tuple[str, ...] | None:
        """Get or set the whitelist of the clients allowed to connect, as normalized networks (CIDR notation).

        None: every client, an empty tuple: no client at all. A new value (an iterable of IP addresses or networks,
        or None) is checked like the constructor argument. On a running server it applies at once: the next
        connections are filtered with it, and the active sessions of the clients it no longer allows are closed.
        The value is a tuple: change the whitelist by setting a new value, never in place.
        """
        networks = self._allowed_networks
        return None if networks is None else tuple(str(network) for network in networks)

    @allowed_hosts.setter
    def allowed_hosts(self, value: Iterable[str] | None) -> None:
        networks = _validators.validate_allowed_hosts(value)
        with self._start_stop_lock:
            self._allowed_networks = networks
            tcp_server = self._tcp_server
            if tcp_server is not None:
                # in this order: a session added from now on is checked against the new whitelist, one added before is
                # in the snapshot of shutdown_disallowed_sessions() (see CustomThreadingTCPServer._add_session())
                tcp_server.allowed_networks = networks
                closed = tcp_server.shutdown_disallowed_sessions()
                if closed:
                    logger.info('allowed_hosts changed: %d session(s) of clients no longer allowed closed', closed)
                if networks == ():
                    logger.warning('allowed_hosts is an empty list: every connection will be refused')

    @property
    def read_only(self) -> bool:
        """Get or set the read-only mode (see the constructor): applies from the next request.

        Only the standard write functions are refused: a function handler of the application that writes data tests
        it at each call (``if server.read_only: raise IllegalFunction()``).
        """
        return self._read_only

    @read_only.setter
    def read_only(self, value: bool) -> None:
        self._read_only = _validators.validate_read_only(value)

    @property
    def max_connections(self) -> int | None:
        """Get or set the max number of simultaneous client connections (None: no limit).

        On a running server, it applies to the next connections (the active sessions are kept).
        """
        return self._max_connections

    @max_connections.setter
    def max_connections(self, value: int | None) -> None:
        value = _validators.validate_max_connections(value)
        with self._start_stop_lock:
            self._max_connections = value
            if self._tcp_server is not None:
                self._tcp_server.max_connections = value

    @property
    def evict_idle(self) -> bool:
        """Get or set the eviction of the most idle session for a new client when max_connections is reached.

        False: the new clients are refused. On a running server, it applies to the next connections.
        """
        return self._evict_idle

    @evict_idle.setter
    def evict_idle(self, value: bool) -> None:
        value = _validate_bool(value, 'evict_idle')
        with self._start_stop_lock:
            self._evict_idle = value
            if self._tcp_server is not None:
                self._tcp_server.evict_idle = value

    @property
    def max_connections_per_host(self) -> int | None:
        """Get or set the max number of simultaneous connections of a client host (None: no limit).

        On a running server, it applies to the next connections (the active sessions are kept).
        """
        return self._max_connections_per_host

    @max_connections_per_host.setter
    def max_connections_per_host(self, value: int | None) -> None:
        value = _validators.validate_max_connections(value, 'max_connections_per_host')
        with self._start_stop_lock:
            self._max_connections_per_host = value
            if self._tcp_server is not None:
                self._tcp_server.max_connections_per_host = value

    @property
    def ipv6_host_prefix(self) -> int:
        """Get or set the prefix length of the IPv6 network counted as one host by max_connections_per_host.

        64 by default, 128 to count each address apart (see the constructor). On a running server, the active
        sessions are counted again with the new value, which applies to the next connections (no session is closed).
        """
        return self._ipv6_host_prefix

    @ipv6_host_prefix.setter
    def ipv6_host_prefix(self, value: int) -> None:
        value = _validators.validate_ipv6_host_prefix(value)
        with self._start_stop_lock:
            self._ipv6_host_prefix = value
            if self._tcp_server is not None:
                self._tcp_server.ipv6_host_prefix = value

    @property
    def request_timeout(self) -> float | None:
        """Get or set the max time in seconds to receive a whole request (None: no limit).

        On a running server, it applies from the next request of each session.
        """
        return self._request_timeout

    @request_timeout.setter
    def request_timeout(self, value: float | None) -> None:
        value = _validators.validate_timeout(value, 'request_timeout')
        with self._start_stop_lock:
            self._request_timeout = value
            if self._tcp_server is not None:
                self._tcp_server.request_timeout = value

    @property
    def idle_timeout(self) -> float | None:
        """Get or set the max time in seconds without any request before a session is closed (None: no limit).

        On a running server, it applies from the next wait for a request of each session.
        """
        return self._idle_timeout

    @idle_timeout.setter
    def idle_timeout(self, value: float | None) -> None:
        value = _validators.validate_timeout(value, 'idle_timeout')
        with self._start_stop_lock:
            self._idle_timeout = value
            if self._tcp_server is not None:
                self._tcp_server.idle_timeout = value

    @property
    def is_run(self) -> bool:
        """Deprecated: use is_running."""
        warnings.warn('ModbusServer.is_run is deprecated, use is_running instead',
                      DeprecationWarning, stacklevel=2)
        return self.is_running

    @property
    def is_running(self) -> bool:
        """Return True if server running."""
        return self._srv_thread is not None and self._srv_thread.is_alive()

    @property
    def active_sessions(self) -> list[tuple[str, int]]:
        """Return the (address, port) of the clients of all active sessions (empty if server is stopped).

        The address is the one of ClientInfo.address: an IPv4 client of a dual-stack server in its IPv4 form.
        """
        tcp_server = self._tcp_server
        if tcp_server is None:
            return []
        return [(client_address_text(client_address[0]), client_address[1])
                for _, client_address in tcp_server.active_sessions()]

    def shutdown_sessions(self) -> int:
        """Call shutdown() on every active session (client connection).

        The server keeps listening: new clients can still connect afterwards.
        It is automatically called when the server stops.

        :return: number of sessions the shutdown was requested for
        :rtype: int
        """
        tcp_server = self._tcp_server
        if tcp_server is None:
            return 0
        return tcp_server.shutdown_sessions()

    def __repr__(self) -> str:
        r_str = ('ModbusServer(host=\'%s\', port=%d, no_block=%s, ipv6=%s, dual_stack=%s, store=%r, '
                 'functions=%s, fallback=%r, device_id=%s, request_timeout=%s, idle_timeout=%s, max_connections=%s, '
                 'max_connections_per_host=%s, evict_idle=%s, ipv6_host_prefix=%d, read_only=%s, allowed_hosts=%s)')
        r_str %= (self.host, self.port, self.no_block, self.ipv6, self.dual_stack, self._stores.get(None, self.stores),
                  sorted(self.functions), self.fallback, self.device_id, self.request_timeout, self.idle_timeout,
                  self.max_connections, self.max_connections_per_host, self.evict_idle, self.ipv6_host_prefix,
                  self.read_only, None if self.allowed_hosts is None else list(self.allowed_hosts))
        return r_str

    def function(self, code: int) -> Callable[[FunctionHandler], FunctionHandler]:
        """Decorator to add (or replace) the handler of a function code::

            @server.function(0x41)
            def my_function(req: Request) -> bytes:
                return req.reply('>B', 42)

        A handler takes a Request and returns the response PDU (bytes, function code first). It raises a
        ModbusException (like IllegalDataAddress) for an exception response. Delete server.functions[code] to remove
        a function.
        """
        code = _validators.validate_function_code(code)

        def register(handler: FunctionHandler) -> FunctionHandler:
            if not callable(handler):
                raise TypeError('a function handler must be callable')
            self.functions[code] = handler
            return handler

        return register

    def _engine(self, session_data: session.SessionData) -> None:
        """Process a request: route it to its function handler, set the response PDU.

        :type session_data: SessionData
        """
        client = session_data.client
        request = session_data.request
        send_pdu = session_data.response.pdu
        func_code = request.pdu.func_code
        # the function codes are 1 to 127 (see function()): 0 is not a function, and a request can't have the exception
        # flag (bit 7) set (an exception response must fit in a byte); never given to a handler or to the fallback (a
        # gateway would relay it): answer "illegal function" with the same code (code | 0x80), the TCP session stays
        # synchronized
        if not 0x01 <= func_code <= 0x7F:
            logger.debug('Request with an invalid function code 0x%02X from %s', func_code, client)
            send_pdu.build_except(func_code & 0x7F, EXP_ILLEGAL_FUNCTION)
            return
        unit_id = request.mbap.unit_id
        routed = self._route(request.pdu.raw, unit_id, client)
        if isinstance(routed, int):
            send_pdu.build_except(func_code, routed)
            return
        handler, store = routed
        ctx = RequestContext(client=client, unit_id=unit_id, function_code=func_code)
        try:
            response = handler(Request(pdu=request.pdu.raw, ctx=ctx, store=store, device_id=self.device_id,
                                       client_connected=session_data.client_connected))
            send_pdu.raw = _checked_response(response, func_code)
        except ModbusException as e:
            exp_code = e.code
            if isinstance(exp_code, bool) or not isinstance(exp_code, int) or not 1 <= exp_code <= 0xFF:
                # a code changed after the checks of ModbusException (like e.code = 300): never sent, never a reason
                # to close the session
                self._handler_error_log.event('Invalid Modbus exception code: %(count)d error(s) (last: %(exp_code)r '
                                              'for function 0x%(func_code)02X from %(client)s)', exp_code=exp_code,
                                              func_code=func_code, client=client)
                exp_code = EXP_SLAVE_DEVICE_FAILURE
            logger.debug('Function 0x%02X from %s: exception 0x%02X (%s)', func_code, client, exp_code, e)
            send_pdu.build_except(func_code, exp_code)
        except PDUDecodeError as e:
            # request PDU too short or malformed: the TCP stream is still in sync, answer with "illegal data value"
            logger.debug('Malformed request for function 0x%02X: %s from %s', func_code, e, client)
            send_pdu.build_except(func_code, EXP_DATA_VALUE)
        except DataFormatError as e:
            # the response can't be encoded (like a value out of its field), the request itself was fine and the TCP
            # stream is still in sync: answer with "slave device failure" instead of closing the session
            # (an error of user code, like below: a client that triggers it in a loop can't flood the log)
            self._handler_error_log.event('Unable to encode the response of a request: %(count)d error(s) (last: '
                                          'function 0x%(func_code)02X from %(client)s: %(error)s)',
                                          func_code=func_code, client=client, error=e)
            send_pdu.build_except(func_code, EXP_SLAVE_DEVICE_FAILURE)
        except Error:
            # network error or other frame error: let the session handler close the connection
            raise
        except Exception:  # noqa: BLE001
            # unexpected error (like an exception raised by user code): log it and keep the session alive
            self._handler_error_log.event('Unexpected error during processing of a request: %(count)d error(s) '
                                          '(last: function 0x%(func_code)02X from %(client)s)',
                                          func_code=func_code, client=client, exc_info=True)
            send_pdu.build_except(func_code, EXP_SLAVE_DEVICE_FAILURE)

    def _route(self, pdu: bytes, unit_id: int, client: session.ClientInfo) -> tuple[FunctionHandler, DataStore] | int:
        """Return the handler and the store of a request, or the exception code to answer."""
        func_code = pdu[0]
        # read-only server: a function that writes data is not available, and the fallback only gets the read
        # functions (it may relay any function: 0x08 diagnostics, a private function... can write)
        if self.read_only:
            relayed = func_code not in self.functions
            is_read = func_code in READ_FUNCTION_CODES and (func_code != ENCAPSULATED_INTERFACE_TRANSPORT
                                                            or pdu[1:2] == bytes([MEI_TYPE_READ_DEVICE_ID]))
            if func_code in WRITE_FUNCTION_CODES or (relayed and not is_read):
                logger.debug('Function 0x%02X refused (read-only mode) from %s', func_code, client)
                return EXP_ILLEGAL_FUNCTION
        # the store of the unit id
        store = self._stores.get(unit_id, self._stores.get(None))
        if store is None:
            logger.debug('Request for the unknown unit id %d from %s', unit_id, client)
            return EXP_GATEWAY_PATH_UNAVAILABLE
        # the handler of the function code, or the fallback
        handler = self.functions.get(func_code, self.fallback)
        if handler is None:
            return EXP_ILLEGAL_FUNCTION
        return handler, store

    def _check_listen_settings(self) -> None:
        """host, ipv6 and dual_stack can be changed one by one after the constructor: checked together by start()."""
        try:
            if self.dual_stack and not self.ipv6:
                raise ValueError('dual_stack needs ipv6=True (an IPv4 socket only takes IPv4 clients)')
            _validators.check_host_ipv6(self.host, self.ipv6)
            _validators.check_dual_stack_host(self.host, self.dual_stack)
        except ValueError as e:
            raise NetworkError(str(e)) from e

    def start(self) -> tuple[str, int]:
        """Start the server.

        This function will block (or not if no_block flag is set).
        With port=0, the port chosen by the OS is available through the returned tuple.

        If stop() is called during the start (by a signal handler), the server is stopped as soon as it is started:
        start() returns normally, and is_running is False.

        :return: A tuple containing the bound host string and port integer.
        :rtype: Tuple[str, int]
        :raises NetworkError: if the server is already running, or can't listen (port already in use, bad host...)
        """
        # before anything else: a stop() called from here on is seen at the end
        stop_token = self._stop_token
        with self._start_stop_lock:
            # do nothing if server is already running
            if self.is_running:
                raise NetworkError('server is already running')
            # init TCP server
            # always need a fresh instance since server_close() destroys the underlying socket file descriptor
            tcp_server: CustomThreadingTCPServer | None = None
            self._check_listen_settings()
            try:
                # IPv4 or IPv6: handled by the server class, the socket is created in its constructor
                tcp_server = self.CustomThreadingTCPServer((self.host, self.port), self.ModbusRequestHandler,
                                                           bind_and_activate=False, ipv6=self.ipv6,
                                                           dual_stack=self.ipv6 and self.dual_stack)
                # pass some things shared with server threads (access via self.server in ModbusRequestHandler.handle())
                tcp_server.engine = self._engine
                # (under the start/stop lock: a setter can't change one of them between this copy and the publication
                # of tcp_server in self._tcp_server below, from where the setters update it)
                tcp_server.request_timeout = self.request_timeout
                tcp_server.idle_timeout = self.idle_timeout
                tcp_server.max_connections = self.max_connections
                tcp_server.max_connections_per_host = self.max_connections_per_host
                tcp_server.evict_idle = self.evict_idle
                tcp_server.ipv6_host_prefix = self.ipv6_host_prefix
                tcp_server.allowed_networks = self._allowed_networks
                # set socket options
                tcp_server.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                # bind and activate
                tcp_server.server_bind()
                tcp_server.server_activate()
            except BaseException as e:
                # don't keep the listening socket open after a failed start (OSError, or any other error, like a
                # KeyboardInterrupt)
                if tcp_server is not None:
                    tcp_server.server_close()
                if isinstance(e, OSError):
                    raise NetworkError(_validators.listen_error_text(self.host, self.port, e)) from e
                raise
            logger.info('Listening on %s:%d', *tcp_server.server_address[:2])
            if self._allowed_networks == ():
                logger.warning('allowed_hosts is an empty list: every connection will be refused')
            srv_thread = self._start_thread(tcp_server)
            # stop() was called during the start (see stop()): the thread runs now, the server can be stopped
            if self._stop_token is not stop_token:
                self.stop()
        # block here if we are not in no_block mode
        if not self.no_block:
            srv_thread.join()
        # return current bindings to client
        host, port = tcp_server.server_address[:2]
        return str(host), int(port)

    def _start_thread(self, tcp_server: CustomThreadingTCPServer) -> Thread:
        """Start the request processing service (under the start/stop lock)."""
        # taken once, by the server thread when it runs or by this one if the start fails: a Ctrl-C in Thread.start()
        # can come before or after the thread runs, and nothing else tells it for sure
        claim = Lock()
        srv_thread = Thread(target=self._serve, args=(tcp_server, claim), daemon=True)
        try:
            self._tcp_server = tcp_server
            self._srv_thread = srv_thread
            srv_thread.start()
        except BaseException:
            if claim.acquire(blocking=False):
                # unable to start the thread, or a KeyboardInterrupt before it runs (it then ends at once)
                tcp_server.server_close()
            else:
                # a KeyboardInterrupt while the thread already runs: it closes the socket itself at its end (closed
                # here, its loop would never end and take a whole core)
                tcp_server.shutdown()
                srv_thread.join()
            self._tcp_server = None
            self._srv_thread = None
            raise
        return srv_thread

    def wait(self, timeout: float | None = None) -> None:
        """Wait for the server thread to finish (useful in non-blocking mode)."""
        srv_thread = self._srv_thread
        if srv_thread is not None:
            srv_thread.join(timeout=timeout)

    def stop(self) -> None:
        """Stop the server.

        The requests being processed end first: once stop() returns, no client writes in the data store anymore. A
        request that takes more than 2 s (a slow function handler, or one that calls stop() itself) is not waited for:
        a warning is logged, and it can still write after stop().

        It can be called from a signal handler. If the signal interrupts start(), stop() returns at once, and start()
        stops the server as soon as it is started (after the name resolution of host, which can't be interrupted).
        """
        # first, for the start() that this call may interrupt
        self._stop_token = object()
        with self._start_stop_lock:
            tcp_server = self._tcp_server
            srv_thread = self._srv_thread
            if tcp_server is not None and (srv_thread is None or srv_thread.ident is None):
                # start() is interrupted before its server thread runs (this lock is reentrant): a shutdown() would wait
                # for this thread forever, start() does it
                return
            # send a shutdown request to TCP server (tell the serve_forever() loop to stop and wait until it does)
            if tcp_server is not None:
                tcp_server.shutdown()
            # wait for the server thread: a start() right after stop() must find a clean state
            if srv_thread is not None and srv_thread is not current_thread():
                srv_thread.join()
            self._srv_thread = None
            self._tcp_server = None

    def _serve(self, tcp_server: CustomThreadingTCPServer, claim: Lock) -> None:
        # start() has failed before this thread runs: the socket is closed
        if not claim.acquire(blocking=False):
            return
        # the server is given as argument: self._tcp_server may be reset by a concurrent stop() at any time
        try:
            tcp_server.serve_forever(poll_interval=self._SERVE_POLL_INTERVAL)
        finally:
            tcp_server.server_close()
            # actively shutdown every session, then wait for the requests being processed (they write in the store)
            busy = tcp_server.close_sessions(self._STOP_TIMEOUT)
            if busy:
                logger.warning('Server stopped with %d request(s) still processed after %g s', busy, self._STOP_TIMEOUT)
            # the events counted by the rate limited logs, not logged yet (refused connections, handler errors)
            flush_log_throttles(tcp_server)
            self._handler_error_log.flush()


# min size of a response PDU: the function code and at least one byte (data, or the code of an exception), like
# every response of the Modbus specification; a client refuses a shorter one (the PDU of a request can be 1 byte)
MIN_RESPONSE_PDU_SIZE = 2


def _checked_response(response: object, func_code: int) -> bytes:
    """The response PDU of a handler: bytes of 2 to MAX_PDU_SIZE (253) bytes, the function code of the request first
    (or this code with the exception flag, 0x80, then the exception code and nothing else).

    A response that a client would refuse (like req.reply() without field: the function code alone) is never sent.

    :raises DataFormatError: for another response (the client gets a "slave device failure")
    """
    if not isinstance(response, (bytes, bytearray)):
        raise DataFormatError(f'the handler returned {type(response).__name__}, bytes expected')
    if not MIN_RESPONSE_PDU_SIZE <= len(response) <= MAX_PDU_SIZE:
        raise DataFormatError(f'the handler returned a PDU of {len(response)} byte(s) (from {MIN_RESPONSE_PDU_SIZE} '
                              f'to {MAX_PDU_SIZE}: the function code, then the data)')
    if response[0] & 0x7F != func_code:
        raise DataFormatError(f'the handler returned a PDU of function 0x{response[0]:02X} for a request of function '
                              f'0x{func_code:02X}')
    if response[0] & 0x80 and len(response) != 2:
        raise DataFormatError(f'the handler returned an exception PDU of {len(response)} bytes (2 expected: the '
                              'function code + 0x80, then the exception code)')
    return bytes(response)
