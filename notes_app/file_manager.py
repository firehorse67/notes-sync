import os
import json
import shutil
import zipfile
import tempfile
import threading
from gi.repository import GObject, Gio, GLib
from datetime import datetime
from .config import ensure_notes_dir, BACKUP_DIR, RCLONE_REMOTE
from . import drive_sync
from . import note_format as nf

class FileManager(GObject.Object):
    __gsignals__ = {
        'files-changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'file-loaded': (GObject.SignalFlags.RUN_FIRST, None, (str, str)),  # path, content
        'external-change-detected': (GObject.SignalFlags.RUN_FIRST, None, (bool,)),  # has_unsaved_changes
        'save-status-changed': (GObject.SignalFlags.RUN_FIRST, None, (str,)),  # "saved", "unsaved", "saving"
        'notebooks-changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'note-saved': (GObject.SignalFlags.RUN_FIRST, None, (str, str, GObject.TYPE_DOUBLE)),  # path, title, mtime
        'sync-status-changed': (GObject.SignalFlags.RUN_FIRST, None, (str,)),  # "syncing", "done", "error"
    }

    def __init__(self):
        GObject.Object.__init__(self)
        self.notes_dir = ensure_notes_dir()
        
        self.active_notebook = None  # None means root notes_dir
        self.active_file_path = None
        self.active_file_mtime = 0
        self.dirty = False
        self.auto_save_enabled = True
        
        self._autosave_timer_id = None
        self._metadata_cache = {}
        self._cached_front_matter = {}   # path -> front_matter_str; avoids re-read on every save
        self._suppress_files_changed = False  # batches signal during global tag ops
        self._content_index = {}         # path -> {mtime, text} for full-text search
        self._files_changed_debounce_id = None   # debounce rapid file-monitor events
        self._notebooks_changed_pending = False  # guard against idle_add flood in root monitor
        self._ext_change_timer_id = None         # debounce CHANGES_DONE_HINT events
        
        self._index_in_progress = False

        self._known_disk = {}                    # path -> (mtime, body) as this app last read or wrote it
        self._save_lock = threading.Lock()       # one save at a time
        self.last_sync_error = ""
        self.last_import_summary = ""
        
        # Dual monitors: 
        # 1. Root monitor for tracking notebooks (subdirs)
        self.root_file = Gio.File.new_for_path(self.notes_dir)
        self.root_monitor = self.root_file.monitor_directory(Gio.FileMonitorFlags.NONE, None)
        self.root_monitor.connect("changed", self._on_root_monitor_changed)
        
        # 2. Active directory monitor for notes
        self.active_monitor = None
        self._update_active_monitor()
        
        # Load local metadata cache
        self._load_metadata_cache()
        
        # Generate default Markdown Tips note
        self._ensure_markdown_tips_note()
        self.build_search_index_async()

    def _load_metadata_cache(self):
        cache_path = os.path.expanduser("~/.config/notes-sync/metadata_cache.json")
        if not os.path.exists(cache_path):
            self._metadata_cache = {}
            return
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                self._metadata_cache = json.load(f)
        except Exception as e:
            print(f"Error loading metadata cache: {e}")
            self._metadata_cache = {}

    def _save_metadata_cache(self):
        cache_dir = os.path.expanduser("~/.config/notes-sync")
        cache_path = os.path.join(cache_dir, "metadata_cache.json")
        try:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(self._metadata_cache, f, indent=4)
        except Exception as e:
            print(f"Error saving metadata cache: {e}")

    def build_search_index_async(self):
        """Index all notes recursively and update metadata in a background thread."""
        if self._index_in_progress:
            return
            
        self._index_in_progress = True
        
        # Take local snapshots of caches on the main thread
        cache_snapshot = dict(self._metadata_cache)
        content_snapshot = dict(self._content_index)
        
        def index_worker():
            if not os.path.exists(self.notes_dir):
                self._index_in_progress = False
                return
            try:
                metadata_updates = {}
                content_updates = {}
                all_found_paths = set()
                
                for root, dirs, files in os.walk(self.notes_dir):
                    dirs[:] = [d for d in dirs if not d.startswith('.')]
                    for file in files:
                        if file.endswith(".md"):
                            path = os.path.join(root, file)
                            all_found_paths.add(path)
                            try:
                                mtime = os.path.getmtime(path)
                                sz = os.path.getsize(path)
                                
                                cached_meta = cache_snapshot.get(path)
                                cached_content = content_snapshot.get(path)
                                
                                needs_parse = (
                                    not cached_meta or cached_meta.get('mtime') != mtime or
                                    not cached_content or cached_content.get('mtime') != mtime or
                                    'size' not in cached_meta
                                )
                                
                                if needs_parse:
                                    with open(path, "r", encoding="utf-8") as f:
                                        content = f.read()
                                    parsed = nf.parse_note(content, os.path.basename(path)[:-3])
                                    fm, body = parsed['front_matter'], parsed['content']
                                    tags = parsed['meta']['tags']
                                    pinned = parsed['meta']['pinned']
                                    title = parsed['title']

                                    metadata_updates[path] = {
                                        'mtime': mtime,
                                        'tags': tags,
                                        'title': title,
                                        'pinned': pinned,
                                        'size': sz,
                                        'front_matter': fm
                                    }
                                    content_updates[path] = {
                                        'mtime': mtime,
                                        'text': body
                                    }
                            except Exception:
                                continue
                                
                def apply_updates():
                    self._metadata_cache.update(metadata_updates)
                    self._content_index.update(content_updates)
                    
                    # Update front-matter cache
                    for p, meta in metadata_updates.items():
                        if 'front_matter' in meta:
                            self._cached_front_matter[p] = meta['front_matter']
                    
                    # Remove deleted files from caches
                    for p in list(self._metadata_cache.keys()):
                        if p not in all_found_paths:
                            self._metadata_cache.pop(p, None)
                            self._cached_front_matter.pop(p, None)
                    for p in list(self._content_index.keys()):
                        if p not in all_found_paths:
                            self._content_index.pop(p, None)
                            
                    self._save_metadata_cache()
                    self.emit('files-changed')
                    return GLib.SOURCE_REMOVE
                    
                GLib.idle_add(apply_updates)
            except Exception as e:
                print(f"Error in indexing worker: {e}")
            finally:
                self._index_in_progress = False

        threading.Thread(target=index_worker, daemon=True).start()

    def _split_front_matter(self, raw_content):
        """Splits raw note content into (front_matter_str, body_str)."""
        return nf.split_front_matter(raw_content)

    def _get_active_dir(self):
        """Get path to the currently active directory."""
        if self.active_notebook:
            return os.path.join(self.notes_dir, self.active_notebook)
        return self.notes_dir

    def _update_active_monitor(self):
        """Re-create the active monitor on the current active directory."""
        if self.active_monitor:
            self.active_monitor.cancel()
            self.active_monitor = None
            
        target_dir = self._get_active_dir()
        if os.path.exists(target_dir):
            active_file = Gio.File.new_for_path(target_dir)
            self.active_monitor = active_file.monitor_directory(Gio.FileMonitorFlags.NONE, None)
            self.active_monitor.connect("changed", self._on_active_monitor_changed)

    def set_active_notebook(self, notebook):
        """Switch the current notebook."""
        self.cancel_autosave_timer()
        # notebook=None means Root
        self.active_notebook = notebook
        self._update_active_monitor()
        self.build_search_index_async()
        self.emit('files-changed')

    def get_notebooks(self):
        """Get a list of all notebooks (subdirectories)."""
        notebooks = []
        if not os.path.exists(self.notes_dir):
            return notebooks
        try:
            for name in os.listdir(self.notes_dir):
                path = os.path.join(self.notes_dir, name)
                if os.path.isdir(path) and not name.startswith("."):
                    notebooks.append(name)
        except OSError as e:
            print(f"Error listing notebooks: {e}")
        notebooks.sort()
        return notebooks

    def create_notebook(self, name):
        """Create a new notebook folder."""
        safe_name = "".join([c for c in name if c.isalpha() or c.isdigit() or c in ' -_']).strip()
        if not safe_name:
            return False
        path = os.path.join(self.notes_dir, safe_name)
        try:
            os.makedirs(path, exist_ok=True)
            self.emit('notebooks-changed')
            return True
        except OSError as e:
            print(f"Error creating notebook: {e}")
            return False

    def get_files(self):
        """Get all markdown files in the active notebook, sorted by mtime (newest first)."""
        files = []
        target_dir = self._get_active_dir()
        if not os.path.exists(target_dir):
            return files
            
        try:
            for name in os.listdir(target_dir):
                if name.endswith(".md"):
                    path = os.path.join(target_dir, name)
                    cached = self._metadata_cache.get(path)
                    if cached:
                        mtime = cached.get('mtime', 0)
                        tags = cached.get('tags', [])
                        pinned = cached.get('pinned', False)
                    else:
                        mtime = 0
                        tags = []
                        pinned = False
                    files.append({
                        'name': name,
                        'path': path,
                        'mtime': mtime,
                        'tags': tags,
                        'pinned': pinned,
                    })
        except OSError as e:
            print(f"Error listing files: {e}")

        # Pinned notes first, then newest-modified first within each group
        files.sort(key=lambda x: (not x['pinned'], -x['mtime']))
        return files

    def _get_front_matter_metadata(self, file_path, mtime=None):
        """Return {'tags': [...], 'pinned': bool} from YAML front matter with mtime caching."""
        if file_path in self._metadata_cache:
            cached = self._metadata_cache[file_path]
            if mtime is not None:
                if cached.get('mtime') == mtime:
                    return {'tags': cached.get('tags', []), 'pinned': cached.get('pinned', False)}
            else:
                return {'tags': cached.get('tags', []), 'pinned': cached.get('pinned', False)}
        
        # Fallback to avoid synchronous disk read on main thread.
        # The background indexer thread will read the file and update the cache shortly.
        return {'tags': [], 'pinned': False}

    def get_tags_for_file(self, file_path):
        return self._get_front_matter_metadata(file_path)['tags']

    def get_pinned_for_file(self, file_path):
        return self._get_front_matter_metadata(file_path)['pinned']

    def get_body_text(self, file_path):
        """Return lowercased body text for full-text search, cached by mtime."""
        cached = self._content_index.get(file_path)
        if cached:
            return cached['text'].lower()
        return ""

    def get_all_tags(self):
        """Get list of all unique tags in the active notebook."""
        tags_set = set()
        for f in self.get_files():
            for tag in f['tags']:
                tags_set.add(tag)
        return sorted(list(tags_set))

    def get_display_title(self, file_path, mtime=None):
        """Read first line of file. If it starts with # header, return it. Otherwise, return filename."""
        if file_path in self._metadata_cache:
            cached = self._metadata_cache[file_path]
            if cached.get('title') is not None:
                if mtime is not None:
                    if cached.get('mtime') == mtime:
                        return cached['title']
                else:
                    return cached['title']

        # Fallback to avoid synchronous disk read on main thread
        basename = os.path.basename(file_path)
        if basename.endswith(".md"):
            return basename[:-3]
        return basename

    def create_new_note(self, title):
        """Create a new note file in the active notebook."""
        safe_title = "".join([c for c in title if c.isalpha() or c.isdigit() or c in ' -_']).strip()
        if not safe_title:
            safe_title = "Untitled"
            
        filename = f"{safe_title}.md"
        target_dir = self._get_active_dir()
        path = os.path.join(target_dir, filename)
        
        counter = 1
        while os.path.exists(path):
            filename = f"{safe_title}_{counter}.md"
            path = os.path.join(target_dir, filename)
            counter += 1
            
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"---\ntags: []\n---\n# {title}\n\n")
            self.emit('files-changed')
            return path
        except OSError as e:
            print(f"Error creating note: {e}")
            return None

    def delete_note(self, path):
        """Delete note file."""
        if not path or not os.path.exists(path):
            return False
        try:
            os.remove(path)
            if self.active_file_path == path:
                self.active_file_path = None
                self.active_file_mtime = 0
                self.dirty = False
                self.cancel_autosave_timer()
                self.emit('save-status-changed', 'saved')
            self.emit('files-changed')
            return True
        except OSError as e:
            print(f"Error deleting note: {e}")
            return False

    def _remap_paths(self, old, new):
        """Carry the open note and cached tags/text over when a note or notebook folder is renamed."""
        def moved(p):
            if p == old:
                return new
            if p and p.startswith(old + os.sep):
                return new + p[len(old):]
            return None

        for cache in (self._metadata_cache, self._cached_front_matter, self._content_index, self._known_disk):
            for p in list(cache):
                target = moved(p)
                if target:
                    cache[target] = cache.pop(p)
        self.active_file_path = moved(self.active_file_path) or self.active_file_path

    def rename_note(self, path, new_title):
        """Rename note file."""
        if not path or not os.path.exists(path):
            return None
        safe_title = "".join([c for c in new_title if c.isalpha() or c.isdigit() or c in ' -_']).strip()
        if not safe_title:
            return None
            
        new_filename = f"{safe_title}.md"
        target_dir = os.path.dirname(path)
        new_path = os.path.join(target_dir, new_filename)
        
        counter = 1
        while os.path.exists(new_path) and new_path != path:
            new_filename = f"{safe_title}_{counter}.md"
            new_path = os.path.join(target_dir, new_filename)
            counter += 1
            
        try:
            os.rename(path, new_path)
            self._remap_paths(path, new_path)
            self.emit('files-changed')
            return new_path
        except OSError as e:
            print(f"Error renaming note: {e}")
            return None

    def load_file(self, path):
        """Load note file content into memory asynchronously or instantly from cache."""
        if not os.path.exists(path):
            return False
            
        self.cancel_autosave_timer()
        self.active_file_path = path
        self.dirty = False
        
        # Cache-First: try instant load from cache if fresh
        cached_content = self._content_index.get(path)
        cached_meta = self._metadata_cache.get(path)
        if cached_content and cached_meta:
            mtime = cached_content.get('mtime')
            try:
                disk_mtime = os.path.getmtime(path)
                if mtime == disk_mtime:
                    self.active_file_mtime = disk_mtime
                    self.dirty = False
                    
                    body = cached_content['text']
                    self._known_disk[path] = (disk_mtime, body)
                    self.emit('file-loaded', path, body)
                    self.emit('save-status-changed', 'saved')
                    return True
            except OSError:
                pass
        
        # Cache miss or stale: load asynchronously in background
        def run_load():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read()
                mtime = os.path.getmtime(path)
                fm, body = self._split_front_matter(content)
                
                def on_loaded():
                    if self.active_file_path == path:
                        self.active_file_mtime = mtime
                        self.dirty = False
                        self._cached_front_matter[path] = fm
                        self._known_disk[path] = (mtime, body)
                        # Update content cache with original case body
                        self._content_index[path] = {'mtime': mtime, 'text': body}
                        self.emit('file-loaded', path, body)
                        self.emit('save-status-changed', 'saved')
                    return GLib.SOURCE_REMOVE
                
                GLib.idle_add(on_loaded)
            except OSError as e:
                print(f"Error loading note: {e}")
                
        threading.Thread(target=run_load, daemon=True).start()
        return True

    def _backup_file(self, path):
        """Copy a note aside before it is replaced. Raises OSError if that fails."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        dest = os.path.join(os.path.expanduser(BACKUP_DIR), stamp, os.path.relpath(path, self.notes_dir))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(path, dest)
        return dest

    def _changed_elsewhere(self, path, body, mtime):
        """True if the text on disk isn't what this app last read or wrote."""
        known = self._known_disk.get(path)
        if known is None or known[0] == mtime:
            return False
        return known[1].rstrip("\n") != body.rstrip("\n")

    def save_active_file(self, content, on_complete=None, get_content_func=None, force=False):
        """Save content asynchronously to disk, preserving front matter.

        If the note's text was changed outside the app (sync, import), an ordinary save stops
        and reports the conflict. force=True saves anyway, after backing up the other version.
        """
        if not self.active_file_path:
            if on_complete:
                on_complete(False)
            return False
            
        self.cancel_autosave_timer()
        self.emit('save-status-changed', 'saving')
        
        file_path = self.active_file_path
        
        def run_save():
            success = False
            conflict = False
            new_mtime = 0
            with self._save_lock:
                try:
                    # Tags and pins may have changed on disk, so take front matter from there
                    front_matter = self._cached_front_matter.get(file_path)
                    if os.path.exists(file_path):
                        disk_mtime = os.path.getmtime(file_path)
                        with open(file_path, "r", encoding="utf-8") as f:
                            front_matter, disk_body = self._split_front_matter(f.read())
                        conflict = self._changed_elsewhere(file_path, disk_body, disk_mtime)
                        if conflict and force:
                            self._backup_file(file_path)
                            conflict = False
                    if front_matter is None:
                        front_matter = "---\ntags: []\n---\n"

                    if not conflict:
                        # Atomic save
                        temp_fd, temp_path = tempfile.mkstemp(dir=os.path.dirname(file_path), prefix=".tmp_")
                        try:
                            with os.fdopen(temp_fd, 'w', encoding='utf-8') as f:
                                f.write(front_matter + content)
                            new_mtime = os.path.getmtime(temp_path)
                            os.replace(temp_path, file_path)
                        except Exception:
                            if os.path.exists(temp_path):
                                os.remove(temp_path)
                            raise
                        success = True
                        new_mtime = os.path.getmtime(file_path)
                        self._known_disk[file_path] = (new_mtime, content)
                        self._cached_front_matter[file_path] = front_matter
                except (OSError, UnicodeError) as e:
                    print(f"Error saving note: {e}")

            def on_main_thread():
                if self.active_file_path == file_path:
                    if success:
                        self.active_file_mtime = new_mtime
                        self._content_index[file_path] = {'mtime': new_mtime, 'text': content}
                        current_content = get_content_func() if get_content_func else content
                        if current_content == content:
                            self.dirty = False
                            self.emit('save-status-changed', 'saved')
                        else:
                            self.emit('save-status-changed', 'unsaved')
                        # Lightweight update: only refresh this row's title/mtime in sidebar
                        new_title = self.get_display_title(file_path, new_mtime)
                        self.emit('note-saved', file_path, new_title, new_mtime)
                    else:
                        self.emit('save-status-changed', 'unsaved')
                        if conflict:
                            self.emit('external-change-detected', True)

                if on_complete:
                    on_complete(success)
                return False

            GLib.idle_add(on_main_thread)
            
        # Not a daemon thread: quitting the app must not cut a save short
        threading.Thread(target=run_save).start()
        return True

    def handle_content_changed(self, get_content_func):
        """Schedule/trigger autosave if enabled when user types."""
        if not self.active_file_path:
            return
            
        if not self.dirty:
            self.dirty = True
            self.emit('save-status-changed', 'unsaved')
            
        self.cancel_autosave_timer()
        
        if self.auto_save_enabled:
            # Schedule autosave in 2 seconds
            self._autosave_timer_id = GLib.timeout_add_seconds(2, self._autosave_callback, get_content_func)

    def cancel_autosave_timer(self):
        if self._autosave_timer_id is not None:
            GLib.source_remove(self._autosave_timer_id)
            self._autosave_timer_id = None

    def _autosave_callback(self, get_content_func):
        self._autosave_timer_id = None
        if self.active_file_path and self.dirty:
            content = get_content_func()
            self.save_active_file(content, get_content_func=get_content_func)
        return GLib.SOURCE_REMOVE

    def _on_root_monitor_changed(self, monitor, file, other_file, event_type):
        """Root monitor detects changes to notebooks (folders)."""
        path = file.get_path()
        if not path:
            return
        # Skip atomic-save temp files — their DELETED events would otherwise flood
        # GLib.idle_add with 'notebooks-changed' callbacks on every autosave/rclone write.
        if os.path.basename(path).startswith('.tmp_'):
            return

        if event_type in (Gio.FileMonitorEvent.CREATED,
                           Gio.FileMonitorEvent.DELETED,
                           Gio.FileMonitorEvent.MOVED,
                           Gio.FileMonitorEvent.MOVED_IN,
                           Gio.FileMonitorEvent.MOVED_OUT):
            if os.path.isdir(path) or event_type == Gio.FileMonitorEvent.DELETED:
                # Guard: only queue one idle callback at a time.  On FUSE mounts (rclone)
                # DELETED events flood in; without this guard every event queued another
                # idle_add → notebooks-changed → os.listdir() on FUSE → memory explosion.
                if not self._notebooks_changed_pending:
                    self._notebooks_changed_pending = True
                    GLib.idle_add(self._emit_notebooks_changed)

    def _emit_notebooks_changed(self):
        self._notebooks_changed_pending = False
        self.emit('notebooks-changed')
        return GLib.SOURCE_REMOVE

    def _schedule_files_changed(self):
        """Debounced files-changed emitter — coalesces rapid monitor events into one signal."""
        if self._files_changed_debounce_id is not None:
            GLib.source_remove(self._files_changed_debounce_id)
        self._files_changed_debounce_id = GLib.timeout_add(250, self._emit_files_changed_debounced)

    def _emit_files_changed_debounced(self):
        self._files_changed_debounce_id = None
        if not self._suppress_files_changed:
            self.emit('files-changed')
        return GLib.SOURCE_REMOVE

    def _on_active_monitor_changed(self, monitor, file, other_file, event_type):
        """Active monitor detects changes to notes within active notebook."""
        path = file.get_path()
        if not path:
            return

        # Ignore atomic-save temp files — they trigger spurious events on every autosave
        if os.path.basename(path).startswith('.tmp_'):
            return

        # Sync tools replace files by renaming, so any event on the open note counts.
        # Same principle as below: only queue a check if none is already pending.
        if path == self.active_file_path and event_type != Gio.FileMonitorEvent.DELETED:
            self._schedule_external_check()

        if event_type in (Gio.FileMonitorEvent.CREATED,
                           Gio.FileMonitorEvent.DELETED,
                           Gio.FileMonitorEvent.MOVED,
                           Gio.FileMonitorEvent.MOVED_IN,
                           Gio.FileMonitorEvent.MOVED_OUT):
            # Only schedule the debounce timer if one isn't already pending.
            # On FUSE mounts (rclone) events flood in at very high rates. Cancelling
            # and recreating the timer on every event (source_remove + timeout_add)
            # causes thousands of GLib heap allocations per second → GiB RAM growth
            # and sustained high CPU. The first event in any burst arms the timer;
            # subsequent events are a free no-op until the timer fires and resets it.
            if self._files_changed_debounce_id is None:
                self._schedule_files_changed()

    def _schedule_external_check(self):
        if self._ext_change_timer_id is None:
            self._ext_change_timer_id = GLib.timeout_add(100, self._check_external_change_deferred)

    def _check_external_change_deferred(self):
        """Called once per debounce window — reloads the open note if its text changed on disk."""
        if self._save_lock.locked():
            return GLib.SOURCE_CONTINUE  # our own save is in progress; look again shortly
        self._ext_change_timer_id = None
        path = self.active_file_path
        if not path:
            return GLib.SOURCE_REMOVE
        try:
            mtime = os.path.getmtime(path)
            known = self._known_disk.get(path)
            # known is None while the note is still loading
            if known is None or known[0] == mtime:
                return GLib.SOURCE_REMOVE
            with open(path, "r", encoding="utf-8") as f:
                fm, body = self._split_front_matter(f.read())
        except (OSError, UnicodeError):
            return GLib.SOURCE_REMOVE

        changed = self._changed_elsewhere(path, body, mtime)
        if changed and self.dirty:
            self.emit('external-change-detected', True)
            return GLib.SOURCE_REMOVE

        self._cached_front_matter[path] = fm
        self._known_disk[path] = (mtime, body)
        self.active_file_mtime = mtime
        if changed:
            self._content_index[path] = {'mtime': mtime, 'text': body}
            self.emit('file-loaded', path, body)
            self.emit('external-change-detected', False)
        return GLib.SOURCE_REMOVE

    def _ensure_markdown_tips_note(self):
        path = os.path.join(self.notes_dir, "Markdown Tips.md")
        if not os.path.exists(path):
            try:
                tips_content = """---
tags: [markdown, documentation, help]
---
# Markdown Code Tips

Welcome to your Markdown Notes App! Here are some common Markdown syntax tips to help you write notes.

## Text Formatting
- **Bold text**: Wrap text in `**double asterisks**`
- *Italic text*: Wrap text in `*single asterisks*` or `_underscores_`
- ~~Strikethrough~~: Wrap text in `~~double tildes~~`

## Headings
Use `#` symbols at the start of a line:
# Heading 1
## Heading 2
### Heading 3

## Lists
### Unordered List:
- Item A
- Item B
  - Sub-item B1

### Ordered List:
1. First item
2. Second item

## Code Blocks
Inline code is wrapped in backticks like `this`.

For blocks of code, use triple backticks:
```python
def hello_world():
    print("Hello from GTK4 Markdown Notes App!")
```

## Tables
| Feature | Supported | Native |
|---|---|---|
| Auto-save | Yes | Yes |
| Notebooks | Yes | Yes |
| YAML Tags | Yes | Yes |

## Links and Images
- [Google](https://google.com)
- Image: `![Alt Text](URL)`
"""
                with open(path, "w", encoding="utf-8") as f:
                    f.write(tips_content)
            except OSError as e:
                print(f"Error creating Markdown tips: {e}")

    def rename_notebook(self, old_name, new_name):
        """Rename a notebook subdirectory."""
        if not old_name:
            return False
        safe_new_name = "".join([c for c in new_name if c.isalpha() or c.isdigit() or c in ' -_']).strip()
        if not safe_new_name:
            return False
            
        old_path = os.path.join(self.notes_dir, old_name)
        new_path = os.path.join(self.notes_dir, safe_new_name)
        
        if not os.path.exists(old_path) or os.path.exists(new_path):
            return False
            
        try:
            os.rename(old_path, new_path)
            self._remap_paths(old_path, new_path)
            if self.active_notebook == old_name:
                self.active_notebook = safe_new_name
                self._update_active_monitor()
            self.emit('notebooks-changed')
            self.emit('files-changed')
            return True
        except OSError as e:
            print(f"Error renaming notebook: {e}")
            return False

    def move_note(self, path, target_notebook):
        """Move a note file to a different notebook."""
        if not path or not os.path.exists(path):
            return None
            
        filename = os.path.basename(path)
        # target_notebook == "" means root
        if target_notebook:
            target_dir = os.path.join(self.notes_dir, target_notebook)
        else:
            target_dir = self.notes_dir
            
        if not os.path.exists(target_dir):
            return None
            
        new_path = os.path.join(target_dir, filename)
        
        # Avoid collisions
        counter = 1
        base, ext = os.path.splitext(filename)
        while os.path.exists(new_path):
            new_path = os.path.join(target_dir, f"{base}_{counter}{ext}")
            counter += 1
            
        try:
            os.rename(path, new_path)
            self._remap_paths(path, new_path)
            self.emit('files-changed')
            return new_path
        except OSError as e:
            print(f"Error moving note: {e}")
            return None

    def update_tags_for_file(self, file_path, tags):
        """Update YAML front matter tags in the markdown file."""
        if not os.path.exists(file_path):
            return False

        # Sanitise tag values: strip characters that would break inline YAML
        clean_tags = [nf.clean_tag(t) for t in tags]
        clean_tags = [t for t in clean_tags if t]

        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()

            lines = content.splitlines()

            has_front_matter = False
            fm_end_index = -1
            tags_line_index = -1

            if len(lines) > 0 and lines[0].strip() == "---":
                for i in range(1, min(len(lines), 50)):
                    line = lines[i].strip()
                    if line == "---":
                        has_front_matter = True
                        fm_end_index = i
                        break
                    if line.startswith("tags:"):
                        tags_line_index = i

            new_tags_line = nf.format_tags_line(clean_tags)

            self.cancel_autosave_timer()

            if has_front_matter:
                if tags_line_index != -1:
                    lines[tags_line_index] = new_tags_line
                else:
                    lines.insert(fm_end_index, new_tags_line)
            else:
                lines.insert(0, "---")
                lines.insert(1, new_tags_line)
                lines.insert(2, "---")

            new_content = "\n".join(lines) + "\n"

            with open(file_path, "w", encoding="utf-8") as f:
                f.write(new_content)

            new_mtime = os.path.getmtime(file_path)
            if file_path == self.active_file_path:
                self.active_file_mtime = new_mtime

            # Update front matter cache so next body save uses the new tags
            fm, _ = self._split_front_matter(new_content)
            self._cached_front_matter[file_path] = fm

            # Directly update metadata cache instead of invalidating it
            if file_path not in self._metadata_cache:
                self._metadata_cache[file_path] = {'mtime': new_mtime, 'tags': clean_tags, 'title': None, 'pinned': False}
            else:
                self._metadata_cache[file_path].update({'mtime': new_mtime, 'tags': clean_tags})
            
            # Re-generate/update title in cache if not present
            cached_title = self._metadata_cache[file_path].get('title')
            if not cached_title:
                basename = os.path.basename(file_path)
                self._metadata_cache[file_path]['title'] = basename[:-3] if basename.endswith(".md") else basename

            self._save_metadata_cache()

            if not self._suppress_files_changed:
                self.emit('files-changed')
            return True
        except OSError as e:
            print(f"Error updating tags: {e}")
            return False

    def rename_tag_globally(self, old_tag, new_tag):
        """Rename a tag globally across all markdown files in all notebooks."""
        old_tag = old_tag.strip().lower()
        new_tag = new_tag.strip().lower()
        if not old_tag or not new_tag or old_tag == new_tag:
            return False
            
        modified_any = False

        self._suppress_files_changed = True
        try:
            for path, meta in list(self._metadata_cache.items()):
                tags = meta.get('tags', [])
                normalized_tags = [t.lower() for t in tags]
                if old_tag in normalized_tags:
                    updated_tags = []
                    for t in tags:
                        if t.lower() == old_tag:
                            if new_tag not in [ut.lower() for ut in updated_tags]:
                                updated_tags.append(new_tag)
                        else:
                            updated_tags.append(t)
                    self.update_tags_for_file(path, updated_tags)
                    modified_any = True
        finally:
            self._suppress_files_changed = False

        if modified_any:
            self.emit('files-changed')
        return modified_any

    def delete_tag_globally(self, tag_to_delete):
        """Delete a tag globally from all markdown notes in all notebooks."""
        tag_to_delete = tag_to_delete.strip().lower()
        if not tag_to_delete:
            return False
            
        modified_any = False

        self._suppress_files_changed = True
        try:
            for path, meta in list(self._metadata_cache.items()):
                tags = meta.get('tags', [])
                normalized_tags = [t.lower() for t in tags]
                if tag_to_delete in normalized_tags:
                    updated_tags = [t for t in tags if t.lower() != tag_to_delete]
                    self.update_tags_for_file(path, updated_tags)
                    modified_any = True
        finally:
            self._suppress_files_changed = False

        if modified_any:
            self.emit('files-changed')
        return modified_any

    def pin_note(self, file_path, pinned):
        """Set or clear pinned: true in YAML front matter."""
        if not os.path.exists(file_path):
            return False
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()

            lines = content.splitlines()
            has_front_matter = False
            fm_end_index = -1
            pinned_line_index = -1

            if lines and lines[0].strip() == "---":
                for i in range(1, min(len(lines), 50)):
                    line = lines[i].strip()
                    if line == "---":
                        has_front_matter = True
                        fm_end_index = i
                        break
                    if line.startswith("pinned:"):
                        pinned_line_index = i

            if has_front_matter:
                if pinned:
                    if pinned_line_index != -1:
                        lines[pinned_line_index] = "pinned: true"
                    else:
                        lines.insert(fm_end_index, "pinned: true")
                else:
                    if pinned_line_index != -1:
                        del lines[pinned_line_index]
            elif pinned:
                lines.insert(0, "---")
                lines.insert(1, "pinned: true")
                lines.insert(2, "---")

            new_content = "\n".join(lines) + "\n"
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(new_content)

            new_mtime = os.path.getmtime(file_path)
            if file_path == self.active_file_path:
                fm, _ = self._split_front_matter(new_content)
                self._cached_front_matter[file_path] = fm
                self.active_file_mtime = new_mtime
                
            if file_path not in self._metadata_cache:
                self._metadata_cache[file_path] = {'mtime': new_mtime, 'tags': [], 'title': None, 'pinned': pinned}
            else:
                self._metadata_cache[file_path].update({'mtime': new_mtime, 'pinned': pinned})
            
            # Re-generate/update title in cache if not present
            cached_title = self._metadata_cache[file_path].get('title')
            if not cached_title:
                basename = os.path.basename(file_path)
                self._metadata_cache[file_path]['title'] = basename[:-3] if basename.endswith(".md") else basename

            self._save_metadata_cache()

            self.emit('files-changed')
            return True
        except OSError as e:
            print(f"Error pinning note: {e}")
            return False

    def trigger_sync(self):
        """Run a two-way Drive sync in a background thread. Emits sync-status-changed."""
        self.emit('sync-status-changed', 'syncing')

        def run():
            ok, message = drive_sync.run_sync(self.notes_dir, RCLONE_REMOTE, os.path.expanduser(BACKUP_DIR))

            def finish():
                self.last_sync_error = message
                # Even a failed sync may have brought some notes down
                self._schedule_external_check()
                self.build_search_index_async()
                self.emit('notebooks-changed')
                self.emit('files-changed')
                self.emit('sync-status-changed', 'done' if ok else 'error')
                return GLib.SOURCE_REMOVE
            GLib.idle_add(finish)

        threading.Thread(target=run, daemon=True).start()

    # --- Import / Export Core Methods ---
    def get_note_as_dict(self, file_path):
        """Return interchange-format dict: title, content (markdown), tags, pinned, notebook.

        Parses the file directly rather than trusting the metadata cache, which can be
        cold (just imported/synced) or stale (edited since the last index).
        """
        try:
            if not os.path.exists(file_path):
                return None
            with open(file_path, "r", encoding="utf-8") as f:
                raw = f.read()
            basename = os.path.basename(file_path)
            note = nf.parse_note(raw, basename[:-3] if basename.endswith(".md") else basename)
            rel_dir = os.path.dirname(os.path.relpath(file_path, self.notes_dir))
            return {
                "title": note['title'],
                "content": note['content'],
                "tags": note['meta']['tags'],
                "pinned": note['meta']['pinned'],
                "notebook": "" if rel_dir in (".", "") else rel_dir,
            }
        except Exception as e:
            print(f"Error reading note as dict {file_path}: {e}")
            return None


    def export_note_to_pdf(self, note_path, dest_path):
        """Export a note to PDF using Cairo + PangoCairo (no extra dependencies required)."""
        import re
        import cairo
        import gi
        gi.require_version('Pango', '1.0')
        gi.require_version('PangoCairo', '1.0')
        from gi.repository import Pango, PangoCairo

        def md_to_pango(text):
            text = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            text = re.sub(r'\*\*\*(.+?)\*\*\*', r'<b><i>\1</i></b>', text)
            text = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', text)
            text = re.sub(r'__(.+?)__', r'<b>\1</b>', text)
            text = re.sub(r'\*(.+?)\*', r'<i>\1</i>', text)
            text = re.sub(r'_(.+?)_', r'<i>\1</i>', text)
            text = re.sub(r'`(.+?)`', r'<tt>\1</tt>', text)
            text = re.sub(r'~~(.+?)~~', r'\1', text)
            text = re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', text)
            return text

        def parse_blocks(content, note_title):
            blocks = []
            lines = content.splitlines()
            i = 0
            first_h1_skipped = False
            while i < len(lines):
                line = lines[i]
                if line.startswith('```') or line.startswith('~~~'):
                    fence = line[:3]
                    code_lines = []
                    i += 1
                    while i < len(lines) and not lines[i].startswith(fence):
                        code_lines.append(lines[i])
                        i += 1
                    blocks.append(('code', '\n'.join(code_lines)))
                elif line.startswith('### '):
                    blocks.append(('h3', line[4:].strip()))
                elif line.startswith('## '):
                    blocks.append(('h2', line[3:].strip()))
                elif line.startswith('# '):
                    htext = line[2:].strip()
                    if not first_h1_skipped and htext == note_title:
                        first_h1_skipped = True
                    else:
                        blocks.append(('h1', htext))
                elif line.startswith('> '):
                    blocks.append(('blockquote', line[2:].strip()))
                elif re.match(r'^[-*+] ', line):
                    blocks.append(('ul_item', line[2:].strip()))
                elif re.match(r'^\d+[.)]\s', line):
                    blocks.append(('ol_item', re.sub(r'^\d+[.)]\s+', '', line).strip()))
                elif re.match(r'^[-_*]{3,}\s*$', line.strip()):
                    blocks.append(('hr', ''))
                elif line.strip() == '':
                    blocks.append(('blank', ''))
                else:
                    blocks.append(('p', line.strip()))
                i += 1
            return blocks

        try:
            data = self.get_note_as_dict(note_path)
            if not data:
                return False

            note_title = data['title']
            content = data['content']

            PAGE_W, PAGE_H = 595.28, 841.89
            ML, MR, MT, MB = 72.0, 72.0, 72.0, 72.0
            CW = PAGE_W - ML - MR

            surface = cairo.PDFSurface(dest_path, PAGE_W, PAGE_H)
            ctx = cairo.Context(surface)
            y = [MT]

            def new_page():
                ctx.show_page()
                y[0] = MT

            def fit(needed):
                if y[0] + needed > PAGE_H - MB and y[0] > MT + 2:
                    new_page()

            def make_lo(text_or_markup, font_desc, width=None, markup=True):
                lo = PangoCairo.create_layout(ctx)
                lo.set_font_description(Pango.FontDescription(font_desc))
                lo.set_width(int((width or CW) * Pango.SCALE))
                lo.set_wrap(Pango.WrapMode.WORD_CHAR)
                if markup:
                    lo.set_markup(text_or_markup, -1)
                else:
                    lo.set_text(text_or_markup, -1)
                return lo

            def lh(lo):
                _, ext = lo.get_extents()
                return ext.height / Pango.SCALE

            # Document title
            t_lo = make_lo(md_to_pango(note_title), 'Sans Bold 20')
            th = lh(t_lo)
            ctx.set_source_rgb(0.063, 0.086, 0.122)
            ctx.move_to(ML, y[0])
            PangoCairo.show_layout(ctx, t_lo)
            y[0] += th + 6
            ctx.set_source_rgb(0.82, 0.84, 0.87)
            ctx.set_line_width(0.75)
            ctx.move_to(ML, y[0])
            ctx.line_to(PAGE_W - MR, y[0])
            ctx.stroke()
            y[0] += 16

            ol_n = [0]

            for btype, btext in parse_blocks(content, note_title):
                if btype != 'ol_item':
                    ol_n[0] = 0

                if btype == 'blank':
                    y[0] += 5
                elif btype == 'hr':
                    fit(14)
                    ctx.set_source_rgb(0.82, 0.84, 0.87)
                    ctx.set_line_width(0.5)
                    ctx.move_to(ML, y[0] + 5)
                    ctx.line_to(PAGE_W - MR, y[0] + 5)
                    ctx.stroke()
                    y[0] += 14
                elif btype == 'h1':
                    y[0] += 10
                    lo = make_lo(md_to_pango(btext), 'Sans Bold 18')
                    h = lh(lo)
                    fit(h + 18)
                    ctx.set_source_rgb(0.063, 0.086, 0.122)
                    ctx.move_to(ML, y[0])
                    PangoCairo.show_layout(ctx, lo)
                    y[0] += h + 5
                    ctx.set_source_rgb(0.86, 0.88, 0.90)
                    ctx.set_line_width(0.5)
                    ctx.move_to(ML, y[0])
                    ctx.line_to(PAGE_W - MR, y[0])
                    ctx.stroke()
                    y[0] += 8
                elif btype == 'h2':
                    y[0] += 8
                    lo = make_lo(md_to_pango(btext), 'Sans Bold 14')
                    h = lh(lo)
                    fit(h + 14)
                    ctx.set_source_rgb(0.063, 0.086, 0.122)
                    ctx.move_to(ML, y[0])
                    PangoCairo.show_layout(ctx, lo)
                    y[0] += h + 6
                elif btype == 'h3':
                    y[0] += 6
                    lo = make_lo(md_to_pango(btext), 'Sans Bold 12')
                    h = lh(lo)
                    fit(h + 10)
                    ctx.set_source_rgb(0.063, 0.086, 0.122)
                    ctx.move_to(ML, y[0])
                    PangoCairo.show_layout(ctx, lo)
                    y[0] += h + 5
                elif btype == 'p':
                    if not btext.strip():
                        y[0] += 5
                        continue
                    lo = make_lo(md_to_pango(btext), 'Sans 11')
                    h = lh(lo)
                    fit(h + 5)
                    ctx.set_source_rgb(0.122, 0.161, 0.216)
                    ctx.move_to(ML, y[0])
                    PangoCairo.show_layout(ctx, lo)
                    y[0] += h + 5
                elif btype == 'code':
                    lo = make_lo(btext, 'Monospace 9', width=CW - 20, markup=False)
                    h = lh(lo)
                    fit(h + 18)
                    ctx.set_source_rgb(0.961, 0.965, 0.969)
                    ctx.rectangle(ML - 8, y[0] - 4, CW + 16, h + 16)
                    ctx.fill()
                    ctx.set_source_rgb(0.612, 0.647, 0.686)
                    ctx.rectangle(ML - 8, y[0] - 4, 3, h + 16)
                    ctx.fill()
                    ctx.set_source_rgb(0.282, 0.322, 0.376)
                    ctx.move_to(ML + 4, y[0] + 4)
                    PangoCairo.show_layout(ctx, lo)
                    y[0] += h + 18
                elif btype == 'blockquote':
                    lo = make_lo(md_to_pango(btext), 'Sans Italic 11', width=CW - 20)
                    h = lh(lo)
                    fit(h + 8)
                    ctx.set_source_rgb(0.82, 0.84, 0.87)
                    ctx.rectangle(ML, y[0] - 2, 3, h + 4)
                    ctx.fill()
                    ctx.set_source_rgb(0.42, 0.45, 0.50)
                    ctx.move_to(ML + 14, y[0])
                    PangoCairo.show_layout(ctx, lo)
                    y[0] += h + 6
                elif btype == 'ul_item':
                    lo = make_lo(md_to_pango(btext), 'Sans 11', width=CW - 18)
                    h = lh(lo)
                    fit(h + 4)
                    ctx.set_source_rgb(0.42, 0.45, 0.50)
                    ctx.arc(ML + 6, y[0] + 7, 2.5, 0, 6.2832)
                    ctx.fill()
                    ctx.set_source_rgb(0.122, 0.161, 0.216)
                    ctx.move_to(ML + 18, y[0])
                    PangoCairo.show_layout(ctx, lo)
                    y[0] += h + 3
                elif btype == 'ol_item':
                    ol_n[0] += 1
                    lo = make_lo(md_to_pango(btext), 'Sans 11', width=CW - 24)
                    h = lh(lo)
                    fit(h + 4)
                    num_lo = make_lo(f'{ol_n[0]}.', 'Sans 11', width=20)
                    ctx.set_source_rgb(0.122, 0.161, 0.216)
                    ctx.move_to(ML, y[0])
                    PangoCairo.show_layout(ctx, num_lo)
                    ctx.move_to(ML + 24, y[0])
                    PangoCairo.show_layout(ctx, lo)
                    y[0] += h + 3

            surface.finish()
            return True

        except Exception as e:
            print(f'Error exporting note to PDF: {e}')
            return False

    def export_note_to_markdown(self, note_path, dest_path):
        """Copy the raw markdown file to a destination path."""
        try:
            shutil.copy2(note_path, dest_path)
            return True
        except Exception as e:
            print(f"Error exporting note to markdown: {e}")
            return False

    def export_note_to_json(self, note_path, dest_path):
        """Export one note as JSON that both notes-sync and Brief can import."""
        return self.export_to_brief(dest_path, paths=[note_path])

    def import_note_from_markdown(self, src_path, target_notebook=None):
        """Import an external markdown file into the notes directory/notebook."""
        try:
            # Validate notebook name against known notebooks
            if target_notebook and target_notebook not in self.get_notebooks():
                print(f"Refusing import to unknown notebook: {target_notebook}")
                return False

            # Determine filename
            basename = os.path.basename(src_path)
            name, _ = os.path.splitext(basename)

            # Destination path
            target_dir = self.notes_dir if not target_notebook else os.path.join(self.notes_dir, target_notebook)
            os.makedirs(target_dir, exist_ok=True)
            
            dest_path = os.path.join(target_dir, basename)
            # Avoid overwriting; append number if exists
            counter = 1
            while os.path.exists(dest_path):
                dest_path = os.path.join(target_dir, f"{name}_{counter}.md")
                counter += 1
                
            shutil.copy2(src_path, dest_path)
            self.emit('files-changed')
            return True
        except Exception as e:
            print(f"Error importing markdown note: {e}")
            return False

    def _write_imported_note(self, note_data, notebook_name):
        """Write one note dict to disk. notebook_name=None → root; str → that notebook (created if needed)."""
        try:
            title = str(note_data.get("title", "Imported Note"))
            tags = [str(t) for t in note_data.get("tags", []) if isinstance(t, str)]
            content = str(note_data.get("content", ""))
            pinned = bool(note_data.get("pinned", False))

            notebook_name = self._resolve_notebook(notebook_name)
            target_dir = self.notes_dir if not notebook_name else os.path.join(self.notes_dir, notebook_name)
            os.makedirs(target_dir, exist_ok=True)
            dest_path = self._unique_note_path(target_dir, title)

            with open(dest_path, 'w', encoding='utf-8') as f:
                f.write(nf.build_front_matter(tags=tags, pinned=pinned))
                f.write(content)
            return True
        except Exception as e:
            print(f"Error writing imported note: {e}")
            return False

    def _resolve_notebook(self, name):
        """Existing notebook names pass through; anything else is reduced to a safe folder name."""
        if not name:
            return None
        if name in self.get_notebooks():
            return name
        return nf.safe_notebook_name(name)

    def _unique_note_path(self, target_dir, title):
        safe_title = "".join(c for c in title if c.isalnum() or c in (' ', '_', '-')).strip() or "Imported Note"
        dest_path = os.path.join(target_dir, f"{safe_title}.md")
        counter = 1
        while os.path.exists(dest_path):
            dest_path = os.path.join(target_dir, f"{safe_title}_{counter}.md")
            counter += 1
        return dest_path

    def import_note_from_json(self, src_path, target_notebook=None):
        """Import notes from a JSON file.

        Handles four formats:
        - Brief export:           {"app": "brief", "schemaVersion": 1, "notes": [...]}
        - Versioned interchange:  {"version": 1, "notes": [...]}  — each note's "notebook" field
          is used to place it unless the user explicitly chose a notebook (target_notebook != None).
        - Array:                  [{title, content, tags, ...}, ...]
        - Single-note dict:       {title, content, tags, ...}
        """
        self.last_import_summary = ""
        try:
            if os.path.getsize(src_path) > 10 * 1024 * 1024:
                print(f"Refusing oversized JSON import: {src_path}")
                return False

            with open(src_path, 'r', encoding='utf-8') as f:
                data = json.load(f)

            if nf.is_brief_payload(data):
                return self.import_brief_payload(data, target_notebook) > 0

            is_interchange = isinstance(data, dict) and isinstance(data.get('notes'), list) and 'version' in data

            if is_interchange:
                notes_list = data['notes']
            elif isinstance(data, dict):
                notes_list = [data]
            elif isinstance(data, list):
                notes_list = data
            else:
                return False

            imported_any = False
            for note_data in notes_list:
                if not isinstance(note_data, dict):
                    continue
                # Interchange format auto-routes by notebook; explicit target_notebook overrides.
                if target_notebook is not None or not is_interchange:
                    nb = target_notebook
                else:
                    nb = nf.safe_notebook_name(note_data.get("notebook", ""))
                if self._write_imported_note(note_data, nb):
                    imported_any = True

            if imported_any:
                self.emit('notebooks-changed')
                self.emit('files-changed')
            return imported_any
        except Exception as e:
            print(f"Error importing json note: {e}")
            return False

    def export_notebook_to_zip(self, notebook_name, dest_path):
        """Export a single notebook directory as a ZIP archive of markdown files."""
        try:
            notebook_dir = self.notes_dir if not notebook_name else os.path.join(self.notes_dir, notebook_name)
            if not os.path.exists(notebook_dir):
                return False
                
            with zipfile.ZipFile(dest_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                for file in os.listdir(notebook_dir):
                    if file.endswith('.md'):
                        full_path = os.path.join(notebook_dir, file)
                        zipf.write(full_path, file)
            return True
        except Exception as e:
            print(f"Error exporting notebook to zip: {e}")
            return False

    def export_notebook_to_json(self, notebook_name, dest_path):
        """Export a notebook as JSON that both notes-sync and Brief can import."""
        return self.export_to_brief(dest_path, notebook=notebook_name)

    def export_project_to_zip(self, dest_path):
        """Export all notebooks and root notes as a nested ZIP of markdown files."""
        try:
            with zipfile.ZipFile(dest_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                for root, dirs, files in os.walk(self.notes_dir):
                    # Skip hidden directories like .git
                    dirs[:] = [d for d in dirs if not d.startswith('.')]
                    for file in files:
                        if file.endswith('.md'):
                            full_path = os.path.join(root, file)
                            rel_path = os.path.relpath(full_path, self.notes_dir)
                            zipf.write(full_path, rel_path)
            return True
        except Exception as e:
            print(f"Error exporting project to zip: {e}")
            return False

    def export_project_to_json(self, dest_path):
        """Export every note as JSON that both notes-sync and Brief can import."""
        return self.export_to_brief(dest_path)

    def _all_note_paths(self, notebook=False):
        """Paths of notes in the root and every notebook (or one notebook if given)."""
        if notebook is not False:
            folders = [notebook]
        else:
            folders = [None] + self.get_notebooks()
        paths = []
        for nb in folders:
            d = self.notes_dir if not nb else os.path.join(self.notes_dir, nb)
            if not os.path.isdir(d):
                continue
            for file in sorted(os.listdir(d)):
                full = os.path.join(d, file)
                if file.endswith('.md') and os.path.isfile(full):
                    paths.append(full)
        return paths

    # ------------------------------------------------------------------
    # Brief (github.com/firehorse67/brief) interchange
    # ------------------------------------------------------------------

    def export_to_brief(self, dest_path, notebook=False, paths=None):
        """Write the shared JSON export (Brief + notes-sync) of everything, one notebook, or given notes.

        notebook=False → everything; None → root notes only; str → that notebook.
        paths, if given, overrides notebook and exports exactly those note files.
        Notebooks are carried as "notebook:<name>" labels so they survive a round trip.
        """
        try:
            notes = []
            for path in (paths if paths is not None else self._all_note_paths(notebook)):
                with open(path, 'r', encoding='utf-8') as f:
                    raw = f.read()
                rel = os.path.relpath(path, self.notes_dir).replace(os.sep, '/')
                notes.append(nf.note_to_export(raw, rel, os.path.getmtime(path)))
            import time
            with open(dest_path, 'w', encoding='utf-8') as f:
                json.dump(nf.make_brief_payload(notes, time.time()), f, indent=2, ensure_ascii=False)
            return True
        except Exception as e:
            print(f"Error exporting to Brief: {e}")
            return False

    def _brief_id_index(self):
        """Map Brief ids to note files.

        A brief_id in the front matter wins. Notes without one are matched by the id that
        export derives from their path, so importing an export finds the original note.
        """
        by_id, by_path = {}, {}
        for path in self._all_note_paths():
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    fm, _ = nf.split_front_matter(f.read())
            except (OSError, UnicodeError):
                continue
            brief_id = nf.parse_front_matter(fm).get('brief_id')
            if brief_id:
                by_id.setdefault(brief_id, path)
            else:
                rel = os.path.relpath(path, self.notes_dir).replace(os.sep, '/')
                by_path[nf.stable_brief_id(rel)] = path
        return {**by_path, **by_id}

    def import_brief_payload(self, data, target_notebook=None):
        """Import a parsed Brief export. Returns the number of notes handled.

        A note that already exists here is replaced only if the imported copy is newer, and
        the version it replaces is backed up. last_import_summary describes the result.
        """
        self.last_import_summary = ""
        try:
            notes = nf.validate_brief_payload(data)
        except ValueError as e:
            print(f"Rejected Brief import: {e}")
            return 0

        added = updated = unchanged = kept = 0
        existing = self._brief_id_index()
        for n in notes:
            try:
                label_nb, title, text, updated_ts = nf.brief_to_note(n)
                dest = existing.get(n['id'])
                if dest is not None:
                    age = (updated_ts or 0) - os.path.getmtime(dest)
                    if abs(age) <= 1:
                        unchanged += 1
                        continue
                    if age < 0:
                        kept += 1
                        continue
                    self._backup_file(dest)
                    updated += 1
                else:
                    nb = self._resolve_notebook(target_notebook) if target_notebook else label_nb
                    target_dir = self.notes_dir if not nb else os.path.join(self.notes_dir, nb)
                    os.makedirs(target_dir, exist_ok=True)
                    dest = self._unique_note_path(target_dir, title)
                    existing[n['id']] = dest
                    added += 1
                with open(dest, 'w', encoding='utf-8') as f:
                    f.write(text)
                if updated_ts:
                    os.utime(dest, (updated_ts, updated_ts))
            except Exception as e:
                print(f"Error importing Brief note {n.get('id')}: {e}")

        parts = [f"{count} {label}" for count, label in (
            (added, "added"), (updated, "updated"), (unchanged, "unchanged"),
            (kept, "skipped (newer here)")) if count]
        self.last_import_summary = "Import: " + ", ".join(parts) if parts else ""

        if added or updated:
            self._schedule_external_check()
            self.build_search_index_async()
            self.emit('notebooks-changed')
            self.emit('files-changed')
        return added + updated + unchanged + kept

    def import_notebook_from_zip(self, src_path):
        """Extract a ZIP archive of markdown files and merge into active notebook or workspace."""
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                with zipfile.ZipFile(src_path, 'r') as zipf:
                    safe_root = os.path.realpath(tmpdir)
                    for member in zipf.infolist():
                        dest = os.path.realpath(os.path.join(safe_root, member.filename))
                        if not dest.startswith(safe_root + os.sep):
                            print(f"Skipping unsafe zip entry: {member.filename}")
                            continue
                        zipf.extract(member, tmpdir)
                
                # Walk extracted files and import them
                imported_any = False
                for root, dirs, files in os.walk(tmpdir):
                    # Copy attachment subdirectories
                    if os.path.basename(root) == ".attachments":
                        rel_dir = os.path.relpath(os.path.dirname(root), tmpdir)
                        notebook_target = None if rel_dir == '.' else rel_dir
                        dest_dir = self.notes_dir if not notebook_target else os.path.join(self.notes_dir, notebook_target)
                        dest_attachments = os.path.join(dest_dir, ".attachments")
                        os.makedirs(dest_attachments, exist_ok=True)
                        for file in files:
                            shutil.copy2(os.path.join(root, file), os.path.join(dest_attachments, file))
                        continue

                    for file in files:
                        if file.endswith('.md'):
                            # Figure out relative notebook path
                            rel_dir = os.path.relpath(root, tmpdir)
                            notebook_target = None if rel_dir == '.' else rel_dir
                            
                            src_file = os.path.join(root, file)
                            if self.import_note_from_markdown(src_file, notebook_target):
                                imported_any = True
                
                if imported_any:
                    self.emit('notebooks-changed')
                    self.emit('files-changed')
                return imported_any
        except Exception as e:
            print(f"Error importing from zip: {e}")
            return False

    def import_project_from_json(self, src_path):
        """Restore notebooks and notes from a JSON project backup, interchange or Brief file."""
        self.last_import_summary = ""
        try:
            if os.path.getsize(src_path) > 50 * 1024 * 1024:
                print(f"Refusing oversized project JSON import: {src_path}")
                return False

            with open(src_path, 'r', encoding='utf-8') as f:
                data = json.load(f)

            if nf.is_brief_payload(data):
                return self.import_brief_payload(data) > 0

            imported_any = False

            # Versioned interchange format: {"version": 1, "notes": [...]}
            if isinstance(data, dict) and isinstance(data.get('notes'), list):
                for note_data in data['notes']:
                    if not isinstance(note_data, dict):
                        continue
                    nb = nf.safe_notebook_name(note_data.get("notebook", ""))
                    if self._write_imported_note(note_data, nb):
                        imported_any = True

            # Legacy project backup: {"root_notes": [...], "notebooks": [...]}
            elif isinstance(data, dict):
                for note_data in data.get("root_notes", []):
                    if isinstance(note_data, dict) and self._write_imported_note(note_data, None):
                        imported_any = True
                for notebook_data in data.get("notebooks", []):
                    if not isinstance(notebook_data, dict):
                        continue
                    raw_nb = notebook_data.get("notebook")
                    nb_name = None if raw_nb == "Root" else nf.safe_notebook_name(raw_nb)
                    for note_data in notebook_data.get("notes", []):
                        if isinstance(note_data, dict) and self._write_imported_note(note_data, nb_name):
                            imported_any = True

            if imported_any:
                self.emit('notebooks-changed')
                self.emit('files-changed')
            return imported_any
        except Exception as e:
            print(f"Error importing project from json: {e}")
            return False
