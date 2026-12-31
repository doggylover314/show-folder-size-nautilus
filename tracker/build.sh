#!/bin/sh
# Compile the tracker:  ./build.sh OUTPUT
#
# Uses $CC, or else cc.  For another kind of processor, name its compiler:
#
#     CC=aarch64-linux-gnu-gcc ./build.sh show-folder-size-tracker
#
# Needs nothing but a C compiler and glibc's headers (Debian and Ubuntu: gcc and
# libc6-dev, Fedora: gcc).
set -eu
out="${1:?usage: build.sh OUTPUT}"
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck disable=SC2086  # CC and CFLAGS may be several words
exec ${CC:-cc} ${CFLAGS:--O2 -s} -Wall -Wextra -Wshadow \
    -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=2 -fstack-protector-strong \
    -fPIE -pie -Wl,-z,relro,-z,now \
    -o "${out}" "${here}/tracker.c"
