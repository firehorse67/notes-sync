"""Two-way Google Drive sync using `rclone bisync`. No GTK imports, so it can be tested directly."""
import os
import re
import subprocess
from datetime import datetime

# bisync's message when it has never run for this pair of folders
_NEEDS_FIRST_RUN = "cannot find prior Path1 or Path2 listings"


def build_command(local_dir, remote, backup_dir, first_run=False):
    cmd = [
        "rclone", "bisync", local_dir, remote,
        # Both sides changed: keep the newer text, and keep the other as a "conflict" copy
        "--conflict-resolve", "newer", "--conflict-loser", "num", "--suffix-keep-extension",
        # Local files that get replaced or deleted are moved here first
        "--backup-dir1", backup_dir,
        "--resilient", "--recover", "--max-lock", "2m",
        "--create-empty-src-dirs",
        "--exclude", ".tmp_*",
        "--drive-skip-gdocs",
    ]
    if first_run:
        # Merges both sides without deleting anything
        cmd += ["--resync", "--resync-mode", "newer"]
    return cmd


def _explain(output):
    """Pick one readable line out of rclone's error output."""
    if re.search(r"too many deletes", output, re.I):
        return "stopped because more than half the notes would be deleted"
    if re.search(r"prior lock file found", output, re.I):
        return "another sync is still running, try again in a few minutes"
    text = re.sub(r"\x1b\[[0-9;]*m", "", output)
    for line in text.splitlines():
        m = re.search(r"(?:ERROR|CRITICAL)\s*:\s*(.+)", line)
        if m:
            return m.group(1).strip()[:160]
    return "check rclone config"


def run_sync(local_dir, remote, backup_root, timeout=600):
    """Sync both ways. Returns (ok, message); message is empty on success."""
    local_dir = local_dir.rstrip("/")
    if os.path.ismount(local_dir):
        return True, ""  # an rclone mount already writes straight to Drive

    backup_dir = os.path.join(backup_root, "sync-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    try:
        for first_run in (False, True):
            r = subprocess.run(build_command(local_dir, remote, backup_dir, first_run),
                               timeout=timeout, capture_output=True, text=True, errors="replace")
            if r.returncode == 0:
                return True, ""
            output = r.stderr + r.stdout
            if first_run or _NEEDS_FIRST_RUN not in output:
                break
        return False, _explain(output)
    except FileNotFoundError:
        return False, "rclone is not installed"
    except subprocess.TimeoutExpired:
        return False, "timed out"
    except OSError as e:
        return False, str(e)
