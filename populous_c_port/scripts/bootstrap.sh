#!/bin/sh
# Bootstrap the Populous C/SDL2 port on a fresh Debian/Ubuntu/WSL2 machine.
#
#   scripts/bootstrap.sh --check     verify only; print exact install commands
#   scripts/bootstrap.sh             verify, extract data if needed, build, `make test`
#   scripts/bootstrap.sh --sanitize  additionally run `make test-sanitize`
#
# Never installs packages and never calls sudo. If SDL2 headers are missing
# system-wide, a local toolchain env file is sourced when present:
# $POPULOUS_TOOLCHAIN_ENV, else ~/.local/share/populous-toolchain/env.sh.
set -u

mode=build
sanitize=0
for argument in "$@"; do
    case "$argument" in
        --check) mode=check ;;
        --sanitize) sanitize=1 ;;
        -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
        *) printf 'bootstrap: unknown option %s\n' "$argument" >&2; exit 2 ;;
    esac
done

port=$(cd "$(dirname "$0")/.." && pwd)
repo=$(cd "$port/.." && pwd)
export_dir="$repo/binaries/populous-extracted"
adf="$repo/binaries/populous.adf"
missing_packages=
problems=0

have() { command -v "$1" >/dev/null 2>&1; }
ok() { printf '  ok      %s\n' "$*"; }
bad() { printf '  MISSING %s\n' "$*"; problems=$((problems + 1)); }
need_package() { missing_packages="$missing_packages $1"; }

sdl_found() {
    if have sdl2-config && sdl2-config --cflags >/dev/null 2>&1; then return 0; fi
    have pkg-config && pkg-config --exists sdl2
}

# SDL check compiles and links a probe, so headers and the library must match.
sdl_links() {
    probe_dir=$(mktemp -d) || return 1
    printf '#include <SDL.h>\nint main(void){SDL_version v;SDL_GetVersion(&v);return v.major!=2;}\n' >"$probe_dir/p.c"
    if have sdl2-config; then flags=$(sdl2-config --cflags --libs); else flags=$(pkg-config --cflags --libs sdl2); fi
    # shellcheck disable=SC2086
    ${CC:-cc} "$probe_dir/p.c" -o "$probe_dir/p" $flags >/dev/null 2>&1 && "$probe_dir/p"
    status=$?
    rm -rf "$probe_dir"
    return $status
}

printf 'Populous bootstrap (%s) in %s\n' "$mode" "$repo"

if ! sdl_found; then
    env_file=${POPULOUS_TOOLCHAIN_ENV:-$HOME/.local/share/populous-toolchain/env.sh}
    if [ -f "$env_file" ]; then
        # shellcheck disable=SC1090
        . "$env_file"
        ok "sourced local toolchain $env_file"
    fi
fi

printf 'Tools:\n'
if have "${CC:-cc}"; then ok "C compiler: $(${CC:-cc} --version 2>/dev/null | head -n 1)"
else bad "C compiler (${CC:-cc})"; need_package build-essential; fi
if have make && make --version 2>/dev/null | head -n 1 | grep -q 'GNU Make'; then ok "$(make --version | head -n 1)"
else bad "GNU make"; need_package make; fi
if have pkg-config || have sdl2-config; then ok "pkg-config/sdl2-config"
else bad "pkg-config"; need_package pkg-config; fi
if sdl_found && sdl_links; then
    if have sdl2-config; then version=$(sdl2-config --version); else version=$(pkg-config --modversion sdl2); fi
    ok "SDL2 $version (compiles and links)"
else bad "SDL2 development files"; need_package libsdl2-dev; fi
if have python3; then ok "$(python3 --version 2>&1)"
else bad "python3 (asset extraction and extractor tests)"; need_package python3; fi
if have timeout; then ok "timeout (coreutils)"
else printf '  note    no timeout(1): tests run without time limits\n'; fi

printf 'Game data:\n'
required="raw/level.dat raw/land0 raw/land1 raw/land2 raw/land3 raw/load.pic raw/demo.pic raw/qaz.pic
raw/lord.pic raw/font.dat raw/mouths.pic raw/sprites0.dat raw/spr_320.dat raw/gmusic1 raw/gwords raw/popsam
pixels/load.pic.indices.u8 pixels/demo.pic.indices.u8 pixels/qaz.pic.indices.u8 pixels/lord.pic.indices.u8
pixels/sprites0.dat.indices.u8 pixels/sprites0.dat.keep.u8 pixels/land0.indices.u8 pixels/land0.keep.u8"
data_missing=0
for name in $required; do [ -f "$export_dir/$name" ] || data_missing=$((data_missing + 1)); done
extract=0
if [ "$data_missing" -eq 0 ]; then ok "export complete: $export_dir"
elif [ -f "$adf" ] && [ ! -e "$export_dir" ]; then
    printf '  todo    export absent; will run: python3 populous_c_port/extract_assets.py binaries/populous.adf binaries/populous-extracted\n'
    extract=1
else
    bad "$data_missing export file(s) in $export_dir"
    printf '          Put your original Populous ADF at %s and remove the incomplete\n' "$adf"
    printf '          export, then: python3 %s/extract_assets.py %s %s\n' "$port" "$adf" "$export_dir"
fi

if [ -n "$missing_packages" ]; then
    printf '\nInstall the missing prerequisites with:\n  sudo apt-get update && sudo apt-get install -y%s\n' "$missing_packages"
fi
if [ "$problems" -ne 0 ]; then
    printf '\nbootstrap: %d problem(s); nothing built.\n' "$problems"
    exit 1
fi
if [ "$mode" = check ]; then
    printf '\nbootstrap --check: all prerequisites present.\n'
    exit 0
fi

set -e
if [ "$extract" -eq 1 ]; then python3 "$port/extract_assets.py" "$adf" "$export_dir"; fi
make -s -C "$port" all test
if [ "$sanitize" -eq 1 ]; then make -s -C "$port" test-sanitize; fi
printf '\nbootstrap: build and tests passed. Start with %s/populous_init_port\n' "$port"
