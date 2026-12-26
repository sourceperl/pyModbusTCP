#!/usr/bin/env bash
#
# Regenerate requirements/constraints.txt: the exact version of every transitive dependency of the dev and CI tools
# (the dependencies of twine, pip-audit, pytest, mypy, flake8...), the versions released 21 days ago at the latest.
#
# Usage:
#   tools/update_constraints.sh [-p PYTHON] [-d DAYS] [-h]
#
# Options:
#   -p PYTHON    Python interpreter for the temporary venv of uv (default: python3)
#   -d DAYS      only the versions released DAYS days ago or more (default: 21, the cooldown of the pins)
#   -h           show this help
#
# The resolution is universal (uv pip compile --universal): one file for every Python release of the matrix (3.10 and
# later) and every system (Linux, macOS, Windows), with environment markers where a dependency differs (keyring
# needs SecretStorage on Linux, pywin32-ctypes on Windows...). The direct dependencies stay pinned in their own file
# (build.txt, ci.txt, dev.txt): they are left out of the constraints. uv only runs here, in a temporary venv removed
# at the end: the CI, the release and the dev venv install with pip (requirements/ci.txt includes the constraints).
# Run it after an update of a tool (HOWTO-pkg-devel.md), then check the diff and commit it with the update.

set -euo pipefail

PYTHON="python3"
DAYS=21
# the tool of the resolution, at an exact version (installed with the same cooldown)
UV_VERSION="0.13.10"

usage() {
    sed -n '3,19p' "$0" | sed 's/^# \{0,1\}//'
}

while getopts "p:d:h" opt; do
    case "$opt" in
        p) PYTHON="$OPTARG" ;;
        d) DAYS="$OPTARG" ;;
        h) usage; exit 0 ;;
        *) usage; exit 1 ;;
    esac
done

if [[ ! "$DAYS" =~ ^[0-9]+$ ]]; then
    echo "Error: -d needs a number of days, not '$DAYS'" >&2
    exit 1
fi

# move to the project root (parent of the script directory)
cd "$(dirname "$0")/.."
# venv_bin, pypi_only
. tools/_lib.sh

if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "Error: interpreter '$PYTHON' not found" >&2
    exit 1
fi

# temporary venv of uv, always removed, even on error or ctrl+c
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/pymodbustcp-constraints.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

# the cutoff in UTC (RFC 3339), computed by Python: the same on Linux, macOS and Windows (no GNU date)
CUTOFF="$("$PYTHON" -c "import datetime as d; t = d.datetime.now(d.timezone.utc) - d.timedelta(days=$DAYS); \
print(t.strftime('%Y-%m-%dT%H:%M:%SZ'))")"

# the pip of requirements/build.txt (already through the cooldown): the pip of a new venv is the one bundled with
# PYTHON, often too old for --uploaded-prior-to (pip 26.0 and later)
PIP_PIN="$(grep -E '^pip==' requirements/build.txt)"
if [[ -z "$PIP_PIN" ]]; then
    echo "Error: no pip==VERSION line in requirements/build.txt" >&2
    exit 1
fi

# PyPI only, where the pins come from (see pypi_only in tools/_lib.sh: piwheels on Raspberry Pi OS)
pypi_only "$PYTHON"
PIP_ARGS=(--quiet --disable-pip-version-check --no-input --index-url https://pypi.org/simple/)

echo "==> Installing $PIP_PIN and uv $UV_VERSION in a temporary venv"
"$PYTHON" -m venv "$TMP_DIR/venv"
VENV_BIN="$(venv_bin "$TMP_DIR/venv")"
"$VENV_BIN/python" -m pip install "${PIP_ARGS[@]}" --no-deps --only-binary :all: "$PIP_PIN"
"$VENV_BIN/python" -m pip install "${PIP_ARGS[@]}" --only-binary :all: --uploaded-prior-to "P${DAYS}D" \
    "uv==$UV_VERSION"

# a copy of the requirements without the current constraints (-c lines): they would hold every dependency at its
# current version, and the file may not exist yet
mkdir "$TMP_DIR/requirements"
for file in requirements/*.txt; do
    grep -v '^-c ' "$file" > "$TMP_DIR/$file" || true
done

echo "==> Resolving requirements/dev.txt for Python 3.10 and later, every system, released before $CUTOFF"
# uv: PyPI only too (no index of the configuration of uv or of its variables)
"$VENV_BIN/uv" pip compile --quiet --no-config --index-url https://pypi.org/simple/ --universal --python-version 3.10 --exclude-newer "$CUTOFF" --no-header \
    --annotation-style line --output-file "$TMP_DIR/lock.txt" "$TMP_DIR/requirements/dev.txt"

# the lock without the direct dependencies (pinned in build.txt, ci.txt, dev.txt)
"$VENV_BIN/python" - "$TMP_DIR/lock.txt" requirements/constraints.txt "$DAYS" "$UV_VERSION" <<'EOF'
import re
import sys

lock_path, out_path, days, uv_version = sys.argv[1:]


def name_of(line: str) -> str:
    """The normalized name of a requirement line (PEP 503): lowercase, runs of -_. as one -."""
    return re.sub(r'[-_.]+', '-', re.split(r'[=<>!~;\[ ]', line, maxsplit=1)[0]).lower()


direct = set()
for path in ('requirements/build.txt', 'requirements/ci.txt', 'requirements/dev.txt'):
    with open(path, encoding='utf-8') as f:
        direct.update(name_of(line) for line in f if line.strip() and not line.startswith(('#', '-')))

lines = []
with open(lock_path, encoding='utf-8') as f:
    for line in f:
        line = line.strip()
        if line and not line.startswith('#') and name_of(line) not in direct:
            lines.append(line)

header = f'''\
# Constraints of pip (-c): the exact version of every transitive dependency of the dev and CI tools (the
# dependencies of twine, pip-audit, pytest, mypy, flake8...), only applied to the packages that pip installs anyway.
# The direct dependencies are pinned in build.txt, ci.txt and dev.txt; ci.txt includes this file (so dev.txt too).
#
# Generated by tools/update_constraints.sh (uv {uv_version}, universal resolution: Python 3.10 and later, every
# system), with the versions released {days} days ago at the latest, the cooldown of the pins: regenerate it
# after an update of a tool, never edit it by hand. A comment gives the packages that require each one.

'''
with open(out_path, 'w', encoding='utf-8', newline='\n') as f:
    f.write(header + '\n'.join(lines) + '\n')
print(f'{len(lines)} constraints written to {out_path} ({len(direct)} direct dependencies left out)')
EOF
