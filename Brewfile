# Every Homebrew package on this Mac. tasks/packages.yml installs what's
# missing with --no-upgrade; upgrading is a separate, explicit step
# (brew upgrade). Not listed here: Emacs, built from source by tasks/emacs.yml,
# and OpenZFS, a kernel extension with its own steps in tasks/zfs.yml.

tap "kitlangton/tap"
tap "krodak/tap"

# Command line basics. The macOS (BSD) tools are the default; GNU tools aren't
# installed. GNU make is the exception: mpereira-org's Makefile needs make 4.2+
# (.SHELLSTATUS) and macOS ships 3.81. Its unprefixed make must come first on
# PATH ($(brew --prefix make)/libexec/gnubin).
brew "git"
brew "make"
brew "ripgrep"
brew "jq"
brew "duti"

# Languages and build tools used everywhere. Tools only a project uses (Node,
# pnpm, Terraform, Clojure, Babashka, CMake, lefthook, the Stripe CLI) are pinned
# in that project's mise.toml, and mise installs them.
brew "mise"
brew "uv"
brew "rustup"
brew "pandoc"

# Services.
brew "gh"
brew "gmailctl"
brew "krodak/tap/clickup-cli"

# SSH sessions to my servers that survive sleep and a change of network.
# mpereira-org installs mosh-server there and opens its UDP ports.
brew "mosh"

# Security: touch-id-secret needs age and age-plugin-se.
brew "age"
brew "age-plugin-se"
brew "gnupg"
brew "pinentry-mac"

# Backups and files. tasks/backup.yml installs restic.
brew "rsync"
brew "b3sum"
brew "fclones"
brew "exiftool"
brew "smartmontools"
brew "terminal-notifier"
brew "mole"

# Music. tasks/mpd.yml configures and starts mpd; mpc controls it.
brew "mpd"
brew "mpc"

# Coding agents.
# Claude.app may be installed from the website; adopt takes it over. It updates
# itself, so --no-upgrade leaves it alone.
cask "claude", args: { adopt: true }
cask "claude-code@latest"
cask "codex"
cask "antigravity"
cask "antigravity-cli"
cask "grok-build"

# Local language models. Nothing starts by itself: `ollama serve` and
# llama.cpp's server run when asked for.
brew "llama.cpp"
brew "ollama"
cask "lm-studio"

# Windows 11 in a virtual machine, where mpereira-org's Windows builds run and
# are tested. Nothing starts by itself: a virtual machine runs when asked for.
cask "utm"

# Apps.
cask "secretive"
cask "ghostty"
cask "orbstack"
cask "obsidian"
cask "chatgpt", args: { adopt: true }
cask "telegram"
cask "kitlangton/tap/scrawl"
cask "crisp"
cask "clickup"
cask "stats"
# Configured by tasks/rectangle.yml.
cask "rectangle"
# Configured by tasks/finicky.yml.
cask "finicky"
cask "daisydisk"
cask "maccy"
cask "spotify"
cask "whatsapp"
cask "wispr-flow"
cask "wireshark-app"
cask "mitmproxy"
