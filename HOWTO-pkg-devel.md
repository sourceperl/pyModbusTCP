## How to set package developer mode (also called editable mode in pip)

*After setting this, we can directly test the effect of editing the package files
without need to fully reinstall it.*

The easy way: `./init_dev_venv.sh` creates a venv (`venv/`) with the test and build tools, the library (with pyserial)
and the `mbtcp-*` commands of pyModbusTCP-cli, all in editable mode (`-h` for its options).

By hand, turn on develop mode (add current package files to python path) in a virtual env:

```bash
python -m venv venv && source venv/bin/activate
# the library only
pip install --editable .
# or the library, pyserial and the mbtcp-* commands (both in one call: the requirement of pyModbusTCP-cli on
# pyModbusTCP is satisfied by this checkout, not by PyPI)
pip install --editable ".[serial]" --editable pyModbusTCP-cli
```
Turn off:

```bash
pip uninstall pyModbusTCP pyModbusTCP-cli
```
View the current python path:

```bash
python -c 'import sys; print(sys.path)'
```

## How to update the pinned tools

The tools of the CI, of the dev venv and of the docs are pinned by exact version (`requirements/`,
`docs/requirements.txt`). The transitive dependencies of the CI and of the dev venv are pinned too
(`requirements/constraints.txt`), not the ones of the docs: each build of the docs takes their latest release (never
in the job that builds the packages). Dependabot only proposes the security updates of the pinned tools, at once (and
the actions of the workflows, quarterly). The other new releases are listed once a month in the issue "Updates of the
pinned tools" (workflow `updates.yml`), or at any time:

```bash
tools/check_updates.sh            # exit status 2: updates available
```

Only the releases 21 days old or more are listed: PyPI accepts new files in a release for 14 days, plus 7 days for a
compromised one to be found and removed. To update, on a branch:

1. Set the new versions of the report in `requirements/*.txt` or `docs/requirements.txt` (a tool of `build.txt`:
   update its dependencies listed there too, `pip install --uploaded-prior-to P21D build hatchling`, then
   `pip freeze`).
2. Regenerate the transitive dependencies: `tools/update_constraints.sh`.
3. Rebuild the dev venv (`./init_dev_venv.sh`), run `tools/code_audit.sh -a`, then push: the CI checks the whole
   matrix. The issue is closed by the next monthly check (or a manual run of the workflow).

Before a release: `tools/check_updates.sh` and `tools/code_audit.sh -a` (pip-audit: the known vulnerabilities of
every installed package, transitive dependencies included).

## Fuzz the server

`tools/server_fuzzing.py` sends random frames (a part of them with an invalid MBAP header) to a test server, and checks
that it still answers. Never against a production server: the random requests write random values.

```bash
mbtcp-server -p 5020 &
tools/server_fuzzing.py -p 5020 -n 100000     # exit status 1: the server doesn't answer anymore (crash or hang)
tools/server_fuzzing.py -p 5020 -s 42 -v      # always the same frames (the seed is logged), each one in the log
```
