#!/bin/sh
# Run as the instance account, with the packaged plugin.js on stdin.
set -eu
umask 077
root=$1/desktop-plugins
dir=$root/thinny-minimal
[ ! -L "$root" ] && [ ! -L "$dir" ] || exit 0

if [ "$2" = add ]; then
    # A resumed add may already have a Webapp, even without the plugin.
    [ ! -e "$1/ui-preferences.json" ] && [ ! -e "$dir" ] || exit 0
    mkdir -p "$root"
else
    # Never adopt another plugin, undo a removal or replace a local edit.
    [ -d "$dir" ] || exit 0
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
if [ "$2" = add ]; then
    mv -nT "$stage" "$dir"
elif ! cmp -s .thinny.sha256 "$dir/.thinny.sha256"; then
    mv -T plugin.js "$dir/plugin.js"
    mv -T .thinny.sha256 "$dir/.thinny.sha256"
fi
