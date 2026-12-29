""" pyModbusTCP server: shared internals (loggers, type aliases, client host key, log throttle). """

from __future__ import annotations

import ipaddress
import logging
import sys
import time
from threading import Lock, Timer, current_thread
from types import TracebackType
from typing import Any

# all the server modules log under the historical name "pyModbusTCP.server" (used by applications to tune it)
logger = logging.getLogger('pyModbusTCP.server')
# the frames received and sent only (DEBUG): a child, its level can be set apart from the other messages
frames_logger = logging.getLogger('pyModbusTCP.server.frames')

# an IPv4 or IPv6 network (an address is a network with a full prefix)
_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

# an IPv6 client is counted by /64 network by default: a host usually gets a whole /64 (SLAAC, temporary addresses),
# so one address per connection is easy; 128 (by address) only fits a network where a host can't choose its addresses
HOST_IPV6_PREFIX = 64


def client_ip(client_address: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Return the IP address of a client (from a socket address tuple), None if it can't be decoded.

    The zone id of a link-local IPv6 address (like "fe80::1%eth0") is dropped, and an IPv4 client on a dual-stack
    IPv6 socket (IPv4-mapped address ::ffff:a.b.c.d) is returned as an IPv4 address.
    """
    try:
        ip = ipaddress.ip_address(str(client_address[0]).split('%')[0])
    except (ValueError, IndexError, TypeError):
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def client_address_text(address: Any) -> str:
    """The address of a client as the application sees it (ClientInfo.address): an IPv4 client of a dual-stack IPv6
    socket (::ffff:a.b.c.d) in its IPv4 form, any other address as the socket gives it (an IPv6 address, a link-local
    one with its zone id: "fe80::1%eth0").

    The filters of the server (allowed_hosts, AccessControl, host_key()) see the client the same way (client_ip()): a
    rule of the application written with the IPv4 address of a client (a Guard, a handler, a listener) matches it on a
    dual-stack server too.
    """
    text = str(address)
    try:
        ip = ipaddress.IPv6Address(text)
    except ValueError:
        return text
    return text if ip.ipv4_mapped is None else str(ip.ipv4_mapped)


def is_wildcard_address(address: str) -> bool:
    """Return True for the wildcard address of bind() (every interface): 0.0.0.0, ::, and ::ffff:0.0.0.0, the IPv4
    wildcard on a dual-stack IPv6 socket (every IPv4 interface on Linux).

    The IPv4-mapped form is tested as IPv4 here (see client_ip()): IPv6Address.is_unspecified is False for it in some
    Python releases (3.12.0 to 3.12.3 for example), True in the others.
    """
    ip = client_ip((address,))
    return ip is not None and ip.is_unspecified


def host_key(client_address: Any, ipv6_prefix: int = HOST_IPV6_PREFIX) -> str:
    """Return the key used to count the connections (or requests) of a client host.

    An IPv4 client is counted by address, an IPv6 client by network of ipv6_prefix bits (/64 by default, see
    HOST_IPV6_PREFIX; 128: by address).
    """
    ip = client_ip(client_address)
    if ip is None:
        return str(client_address[0]) if isinstance(client_address, (tuple, list)) and client_address else '?'
    if isinstance(ip, ipaddress.IPv6Address):
        return str(ipaddress.IPv6Network((ip, ipv6_prefix), strict=False))
    return str(ip)


# the exception of an event, as sys.exc_info() gives it in an except block
_ExcInfo = tuple[type[BaseException], BaseException, TracebackType | None]


class LogThrottle:
    """Log a repeated event at most once per interval, with the number of events since the last message.

    The first event is logged at once. The next ones of the interval are counted, and logged in one message at its end
    by a timer (with the fields of the last one), even if no other event follows: the log always has the whole count of
    a burst. flush() logs the count at once: call it when the owner stops (the timer is a daemon thread). If no thread
    can be started (resources exhausted), event() never fails: the count waits for the next message.

    msg is a %-style logging message with named fields only: %(count)d for the number of events, a keyword argument of
    event() for each other one, like event('%(count)d connection(s) rejected (last from %(host)s)', host=host). It is
    formatted lazily, by logging. Thread-safe.

    With exc_info=True (in an except block), each message has the traceback of the last event: a client that triggers
    the same error in a loop can't fill the disk, and the log still shows the last error of each interval. The
    exception of the last event is kept until its message (one per LogThrottle, an interval at most).
    """

    def __init__(self, log: logging.Logger, level: int = logging.WARNING, interval: float = 10.0) -> None:
        self.log = log
        self.level = level
        self.interval = interval
        self._count = 0
        # message, fields and exception (exc_info) of the last event
        self._last: tuple[str, dict[str, Any], _ExcInfo | None] = ('', {}, None)
        # monotonic time from which an event is logged at once (the end of the interval of the last message)
        self._next_time = 0.0
        self._timer: Timer | None = None
        self._lock = Lock()

    def event(self, msg: str, *, exc_info: bool = False, **fields: Any) -> None:
        """Count an event: log it at once if the interval of the last message is over, else at its end.

        :param msg: %-style logging message with named fields: %(count)d for the number of events since the last
            message, the other ones from fields
        :param exc_info: add the traceback of the current exception (in an except block) to the message
        :param fields: the values of the other fields of msg
        :raises TypeError: if a field is named count (the number of events)
        """
        if 'count' in fields:
            raise TypeError("'count' is the number of events of a LogThrottle, not a field of event()")
        with self._lock:
            self._count += 1
            exc = sys.exc_info() if exc_info else None
            self._last = (msg, fields, exc if exc is not None and exc[0] is not None else None)
            delay = self._next_time - time.monotonic()
            if delay > 0:
                # one timer per interval: a flood of events never starts more than one thread
                if self._timer is None:
                    timer = Timer(delay, self.flush)
                    timer.daemon = True
                    try:
                        timer.start()
                    except RuntimeError:
                        # no thread left (resources exhausted): never an error for the caller (like a server that
                        # refuses a connection), the count waits for the next message or flush()
                        pass
                    else:
                        self._timer = timer
                return
        self.flush()

    def flush(self) -> None:
        """Log the events counted and not logged yet, at once (nothing if there is none)."""
        with self._lock:
            timer, self._timer = self._timer, None
            count, self._count = self._count, 0
            msg, fields, exc = self._last
            # the exception is not kept after its message (its traceback holds the frames of the error)
            self._last = (msg, fields, None)
            if count:
                self._next_time = time.monotonic() + self.interval
        if timer is not None and timer is not current_thread():
            timer.cancel()
        if count:
            # a mapping as the only argument: logging formats msg % mapping (named fields), lazily
            self.log.log(self.level, msg, {'count': count, **fields}, exc_info=exc)


def flush_log_throttles(owner: object) -> None:
    """Flush every LogThrottle attribute of owner (a server, a gateway worker): when it stops, the log gets the count
    of the last events, not yet logged."""
    for value in list(vars(owner).values()):
        if isinstance(value, LogThrottle):
            value.flush()
