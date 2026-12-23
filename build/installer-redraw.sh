#!/bin/sh
# Compiles installer-redraw.c, in a stage of its own in every image
# (Dockerfile.ubuntu24, Dockerfile.ubuntu26 and Dockerfile.beta), so the
# compiler is not left in the image. One script so the images cannot drift apart.
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends gcc-mingw-w64-x86-64-win32
x86_64-w64-mingw32-gcc-win32 -O2 -s -municode -mwindows -Wall -Wextra -Werror \
    -o /installer-redraw.exe "${0%.sh}.c"
