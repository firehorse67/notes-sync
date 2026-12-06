# Notes Sync

A native Linux WYSIWYG notes application built with Python, GTK4, and Libadwaita. Notes are stored as standard Markdown files in a local directory that syncs with Google Drive via rclone.

---

## Features

### Editor
- **Rich text editing** — headings (H1–H3), bold, italic, bullet lists, numbered lists, inline code, and fenced code blocks, all rendered live in the editor
- **Smart list behaviour** — Enter continues a list item with the next number or bullet; Enter on an empty list item exits the list; Backspace at the start converts back to normal text
- **Attachments** — drag-and-drop or button to attach files (PDF, images, ZIP, etc.); displayed as a pill bar below the editor with open and delete buttons; stored in a `.attachments/` subfolder alongside the note
- **Autosave** — saves 2 seconds after typing stops; manual save also available (Ctrl+S)
- **Undo/redo** — full history; tag edits do not clear the undo stack

### Organisation
- **Notebooks** — group notes into subdirectories via a dropdown selector; create and rename notebooks
- **Tags** — YAML front matter tags with per-note editing, a filter dropdown in the sidebar, and a global tag manager (rename/delete a tag across all notes at once)
- **Note pinning** — pin important notes to the top of the list via right-click → Pin; indicated by a pin icon on the row
- **Full-text search** — the sidebar search entry searches note titles and full body content (mtime-cached index; no background daemon required)

### Sync
- **Two-way Google Drive sync** — the header bar Sync button runs `rclone bisync`, so changes made on either side reach the other. The first sync merges both sides without deleting anything
- **Conflicts** — if a note changed on both sides, the newer one is kept and the other is saved beside it as a `conflict` copy. Sync stops if more than half the notes would be deleted
- **Optional mount** — `mount_gdrive.sh` mounts the Drive folder directly instead; the Sync button then has nothing to do
- **External change detection** — a note changed by a sync or import reloads automatically, or shows a banner if you have unsaved changes
- **Backups** — local notes replaced by a sync, an import or a conflicting save are kept in `~/.local/share/notes-sync/backups/`

### AI Assistant
- **Gemini** answers questions about your notes — summarise, rewrite, search across notes
- When a note has a PDF attachment, tick *Include* to ask about the PDF too
- Questions are sent to Google along with the open note and your other notes (only the relevant ones in a large workspace)
- Workspace context (note list + contents) is cached in the background so queries are fast even on a network-mounted drive
- Responses stream in as they are written
- The Gemini model can be changed in **Settings** (defaults to `gemini-4-hydrogen`)
- Enter your API key in **Settings** (gear icon); it is stored locally in `~/.config/notes-sync/config.json` and is never committed to the repository

### Import / Export
- Export a single note as Markdown, JSON, or PDF
- Export a notebook or the entire project as a ZIP archive or JSON bundle
- Import notes from Markdown or JSON; import notebooks from ZIP
- **Brief compatibility** — every JSON export (note, notebook or whole project) is a file [Brief](https://github.com/firehorse67/brief) can import, and every JSON import accepts Brief exports
  - Notebooks travel as `notebook:<name>` labels; tags ↔ labels; the first `# heading` ↔ title
  - Each note keeps a stable `brief_id` (and `color`, `created`) in its front matter, so importing updates the matching note instead of duplicating it. A note is only replaced by a newer copy. (A note renamed or moved after export, without a `brief_id` yet, is imported as a new note)
  - Re-importing a notes-sync export restores the original Markdown exactly; Brief list notes become bullet lists; attachments aren't carried over

---

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

---

## Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| Ctrl+S | Save note |
| Ctrl+N | New note |
| Ctrl+B | Bold |
| Ctrl+I | Italic |
| Ctrl+1 / 2 / 3 | Heading 1 / 2 / 3 |
| Ctrl+8 | Bullet list |
| Ctrl+9 | Numbered list |
| Ctrl+` | Code block |
| Ctrl+0 | Normal paragraph |

---

## Note Format

Notes are plain Markdown files with an optional YAML front matter block:

```markdown
---
tags: [work, ideas]
pinned: true
---
# My Note Title

Body content here...
```

Attachments are referenced as standard Markdown links at the end of the body:

```markdown
[report.pdf](.attachments/report.pdf)
```

---

## Installation

### System dependencies

```bash
sudo apt update
sudo apt install python3 python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 python3-markdown rclone fuse3
```

### Clone and run

```bash
git clone https://github.com/firehorse67/notes-sync.git
cd notes-sync
python3 run.py
```

---

## Configuration

### Notes directory and sync command

Edit `notes_app/config.py` to set your notes directory and Google Drive folder:

```python
NOTES_DIR = os.path.expanduser("~/Sync/GoogleDrive/Notes/")

# Adjust remote name and path to match your rclone config
# Run `rclone listremotes` to see available remotes
RCLONE_REMOTE = 'gdrive:Notes'
```

### AI API key

Open **Settings** (gear icon in the header bar) and enter your key:

- **Gemini API key** — from [aistudio.google.com](https://aistudio.google.com)

The key is saved to `~/.config/notes-sync/config.json` on your local machine and is never stored in the repository.

---

## Setting up Google Drive Sync

### 1. Configure the rclone remote

```bash
rclone config
```

- Choose **n** (New remote)
- Name it **`gdrive`** (or update `RCLONE_REMOTE` in `config.py` to match your chosen name)
- Type: **`drive`** (Google Drive)
- Enter your own client\_id and client\_secret ([how to create them](https://rclone.org/drive/#making-your-own-client-id)); rclone's shared one is being retired during 2026
- Scope: **`1`** (Full access)
- Auto-config: **y** — a browser window will open to authorise

### 2. Create the remote folder

Create a folder named `Notes` in the root of your Google Drive.

### 3. Mount on login (optional)

Use the included `mount_gdrive.sh` script to mount Google Drive at startup. Add it to your session's Startup Applications with a 5-second delay to allow the network to initialise.

---

## Testing sync

The included `test_sync.sh` script simulates external sync events (new note, new notebook, external edit) to verify that the file monitor and hot-reload logic work correctly:

```bash
./test_sync.sh add-note
./test_sync.sh add-folder
./test_sync.sh modify-active
./test_sync.sh clean
```

---

## License

MIT — see [LICENSE](LICENSE).
