ANSIBLE_PLAYBOOK := /opt/homebrew/bin/ansible-playbook
PUBLIC_TAGS      := system,packages,agents,macos,home,rectangle,finicky,mpd

# First run on a fresh Mac: Command Line Tools, Homebrew, Ansible, then the
# public part. Asks for your password once.
.PHONY: bootstrap
bootstrap:
	./bootstrap.sh

# Everything that needs neither secrets nor a long wait, with Touch ID for
# sudo. Emacs (--tags emacs) and OpenZFS (--tags zfs) run on their own, and the
# Macs' names and the backups need the private vars: make provision.
.PHONY: base
base:
	$(ANSIBLE_PLAYBOOK) site.yml --tags $(PUBLIC_TAGS) $(ARGS)

# Everything, with the owner's private vars and vault from mpereira-org. The
# vault password comes from touch-id-secret, so a run asks for Touch ID once
# while its keychain is locked. Pass ARGS='--tags home' to run one part.
MPEREIRA_ORG := $(HOME)/projects/mpereira-org
PRIVATE_VARS := $(MPEREIRA_ORG)/infrastructure/apps/macbook-playbook/group_vars/production
PRIVATE_ARGS := \
	--vault-password-file $(MPEREIRA_ORG)/infrastructure/bin/ansible-vault-password \
	--extra-vars @$(PRIVATE_VARS)/vars.yml \
	--extra-vars @$(PRIVATE_VARS)/vault.yml

.PHONY: provision
provision:
	$(ANSIBLE_PLAYBOOK) site.yml $(PRIVATE_ARGS) $(ARGS)

# What base would change, without changing it.
.PHONY: check
check:
	$(ANSIBLE_PLAYBOOK) site.yml --tags $(PUBLIC_TAGS) --check --diff $(ARGS)

# ansible-lint comes with ansible-core only; point it at the collections that
# Homebrew's ansible package bundles (community.general).
ANSIBLE_COLLECTIONS := $(firstword $(wildcard /opt/homebrew/opt/ansible/libexec/lib/python3*/site-packages))

.PHONY: lint
lint:
	$(ANSIBLE_PLAYBOOK) site.yml --syntax-check
	ANSIBLE_COLLECTIONS_PATH=$(ANSIBLE_COLLECTIONS) /opt/homebrew/bin/ansible-lint
