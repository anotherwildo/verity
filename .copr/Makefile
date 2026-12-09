# Used by Fedora Copr's "make_srpm" build method:
#   make -f .copr/Makefile srpm outdir=<dir> spec=<spec>
# Builds a source RPM from the checked-out commit, taking the version from pyproject.toml.

TOP     := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/..)
VERSION := $(shell sed -n 's/^version = "\(.*\)"/\1/p' $(TOP)/pyproject.toml)
outdir  ?= $(TOP)/dist

srpm:
	dnf -y install git-core rpm-build
	git config --global --add safe.directory '*'
	mkdir -p $(outdir)
	git -C $(TOP) archive --format=tar.gz --prefix=verity-$(VERSION)/ \
		-o $(outdir)/verity-$(VERSION).tar.gz HEAD
	rpmbuild -bs $(TOP)/packaging/verity.spec \
		--define "pkg_version $(VERSION)" \
		--define "_sourcedir $(outdir)" \
		--define "_srcrpmdir $(outdir)"

.PHONY: srpm
