#!/bin/sh
# Ends with 1 if this user can change anything in FOLDER outside the EXCEPT
# folders.  The image build runs it as the service's user.
# usage: check-code-folder.sh FOLDER [EXCEPT...]
set -eu

folder=$1
shift
if [ "$(id -u)" = 0 ]; then
  echo "check-code-folder: root can change everything, so this proves nothing" >&2
  exit 1
fi
set -- "$folder" $(for except in "$@"; do printf '%s ' -path "$except" -prune -o; done) ! -type l -writable -print
found=$(find "$@")
if [ -n "$found" ]; then
  echo "check-code-folder: this user can change these:" >&2
  printf '%s\n' "$found" | head -20 >&2
  exit 1
fi
echo "check-code-folder: $folder is closed to this user"
