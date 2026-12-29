# pyModbusTCP-cli

Command line tools built on [pyModbusTCP](https://github.com/sourceperl/pyModbusTCP):

| Command          | Role                                                                       |
|------------------|----------------------------------------------------------------------------|
| `mbtcp-server`   | Modbus/TCP server (test a client, a SCADA, a gateway...)                   |
| `mbtcp-client`   | Modbus/TCP client (or Modbus/RTU with `--serial`): requests from the shell |
| `mbtcp-tcp2rtu`  | gateway: Modbus/TCP clients -> Modbus/RTU slaves on a serial line          |
| `mbtcp-rtu2tcp`  | gateway: a Modbus/RTU master on a serial line -> a Modbus/TCP server       |
| `mbtcp-rtu-scan` | find the serial settings and the address of Modbus/RTU slaves              |

The code of the tools is in the pyModbusTCP library (module `pyModbusTCP.tools`). This package contains no code:
it only adds the commands to the PATH, with pyserial for the serial tools. So a plain `pip install pyModbusTCP` puts no
command in the PATH and installs no dependency (the serial tools then need `pip install "pyModbusTCP[serial]"`).

## Install

```bash
# as isolated command line tools (recommended)
pipx install pyModbusTCP-cli

# or in a virtual environment, with the library
pip install "pyModbusTCP[cli]==0.4.0a4"
```

**Alpha**: pyModbusTCP-cli is new with pyModbusTCP 0.4.0, only pre-releases exist for now. The commands, their
options and their output may still change before the final release. Without a version or `--pre`,
`pip install "pyModbusTCP[cli]"` installs the stable pyModbusTCP 0.3.1, without the tools.

Without this package, the tools can still be run from the library alone:

```bash
python -m pyModbusTCP.tools server --help
python -m pyModbusTCP.tools client --help
pip install "pyModbusTCP[serial]==0.4.0a4"  # pyserial, only needed by the serial tools
python -m pyModbusTCP.tools tcp2rtu --help
python -m pyModbusTCP.tools rtu2tcp --help
python -m pyModbusTCP.tools rtu-scan --help
```

## Examples

```bash
# server on localhost:5020, log the writes of the clients (the default port 502 needs a privilege on Linux)
mbtcp-server -p 5020 --log-changes
# or on a free port chosen by the system, given by the log: "Listening on 127.0.0.1:PORT"
mbtcp-server -p 0

# read 4 holding registers from address 0, write some values
mbtcp-client -p 5020 read-holding 0 -n 4
mbtcp-client -p 5020 fc3 0 -n 4                 # the same, with the function code
mbtcp-client -p 5020 write-registers 0 100 200 0x1234
mbtcp-client -p 5020 write-read 0 20 22 1 -n 4  # write then read in one request (function 0x17)
mbtcp-client -p 5020 write-coil 10 on
# show the frames sent and received, in hexadecimal
mbtcp-client -p 5020 --frames read-holding 0 -n 4
# float32 values on 2 registers, word swapped (CDAB): -T/--type and -B/--byte-order
mbtcp-client -p 5020 write-registers 20 3.14 -2.5 -T float32 -B CDAB
mbtcp-client -p 5020 read-holding 20 -n 2 -T float32 -B CDAB

# TCP clients of the 192.168.1.0/24 network can read (only) the RTU slaves of /dev/ttyUSB0
mbtcp-tcp2rtu -H 0.0.0.0 -A 192.168.1.0/24 --read-only -b 19200 --parity E /dev/ttyUSB0

# read the Modbus/RTU slave 5 of /dev/ttyUSB0 directly (19200 baud 8E1, no gateway)
mbtcp-client --serial /dev/ttyUSB0 -b 19200 --parity E -u 5 read-holding 0 -n 4

# an RTU master on /dev/ttyUSB0 reads the Modbus/TCP server 192.168.1.10 (the gateway is the RTU slave 30)
mbtcp-rtu2tcp -a 30 -H 192.168.1.10 /dev/ttyUSB0

# find the baud rate, the format and the address of the RTU slaves of /dev/ttyUSB0 (stop the usual master first)
mbtcp-rtu-scan --all /dev/ttyUSB0
```

On a terminal, `mbtcp-client` prints a table (registers in hexadecimal, unsigned, signed, binary and ASCII, bits
in a grid); with `-i` it is refreshed in place and the changed values are highlighted. For a script, `-f plain`,
`-f csv` or `-f json` (the default output of a pipe is `plain`: one `address value` line per item).

Run any command with `--help` for all its options, `-v/--version` for its version.

## Security

Modbus/TCP has no authentication and no encryption: any host that can reach a server can read and write its data.
The server and the TCP to RTU gateway are designed to be safe by default:

- they listen on `localhost` by default: use `-H` with the address of the network interface that needs it
  (`0.0.0.0` only if every network of the host is trusted);
- they listen on port 502 by default, the standard Modbus/TCP port, like the clients. On Linux, a port below 1024
  needs a privilege: never run them as root (or with sudo), use a free port (`-p 5020`) or give the
  `CAP_NET_BIND_SERVICE` capability to a dedicated venv (see the examples README of pyModbusTCP);
- `-A/--allow` restricts the clients to some IP addresses or networks, `--read-only` refuses every write;
- the TCP to RTU gateway only relays the standard data functions by default (no diagnostics, file records or vendor
  functions): `--functions` sets the list;
- the TCP to RTU gateway refuses broadcast requests (unit id 0) unless `--allow-broadcast` is set (and then only
  for the write functions, answered at once);
- `--max-connections-per-host` (default 16) keeps a single client host from taking every connection, and the TCP
  to RTU gateway shares the serial line between the client hosts (at most 2 requests per host waiting for the line or
  in progress).

Port 502 (the standard Modbus/TCP port) is a privileged port on Unix systems. **Never run these commands as root (or
with sudo) to listen on it.** Give the `CAP_NET_BIND_SERVICE` capability to the Python interpreter of a virtual
environment dedicated to the tools instead:

```bash
python3 -m venv --copies ~/mbtcp-venv          # --copies: real interpreter files, not links to the system one
chmod 700 ~/mbtcp-venv                         # else every account of the host could use the capability
~/mbtcp-venv/bin/pip install pyModbusTCP-cli
# the 3 interpreters of the venv (python, python3, python3.x: 3 separate files with --copies), one at a time
for f in ~/mbtcp-venv/bin/python ~/mbtcp-venv/bin/python3 ~/mbtcp-venv/bin/python3.*; do
    sudo setcap 'cap_net_bind_service=+ep' "$f"
done
~/mbtcp-venv/bin/mbtcp-server -H 192.168.1.10 -p 502
```

The commands of this virtual environment run one of its interpreters (the one of their first line: `python3.x` when
installed by `bin/pip`, `python` by `bin/python -m pip`), hence the capability on the three of them. This does not work
with pipx, whose environments use links to the system interpreter (`setcap` refuses them). See "Listen on the standard
Modbus port 502 without root" in the [examples README](https://github.com/sourceperl/pyModbusTCP/tree/master/examples)
for the details and the precautions.

See also the [security policy](https://github.com/sourceperl/pyModbusTCP/blob/master/SECURITY.md) of pyModbusTCP.

## Versions

pyModbusTCP-cli has the version of pyModbusTCP and requires exactly this release of the library (where its code
is).
