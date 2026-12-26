#!/usr/bin/env bash
#
# List the pinned Python tools that have a newer release, 21 days old or more (the security updates come from
# Dependabot, at once: see .github/dependabot.yml). Nothing is changed: update the pins by hand, then run
# tools/update_constraints.sh and the CI.
#
# Usage:
#   tools/check_updates.sh [-p PYTHON] [-d DAYS] [-o REPORT] [-h]
#
# Options:
#   -p PYTHON    Python interpreter for the temporary venv (default: python3)
#   -d DAYS      only the releases DAYS days old or more (default: 21, the cooldown of the pins)
#   -o REPORT    also write the report to this file, in Markdown (the issue of the workflow updates.yml); the
#                console gets plain text
#   -h           show this help
#
# Checks: each exact pin (==) of requirements/build.txt, ci.txt, dev.txt and docs/requirements.txt against the latest
# release on PyPI for the oldest Python release it must support (3.10, or the one of its marker python_version >=;
# 3.13 for the docs, like Read the Docs), then the transitive dependencies (requirements/constraints.txt) against a new
# resolution of tools/update_constraints.sh, made in a copy of the repository.
# Exit status: 0 everything up to date, 2 updates available, 1 error.

set -euo pipefail

PYTHON="python3"
DAYS=21
REPORT=""

usage() {
    sed -n '3,22p' "$0" | sed 's/^# \{0,1\}//'
}

while getopts "p:d:o:h" opt; do
    case "$opt" in
        p) PYTHON="$OPTARG" ;;
        d) DAYS="$OPTARG" ;;
        o) REPORT="$OPTARG" ;;
        h) usage; exit 0 ;;
        *) usage; exit 1 ;;
    esac
done

if [[ ! "$DAYS" =~ ^[0-9]+$ ]]; then
    echo "Error: -d needs a number of days, not '$DAYS'" >&2
    exit 1
fi

# a relative REPORT is relative to the current directory
if [[ -n "$REPORT" && "$REPORT" != /* ]]; then
    REPORT="$PWD/$REPORT"
fi

# move to the project root (parent of the script directory)
cd "$(dirname "$0")/.."
# venv_bin, pypi_only
. tools/_lib.sh

if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "Error: interpreter '$PYTHON' not found" >&2
    exit 1
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/pymodbustcp-updates.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

# the pip of requirements/build.txt: --uploaded-prior-to needs pip 26.0 or later
PIP_PIN="$(grep -E '^pip==' requirements/build.txt)"
echo "==> Installing $PIP_PIN in a temporary venv" >&2
"$PYTHON" -m venv "$TMP_DIR/venv"
VENV_PY="$(venv_bin "$TMP_DIR/venv")/python"
# PyPI only, where the pins come from (see pypi_only in tools/_lib.sh: piwheels on Raspberry Pi OS)
pypi_only "$PYTHON"
"$VENV_PY" -m pip install --quiet --disable-pip-version-check --no-input \
    --index-url https://pypi.org/simple/ --no-deps --only-binary :all: "$PIP_PIN"

echo "==> Checking the pins of requirements/ and docs/requirements.txt" >&2
set +e
"$VENV_PY" - "$DAYS" "$TMP_DIR" <<'EOF'
import json
import re
import subprocess
import sys

from pip._vendor.packaging.version import Version

days, tmp_dir = sys.argv[1:]
FILES = {'requirements/build.txt': '3.10', 'requirements/ci.txt': '3.10', 'requirements/dev.txt': '3.10',
         'docs/requirements.txt': '3.13'}


def latest(name: str, python: str, days: str = days) -> tuple[str | None, str]:
    """The latest release of name, days old or more (default: DAYS), with a wheel for this Python release, or
    None and the error of pip (its last ERROR line, its whole output on stderr)."""
    report = f'{tmp_dir}/report.json'
    cmd = [sys.executable, '-m', 'pip', 'install', '--quiet', '--disable-pip-version-check', '--no-input',
           '--index-url', 'https://pypi.org/simple/', '--dry-run', '--ignore-installed', '--no-deps',
           '--only-binary', ':all:', '--python-version', python, '--target', f'{tmp_dir}/target',
           '--uploaded-prior-to', f'P{days}D', '--report', report, name]
    run = subprocess.run(cmd, capture_output=True, text=True)
    if run.returncode != 0:
        print(f'pip failed for {name} (Python {python}):\n{run.stderr.strip()}', file=sys.stderr)
        lines = [line for line in run.stderr.splitlines() if line.startswith('ERROR:')] or run.stderr.splitlines()
        return None, (lines[-1] if lines else f'exit status {run.returncode}')[:160]
    with open(report, encoding='utf-8') as f:
        return json.load(f)['install'][0]['metadata']['version'], ''


rows, errors = [], []
for path, python in FILES.items():
    with open(path, encoding='utf-8') as f:
        for line in f:
            m = re.match(r'([A-Za-z0-9_.\-]+)==([^\s;#]+)\s*(?:;([^#]*))?', line)
            if not m:
                continue
            name, current, marker = m.group(1), m.group(2), m.group(3) or ''
            # a tool only installed from a Python release: checked for this release
            floor = re.search(r'python_version\s*>=\s*["\'](\d+\.\d+)', marker)
            python_floor = floor.group(1) if floor else python
            new, error = latest(name, python_floor)
            if new is None:
                errors.append((name, current, f'? (Python {python_floor}: {error})', path))
            elif Version(new) > Version(current):
                rows.append((name, current, new, path))
            elif Version(new) < Version(current) and latest(f'{name}=={current}', python_floor, '0')[0] is None:
                # not only a pin younger than DAYS days (like a security update, never delayed): the pinned release
                # needs a newer Python than the oldest one that the file must support
                errors.append((name, current, f'{new} (the pin needs a newer Python than {python_floor})', path))

# the same table twice: aligned columns for the console, Markdown for the report of -o (an issue)
header = ('Package', 'Pinned', 'Latest', 'File')
table = rows + errors
with open(f'{tmp_dir}/pins.txt', 'w', encoding='utf-8') as txt, \
        open(f'{tmp_dir}/pins.md', 'w', encoding='utf-8') as md:
    if not table:
        txt.write('  every pin is up to date\n')
        md.write('Every pin is up to date.\n')
    else:
        widths = [max(len(row[i]) for row in [header] + table) for i in range(3)]
        for row in [header] + table:
            txt.write('  ' + '  '.join(cell.ljust(width) for cell, width in zip(row, widths)) + '  ' + row[3] + '\n')
        md.write('| ' + ' | '.join(header) + ' |\n| --- | --- | --- | --- |\n')
        for row in table:
            md.write('| ' + ' | '.join(cell.replace('|', '/') for cell in row) + ' |\n')
# an error first: a report with errors is never taken for a list of updates
sys.exit(1 if errors else (2 if rows else 0))
EOF
pins_status=$?
set -e
if [[ "$pins_status" -eq 1 ]]; then
    echo "Error: pip could not check a pinned package (see the report, and the output of pip above)" >&2
fi

echo "==> Checking the transitive dependencies (a new resolution in a copy of the repository)" >&2
mkdir "$TMP_DIR/repo"
cp -R requirements tools "$TMP_DIR/repo/"
# its progress hidden (it writes in the copy), its errors shown
"$TMP_DIR/repo/tools/update_constraints.sh" -p "$PYTHON" -d "$DAYS" > /dev/null
# the requirement lines only (not the header), old and new
old_lines="$(grep -vE '^(#|$)' requirements/constraints.txt | sed 's/  *#.*//' || true)"
new_lines="$(grep -vE '^(#|$)' "$TMP_DIR/repo/requirements/constraints.txt" | sed 's/  *#.*//' || true)"
constraints_diff="$(diff <(echo "$old_lines") <(echo "$new_lines") | grep -E '^[<>]' || true)"

{
    echo "## Updates of the pinned tools (releases $DAYS days old or more)"
    echo ""
    echo "### Direct dependencies"
    echo ""
    cat "$TMP_DIR/pins.md"
    echo ""
    echo "### Transitive dependencies (requirements/constraints.txt)"
    echo ""
    if [[ -n "$constraints_diff" ]]; then
        echo "Run \`tools/update_constraints.sh\` (\`<\` pinned now, \`>\` new):"
        echo ""
        echo '```'
        echo "$constraints_diff"
        echo '```'
    else
        echo "Up to date."
    fi
    echo ""
    echo "Then the CI. The actions of the workflows are proposed by Dependabot (quarterly), the security updates of"
    echo "everything at once."
} > "$TMP_DIR/report.md"

# the console: plain text, aligned columns
{
    echo ""
    echo "Direct dependencies (releases $DAYS days old or more):"
    cat "$TMP_DIR/pins.txt"
    echo ""
    echo "Transitive dependencies (requirements/constraints.txt):"
    if [[ -n "$constraints_diff" ]]; then
        echo "  to update with tools/update_constraints.sh (< pinned now, > new):"
        while IFS= read -r line; do echo "  $line"; done <<< "$constraints_diff"
    else
        echo "  up to date"
    fi
}
if [[ -n "$REPORT" ]]; then
    cp "$TMP_DIR/report.md" "$REPORT"
fi

if [[ "$pins_status" -eq 1 ]]; then
    exit 1
fi
if [[ "$pins_status" -eq 2 || -n "$constraints_diff" ]]; then
    exit 2
fi
exit 0
