""" pyModbusTCP server: TCP layer (threaded TCP server and per connection request handler). """

from __future__ import annotations

import errno
import ipaddress
import logging
import select
import socket
import sys
import time
from collections.abc import Callable
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Lock
from typing import Any, cast

from .._frame_log import frame_text
from ._common import (
    HOST_IPV6_PREFIX,
    LogThrottle,
    _IPNetwork,
    client_address_text,
    client_ip,
    frames_logger,
    host_key,
    is_wildcard_address,
    logger,
)
from .errors import Error, NetworkError
from .session import ClientInfo, SessionData


def ipv6_bind_address(server_address: Any) -> Any:
    """The address for the bind() of an IPv6 socket: with its scope id for a link-local one ("fe80::1%eth0").

    bind((host, port)) drops the zone id of host: a link-local address without its interface is EINVAL. getaddrinfo()
    gives the full address (host, port, flowinfo, scope id), the interface name translated to its index.

    :raises OSError: (socket.gaierror) for an unknown interface
    """
    host, port = server_address[0], server_address[1]
    if not isinstance(host, str) or '%' not in host:
        return server_address
    infos = socket.getaddrinfo(host, port, socket.AF_INET6, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST)
    return infos[0][4]


def named_host_address(server_address: Any, family: int) -> Any:
    """The address for the bind() of a host given by name ("localhost", "plc-gw.local"): resolved here, once, and
    never the wildcard address. An IP address (in its standard form, see the validation of ModbusServer.host) is
    returned as is.

    bind() would resolve the name itself, and listen on every interface for a name that resolves to 0.0.0.0, :: or
    ::ffff:0.0.0.0 (a hosts file, a DNS answer), while an empty host or "0" is refused: the result is checked, and the
    address checked is the one bound (resolved once).

    :raises OSError: (socket.gaierror) for an unknown name, or for a name that resolves to the wildcard address
    """
    host, port = server_address[0], server_address[1]
    if not isinstance(host, str):
        return server_address
    try:
        ipaddress.ip_address(host.partition('%')[0])
        return server_address
    except ValueError:
        pass
    sockaddr = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)[0][4]
    if is_wildcard_address(str(sockaddr[0])):
        raise OSError(f'host {host!r} resolves to the wildcard address {sockaddr[0]} (every interface): write it as an '
                      'IP address to listen on every interface')
    return sockaddr


def set_ipv6_only(sock: socket.socket, ipv6_only: bool) -> None:
    """Set IPV6_V6ONLY on an IPv6 socket, before its bind(): IPv6 clients only, or IPv4 clients too (dual stack).

    Always set, never left to the system: its default differs (off on Linux, where '::' would also take the IPv4
    clients unless net.ipv6.bindv6only=1; on on Windows and the BSDs), so the clients that reach a server listening on
    '::' would depend on the host. An IPv4 client of a dual-stack socket comes as an IPv4-mapped address
    (::ffff:a.b.c.d).

    :raises OSError: if the system can't do it (like a dual stack on a host without IPv4)
    """
    option = getattr(socket, 'IPV6_V6ONLY', None)
    if option is None:
        # a system without the option has no dual stack: an IPv6 socket only takes the IPv6 clients
        if not ipv6_only:
            raise OSError('dual stack not supported on this system (no IPV6_V6ONLY socket option)')
        return
    sock.setsockopt(socket.IPPROTO_IPV6, option, int(ipv6_only))


# accept() fails for lack of resources: no file descriptor left in the process (EMFILE) or the system (ENFILE), no
# buffer or memory (ENOBUFS, ENOMEM), and their Windows codes (WSAEMFILE, WSAENOBUFS)
_ACCEPT_RESOURCE_ERRNOS = frozenset(code for code in (
    getattr(errno, name, None) for name in ('EMFILE', 'ENFILE', 'ENOBUFS', 'ENOMEM', 'WSAEMFILE', 'WSAENOBUFS'))
    if code is not None)
# then the server thread waits this delay (in s) before the next accept(): 10 tries per second at most, the server
# accepts again as soon as resources are back
ACCEPT_RETRY_DELAY = 0.1


class CustomThreadingTCPServer(ThreadingTCPServer):
    """Threaded TCP server."""
    address_family = socket.AF_INET
    # SO_REUSEADDR: on POSIX systems, a restarted server can listen at once, even with connections of the previous
    # one still in TIME_WAIT (another socket can't bind a port in the LISTEN state). On Windows, it means something
    # else: it allows another socket to bind the port in use and take its connections (port hijacking), and opens the
    # port to the sockets of the other user accounts. So, on Windows, the port is reserved with SO_EXCLUSIVEADDRUSE
    # instead (see server_bind()).
    allow_reuse_address = sys.platform != 'win32'
    daemon_threads: bool = True
    # listen backlog: the socketserver default (5) makes a burst of simultaneous connections wait for a TCP SYN
    # retransmission (1 s or more) as soon as the accept loop is a bit late
    request_queue_size: int = 128
    # IPv6 socket: also accept the IPv4 clients (False: IPv6 clients only, on every system, see server_bind())
    dual_stack: bool = False
    # these 5 settings, allowed_networks and ipv6_host_prefix (a property, see below) are set by ModbusServer.start(),
    # then updated by its setters (see ModbusServer.__init__())
    max_connections: int | None = None
    # with max_connections reached, close the most idle session for a new client instead of refusing it
    evict_idle: bool = False
    max_connections_per_host: int | None = None
    idle_timeout: float | None = None
    request_timeout: float | None = None
    # whitelist of allowed client networks (None: every client is allowed), set by ModbusServer.start() and its
    # allowed_hosts setter
    allowed_networks: tuple[_IPNetwork, ...] | None = None
    engine: Callable[[SessionData], None]

    def __init__(self, *args: Any, ipv6: bool = False, dual_stack: bool = False, **kwargs: Any) -> None:
        # must be set before ThreadingTCPServer.__init__(), which creates the socket from it
        self.address_family = socket.AF_INET6 if ipv6 else socket.AF_INET
        self.dual_stack = dual_stack
        # active sessions (a session = a client TCP connection with its thread): socket -> client address
        self._active_sessions: dict[socket.socket, Any] = {}
        # number of active sessions of each client host (see host_key()), protected by the sessions lock
        self._host_sessions: dict[str, int] = {}
        # socket -> its host key, computed at its start (removed with the same key, even after a change of prefix)
        self._session_keys: dict[socket.socket, str] = {}
        # socket -> [time of its start, time of its last request (None: no request yet), True while a request is
        # processed and answered], the times from time.monotonic(): the session to close for a new client
        # (see _evict_idle_session())
        self._session_activity: dict[socket.socket, list[Any]] = {}
        # IPv6 clients are counted by network of this prefix length (see host_key())
        self._ipv6_host_prefix = HOST_IPV6_PREFIX
        self._sessions_lock = Lock()
        # True once the server stops (see close_sessions()): no other request is processed
        self._closing = False
        # refused connections: the first one is logged at once, then one message per 10 s at most (a connection
        # flood must not flood the log)
        self._denied_log = LogThrottle(logger)
        self._rejected_log = LogThrottle(logger)
        self._host_rejected_log = LogThrottle(logger)
        self._evicted_log = LogThrottle(logger)
        # errors of a connection (handle_error()), like a session thread that can't be started: with its traceback
        self._connection_error_log = LogThrottle(logger, level=logging.ERROR)
        # accept() without resources (no file descriptor left...): one message per 10 s at most
        self._accept_error_log = LogThrottle(logger, level=logging.ERROR)
        super().__init__(*args, **kwargs)

    def server_bind(self) -> None:
        # Windows: no other socket (of this process, of another one, of another user) can bind this port
        if sys.platform == 'win32':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        if self.address_family == socket.AF_INET6:
            set_ipv6_only(self.socket, not self.dual_stack)
            self.server_address = ipv6_bind_address(self.server_address)
        self.server_address = named_host_address(self.server_address, self.address_family)
        super().server_bind()

    @property
    def _sessions(self) -> int:
        """Number of active sessions."""
        return len(self._active_sessions)

    def active_sessions(self) -> list[tuple[socket.socket, Any]]:
        """Return a snapshot of the active sessions as a list of (socket, client address)."""
        with self._sessions_lock:
            return list(self._active_sessions.items())

    def shutdown_sessions(self) -> int:
        """Call shutdown() on the socket of every active session.

        Each session thread sees its connection closed on the next recv() and ends cleanly (see
        ModbusRequestHandler.handle()). Sessions are not removed here: their own thread does it when it ends.

        :return: number of sessions the shutdown was requested for
        """
        # snapshot: don't hold the lock while calling the sockets, session threads need it to end
        sessions = self.active_sessions()
        for sock, client_address in sessions:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError as e:
                # already closed or disconnected by the peer: nothing more to do
                logger.debug('Session shutdown for %r: %r', client_address, e)
        return len(sessions)

    def close_sessions(self, timeout: float) -> int:
        """End of the server: shut down every session, and wait for the end of the requests being processed.

        :param timeout: max time to wait (in s)
        :return: number of requests still processed after this time (0: nothing writes in the data store anymore)
        """
        with self._sessions_lock:
            self._closing = True
        self.shutdown_sessions()
        deadline = time.monotonic() + timeout
        while True:
            with self._sessions_lock:
                busy = sum(1 for activity in self._session_activity.values() if activity[2])
            if not busy or time.monotonic() >= deadline:
                return busy
            time.sleep(0.005)

    def shutdown_disallowed_sessions(self) -> int:
        """Call shutdown() on the sessions of the clients that the whitelist no longer allows (after a change of it).

        :return: number of sessions the shutdown was requested for
        """
        count = 0
        for sock, client_address in self.active_sessions():
            if self.is_allowed(client_address):
                continue
            count += 1
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError as e:
                logger.debug('Session shutdown for %r: %r', client_address, e)
        return count

    def is_allowed(self, client_address: Any) -> bool:
        """Return True if the client address is accepted by the allowed hosts whitelist (if any)."""
        # read once: the whitelist can be replaced at any time by another thread (ModbusServer.allowed_hosts setter)
        networks = self.allowed_networks
        if networks is None:
            return True
        # zone id dropped, an IPv4-mapped address (IPv4 client of a dual-stack socket) seen as IPv4
        ip = client_ip(client_address)
        if ip is None:
            return False
        return any(ip in network for network in networks)

    @property
    def ipv6_host_prefix(self) -> int:
        """IPv6 clients are counted as one host by network of this prefix length (see host_key())."""
        return self._ipv6_host_prefix

    @ipv6_host_prefix.setter
    def ipv6_host_prefix(self, value: int) -> None:
        # the active sessions are counted again with the new prefix (and their key updated, for their removal)
        with self._sessions_lock:
            self._ipv6_host_prefix = value
            self._host_sessions.clear()
            for request, client_address in self._active_sessions.items():
                key = host_key(client_address, value)
                self._session_keys[request] = key
                self._host_sessions[key] = self._host_sessions.get(key, 0) + 1

    def _add_session(self, request: Any, client_address: Any) -> bool:
        """Add a session, if the whitelist still allows its client.

        The whitelist is checked again here, with the sessions lock: verify_request() checked it before, but a new
        whitelist (ModbusServer.allowed_hosts setter) may have been set since then, and its
        shutdown_disallowed_sessions() could not see this session yet (it takes its snapshot with this lock). So
        either this check sees the new whitelist, or the session is in the snapshot and is shut down.

        :returns: False if the client is no longer allowed (no session added)
        """
        with self._sessions_lock:
            if not self.is_allowed(client_address):
                return False
            self._active_sessions[request] = client_address
            key = host_key(client_address, self._ipv6_host_prefix)
            self._session_keys[request] = key
            self._host_sessions[key] = self._host_sessions.get(key, 0) + 1
            self._session_activity[request] = [time.monotonic(), None, False]
            return True

    def _remove_session(self, request: Any) -> None:
        with self._sessions_lock:
            self._forget_session(request)

    def _forget_session(self, request: Any) -> None:
        """Remove a session from the counters (with the sessions lock): at its end, or when it's evicted."""
        if self._active_sessions.pop(request, None) is None:
            return
        self._session_activity.pop(request, None)
        key = self._session_keys.pop(request)
        remaining = self._host_sessions.get(key, 0) - 1
        if remaining > 0:
            self._host_sessions[key] = remaining
        else:
            self._host_sessions.pop(key, None)

    def request_started(self, request: Any) -> bool:
        """A session has received a whole request: it's processed and answered, the session can't be evicted.

        :returns: False if the session was evicted meanwhile (between the end of the receive and this call), its slot
            is given to a new client, or if the server stops: the request must not be processed (its response could
            never be sent)
        """
        with self._sessions_lock:
            activity = self._session_activity.get(request)
            if activity is None or self._closing:
                return False
            activity[1] = time.monotonic()
            activity[2] = True
            return True

    def request_ended(self, request: Any) -> None:
        """The response of the request is sent: the session waits for the next one, it can be evicted."""
        with self._sessions_lock:
            activity = self._session_activity.get(request)
            if activity is not None:
                activity[2] = False

    def _evict_idle_session(self) -> Any:
        """Close the most idle session for a new client: return its client address, None if every session is busy.

        The sessions that never sent a whole request first (the oldest one), then the one whose last request is the
        oldest; never a session that is processing or answering a request. A session waiting in the middle of a request
        (a stalled one) is idle: its partial request is dropped.
        """
        with self._sessions_lock:
            idle = [(activity[1] is not None, activity[1] if activity[1] is not None else activity[0], request)
                    for request, activity in self._session_activity.items() if not activity[2]]
            if not idle:
                return None
            _, _, victim = min(idle, key=lambda item: (item[0], item[1]))
            client_address = self._active_sessions.get(victim)
            # out of the counters at once: the slot is for the new client (the session thread ends on its own)
            self._forget_session(victim)
        try:
            victim.shutdown(socket.SHUT_RDWR)
        except OSError as e:
            logger.debug('Session shutdown for %r: %r', client_address, e)
        return client_address

    def _log_denied(self, client_address: Any) -> None:
        """Log a connection refused by the whitelist (once, then once per 10 s at most)."""
        self._denied_log.event('Connection refused, host not in allowed hosts: %(count)d connection(s) refused '
                               '(last from %(client)r)', client=client_address)

    def verify_request(self, request: Any, client_address: Any) -> bool:
        # called by the main server thread, the only one that add sessions (so these checks are safe: the
        # counters can only decrease meanwhile, when a session ends); the limits are read at each call, a change by
        # the ModbusServer setters applies to the next connection
        if not self.is_allowed(client_address):
            self._log_denied(client_address)
            return False
        # each limit read once: another thread may change it (even to None) at any time
        # the limit per host first: a host at its limit is refused, it never closes the sessions of the others
        max_per_host = self.max_connections_per_host
        if max_per_host is not None:
            with self._sessions_lock:
                key = host_key(client_address, self._ipv6_host_prefix)
                host_sessions = self._host_sessions.get(key, 0)
            if host_sessions >= max_per_host:
                self._host_rejected_log.event('Maximum number of connections per host reached: %(count)d '
                                              'connection(s) rejected (limit %(limit)d, last from %(host)s)',
                                              limit=max_per_host, host=key)
                return False
        max_connections = self.max_connections
        if max_connections is not None and self._sessions >= max_connections:
            # the most idle session makes room for the new client (connections held without requests can't keep
            # the others out), else the new client is refused
            evicted = self._evict_idle_session() if self.evict_idle else None
            if evicted is None:
                self._rejected_log.event('Maximum number of connections reached: %(count)d connection(s) rejected '
                                         '(limit %(limit)d, last from %(client)r)', limit=max_connections,
                                         client=client_address)
                return False
            self._evicted_log.event('Maximum number of connections reached: %(count)d idle session(s) closed for a '
                                    'new client (limit %(limit)d, last: %(evicted)r closed for %(client)r)',
                                    limit=max_connections, evicted=evicted, client=client_address)
        return True

    def get_request(self) -> tuple[socket.socket, Any]:
        try:
            return super().get_request()
        except OSError as e:
            if e.errno in _ACCEPT_RESOURCE_ERRNOS:
                # socketserver drops the error, the connection stays in the backlog: the listening socket is ready
                # again at once, the server thread would loop on accept() at 100 % of a core, without a log
                self._accept_error_log.event('Unable to accept a connection, no resources left (%(error)s): '
                                             '%(count)d error(s)', error=e.strerror or e)
                time.sleep(ACCEPT_RETRY_DELAY)
            raise

    def handle_error(self, request: Any, client_address: Any) -> None:
        # socketserver prints the traceback on stderr, out of the logs and without limit: logged instead, one message
        # per 10 s at most (a connection flood when no thread is left, "can't start new thread", can't flood it)
        self._connection_error_log.event('Error with a connection: %(count)d error(s) (last from %(client)r)',
                                         exc_info=True, client=client_address)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._add_session(request, client_address):
            # the whitelist changed since verify_request(): refused like there
            self._log_denied(client_address)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            # the session thread can't start: no session
            self._remove_session(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._remove_session(request)


def is_connected(sock: socket.socket) -> bool:
    """Return False if the peer has closed (FIN) or reset (RST) the connection of sock, without blocking.

    The bytes waiting on the socket (like a next request) are not read. They hide the end of the stream after them,
    except on Linux (POLLRDHUP). A peer that only closed its sending side is seen as closed: nothing can tell the
    difference. A peer lost without a FIN (cable unplugged...) is seen as connected.
    """
    try:
        # poll(): no limit on the fd value, select() only on Windows (no poll(), but no such limit either)
        if sys.platform == 'win32':
            readable = bool(select.select([sock], [], [], 0)[0])
        else:
            rdhup = getattr(select, 'POLLRDHUP', 0)
            poller = select.poll()
            poller.register(sock, select.POLLIN | rdhup)
            events = poller.poll(0)
            if any(event & rdhup for _, event in events):
                return False
            readable = bool(events)
        return not readable or sock.recv(1, socket.MSG_PEEK) != b''
    except (OSError, ValueError):
        return False


class ModbusRequestHandler(BaseRequestHandler):
    # default socket timeout (in s) on blocking operations
    _SOCKET_TIMEOUT: float = 1.0
    # deadline in effect at the end of the last _recv_all() call (see handle())
    _last_deadline: float | None = None

    @staticmethod
    def _log_frame(client: ClientInfo, frame: bytes, is_tx: bool) -> None:
        if frames_logger.isEnabledFor(logging.DEBUG):
            host = f'[{client.address}]' if ':' in client.address else client.address
            frames_logger.debug(f'({host}:{client.port}) {frame_text(frame, is_tx)}')

    def _send_all(self, data: bytes) -> None:
        try:
            self.request.sendall(data)
        except TimeoutError:
            # sendall() may have sent only a part of the frame, the TCP stream is now out of sync:
            # raise an error to close this session (see handle())
            raise NetworkError('timeout on send, close session')

    def _check_and_update_timeout(self, deadline: float | None, timeout_msg: str) -> bool:
        """Check the deadline (the system call that changes the socket timeout is only needed when it is near)."""
        sock_timeout_changed = False
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NetworkError(timeout_msg)
            if remaining < self._SOCKET_TIMEOUT:
                self.request.settimeout(remaining)
                sock_timeout_changed = True
        return sock_timeout_changed

    def _recv_chunk(self, size: int, data_len: int, deadline: float | None, timeout_msg: str,
                    request_timeout: float | None) -> tuple[bytes, float | None, str, bool]:
        sock_timeout_changed = self._check_and_update_timeout(deadline, timeout_msg)

        # recv all data or a chunk of it
        data_chunk = self.request.recv(size - data_len)

        # check data chunk
        if data_chunk:
            if data_len == 0 and request_timeout is not None:
                # the request is started, the idle wait is over
                deadline = time.monotonic() + request_timeout
                timeout_msg = 'request timeout'
            return data_chunk, deadline, timeout_msg, sock_timeout_changed
        else:
            raise NetworkError('recv return null')

    def _recv_all(self, size: int, deadline: float | None = None, timeout_msg: str = 'recv timeout',
                  request_timeout: float | None = None) -> bytes:
        """Receive size bytes (loop until all bytes are received).

        :param size: number of bytes to receive
        :param deadline: limit for the end of reception (a time.monotonic() value), None for no limit
        :param timeout_msg: message of the error raised if the deadline is reached
        :param request_timeout: if set, the deadline is replaced by "now + request_timeout" as soon as the first
            data is received (used to wait for a new request, without limit or with an idle deadline, then limit
            the time taken to receive it)
        :raises NetworkError: on deadline, or on connection closed (by the client, or by stop(): the sessions are
            shut down, their recv() returns an end of stream)
        """
        data = b''
        sock_timeout_changed = False
        try:
            while len(data) < size:
                try:
                    data_chunk, deadline, timeout_msg, timeout_changed = self._recv_chunk(
                        size, len(data), deadline, timeout_msg, request_timeout
                    )
                    if timeout_changed:
                        sock_timeout_changed = True
                    data += data_chunk
                except TimeoutError:
                    # socket timeout (at most _SOCKET_TIMEOUT): check the deadline again, then recv again
                    pass
        finally:
            # restore the default timeout used by the other socket operations
            if sock_timeout_changed:
                self.request.settimeout(self._SOCKET_TIMEOUT)
        # the deadline in effect at the end (with request_timeout: the end of the request that has started)
        self._last_deadline = deadline
        return data

    def setup(self) -> None:
        # a socket timeout of _SOCKET_TIMEOUT on blocking operations (like send/recv): a recv() without data returns
        # at least once per second, _recv_all() checks its deadline then (idle or request timeout); stop() ends a
        # session waiting in recv() by a shutdown of its socket
        self.request.settimeout(self._SOCKET_TIMEOUT)

    def handle(self) -> None:
        # try/except: end the thread of the session on an Error of the server (errors.Error, like a NetworkError) or an
        # OSError of its socket, which also closes the TCP session
        session_data = SessionData()
        session_data.client_connected = lambda: is_connected(self.request)
        # the server that created this handler (BaseRequestHandler.server is typed BaseServer)
        server = cast(CustomThreadingTCPServer, self.server)
        try:
            # update server info structure: an IPv4 client of a dual-stack socket in its IPv4 form, as the filters of
            # the server see it (see client_address_text())
            address, port = self.request.getpeername()[:2]
            session_data.client.address = client_address_text(address)
            session_data.client.port = port
            # debug message
            logger.debug('Accept new connection from %r', session_data.client)
            # main processing loop
            while True:
                # init session data for new request
                session_data.new_request()
                # receive mbap from client:
                # - wait for a new request, the session is closed after idle_timeout without data (if set)
                # - then the rest of the header must come in request_timeout (avoid a stalled request)
                idle_timeout = server.idle_timeout
                request_timeout = server.request_timeout
                idle_deadline = None if idle_timeout is None else time.monotonic() + idle_timeout
                mbap = self._recv_all(7, idle_deadline, 'idle timeout', request_timeout)
                try:
                    session_data.request.mbap.raw = mbap
                except Error:
                    # not a Modbus/TCP header: the session is closed, show what was received
                    self._log_frame(session_data.client, mbap, is_tx=False)
                    raise
                # receive pdu from client: the whole request (MBAP header and PDU) must come in request_timeout
                # from its first byte (a new delay for the PDU would let a client hold a session twice as long)
                req_deadline = None if request_timeout is None else self._last_deadline
                pdu = self._recv_all(session_data.request.mbap.length - 1, req_deadline, 'request timeout')
                self._log_frame(session_data.client, mbap + pdu, is_tx=False)
                session_data.request.pdu.raw = pdu
                # a whole request: the session is busy (never evicted) until its response is sent; a session evicted
                # just before (its socket is shut down) never processes it: a write executed without a response
                if not server.request_started(self.request):
                    raise NetworkError('session evicted for a new client or server stopped, request not processed')
                try:
                    # update response MBAP fields with request data
                    session_data.set_response_mbap()
                    # pass the current session data to request engine
                    server.engine(session_data)
                    # send the tx pdu with the last rx mbap (only length field change)
                    response = session_data.response.raw
                    self._send_all(response)
                    self._log_frame(session_data.client, response, is_tx=True)
                finally:
                    server.request_ended(self.request)
        except (Error, OSError) as e:
            # debug message
            logger.debug('Exception %r for %r', e, session_data.client)
            # on main loop except: exit from it and cleanly close the current socket
            self.request.close()
