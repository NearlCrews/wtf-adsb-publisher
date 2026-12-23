#!/bin/sh
# Refuse service startup while a Ghost privacy cutover is incomplete.
set -eu
control=/run/wtf-adsb-privacy
if [ ! -d "$control" ] || [ -L "$control" ] || [ ! -r "$control" ] || [ ! -x "$control" ]; then
    echo 'Ghost privacy control is unavailable; service startup refused.' >&2
    exit 75
fi
if [ -e "$control/cutover.hold" ] || [ -L "$control/cutover.hold" ]; then
    echo 'Ghost privacy cutover is incomplete; service startup refused.' >&2
    exit 75
fi
exec docker-entrypoint.sh "$@"
