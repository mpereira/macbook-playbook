#!/bin/bash
# Sets up a fresh Mac: Command Line Tools, Homebrew and uv, then the public
# part of the playbook (system, packages, agents). It reads no secrets, so it runs
# before mpereira-org and touch-id-secret exist. Run it in a terminal: it asks for
# your password once, for sudo, until Touch ID sudo is set up.
set -euo pipefail

cd "$(dirname "$0")"

if ! xcode-select -p >/dev/null 2>&1; then
  xcode-select --install
  echo "Install the Command Line Tools in the dialog that opened, then run $0 again." >&2
  exit 1
fi

if [[ ! -x /opt/homebrew/bin/brew ]]; then
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
fi
eval "$(/opt/homebrew/bin/brew shellenv)"

# uv installs the Ansible that uv.lock pins on the first run.
brew list uv >/dev/null 2>&1 || brew install uv

uv run --frozen ansible-playbook site.yml --tags system,packages,agents --ask-become-pass "$@"
