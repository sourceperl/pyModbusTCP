"""Tests of the command line tools (pyModbusTCP.tools)."""

import argparse
import contextlib
import importlib
import io
import logging
import os
import queue
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Iterator
from types import FrameType
from typing import Any
from unittest import mock

import pytest

from pyModbusTCP.client import ModbusClient
from pyModbusTCP.constants import SUPPORTED_FUNCTION_CODES, VERSION
from pyModbusTCP.server import DeviceIdentification, MemoryStore, ModbusServer, Space
from pyModbusTCP.server._common import flush_log_throttles
from pyModbusTCP.tools import _entry
from pyModbusTCP.tools import client as cli_tool
from pyModbusTCP.tools._common import FunctionFilter, setup_logging
from pyModbusTCP.utils import crc16


def free_port() -> int:
    """Return a TCP port that is free right now on localhost."""
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port: int = sock.getsockname()[1]
        return port


@pytest.fixture
def server() -> Iterator[tuple[ModbusServer, int]]:
    """A Modbus/TCP server on localhost (port chosen by the OS), with a device identification."""
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True,
                       device_id=DeviceIdentification(vendor_name=b'ACME', product_code=b'X\x1b[31m'))
    _, port = srv.start()
    yield srv, port
    srv.stop()


def run_client(capsys: pytest.CaptureFixture[str], args: list[str]) -> tuple[int, str, str]:
    """Run mbtcp-client, return (exit status, stdout, stderr)."""
    try:
        status = cli_tool.main(args)
    except SystemExit as e:  # argparse errors
        status = int(e.code or 0)
    out, err = capsys.readouterr()
    return status, out, err


# --- mbtcp-client ---

def test_client_read_write_registers(server: tuple[ModbusServer, int], capsys: pytest.CaptureFixture[str]) -> None:
    _, port = server
    base = ['-H', '127.0.0.1', '-p', str(port)]
    assert run_client(capsys, base + ['write-registers', '10', '1', '0x1234', '-1'])[0] == 0
    status, out, _ = run_client(capsys, base + ['read-holding', '10', '-n', '3'])
    assert status == 0
    assert out.splitlines() == ['10 1', '11 4660', '12 65535']
    assert run_client(capsys, base + ['read-holding', '10', '-n', '3', '--hex'])[1].split() == \
        ['10', '0x0001', '11', '0x1234', '12', '0xFFFF']
    assert run_client(capsys, base + ['read-holding', '12', '--signed'])[1] == '12 -1\n'


def test_client_write_read(server: tuple[ModbusServer, int], capsys: pytest.CaptureFixture[str]) -> None:
    """write-read (function 0x17): write, then read the registers in one request."""
    import json
    srv, port = server
    base = ['-H', '127.0.0.1', '-p', str(port)]
    # default: read back the registers written
    status, out, _ = run_client(capsys, base + ['write-read', '10', '1', '0x1234', '-1'])
    assert status == 0
    assert out.splitlines() == ['10 1', '11 4660', '12 65535']
    assert srv.store.app.holding_registers.read(10, 3) == [1, 0x1234, 0xFFFF]
    # another read range, signed values
    assert run_client(capsys, base + ['fc23', '10', '5', '-r', '11', '-n', '3', '--signed'])[1].splitlines() == \
        ['11 4660', '12 -1', '13 0']
    # json: the values read, and the values written
    obj = json.loads(run_client(capsys, base + ['fc23', '20', '0x41', '-f', 'json', '--hex'])[1])
    assert obj['command'] == 'write-read' and obj['address'] == 20 and obj['values'] == ['0x0041']
    assert obj['written'] == {'address': 20, 'values': ['0x0041']}
    # table: the header gives both ranges, the "Written" column the values written
    out = run_client(capsys, base + ['write-read', '20', '1', '2', '-n', '3', '-f', 'table'])[1]
    assert '2 written @ 20..21' in out and '3 holding registers @ 20..22 read' in out
    rows = {line.split()[1]: line.split() for line in out.splitlines() if line[2:].strip()[:1].isdigit()}
    assert rows['20'][:5] == ['0', '20', '0x0014', '0x0001', '0x0001']
    assert rows['22'][:4] == ['2', '22', '0x0016', '0x0000'], 'no written value at 22'
    assert '!' not in out
    # a value read that differs from the value written (changed by the server in the request): marked "!"
    store = srv.store
    assert isinstance(store, MemoryStore)
    store.map(Space.HOLDING_REGISTERS, 30, 1, read=lambda address, count, ctx: [5],
              write=lambda address, values, ctx: None)
    out = run_client(capsys, base + ['write-read', '30', '1', '-f', 'table'])[1]
    assert [line[0] for line in out.splitlines() if '0x001E' in line] == ['!']
    assert '1 register read with another value than the one written' in out
    # errors: modbus exception (status 1), invalid parameters (status 2, with the usage of the command)
    srv.read_only = True
    status, _, err = run_client(capsys, base + ['write-read', '0', '1'])
    assert status == 1 and 'exception 0x01' in err
    for args, error in ((['0'] + ['1'] * 122, '1 to 121 registers'), (['0', '1', '-n', '126'], 'between 1 and 125'),
                        (['0', '70000'], 'value 70000 out of'), (['65535', '1', '2'], 'the write of 2 registers'),
                        (['0', '1', '-r', '65535', '-n', '2'], 'the read of 2 registers')):
        status, _, err = run_client(capsys, base + ['write-read'] + args)
        assert status == 2 and error in err and 'usage: mbtcp-client write-read' in err, args


def test_client_typed_values(server: tuple[ModbusServer, int], capsys: pytest.CaptureFixture[str]) -> None:
    """-T/--type and -B/--byte-order: values on several registers."""
    import json
    srv, port = server
    base = ['-H', '127.0.0.1', '-p', str(port)]
    regs = srv.store.app.holding_registers
    assert run_client(capsys, base + ['fc16', '10', '3.14', '-2.5', '-T', 'float32', '-B', 'CDAB'])[0] == 0
    assert regs.read(10, 4) == [0xF5C3, 0x4048, 0x0000, 0xC020]
    # -n counts the values; plain: the address of the first register of each value
    cmd = ['read-holding', '10', '-n', '2', '-T', 'float32', '-B', 'CDAB']
    assert run_client(capsys, base + cmd)[1] == '10 3.14\n12 -2.5\n'
    assert run_client(capsys, base + cmd + ['--hex'])[1] == '10 0x4048F5C3\n12 0xC0200000\n'
    lines = run_client(capsys, base + cmd + ['-f', 'csv'])[1].splitlines()
    assert [line.split(',')[1:] for line in lines[1:]] == [['10', '3.14'], ['12', '-2.5']]
    obj = json.loads(run_client(capsys, base + cmd + ['-f', 'json'])[1])
    assert (obj['type'], obj['byte_order'], obj['values']) == ('float32', 'CDAB', [3.14, -2.5])
    # table: the value, its bits (ABCD) and the registers as read
    out = run_client(capsys, base + cmd + ['-f', 'table'])[1]
    assert '2 float32 CDAB @ 10..13' in out
    assert ['0', '10', '0x000A', '3.14', '0x4048F5C3', 'F5C3', '4048'] in [line.split() for line in out.splitlines()]
    # -B alone: uint16, byte swapped
    assert run_client(capsys, base + ['read-holding', '11', '-B', 'BADC', '--hex'])[1] == '11 0x4840\n'
    # 64 bits, a negative value after "--" (it looks like an option)
    assert run_client(capsys, base + ['write-registers', '20', '-T', 'float64', '--', '-1e-3'])[0] == 0
    assert run_client(capsys, base + ['read-input', '20', '-T', 'float64'])[0] == 0  # input registers: empty
    assert run_client(capsys, base + ['read-holding', '20', '-T', 'float64'])[1] == '20 -0.001\n'
    # write-read: the values written and read back, NaN in json
    obj = json.loads(run_client(capsys, base + ['fc23', '30', 'nan', '1', '-T', 'float32', '-n', '3',
                                                '-f', 'json'])[1])
    assert obj['address'] == 30 and obj['values'] == ['nan', 1.0, 0.0]
    assert obj['written'] == {'address': 30, 'values': ['nan', 1.0]}
    out = run_client(capsys, base + ['fc23', '30', '7', '-T', 'int32', '-B', 'DCBA', '-f', 'table'])[1]
    assert '1 written @ 30..31' in out and '1 int32 DCBA @ 30..31 read' in out
    assert regs.read(30, 2) == [0x0700, 0x0000]  # 00 00 00 07 in the DCBA order
    # invalid parameters: exit status 2, with the usage of the command
    for args, error in ((['read-holding', '0', '-n', '63', '-T', 'float32'], 'between 1 and 62'),
                        (['read-holding', '0', '-T', 'int32', '--signed'], '--signed cannot be used'),
                        (['write-registers', '0', '1.5', '-T', 'int32'], "'1.5' is not an integer"),
                        (['write-registers', '0', '1e39', '-T', 'float32'], 'out of the float32 range'),
                        (['write-read', '0'] + ['1'] * 31 + ['-T', 'float64'],
                         '124 registers (31 values)'),
                        (['write-read', '0', '1', '-T', 'float64', '-n', '32'], 'between 1 and 31')):
        status, _, err = run_client(capsys, base + args)
        assert status == 2 and error in err and f'usage: mbtcp-client {args[0]}' in err, args


def test_client_coils(server: tuple[ModbusServer, int], capsys: pytest.CaptureFixture[str]) -> None:
    srv, port = server
    base = ['-H', '127.0.0.1', '-p', str(port)]
    assert run_client(capsys, base + ['write-coil', '5', 'on'])[0] == 0
    assert run_client(capsys, base + ['write-coils', '6', '1', 'off', 'true'])[0] == 0
    assert srv.store.app.coils.read(5, 4) == [True, True, False, True]
    assert run_client(capsys, base + ['read-coils', '5', '-n', '4'])[1].split() == \
        ['5', '1', '6', '1', '7', '0', '8', '1']
    # yes/no too, any case; the help and the error list every accepted word
    assert run_client(capsys, base + ['write-coils', '5', 'NO', 'Yes'])[0] == 0
    assert srv.store.app.coils.read(5, 2) == [False, True]
    status, _, err = run_client(capsys, base + ['write-coil', '0', 'maybe'])
    assert status == 2 and '1/0, on/off, true/false or yes/no' in err


def test_client_device_id_is_sanitized(server: tuple[ModbusServer, int], capsys: pytest.CaptureFixture[str]) -> None:
    _, port = server
    status, out, _ = run_client(capsys, ['-H', '127.0.0.1', '-p', str(port), 'read-device-id'])
    assert status == 0
    # a control char sent by the server (here an ANSI escape) is never printed as is on the terminal
    assert out.splitlines() == ['0x00 ACME', '0x01 X\\x1b[31m', '0x02 ']


@pytest.mark.parametrize('text, cell', [
    ('=HYPERLINK("http://x","y")', '\'=HYPERLINK("http://x","y")'), ("+cmd|' /C calc'!A0", "'+cmd|' /C calc'!A0"),
    ('-2+3', "'-2+3"), ('@SUM(A1)', "'@SUM(A1)"), ('\tx', "'\tx"), ('ACME', 'ACME'), ('A=1', 'A=1'), ('', ''),
])
def test_csv_text(text: str, cell: str) -> None:
    assert cli_tool.csv_text(text) == cell


def test_client_device_id_csv_no_formula(capsys: pytest.CaptureFixture[str]) -> None:
    """A read-device-id text is never a formula in the csv output (CWE-1236)."""
    import csv
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True,
                       device_id=DeviceIdentification(vendor_name=b'=HYPERLINK("http://evil","x")',
                                                      product_code=b'@SUM(1)', major_minor_revision=b'1.0'))
    _, port = srv.start()
    try:
        status, out, _ = run_client(capsys, ['-H', '127.0.0.1', '-p', str(port), 'fc43', '-f', 'csv'])
    finally:
        srv.stop()
    assert status == 0
    rows = list(csv.reader(io.StringIO(out)))
    assert rows[0] == ['id', 'name', 'value']
    assert [row[2] for row in rows[1:]] == ['\'=HYPERLINK("http://evil","x")', "'@SUM(1)", '1.0']


def test_client_errors(server: tuple[ModbusServer, int], capsys: pytest.CaptureFixture[str],
                       caplog: pytest.LogCaptureFixture) -> None:
    srv, port = server
    base = ['-H', '127.0.0.1', '-p', str(port)]
    # modbus exception: exit status 1
    srv.read_only = True
    status, _, err = run_client(capsys, base + ['write-register', '0', '1'])
    assert status == 1 and err == 'error: modbus exception: exception 0x01 (illegal function)\n'
    # invalid parameters: exit status 2
    assert run_client(capsys, base + ['read-holding', '0', '-n', '200'])[0] == 2
    assert run_client(capsys, base + ['write-register', '0', '70000'])[0] == 2
    assert run_client(capsys, base + ['write-coil', '0', 'maybe'])[0] == 2
    # nobody listening: exit status 1
    status, _, err = run_client(capsys, ['-H', '127.0.0.1', '-p', str(free_port()), '-t', '1', 'read-coils', '0'])
    assert status == 1 and err.startswith('error: connect error: ') and err.count('connect error') == 1


def test_client_ip_version(server: tuple[ModbusServer, int], capsys: pytest.CaptureFixture[str]) -> None:
    """-4/-6 like ping: the IP version of the connection; refused with an IP address of the other version."""
    _, port = server
    # -4 with a hostname: resolved in IPv4 only, reaches the IPv4 server
    status, out, _ = run_client(capsys, ['-4', '-H', 'localhost', '-p', str(port), 'fc03', '0', '-f', 'plain'])
    assert (status, out) == (0, '0 0\n')
    # an IP address of the other version, or both options: a clear message, exit status 2 (no connection)
    for args, message in ((['-4', '-H', '::1'], '-H ::1 is an IPv6 address: remove -4'),
                          (['-6', '-H', '127.0.0.1'], '-H 127.0.0.1 is an IPv4 address: remove -6'),
                          (['-4', '-6'], 'not allowed with argument')):
        status, _, err = run_client(capsys, args + ['-p', str(port), 'read-holding', '0'])
        assert status == 2 and message in err, (args, err)


@pytest.mark.parametrize('args, expected', [([], None), (['-4'], 4), (['--ipv6'], 6)])
def test_client_ip_version_reaches_the_client(args: list[str], expected: int | None,
                                              monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    """The option reaches ModbusClient(ip_version=...)."""
    seen: list[int | None] = []

    class RecordedClient(ModbusClient):
        def __init__(self, *a: Any, **kw: Any) -> None:
            seen.append(kw.get('ip_version'))
            super().__init__(*a, **kw)

    monkeypatch.setattr(cli_tool, 'ModbusClient', RecordedClient)
    run_client(capsys, args + ['-H', 'localhost', '-p', str(free_port()), '-t', '0.5', 'read-coils', '0'])
    assert seen == [expected]


def test_client_output_formats(server: tuple[ModbusServer, int], capsys: pytest.CaptureFixture[str]) -> None:
    import json
    srv, port = server
    srv.store.app.holding_registers.write(10, [1, 0xFFFE, 0x4142])
    base = ['-H', '127.0.0.1', '-p', str(port)]
    # auto: plain when the output is not a terminal (scripts get a stable output)
    assert run_client(capsys, base + ['read-holding', '10', '-n', '3'])[1] == '10 1\n11 65534\n12 16706\n'
    assert run_client(capsys, base + ['read-holding', '10', '-n', '3', '-f', 'plain'])[1] == \
        '10 1\n11 65534\n12 16706\n'
    # csv: a header, then "timestamp,address,value"
    lines = run_client(capsys, base + ['fc03', '10', '-n', '3', '-f', 'csv', '--signed'])[1].splitlines()
    assert lines[0] == 'timestamp,address,value'
    assert [line.split(',', 1)[1] for line in lines[1:]] == ['10,1', '11,-2', '12,16706']
    # json: one object per read
    obj = json.loads(run_client(capsys, base + ['read-holding', '10', '-n', '3', '-f', 'json', '--hex'])[1])
    assert obj['command'] == 'read-holding' and obj['address'] == 10
    assert obj['values'] == ['0x0001', '0xFFFE', '0x4142'] and obj['function'] == 3
    srv.store.app.coils.write(0, [True, False])
    obj = json.loads(run_client(capsys, base + ['read-coils', '0', '-n', '2', '-f', 'json'])[1])
    assert obj['values'] == [True, False]
    obj = json.loads(run_client(capsys, base + ['read-device-id', '-f', 'json'])[1])
    assert obj['objects'][0] == {'id': 0, 'name': 'VendorName', 'value': 'ACME'}
    assert obj['command'] == 'read-device-id' and obj['function'] == 43
    # the escape char sent by the server is escaped by json
    assert '\x1b' not in run_client(capsys, base + ['read-device-id', '-f', 'json'])[1]
    # writes: no output out of a terminal (like before)
    assert run_client(capsys, base + ['write-register', '0', '1']) == (0, '', '')


def test_client_function_codes(server: tuple[ModbusServer, int], capsys: pytest.CaptureFixture[str]) -> None:
    """Every function of the client has a command, its function code is a short name (fc3 or fc03)."""
    parser = cli_tool.build_parser()
    help_txt = parser.format_help()
    assert sorted(cli_tool.FUNCTION_CODES.values()) == sorted(SUPPORTED_FUNCTION_CODES)
    for name, code in cli_tool.FUNCTION_CODES.items():
        assert f'{name} ' in help_txt and f' fc{code} (0x{code:02X}' in help_txt
        values = ['0', '1'] if name.startswith('write-') else [] if code == 43 else ['0']
        for command in (name, f'fc{code}', f'fc{code:02d}'):
            assert parser.parse_args([command] + values).command == name
    # the output gives the full name and the code, whatever the name typed
    base = ['-H', '127.0.0.1', '-p', str(server[1])]
    status, out, _ = run_client(capsys, base + ['fc3', '0', '-f', 'table'])
    assert status == 0 and out.startswith('read-holding (FC 03) ')
    # an unknown command: a short error
    for command in ('3', 'fc99', 'read-inputs'):
        status, _, err = run_client(capsys, base + [command, '0'])
        assert status == 2 and f"invalid choice: '{command}'" in err and 'like fc3' in err and 'choose from' not in err


def test_client_table(server: tuple[ModbusServer, int], capsys: pytest.CaptureFixture[str]) -> None:
    srv, port = server
    srv.store.app.holding_registers.write(10, [0x4142, 0xFFFF])
    base = ['-H', '127.0.0.1', '-p', str(port)]
    status, out, _ = run_client(capsys, base + ['read-holding', '10', '-n', '2', '-f', 'table'])
    assert status == 0
    # no colors out of a terminal
    assert '\x1b' not in out
    assert 'read-holding' in out and '2 holding registers @ 10..11' in out
    rows = {line.split()[1]: line.split() for line in out.splitlines()[4:]}
    assert rows['10'] == ['0', '10', '0x000A', '0x4142', '16706', '16706', '0100', '0001', '0100', '0010', 'AB']
    assert rows['11'][:6] == ['1', '11', '0x000B', '0xFFFF', '65535', '-1']
    # bits: a grid of 10 per row
    srv.store.app.coils.write(100, [True] * 12)
    out = run_client(capsys, base + ['read-coils', '100', '-n', '12', '-f', 'table'])[1]
    assert '12 on, 0 off' in out
    assert [line.split()[:3] for line in out.splitlines() if ' 0x00' in line] == \
        [['0', '100', '0x0064'], ['10', '110', '0x006E']]
    # device identification: names of the standard objects, control chars escaped
    out = run_client(capsys, base + ['read-device-id', '-f', 'table'])[1]
    assert 'VendorName' in out and 'ProductCode' in out and 'X\\x1b[31m' in out


def test_client_table_highlights_changes() -> None:
    """With -i, the values changed since the previous read are marked (a "*" without colors)."""
    import argparse

    args = argparse.Namespace(host='localhost', port=502, unit_id=1, command='read-holding', address=0,
                              number=2, interval=1.0, debug=False, format='table', no_color=True, hex=False,
                              signed=False)
    stream = io.StringIO()
    out = cli_tool.Output(args, stream)
    assert not out.live  # not a terminal: the tables are printed one after the other
    out.read(cli_tool.ReadResult(0, [1, 2], time.time(), 0.001))
    out.read(cli_tool.ReadResult(0, [1, 3], time.time(), 0.001))
    second = stream.getvalue().split('read-holding')[2]
    marks = [line[0] for line in second.splitlines() if line[2:].strip()[:1].isdigit() and '0x' in line]
    assert marks == [' ', '*']
    out.read_error('connect error')
    assert out.errors == 1


def test_client_frames_and_debug(server: tuple[ModbusServer, int], monkeypatch: pytest.MonkeyPatch,
                                 capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> None:
    """-x shows the frames only, -d the other messages only, and the error of the command is never given twice."""
    srv, port = server
    srv.read_only = True
    loggers = [logging.getLogger(name) for name in ('pyModbusTCP', 'pyModbusTCP.client.frames', 'mbtcp-client',
                                                    'pyModbusTCP.server.frames')]
    levels = [log.level for log in loggers]

    def client_logs(options: list[str], tcp_port: int) -> list[str]:
        caplog.clear()
        args = options + ['-H', '127.0.0.1', '-p', str(tcp_port), 'fc6', '0', '1']
        status, _, err = run_client(capsys, args)
        assert status == 1 and err.count('error: ') == (1 if tcp_port == port else 2)  # "error: connect error: ..."
        return [r.getMessage().split(') ')[1][:2] for r in caplog.records if r.name.startswith('pyModbusTCP.client')]

    # a client that logs a debug message at each request
    send_pdu = ModbusClient._send_pdu

    def send_and_log(client: ModbusClient, pdu: bytes) -> None:
        client._debug_msg('a message')
        send_pdu(client, pdu)

    monkeypatch.setattr(ModbusClient, '_send_pdu', send_and_log)
    try:
        assert client_logs([], port) == []
        assert client_logs(['-x'], port) == ['Tx', 'Rx']
        assert client_logs(['-d'], port) == ['a ']
        assert client_logs(['-xd'], port) == ['a ', 'Tx', 'Rx']
        assert client_logs(['-xd'], free_port()) == ['a ']
    finally:
        for log, level in zip(loggers, levels):
            log.setLevel(level)


@pytest.mark.parametrize('err_tty', [True, False])
def test_client_live_frames(err_tty: bool, server: tuple[ModbusServer, int], monkeypatch: pytest.MonkeyPatch) -> None:
    """-i and -x on a terminal: the frames are a part of the screen refreshed in place, not mixed with it."""
    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    out, err = Terminal(), Terminal() if err_tty else io.StringIO()
    handler = logging.StreamHandler(err)
    monkeypatch.setattr(logging.getLogger('pyModbusTCP.server'), 'propagate', False)  # the server of the test
    monkeypatch.setattr(logging.getLogger(), 'handlers', [handler])
    monkeypatch.setattr(sys, 'stdout', out)
    monkeypatch.setattr(sys, 'stderr', err)
    monkeypatch.setattr(cli_tool, 'enable_ansi', lambda stream: True)
    monkeypatch.setenv('COLUMNS', '60')
    monkeypatch.setenv('LINES', '24')
    sleep = time.sleep

    def sleep_twice(delay: float) -> None:
        # Ctrl-C after the second read (the server sleeps too, in its own threads)
        if threading.current_thread() is threading.main_thread() and out.getvalue().count('\x1b[H') == 2:
            raise KeyboardInterrupt
        sleep(delay)

    monkeypatch.setattr(time, 'sleep', sleep_twice)
    args = ['-H', '127.0.0.1', '-p', str(server[1]), '-x', 'fc3', '0', '-n', '30', '-i', '0.05', '--no-color']
    loggers = [logging.getLogger(name) for name in ('', 'pyModbusTCP', 'pyModbusTCP.client.frames', 'mbtcp-client')]
    levels = [log.level for log in loggers]
    try:
        assert cli_tool.main(args) == 0
    finally:
        # -x sets the debug level: not for the next tests
        for log, level in zip(loggers, levels):
            log.setLevel(level)
    assert logging.getLogger().handlers == [handler]
    screens = out.getvalue().split('\x1b[H')[1:]
    assert len(screens) == 2
    for screen in screens:
        lines = screen.replace('\x1b[K', '').replace('\x1b[J\x1b[?7h', '').replace('\x1b[?7l', '').splitlines()
        assert lines[0].startswith('read-holding (FC 03)') and len(lines) == 23
        assert any('more lines' in line for line in lines)  # the table is cut, not the frames
        frames = lines[lines.index('  Frames of the last request') + 1:] if err_tty else []
        assert [line.split()[1] for line in frames if line.startswith('  (')] == (['Tx', 'Rx'] if err_tty else [])
        assert all(len(line) < 60 for line in frames)
        assert ' '.join(frames).count(' 00') >= (60 if err_tty else 0)  # the whole response
    # stderr redirected: all the frames go there, only
    assert err.getvalue().count(' Rx ') == (0 if err_tty else 2)


def test_client_values() -> None:
    assert cli_tool.register_ascii(0x4142) == 'AB'
    assert cli_tool.register_ascii(0x0041) == '.A'
    assert cli_tool.register_binary(0x1234) == '0001 0010 0011 0100'
    assert cli_tool.device_object_name(0x03) == 'VendorUrl'
    assert cli_tool.device_object_name(0x10) == 'reserved'
    assert cli_tool.device_object_name(0x80) == 'private'

# --- mbtcp-server ---


def test_server_command() -> None:
    """mbtcp-server serves requests, refuses writes in read-only mode and stops cleanly on SIGTERM; -p 0 listens on a
    free port chosen by the system, given by the "Listening on" log."""
    proc = subprocess.Popen([sys.executable, '-m', 'pyModbusTCP.tools.server', '-H', '127.0.0.1', '-p', '0',
                             '--read-only'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines = []
    try:
        assert proc.stdout is not None
        # the log lines until the one of the port (an end of output: the server failed)
        for line in proc.stdout:
            lines.append(line)
            if 'Listening on 127.0.0.1:' in line:
                break
        port = int(lines[-1].rsplit(':', 1)[1])
        assert port != 0
        c = ModbusClient(host='127.0.0.1', port=port, timeout=2.0)
        deadline = time.monotonic() + 10.0
        regs = None
        while regs is None and time.monotonic() < deadline:
            regs = c.read_holding_registers(0, 2)
            time.sleep(0.1)
        assert regs == [0, 0]
        assert c.write_single_register(0, 1) is False
        c.close()
    finally:
        if os.name == 'nt':
            proc.terminate()
        else:
            proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=10)
    out = ''.join(lines) + out
    if os.name != 'nt':
        assert proc.returncode == 0, out
        assert 'Read-only mode' in out


def test_server_log_changes(caplog: pytest.LogCaptureFixture) -> None:
    """--log-changes: one line per changed value of a small write, one line with every change for a write of many
    values (1968 coils is one line, never 1968)."""
    from pyModbusTCP.server import ChangeEvent, RequestContext, WrittenRange
    from pyModbusTCP.server.session import ClientInfo
    from pyModbusTCP.tools import server as server_tool
    ctx = RequestContext(client=ClientInfo('10.0.0.5', 50000), unit_id=1, function_code=0x0F)
    many = WrittenRange(Space.COILS, 100, (False,) * 1967 + (True,), (True,) * 1000 + (False,) * 968)
    regs = WrittenRange(Space.HOLDING_REGISTERS, 0, (0,) * 9, (5, 5, 0, 5, 6, 0, 0, 0, 7))
    few = WrittenRange(Space.HOLDING_REGISTERS, 3, (0, 0, 7), (1, 1, 7))
    inputs = WrittenRange(Space.INPUT_REGISTERS, 0, (0,), (1,))
    with caplog.at_level(logging.INFO, logger='mbtcp-server'):
        server_tool.log_changes(ChangeEvent(ctx, writes=(many, few, inputs, regs)))
    lines = [r.getMessage() for r in caplog.records if r.name == 'mbtcp-server']
    assert lines == [
        ('Coils @100..2067: 1968 written, 1001 changed (from 10.0.0.5) @100..1099: False -> True, '
         '@2067: True -> False'),
        'Holding register @3: 0 -> 1 (from 10.0.0.5)',
        'Holding register @4: 0 -> 1 (from 10.0.0.5)',
        ('Holding registers @0..8: 9 written, 5 changed (from 10.0.0.5) @0..1: 0 -> 5, @3: 0 -> 5, '
         '@4: 0 -> 6, @8: 0 -> 7'),
    ]


def test_server_log_changes_loses_nothing(caplog: pytest.LogCaptureFixture) -> None:
    """--log-changes with a log slower than the clients: every change is logged before its response, in the order of
    the writes (each old value is the new value of the line before), and the queue never holds more than the clients."""
    from pyModbusTCP.tools import server as server_tool
    store = MemoryStore()
    change_logger = server_tool.ChangeLogger(store)
    assert store._notify_queue is not None
    waiting: list[int] = []

    class SlowHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            waiting.append(store._notify_queue.unfinished_tasks)  # type: ignore[union-attr]
            time.sleep(0.002)

    slow = SlowHandler()
    server_tool.logger.addHandler(slow)
    srv = ModbusServer('127.0.0.1', 0, no_block=True, store=store)
    _, port = srv.start()

    def write(first: int) -> None:
        with ModbusClient('127.0.0.1', port) as cli:
            for value in range(first, first + 50):
                assert cli.write_single_register(0, value)

    try:
        with caplog.at_level(logging.INFO, logger='mbtcp-server'):
            threads = [threading.Thread(target=write, args=(1000 * i,)) for i in range(1, 5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30.0)
            # all the clients have their last response: nothing left to log
            changes = [r.args for r in caplog.records if r.name == 'mbtcp-server']
            change_logger.join()
    finally:
        srv.stop()
        server_tool.logger.removeHandler(slow)
    assert len(changes) == 200
    values = [(args[2], args[3]) for args in changes if isinstance(args, tuple)]
    assert [old for old, _new in values] == [0] + [new for _old, new in values[:-1]]
    assert max(waiting) <= 4


@pytest.mark.parametrize('module', ['server', 'tcp_to_rtu_gw', 'rtu_to_tcp_gw', 'rtu_scan', 'client'])
def test_setup_logging_sets_the_tool_logger(module: str) -> None:
    """-d applies to the logger of the tool (mbtcp-server...), outside the pyModbusTCP hierarchy, even when the root
    logger already has a handler (basicConfig() changes nothing): it stayed at the level of the root logger."""
    tool_logger = importlib.import_module(f'pyModbusTCP.tools.{module}').logger
    names = ('pyModbusTCP', 'pyModbusTCP.server', tool_logger.name)
    root = logging.getLogger()
    frames = ('pyModbusTCP.client.frames', 'pyModbusTCP.server.frames', f'{tool_logger.name}.frames')
    saved = [(logging.getLogger(n), logging.getLogger(n).level) for n in ('pyModbusTCP', tool_logger.name) + frames]
    saved_root = (root.level, root.handlers[:])
    handler = logging.NullHandler()
    try:
        root.addHandler(handler)
        root.setLevel(logging.WARNING)
        setup_logging(tool_logger, debug=True)
        assert [logging.getLogger(n).getEffectiveLevel() for n in names] == [logging.DEBUG] * 3
        assert not any(logging.getLogger(n).isEnabledFor(logging.DEBUG) for n in frames)  # -x only
        setup_logging(tool_logger)
        assert [logging.getLogger(n).getEffectiveLevel() for n in names] == [logging.INFO] * 3
        setup_logging(tool_logger, frames=True)
        assert [logging.getLogger(n).getEffectiveLevel() for n in names] == [logging.INFO] * 3
        assert all(logging.getLogger(n).isEnabledFor(logging.DEBUG) for n in frames)
        setup_logging(tool_logger, level=logging.WARNING)
        assert logging.getLogger(tool_logger.name).getEffectiveLevel() == logging.WARNING
        assert root.level == logging.WARNING  # the root logger of the application is left as it is
    finally:
        root.removeHandler(handler)
        root.setLevel(saved_root[0])
        for log, level in saved:
            log.setLevel(level)


def test_server_serve_sigterm_handler() -> None:
    """serve() sets its SIGTERM handler like the gateways (stop_on_sigterm): restored on return, and none outside
    the main thread (signal.signal() raised ValueError there, the server never started)."""
    from pyModbusTCP.tools import server as server_tool
    previous = signal.getsignal(signal.SIGTERM)

    def stop_when_running(srv: ModbusServer) -> None:
        deadline = time.monotonic() + 5.0
        while not srv.is_running and time.monotonic() < deadline:
            time.sleep(0.01)
        srv.stop()

    def run(srv: ModbusServer) -> int:
        threading.Thread(target=stop_when_running, args=(srv,), daemon=True).start()
        return server_tool.serve(srv)

    # in the main thread: the handler of serve() while it runs, the previous one after
    assert run(ModbusServer('127.0.0.1', 0)) == 0
    assert signal.getsignal(signal.SIGTERM) == previous
    # in another thread: no handler set, no error
    status: list[int] = []
    thread = threading.Thread(target=lambda: status.append(run(ModbusServer('127.0.0.1', 0))))
    thread.start()
    thread.join(10.0)
    assert status == [0]
    assert signal.getsignal(signal.SIGTERM) == previous


@pytest.mark.skipif(os.name == 'nt', reason='SIGTERM is not a catchable signal on Windows')
@pytest.mark.parametrize('before_start', [True, False])
def test_server_serve_sigterm_during_start(before_start: bool) -> None:
    """A SIGTERM just before start(), or during it (like a slow name resolution), stops mbtcp-server."""
    code = (
        'import os, signal, sys\n'
        'from pyModbusTCP.server import ModbusServer\n'
        'from pyModbusTCP.tools import server as server_tool\n'
        'class Server(ModbusServer):\n'
        '    def start(self):\n'
        '        if BEFORE:\n'
        '            os.kill(os.getpid(), signal.SIGTERM)\n'
        '        return super().start()\n'
        '    def _check_listen_settings(self):\n'
        '        if not BEFORE:\n'
        '            os.kill(os.getpid(), signal.SIGTERM)\n'
        '        super()._check_listen_settings()\n'
        'sys.exit(server_tool.serve(Server("127.0.0.1", 0)))\n'
    ).replace('BEFORE', str(before_start))
    # in a subprocess: a lost signal is a test failure (timeout), not a hanging test suite
    res = subprocess.run([sys.executable, '-c', code], check=False, timeout=15, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize('args, error', [
    (['--max-connections', '0'], '--max-connections'),
    (['--max-connections', '-1'], '--max-connections'),
    (['--max-connections-per-host', '1.5'], '--max-connections-per-host'),
])
def test_server_invalid_args(args: list[str], error: str, capsys: pytest.CaptureFixture[str]) -> None:
    """mbtcp-server refuses an invalid limit at the parse of its arguments, like the other tools."""
    from pyModbusTCP.tools import server as server_tool
    with pytest.raises(SystemExit) as exc:
        server_tool.main(args)
    assert exc.value.code == 2
    assert error in capsys.readouterr().err


def test_client_unit_id_and_code(capsys: pytest.CaptureFixture[str]) -> None:
    """mbtcp-client: -u is a unit id (0 to 255), -c a read code in any notation, like the other numbers."""
    for args in (['-u', '256', 'read-coils', '0'], ['-u', '-1', 'read-coils', '0'], ['fc43', '-c', '5']):
        assert run_client(capsys, args)[0] == 2, args
    parsed = cli_tool.build_parser().parse_args(['-u', '0x10', 'read-device-id', '-c', '0x2'])
    assert (parsed.unit_id, parsed.code) == (16, 2)


def test_server_link_local_allow() -> None:
    """-A fe80::/10 is refused (an allow list can't tell the interface of a client), with the way to do it."""
    proc = subprocess.run([sys.executable, '-m', 'pyModbusTCP.tools.server', '-A', 'fe80::/10'], check=False,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2
    assert 'link-local address' in proc.stderr


def test_server_invalid_allow() -> None:
    proc = subprocess.run([sys.executable, '-m', 'pyModbusTCP.tools.server', '-A', 'not-an-ip'], check=False,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2
    assert 'not an IP address' in proc.stderr


def test_server_empty_host() -> None:
    """-H '' would listen on every interface: refused (S-07)."""
    proc = subprocess.run([sys.executable, '-m', 'pyModbusTCP.tools.server', '-H', ''], check=False,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2
    assert 'host must not be empty' in proc.stderr


def test_server_legacy_ipv4_host() -> None:
    """-H 0 would listen on every interface (0 is 0.0.0.0 for bind()): refused (S-08)."""
    proc = subprocess.run([sys.executable, '-m', 'pyModbusTCP.tools.server', '-H', '0'], check=False,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2
    assert 'standard form' in proc.stderr


def test_server_privileged_port_one_message(caplog: pytest.LogCaptureFixture) -> None:
    """A refused bind on a privileged port: one message, with the reason and the way out."""
    from pyModbusTCP.tools import server as server_tool
    with (mock.patch.object(ModbusServer.CustomThreadingTCPServer, 'server_bind',
                            side_effect=PermissionError(13, 'Permission denied')),
          caplog.at_level(logging.INFO, logger='mbtcp-server')):
        assert server_tool.serve(ModbusServer(port=502)) == 2
    messages = [r.getMessage() for r in caplog.records if r.name == 'mbtcp-server']
    assert len(messages) == 1
    assert 'port 502: Permission denied' in messages[0] and 'CAP_NET_BIND_SERVICE' in messages[0]


def test_rtu_scan_exception_names() -> None:
    """Every exception code has its name, unknown for a code out of the specification."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools.rtu_scan import Response
    for code, name in ((0x02, 'illegal data address'), (0x0A, 'gateway path unavailable'), (0x55, 'unknown')):
        response = Response(1, rtu_frame(1, bytes([0x83, code])), valid=True)
        assert response.describe() == f'exception {code:#04x} ({name})'


# --- mbtcp-tcp2rtu ---

@pytest.mark.parametrize('kwargs, expected', [
    # default: the standard data functions only (S-03), not the diagnostics, the file records, other MEI types...
    ({}, {'0300000001': 0x0B, '0600000001': None, '16000a00ff0000': None, '2b0e0100': 0x0B, '08000000': 0x01,
          '15': 0x01, '2b0d00': 0x01, '41': 0x01, 'u0': 0x0A, 'u248': 0x0A}),
    ({'read_only': True}, {'0300000001': 0x0B, '2b0e0100': 0x0B, '0600000001': 0x01, '0f000000010101': 0x01,
                           '2b0d00': 0x01, '08000000': 0x01, 'u0': 0x0A}),
    ({'allow_broadcast': True}, {'u0': None, 'u248': 0x0A}),
    ('all', {'08000000': None, '4100': None, '2b0d00': None, '0600000001': None}),
    ('3,0x08,0x2B/0x0D', {'0300000001': 0x0B, '08000000': None, '2b0d00': None, '0600000001': 0x01,
                          '2b0e0100': 0x01}),
])
def test_tcp2rtu_filters(kwargs: dict | str, expected: dict) -> None:  # type: ignore[type-arg]
    """Requests are relayed or refused with a modbus exception (0x01, 0x0A) before reaching the serial line.

    kwargs: the arguments of TcpToRtuWorker, or the text of a --functions filter.

    The serial line is a loopback (pyserial "loop://"): a relayed request comes back as its own answer. This echo is
    the valid response of 0x06 and of an unknown function like 0x08 (None: the echo is returned), not of a read
    (0x03, 0x2B/0x0E): the gateway waits for a valid one until the timeout, exception 0x0B (relayed, then refused).
    """
    serial = pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    port = serial.serial_for_url('loop://', baudrate=19200)
    if isinstance(kwargs, str):
        kwargs = {'functions': FunctionFilter.parse(kwargs)}
    worker = tcp_to_rtu_gw.TcpToRtuWorker(port, timeout=0.3, **kwargs)
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    try:
        for key, exp_code in expected.items():
            unit, pdu = (int(key[1:]), '0600000001') if key.startswith('u') else (1, key)
            c = ModbusClient(host='127.0.0.1', port=tcp_port, unit_id=unit, timeout=2.0)
            resp = c.custom_request(bytes.fromhex(pdu))
            if exp_code is None:
                assert resp == bytes.fromhex(pdu), key
            else:
                assert resp is None and c.last_except == exp_code, key
            c.close()
    finally:
        worker.stop()
        srv.stop()
        thread.join(5.0)


class SilentSerial:
    """A serial port where no slave ever answers (each request holds the line for the whole timeout)."""
    baudrate, bytesize, parity, stopbits, port, is_open, in_waiting = 19200, 8, 'N', 1, 'silent', True, 0

    def __init__(self) -> None:
        self.timeout = 0.1

    def reset_input_buffer(self) -> None:
        pass

    def write(self, data: bytes) -> int:
        return len(data)

    def flush(self) -> None:
        pass

    def read(self, size: int = 1) -> bytes:
        time.sleep(self.timeout)
        return b''


class TimedSerial(SilentSerial):
    """A serial port where no slave answers, that records the frames written and their time.

    The time is time.perf_counter() (precise on every OS: time.monotonic() has a 15.6 ms step on Windows before
    Python 3.13).
    """

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[tuple[float, bytes]] = []

    def write(self, data: bytes) -> int:
        self.writes.append((time.perf_counter(), bytes(data)))
        return len(data)


def wait_writes(port: TimedSerial, count: int, timeout: float = 10.0) -> None:
    """Wait until count frames are written on port (no fixed delay: a loaded CI oversleeps), then a bit more for
    any frame in excess."""
    deadline = time.monotonic() + timeout
    while len(port.writes) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.5)


def wait_queued(worker: Any, count: int) -> None:
    """Wait until count requests are in the queue of a TcpToRtuWorker."""
    deadline = time.monotonic() + 5.0
    while worker.rtu_queries_q.qsize() < count and time.monotonic() < deadline:
        time.sleep(0.01)


@contextlib.contextmanager
def broadcast_gateway(port: Any, **kwargs: Any) -> Generator[int, None, None]:
    """A gateway (worker thread and TCP server) on port that relays broadcasts, yields its TCP port."""
    from pyModbusTCP.tools import tcp_to_rtu_gw
    worker = tcp_to_rtu_gw.TcpToRtuWorker(port, timeout=1.0, allow_broadcast=True, **kwargs)
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    try:
        yield tcp_port
    finally:
        worker.stop()
        srv.stop()
        thread.join(5.0)


def test_tcp2rtu_request_after_broadcast() -> None:
    """A request just after a broadcast waits for the silence of the bus (broadcast_delay, here longer than the
    timeout of every queued request): it gets exception 0x0B for a silent slave, never 0x0A (worker not responding)."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    worker = tcp_to_rtu_gw.TcpToRtuWorker(SilentSerial(), timeout=0.05, allow_broadcast=True,  # type: ignore[arg-type]
                                          broadcast_delay=3.0)
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    try:
        c = ModbusClient(host='127.0.0.1', port=tcp_port, unit_id=1, timeout=30.0)
        assert c.write_single_register(0, 0, broadcast=True)
        start = time.monotonic()
        assert c.read_holding_registers(0) is None
        assert c.last_except == 0x0B
        assert time.monotonic() - start >= 2.5
        c.close()
    finally:
        worker.stop()
        srv.stop()
        thread.join(5.0)


@pytest.mark.parametrize('ctrl_c', [False, True])
def test_tcp2rtu_stop_during_a_long_timeout(ctrl_c: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """At the stop, the request in progress has STOP_DELAY to end (0x0B), not the whole timeout; the waiting ones, and
    one that comes after the stop, are released at once, never written on the bus (0x0A). Ctrl-C releases them too."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    monkeypatch.setattr(tcp_to_rtu_gw, 'STOP_DELAY', 0.3)
    interrupted = threading.Event()

    class Port(TimedSerial):
        def read(self, size: int = 1) -> bytes:
            if interrupted.is_set():
                raise KeyboardInterrupt
            return super().read(size)

    port = Port()
    worker = tcp_to_rtu_gw.TcpToRtuWorker(port, timeout=60.0)  # type: ignore[arg-type]
    raised: list[BaseException] = []

    def loop() -> None:
        try:
            worker.loop()
        except KeyboardInterrupt as e:
            raised.append(e)

    results: dict[int, int] = {}

    def client(unit_id: int) -> None:
        with ModbusClient('127.0.0.1', tcp_port, unit_id=unit_id, timeout=20.0) as c:
            assert c.read_holding_registers(0) is None
            results[unit_id] = c.last_except

    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    thread = threading.Thread(target=loop, daemon=True)
    clients = [threading.Thread(target=client, args=(unit_id,), daemon=True) for unit_id in (1, 2)]
    try:
        clients[0].start()
        thread.start()
        wait_writes(port, 1)
        clients[1].start()
        wait_queued(worker, 1)
        start = time.monotonic()
        if ctrl_c:
            interrupted.set()
        else:
            worker.stop()
        for t in (thread, *clients):
            t.join(10.0)
        assert time.monotonic() - start < 5.0
        assert not thread.is_alive()
        assert len(raised) == ctrl_c
        client(3)
        assert results == {1: 0x0B, 2: 0x0A, 3: 0x0A}
        assert [frame[0] for _, frame in port.writes] == [1]
    finally:
        worker.stop()
        srv.stop()


def test_tcp2rtu_stop_lets_the_slave_answer() -> None:
    """A slave that answers just after the stop is asked: its client gets the response."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw

    class Port(SilentSerial):
        """The slave answers once the stop is asked."""
        answer = rtu_frame(1, bytes.fromhex('03021234'))

        def read(self, size: int = 1) -> bytes:
            if not worker._stop_asked:
                worker.stop()
                return b''
            data, self.answer = self.answer[:size], self.answer[size:]
            return data

    worker = tcp_to_rtu_gw.TcpToRtuWorker(Port(), timeout=60.0)  # type: ignore[arg-type]
    response = worker._transaction(rtu_frame(1, bytes.fromhex('0300000001')))
    assert response == rtu_frame(1, bytes.fromhex('03021234'))


def test_tcp2rtu_stop_during_the_silence_after_a_broadcast(caplog: pytest.LogCaptureFixture) -> None:
    """The stop doesn't wait for the silence of the bus after a broadcast (up to 10 s), and nothing is written before
    its end: the waiting broadcasts are dropped, with a log (their clients already have a normal response)."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    port = TimedSerial()
    worker = tcp_to_rtu_gw.TcpToRtuWorker(port, allow_broadcast=True, broadcast_delay=10.0)  # type: ignore[arg-type]
    thread = threading.Thread(target=worker.loop, daemon=True)
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    try:
        with ModbusClient('127.0.0.1', tcp_port) as c, caplog.at_level(logging.WARNING, logger='mbtcp-tcp2rtu'):
            for value in range(3):
                assert c.write_single_register(0, value, broadcast=True)
            wait_queued(worker, 3)
            thread.start()
            wait_writes(port, 1)
            worker.stop()
            thread.join(5.0)
        assert not thread.is_alive()
        assert len(port.writes) == 1
        assert [r.getMessage() for r in caplog.records] == [
            'Stop: 1 broadcast waiting for the end of the silence of the bus, dropped',
            'Stop: 1 broadcast(s) still waiting for the bus, dropped']
    finally:
        worker.stop()
        srv.stop()


def test_tcp2rtu_worker_not_responding() -> None:
    """A request waits as long as the worker takes the requests of the queue, however long its turn is: exception 0x0A
    only when the worker takes none for longer than max_exchange_time() (~1.2 s here, the test takes ~5 s)."""
    pytest.importorskip('serial')
    from pyModbusTCP.server import ModbusException, Request, RequestContext
    from pyModbusTCP.server.session import ClientInfo
    from pyModbusTCP.tools import tcp_to_rtu_gw
    worker = tcp_to_rtu_gw.TcpToRtuWorker(SilentSerial(), timeout=0.05)  # type: ignore[arg-type]
    ctx = RequestContext(client=ClientInfo('127.0.0.1', 50000), unit_id=1, function_code=3)
    request = Request(pdu=b'\x03\x00\x00\x00\x01', ctx=ctx, store=MemoryStore(0))
    max_time = worker.max_exchange_time()
    # a stuck worker (its loop never runs): 0x0A after max_exchange_time()
    start = time.monotonic()
    with pytest.raises(ModbusException) as exc_info:
        worker.relay_request(request)
    assert exc_info.value.code == 0x0A
    assert max_time <= time.monotonic() - start < 2 * max_time + 1.0
    # a worker that goes on with a long queue (it takes a request in turn, the request waits for 3 max times)
    worker = tcp_to_rtu_gw.TcpToRtuWorker(SilentSerial(), timeout=0.05)  # type: ignore[arg-type]
    done = threading.Event()

    def busy_worker() -> None:
        end = time.monotonic() + 3 * max_time
        while time.monotonic() < end:
            worker._last_take = time.monotonic()
            time.sleep(max_time / 4)
        worker.rtu_queries_q.get_nowait().completed.set()
        done.set()

    threading.Thread(target=busy_worker, daemon=True).start()
    with pytest.raises(ModbusException) as exc_info:
        worker.relay_request(request)
    # the exchange ended (no answer of the slave: 0x0B), the request was never given up (0x0A)
    assert exc_info.value.code == 0x0B
    assert done.is_set()


def test_tcp2rtu_worker_not_responding_log(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """A stuck worker is logged once per interval at most, with the number of requests given up."""
    pytest.importorskip('serial')
    from pyModbusTCP.server import ModbusException, Request, RequestContext
    from pyModbusTCP.server.session import ClientInfo
    from pyModbusTCP.tools import tcp_to_rtu_gw
    worker = tcp_to_rtu_gw.TcpToRtuWorker(SilentSerial())  # type: ignore[arg-type]
    monkeypatch.setattr(worker, 'max_exchange_time', lambda: 0.02)
    with caplog.at_level(logging.ERROR, logger='mbtcp-tcp2rtu'):
        for unit_id in (1, 2, 3):
            ctx = RequestContext(client=ClientInfo('127.0.0.1', 50000), unit_id=unit_id, function_code=3)
            with pytest.raises(ModbusException):
                worker.relay_request(Request(pdu=b'\x03\x00\x00\x00\x01', ctx=ctx, store=MemoryStore(0)))
        flush_log_throttles(worker)
    assert [r.getMessage() for r in caplog.records] == [
        'Serial worker not responding: 1 request(s) given up (last for unit 1)',
        'Serial worker not responding: 2 request(s) given up (last for unit 3)']


class LowBaudrateSerial(SilentSerial):
    """A serial port at 1200 baud (8E1): writing a frame takes its time on the line, and a frame of MAX_RTU_FRAME
    chars (noise, or a late reply of another slave: not the response) starts just before the end of the timeout."""
    baudrate, parity = 1200, 'E'
    char_time = 11 / 1200

    def __init__(self) -> None:
        super().__init__()
        self._written = 0
        self._left = 0
        # time of the next byte of the frame (time.perf_counter())
        self._next_byte = 0.0

    def write(self, data: bytes) -> int:
        self._written = len(data)
        return len(data)

    def flush(self) -> None:
        # like tcdrain(): until the last char is on the line
        time.sleep(self._written * self.char_time)

    def read(self, size: int = 1) -> bytes:
        if self._left > 0:
            # the sender has its own clock: a byte every char_time from the first one. A sleep that overshoots (a busy
            # CI runner, the timer coalescing of macOS) delays the reader, never the next bytes: they are already
            # waiting, like on a real port (see TrickleSerial). A sleep of char_time at each read would add every
            # overshoot to the frame: 255 of them exceeded max_exchange_time() on a macOS runner (0x0A instead of 0x0B)
            wait = self._next_byte - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            self._next_byte += self.char_time
            self._left -= 1
            return b'\x55'
        if self.timeout > 0.02:
            # wait of the first byte of a frame: it comes at the end of the timeout
            time.sleep(self.timeout - 0.01)
            self._next_byte = time.perf_counter() + self.char_time
            self._left = 255
            return b'\x55'
        time.sleep(self.timeout)
        return b''


def test_tcp2rtu_long_exchange_low_baudrate() -> None:
    """At 1200 baud, a request of 255 bytes, then a frame of 256 bytes read to its end from the end of the timeout,
    hold the line ~4.7 s: within max_exchange_time(), a request waiting meanwhile (another host) is not given up
    (0x0A), nor this one (the test takes ~8 s)."""
    pytest.importorskip('serial')
    from pyModbusTCP.server import ModbusException, Request, RequestContext
    from pyModbusTCP.server.session import ClientInfo
    from pyModbusTCP.tools import tcp_to_rtu_gw
    worker = tcp_to_rtu_gw.TcpToRtuWorker(LowBaudrateSerial(), timeout=0.05)  # type: ignore[arg-type]
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    excepts: dict[str, int] = {}

    def relay(name: str, address: str, pdu: bytes) -> None:
        ctx = RequestContext(client=ClientInfo(address, 50000), unit_id=1, function_code=pdu[0])
        try:
            worker.relay_request(Request(pdu=pdu, ctx=ctx, store=MemoryStore(0)))
        except ModbusException as e:
            excepts[name] = e.code

    try:
        # 0x17 writing 121 registers: a frame of 255 bytes
        long_pdu = struct.pack('>BHHHHB121H', 0x17, 0, 1, 0, 121, 242, *range(121))
        long_thread = threading.Thread(target=relay, args=('long', '10.0.0.1', long_pdu))
        long_thread.start()
        time.sleep(0.05)
        relay('next', '10.0.0.2', b'\x03\x00\x00\x00\x01')
        long_thread.join(10.0)
        # no valid answer (0x0B) for both, never given up (0x0A)
        assert excepts == {'long': 0x0B, 'next': 0x0B}
    finally:
        worker.stop()
        thread.join(5.0)


class TrickleSerial(SilentSerial):
    """A serial port where a device sends a byte just before each end of frame silence (a slow sender, noise): one
    frame of MAX_RTU_FRAME bytes, never the response."""

    def __init__(self, gap: float) -> None:
        super().__init__()
        self.gap = gap
        # time of the next byte of the sender (time.perf_counter()), None before the first read
        self._next_byte: float | None = None

    def read(self, size: int = 1) -> bytes:
        # the sender has its own clock: a byte every gap seconds from the first read. A sleep that overshoots (a busy
        # CI runner, the timer coalescing of macOS) delays the reader, never the next bytes: they are already waiting,
        # like on a real port. A sleep of gap at each read would add every overshoot to the frame, and 256 of them
        # could exceed max_exchange_time() on a slow runner (0x0A, "worker not responding", instead of 0x0B).
        now = time.perf_counter()
        if self._next_byte is None:
            self._next_byte = now + self.gap
        wait = self._next_byte - now
        if wait <= self.timeout:
            if wait > 0:
                time.sleep(wait)
            self._next_byte += self.gap
            return b'\x55'
        time.sleep(self.timeout)
        return b''


def test_tcp2rtu_slow_frame() -> None:
    """A frame read byte by byte, each byte just before the end of frame silence (default 20 ms): 256 bytes hold the
    line ~4.6 s at any baud rate, within max_exchange_time(): exception 0x0B, never 0x0A (the test takes ~5 s)."""
    pytest.importorskip('serial')
    from pyModbusTCP.server import ModbusException, Request, RequestContext
    from pyModbusTCP.server.session import ClientInfo
    from pyModbusTCP.tools import tcp_to_rtu_gw
    worker = tcp_to_rtu_gw.TcpToRtuWorker(TrickleSerial(gap=0.018), timeout=0.05)  # type: ignore[arg-type]
    assert worker.end_of_frame == 0.02
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    ctx = RequestContext(client=ClientInfo('127.0.0.1', 50000), unit_id=1, function_code=3)
    try:
        start = time.monotonic()
        with pytest.raises(ModbusException) as exc_info:
            worker.relay_request(Request(pdu=b'\x03\x00\x00\x00\x01', ctx=ctx, store=MemoryStore(0)))
        assert exc_info.value.code == 0x0B
        assert time.monotonic() - start > 4.0
    finally:
        worker.stop()
        thread.join(5.0)


def test_tcp2rtu_broadcast() -> None:
    """A broadcast write gets its normal response at once, the bus stays silent for broadcast_delay after it."""
    pytest.importorskip('serial')
    port = TimedSerial()
    with broadcast_gateway(port, broadcast_delay=0.3) as tcp_port:
        c = ModbusClient(host='127.0.0.1', port=tcp_port, unit_id=0, timeout=3.0)
        # the normal response of each function, at once (no slave answers a broadcast)
        for pdu, response in (('06000a002a', '06000a002a'), ('0f000000030105', '0f00000003'),
                              ('10000000020400010002', '1000000002'), ('16000a00ff0000', '16000a00ff0000')):
            start = time.monotonic()
            assert c.custom_request(bytes.fromhex(pdu)) == bytes.fromhex(response), pdu
            assert time.monotonic() - start < 0.2, 'answered at once, before the write on the bus'
        wait_writes(port, 4)
        # the frames are on the bus, with the broadcast address, the next one after broadcast_delay
        frames = [frame for _, frame in port.writes]
        assert [frame[0] for frame in frames] == [0] * 4
        assert frames[0] == rtu_frame(0, bytes.fromhex('06000a002a'))
        gaps = [b[0] - a[0] for a, b in zip(port.writes, port.writes[1:])]
        assert min(gaps) >= 0.3
        # a broadcast of a read (no answer: no meaning), or a malformed write: refused, never on the bus
        assert c.read_holding_registers(0, 1) is None and c.last_except == 0x01
        assert c.custom_request(bytes.fromhex('06000a')) is None and c.last_except == 0x03
        assert len(port.writes) == 4
        # a burst on an idle bus: the buffer takes a few broadcasts (4, the one the worker holds during the silence of
        # the bus, and the one it may have written already), then the next ones are refused at once (busy)
        results = []
        refused_excepts = []
        burst_start = time.monotonic()
        for i in range(8):
            start = time.monotonic()
            results.append(c.write_single_register(i, i))
            assert time.monotonic() - start < 0.2
            if not results[-1]:
                refused_excepts.append(c.last_except)
        burst_time = time.monotonic() - burst_start
        assert False in results and set(refused_excepts) == {0x06}
        first_refused = results.index(False)
        assert results[:4] == [True] * 4 and first_refused <= 6
        # at most 6 at once (the buffer, and the 2 broadcasts the worker takes from it on an idle bus), then one more
        # per broadcast_delay, when the bus takes one. The worker may take its 2 after the first refusal (a thread that
        # runs late on a busy CI runner: accepted, refused, then accepted again at once), never more
        accepted = [i for i, ok in enumerate(results) if ok]
        assert len(accepted) <= 6 + burst_time / 0.3, (results, burst_time)
        # the accepted ones are all written, in order
        wait_writes(port, 4 + len(accepted))
        assert [frame[3] for _, frame in port.writes[4:]] == accepted
        c.close()


def test_tcp2rtu_broadcast_write_file_record() -> None:
    """A broadcast of 0x15 is answered with its echo: a malformed one gets exception 0x03 and is never on the bus.

    The function code alone was queued for the bus while the client got a "slave device failure" (the echo of one
    byte is refused by the server).
    """
    pytest.importorskip('serial')
    port = TimedSerial()
    with broadcast_gateway(port, broadcast_delay=0.0, functions=FunctionFilter.parse('6,0x15')) as tcp_port:
        with ModbusClient(host='127.0.0.1', port=tcp_port, unit_id=0, timeout=3.0) as c:
            malformed = ('15',                                  # the function code alone
                         '1500',                                # a byte count of 0
                         '150906000100000001',                  # byte count 9, 7 bytes of data
                         '15090600010000000112',                # the record data truncated
                         '150905000100000001abcd',              # reference type 5
                         '150906000100000000abcd',              # a record length of 0
                         '150906000100000001abcdef')            # a byte after the data
            for pdu in malformed:
                assert c.custom_request(bytes.fromhex(pdu)) is None and c.last_except == 0x03, pdu
            # a valid request: its echo at once, and its frame on the bus
            valid = bytes.fromhex('15 09 06 0001 0000 0001 abcd')
            assert c.custom_request(valid) == valid
            # two sub-requests
            valid2 = bytes.fromhex('15 14 06 0001 0000 0001 abcd 06 0002 0003 0002 0102 0304')
            assert c.custom_request(valid2) == valid2
        wait_writes(port, 2)
        assert [frame for _, frame in port.writes] == [rtu_frame(0, valid), rtu_frame(0, valid2)]


def test_tcp2rtu_broadcast_max_age() -> None:
    """A broadcast that waited more than broadcast_max_age for the bus is dropped, never written."""
    pytest.importorskip('serial')
    port = TimedSerial()
    with broadcast_gateway(port, broadcast_delay=0.4, broadcast_max_age=0.6) as tcp_port:
        with ModbusClient(host='127.0.0.1', port=tcp_port, unit_id=0, timeout=3.0) as c:
            # all accepted, the bus takes one per 0.4 s: the third one would wait 0.8 s
            assert all(c.write_single_register(i, i) for i in range(4))
            time.sleep(1.5)
        assert [frame[3] for _, frame in port.writes] == [0, 1]


def test_tcp2rtu_broadcast_port_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    """A broadcast lost with the serial port (in its write, then while the port is down) is logged: its client can't
    know it, it already has a normal response."""
    serial = pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw

    class LostSerial(SilentSerial):
        def write(self, data: bytes) -> int:
            raise serial.SerialException('unplugged')

        def close(self) -> None:
            self.is_open = False

        def open(self) -> None:
            raise serial.SerialException('no such device')

    worker = tcp_to_rtu_gw.TcpToRtuWorker(LostSerial(), allow_broadcast=True)  # type: ignore[arg-type]
    lost: list[str] = []
    monkeypatch.setattr(worker._broadcast_lost_log, 'event', lost.append)
    for exp_count in (1, 2):
        query = tcp_to_rtu_gw.RtuQuery()
        query.request.build(raw_pdu=bytes.fromhex('06000a002a'), slave_address=0)
        worker._process(query)
        assert len(lost) == exp_count
        assert not worker.serial_port.is_open
    # a request to one slave: its client gets an exception, it's not counted
    query = tcp_to_rtu_gw.RtuQuery()
    query.request.build(raw_pdu=bytes.fromhex('06000a002a'), slave_address=1)
    worker._process(query)
    assert len(lost) == 2


def queue_behind_silent_slave(port: Any, pdu: str, wait: float, close: str = '', extra: bytes = b'',
                              **kwargs: Any) -> bytes:
    """A request of 127.0.0.1 to unit 9, queued behind a read of a silent slave that holds the line for 1 s (the
    timeout of broadcast_gateway()).

    :param close: end of the connection just after the request: 'fin', 'rst' or '' (kept open)
    :param extra: bytes sent after the request, before the end of the connection
    :returns: the response frame received (empty if the connection is closed)
    """
    raw = bytes.fromhex(pdu)
    with broadcast_gateway(port, **kwargs) as tcp_port:
        first = socket.create_connection(('127.0.0.1', tcp_port), timeout=5.0)
        first.sendall(struct.pack('>HHHBBHH', 1, 0, 6, 50, 0x03, 0, 1))
        wait_deadline = time.monotonic() + 5.0
        while not port.writes and time.monotonic() < wait_deadline:
            time.sleep(0.01)
        sock = socket.create_connection(('127.0.0.1', tcp_port), timeout=5.0)
        sock.sendall(struct.pack('>HHHB', 2, 0, len(raw) + 1, 9) + raw + extra)
        response = b''
        if close:
            time.sleep(0.2)
            if close == 'rst':
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
            sock.close()
        else:
            response = sock.recv(300)
            sock.close()
        time.sleep(wait)
        first.close()
    return response


@pytest.mark.parametrize('close', ['fin', 'rst'])
@pytest.mark.parametrize('pdu', ['06000a002a', '0300000001'])
def test_tcp2rtu_abandoned_request(pdu: str, close: str) -> None:
    """A request still in the queue when its client closes the connection is never written on the bus."""
    pytest.importorskip('serial')
    port = TimedSerial()
    queue_behind_silent_slave(port, pdu, wait=1.5, close=close)
    assert [frame[0] for _, frame in port.writes] == [50]


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='POLLRDHUP is only on Linux')
def test_tcp2rtu_abandoned_request_with_data_after() -> None:
    """The bytes of a next request don't hide the end of the connection."""
    pytest.importorskip('serial')
    port = TimedSerial()
    queue_behind_silent_slave(port, '06000a002a', wait=1.5, close='fin', extra=b'\x00\x03\x00')
    assert [frame[0] for _, frame in port.writes] == [50]


@pytest.mark.parametrize('pdu, max_age, exp_code, written', [
    ('06000a002a', 0.3, 0x0A, False),       # a write too old: refused, the slave never gets it
    ('4100', 0.3, 0x0A, False),             # a vendor function may write
    ('0300000001', 0.3, 0x0B, True),        # a read has no max age
    ('2b0e0100', 0.3, 0x0B, True),
    ('06000a002a', 5.0, 0x0B, True),        # a write on time
])
def test_tcp2rtu_write_max_age(pdu: str, max_age: float, exp_code: int, written: bool) -> None:
    """A write that waited more than write_max_age gets exception 0x0A and is never written on the bus."""
    pytest.importorskip('serial')
    port = TimedSerial()
    response = queue_behind_silent_slave(port, pdu, wait=0.0, write_max_age=max_age,
                                         functions=FunctionFilter.parse('all'))
    assert response[7:] == bytes([int(pdu[:2], 16) | 0x80, exp_code])
    assert [frame[0] for _, frame in port.writes] == ([50, 9] if written else [50])


def test_tcp2rtu_broadcast_kept_after_close() -> None:
    """A broadcast is already answered: it is written even if its client closed the connection since."""
    pytest.importorskip('serial')
    port = TimedSerial()
    with broadcast_gateway(port, broadcast_delay=0.4) as tcp_port:
        with ModbusClient(host='127.0.0.1', port=tcp_port, unit_id=0, timeout=3.0) as c:
            assert c.write_single_register(0, 0) and c.write_single_register(1, 1)
        wait_writes(port, 2)
    assert [frame[3] for _, frame in port.writes] == [0, 1]


def test_tcp2rtu_broadcast_flood() -> None:
    """A flood of broadcasts: the bus gets at most one per broadcast_delay, only the buffer waits after it."""
    pytest.importorskip('serial')
    port = TimedSerial()
    with broadcast_gateway(port, broadcast_delay=0.3) as tcp_port:
        flooder = ModbusClient(host='127.0.0.1', port=tcp_port, unit_id=0, timeout=3.0)
        end = time.monotonic() + 1.0
        accepted = refused = 0
        while time.monotonic() < end:
            if flooder.write_multiple_registers(20480, [55]):
                accepted += 1
            else:
                assert flooder.last_except == 0x06
                refused += 1
            time.sleep(0.01)
        flooder.close()
        stop = time.perf_counter()
        assert refused > 0 and accepted <= 1 + 1.0 / 0.3 + 4 + 1
        # every accepted broadcast is written, the refused ones never are
        wait_writes(port, accepted)
        assert len(port.writes) == accepted
        # the backlog after the flood is the buffer at most: 4, and the one the worker holds
        assert sum(t > stop for t, _ in port.writes) <= 4 + 1


def test_tcp2rtu_broadcast_delay_checks() -> None:
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    for delay in (-0.1, 11, float('nan'), True):
        with pytest.raises(ValueError):
            tcp_to_rtu_gw.TcpToRtuWorker(SilentSerial(), broadcast_delay=delay)  # type: ignore[arg-type]
    assert tcp_to_rtu_gw.broadcast_delay('0') == 0.0
    for text in ('-1', '11', 'nan', 'x'):
        with pytest.raises(argparse.ArgumentTypeError):
            tcp_to_rtu_gw.broadcast_delay(text)
    for kwargs in ({'broadcast_buffer': 0}, {'broadcast_buffer': 9}, {'broadcast_buffer': 2.0},
                   {'broadcast_max_age': 0}, {'broadcast_max_age': 61}, {'broadcast_max_age': float('nan')},
                   {'write_max_age': 0}, {'write_max_age': 3601}, {'write_max_age': float('nan')},
                   {'write_max_age': True}):
        with pytest.raises(ValueError):
            tcp_to_rtu_gw.TcpToRtuWorker(SilentSerial(), **kwargs)  # type: ignore[arg-type]
    assert tcp_to_rtu_gw.broadcast_buffer('8') == 8 and tcp_to_rtu_gw.broadcast_max_age('0.5') == 0.5
    assert tcp_to_rtu_gw.write_max_age('3600') == 3600.0
    for func, text in ((tcp_to_rtu_gw.broadcast_buffer, '0'), (tcp_to_rtu_gw.broadcast_buffer, '1.5'),
                       (tcp_to_rtu_gw.broadcast_max_age, '0'), (tcp_to_rtu_gw.broadcast_max_age, 'nan'),
                       (tcp_to_rtu_gw.write_max_age, '0'), (tcp_to_rtu_gw.write_max_age, 'nan'),
                       (tcp_to_rtu_gw.write_max_age, 'x')):
        with pytest.raises(argparse.ArgumentTypeError):
            func(text)


def connect_from(source_ip: str, port: int) -> socket.socket:
    """Open a TCP connection to localhost from another loopback address (skip the test if it's not available)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((source_ip, 0))
    except OSError:
        sock.close()
        pytest.skip(f'loopback address {source_ip} not available on this machine')
    sock.connect(('127.0.0.1', port))
    return sock


def test_tcp2rtu_fair_share(caplog: pytest.LogCaptureFixture) -> None:
    """A host that floods the gateway can't take the serial line: the requests of another host still reach it.

    The flood is refused with exception 0x0A (at most 2 pending requests per host) and logged once (log throttle).
    """
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    worker = tcp_to_rtu_gw.TcpToRtuWorker(SilentSerial(), timeout=0.3)  # type: ignore[arg-type]
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    stop = threading.Event()
    flood_excepts: list[int] = []
    request = struct.pack('>HHHBBHH', 1, 0, 6, 1, 0x03, 0, 1)

    def flood(sock: socket.socket) -> None:
        sock.settimeout(10)
        while not stop.is_set():
            sock.sendall(request)
            resp = sock.recv(64)
            if len(resp) < 9:
                return
            flood_excepts.append(resp[8])

    flood_socks: list[socket.socket] = []
    try:
        flood_socks = [connect_from('127.0.0.2', tcp_port) for _ in range(8)]
        with caplog.at_level('WARNING', logger='mbtcp-tcp2rtu'):
            threads = [threading.Thread(target=flood, args=(sock,), daemon=True) for sock in flood_socks]
            for t in threads:
                t.start()
            time.sleep(0.3)
            # another host (127.0.0.1): its requests reach the serial line (no answer: exception 0x0B, not 0x0A)
            c = ModbusClient(host='127.0.0.1', port=tcp_port, timeout=5.0)
            for _ in range(3):
                assert c.read_holding_registers(0, 1) is None
                assert c.last_except == 0x0B
            c.close()
            stop.set()
            for t in threads:
                t.join(5.0)
        # the flood host got "gateway path unavailable" for its extra requests, logged only once
        assert 0x0A in flood_excepts
        busy_logs = [r for r in caplog.records if 'Too many pending requests' in r.getMessage()]
        assert len(busy_logs) == 1
    finally:
        stop.set()
        for sock in flood_socks:
            sock.close()
        worker.stop()
        srv.stop()
        thread.join(5.0)


def test_tcp2rtu_refused_requests_log_throttle(caplog: pytest.LogCaptureFixture) -> None:
    """Requests refused by the filters are logged once, then once per 10 s at most."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    worker = tcp_to_rtu_gw.TcpToRtuWorker(SilentSerial(), timeout=0.3, read_only=True)  # type: ignore[arg-type]
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    try:
        with caplog.at_level('INFO', logger='mbtcp-tcp2rtu'):
            c = ModbusClient(host='127.0.0.1', port=tcp_port, timeout=2.0)
            for _ in range(50):
                assert not c.write_single_register(0, 1)
                assert c.last_except == 0x01
            c.close()
        refused = [r for r in caplog.records if 'Request refused' in r.getMessage()]
        assert len(refused) == 1
    finally:
        srv.stop()


@pytest.mark.skipif(os.name == 'nt', reason='needs a pseudo-terminal (POSIX only)')
@pytest.mark.parametrize('args, expected', [
    ([], {'host': 'localhost', 'ipv6': False, 'dual_stack': False, 'idle_timeout': 300.0}),
    (['-6', '-H', '::1', '--idle-timeout', '12.5'], {'host': '::1', 'ipv6': True, 'dual_stack': False,
                                                     'idle_timeout': 12.5}),
    (['--ipv6', '-H', '::'], {'host': '::', 'ipv6': True, 'dual_stack': False, 'idle_timeout': 300.0}),
    (['-6', '-H', '::', '--dual-stack'], {'host': '::', 'ipv6': True, 'dual_stack': True, 'idle_timeout': 300.0}),
])
def test_tcp2rtu_server_settings(args: list[str], expected: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                 caplog: pytest.LogCaptureFixture) -> None:
    """-6/--ipv6 and --idle-timeout reach the server of the gateway (audit C4: it could only listen on IPv4)."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    servers: list[ModbusServer] = []

    class RecordedServer(ModbusServer):
        def start(self) -> Any:
            servers.append(self)
            raise ModbusServer.NetworkError('not started (test)')

    monkeypatch.setattr(tcp_to_rtu_gw, 'ModbusServer', RecordedServer)
    master_fd, slave_fd = os.openpty()
    try:
        with caplog.at_level(logging.CRITICAL):
            assert tcp_to_rtu_gw.main([*args, '-p', str(free_port()), os.ttyname(slave_fd)]) == 2
    finally:
        os.close(master_fd)
        os.close(slave_fd)
    assert len(servers) == 1
    server = servers[0]
    assert {name: getattr(server, name) for name in expected} == expected


@pytest.mark.parametrize('tool', ['server', 'tcp_to_rtu_gw'])
@pytest.mark.parametrize('host', ['::1', '::', 'fe80::1%eth0'])
def test_ipv6_host_needs_ipv6_flag(tool: str, host: str, capsys: pytest.CaptureFixture[str]) -> None:
    """An IPv6 -H address without -6: a clear message, not the "address family" error of the IPv4 socket."""
    if tool != 'server':
        pytest.importorskip('serial')
    import importlib
    module = importlib.import_module('pyModbusTCP.tools.' + tool)
    args = ['-H', host] + ([] if tool == 'server' else ['/dev/null'])
    with pytest.raises(SystemExit) as exc:
        module.main(args)
    assert exc.value.code == 2
    assert f'-H {host} is an IPv6 address: add -6' in capsys.readouterr().err


@pytest.mark.parametrize('tool', ['server', 'tcp_to_rtu_gw'])
@pytest.mark.parametrize('host, message', [('127.0.0.1', '-H 127.0.0.1 is an IPv4 address: remove -6'),
                                           ('0.0.0.0', '-H 0.0.0.0 is an IPv4 address: use -H :: (every IPv6')])
def test_ipv4_host_with_ipv6_flag(tool: str, host: str, message: str, capsys: pytest.CaptureFixture[str]) -> None:
    """An IPv4 -H address with -6: a clear message, not the "address family" error of the IPv6 socket."""
    if tool != 'server':
        pytest.importorskip('serial')
    import importlib
    module = importlib.import_module('pyModbusTCP.tools.' + tool)
    with pytest.raises(SystemExit) as exc:
        module.main(['-6', '-H', host] + ([] if tool == 'server' else ['/dev/null']))
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize('tool', ['server', 'tcp_to_rtu_gw'])
def test_dual_stack_needs_ipv6_flag(tool: str, capsys: pytest.CaptureFixture[str]) -> None:
    """--dual-stack without -6: a clear message (an IPv4 socket only takes IPv4 clients), exit status 2."""
    if tool != 'server':
        pytest.importorskip('serial')
    import importlib
    module = importlib.import_module('pyModbusTCP.tools.' + tool)
    args = ['-H', '0.0.0.0', '--dual-stack'] + ([] if tool == 'server' else ['/dev/null'])
    with pytest.raises(SystemExit) as exc:
        module.main(args)
    assert exc.value.code == 2
    assert '--dual-stack needs -6' in capsys.readouterr().err


@pytest.mark.parametrize('tool', ['server', 'tcp_to_rtu_gw'])
@pytest.mark.parametrize('host', [None, '::1', 'localhost'])
def test_dual_stack_needs_the_wildcard_host(tool: str, host: str | None, capsys: pytest.CaptureFixture[str]) -> None:
    """-6 --dual-stack on another host than :: (like the default localhost, ::1 with -6): no IPv4 client could reach
    the server, a clear message instead of a server that silently only accepts IPv6 clients."""
    if tool != 'server':
        pytest.importorskip('serial')
    import importlib
    module = importlib.import_module('pyModbusTCP.tools.' + tool)
    args = ['-6', '--dual-stack'] + ([] if host is None else ['-H', host])
    with pytest.raises(SystemExit) as exc:
        module.main(args + ([] if tool == 'server' else ['/dev/null']))
    assert exc.value.code == 2
    assert f'--dual-stack needs -H :: (every IPv6 and IPv4 interface): on -H {host or "localhost"}' in \
        capsys.readouterr().err


def test_server_tool_dual_stack(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """mbtcp-server -6 [--dual-stack]: the option reaches ModbusServer (IPv6 only without it)."""
    from pyModbusTCP.tools import server as server_tool
    servers: list[ModbusServer] = []

    class RecordedServer(ModbusServer):
        def start(self) -> Any:
            servers.append(self)
            raise ModbusServer.NetworkError('not started (test)')

    monkeypatch.setattr(server_tool, 'ModbusServer', RecordedServer)
    with caplog.at_level(logging.CRITICAL):
        assert server_tool.main(['-6', '-H', '::', '-p', str(free_port())]) == 2
        assert server_tool.main(['-6', '-H', '::', '--dual-stack', '-p', str(free_port())]) == 2
    assert [(s.ipv6, s.dual_stack) for s in servers] == [(True, False), (True, True)]


def test_tcp2rtu_invalid_allow(capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    with pytest.raises(SystemExit) as exc:
        tcp_to_rtu_gw.main(['-A', 'not-an-ip', '/dev/null'])
    assert exc.value.code == 2
    assert 'not an IP address' in capsys.readouterr().err


class RecordingSerial(SilentSerial):
    """A silent serial port that records the frames written on the line."""

    def __init__(self) -> None:
        super().__init__()
        self.written: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.written.append(bytes(data))
        return len(data)


def raw_request(port: int, pdu: bytes, unit_id: int = 1) -> bytes:
    """Send a raw request PDU to a Modbus/TCP server, return the response PDU."""
    with socket.create_connection(('127.0.0.1', port), timeout=5) as sock:
        sock.sendall(struct.pack('>HHHB', 1, 0, len(pdu) + 1, unit_id) + pdu)
        resp = b''
        while len(resp) < 7 or len(resp) < 6 + struct.unpack('>H', resp[4:6])[0]:
            chunk = sock.recv(260)
            if not chunk:
                break
            resp += chunk
        return resp[7:]


@pytest.mark.parametrize('read_only', [False, True])
def test_tcp2rtu_invalid_function_codes(read_only: bool) -> None:
    """A function code 0 or with the exception flag (0x80 to 0xFF) is never written on the bus: exception 0x01."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    serial_port = RecordingSerial()
    worker = tcp_to_rtu_gw.TcpToRtuWorker(serial_port, timeout=0.1, read_only=read_only)  # type: ignore[arg-type]
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    try:
        for pdu in (b'\x00', b'\x81\x00\x00\x00\x01', b'\x83\x00\x00\x00\x01', b'\xff'):
            assert raw_request(tcp_port, pdu) == bytes([pdu[0] | 0x80, 0x01]), pdu.hex()
        assert serial_port.written == []
        # a valid read request still reaches the line (no answer from the slave: exception 0x0B)
        assert raw_request(tcp_port, b'\x03\x00\x00\x00\x01') == b'\x83\x0b'
        assert len(serial_port.written) == 1
    finally:
        worker.stop()
        srv.stop()
        thread.join(5.0)


def test_tcp2rtu_request_size_ok() -> None:
    """A request of a standard function has exactly the size of its fields: no byte missing, no byte after them."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools._rtu import request_size_ok
    cases = [
        # fixed size: the reads, the single writes, mask write register
        ('0300000001', True), ('030000000100', False), ('03000000', False), ('0100000010', True),
        ('0600010005', True), ('0600010005deadbeef', False), ('05000100', False), ('16000a00ff0000', True),
        ('16000a00ff000000', False),
        # the functions of the serial line without data, read FIFO queue
        ('07', True), ('0700', False), ('0b', True), ('0c', True), ('11', True), ('1100', False),
        ('180001', True), ('18000100', False),
        # byte count and its data
        ('0f000000030105', True), ('0f00000003010500', False), ('0f000000030205', False), ('0f0000000301', False),
        ('0f00000003', False), ('10000000020400010002', True), ('1000000002040001000200', False),
        ('1000000005', False), ('170000000300100001020001', True), ('17000000030010000102000100', False),
        ('1700000003001000', False),
        # the byte count matches the quantity written (not its range: left to the slave)
        ('0f00000009020501', True), ('0f0000000902050100', False), ('0f000000080105', True),
        ('0f0000000901ff', False), ('10000000010400010002', False), ('100000000000', True),
        ('17000000030010000104000a000b', False), ('1700000003001000020400010002', True),
        # file records: their own format
        ('14070600010000000a', True), ('14070600010000000a00', False), ('14070500010000000a', False),
        ('150906000100000001abcd', True), ('150906000100000001abcdef', False),
        # read device identification: MEI type, read code, object id
        ('2b0e0100', True), ('2b0e010000', False), ('2b0e01', False),
        # a size unknown to the gateway: as is (diagnostics, another MEI type, a vendor function)
        ('0800000000', True), ('08000012345678', True), ('2b0d0102030405', True), ('41', True), ('41010203', True),
    ]
    for pdu, expected in cases:
        assert request_size_ok(bytes.fromhex(pdu)) is expected, pdu


@pytest.mark.parametrize('kwargs', [{}, {'functions': 'all'}])
def test_tcp2rtu_no_hidden_frame_after_the_quantity(kwargs: dict[str, Any]) -> None:
    """A write whose byte count doesn't match its quantity is refused (0x03), never written on the serial line.

    A slave that ends a frame by the quantity written (2 bytes a register for 0x10), instead of the byte count, would
    take the rest of the data for the next frame. With the 2 bytes after the data of the quantity chosen so that the CRC
    of the gateway ends that next frame, it's a request to any slave, for any function (here a diagnostics 0x08 to
    the slave 2, restart communications), hidden behind a write that --functions allows.
    """
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    from pyModbusTCP.utils import crc16
    if kwargs.get('functions') == 'all':
        kwargs = {'functions': FunctionFilter.parse('all')}
    hidden = bytes.fromhex('020800010000')
    for value in range(0x10000):
        # write 1 register to the slave 1, the byte count of the data and the hidden frame
        head = bytes.fromhex('011000000001') + bytes([2 + 2 + len(hidden)]) + bytes.fromhex('002a')
        body = head + value.to_bytes(2, 'big') + hidden
        if crc16(body) == crc16(hidden):
            break
    else:  # pragma: no cover
        pytest.fail('no 2 bytes for the CRC of the hidden frame')
    serial_port = RecordingSerial()
    worker = tcp_to_rtu_gw.TcpToRtuWorker(serial_port, timeout=0.1, **kwargs)  # type: ignore[arg-type]
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    try:
        assert raw_request(tcp_port, body[1:]) == b'\x90\x03'
        assert serial_port.written == []
    finally:
        worker.stop()
        srv.stop()
        thread.join(5.0)


@pytest.mark.parametrize('kwargs', [{'read_only': True}, {}, {'functions': 'all'}])
def test_tcp2rtu_no_hidden_frame(kwargs: dict[str, Any]) -> None:
    """The bytes after a request never reach the serial line: exception 0x03 (illegal data value).

    The PDU of a request is written in one RTU frame, with a CRC at its end. A slave that ends a frame by its size
    (and not by the silence of 3.5 chars) would take bytes after a request for the next frame: here a write to the
    slave 5 behind a read of the slave 1, through a read-only gateway.
    """
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    if kwargs.get('functions') == 'all':
        kwargs = {'functions': FunctionFilter.parse('all')}
    serial_port = RecordingSerial()
    worker = tcp_to_rtu_gw.TcpToRtuWorker(serial_port, timeout=0.1, **kwargs)  # type: ignore[arg-type]
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    try:
        read = bytes.fromhex('0300000001')
        # the CRC that ends the frame of the read for the slave 1, then the frame of a write for the slave 5
        hidden = rtu_frame(1, read)[-2:] + rtu_frame(5, bytes.fromhex('060000beef'))
        for pdu in (read + hidden, read + b'\x00', bytes.fromhex('2b0e0100') + hidden, read[:4]):
            assert raw_request(tcp_port, pdu) == bytes([pdu[0] | 0x80, 0x03]), pdu.hex()
        assert serial_port.written == []
        # the same request without the extra bytes reaches the line (no answer from the slave: exception 0x0B)
        assert raw_request(tcp_port, read) == b'\x83\x0b'
        assert serial_port.written == [rtu_frame(1, read)]
    finally:
        worker.stop()
        srv.stop()
        thread.join(5.0)


def test_tcp2rtu_broadcast_no_hidden_frame() -> None:
    """A broadcast with bytes after its fields (or missing ones) is refused (0x03), never written on the bus."""
    pytest.importorskip('serial')
    port = TimedSerial()
    with broadcast_gateway(port, broadcast_delay=0.0) as tcp_port:
        with ModbusClient(host='127.0.0.1', port=tcp_port, unit_id=0, timeout=3.0) as c:
            for pdu in ('060001000adeadbeef', '1000000005', '0f00007fff', '10000000020400010002ff', '16000a00ff000000'):
                assert c.custom_request(bytes.fromhex(pdu)) is None and c.last_except == 0x03, pdu
            assert c.custom_request(bytes.fromhex('060001000a')) == bytes.fromhex('060001000a')
        wait_writes(port, 1)
        assert [frame for _, frame in port.writes] == [rtu_frame(0, bytes.fromhex('060001000a'))]


def test_tcp2rtu_broadcast_error() -> None:
    """The content of a broadcast is checked like a slave would check it: 0, or the exception code of a slave."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools.tcp_to_rtu_gw import broadcast_error
    cases = [
        # write single coil: 0x0000 or 0xFF00 only
        ('050001ff00', 0), ('0500010000', 0), ('0500001234', 0x03), ('05000100ff', 0x03), ('050001ff', 0x03),
        # write single register, mask write register: any value
        ('060001ffff', 0), ('16000a00ff0000', 0),
        # write multiple coils: 1 to 1968 coils, (quantity + 7) // 8 bytes, the range in 0 to 65535
        ('0f000000030105', 0), ('0f00007fff0105', 0x03), ('0f0000000001ff', 0x03), ('0f000000090105', 0x03),
        ('0f000007b0f6' + 'ff' * 246, 0), ('0f000007b1f6' + 'ff' * 246, 0x03), ('0ffff8000902ffff', 0x02),
        ('0fffff00010101', 0),
        # write multiple registers: 1 to 123 registers, 2 bytes each, the range in 0 to 65535
        ('10000000020400010002', 0), ('1000000003020001', 0x03), ('100000000000', 0x03),
        ('100000007bf6' + '00' * 246, 0), ('100000007cf8' + '00' * 248, 0x03), ('10ffff00020400010002', 0x02),
        # write file record: its format; the size of each function
        ('150906000100000001abcd', 0), ('15', 0x03), ('1000000005', 0x03), ('060001000adeadbeef', 0x03),
    ]
    for pdu, expected in cases:
        assert broadcast_error(bytes.fromhex(pdu)) == expected, pdu


def test_tcp2rtu_broadcast_invalid_content() -> None:
    """A broadcast that every slave would refuse gets the exception of a slave, never a success, never the bus."""
    pytest.importorskip('serial')
    port = TimedSerial()
    with broadcast_gateway(port, broadcast_delay=0.0) as tcp_port:
        with ModbusClient(host='127.0.0.1', port=tcp_port, unit_id=0, timeout=3.0) as c:
            for pdu, exp_code in (('0500001234', 0x03), ('0f00007fff0105', 0x03), ('0f0000000001ff', 0x03),
                                  ('1000000003020001', 0x03), ('100000000000', 0x03), ('10ffff00020400010002', 0x02)):
                assert c.custom_request(bytes.fromhex(pdu)) is None and c.last_except == exp_code, pdu
            # the library client never sends them: its broadcasts are valid ones
            assert c.write_single_coil(1, True, broadcast=True)
            assert c.write_multiple_registers(10, [1, 2], broadcast=True)
        wait_writes(port, 2)
        expected = [rtu_frame(0, bytes.fromhex('050001ff00')), rtu_frame(0, bytes.fromhex('10000a00020400010002'))]
        assert [frame for _, frame in port.writes] == expected


def test_tcp2rtu_fair_queue_round_robin() -> None:
    """The requests are served in turn by client host, each host in the order of its requests."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    q = tcp_to_rtu_gw.FairQueue(maxsize=8)
    queries = {}
    for name in ('a1', 'a2', 'a3', 'b1', 'c1', 'b2'):
        queries[name] = tcp_to_rtu_gw.RtuQuery(host=name[0])
        q.put(queries[name])
    assert q.qsize() == 6
    order = [q.get(timeout=0) for _ in range(6)]
    assert order == [queries[n] for n in ('a1', 'b1', 'c1', 'a2', 'b2', 'a3')]
    with pytest.raises(queue.Empty):
        q.get_nowait()
    for _ in range(8):
        q.put(tcp_to_rtu_gw.RtuQuery(host='x'))
    with pytest.raises(queue.Full):
        q.put(tcp_to_rtu_gw.RtuQuery(host='y'))


def test_tcp2rtu_fair_share_between_several_flooding_hosts() -> None:
    """Several hosts that flood the gateway can't take every turn of the serial line: the requests of another host
    still reach it (the slave doesn't answer: exception 0x0B, never 0x0A "gateway path unavailable")."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    worker = tcp_to_rtu_gw.TcpToRtuWorker(SilentSerial(), timeout=0.2)  # type: ignore[arg-type]
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, functions={}, fallback=worker.relay_request)
    _, tcp_port = srv.start()
    stop = threading.Event()
    request = struct.pack('>HHHBBHH', 1, 0, 6, 1, 0x03, 0, 1)

    def flood(sock: socket.socket) -> None:
        sock.settimeout(10)
        try:
            while not stop.is_set():
                sock.sendall(request)
                if len(sock.recv(64)) < 9:
                    return
        except OSError:
            return

    flood_socks: list[socket.socket] = []
    threads: list[threading.Thread] = []
    try:
        # 4 flooding hosts with 4 connections each: they could fill a plain FIFO of the size of the queue
        flood_socks = [connect_from(f'127.0.0.{i}', tcp_port) for i in (2, 3, 4, 5) for _ in range(4)]
        threads = [threading.Thread(target=flood, args=(sock,), daemon=True) for sock in flood_socks]
        for t in threads:
            t.start()
        time.sleep(0.5)
        # 1 turn of each flooding host (0.2 s each) before the request of 127.0.0.1, at most
        c = ModbusClient(host='127.0.0.1', port=tcp_port, timeout=5.0)
        for _ in range(3):
            assert c.read_holding_registers(0, 1) is None
            assert c.last_except == 0x0B
        c.close()
    finally:
        stop.set()
        for t in threads:
            t.join(10.0)
        for sock in flood_socks:
            sock.close()
        worker.stop()
        srv.stop()
        thread.join(5.0)


def test_tcp2rtu_cancelled_request_is_not_sent() -> None:
    """A request that nobody waits for anymore (session timeout) never holds the serial line."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import tcp_to_rtu_gw
    serial_port = RecordingSerial()
    worker = tcp_to_rtu_gw.TcpToRtuWorker(serial_port, timeout=0.1)  # type: ignore[arg-type]
    query = tcp_to_rtu_gw.RtuQuery(host='h')
    query.request.build(raw_pdu=b'\x03\x00\x00\x00\x01', slave_address=1)
    query.cancelled = True
    worker.rtu_queries_q.put(query)
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    try:
        assert query.completed.wait(5.0)
        assert serial_port.written == []
    finally:
        worker.stop()
        thread.join(5.0)


@pytest.mark.parametrize('tool, args, error', [
    ('tcp_to_rtu_gw', ['-b', '0'], '-b/--baudrate'),
    ('rtu_scan', ['-b', '9600,0'], '-b/--baudrate'),
    ('rtu_scan', ['-a', '0'], '-a/--address'),
    ('rtu_scan', ['-a', '1-248'], '-a/--address'),
    ('rtu_scan', ['-a', '10-2'], 'empty range'),
    ('rtu_scan', ['--parity', 'N,X'], 'invalid parity'),
    ('rtu_scan', ['--stopbits', '1.5'], 'invalid stop bits'),
    ('rtu_scan', ['-F', '5'], '-F/--function'),
    ('rtu_scan', ['-t', '0'], '-t/--timeout'),
    ('rtu_scan', ['--rs485-rts-tx', 'low'], '--rs485-rts-tx needs --rs485'),
    ('tcp_to_rtu_gw', ['-t', '-1'], '-t/--timeout'),
    ('tcp_to_rtu_gw', ['-t', 'nan'], '-t/--timeout'),
    ('tcp_to_rtu_gw', ['-e', '0'], '-e/--eof'),
    ('rtu_to_tcp_gw', ['-b', '-9600'], '-b/--baudrate'),
    ('rtu_to_tcp_gw', ['-a', '0'], '-a/--address'),
    ('rtu_to_tcp_gw', ['-a', '248'], '-a/--address'),
    ('rtu_to_tcp_gw', ['-e', 'inf'], '-e/--eof'),
    ('rtu_to_tcp_gw', ['-t', '0'], '-t/--timeout'),
    ('rtu_to_tcp_gw', ['-t', '3600'], '-t/--timeout'),
    ('tcp_to_rtu_gw', ['--rs485-rts-tx', 'low'], '--rs485-rts-tx needs --rs485'),
    ('tcp_to_rtu_gw', ['--rs485', '--rs485-rts-rx', 'medium'], '--rs485-rts-rx'),
    ('tcp_to_rtu_gw', ['--rs485', '--rs485-delay-before-tx', '0.5'], '--rs485-delay-before-tx'),
    ('rtu_to_tcp_gw', ['--rs485-delay-before-rx', '0.001'], '--rs485-delay-before-rx needs --rs485'),
    ('rtu_to_tcp_gw', ['--rs485', '--rs485-delay-before-rx', '-1'], '--rs485-delay-before-rx'),
    ('tcp_to_rtu_gw', ['--functions', '3,x'], '--functions'),
    ('tcp_to_rtu_gw', ['--functions', '0x80'], 'out of 1 to 127'),
    ('tcp_to_rtu_gw', ['--functions', '3/1'], 'only the function 0x2B has a MEI type'),
    ('tcp_to_rtu_gw', ['--functions', ''], 'empty function code'),
    ('tcp_to_rtu_gw', ['--functions', '3', '--read-only'], 'not allowed with argument'),
    ('tcp_to_rtu_gw', ['--ipv6-host-prefix', '0'], '--ipv6-host-prefix'),
    ('tcp_to_rtu_gw', ['--ipv6-host-prefix', '129'], '--ipv6-host-prefix'),
    ('tcp_to_rtu_gw', ['--ipv6-host-prefix', '/64'], '--ipv6-host-prefix'),
    ('tcp_to_rtu_gw', ['--max-connections', '0'], '--max-connections'),
    ('tcp_to_rtu_gw', ['--max-connections-per-host', 'x'], '--max-connections-per-host'),
    ('rtu_to_tcp_gw', ['-u', '256'], '-u/--unit-id'),
    ('rtu_to_tcp_gw', ['-u', 'one'], '-u/--unit-id'),
])
def test_gateway_invalid_args(tool: str, args: list[str], error: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Invalid serial settings are refused at startup (they made the gateway crash, or fail at each request)."""
    pytest.importorskip('serial')
    import importlib
    module = importlib.import_module('pyModbusTCP.tools.' + tool)
    with pytest.raises(SystemExit) as exc:
        module.main(args + ['/dev/null'])
    assert exc.value.code == 2
    assert error in capsys.readouterr().err


def test_tcp2rtu_function_filter() -> None:
    """--functions: parse, match (0x2B by MEI type), log text; --read-only is a shortcut, exclusive with it."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools._common import DEFAULT_FUNCTIONS, READ_ONLY_FUNCTIONS
    from pyModbusTCP.tools.tcp_to_rtu_gw import TcpToRtuWorker
    flt = FunctionFilter.parse(' 1, 0x03 ,16,0x2B, 43/13 ')
    assert flt == FunctionFilter(frozenset({1, 3, 16}), frozenset({0x0E, 0x0D}))
    assert flt.text() == '0x01, 0x03, 0x10, 0x2B/0x0D, 0x2B/0x0E'
    assert flt.allows(b'\x03\x00\x00\x00\x01') and not flt.allows(b'\x06\x00\x00\x00\x01')
    assert flt.allows(b'\x2b\x0d') and not flt.allows(b'\x2b\x0c') and not flt.allows(b'\x2b')
    assert FunctionFilter.parse('ALL').codes is None and FunctionFilter.parse('all').allows(b'\x5a')
    assert FunctionFilter.parse('all').text() == 'every function'
    assert DEFAULT_FUNCTIONS.text() == '0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x0F, 0x10, 0x16, 0x17, 0x2B/0x0E'
    assert READ_ONLY_FUNCTIONS.text() == '0x01, 0x02, 0x03, 0x04, 0x2B/0x0E'
    for bad in ('0', '128', '3,,4', 'x', '0x2B/256', '6/1'):
        with pytest.raises(ValueError):
            FunctionFilter.parse(bad)
    with pytest.raises(ValueError):
        FunctionFilter(frozenset({0x2B}))
    worker = TcpToRtuWorker(SilentSerial())  # type: ignore[arg-type]
    assert worker.functions == DEFAULT_FUNCTIONS
    assert TcpToRtuWorker(SilentSerial(), read_only=True).functions == READ_ONLY_FUNCTIONS  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        TcpToRtuWorker(SilentSerial(), read_only=True, functions=DEFAULT_FUNCTIONS)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        TcpToRtuWorker(SilentSerial(), functions='1,2')  # type: ignore[arg-type]
    # the client hosts that share the serial line: IPv6 clients by network of ipv6_host_prefix bits
    assert TcpToRtuWorker(SilentSerial()).ipv6_host_prefix == 64  # type: ignore[arg-type]
    assert TcpToRtuWorker(SilentSerial(), ipv6_host_prefix=128).ipv6_host_prefix == 128  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        TcpToRtuWorker(SilentSerial(), ipv6_host_prefix=0)  # type: ignore[arg-type]
    # the host key of a request follows the prefix
    from pyModbusTCP.server import Request, RequestContext
    from pyModbusTCP.server.session import ClientInfo
    for prefix, expected in ((64, '2001:db8:1:2::/64'), (128, '2001:db8:1:2::7/128')):
        worker = TcpToRtuWorker(SilentSerial(), ipv6_host_prefix=prefix)  # type: ignore[arg-type]
        hosts: list[str] = []

        def relay(req: Request, host: str = '', hosts: list[str] = hosts) -> bytes:
            hosts.append(host)
            return b'\x03\x00'

        worker._relay = relay  # type: ignore[method-assign]
        ctx = RequestContext(client=ClientInfo('2001:db8:1:2::7', 50000), unit_id=1, function_code=3)
        worker.relay_request(Request(pdu=b'\x03\x00\x00\x00\x01', ctx=ctx, store=MemoryStore(0)))
        assert hosts == [expected]


def test_gateway_api_checks() -> None:
    pytest.importorskip('serial')
    from pyModbusTCP.tools import _rtu, rtu_to_tcp_gw
    with pytest.raises(ValueError):
        _rtu.t35(0, 8, 'N', 1)
    for address in (0, 248, 255):
        with pytest.raises(ValueError):
            rtu_to_tcp_gw.RtuToTcpWorker(SilentSerial(), ModbusClient(), slave_address=address)  # type: ignore


def test_gateway_rs485_settings() -> None:
    """The --rs485-* options give the RS485Settings of pyserial; a level not given is the one of the driver, if any."""
    pytest.importorskip('serial')
    import argparse

    from pyModbusTCP.tools import _common

    parser = argparse.ArgumentParser()
    _common.add_rs485_args(parser)
    assert _common.rs485_settings(parser.parse_args([])) is None
    # no RS-485 mode in the driver: RTS high to send, low to receive (pyserial and Windows)
    setup = _common.rs485_settings(parser.parse_args(['--rs485']))
    assert setup is not None
    st = setup.settings
    assert (st.rts_level_for_tx, st.rts_level_for_rx) == (True, False)
    assert (st.delay_before_tx, st.delay_before_rx) == (None, None)
    assert not st.loopback  # no echo of the frames sent
    assert setup.text() == 'RTS high on tx, low on rx, delay before tx driver, before rx driver'
    # RS-485 mode already set in the driver (device tree): its levels are kept
    setup = _common.rs485_settings(parser.parse_args(['--rs485']), driver_levels=(False, True))
    assert setup is not None
    assert (setup.settings.rts_level_for_tx, setup.settings.rts_level_for_rx) == (False, True)
    assert setup.text().startswith('RTS low (driver) on tx, high (driver) on rx')
    # the command line wins over the driver, level by level
    setup = _common.rs485_settings(parser.parse_args(['--rs485', '--rs485-rts-tx', 'high']),
                                   driver_levels=(False, True))
    assert setup is not None
    assert (setup.settings.rts_level_for_tx, setup.settings.rts_level_for_rx) == (True, True)
    assert setup.text().startswith('RTS high on tx, high (driver) on rx')
    setup = _common.rs485_settings(parser.parse_args(
        ['--rs485', '--rs485-rts-tx', 'low', '--rs485-rts-rx', 'high',
         '--rs485-delay-before-tx', '0.002', '--rs485-delay-before-rx', '0']))
    assert setup is not None
    st = setup.settings
    assert (st.rts_level_for_tx, st.rts_level_for_rx) == (False, True)
    assert (st.delay_before_tx, st.delay_before_rx) == (0.002, 0.0)
    assert setup.text() == 'RTS low on tx, high on rx, delay before tx 0.002 s, before rx 0.000 s'


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='RS-485 ioctl of Linux')
def test_gateway_driver_rts_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    """The RTS levels of a RS-485 mode already set in the driver are read with the TIOCGRS485 ioctl."""
    pytest.importorskip('serial')
    import fcntl

    from serial import serialposix

    from pyModbusTCP.tools import _common

    class Port:
        def fileno(self) -> int:
            return 42

    def fake_ioctl(flags: int) -> object:
        def ioctl(fd: int, request: int, buf: list[int]) -> int:
            assert (fd, request) == (42, serialposix.TIOCGRS485)
            buf[0] = flags
            return 0
        return ioctl

    on, tx, rx = (serialposix.SER_RS485_ENABLED, serialposix.SER_RS485_RTS_ON_SEND,
                  serialposix.SER_RS485_RTS_AFTER_SEND)
    for flags, levels in ((on | tx, (True, False)), (on | rx, (False, True)), (on, (False, False)),
                          (tx | rx, None)):  # mode disabled: its flags are meaningless
        monkeypatch.setattr(fcntl, 'ioctl', fake_ioctl(flags))
        assert _common.driver_rts_levels(Port()) == levels  # type: ignore[arg-type]

    def no_rs485(fd: int, request: int, buf: list[int]) -> int:
        raise OSError(25, 'Inappropriate ioctl for device')

    monkeypatch.setattr(fcntl, 'ioctl', no_rs485)
    assert _common.driver_rts_levels(Port()) is None  # type: ignore[arg-type]


class RS485Port:
    """A serial port that accepts its RS-485 mode, or refuses it like pyserial (ValueError or NotImplementedError)."""

    port = '/dev/ttyFAKE'

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.mode: object = None

    @property
    def rs485_mode(self) -> object:
        return self.mode

    @rs485_mode.setter
    def rs485_mode(self, settings: object) -> None:
        if self.error is not None:
            raise self.error
        self.mode = settings


def test_gateway_apply_rs485() -> None:
    pytest.importorskip('serial')
    from serial.rs485 import RS485Settings

    from pyModbusTCP.tools import _common

    settings = RS485Settings(rts_level_for_tx=False, rts_level_for_rx=True)
    port = RS485Port()
    _common.apply_rs485(port, settings)  # type: ignore[arg-type]
    assert port.rs485_mode is settings
    # refused by the driver (Linux, Windows) or not supported (macOS): a ValueError, the gateways exit with code 2
    with pytest.raises(ValueError, match='refused by the serial driver of /dev/ttyFAKE'):
        _common.apply_rs485(RS485Port(ValueError('Failed to set RS485 mode')), settings)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='not supported on this platform'):
        _common.apply_rs485(RS485Port(NotImplementedError('RS485')), settings)  # type: ignore[arg-type]


@pytest.mark.skipif(os.name == 'nt', reason='needs a pseudo-terminal (POSIX only)')
@pytest.mark.parametrize('tool', ['tcp_to_rtu_gw', 'rtu_to_tcp_gw'])
def test_gateway_rs485_refused(tool: str, caplog: pytest.LogCaptureFixture) -> None:
    """A pseudo-terminal has no RS-485 mode: the gateway stops at startup with the exit code 2."""
    pytest.importorskip('serial')
    import importlib
    module = importlib.import_module('pyModbusTCP.tools.' + tool)
    master_fd, slave_fd = os.openpty()
    try:
        with caplog.at_level(logging.CRITICAL):
            assert module.main(['--rs485', '-p', str(free_port()), os.ttyname(slave_fd)]) == 2
        assert 'RS-485 mode' in caplog.text
    finally:
        os.close(master_fd)
        os.close(slave_fd)


@pytest.fixture
def pty_device() -> Iterator[str]:
    """The path of a pseudo-terminal, a serial port for the tools."""
    pytest.importorskip('serial')
    if not hasattr(os, 'openpty'):
        pytest.skip('no pseudo-terminal on this OS')
    master_fd, slave_fd = os.openpty()
    try:
        yield os.ttyname(slave_fd)
    finally:
        os.close(master_fd)
        os.close(slave_fd)


@pytest.mark.parametrize(('tool', 'args'), [
    ('tcp_to_rtu_gw', ['-p', 'PORT', 'DEVICE']),
    ('rtu_to_tcp_gw', ['DEVICE']),
    ('rtu_scan', ['-b', '9600', '-a', '1', '-t', '0.05', 'DEVICE']),
    ('client', ['-t', '0.05', '--serial', 'DEVICE', 'read-holding', '0']),
])
def test_serial_port_in_use(tool: str, args: list[str], pty_device: str, caplog: pytest.LogCaptureFixture,
                            capsys: pytest.CaptureFixture[str]) -> None:
    """No tool shares a serial port that another one uses: two masters would mix their frames on the line."""
    import importlib

    from pyModbusTCP.tools import _rtu
    module = importlib.import_module('pyModbusTCP.tools.' + tool)
    values = {'DEVICE': pty_device, 'PORT': str(free_port())}
    with _rtu.open_serial(pty_device):
        with caplog.at_level(logging.CRITICAL):
            assert module.main([values.get(arg, arg) for arg in args]) == 1
        assert 'is already used by another program' in caplog.text + capsys.readouterr().err
    # free again once closed
    _rtu.open_serial(pty_device).close()


def test_serial_port_locked_again_after_reopen(pty_device: str) -> None:
    """A gateway that reopens a lost port gets the lock again, or waits while another program uses the port."""
    from serial import SerialException

    from pyModbusTCP.tools import _rtu
    link = _rtu.SerialLink(_rtu.open_serial(pty_device), None, logging.getLogger('test'))
    try:
        link._close_port()
        with _rtu.open_serial(pty_device):
            link._last_reopen_try = -_rtu.RECONNECT_DELAY
            assert not link._ensure_port_open()
        link._last_reopen_try = -_rtu.RECONNECT_DELAY
        assert link._ensure_port_open()
        with pytest.raises(SerialException, match='already used'):
            _rtu.open_serial(pty_device)
    finally:
        link.serial_port.close()


def test_serial_port_lost_log(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """A port that stays lost, or that comes and goes, doesn't fill the log: each message once per interval at most,
    with its count. The failed attempts are logged before the success."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import _rtu

    class LostPort(SilentSerial):
        port = 'lost'
        is_open = False
        back = False

        def open(self) -> None:
            if not self.back:
                raise OSError(2, 'No such file or directory')
            self.is_open = True

        def close(self) -> None:
            self.is_open = False

    monkeypatch.setattr(_rtu, 'RECONNECT_DELAY', 0.0)
    port = LostPort()
    link = _rtu.SerialLink(port, None, logging.getLogger('mbtcp-test'))  # type: ignore[arg-type]
    with caplog.at_level(logging.INFO, logger='mbtcp-test'):
        for _ in range(5):
            assert not link._ensure_port_open()
        port.back = True
        for _ in range(4):
            assert link._ensure_port_open()
            link._on_io_error(OSError(5, 'Input/output error'))
        flush_log_throttles(link)
    lost, io_error = "FileNotFoundError(2, 'No such file or directory')", "OSError(5, 'Input/output error')"
    assert [r.getMessage() for r in caplog.records] == [
        f'Unable to reopen serial port lost: 1 attempt(s) (last {lost})',
        f'Unable to reopen serial port lost: 4 attempt(s) (last {lost})',
        'Serial port lost reopened: 1 time(s)',
        f'Serial I/O error: 1 error(s) (port lost, last {io_error})',
        f'Serial I/O error: 3 error(s) (port lost, last {io_error})',
        'Serial port lost reopened: 3 time(s)']


# --- mbtcp-rtu2tcp ---

def rtu_frame(slave: int, pdu: bytes) -> bytes:
    frame = bytes([slave]) + pdu
    return frame + struct.pack('<H', crc16(frame))


@pytest.mark.skipif(os.name == 'nt', reason='needs a pseudo-terminal (POSIX only)')
def test_rtu2tcp_relay(server: tuple[ModbusServer, int]) -> None:
    """A RTU master on a pseudo-terminal reads and writes the TCP server through the gateway (slave 30)."""
    serial = pytest.importorskip('serial')
    from pyModbusTCP.tools import rtu_to_tcp_gw
    srv, tcp_port = server
    srv.store.app.holding_registers.write(0, [0x1234])
    master_fd, slave_fd = os.openpty()
    port = serial.Serial(os.ttyname(slave_fd), baudrate=19200)
    tcp_cli = ModbusClient(host='127.0.0.1', port=tcp_port, timeout=2.0)
    worker = rtu_to_tcp_gw.RtuToTcpWorker(port=port, mbus_cli=tcp_cli, slave_address=30)
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()

    def exchange(frame: bytes, expect_answer: bool = True) -> bytes:
        os.write(master_fd, frame)
        answer = b''
        deadline = time.monotonic() + (3.0 if expect_answer else 0.5)
        while time.monotonic() < deadline:
            os.set_blocking(master_fd, False)
            try:
                answer += os.read(master_fd, 256)
            except BlockingIOError:
                pass
            if answer and len(answer) >= 5 and crc16(answer) == 0:
                break
            time.sleep(0.02)
        return answer

    try:
        wait_input_flushed(worker)
        # read 1 holding register
        assert exchange(rtu_frame(30, bytes.fromhex('0300000001'))) == rtu_frame(30, bytes.fromhex('03021234'))
        # write 1 holding register
        assert exchange(rtu_frame(30, bytes.fromhex('0600010005'))) == rtu_frame(30, bytes.fromhex('0600010005'))
        assert srv.store.app.holding_registers.read(1) == [5]
        # frame for another slave: ignored
        assert exchange(rtu_frame(31, bytes.fromhex('0300000001')), expect_answer=False) == b''
        # broadcast: ignored without --allow-broadcast
        assert exchange(rtu_frame(0, bytes.fromhex('0600020007')), expect_answer=False) == b''
        assert srv.store.app.holding_registers.read(2) == [0]
    finally:
        worker.stop()
        thread.join(5.0)
        port.close()
        tcp_cli.close()
        os.close(master_fd)
        os.close(slave_fd)


def wait_input_flushed(worker: Any, timeout: float = 10.0) -> None:
    """Wait until a rtu2tcp worker has flushed the input buffer of its line, at its start: a frame written before is
    lost. Not a fixed delay: a busy host (like a CI runner) may start the worker thread late, the first frame of a test
    was then discarded (a broadcast lost: the read after it got the old value)."""
    deadline = time.monotonic() + timeout
    while worker._flush_pending:
        assert time.monotonic() < deadline, 'the worker never flushed its input buffer'
        time.sleep(0.01)


@contextlib.contextmanager
def rtu2tcp_gateway(tcp_port: int, **kwargs: Any) -> Generator[tuple[int, Any], None, None]:
    """A rtu2tcp gateway (slave 30) on a pseudo-terminal, relaying to tcp_port: yields (master fd, worker)."""
    serial = pytest.importorskip('serial')
    from pyModbusTCP.tools import rtu_to_tcp_gw
    master_fd, slave_fd = os.openpty()
    os.set_blocking(master_fd, False)
    port = serial.Serial(os.ttyname(slave_fd), baudrate=19200)
    tcp_cli = ModbusClient(host='127.0.0.1', port=tcp_port, timeout=2.0)
    worker = rtu_to_tcp_gw.RtuToTcpWorker(port=port, mbus_cli=tcp_cli, slave_address=30, **kwargs)
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    try:
        wait_input_flushed(worker)
        yield master_fd, worker
    finally:
        worker.stop()
        thread.join(5.0)
        port.close()
        tcp_cli.close()
        os.close(master_fd)
        os.close(slave_fd)


def read_answer(master_fd: int, timeout: float) -> bytes:
    """The bytes written by the gateway on the line within timeout (stops at the first complete frame)."""
    answer = b''
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            answer += os.read(master_fd, 256)
        except BlockingIOError:
            pass
        if len(answer) >= 5 and crc16(answer) == 0:
            break
        time.sleep(0.02)
    return answer


def slow_function(srv: ModbusServer, func_code: int, delay: float) -> list[float]:
    """Make a function of srv answer after delay: returns the list of the times of its calls."""
    handler = srv.functions[func_code]
    calls: list[float] = []

    def slow(req: Any) -> bytes:
        calls.append(time.monotonic())
        time.sleep(delay)
        return handler(req)

    srv.functions[func_code] = slow
    return calls


@pytest.mark.skipif(os.name == 'nt', reason='needs a pseudo-terminal (POSIX only)')
def test_rtu2tcp_broadcast_does_not_block(server: tuple[ModbusServer, int]) -> None:
    """A broadcast to a slow server doesn't block the serial line: the next frames are received on time, one by one."""
    srv, tcp_port = server
    srv.store.app.holding_registers.write(0, [0x1234])
    slow_function(srv, 0x06, 0.5)
    with rtu2tcp_gateway(tcp_port, allow_broadcast=True) as (master_fd, _worker):
        # a broadcast write, then (while the server writes it) a frame for another slave, then a read for the
        # gateway: before, the 2 frames waited in the buffer of the line during the broadcast and were read as one
        # frame, dropped (CRC error), the master got no answer
        # (0.15 s between the frames, all within the 0.5 s of the server: a busy host, like a CI runner, may wake the
        # worker late, the frames must not come so close that the worker reads 2 of them as one)
        os.write(master_fd, rtu_frame(0, bytes.fromhex('0600020007')))
        time.sleep(0.15)
        os.write(master_fd, rtu_frame(31, bytes.fromhex('0300000001')))
        time.sleep(0.15)
        os.write(master_fd, rtu_frame(30, bytes.fromhex('0300020001')))
        # the read is sent after the broadcast (the order of the bus): it sees its value
        assert read_answer(master_fd, 3.0) == rtu_frame(30, bytes.fromhex('03020007'))


def test_rtu2tcp_broadcast_backlog(caplog: pytest.LogCaptureFixture) -> None:
    """Broadcasts faster than the server: BROADCAST_BACKLOG wait for it (plus the one in progress), the next ones are
    dropped (logged), never queued without limit; the waiting ones are sent in the order of the bus.

    No serial line here: the frames are given to the worker one by one (on a pseudo-terminal, the timers of a busy
    host can merge 2 frames sent close together into one, dropped for its CRC), and the server answers only when the
    test releases it.
    """
    pytest.importorskip('serial')
    from pyModbusTCP.tools import _rtu, rtu_to_tcp_gw
    backlog = rtu_to_tcp_gw.BROADCAST_BACKLOG
    started, release = threading.Event(), threading.Event()
    sent: list[bytes] = []

    class BlockedClient:
        """A Modbus/TCP client whose server answers only once released."""
        timeout = 2.0

        def custom_request(self, pdu: bytes) -> bytes:
            sent.append(pdu)
            started.set()
            release.wait(5.0)
            return pdu

    worker = rtu_to_tcp_gw.RtuToTcpWorker(
        SilentSerial(), BlockedClient(), slave_address=30, allow_broadcast=True)  # type: ignore[arg-type]
    pdus = [bytes.fromhex('06%04x0001' % (10 + n)) for n in range(backlog + 4)]

    def receive(pdu: bytes) -> None:
        worker.request = _rtu.ModbusRTUFrame(rtu_frame(0, pdu))
        worker.handle_request()

    try:
        with caplog.at_level(logging.WARNING, logger='mbtcp-rtu2tcp'):
            # the first one is taken by the relay thread at once (in progress, the server doesn't answer yet)
            receive(pdus[0])
            assert started.wait(5.0)
            # the next ones wait for the server: backlog of them, the others are dropped
            for pdu in pdus[1:]:
                receive(pdu)
        assert worker._jobs.qsize() == backlog
        assert any('Broadcast dropped' in r.getMessage() for r in caplog.records)
    finally:
        # the count not logged yet: else its timer logs it 10 s later, during another test
        worker._bcast_dropped_log.flush()
        release.set()
        worker.stop()
        assert worker._relay_thread is not None
        worker._relay_thread.join(5.0)
    # the one in progress, then the waiting ones, in the order of the bus; never the dropped ones
    assert sent == pdus[:backlog + 1]


@pytest.mark.parametrize('port_lost', [False, True])
def test_rtu2tcp_stop_from_a_signal_handler(port_lost: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """The SIGTERM handler calls stop() in the thread of the serial loop, between any 2 lines of its code: it never
    waits for a lock held by the code it interrupts (a request being queued, the wait for a lost port)."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import _rtu, rtu_to_tcp_gw

    class EchoClient:
        timeout = 0.1

        def custom_request(self, pdu: bytes) -> bytes:
            return pdu

    worker = rtu_to_tcp_gw.RtuToTcpWorker(SilentSerial(), EchoClient(), slave_address=30)  # type: ignore[arg-type]
    worker.request = _rtu.ModbusRTUFrame(rtu_frame(30, bytes.fromhex('0600010001')))
    monkeypatch.setattr(rtu_to_tcp_gw, 'RECONNECT_DELAY', 0.01)
    monkeypatch.setattr(worker, '_ensure_port_open', lambda: False)
    interrupted: list[str] = []

    def interrupt(frame: FrameType, event: str, _arg: Any) -> Any:
        # like a signal handler: runs in this thread, before the next line (this function itself is not traced)
        if event == 'line':
            interrupted.append(frame.f_code.co_name)
            worker.stop()
        return interrupt

    def serial_loop() -> None:
        sys.settrace(interrupt)
        try:
            if port_lost:
                worker.run()
            else:
                worker.handle_request()
        finally:
            sys.settrace(None)

    # a daemon thread: a deadlock fails the test, it doesn't block the others
    thread = threading.Thread(target=serial_loop, daemon=True)
    thread.start()
    thread.join(5.0)
    assert not thread.is_alive(), f'blocked by stop() called in {interrupted[-1]}()'
    assert ('run' if port_lost else '_submit') in interrupted


def test_rtu2tcp_client_never_closed_while_the_relay_uses_it() -> None:
    """At the end, the Modbus/TCP client is closed only once the relay thread is done (ModbusClient is not
    thread-safe): a request held longer than the bound of the wait of run() is never broken by a close()."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import _rtu, rtu_to_tcp_gw
    started, release = threading.Event(), threading.Event()

    class BlockedClient:
        """A Modbus/TCP client whose request lasts until released, its close() calls are counted."""
        timeout = 0.05
        closed = 0

        def custom_request(self, pdu: bytes) -> bytes:
            started.set()
            release.wait(10.0)
            return pdu

        def close(self) -> None:
            self.closed += 1

    client = BlockedClient()
    worker = rtu_to_tcp_gw.RtuToTcpWorker(
        SilentSerial(), client, slave_address=30, allow_broadcast=True)  # type: ignore[arg-type]
    try:
        assert not worker.relay_running
        # a broadcast: the relay thread takes it, its request is held
        worker.request = _rtu.ModbusRTUFrame(rtu_frame(0, bytes.fromhex('0600010001')))
        worker.handle_request()
        assert started.wait(5.0)
        # the end of run(): its wait for the relay thread ((4 + 1) * 0.05 + 1 s) ends before the request
        worker.stop()
        worker.run()
        assert worker.relay_running
        assert worker.close_client() is False and client.closed == 0
    finally:
        release.set()
    assert worker._relay_thread is not None
    worker._relay_thread.join(5.0)
    assert not worker.relay_running
    assert worker.close_client() is True and client.closed == 1


def test_rtu2tcp_stop_with_a_silent_server(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """The stop waits for the relay thread for STOP_DELAY at most, not for the timeout of each waiting broadcast: the
    ones not sent are dropped, with a log, and never sent later by the relay thread."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import _rtu, rtu_to_tcp_gw
    monkeypatch.setattr(rtu_to_tcp_gw, 'STOP_DELAY', 0.2)
    started, release = threading.Event(), threading.Event()
    sent: list[bytes] = []

    class BlockedClient:
        timeout = 60.0

        def custom_request(self, pdu: bytes) -> bytes:
            sent.append(pdu)
            started.set()
            release.wait(20.0)
            return pdu

    worker = rtu_to_tcp_gw.RtuToTcpWorker(
        SilentSerial(), BlockedClient(), slave_address=30, allow_broadcast=True)  # type: ignore[arg-type]
    worker.request = _rtu.ModbusRTUFrame(rtu_frame(0, bytes.fromhex('0600010001')))
    try:
        worker.handle_request()
        assert started.wait(5.0)
        worker.handle_request()
        worker.handle_request()
        worker.stop()
        start = time.monotonic()
        with caplog.at_level(logging.WARNING, logger='mbtcp-rtu2tcp'):
            worker.run()
        assert time.monotonic() - start < 5.0
        assert [r.getMessage() for r in caplog.records] == [
            'Stop: 2 broadcast(s) still waiting for the server, dropped']
    finally:
        release.set()
    assert worker._relay_thread is not None
    worker._relay_thread.join(5.0)
    assert not worker.relay_running
    assert len(sent) == 1


def test_rtu2tcp_failed_requests_log(server: tuple[ModbusServer, int], caplog: pytest.LogCaptureFixture) -> None:
    """An exception of the server or no answer in time is not an error of the gateway: debug mode only. A server not
    reachable is a warning, with a rate limit (a master that polls it can't fill the disk)."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import rtu_to_tcp_gw
    srv, tcp_port = server
    slow_function(srv, 0x04, 0.5)

    def relay(pdu: str, times: int, status: int, timeout: float = 5.0) -> list[logging.LogRecord]:
        caplog.clear()
        with ModbusClient('127.0.0.1', tcp_port, timeout=timeout) as cli:
            worker = rtu_to_tcp_gw.RtuToTcpWorker(SilentSerial(), cli)  # type: ignore[arg-type]
            for _ in range(times):
                assert worker._relay_to_server(bytes.fromhex(pdu)) == (None, status)
            worker._server_error_log.flush()
        return [r for r in caplog.records if r.name == 'mbtcp-rtu2tcp']

    with caplog.at_level(logging.DEBUG, logger='mbtcp-rtu2tcp'):
        records = relay('0300000000', 3, 0x03)  # a quantity of 0: exception 0x03
        assert [r.levelno for r in records] == [logging.DEBUG] * 3
        assert records[0].getMessage() == 'Modbus/TCP exception 0x03 (illegal data value) for function 0x03'
        records = relay('0400000001', 1, 0x0B, timeout=0.1)
        assert [r.levelno for r in records] == [logging.DEBUG]
        assert 'No answer of the Modbus/TCP server in time' in records[0].getMessage()
        # refused at once: a real refused connection takes 2 s on Windows, 50 of them more than the rate limit (10 s)
        with mock.patch.object(socket.socket, 'connect', side_effect=ConnectionRefusedError):
            records = relay('0300000001', 50, 0x0B)
        assert [r.levelno for r in records] == [logging.WARNING] * 2
        assert [r.args['count'] for r in records if isinstance(r.args, dict)] == [1, 49]


@pytest.mark.skipif(os.name == 'nt', reason='needs a pseudo-terminal (POSIX only)')
def test_rtu2tcp_late_response_dropped(server: tuple[ModbusServer, int], caplog: pytest.LogCaptureFixture) -> None:
    """A response ready after the master has sent another frame is not written (it would collide on the bus)."""
    srv, tcp_port = server
    srv.store.app.holding_registers.write(0, [0x1234])
    slow_function(srv, 0x03, 0.5)
    with caplog.at_level(logging.WARNING, logger='mbtcp-rtu2tcp'), rtu2tcp_gateway(tcp_port) as (master_fd, _worker):
        os.write(master_fd, rtu_frame(30, bytes.fromhex('0300000001')))
        # the master gives up before the server answers, it talks to another slave
        time.sleep(0.2)
        os.write(master_fd, rtu_frame(31, bytes.fromhex('0300000001')))
        assert read_answer(master_fd, 1.0) == b''
        # the next request, the master waits for it: answered
        os.write(master_fd, rtu_frame(30, bytes.fromhex('0300000001')))
        assert read_answer(master_fd, 3.0) == rtu_frame(30, bytes.fromhex('03021234'))
    assert any('Response dropped' in r.getMessage() for r in caplog.records)


@pytest.mark.skipif(os.name == 'nt', reason='needs a pseudo-terminal (POSIX only)')
@pytest.mark.parametrize('request_pdu, response_pdu', [
    # read 1 holding register: 2 bytes of data, then a whole RTU frame (write register 0x10 = 0x1234 on slave 5)
    ('0300000001', '0302002a' + rtu_frame(5, bytes.fromhex('0600101234')).hex()),
    # read 1 holding register: a byte count of 2 and 4 bytes of data
    ('0300000001', '0302002a002b'),
    # write single register: the echo, then a byte
    ('0600010005', '060001000500'),
    # read device identification: one object announced, a hidden frame after it
    ('2b0e0100', '2b0e01810000010001' + '41' + rtu_frame(5, bytes.fromhex('0600101234')).hex()),
])
def test_rtu2tcp_no_hidden_frame_in_response(request_pdu: str, response_pdu: str,
                                             caplog: pytest.LogCaptureFixture) -> None:
    """A response of the Modbus/TCP server with bytes after its fields is never written on the serial line (a slave
    that ends a frame by its size would take them for a hidden request): the master gets exception 0x0B."""
    request, response = bytes.fromhex(request_pdu), bytes.fromhex(response_pdu)
    srv = ModbusServer('127.0.0.1', 0, no_block=True, functions={request[0]: lambda _req: response})
    _, tcp_port = srv.start()
    try:
        with caplog.at_level(logging.WARNING, logger='mbtcp-rtu2tcp'), \
                rtu2tcp_gateway(tcp_port) as (master_fd, _worker):
            os.write(master_fd, rtu_frame(30, request))
            assert read_answer(master_fd, 3.0) == rtu_frame(30, bytes([request[0] | 0x80, 0x0B]))
    finally:
        srv.stop()
    assert any('not consistent with the request' in r.getMessage() for r in caplog.records)


@pytest.mark.skipif(os.name == 'nt', reason='needs a pseudo-terminal (POSIX only)')
def test_rtu2tcp_device_id_response_relayed(server: tuple[ModbusServer, int]) -> None:
    """A valid read device identification response (several objects) is still relayed as is."""
    srv, tcp_port = server
    srv.device_id = DeviceIdentification(vendor_name=b'ACME', product_code=b'P1', major_minor_revision=b'1.0')
    with rtu2tcp_gateway(tcp_port) as (master_fd, _worker):
        os.write(master_fd, rtu_frame(30, bytes.fromhex('2b0e0100')))
        answer = read_answer(master_fd, 3.0)
    assert answer[:3] == bytes.fromhex('1e2b0e') and b'ACME' in answer and crc16(answer) == 0


@contextlib.contextmanager
def no_relay_thread(refuse: list[bool]) -> Generator[list[threading.ExceptHookArgs], None, None]:
    """While refuse[0], the relay thread of mbtcp-rtu2tcp can't be started ("can't start new thread", no thread
    left), the other threads can: yields the exceptions that ended a thread."""
    start = threading.Thread.start
    errors: list[threading.ExceptHookArgs] = []

    def start_or_refuse(thread: threading.Thread) -> None:
        if refuse[0] and thread.name == 'mbtcp-rtu2tcp relay':
            raise RuntimeError("can't start new thread")
        start(thread)

    with (mock.patch.object(threading.Thread, 'start', start_or_refuse),
          mock.patch.object(threading, 'excepthook', errors.append)):
        yield errors


@pytest.mark.skipif(os.name == 'nt', reason='needs a pseudo-terminal (POSIX only)')
def test_rtu2tcp_no_relay_thread(server: tuple[ModbusServer, int], caplog: pytest.LogCaptureFixture) -> None:
    """No thread left for the relay thread: a request gets the exception 0x0A (gateway path unavailable) at once, a
    broadcast is dropped, both logged; the next frame tries again, the gateway goes on."""
    srv, tcp_port = server
    srv.store.app.holding_registers.write(0, [0x1234])
    refuse = [True]
    with (no_relay_thread(refuse) as errors, caplog.at_level(logging.ERROR, logger='mbtcp-rtu2tcp'),
          rtu2tcp_gateway(tcp_port, allow_broadcast=True) as (master_fd, worker)):
        os.write(master_fd, rtu_frame(30, bytes.fromhex('0300000001')))
        assert read_answer(master_fd, 3.0) == rtu_frame(30, bytes.fromhex('830a'))
        os.write(master_fd, rtu_frame(0, bytes.fromhex('0600000007')))
        assert read_answer(master_fd, 0.5) == b''
        assert not worker.relay_running
        # resources are back: the next request starts the relay thread
        refuse[0] = False
        os.write(master_fd, rtu_frame(30, bytes.fromhex('0300000001')))
        assert read_answer(master_fd, 3.0) == rtu_frame(30, bytes.fromhex('03021234'))
        assert worker.relay_running
    # the broadcast was dropped: the register keeps its value
    assert srv.store.app.holding_registers.read(0, 1) == [0x1234]
    messages = [r.getMessage() for r in caplog.records if 'relay thread' in r.getMessage()]
    # the first one at once, the broadcast at the stop (in the same interval)
    assert len(messages) == 2, messages
    assert '1 frame(s) (last: function 0x03)' in messages[0]
    assert '1 frame(s) (last: function 0x06)' in messages[1]
    assert errors == []


@pytest.mark.skipif(os.name == 'nt', reason='needs a pseudo-terminal (POSIX only)')
def test_rtu2tcp_no_relay_thread_stop(server: tuple[ModbusServer, int]) -> None:
    """Stop of the gateway when its relay thread could never be started: run() ends cleanly (before, it joined the
    thread not started: RuntimeError, the pending logs were lost)."""
    _srv, tcp_port = server
    # the gateway stops at the end of the with block: an exception of run() would end its thread (errors)
    with (no_relay_thread([True]) as errors,
          rtu2tcp_gateway(tcp_port) as (master_fd, worker)):
        os.write(master_fd, rtu_frame(30, bytes.fromhex('0300000001')))
        assert read_answer(master_fd, 3.0) == rtu_frame(30, bytes.fromhex('830a'))
    assert errors == []
    assert not worker.relay_running


def test_rtu2tcp_filters() -> None:
    """S10 of the audit: the gateway relays the functions of its filter only (the standard data functions by default,
    like mbtcp-tcp2rtu); an invalid function code is never relayed nor answered, a broadcast only for a write."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import _rtu, rtu_to_tcp_gw
    from pyModbusTCP.tools._common import DEFAULT_FUNCTIONS, READ_ONLY_FUNCTIONS

    class EchoClient:
        """A Modbus/TCP client whose server answers every request with its PDU."""
        timeout = 2.0

        def __init__(self) -> None:
            self.sent: list[bytes] = []

        def custom_request(self, pdu: bytes) -> bytes:
            self.sent.append(pdu)
            return pdu

    def run(frames: list[tuple[int, str]], **kwargs: Any) -> tuple[list[str], list[str]]:
        """Give the frames to a gateway (slave 30): returns the PDUs sent to the server and the answers (hex)."""
        cli = EchoClient()
        worker = rtu_to_tcp_gw.RtuToTcpWorker(SilentSerial(), cli, slave_address=30,  # type: ignore[arg-type]
                                              **kwargs)
        answers = []
        try:
            for slave, pdu_hex in frames:
                worker.request = _rtu.ModbusRTUFrame(rtu_frame(slave, bytes.fromhex(pdu_hex)))
                worker.response = _rtu.ModbusRTUFrame()
                worker.handle_request()
                answers.append(worker.response.pdu.hex() if worker.response.is_set else '')
        finally:
            worker.stop()
            if worker._relay_thread is not None:
                worker._relay_thread.join(5.0)
        return [pdu.hex() for pdu in cli.sent], answers

    assert rtu_to_tcp_gw.RtuToTcpWorker(SilentSerial(), EchoClient()).functions == DEFAULT_FUNCTIONS  # type: ignore
    # default filter: a read is relayed, a diagnostic gets "illegal function" from the gateway, invalid codes are
    # ignored, never sent to the server
    sent, answers = run([(30, '0300000001'), (30, '0800000000'), (30, '8302'), (30, '00'), (30, '2b0d00')])
    assert sent == ['0300000001']
    # (the echo of a read is not a valid response of the server: never written, exception 0x0B, see
    # test_rtu2tcp_no_hidden_frame_in_response)
    assert answers == ['830b', '8801', '', '', 'ab01']
    # --functions all: the diagnostic is relayed, never an invalid code
    sent, _ = run([(30, '0800000000'), (30, '8302')], functions=FunctionFilter(None))
    assert sent == ['0800000000']
    # --read-only: the reads only
    sent, answers = run([(30, '0300000001'), (30, '0600000001')], read_only=True)
    assert (sent, answers) == (['0300000001'], ['830b', '8601'])
    assert rtu_to_tcp_gw.RtuToTcpWorker(SilentSerial(), EchoClient(),  # type: ignore[arg-type]
                                        read_only=True).functions == READ_ONLY_FUNCTIONS
    # broadcasts (never answered): a write of the filter only, never in read-only mode
    sent, answers = run([(0, '0600000001'), (0, '0300000001'), (0, '0800000000')], allow_broadcast=True)
    assert (sent, answers) == (['0600000001'], ['', '', ''])
    sent, _ = run([(0, '0600000001')], allow_broadcast=True, read_only=True)
    assert sent == []
    # exactly the size of its fields: a frame hidden behind a read (its CRC, then a write to the slave 5), a byte
    # missing or added: exception 0x03, never sent to the server, a broadcast is dropped
    hidden = '0300000001' + (rtu_frame(30, bytes.fromhex('0300000001'))[-2:] + rtu_frame(5, b'\x06\0\x05\0\xff')).hex()
    for kwargs in ({}, {'read_only': True}, {'functions': FunctionFilter(None)}):
        assert run([(30, hidden), (30, '03000000'), (30, '2b0e010000')], **kwargs) == ([], ['8303', '8303', 'ab03'])
    sent, answers = run([(30, '100000000104002a0000'), (0, '060000000100'), (0, '0600000001')], allow_broadcast=True)
    assert (sent, answers) == (['0600000001'], ['9003', '', ''])
    # a size unknown to the gateway: relayed as is if --functions allows it
    assert run([(30, '410102')], functions=FunctionFilter(None))[0] == ['410102']
    with pytest.raises(ValueError):
        rtu_to_tcp_gw.RtuToTcpWorker(SilentSerial(), EchoClient(), read_only=True,  # type: ignore[arg-type]
                                     functions=DEFAULT_FUNCTIONS)


# --- mbtcp-rtu-scan ---

class SlavesSerial:
    """A serial port with Modbus/RTU slaves that only answer at 19200 baud, 8E1: slave 17 has holding register 0 =
    1234 and coil 0 on, slave 5 answers every read with exception 0x02. Options: a local echo, a noise answered at
    19200 8N1, and baud rates refused by the port.
    """
    port, bytesize, is_open, timeout = 'slaves', 8, True, 0.0

    def __init__(self, echo: bool = False, noise: bool = False, refused: tuple[int, ...] = ()) -> None:
        self._baudrate, self.parity, self.stopbits = 9600, 'N', 1
        self.echo, self.noise, self.refused = echo, noise, refused
        self.buffer = bytearray()
        self.requests: list[tuple[int, str, float, bytes]] = []

    @property
    def baudrate(self) -> int:
        return self._baudrate

    @baudrate.setter
    def baudrate(self, value: int) -> None:
        if value in self.refused:
            raise OSError(22, 'Invalid argument')
        self._baudrate = value

    @property
    def in_waiting(self) -> int:
        return len(self.buffer)

    def reset_input_buffer(self) -> None:
        self.buffer.clear()

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False

    def read(self, size: int = 1) -> bytes:
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data

    def write(self, data: bytes) -> int:
        self.requests.append((self.baudrate, self.parity, self.stopbits, bytes(data)))
        if self.echo:
            self.buffer += data
        settings = (self.baudrate, self.parity, self.stopbits)
        if self.noise and settings == (19200, 'N', 1):
            self.buffer += b'\xff\x13\x00'
        if settings != (19200, 'E', 1) or crc16(data) != 0:
            return len(data)
        address, function = data[0], data[1]
        if address == 17 and function in (1, 2):
            self.buffer += rtu_frame(17, bytes([function, 1, 0x01]))
        elif address == 17 and function == 3:
            self.buffer += rtu_frame(17, bytes([3, 2, 0x04, 0xD2]))
        elif address in (5, 17):
            self.buffer += rtu_frame(address, bytes([function | 0x80, 0x02 if address == 5 else 0x01]))
        return len(data)


def run_rtu_scan(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, args: list[str],
                 port: SlavesSerial | None = None) -> tuple[int, str, SlavesSerial]:
    """Run mbtcp-rtu-scan on a SlavesSerial port: (exit status, stdout, the port)."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import rtu_scan
    port = port or SlavesSerial()
    monkeypatch.setattr(rtu_scan, 'open_serial', lambda *_args, **_kwargs: port)
    status = rtu_scan.main(args + ['-t', '0.001', 'COM9'])
    return status, capsys.readouterr().out, port


class OtherSlaveFirst(SlavesSerial):
    """A frame of another slave (a late response, another master) comes first, then a silence, then the response."""

    other: bytearray | None = None

    def write(self, data: bytes) -> int:
        self.other = bytearray(rtu_frame(9, bytes([3, 2, 0, 0])))
        return super().write(data)

    @property
    def in_waiting(self) -> int:
        return len(self.other) if self.other else len(self.buffer)

    def read(self, size: int = 1) -> bytes:
        if self.other is None:
            return super().read(size)
        data = bytes(self.other[:size])
        del self.other[:size]
        if not data:
            # the silence after the frame of the other slave
            self.other = None
        return data


class WritingSlave(SlavesSerial):
    """Slave 17 at 19200 8E1 that also answers the writes of one coil or register (0x05, 0x06) with a copy of the
    request, as the spec says. With late=True, the response comes after a silence that ends the echo (a slow slave
    behind an echo adapter): the echo and the response are two frames."""

    def __init__(self, echo: bool = False, late: bool = False) -> None:
        super().__init__(echo=echo)
        self.baudrate, self.parity = 19200, 'E'
        self.late = late
        self.pending = bytearray()
        self.silence = False

    def write(self, data: bytes) -> int:
        if data[0] == 17 and data[1] in (5, 6) and crc16(data) == 0:
            self.requests.append((self.baudrate, self.parity, self.stopbits, bytes(data)))
            if self.echo:
                self.buffer += data
            if self.late and self.echo:
                self.pending, self.silence = bytearray(data), True
            else:
                self.buffer += data
            return len(data)
        return super().write(data)

    def read(self, size: int = 1) -> bytes:
        data = super().read(size)
        if not data and self.silence:
            # the silence after the echo, then the response of the slave
            self.silence = False
            self.buffer += self.pending
            self.pending = bytearray()
        return data


@pytest.mark.parametrize('echo, late, extra', [
    (False, False, []),                # no echo (default): the copy is the response (was a timeout)
    (True, False, ['--echo']),         # echo and response read as one frame
    (True, True, ['--echo']),          # echo, silence, response: two frames
])
@pytest.mark.parametrize('command', [['write-coil', '3', 'on'], ['write-register', '3', '255']])
def test_client_serial_single_writes(echo: bool, late: bool, extra: list[str], command: list[str],
                                     capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """mbtcp-client --serial write-coil / write-register: their response is a copy of the request,
    it was always skipped as a local echo of the adapter (a timeout without an echo adapter)."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import _rtu_client
    port = WritingSlave(echo=echo, late=late)
    monkeypatch.setattr(_rtu_client, 'open_serial', lambda *_args, **_kwargs: port)
    result = run_client(capsys, ['--serial', 'COM9', '-b', '19200', '--parity', 'E', '-t', '0.2', '-u', '17'] + extra
                        + command)
    assert result[0] == 0, result
    assert not port.buffer and not port.pending  # every byte of the slave was read: none left for the next request


def test_rtu_client_echo_is_a_setting() -> None:
    """The echo is only skipped when set (echo=True, --echo): never detected, a read with an echo doesn't set it."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools._rtu_client import RTUClient
    port = WritingSlave(echo=True, late=True)
    client = RTUClient(port, 17, timeout=0.2)  # type: ignore[arg-type]
    assert client.read_holding_registers(0) is None  # echo and response read as one frame: a bad frame
    assert client.echo is False
    client.echo = True
    assert client.read_holding_registers(0) == [1234]
    assert client.write_single_register(3, 255) is True
    assert not port.buffer and not port.pending


class UnpluggedSlave(SlavesSerial):
    """The adapter is unplugged at the second request (in the write or in the read), and back at the second reopen."""

    def __init__(self, lost_in: str) -> None:
        super().__init__()
        self.baudrate, self.parity = 19200, 'E'
        self.lost_in = lost_in
        self.plugged = True
        self.open_calls = 0

    def _check(self, name: str) -> None:
        if name == self.lost_in and len(self.requests) == 1 and self.open_calls == 0:
            self.plugged = False
        if not (self.plugged and self.is_open):
            raise OSError(5, 'Input/output error')

    def write(self, data: bytes) -> int:
        self._check('write')
        return super().write(data)

    def read(self, size: int = 1) -> bytes:
        # (the request is already counted in a read: lost before the response of the second one)
        if self.lost_in == 'read' and len(self.requests) == 2 and self.open_calls == 0:
            self.plugged = False
        self._check('')
        return super().read(size)

    def open(self) -> None:
        self.open_calls += 1
        if self.open_calls == 1:
            raise OSError(2, 'No such file or directory')
        self.plugged = self.is_open = True


@pytest.mark.parametrize('lost_in', ['write', 'read'])
def test_client_serial_reopen(lost_in: str, capsys: pytest.CaptureFixture[str],
                              monkeypatch: pytest.MonkeyPatch) -> None:
    """--serial and -i: a port lost while running is closed, then each read tries to reopen it."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import _rtu_client
    port = UnpluggedSlave(lost_in)
    monkeypatch.setattr(_rtu_client, 'open_serial', lambda *_args, **_kwargs: port)
    reads = []

    def four_reads(_delay: float) -> None:
        # called after each read: Ctrl-C after the fourth one
        reads.append(port.is_open)
        if len(reads) == 4:
            raise KeyboardInterrupt

    monkeypatch.setattr(time, 'sleep', lambda delay: four_reads(delay) if delay == 7.0 else None)
    status, out, err = run_client(capsys, ['--serial', 'COM9', '-b', '19200', '--parity', 'E', '-t', '0.2', '-u',
                                           '17', 'read-holding', '0', '-i', '7', '-f', 'plain'])
    assert status == 0 and reads == [True, False, False, True]
    assert out.count('0 1234') == 2
    errors = err.splitlines()
    assert len(errors) == 2, err
    assert errors[0].startswith(f'error: serial {lost_in} error: ') and 'Input/output error' in errors[0]
    assert errors[1].startswith('error: unable to reopen the serial port: ') and 'No such file' in errors[1]
    assert port.open_calls == 2 and not port.is_open  # closed at the end, not reopened


def test_client_echo_needs_serial(capsys: pytest.CaptureFixture[str]) -> None:
    result = run_client(capsys, ['--echo', 'read-holding', '0'])
    assert result[0] == 2 and '--echo needs --serial' in result[2]


@pytest.mark.parametrize('port, args, status, output', [
    (SlavesSerial(), ['-u', '17', 'read-holding', '0'], 0, '0 1234'),
    (SlavesSerial(echo=True), ['-u', '17', '--echo', 'read-coils', '0'], 0, '0 1'),
    (SlavesSerial(echo=True), ['-u', '17', 'read-coils', '0'], 1, 'bad CRC'),  # an echo needs --echo
    (OtherSlaveFirst(), ['-u', '17', 'read-holding', '0'], 0, '0 1234'),
    (SlavesSerial(), ['-u', '5', 'read-holding', '0'], 1, 'exception 0x02 (illegal data address)'),
    (SlavesSerial(), ['-u', '9', 'read-holding', '0'], 1,
     'error: recv timeout occur: no response from the slave'),
])
def test_client_serial(port: SlavesSerial, args: list[str], status: int, output: str,
                       capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """mbtcp-client --serial: the requests of the commands as Modbus/RTU frames, the checks of the responses."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import _rtu_client
    port.baudrate, port.parity = 19200, 'E'
    monkeypatch.setattr(_rtu_client, 'open_serial', lambda *_args, **_kwargs: port)
    result = run_client(capsys, ['--serial', 'COM9', '-b', '19200', '--parity', 'E', '-t', '0.05'] + args
                        + ['-f', 'plain'])
    assert result[0] == status, result
    assert output in result[1] + result[2]
    assert port.requests[0][3][0] == int(args[1])
    assert not port.is_open


@pytest.mark.parametrize('args, error', [
    (['--serial', 'COM9', '-H', 'plc'], '-H/--host can\'t be used with --serial'),
    (['--serial', 'COM9', '-4'], '-4/-6 can\'t be used with --serial'),
    (['--serial', 'COM9', '-u', '0'], 'slave address with --serial: 1 to 247'),
    (['-b', '19200'], '-b/--baudrate needs --serial'),
    (['--rs485'], '--rs485 needs --serial'),
])
def test_client_serial_invalid_args(args: list[str], error: str, capsys: pytest.CaptureFixture[str]) -> None:
    status, _, err = run_client(capsys, args + ['read-holding', '0'])
    assert status == 2
    assert error in err


def test_rtu_frame_bounded() -> None:
    """S10 of the audit: a line that never goes silent can't hold the tools, a frame is MAX_RTU_FRAME bytes at most."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools._rtu import MAX_RTU_FRAME, read_rtu_frame

    class EndlessSerial(SilentSerial):
        """A line that always has bytes to read."""
        in_waiting = 64

        def read(self, size: int = 1) -> bytes:
            return b'\x55' * size

    assert len(read_rtu_frame(EndlessSerial(), 0.1, 0.01)) == MAX_RTU_FRAME  # type: ignore[arg-type]


@pytest.mark.parametrize('args', [['--functions', '1,3', '--read-only'], ['--functions', '0x80'],
                                  ['-4', '-H', '::1'], ['-6', '-H', '127.0.0.1'], ['-4', '-6']])
def test_rtu2tcp_invalid_filter_args(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip('serial')
    from pyModbusTCP.tools import rtu_to_tcp_gw
    with pytest.raises(SystemExit) as exc:
        rtu_to_tcp_gw.main([*args, '/dev/null'])
    assert exc.value.code == 2


def test_rtu_scan_finds_slaves(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """The first slave found gives the settings, --all lists the other slaves of the bus with them."""
    status, out, port = run_rtu_scan(capsys, monkeypatch, ['--all'])
    assert status == 0
    lines = out.splitlines()
    assert lines[0] == ('probe request: read holding registers (function 0x03) of holding register 0, '
                        'response timeout 0.001 s')
    # 9600 8N1, 8E1, 8O1, 8N2, then 19200 8N1, 8E1: slave 5 is the first address that answers
    assert [line for line in lines if line.startswith('test:')] == [
        'test: 9600 8N1, addresses 1-247', 'test: 9600 8E1, addresses 1-247', 'test: 9600 8O1, addresses 1-247',
        'test: 9600 8N2, addresses 1-247', 'test: 19200 8N1, addresses 1-247', 'test: 19200 8E1, addresses 1-247']
    assert 'slave found at address 5 (19200 8E1), answer: exception 0x02 (illegal data address)' in lines
    assert '  mbtcp-tcp2rtu -b 19200 --parity E --stopbits 1 COM9' in lines
    assert '  mbtcp-client --serial COM9 -b 19200 --parity E --stopbits 1 -u 5 read-holding 0' in lines
    assert lines[-1] == 'slave found at address 17, answer: holding register 0 = 1234'
    # the addresses in ascending order, the requests of the function 3 (holding register 0)
    assert [frame[0] for *_, frame in port.requests[:247]] == list(range(1, 248))
    assert port.requests[0][3] == rtu_frame(1, bytes.fromhex('0300000001'))
    assert len(port.requests) == 5 * 247 + 5 + 246
    assert not port.is_open


def test_rtu_scan_options(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """-b, --parity, -a and -F restrict the scan, in the given order; --stopbits 2 also tries 8E2 and 8O2."""
    status, out, port = run_rtu_scan(capsys, monkeypatch, ['-b', '19200', '--parity', 'E', '-a', '20,17', '-F', '1'])
    assert status == 0
    assert out.splitlines()[0].startswith('probe request: read coils (function 0x01) of coil 0,')
    assert 'slave found at address 17 (19200 8E1), answer: coil 0 = 1' in out.splitlines()
    assert [(frame[0], frame[1]) for *_, frame in port.requests] == [(20, 1), (17, 1)]
    from pyModbusTCP.tools import rtu_scan
    formats = rtu_scan.serial_formats(argparse.Namespace(baudrate=[9600], parity=['N', 'E'], stopbits=[2, 1]))
    assert [str(fmt) for fmt in formats] == ['9600 8N2', '9600 8E2', '9600 8N1', '9600 8E1']


def test_rtu_scan_not_found(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """No slave: exit status 1, the answers with a bad CRC are listed as hints; a refused baud rate is skipped."""
    port = SlavesSerial(noise=True, refused=(9600,))
    status, out, _ = run_rtu_scan(capsys, monkeypatch, ['-b', '9600,19200', '--parity', 'N', '-a', '3'], port)
    assert status == 1
    assert '9600 8N1: refused by the serial port, skipped' in out
    assert 'no slave found' in out
    assert '19200 8N1, address 3: [3 bytes] FF 13 00' in out


def test_rtu_scan_echo(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """The local echo of an adapter is not taken for an answer."""
    port = SlavesSerial(echo=True)
    status, out, _ = run_rtu_scan(capsys, monkeypatch, ['-b', '9600,19200', '--parity', 'E', '-a', '17'], port)
    assert status == 0
    assert 'slave found at address 17 (19200 8E1), answer: holding register 0 = 1234' in out
    assert 'no answer' not in out and 'bad CRC' not in out


def test_rtu_scan_answer_size() -> None:
    """A response is the answer of a slave only with the byte count of one value: 1 byte for a bit, 2 for a register.

    A byte count of 0 was taken for an answer, and its CRC printed as the value of the register.
    """
    pytest.importorskip('serial')
    from pyModbusTCP.tools import rtu_scan
    from pyModbusTCP.tools._rtu import ModbusRTUFrame
    cases = [
        # (function of the probe, PDU of the response, answer?)
        (3, '03021234', True), (4, '04021234', True), (1, '010101', True), (2, '020100', True),
        (3, '0300', False), (3, '030112', False), (3, '030412345678', False),  # 0, 1 or 4 bytes for one register
        (1, '0100', False), (1, '01020100', False),                            # 0 or 2 bytes for one coil
        (3, '8302', True), (3, '830200', False), (3, '8402', False),           # an exception: of this function only
    ]
    for function, pdu, expected in cases:
        scanner = rtu_scan.Scanner(SilentSerial(), function=function)  # type: ignore[arg-type]
        frame = ModbusRTUFrame(rtu_frame(7, bytes.fromhex(pdu)))
        assert scanner.is_response(frame, 7) is expected, (function, pdu)
    assert not rtu_scan.Scanner(SilentSerial()).is_response(  # type: ignore[arg-type]
        ModbusRTUFrame(rtu_frame(8, bytes.fromhex('03021234'))), 7)


def test_rtu_scan_types() -> None:
    pytest.importorskip('serial')
    from pyModbusTCP.tools import rtu_scan
    assert rtu_scan.address_list('1-3, 0x10,247') == [1, 2, 3, 16, 247]
    assert rtu_scan.ranges([1, 2, 3, 16, 247, 5]) == '1-3,16,247,5'
    assert rtu_scan.ranges(list(range(1, 248))) == '1-247'
    assert rtu_scan.baudrate_list('9600, 19200') == [9600, 19200]
    assert rtu_scan.parity_list('e,N') == ['E', 'N']
    assert rtu_scan.stopbits_list('2,1') == [2, 1]


@pytest.mark.skipif(os.name == 'nt', reason='needs a pseudo-terminal (POSIX only)')
def test_rtu_scan_rs485_refused(caplog: pytest.LogCaptureFixture) -> None:
    """A pseudo-terminal has no RS-485 mode: exit status 2, before any request."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools import rtu_scan
    master_fd, slave_fd = os.openpty()
    try:
        with caplog.at_level(logging.CRITICAL):
            assert rtu_scan.main(['--rs485', os.ttyname(slave_fd)]) == 2
        assert 'RS-485 mode' in caplog.text
    finally:
        os.close(master_fd)
        os.close(slave_fd)


# --- common ---

@pytest.mark.parametrize('command', ['server', 'client', 'tcp2rtu', 'rtu2tcp', 'rtu-scan'])
def test_help_and_version(command: str) -> None:
    if command in ('tcp2rtu', 'rtu2tcp', 'rtu-scan'):
        pytest.importorskip('serial')
    for option in ('--help', '--version', '-v'):
        # through the dispatcher (python -m pyModbusTCP.tools) and the module itself
        for cmd in (['-m', 'pyModbusTCP.tools', command], ['-m', 'pyModbusTCP.tools.' + _entry.COMMANDS[command]]):
            proc = subprocess.run([sys.executable] + cmd + [option], check=False,
                                  capture_output=True, text=True, timeout=30)
            assert proc.returncode == 0, proc.stderr
            assert proc.stdout
            if option != '--help':
                assert proc.stdout.strip().endswith('(pyModbusTCP) ' + VERSION)


def test_dispatcher_usage() -> None:
    # the help asked for on stdout, a usage error on stderr (like argparse)
    for args, status in (([], 2), (['--help'], 0), (['unknown'], 2)):
        proc = subprocess.run([sys.executable, '-m', 'pyModbusTCP.tools'] + args, check=False,
                              capture_output=True, text=True, timeout=30)
        assert proc.returncode == status, args
        assert 'usage: python -m pyModbusTCP.tools' in (proc.stderr if status else proc.stdout), args
        assert (proc.stdout if status else proc.stderr) == '', args
    for option in ('-v', '--version'):
        proc = subprocess.run([sys.executable, '-m', 'pyModbusTCP.tools', option], check=False,
                              capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0
        assert proc.stdout == f'python -m pyModbusTCP.tools (pyModbusTCP) {VERSION}\n'


def test_rtu_scan_shell_quote() -> None:
    from pyModbusTCP.tools.rtu_scan import shell_quote
    assert shell_quote('/dev/ttyUSB0', windows=False) == '/dev/ttyUSB0'
    assert shell_quote('/dev/serial/by-id/usb FTDI', windows=False) == "'/dev/serial/by-id/usb FTDI'"
    assert shell_quote('COM9', windows=True) == 'COM9'
    assert shell_quote('\\\\.\\COM10', windows=True) == '\\\\.\\COM10'
    assert shell_quote('C:\\my port', windows=True) == '"C:\\my port"'


def test_tcp2rtu_broadcast_functions() -> None:
    """The response sizes of the broadcasts of mbtcp-tcp2rtu cover exactly the functions that can be broadcast."""
    pytest.importorskip('serial')
    from pyModbusTCP.constants import BROADCAST_FUNCTION_CODES
    from pyModbusTCP.tools.tcp_to_rtu_gw import BROADCAST_FUNCTIONS
    assert set(BROADCAST_FUNCTIONS) == set(BROADCAST_FUNCTION_CODES)


def test_argparse_types() -> None:
    import argparse

    from pyModbusTCP.tools import _common
    assert _common.positive_float('0.5') == 0.5
    assert _common.positive_float('3599.5') == 3599.5
    for bad in ('0', '-1', 'nan', 'inf', '-inf', '1e300', '3600', '86400', 'abc'):
        with pytest.raises(argparse.ArgumentTypeError):
            _common.positive_float(bad)
    assert _common.client_timeout('3599.5') == 3599.5
    for bad in ('0', 'nan', 'inf', '3600', 'abc'):
        with pytest.raises(argparse.ArgumentTypeError):
            _common.client_timeout(bad)
    assert _common.idle_timeout('300') == 300.0
    assert _common.idle_timeout('14400') == 14400.0
    for bad in ('0', '-1', 'nan', 'inf', '14400.5', '86400', 'abc'):
        with pytest.raises(argparse.ArgumentTypeError):
            _common.idle_timeout(bad)
    assert _common.eof_delay('0.02') == 0.02
    assert _common.eof_delay('1') == 1.0
    for bad in ('0', '-0.1', 'nan', 'inf', '1.001', '3600', 'abc'):
        with pytest.raises(argparse.ArgumentTypeError):
            _common.eof_delay(bad)
    assert _common.positive_int('9600') == 9600
    for bad in ('0', '-1', '1.5', 'x'):
        with pytest.raises(argparse.ArgumentTypeError):
            _common.positive_int(bad)
    assert [_common.slave_address(v) for v in ('1', '247', '0x1e')] == [1, 247, 30]
    for bad in ('0', '248', '-1', 'x'):
        with pytest.raises(argparse.ArgumentTypeError):
            _common.slave_address(bad)
    assert [_common.ip_or_network(v) for v in ('10.0.0.5', '10.0.0.0/24', '::1')] == ['10.0.0.5', '10.0.0.0/24', '::1']
    for bad in ('10.0.0.5/24', 'host.local', '10.0.0.0/33'):
        with pytest.raises(argparse.ArgumentTypeError):
            _common.ip_or_network(bad)


@pytest.mark.skipif(os.name == 'nt', reason='SIGTERM is not a catchable signal on Windows')
def test_stop_on_sigterm() -> None:
    """SIGTERM calls the stop function in the block, the previous handler is restored at the end."""
    import logging

    from pyModbusTCP.tools._common import stop_on_sigterm
    previous = signal.getsignal(signal.SIGTERM)
    stopped = threading.Event()
    with stop_on_sigterm(stopped.set, logging.getLogger('test')):
        os.kill(os.getpid(), signal.SIGTERM)
        assert stopped.wait(5.0)
    assert signal.getsignal(signal.SIGTERM) == previous
    # from a thread other than the main one: nothing is changed (no ValueError)
    result: list[object] = []

    def in_thread() -> None:
        with stop_on_sigterm(stopped.set, logging.getLogger('test')):
            result.append(signal.getsignal(signal.SIGTERM))

    t = threading.Thread(target=in_thread)
    t.start()
    t.join(5.0)
    assert result == [previous]


@pytest.mark.parametrize('extra_args, status', [([], 130), (['-i', '1'], 0)])
def test_client_ctrl_c_status(extra_args: list[str], status: int, capsys: pytest.CaptureFixture[str],
                              monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl-C ends a repeated read normally (0), but a single interrupted request is a failure (130)."""
    def interrupted(*_args: object) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_tool, 'run_command', interrupted)
    assert run_client(capsys, ['read-holding', '0'] + extra_args)[0] == status


@pytest.mark.parametrize('command', ['tcp2rtu', 'rtu2tcp', 'rtu-scan'])
def test_gateway_without_pyserial(command: str) -> None:
    """Without pyserial, a serial tool exits with status 2 and the way to install it (the other tools still work)."""
    code = ('import sys; sys.modules["serial"] = None; '  # "import serial" now fails like a missing pyserial
            'from pyModbusTCP.tools import _entry; '
            'import pyModbusTCP.tools.client, pyModbusTCP.tools.server; '  # the other tools still work
            f'sys.exit(_entry.main([{command!r}, "--help"]))')
    proc = subprocess.run([sys.executable, '-c', code], check=False, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2, proc.stderr
    assert 'pip install "pyModbusTCP[serial]"' in proc.stderr


def test_client_serial_without_pyserial() -> None:
    """Without pyserial, mbtcp-client --serial exits with status 2 and the way to install it."""
    code = ('import sys; sys.modules["serial"] = None; from pyModbusTCP.tools import client; '
            'sys.exit(client.main(["--serial", "COM9", "read-holding", "0"]))')
    proc = subprocess.run([sys.executable, '-c', code], check=False, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2, proc.stderr
    assert 'pip install "pyModbusTCP[serial]"' in proc.stderr


# --- mbtcp-tcp2rtu: a late reply of a slave is never taken for the response of another request (audit S-02) ---

def test_tcp2rtu_response_matches() -> None:
    """The content of a response is checked against its request (RTU frames have no transaction id)."""
    pytest.importorskip('serial')
    # the check of the two gateways (mbtcp-tcp2rtu and mbtcp-rtu2tcp)
    from pyModbusTCP.tools._rtu import response_matches
    cases = [
        # read holding registers, 1 register: 2 bytes of data, no more no less
        ('0300640001', '03021234', True), ('0300640001', '030412345678', False), ('0300640001', '0302123456', False),
        # read coils, 10 bits: 2 bytes
        ('01000a000a', '01020300', True), ('01000a000a', '010103', False),
        # write single register / coil: the echo of the request
        ('0600010005', '0600010005', True), ('0600010005', '0600020005', False), ('0500010000', '05000100ff', False),
        # write multiple registers: address and quantity
        ('10000a00020400010002', '10000a0002', True),
        ('10000a00020400010002', '10000a0003', False),
        # mask write register: the echo
        ('16000a00ff0000', '16000a00ff0000', True), ('16000a00ff0000', '16000a00ff0001', False),
        # write/read: the size of the read
        ('170000000300100001020001', '1706000100020003', True), ('170000000300100001020001', '17020001', False),
        # read device identification: MEI type and read code echoed
        ('2b0e0100', '2b0e01830000010003414243', True), ('2b0e0100', '2b0e02830000010003414243', False),
        # read device identification: exactly the objects announced, nothing after them
        ('2b0e0100', '2b0e018300000200034142430101' + '58', True), ('2b0e0100', '2b0e01830000000000', False),
        ('2b0e0100', '2b0e0183000001000341424344', False), ('2b0e0100', '2b0e01830000020003414243', False),
        ('2b0e0100', '2b0e018300000100054142', False), ('2b0e0100', '2b0e0183000000', True),
        # exception: exactly the function code and the exception code
        ('0300640001', '8302', True), ('0300640001', '830200', False),
        # unknown function: accepted as is
        ('41', '4101020304', True),
    ]
    for req, resp, expected in cases:
        assert response_matches(bytes.fromhex(req), bytes.fromhex(resp)) is expected, (req, resp)


def test_tcp2rtu_find_response_in_merged_frames() -> None:
    """A late reply read with the response as one block (too short a silence between them): the response is found."""
    pytest.importorskip('serial')
    from pyModbusTCP.tools.tcp_to_rtu_gw import CheckedRTUFrame, find_response
    request = CheckedRTUFrame(rtu_frame(1, bytes.fromhex('0300640001')))
    late = rtu_frame(1, bytes.fromhex('030411112222'))
    good = rtu_frame(1, bytes.fromhex('0302abcd'))
    assert find_response(good, request) == good
    assert find_response(late + good, request) == good
    assert find_response(good + late, request) == good
    assert find_response(late, request) == b''
    assert find_response(late + late, request) == b''
    assert find_response(b'\x01\x03', request) == b''


@contextlib.contextmanager
def late_slave_gateway(late_reply: bytes) -> Generator[int, None, None]:
    """A gateway on a pseudo-terminal, with an RTU slave that answers the first request after the gateway timeout
    (with late_reply), then each request with the values of its addresses (0xAA00 + address).

    Timeline (in s, from the first request): the gateway gives up the first request at 1.0 and sends the next one,
    the late reply comes at 1.3, the response of the next request at 1.6, before its own timeout at 2.0. Every margin
    is 0.3 s or more: a loaded CI runner (macOS) is late by tens of ms (pty flush, serial timeouts, scheduling).

    :returns: the TCP port of the gateway
    """
    serial = pytest.importorskip('serial')
    if not hasattr(os, 'openpty'):
        pytest.skip('no pseudo-terminal on this OS')
    import select

    from pyModbusTCP.tools import tcp_to_rtu_gw
    master, slave = os.openpty()
    # pyserial sets the raw mode of the line (like in test_rtu2tcp_relay)
    port = serial.Serial(os.ttyname(slave), baudrate=115200)
    timeout = 1.0
    late_delay = timeout + 0.3
    response_delay = 0.6
    stop = threading.Event()

    def rtu_slave() -> None:
        first = True
        while not stop.is_set():
            # never block in read(): on macOS, close() of a descriptor waits for a read() of another thread on it,
            # the teardown below would hang; the thread is joined before the descriptors are closed
            if not select.select([master], [], [], 0.05)[0]:
                continue
            try:
                request = os.read(master, 256)
            except OSError:
                return
            if len(request) < 8:
                continue
            _, func_code, address, quantity = struct.unpack('>BBHH', request[:6])
            if first:
                first = False
                time.sleep(late_delay)
                os.write(master, late_reply)
                continue
            regs = [0xAA00 + address + i for i in range(quantity)]
            time.sleep(response_delay)
            os.write(master, rtu_frame(1, struct.pack(f'>BB{quantity}H', func_code, 2 * quantity, *regs)))

    slave_thread = threading.Thread(target=rtu_slave, daemon=True)
    slave_thread.start()
    worker = tcp_to_rtu_gw.TcpToRtuWorker(port, timeout=timeout)
    thread = threading.Thread(target=worker.loop, daemon=True)
    thread.start()
    srv = ModbusServer(host='127.0.0.1', port=0, no_block=True, store=MemoryStore(0), functions={},
                       fallback=worker.relay_request)
    _, tcp_port = srv.start()
    try:
        yield tcp_port
    finally:
        stop.set()
        worker.stop()
        srv.stop()
        thread.join(5.0)
        slave_thread.join(5.0)
        port.close()
        os.close(master)
        os.close(slave)


def test_tcp2rtu_late_reply_is_not_the_next_response() -> None:
    """A slave answers a read of 2 registers after the timeout: the next read (1 register) never gets this reply
    (refused by its content, S-02), it gets its own response."""
    with late_slave_gateway(rtu_frame(1, bytes.fromhex('030411112222'))) as tcp_port:
        results: dict[str, Any] = {}

        def client_a() -> None:
            c = ModbusClient(host='127.0.0.1', port=tcp_port, timeout=5)
            results['a'] = (c.read_holding_registers(0, 2), c.last_except)
            c.close()

        def client_b() -> None:
            time.sleep(0.2)  # queued while the request of A is on the line (until 1.0 s)
            c = ModbusClient(host='127.0.0.1', port=tcp_port, timeout=5)
            results['b'] = c.read_holding_registers(100, 1)
            c.close()

        threads = [threading.Thread(target=client_a), threading.Thread(target=client_b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10.0)
    # A: no valid answer before the timeout of the gateway; B: its own value, never the late reply of A
    assert results['a'] == (None, 0x0B), results
    assert results['b'] == [0xAA00 + 100], results
