#!/bin/sh
# The source is mounted read-only and tested as the actual worker identity.
# Only this identity is returned to the trusted commissioning process.
set -eu
source=/run/rconfig-local-presence
[ -f /.dockerenv ] && [ "$(id -u):$(id -g)" = 1000:33 ] || exit 1
[ -d "$source" ] && [ ! -L "$source" ] &&
    [ "$(realpath "$source")" = "$source" ] &&
    [ -r "$source" ] && [ -x "$source" ] && [ ! -w "$source" ] || exit 1
LC_ALL=C awk -v target="$source" '
    $5 == target { count++; if ($6 ~ /(^|,)ro(,|$)/) matches++ }
    index($5, target "/") == 1 { nested++ }
    END { exit !(count == 1 && matches == 1 && !nested) }
' /proc/self/mountinfo
stat -c '%d:%i' "$source"
