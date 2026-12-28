#!/usr/bin/env python3

"""
Modbus TCP fuzzer: sends random/malformed frames to stress-test a Modbus server.
Useful for finding crashes, hangs, or unexpected behavior in Modbus implementations.

Only for a test server: the random requests write random values.

    tools/server_fuzzing.py -p 5020                 # until Ctrl-C
    tools/server_fuzzing.py -p 5020 -n 5000 -s 42   # 5000 frames, always the same ones (CI, or to replay a failure)

The server is checked at the start, at the end, every CHECK_INTERVAL frames, and at once if it refuses a connection or
stays silent for SILENT_FRAMES frames: it must answer a valid request on a new connection. If it doesn't, the last
frames sent are logged.

Exit status: 0 the server still answers at the end (or Ctrl-C), 1 it doesn't answer (crash, hang, unreachable),
2 invalid argument.
"""

import argparse
import logging
import random
import socket
import sys
import time
from collections import deque
from dataclasses import dataclass

logger = logging.getLogger('server_fuzzing')

# size of the MBAP header: transaction id (2 bytes), protocol id (2 bytes, 0 for Modbus), length (2 bytes, the size of
# unit id + PDU), unit id (1 byte)
MBAP_SIZE = 7
# frames between two checks of the server
CHECK_INTERVAL = 500
# time between two messages of progress (seconds)
PROGRESS_INTERVAL = 10.0
# frames without any reaction of the server (a response, or the connection closed) before a check
SILENT_FRAMES = 5
# the last frames, logged if the server doesn't answer anymore (more than SILENT_FRAMES: with the one that stopped it)
LAST_FRAMES = 10
# a check of the server that fails is done again: a busy server can refuse one connection
CHECK_TRIES = 3
CHECK_RETRY_DELAY = 0.5
# max number of bytes shown for a frame in the verbose log
DISPLAY_LIMIT = 30


class ServerDown(Exception):
    """The server doesn't answer a valid request anymore."""


@dataclass
class FuzzerConfig:
    """Configuration for the fuzzer (see the options of the command line)."""
    host: str
    port: int
    min_frame_size: int = MBAP_SIZE
    max_frame_size: int = 260
    socket_timeout: float = 0.1
    check_timeout: float = 5.0
    bad_mbap: float = 0.1
    # None: no limit
    count: int | None = None
    seed: int = 0


def format_frame(frame: bytes, limit: int | None = None) -> str:
    """
    Format bytes frame as hex string with MBAP header highlighted.

    Example: "[00-01-00-00-00-05-01] 03-00-01-00-02"
    Returns: "[00-01-00-00-00-05-01] 03-00-01-00-02..." (if truncated)
    """
    shown = frame[:limit]
    if len(shown) >= MBAP_SIZE:
        result = f'[{shown[:MBAP_SIZE].hex("-").upper()}] {shown[MBAP_SIZE:].hex("-").upper()}'.strip()
    else:
        result = shown.hex('-').upper()
    return f'{result}...' if len(shown) < len(frame) else result


def generate_frame(config: FuzzerConfig, rng: random.Random) -> bytes:
    """Generate a random (probably malformed) Modbus TCP frame.

    Its MBAP header is valid, so that the server reads the random PDU, except for a part of the frames (bad_mbap): a
    wrong protocol id, or a length that is not the one of the frame (random, or a few bytes more or less).
    """
    frame = bytearray(rng.randbytes(rng.randint(config.min_frame_size, config.max_frame_size)))
    if len(frame) < MBAP_SIZE:
        return bytes(frame)
    protocol_id, length = 0, len(frame) - 6
    if rng.random() < config.bad_mbap:
        kind = rng.choice(('protocol', 'random length', 'near length'))
        if kind == 'protocol':
            protocol_id = rng.randint(1, 0xFFFF)
        elif kind == 'random length':
            length = rng.randint(0, 0xFFFF)
        else:
            length = max(0, length + rng.choice((-2, -1, 1, 2)))
    frame[2:4] = protocol_id.to_bytes(2, 'big')
    frame[4:6] = length.to_bytes(2, 'big')
    return bytes(frame)


def connect(config: FuzzerConfig, timeout: float) -> socket.socket:
    """Open a TCP connection to the server (IPv4 or IPv6).

    :raises OSError: if it fails
    """
    sock = socket.create_connection((config.host, config.port), timeout=timeout)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return sock


def server_answers(config: FuzzerConfig) -> bool:
    """Send a valid request (read holding register 0, unit id 1) on a new connection: True for a response to it, even an
    exception. A connection that opens is not enough: the system accepts it for a server that hangs.
    """
    request = bytes.fromhex('46550000000601' '0300000001')
    try:
        with connect(config, config.check_timeout) as sock:
            sock.sendall(request)
            response = b''
            # up to the function code
            while len(response) < MBAP_SIZE + 1:
                chunk = sock.recv(MBAP_SIZE + 1 - len(response))
                if not chunk:
                    return False
                response += chunk
    except OSError as e:
        logger.debug('check of the server: %r', e)
        return False
    return response[:4] == request[:4] and response[7] & 0x7F == request[7]


def check_server(config: FuzzerConfig) -> None:
    """Check that the server answers a valid request.

    :raises ServerDown: if it doesn't, CHECK_TRIES times
    """
    for attempt in range(CHECK_TRIES):
        if attempt:
            time.sleep(CHECK_RETRY_DELAY)
        if server_answers(config):
            return
    raise ServerDown


class Fuzzer:
    """Sends the frames, on a connection opened again each time the server closes it."""

    def __init__(self, config: FuzzerConfig) -> None:
        self.config = config
        # frames sent, connections opened, and the last frames
        self.sent = 0
        self.connections = 0
        self.last_frames: deque[bytes] = deque(maxlen=LAST_FRAMES)
        self._rng = random.Random(config.seed)
        self._sock: socket.socket | None = None
        # frames without any reaction of the server since the last one
        self._silent = 0

    def run(self) -> None:
        """Send the frames (config.count, or until Ctrl-C) and check the server.

        :raises ServerDown: if the server doesn't answer a valid request
        """
        check_server(self.config)
        next_progress = time.monotonic() + PROGRESS_INTERVAL
        try:
            while self.config.count is None or self.sent < self.config.count:
                self._connect()
                self._send_frame(generate_frame(self.config, self._rng))
                if self._silent >= SILENT_FRAMES:
                    check_server(self.config)
                    self._silent = 0
                if self.sent % CHECK_INTERVAL == 0:
                    check_server(self.config)
                    if time.monotonic() >= next_progress:
                        next_progress = time.monotonic() + PROGRESS_INTERVAL
                        logger.info('%d frames sent, the server still answers', self.sent)
        finally:
            self._close()
        check_server(self.config)

    def _close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def _connect(self) -> None:
        """Open the connection, if the server has closed the last one.

        :raises ServerDown: if the server refuses it, and doesn't answer a valid request either
        """
        while self._sock is None:
            try:
                self._sock = connect(self.config, self.config.check_timeout)
            except OSError as e:
                logger.debug('connection refused: %r', e)
                check_server(self.config)
            else:
                self._sock.settimeout(self.config.socket_timeout)
                self.connections += 1

    def _send_frame(self, frame: bytes) -> None:
        """Send a frame and wait for a response (for socket_timeout at most: many frames have none)."""
        assert self._sock is not None
        self.sent += 1
        self._silent += 1
        self.last_frames.append(frame)
        logger.debug('[%8d] send: %s', self.sent, format_frame(frame, DISPLAY_LIMIT))
        try:
            self._sock.sendall(frame)
            response = self._sock.recv(1024)
        except TimeoutError:
            logger.debug('[%8d] recv: timeout (no response)', self.sent)
            return
        except OSError as e:
            # usual: the server closes the connection on a malformed frame (after a crash, the next one is refused)
            logger.debug('[%8d] connection lost: %r', self.sent, e)
            self._silent = 0
            self._close()
            return
        self._silent = 0
        if response:
            logger.debug('[%8d] recv: %s', self.sent, format_frame(response, DISPLAY_LIMIT))
        else:
            logger.debug('[%8d] server closed connection', self.sent)
            self._close()


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse and check the command-line arguments."""
    parser = argparse.ArgumentParser(description='Modbus TCP fuzzer: sends random/malformed frames to a Modbus server '
                                                 '(a test server only: they write random values)',
                                     epilog='Exit status: 0 the server still answers at the end, 1 it does not '
                                            '(crash, hang, unreachable), 2 invalid argument.')
    parser.add_argument('-H', '--host', default='127.0.0.1', help='Target host (default: 127.0.0.1)')
    parser.add_argument('-p', '--port', type=int, default=502, help='Target port (default: 502)')
    parser.add_argument('-n', '--count', type=int, default=None,
                        help='Number of frames to send (default: until Ctrl-C)')
    parser.add_argument('-s', '--seed', type=int, default=None,
                        help='Seed of the random frames, to send the same ones again (default: random, logged)')
    parser.add_argument('-m', '--min-size', type=int, default=MBAP_SIZE,
                        help='Minimum frame size in bytes (default: %(default)s)')
    parser.add_argument('-M', '--max-size', type=int, default=260,
                        help='Maximum frame size in bytes (default: %(default)s)')
    parser.add_argument('-b', '--bad-mbap', type=float, default=0.1,
                        help='Part of the frames with an invalid MBAP header, 0 to 1 (default: %(default)s)')
    parser.add_argument('-t', '--timeout', type=float, default=0.1,
                        help='Max wait for the response of a frame in seconds (default: %(default)s)')
    parser.add_argument('-c', '--check-timeout', type=float, default=5.0,
                        help='Max wait for the response of a valid request, when the server is checked, in seconds '
                             '(default: %(default)s)')
    parser.add_argument('-v', '--verbose', action='store_true', help='Log every frame')
    args = parser.parse_args(argv)
    for valid, message in (
            (1 <= args.port <= 65535, '--port must be between 1 and 65535'),
            (args.count is None or args.count >= 1, '--count must be at least 1'),
            (1 <= args.min_size <= args.max_size, '--min-size must be between 1 and --max-size'),
            (args.max_size <= 65535 + 6, '--max-size must be at most 65541 (the length field of the MBAP header)'),
            (0 <= args.bad_mbap <= 1, '--bad-mbap must be between 0 and 1'),
            (0 < args.timeout <= 3600 and 0 < args.check_timeout <= 3600,
             'a timeout must be greater than 0 and at most 3600 s')):
        if not valid:
            parser.error(message)
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format='%(asctime)s [%(levelname)-7s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
    seed = random.SystemRandom().getrandbits(32) if args.seed is None else args.seed
    fuzzer = Fuzzer(FuzzerConfig(host=args.host, port=args.port, min_frame_size=args.min_size,
                                 max_frame_size=args.max_size, socket_timeout=args.timeout,
                                 check_timeout=args.check_timeout, bad_mbap=args.bad_mbap, count=args.count, seed=seed))
    logger.info('Starting fuzzer against %s:%d (seed %d)', args.host, args.port, seed)
    try:
        fuzzer.run()
    except ServerDown:
        if not fuzzer.sent:
            logger.error('The server does not answer a valid request, before any frame: is it running?')
            return 1
        logger.error('The server does not answer a valid request anymore after %d frames (seed %d): crash or hang. '
                     'The last frames sent:', fuzzer.sent, seed)
        for frame in fuzzer.last_frames:
            logger.error('  %s', format_frame(frame))
        return 1
    except KeyboardInterrupt:
        logger.info('Fuzzing stopped by user')
    logger.info('Fuzzer stopped after %d frames on %d connection(s)', fuzzer.sent, fuzzer.connections)
    return 0


if __name__ == '__main__':
    sys.exit(main())
