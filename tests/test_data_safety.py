"""Saves, renames, imports and the mount script must not lose notes."""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

os.environ["HOME"] = tempfile.mkdtemp(prefix="notes-sync-test-home-")

from gi.repository import GLib  # noqa: E402
from notes_app import ai_helper, drive_sync, file_manager as fm_mod  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def pump(seconds=0.3):
    end = time.time() + seconds
    while time.time() < end:
        GLib.MainContext.default().iteration(False)
        time.sleep(0.002)


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)


class NoteCase(TempCase):
    NOTE = "---\ntags: [keep]\npinned: true\n---\n# A\n\nbody\n"

    def setUp(self):
        super().setUp()
        self.notes = os.path.join(self.tmp, "notes")
        self.backups = os.path.join(self.tmp, "backups")
        self.path = os.path.join(self.notes, "Home", "A.md")
        write(self.path, self.NOTE)
        p = mock.patch.object(fm_mod, "BACKUP_DIR", self.backups)
        p.start()
        self.addCleanup(p.stop)
        with mock.patch.object(fm_mod, "ensure_notes_dir", return_value=self.notes):
            self.fm = fm_mod.FileManager()
        self.fm.set_active_notebook("Home")
        pump()
        self.fm.load_file(self.path)
        pump()
        self.loaded, self.conflicts = [], []
        self.fm.connect("file-loaded", lambda _o, _p, body: self.loaded.append(body))
        self.fm.connect("external-change-detected", lambda _o, dirty: self.conflicts.append(dirty))

    def save(self, text, **kw):
        result = []
        self.fm.save_active_file(text, on_complete=result.append, **kw)
        pump()
        return result[0]

    def replace_like_rclone(self, text, mtime=None):
        part = self.path + ".partial"
        write(part, text)
        if mtime:
            os.utime(part, (mtime, mtime))
        os.replace(part, self.path)

    def backed_up(self):
        return [read(os.path.join(r, f)) for r, _, fs in os.walk(self.backups) for f in fs]


class SaveTests(NoteCase):
    def test_rename_keeps_tags(self):
        new = self.fm.rename_note(self.path, "B")
        self.assertTrue(self.save("# B\n"))
        self.assertEqual(read(new), "---\ntags: [keep]\npinned: true\n---\n# B\n")

    def test_notebook_rename_follows_open_note(self):
        self.assertTrue(self.fm.rename_notebook("Home", "House"))
        self.assertTrue(self.save("# A2\n"))
        self.assertIn("# A2", read(os.path.join(self.notes, "House", "A.md")))

    def test_external_tag_change_survives_save(self):
        write(self.path, self.NOTE.replace("[keep]", "[keep, remote]"))
        self.assertTrue(self.save("# A\n\nedited\n"))
        self.assertIn("tags: [keep, remote]", read(self.path))

    def test_synced_file_with_older_mtime_reloads_open_note(self):
        self.replace_like_rclone("---\ntags: []\n---\nFROM DRIVE\n", mtime=1_700_000_000)
        pump(1)
        self.assertEqual(self.loaded, ["FROM DRIVE\n"])

    def test_own_saves_are_not_conflicts(self):
        for i in range(5):
            self.fm.dirty = True
            self.fm.save_active_file(f"v{i}\n")
        pump(1)
        self.assertEqual((self.conflicts, self.loaded), ([], []))
        self.assertTrue(read(self.path).endswith("v4\n"))

    def test_conflicting_autosave_stops_and_forced_save_backs_up(self):
        self.fm.dirty = True
        self.replace_like_rclone("FROM DRIVE\n", mtime=1_700_000_000)
        self.assertFalse(self.save("mine\n"))
        self.assertEqual(read(self.path), "FROM DRIVE\n")
        self.assertIn(True, self.conflicts)
        self.assertTrue(self.save("mine\n", force=True))
        self.assertIn("mine\n", read(self.path))
        self.assertEqual(self.backed_up(), ["FROM DRIVE\n"])


class BriefImportTests(NoteCase):
    def export(self):
        out = os.path.join(self.tmp, "o.json")
        self.assertTrue(self.fm.export_to_brief(out, paths=[self.path]))
        return json.loads(read(out))

    def test_import_matches_original_without_duplicate(self):
        self.assertEqual(self.fm.import_brief_payload(self.export()), 1)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["A.md"])
        self.assertEqual(self.fm.last_import_summary, "Import: 1 unchanged")

    def test_older_import_keeps_newer_note(self):
        payload = self.export()
        payload["notes"][0].update(body="old", updatedAt="2020-01-01T00:00:00Z")
        self.fm.import_brief_payload(payload)
        self.assertEqual(read(self.path), self.NOTE)
        self.assertIn("newer here", self.fm.last_import_summary)

    def test_newer_import_updates_backs_up_and_refreshes_editor(self):
        payload = self.export()
        payload["notes"][0].update(body="FROM BRIEF", updatedAt="2099-01-01T00:00:00Z")
        self.fm.import_brief_payload(payload)
        pump(1)
        self.assertIn("FROM BRIEF", self.loaded[-1])
        self.assertEqual(self.backed_up(), [self.NOTE])


@unittest.skipUnless(shutil.which("rclone"), "rclone not installed")
class DriveSyncTests(TempCase):
    """Real rclone bisync between two local folders."""

    def setUp(self):
        super().setUp()
        self.a, self.b = (os.path.join(self.tmp, d) for d in ("local", "drive"))
        env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": os.path.join(self.tmp, "cache"),
                                           "RCLONE_CONFIG": os.path.join(self.tmp, "rclone.conf")})
        env.start()
        self.addCleanup(env.stop)
        for i in range(4):
            write(f"{self.a}/same{i}.md", "x")
        write(f"{self.a}/local.md", "L")
        write(f"{self.b}/Phone/remote.md", "R")

    def sync(self):
        return drive_sync.run_sync(self.a, self.b, os.path.join(self.tmp, "bk"))

    def test_both_directions(self):
        self.assertEqual(self.sync(), (True, ""))  # first run merges
        self.assertEqual(read(f"{self.a}/Phone/remote.md"), "R")
        self.assertEqual(read(f"{self.b}/local.md"), "L")

        write(f"{self.b}/same0.md", "edited on phone")
        os.remove(f"{self.b}/same1.md")
        write(f"{self.a}/new.md", "N")
        self.assertEqual(self.sync(), (True, ""))
        self.assertEqual(read(f"{self.a}/same0.md"), "edited on phone")
        self.assertFalse(os.path.exists(f"{self.a}/same1.md"))
        self.assertEqual(read(f"{self.b}/new.md"), "N")
        kept = [f for _, _, fs in os.walk(os.path.join(self.tmp, "bk")) for f in fs]
        self.assertEqual(sorted(kept), ["same0.md", "same1.md"])

    def test_conflict_keeps_both_versions(self):
        self.sync()
        write(f"{self.a}/local.md", "mine")
        write(f"{self.b}/local.md", "theirs, newer")
        os.utime(f"{self.a}/local.md", (time.time() - 60,) * 2)
        self.assertEqual(self.sync(), (True, ""))
        texts = {read(os.path.join(self.a, f)) for f in os.listdir(self.a) if f.startswith("local")}
        self.assertEqual(texts, {"mine", "theirs, newer"})
        self.assertEqual(read(f"{self.a}/local.md"), "theirs, newer")
        self.assertTrue(all(f.endswith(".md") for f in os.listdir(self.a) if f.startswith("local")),
                        os.listdir(self.a))

    def test_mass_delete_is_refused_then_recovers(self):
        self.sync()
        for i in range(4):
            os.remove(f"{self.b}/same{i}.md")
        ok, message = self.sync()
        self.assertFalse(ok)
        self.assertIn("more than half", message)
        self.assertTrue(os.path.exists(f"{self.a}/same0.md"))
        for i in range(4):
            write(f"{self.b}/same{i}.md", "x")
        self.assertEqual(self.sync(), (True, ""))


class MountScriptTests(TempCase):
    def run_script(self, mounted, mount_ok=True):
        self.notes = os.path.join(self.tmp, "Sync/GoogleDrive/Notes")
        flag = os.path.join(self.tmp, "mounted")
        if mounted:
            write(flag, "")
        fakes = {
            "findmnt": f'[ -e "{flag}" ]',
            "fusermount3": "exit 1",
            "sleep": "exit 0",
            "rclone": f'touch "{flag}"; echo DRIVE > "$3/a.md"' if mount_ok else "exit 1",
        }
        for name, body in fakes.items():
            write(os.path.join(self.tmp, "bin", name), f"#!/bin/sh\n{body}\n")
            os.chmod(os.path.join(self.tmp, "bin", name), 0o755)
        env = dict(os.environ, HOME=self.tmp, PATH=os.path.join(self.tmp, "bin") + ":" + os.environ["PATH"])
        return subprocess.run(["bash", os.path.join(ROOT, "mount_gdrive.sh")], env=env, capture_output=True).returncode

    def setUp(self):
        super().setUp()
        base = os.path.join(self.tmp, "Sync/GoogleDrive/Notes")
        write(f"{base}/a.md", "LOCAL\n")
        write(f"{base}/.attachments/only local.pdf", "P")

    def test_existing_mount_is_left_alone(self):
        self.assertEqual(self.run_script(mounted=True), 0)
        self.assertEqual(read(f"{self.notes}/a.md"), "LOCAL\n")

    def test_failed_mount_restores_local_notes(self):
        self.assertEqual(self.run_script(mounted=False, mount_ok=False), 1)
        self.assertEqual(read(f"{self.notes}/a.md"), "LOCAL\n")
        self.assertEqual(read(f"{self.notes}/.attachments/only local.pdf"), "P")

    def test_drive_version_wins_and_local_is_kept(self):
        self.assertEqual(self.run_script(mounted=False), 0)
        self.assertEqual(read(f"{self.notes}/a.md"), "DRIVE\n")
        self.assertEqual(read(f"{self.notes}/.attachments/only local.pdf"), "P")
        parent = os.path.dirname(self.notes)
        backup = next(d for d in os.listdir(parent) if d.startswith("Notes_local_backup_"))
        self.assertEqual(read(f"{parent}/{backup}/a.md"), "LOCAL\n")


class GeminiTests(unittest.TestCase):
    def ask(self, lines, status=200, error=None):
        r = mock.MagicMock(status_code=status, reason="Bad")
        r.__enter__.return_value = r
        r.iter_lines.return_value = lines
        r.json.return_value = error
        with mock.patch("requests.post", return_value=r) as post:
            try:
                return ai_helper.stream_gemini("SECRET", "hi", note_content="note", on_chunk=self.chunks.append)
            finally:
                self.url = post.call_args.args[0]

    def setUp(self):
        self.chunks = []

    @staticmethod
    def event(*parts):
        return b"data: " + json.dumps({"candidates": [{"content": {"parts": list(parts)}}]}).encode()

    def test_streams_text_without_thoughts_or_key_in_url(self):
        text = self.ask([self.event({"text": "hmm", "thought": True}), b"", self.event({"text": "G'"}),
                         self.event({"text": "day"})])
        self.assertEqual((text, self.chunks), ("G'day", ["G'", "day"]))
        self.assertIn("gemini-helium:streamGenerateContent", self.url)
        self.assertNotIn("SECRET", self.url)

    def test_errors_are_readable(self):
        with self.assertRaisesRegex(ValueError, "quota"):
            self.ask([], 429, {"error": {"message": "quota"}})
        with self.assertRaisesRegex(ValueError, "(?s)denied.*aistudio.google.com/api-keys"):
            self.ask([], 403, {"error": {"message": "denied"}})
        with self.assertRaisesRegex(ValueError, "SAFETY"):
            self.ask([b'data: {"promptFeedback": {"blockReason": "SAFETY"}}'])


if __name__ == "__main__":
    unittest.main()
