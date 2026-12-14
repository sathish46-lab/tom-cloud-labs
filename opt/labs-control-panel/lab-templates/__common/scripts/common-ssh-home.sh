#!/bin/bash
# common-ssh-home.sh — shared SSH + home setup for every lab template.
# Sourced by a template's linkuser.sh. Required inputs (set by the caller):
#   USER_NAME   - login name
#   USER_HOME   - home directory path
#   PUB_KEYS    - concatenated public keys (may be empty)
#
# End state: home owned by the user and mode 755; .ssh 700; authorized_keys 600.
# chown is best-effort (|| true) so it stays safe under `set -e`; mkdir/printf/
# chmod are hard failures on purpose.

mkdir -p "$USER_HOME/.ssh"
printf "%b" "$PUB_KEYS" > "$USER_HOME/.ssh/authorized_keys"
chmod 700 "$USER_HOME/.ssh"
chmod 600 "$USER_HOME/.ssh/authorized_keys"
chown -R "$USER_NAME":"$USER_NAME" "$USER_HOME" 2>&1 || true
chmod 755 "$USER_HOME"
