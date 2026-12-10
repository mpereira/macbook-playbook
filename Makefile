HOMEBREW_PREFIX   := /opt/homebrew
BREW              := $(HOMEBREW_PREFIX)/bin/brew
# Homebrew's ansible package includes the collections the roles use
# (ansible.posix, community.general).
ANSIBLE_PLAYBOOK  := $(HOMEBREW_PREFIX)/bin/ansible-playbook

PROJECT_ROOT      := $(shell pwd)
ANSIBLE_INVENTORY := hosts
ANSIBLE_VERBOSE   := -v

# Sets ANSIBLE_SECRETS_ARGS, the Ansible arguments that load the encrypted secrets
# and name their vault password script. It holds paths and no secrets. It's outside
# the repository so that every git worktree finds it. See "Secrets" in README.org.
SECRETS_SETTINGS_FILE := $(HOME)/.config/macbook-playbook/secrets.mk
-include $(SECRETS_SETTINGS_FILE)

ANSIBLE_LOCAL := \
	$(ANSIBLE_PLAYBOOK) $(ANSIBLE_VERBOSE) \
		-i $(ANSIBLE_INVENTORY) \
		--extra-vars "project_root=$(PROJECT_ROOT)"

# Installs Homebrew and Ansible, then sets up Touch ID sudo and the folders the
# roles write to. The Homebrew installer runs only when brew is missing.
.PHONY: bootstrap
bootstrap:
	test -x $(BREW) || /bin/bash -c "$$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
	$(BREW) install ansible
	$(ANSIBLE_LOCAL) bootstrap.yml --ask-become-pass

.PHONY: provision
provision:
	$(if $(ANSIBLE_SECRETS_ARGS),,$(warning ANSIBLE_SECRETS_ARGS is not set in $(SECRETS_SETTINGS_FILE), so roles that use secrets will fail. See "Secrets" in README.org.))
	@$(ANSIBLE_LOCAL) $(ANSIBLE_SECRETS_ARGS) $(ARGS) main.yml
