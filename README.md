# macbook-playbook

Install all your applications and configure everything the way you like it with one command.

I've used it since 2013, on at least eight MacBook Pros. In December 2026 I rebuilt it from scratch for macOS 27 on
Apple silicon, with one rule: as few programs as possible, and macOS's own defaults where they are good enough.

```mermaid
flowchart LR
  public["This repository<br/>tasks, Brewfile, vars.yml"] --> ansible
  private["mpereira-org (private)<br/>vars.yml, vault.yml"] --> ansible
  touch["Touch ID"] -- "opens the vault,<br/>allows sudo" --> ansible
  ansible["make provision<br/>(Ansible)"] --> mac["This Mac"]
```

- [Everyday use](#everyday-use)
- [Set up a new Mac](#set-up-a-new-mac)
- [What it sets up](#what-it-sets-up)
- [Secrets and private settings](#secrets-and-private-settings)
- [SSH keys](#ssh-keys)
- [touch-id-secret](#touch-id-secret)
- [What coding agents may do](#what-coding-agents-may-do)
- [Upgrades](#upgrades)
- [Change the playbook](#change-the-playbook)
- [Use it for your own Mac](#use-it-for-your-own-mac)

## Everyday use

| Command | What it does |
|---|---|
| `make provision` | Everything, with the private settings and secrets |
| `make provision ARGS='--tags home'` | One part: any tag from [What it sets up](#what-it-sets-up), or several with commas |
| `make base` | Only the parts that need no secrets and no long wait |
| `make check` | What `make base` would change, without changing it |
| `make lint` | Check the playbook itself |

You can run each of them again at any time: a run changes only what is different. After a failure, fix the cause and run
the same command again.

Run them in a terminal, because they ask for Touch ID. With the lid closed, that needs a keyboard with Touch ID.

## Set up a new Mac

```mermaid
flowchart TD
  A["1. Bootstrap<br/>Homebrew, apps, Touch ID for sudo"] --> B["2. Make the SSH keys<br/>in Secretive"]
  B --> C["3. make base"]
  C --> D["4. Clone mpereira-org and<br/>store the vault password"]
  D --> E["5. make provision"]
  E --> F["6. The steps only you can do"]
```

1. **Bootstrap.** If macOS offers to install the Command Line Tools, accept, then run the last line again. It asks for
   your password once.

   ```bash
   git clone https://github.com/mpereira/macbook-playbook.git ~/projects/macbook-playbook
   cd ~/projects/macbook-playbook
   make bootstrap
   ```

   Then put Homebrew on the `PATH`, and open a new terminal:

   ```bash
   echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zprofile
   ```

2. **Make the SSH keys.** Open Secretive and create the two keys in [SSH keys](#ssh-keys). Add the first one to GitHub.
3. **Run `make base`.** It also clones the Emacs configuration, which needs the key from step 2.
4. **Get the private settings.** Clone mpereira-org to `~/projects/mpereira-org`, and add this Mac's serial number and
   name to `hostnames` in its private vars. Copy the vault password from its recovery copy, then store it and clear the
   clipboard:

   ```bash
   pbpaste | touch-id-secret put mpereira-org-ansible-vault
   pbcopy < /dev/null
   ```

   Maccy keeps what you copy, so delete the password from its history too.
5. **Run `make provision`.** The first build of Emacs takes a long time. For the servers, first follow "Letting a new Mac
   log in to terra and luna" in mpereira-org's README.
6. **Do what macOS leaves to you:**

   | Where | What |
   |---|---|
   | System Settings › Keyboard › Input Sources | Add Others › US International Backquote and choose it |
   | System Settings › Privacy & Security | Allow OpenZFS, restart, then `sudo zpool import tank` |
   | System Settings › Privacy & Security › Full Disk Access | Add the backup launcher: [how](files/mpereira-backup/README.md#full-disk-access) |
   | Finicky and Rectangle | Accept the default browser, and the settings that Rectangle offers |
   | WhatsApp › Edit › Substitutions | Turn off Replace Text with Emoji |

   After the Input Sources step, run the `macos` tag again.

## What it sets up

Each part is a tag, and its file in [`tasks/`](tasks) says why it does what it does.

| Tag | What it does | In `make base` |
|---|---|---|
| `system` | Touch ID for `sudo`. The password still works | yes |
| `packages` | Everything in the [`Brewfile`](Brewfile), Rust, and [`touch-id-secret`](#touch-id-secret) | yes |
| `agents` | Claude Code's sandbox, Codex's model, and the [skills](files/skills) | yes |
| `macos` | The Mac's name, Dock, Finder, menu bar, keyboard layout, Caps Lock as Control, screenshots in iCloud Drive | yes |
| `screenshots` | Copies each new screenshot to the clipboard too | yes |
| `emacs` | Builds Emacs, and opens text files and code with it | |
| `home` | zsh, Git, SSH and GnuPG settings, and a clone of the Emacs configuration | yes |
| `rectangle` | Window shortcuts | yes |
| `finicky` | Opens ClickUp links in the ClickUp app, and all others in Safari | yes |
| `zfs` | OpenZFS, with a limit on its memory | |
| `mpd` | Music Player Daemon, for the music on the tank drive | yes |
| `emacs-tools` | The language servers that `~/.emacs.d/mise.toml` lists | yes |
| `agents-ssh` | The coding agents' limited login to the servers | |
| `servers-ssh` | `ssh terra` and `mosh luna` | |
| `gmailctl` | gmailctl's login to Gmail. The filters are not here, because this repository is public | |
| `backup` | Hourly backups with restic: [`mpereira-backup`](files/mpereira-backup/README.md) | |
| `cloud-pr-review` | Reviews the pull requests that cloud threads open, on one Mac only | |
| `vector` | Sends this Mac's load, its disks and the agents' heavy local jobs to another machine, with [Vector](https://vector.dev) | |
| `command-turns` | Lets the builds of some Rust repositories wait for their turn in a queue, whichever program starts Cargo, and their scripts too when a new zsh starts them | |

Tools that one project needs, such as Node or Terraform, are not here. Each project lists them in its own `mise.toml`,
and [mise](https://mise.jdx.dev) installs them.

### Screenshots

```mermaid
flowchart LR
  shot["Command-Shift-5"] --> preview["Preview in the corner,<br/>a few seconds"]
  preview --> file["File in iCloud Drive ›<br/>Screenshots"]
  file --> clip["Clipboard"]
```

The copy happens when the preview goes away, because macOS writes the file only then. Swipe the preview to the right to
save at once. If nothing is copied, look at `~/Library/Logs/copy-screenshots.log`.

## Secrets and private settings

This repository is public. What is secret or personal is in mpereira-org, under
`infrastructure/apps/macbook-playbook/group_vars/production`:

| File | What it holds |
|---|---|
| `vars.yml` | Settings: the Macs' names, the servers, the backups, more rules for the agents |
| `vault.yml` | Secrets, encrypted with Ansible Vault: gmailctl's login, the backup passwords |

Each run reads that checkout as it is, so pull it first. While a private setting is empty, its part does nothing.
[`vars.yml`](vars.yml) here lists and explains every setting.

Keep a copy of the vault password away from the Macs and their backups. It opens the backup passwords, so without it you
could lose the backups too.

## SSH keys

[Secretive](https://github.com/maxgoedjen/secretive) keeps the keys in the Secure Enclave. They can't be copied, so each
Mac has its own.

| Key in Secretive | Protection level | Used for |
|---|---|---|
| `GitHub SSH auth required` | Require Authentication | GitHub, and my login to the servers. Asks for Touch ID |
| `Agents SSH notify` | Notify | The coding agents' login to the servers, as a user with few rights |

Names matter: the playbook finds the keys by them. Secretive doesn't sign while the screen is locked.

## touch-id-secret

It keeps a secret, such as the vault password, out of plain files. Reading it needs Touch ID, once a minute at most.

```mermaid
flowchart LR
  touch["Touch ID"] --> enclave["Secure Enclave key"]
  enclave -- decrypts --> password["The keychain's<br/>random password"]
  password -- unlocks --> keychain["A keychain for<br/>this secret alone"]
  keychain --> secret["The secret,<br/>on stdout"]
```

| Command | What it does |
|---|---|
| `touch-id-secret put NAME < FILE` | Stores a secret. Refuses a name that exists |
| `touch-id-secret put --force NAME < FILE` | Replaces a secret |
| `touch-id-secret get NAME` | Prints exactly the bytes that were stored |

- **Keep a recovery copy elsewhere.** The key never leaves this Mac, so a backup of the files can't bring the secret
  back, here or on another Mac.
- **While it is open, it is open.** For 60 seconds after each read, any program that runs as you can read the secret. It
  locks again after that, or when the Mac sleeps.
- **It is for passwords.** It refuses anything above about 1,900 bytes.

To use it for another project's Ansible Vault, set `vault_password_file` to a script with this in it:

```bash
#!/bin/sh
exec /usr/local/bin/touch-id-secret get my-project-ansible-vault
```

## What coding agents may do

Claude Code's settings belong to root, so an agent can't loosen them.

```mermaid
flowchart TD
  command["A shell command from Claude Code"] --> listed{"On the list of<br/>excluded commands?"}
  listed -- "no: almost all" --> sandbox["In the sandbox<br/>Writes: the project and some caches<br/>Network: hosts for builds"]
  listed -- "yes: git push, docker, …" --> outside["Outside the sandbox"]
  sandbox -. "can't read" .-> secrets["SSH and AWS keys,<br/>gmailctl's login"]
```

The sandbox guards against accidents. It is not a wall against an attacker: Git hooks run outside it, for example. The
lists, with the reason for each entry, are under "Claude Code" in [`vars.yml`](vars.yml).

## Upgrades

The playbook installs what is missing and never upgrades an app, so a run doesn't replace something that is in use.

| What | How |
|---|---|
| Homebrew's packages | `brew upgrade` |
| Emacs | `brew upgrade --fetch-HEAD emacs-head@32`, then the tags `packages,emacs` |
| OpenZFS | Stop what uses the pool, then `sudo zpool export -a && brew upgrade --cask openzfs` |
| Emacs's language servers | Change `~/.emacs.d/mise.toml`, then the tag `emacs-tools` |

## Change the playbook

```text
site.yml      the parts and their order
vars.yml      every setting, with its explanation
Brewfile      every package
tasks/        one file for each part
files/        what is copied to the Mac, and the programs written for it
templates/    files that are filled in with settings
```

- **Edit here, not on the Mac.** The next run replaces files such as `~/.zshrc` and `~/.gitconfig`.
- **Run `make lint`** before you commit.
- **Tests:** `/usr/bin/python3 -m unittest discover -s tests` in `files/mpereira-backup`, and
  `python3 files/cloud-pr-review/tests/test_cloud_pr_review.py`.

## Use it for your own Mac

Fork it, then change what is personal before you run `make bootstrap`:

- `files/home/gitconfig`: your name and email.
- `dotemacs_repository` in `vars.yml`: your own Emacs configuration.
- `Brewfile`: the apps you want.

`make base` needs nothing private. Please open an issue if something doesn't work.

## Author

[Murilo Pereira](https://mpereira.dev)

## License

[MIT](https://opensource.org/licenses/MIT)
