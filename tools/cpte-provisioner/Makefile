# SPDX-License-Identifier: GPL-2.0
# Builds cpte-provisioner from this directory alone.  The UAPI header is the copy of
# include/uapi/linux/cpte.h of the patch series (patches/), kept in include/linux/ so the
# source's #include "cpte.h" finds it.  Needs gcc, glibc and the kernel's own UAPI headers
# (linux/btrfs.h, linux/fs.h, ...), which come with the distribution's kernel-headers package.
#
#   make            build ./cpte-provisioner
#   make clean
CC = gcc
CFLAGS ?= -std=c11 -Wall -Wextra -Werror -O2 -pthread
CPPFLAGS += -Iinclude/linux

cpte-provisioner: cpte-provisioner.c include/linux/cpte.h
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ cpte-provisioner.c

clean:
	rm -f cpte-provisioner

.PHONY: clean
