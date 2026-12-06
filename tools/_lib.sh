# Functions shared by the shell scripts of the repository (sourced, never run): ./init_dev_venv.sh and tools/*.sh.
#
# The scripts run with the bash 3.2 of macOS (the last GPLv2 release, still the default there) and in the Git Bash
# of Windows: no bash 4 feature (${var,,}, ${var^^}, declare -A, mapfile...), no GNU only option (readlink -f, sed -i
# without suffix...). The job package of the CI runs tools/build_dist.sh on both.

# venv_bin VENV_DIR: the directory of the executables of a venv, bin/ on Linux and macOS, Scripts/ on Windows
venv_bin() {
    if [[ -d "$1/Scripts" && ! -d "$1/bin" ]]; then echo "$1/Scripts"; else echo "$1/bin"; fi
}

# pypi_only PYTHON: pip and uv with PyPI as their only index, for the rest of the script: no configuration file of
# pip (PIP_CONFIG_FILE=os.devnull: neither /etc/pip.conf nor the one of the user, pip --isolated keeps the global
# one) and no index variable. An index of the configuration (piwheels in the /etc/pip.conf of Raspberry Pi OS) has
# other files than the ones of the CI, often without the upload time that --uploaded-prior-to needs. The variables
# of a proxy or of the certificates (HTTPS_PROXY, PIP_CERT, REQUESTS_CA_BUNDLE...) are kept.
pypi_only() {
    PIP_CONFIG_FILE="$("$1" -c 'import os; print(os.devnull)')"
    export PIP_CONFIG_FILE
    unset PIP_INDEX_URL PIP_EXTRA_INDEX_URL PIP_FIND_LINKS PIP_NO_INDEX PIP_ISOLATED
    unset UV_INDEX UV_INDEX_URL UV_EXTRA_INDEX_URL UV_DEFAULT_INDEX UV_FIND_LINKS
}
