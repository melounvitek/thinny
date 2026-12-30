#!/bin/sh
# Run inside the guest, with Thinny's command on stdin. Stage everything before replacing any file.
set -eu
umask 022
mkdir -p "$1"
cd "$1"
stage=$(mktemp -d .install.XXXXXXXX)
trap 'rm -rf "$stage"' EXIT
cat > "$stage/transcribe.mjs"

raw=https://raw.githubusercontent.com
tiny=$raw/dkaraush/tinyasr/c2e03f26442ab2e4b9e14c3919a85eede2f86d84
silero=$raw/snakers4/silero-vad/446da2ad95fc90d67a3b12e12ea3f5410b9b3ec4

fetch() {
    # URL, installed name, SHA-256, and for models also SHA-256 before decompression.
    if [ -f "$2" ] && echo "$3  $2" | sha256sum --check --status; then return; fi
    curl -qfsSL --proto '=https' --retry 2 --max-time 120 "$1" > "$stage/$2"
    if [ "$#" = 4 ]; then
        echo "$4  $stage/$2" | sha256sum --check --quiet
        mv "$stage/$2" "$stage/$2.gz"
        gzip -d "$stage/$2.gz"
    fi
    echo "$3  $stage/$2" | sha256sum --check --quiet
}

fetch "$tiny/web/tinyasr.wasm" tinyasr.wasm feaf674f85b66ff80243397f3c10f103d5eef92ffae277490601ea45af2eb0e7
fetch "$tiny/LICENSE" TinyASR-LICENSE cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30
fetch "$silero/LICENSE" Silero-LICENSE 2e63e9a38b6e8fc0c7bc37ce174caca1862870856c6daf5697cfb785e925520b
fetch "$tiny/models/pl-cs-sk.tzf.gz" pl-cs-sk.tzf \
    85fe86f3c4dd21c290d8e564def1b3c0b45c92590a39f17baf3205d16189ca84 \
    571550b959e5214de3d8426db75cf108eda63bb532795200c32f0838fbb91849
fetch "$tiny/models/silero_vad.onnx.gz" silero_vad.onnx \
    f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31 \
    4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13
mv "$stage"/* .
