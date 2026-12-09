#!/bin/sh
exec python3 -B "$(dirname -- "$0")/pass_a.py" "$@"
