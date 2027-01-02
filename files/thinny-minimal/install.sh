#!/bin/sh
# Run as the instance account, with the packaged plugin.js on stdin.
set -eu
umask 077
root=$1/desktop-plugins
dir=$root/thinny-minimal
seen=$1/.thinny-minimal-installed
current=
[ ! -L "$root" ] && [ ! -L "$dir" ] && [ ! -L "$seen" ] || exit 0

if [ ! -e "$dir" ]; then
    # Remember a removal even when the whole plugin directory was moved away.
    [ ! -e "$seen" ] || exit 0
    [ ! -e "$root" ] || [ -d "$root" ] || exit 0
    mkdir -p "$root"
else
    [ -d "$dir" ] || exit 0
    # Remember manual and edited copies too, without taking them over.
    [ -e "$seen" ] || touch "$seen"
    cd "$dir"
    for file in plugin.js .thinny.sha256; do
        [ -f "$file" ] && [ ! -L "$file" ] || exit 0
    done
    current=$(sha256sum plugin.js) || exit 0
    printf '%s\n' "$current" | cmp -s - .thinny.sha256 || exit 0
fi

stage=$(mktemp -d "$1/.thinny-minimal.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
cd "$stage"
cat > plugin.js
sha256sum plugin.js > .thinny.sha256
if [ -z "$current" ]; then
    mv -nT "$stage" "$dir"
    touch "$seen"
elif ! cmp -s .thinny.sha256 "$dir/.thinny.sha256"; then
    mv -T plugin.js "$dir/plugin.js"
    mv -T .thinny.sha256 "$dir/.thinny.sha256"
fi
