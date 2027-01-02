#!/bin/sh
# Ends with 1 if this user can read the environment of a process started from
# PROGRAM.  The image build runs it for tini, process 1 of the container.
# usage: check-init-environment.sh PROGRAM [ARGUMENT...]
set -eu

"$@" sleep 20 &
subject=$!
sleep 20 &
control=$!
trap 'kill "$subject" "$control" 2>/dev/null || true' EXIT

# Until its exec a new process is still this shell, which anyone may read.
started() {
  tries=0
  until [ "$(cat "/proc/$1/comm" 2>/dev/null)" = "$2" ]; do
    tries=$((tries + 1))
    if [ "$tries" -ge 100 ]; then
      echo "check-init-environment: $2 did not start" >&2
      exit 1
    fi
    sleep 0.1
  done
}
started "$subject" "$(basename "$1")"
started "$control" sleep

readable() {
  head -c 1 "/proc/$1/environ" >/dev/null 2>&1
}
if ! readable "$control"; then
  echo "check-init-environment: cannot read an ordinary process either, so this proves nothing" >&2
  exit 1
fi
if readable "$subject"; then
  echo "check-init-environment: other processes of this user can read the environment of $1" >&2
  exit 1
fi
echo "check-init-environment: the environment of $1 is closed to this user"
