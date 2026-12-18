#!/bin/sh
#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
# Usage: merge-lwm2m-models.sh DEST SRC...
# Copies the *.xml files of each existing SRC into DEST and removes the others
# from DEST. A file name in more than one SRC is an error: the Django and
# Leshan loaders reject duplicate object IDs.

set -eu
dest=$1
shift
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
for src in "$@"; do
    [ -d "$src" ] || continue
    for f in "$src"/*.xml; do
        [ -e "$f" ] || continue
        name=$(basename "$f")
        if [ -e "$tmp/$name" ]; then
            echo "LwM2M model $name is in more than one source" >&2
            exit 1
        fi
        cp "$f" "$tmp/$name"
    done
done
mkdir -p "$dest"
chmod 755 "$dest"
rsync -rc --delete --itemize-changes --chmod=D755,F644 "$tmp/" "$dest/"
