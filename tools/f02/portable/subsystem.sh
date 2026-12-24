#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# OpenSSH runs this fixed command as the authenticated, dedicated sender.
# Never evaluate SSH_ORIGINAL_COMMAND; Python checks it against a literal.
set -eu
cd /opt/f02
exec /usr/local/bin/python3 -E -s -B -m portable.sftp_wire
