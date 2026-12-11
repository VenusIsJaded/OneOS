#!/bin/sh
# Builds the aarch64 helpers in this directory into ../assets/ and bin/.
#
# One-shot helpers (zygote_exec, socket_exec, binderfs_add, property_broker)
# and the standalone oneos_bpf_ringbuf are DYNAMIC bionic binaries: the phone
# always has /system/bin/linker64, and static Bionic was ~870 KB of libc for
# a handful of syscalls. guest_root stays static (it runs in odd contexts),
# as does the long-running oneos_essential_key watcher; both still get the
# size treatment (-Os -flto, --strip-all, 16 KiB max page size).
#
# Pin ANDROID_NDK_VERSION (default 28.2.13676358, matching third_party/guest-runtime)
# unless ANDROID_NDK_HOME is explicitly supplied or ALLOW_UNPINNED_NDK=1 is set.
# ONEOS_CC overrides the compiler entirely (ONEOS_STRIP/ONEOS_CXX likewise);
# note the override must be able to static-link for guest_root (Termux's
# aarch64-linux-android-clang cannot, so it can only build the dynamic helpers).
# On an ARM64 host (no linux-x86_64 NDK toolchain can run there) the two
# static binaries build directly with zig's musl target instead, no bionic
# link needed and no linker required at runtime:
#   zig cc -target aarch64-linux-musl -static -Os -flto -pthread \
#       -Wl,-z,max-page-size=16384 -o ../assets/guest_root guest_root.c
#   zig cc -target aarch64-linux-musl -static -Os -flto \
#       -Wl,-z,max-page-size=16384 -o ../assets/oneos_essential_key \
#       oneos_essential_key.c
# (then llvm-strip --strip-all; dynamic helpers stay NDK-built)
set -eu
DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$DIR/../.." && pwd)"
ANDROID_HOME="${ANDROID_HOME:-/opt/android-sdk}"
PINNED_NDK_VERSION="${ANDROID_NDK_VERSION:-28.2.13676358}"
if [ -n "${ONEOS_CC:-}" ]; then
    CC="$ONEOS_CC"
    CXX="${ONEOS_CXX:-}"
    STRIP="${ONEOS_STRIP:-llvm-strip}"
    echo "toolchain: ONEOS_CC=$CC"
else
    if [ -n "${ANDROID_NDK_HOME:-}" ]; then
        NDK="$ANDROID_NDK_HOME"
    elif [ -d "$ANDROID_HOME/ndk/$PINNED_NDK_VERSION" ]; then
        NDK="$ANDROID_HOME/ndk/$PINNED_NDK_VERSION"
    elif [ "${ALLOW_UNPINNED_NDK:-0}" = 1 ]; then
        NDK="$(ls -d "$ANDROID_HOME"/ndk/* | sort -V | tail -1)"
    else
        echo "error: pinned Android NDK $PINNED_NDK_VERSION not found under $ANDROID_HOME/ndk (set ANDROID_NDK_HOME or ALLOW_UNPINNED_NDK=1 to override)" >&2
        exit 1
    fi
    CC="$NDK/toolchains/llvm/prebuilt/linux-x86_64/bin/clang"
    CXX="${ONEOS_CXX:-}"
    STRIP="${ONEOS_STRIP:-$NDK/toolchains/llvm/prebuilt/linux-x86_64/bin/llvm-strip}"
    echo "toolchain: NDK=$NDK"
fi
if [ -z "$CXX" ]; then
    CXX="${CC}++"
fi
"$CC" --version | head -n 1

TARGET=aarch64-linux-android29
DYNFLAGS="-Os -flto -Wall -Wextra -Wl,-z,max-page-size=16384"
STATICFLAGS="-static -Os -flto -Wall -Wextra -Wl,-z,max-page-size=16384"

build_guest_root() {
    # Static for now (runs in odd contexts); -pthread for --plan workers.
    # shellcheck disable=SC2086
    "$CC" --target=$TARGET $STATICFLAGS -pthread \
        -o "$DIR/../assets/guest_root" "$DIR/guest_root.c"
    "$STRIP" --strip-all "$DIR/../assets/guest_root"
    ls -la "$DIR/../assets/guest_root"
    sha256sum "$DIR/../assets/guest_root"
}

if [ "${1:-all}" = "guest_root" ]; then
    build_guest_root
    exit 0
fi

build_guest_root

# shellcheck disable=SC2086
"$CC" --target=$TARGET $DYNFLAGS \
    -o "$DIR/../assets/zygote_exec" "$DIR/zygote_launcher.c"
"$STRIP" --strip-all "$DIR/../assets/zygote_exec"
ls -la "$DIR/../assets/zygote_exec"
sha256sum "$DIR/../assets/zygote_exec"

mkdir -p "$DIR/bin"
# shellcheck disable=SC2086
"$CC" --target=$TARGET $DYNFLAGS \
    -o "$DIR/bin/socket_exec" "$DIR/socket_exec.c"
"$STRIP" --strip-all "$DIR/bin/socket_exec"
ls -la "$DIR/bin/socket_exec"
sha256sum "$DIR/bin/socket_exec"

# shellcheck disable=SC2086
"$CC" --target=$TARGET $DYNFLAGS \
    -o "$DIR/bin/binderfs_add" "$DIR/binderfs_add.c"
"$STRIP" --strip-all "$DIR/bin/binderfs_add"
ls -la "$DIR/bin/binderfs_add"
sha256sum "$DIR/bin/binderfs_add"

# shellcheck disable=SC2086
"$CC" --target=$TARGET $DYNFLAGS \
    -o "$DIR/bin/property_broker" "$DIR/property_broker.c"
"$STRIP" --strip-all "$DIR/bin/property_broker"
ls -la "$DIR/bin/property_broker"
sha256sum "$DIR/bin/property_broker"

# Long-running watcher: kept static like guest_root (not a one-shot helper).
# shellcheck disable=SC2086
"$CC" --target=$TARGET $STATICFLAGS \
    -o "$DIR/../assets/oneos_essential_key" "$DIR/oneos_essential_key.c"
"$STRIP" --strip-all "$DIR/../assets/oneos_essential_key"
ls -la "$DIR/../assets/oneos_essential_key"
sha256sum "$DIR/../assets/oneos_essential_key"

# shellcheck disable=SC2086
"$CC" --target=$TARGET $DYNFLAGS \
    -o "$DIR/../assets/oneos_bpf_ringbuf" "$DIR/oneos_bpf_ringbuf.c"
"$STRIP" --strip-all "$DIR/../assets/oneos_bpf_ringbuf"
ls -la "$DIR/../assets/oneos_bpf_ringbuf"

# Bluetooth audio bridge (oneos_btaudio.cpp): dynamic, it needs the phone's
# libbinder_ndk.so; API 31 for AParcel_appendFrom.
"$CXX" --target=aarch64-linux-android31 -O2 -Wall -Wextra -std=c++17 -static-libstdc++ \
    -Wl,-z,max-page-size=16384 \
    -o "$DIR/../assets/oneos_btaudio" "$DIR/oneos_btaudio.cpp" -lbinder_ndk -llog -ldl
"$STRIP" --strip-all "$DIR/../assets/oneos_btaudio"
ls -la "$DIR/../assets/oneos_btaudio"
sha256sum "$DIR/../assets/oneos_btaudio"
