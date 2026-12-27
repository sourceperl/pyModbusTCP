""" pyModbusTCP server: session containers (client info and the data of the current request of a session). """

from __future__ import annotations

import ipaddress
from collections.abc import Callable

from ._common import client_ip
from .frames import Frame


class ClientInfo:
    """The client of a request: its IP address and TCP port (the client of a RequestContext).

    :param address: IP address of the client: an IPv4 client of a dual-stack IPv6 server (::ffff:a.b.c.d) is given
        in its IPv4 form ('192.168.1.10'), a link-local IPv6 client with its zone id ('fe80::1%eth0')
    :param port: TCP port of the client

    For an access rule, compare ip (an ipaddress object) rather than the text of address: an IP address has several
    texts ('2001:DB8:0::1' and '2001:db8::1' are the same address, not the same str), and a network is tested with
    ``in`` (``ctx.client.ip in ipaddress.ip_network('192.168.1.0/24')``).
    """

    def __init__(self, address: str = '', port: int = 0) -> None:
        self.address = address
        self.port = port

    @property
    def ip(self) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
        """The IP address of the client as an ipaddress object, as the filters of the server see it (allowed_hosts,
        AccessControl): an IPv4 client of a dual-stack server is an IPv4Address, the zone id of a link-local address
        is dropped (an IP network can't tell the interface of a client). None if address is not an IP address."""
        return client_ip((self.address,))

    def __repr__(self) -> str:
        return f'ClientInfo(address={self.address!r}, port={self.port!r})'


def always_connected() -> bool:
    """The client_connected() of a Request built without a TCP session (a direct call of a handler, a test)."""
    return True


class SessionData:
    """ Container class for server session data. """

    def __init__(self) -> None:
        self.client = ClientInfo()
        # is the TCP connection of the client still open? Set by the handler of the session (see Request)
        self.client_connected: Callable[[], bool] = always_connected
        self.request = Frame()
        self.response = Frame()

    def new_request(self) -> None:
        self.request = Frame()
        self.response = Frame()

    def set_response_mbap(self) -> None:
        self.response.mbap.transaction_id = self.request.mbap.transaction_id
        self.response.mbap.protocol_id = self.request.mbap.protocol_id
        self.response.mbap.unit_id = self.request.mbap.unit_id
