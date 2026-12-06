#!/bin/bash

# Mount the Google Drive Notes folder at the local notes path.
# Never deletes notes: local files are moved aside first, and only files that
# Drive doesn't have are copied back, once.
LOCAL_DIR="$HOME/Sync/GoogleDrive/Notes"
REMOTE="gdrive:Notes"
BACKUP_DIR="$HOME/Sync/GoogleDrive/Notes_local_backup_$(date +%Y%m%d-%H%M%S)-$$"

shopt -s dotglob nullglob   # include .attachments/; empty globs expand to nothing

is_mounted() { findmnt -M "$LOCAL_DIR" >/dev/null 2>&1; }

command -v findmnt >/dev/null || { echo "Error: findmnt (util-linux) is required." >&2; exit 1; }

# 1. Already mounted? Leave a working mount alone; only clear a dead one.
if is_mounted; then
    if ls "$LOCAL_DIR" >/dev/null 2>&1; then
        echo "Already mounted at $LOCAL_DIR. Nothing to do."
        exit 0
    fi
    echo "--> Clearing a dead mount..."
    fusermount3 -uz "$LOCAL_DIR"
    if is_mounted; then
        echo "Error: could not unmount $LOCAL_DIR. Nothing was changed." >&2
        exit 1
    fi
fi

mkdir -p "$LOCAL_DIR" || exit 1

# 2. Move local notes aside so the mount point is empty
local_entries=("$LOCAL_DIR"/*)
if [ "${#local_entries[@]}" -gt 0 ]; then
    echo "--> Moving local notes to $BACKUP_DIR..."
    mkdir "$BACKUP_DIR" || exit 1
    if ! mv -n "${local_entries[@]}" "$BACKUP_DIR/"; then
        echo "Error: could not move local notes aside. Putting them back." >&2
        moved=("$BACKUP_DIR"/*)
        [ "${#moved[@]}" -gt 0 ] && mv -n "${moved[@]}" "$LOCAL_DIR/"
        exit 1
    fi
fi

# 3. Mount
echo "--> Mounting $REMOTE..."
rclone mount "$REMOTE" "$LOCAL_DIR" --vfs-cache-mode writes --daemon
status=$?
sleep 2
if [ "$status" -ne 0 ] || ! is_mounted; then
    echo "Error: failed to mount $REMOTE." >&2
    if [ -d "$BACKUP_DIR" ] && ! is_mounted; then
        echo "--> Putting local notes back..." >&2
        mv -n "$BACKUP_DIR"/* "$LOCAL_DIR/" && rmdir "$BACKUP_DIR"
    fi
    exit 1
fi

# 4. Add only what Drive doesn't have. Drive's version always wins;
#    this computer's version stays in the backup folder.
if [ -d "$BACKUP_DIR" ]; then
    echo "--> Adding local notes that aren't on Drive yet..."
    (cd "$BACKUP_DIR" && find . -type f -print0) | while IFS= read -r -d '' f; do
        if [ ! -e "$LOCAL_DIR/$f" ]; then
            mkdir -p "$LOCAL_DIR/$(dirname "$f")" && cp -p "$BACKUP_DIR/$f" "$LOCAL_DIR/$f"
        fi
    done
    echo "Your previous local notes are kept in $BACKUP_DIR"
fi

echo "Success! Edits in $LOCAL_DIR now go straight to Google Drive."
