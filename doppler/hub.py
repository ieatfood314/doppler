"""The hub: one small server that knows the library and where every playlist is up to.
Devices tell it what they are playing and ask it where to pick up. It also serves the music
itself, for a device that doesn't hold a copy. No login: keep it on a private network."""

from __future__ import annotations

import errno
import gzip
import json
import mimetypes
import os
import secrets
import shutil
import signal
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__, core
from .library import Library

MIME = {
    "flac": "audio/flac", "mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac", "ogg": "audio/ogg",
    "oga": "audio/ogg", "opus": "audio/ogg", "wav": "audio/wav", "wma": "audio/x-ms-wma", "aiff": "audio/aiff",
    "aif": "audio/aiff", "wv": "audio/x-wavpack", "ape": "audio/x-ape", "mka": "audio/x-matroska",
}


# Players report at least this often while playing (the phone every two minutes on mobile data).
QUIET = 180.0


class Hub:
    """Everything the hub knows, behind one lock. The HTTP layer below only translates."""

    def __init__(self, data_dir: str, library: Library | None = None, clock=time.time):
        self.clock = clock
        self.library = library
        self.path = os.path.join(data_dir, "hub.json")
        os.makedirs(data_dir, exist_ok=True)
        self.changed = threading.Condition()
        self.state = {"rev": 1, "active": None, "sessions": {}, "slots": {}, "playlists": {}, "modes": {}, "devices": {},
                      "plays": {}, "playsRev": 0, "renamed": {}}
        try:
            with open(self.path) as handle:
                self.state.update(json.load(handle))
        except (OSError, ValueError):
            pass
        self.state.setdefault("renamed", {})
        self._saved_at = 0.0
        self._dirty = False
        # Listening time per device and month, {source: {month: {track: [seconds, plays]}}}. It grows by
        # the month, so it has its own file instead of riding along with every position report.
        self.listening_path = os.path.join(data_dir, "listening.json")
        self.listening: dict = {}
        try:
            with open(self.listening_path) as handle:
                self.listening = json.load(handle)
        except (OSError, ValueError):
            pass
        self._listening_saved_at = 0.0
        self._listening_dirty = False
        self.trash_dir = os.path.join(data_dir, "trash")
        self.use_gio = True

    # --- persistence

    def _save(self, now: bool = True):
        """Structural changes are written at once; position reports at most every few seconds."""
        self._dirty = True
        if not now and self.clock() - self._saved_at < 5:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w") as handle:
            json.dump(self.state, handle)
        os.replace(tmp, self.path)
        self._saved_at = self.clock()
        self._dirty = False

    def _save_listening(self, now: bool = False):
        """Written at most once a minute: every playing device adds to it every few minutes."""
        self._listening_dirty = True
        if not now and self.clock() - self._listening_saved_at < 60:
            return
        tmp = self.listening_path + ".tmp"
        with open(tmp, "w") as handle:
            json.dump(self.listening, handle, separators=(",", ":"))
        os.replace(tmp, self.listening_path)
        self._listening_saved_at = self.clock()
        self._listening_dirty = False

    def flush(self):
        with self.changed:
            if self._dirty:
                self._save()
            if self._listening_dirty:
                self._save_listening(now=True)

    def _bump(self):
        self.state["rev"] += 1
        self.changed.notify_all()

    # --- reading

    def _track_ids(self):
        return self.library.ids() if self.library else []

    def slots(self) -> dict:
        slots = dict(core.default_slots(set(core.folders(self._track_ids()))))
        slots.update({k: v for k, v in self.state["slots"].items() if v})
        return slots

    def public(self) -> dict:
        with self.changed:
            sessions = {}
            now = self.clock()
            for playlist, s in self.state["sessions"].items():
                order = s["order"]
                # A device that went quiet mid-song (killed, out of battery, out of range) isn't playing any more.
                playing = s["playing"] and now - s["updated"] < QUIET
                sessions[playlist] = {
                    "playlist": playlist, "index": s["index"], "position": s["position"], "playing": playing,
                    "device": s["device"], "updated": s["updated"], "orderHash": s["orderHash"],
                    "count": len(order), "track": order[s["index"]] if 0 <= s["index"] < len(order) else None,
                }
            return {
                "rev": self.state["rev"], "now": self.clock(), "version": __version__,
                "active": self.state["active"], "sessions": sessions, "slots": self.slots(),
                "playlists": sorted(self.state["playlists"].values(), key=lambda p: core.natural_key(p["name"])),
                "modes": self.state["modes"], "devices": self.state["devices"], "playsRev": self.state["playsRev"],
                "renamed": dict(self.state["renamed"]),
                "library": {"rev": self.library.rev if self.library else "", "count": len(self._track_ids())},
            }

    def wait(self, rev: int, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        with self.changed:
            while self.state["rev"] <= rev:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.changed.wait(left)
        return self.public()

    def session(self, playlist: str, have: str | None = None) -> dict:
        with self.changed:
            s = self.state["sessions"].get(playlist)
            out = {"now": self.clock(), "session": None, "mode": self.state["modes"].get(playlist, "shuffle")}
            if s:
                out["session"] = dict(s)
                if have and have == s["orderHash"]:
                    del out["session"]["order"]
            return out

    def plays(self, tracks=None) -> dict:
        """How often each track has been played, on every device together: {track: [count, last]}."""
        with self.changed:
            totals = core.total_plays(self.state["plays"])
        if tracks is not None:
            totals = {t: totals[t] for t in tracks if t in totals}
        return totals

    def listening_months(self) -> list:
        """How much was heard each month, on every device together, newest first."""
        with self.changed:
            sources = json.loads(json.dumps(self.listening))
        tags = self.library.tracks if self.library else {}
        return core.listening_months(sources, tags)

    def year_in_music(self, year: int) -> dict:
        """The year's listening on every device together, for its story."""
        with self.changed:
            sources = json.loads(json.dumps(self.listening))
        tags = self.library.tracks if self.library else {}
        return core.year_in_music(sources, tags, year)

    # --- writing

    def _rename(self, track: str) -> str:
        return self.state["renamed"].get(track, track)

    def _rename_plays(self, plays: dict) -> dict:
        out = {}
        for track, value in plays.items():
            core.merge_plays(out, {self._rename(str(track)): value})
        return out

    def _rename_listening(self, listened: dict) -> dict:
        out = {}
        for month, tracks in listened.items():
            if not isinstance(tracks, dict):
                continue
            for track, value in tracks.items():
                # Absolute per-install totals keep the larger when two aliases land together; never add them.
                core.merge_listening(out, {month: {self._rename(str(track)): value}})
        return out

    def add_plays(self, body: dict) -> dict:
        """A device's running play counts, and its listening time month by month (`listened`).
        `source` is that install's own id (not its name, so a reinstall starts a fresh tally instead
        of being ignored until it catches up)."""
        source = str(body.get("source") or "").strip()
        plays = body.get("plays") or {}
        listened = body.get("listened")
        if not source or not isinstance(plays, dict) or not (plays or isinstance(listened, dict)):
            return {"ok": False, "error": "source and plays are required"}
        with self.changed:
            plays = self._rename_plays(plays)
            if isinstance(listened, dict):
                listened = self._rename_listening(listened)
            if core.merge_plays(self.state["plays"].setdefault(source, {}), plays):
                self.state["playsRev"] += 1
                self._save()
            if isinstance(listened, dict) and core.merge_listening(self.listening.setdefault(source, {}), listened):
                self._save_listening()
        return {"ok": True, "playsRev": self.state["playsRev"], "plays": self.plays(plays.keys())}

    def report(self, body: dict) -> dict:
        """A device saying where it is. `claim` means someone just pressed play there, which makes
        it the one device that is playing; everything else is a device keeping its own session
        current, and is turned away once another device has taken over."""
        device = str(body.get("device") or "").strip()
        playlist = str(body.get("playlist") or "")
        if not device or not playlist:
            return {"ok": False, "error": "device and playlist are required"}
        now = self.clock()
        at = now - max(0.0, float(body.get("age") or 0))
        claim = bool(body.get("claim"))
        playing = bool(body.get("playing"))
        with self.changed:
            self.state["devices"][device] = {"seen": now}
            s = self.state["sessions"].get(playlist)
            active = self.state["active"]
            other_active = bool(active and active["device"] != device)
            # Reports can be retried or arrive out of order. A replay at the same instant is idempotent;
            # an older one from this device must not undo a newer pause, position, or press of play.
            if s and s["device"] == device and at < s["updated"]:
                return {"ok": False, "stale": True, "superseded": playing and other_active, "active": active}
            if (active and active["device"] == device and active["playlist"] != playlist
                    and (claim or playing) and at < active["since"]):
                return {"ok": False, "stale": True, "superseded": False, "active": active}
            if claim:
                if s and s["device"] != device:
                    # Someone has moved this playlist on since the claim was made. A device that is still
                    # playing it only sends heartbeats, which move nothing; what counts is when it started.
                    moved = s["updated"]
                    if s["playing"] and active and active["device"] == s["device"] and active["playlist"] == playlist:
                        moved = active["since"]
                    if at < moved - 1:
                        return {"ok": False, "stale": True, "superseded": playing and other_active, "active": active}
                if playing and other_active and at < active["since"]:
                    return {"ok": False, "superseded": True, "active": active}
            else:
                if (s and s["device"] != device) or (playing and other_active):
                    return {"ok": False, "superseded": True, "active": active}
            order = body.get("order")
            if order is None:
                if not s or s["orderHash"] != body.get("orderHash"):
                    return {"ok": False, "needOrder": True}
                order = s["order"]
            else:
                order = [str(t) for t in order]
            # A player that was off (or playing) during a move can still send its old queue.
            order = [self._rename(t) for t in order]
            index = core.clamp_index(body.get("index"), len(order))
            new = {
                "playlist": playlist, "order": order, "orderHash": core.order_hash(order), "index": index,
                "position": max(0.0, float(body.get("position") or 0)), "playing": playing,
                "device": device, "updated": at,
            }
            visible = (not s or claim or s["index"] != index or s["playing"] != playing
                       or s["orderHash"] != new["orderHash"] or s["device"] != device)
            self.state["sessions"][playlist] = new
            if (claim or playing) and (not active or at >= active["since"] or active["device"] == device):
                if not active or active["device"] != device or active["playlist"] != playlist:
                    self.state["active"] = {"device": device, "playlist": playlist, "since": at}
                    visible = True
                elif claim and at > active["since"]:
                    # Pressed play again where it already was: a claim queued elsewhere before this press loses.
                    active["since"] = at
                if playing:
                    # One device plays one playlist, so nothing else is playing any more. Without this a
                    # device that moved to another playlist, or was taken over, stays "playing" there.
                    for other, session in self.state["sessions"].items():
                        if other != playlist and session["playing"]:
                            session["playing"] = False
                            visible = True
            if visible:
                self._bump()
            self._save(now=visible)
            return {"ok": True, "rev": self.state["rev"], "now": now}

    def put_playlist(self, playlist: str | None, body: dict) -> dict:
        with self.changed:
            if not playlist:
                playlist = "c:" + secrets.token_hex(4)
            elif not playlist.startswith("c:"):
                return {"ok": False, "error": "only hand-made playlists can be edited; folders are their files"}
            entry = self.state["playlists"].get(playlist, {"id": playlist, "name": "Untitled", "tracks": []})
            entry["tracks"] = list(dict.fromkeys(self._rename(t) for t in entry["tracks"]))
            if "name" in body:
                entry["name"] = str(body["name"]).strip()[:120] or "Untitled"
            if "tracks" in body:
                seen, tracks = set(), []
                for track in body["tracks"]:
                    track = self._rename(str(track))
                    if track not in seen:
                        seen.add(track)
                        tracks.append(track)
                entry["tracks"] = tracks
            for track in body.get("add", []):
                track = self._rename(str(track))
                if track not in entry["tracks"]:
                    entry["tracks"].append(track)
            if body.get("remove"):
                gone = {self._rename(str(t)) for t in body["remove"]}
                entry["tracks"] = [t for t in entry["tracks"] if t not in gone]
            entry["updated"] = self.clock()
            self.state["playlists"][playlist] = entry
            self._bump()
            self._save()
            return {"ok": True, "playlist": entry}

    def delete_playlist(self, playlist: str) -> dict:
        with self.changed:
            if self.state["playlists"].pop(playlist, None) is None:
                return {"ok": False, "error": "no such playlist"}
            self.state["sessions"].pop(playlist, None)
            self.state["modes"].pop(playlist, None)
            for slot, held in list(self.state["slots"].items()):
                if held == playlist:
                    del self.state["slots"][slot]
            self._bump()
            self._save()
            return {"ok": True}

    def set_slots(self, body: dict) -> dict:
        with self.changed:
            for slot in ("1", "2"):
                if slot in body:
                    if body[slot]:
                        self.state["slots"][slot] = str(body[slot])
                    else:
                        self.state["slots"].pop(slot, None)
            self._bump()
            self._save()
        return {"ok": True, "slots": self.slots()}

    def set_mode(self, body: dict) -> dict:
        playlist, mode = str(body.get("playlist") or ""), body.get("mode")
        if not playlist or mode not in ("shuffle", "order"):
            return {"ok": False, "error": "playlist and mode (shuffle or order) are required"}
        with self.changed:
            if mode == "shuffle":
                self.state["modes"].pop(playlist, None)
            else:
                self.state["modes"][playlist] = mode
            self._bump()
            self._save()
        return {"ok": True}

    @staticmethod
    def _move_file(source: str, dest: str):
        """Move one file without ever replacing the destination, including across filesystems."""
        try:
            os.link(source, dest)   # atomic no-replace on the usual, same-filesystem path
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            created = False
            try:
                with open(source, "rb") as src, open(dest, "xb") as dst:
                    created = True
                    shutil.copyfileobj(src, dst)
                shutil.copystat(source, dest)
            except OSError:
                if created:
                    os.unlink(dest)
                raise
        try:
            os.unlink(source)
        except OSError:
            os.unlink(dest)
            raise

    def move_tracks(self, body: dict) -> dict:
        """Adds songs to a folder-backed playlist by moving their files there. Their ids are their paths,
        so every stored reference and their listening history follow them to the new path."""
        tracks = body.get("tracks")
        folder = str(body.get("folder") or "").strip()
        if not isinstance(tracks, list) or not tracks or not self.library:
            return {"ok": False, "error": "tracks are required"}
        if not folder or core.folder_id(folder) not in core.folders(self.library.ids()):
            return {"ok": False, "error": "no such folder"}
        # No scan can publish a partial move. The forced scan below reenters this lock, and aliases
        # are updated before releasing it so a scan's library_changed() always sees consistent state.
        with self.library.scan_lock:
            moved, failed = {}, 0
            known = set(self.library.ids())
            self.library.invalidate_scan()
            for old in dict.fromkeys(str(t) for t in tracks):
                source = self.library.path(old) if old in known else None
                new = folder + "/" + os.path.basename(old)
                dest = os.path.realpath(os.path.join(self.library.root, new))
                if not source or not dest.startswith(os.path.realpath(self.library.root) + os.sep):
                    failed += 1
                    continue
                if old == new:
                    continue
                try:
                    self._move_file(source, dest)
                    moved[old] = new
                except OSError:
                    failed += 1
            if moved:
                self.library.invalidate_scan()
                self.library.scan(force=True)
                with self.changed:
                    renamed = self.state["renamed"]
                    for old, new in moved.items():
                        for earlier, current in list(renamed.items()):
                            if current == old:
                                renamed[earlier] = new
                        renamed[old] = new
                    for earlier, current in list(renamed.items()):
                        if earlier == current:
                            del renamed[earlier]
                    known = set(self._track_ids())
                    if all(new in known for new in moved.values()):
                        # The post-move scan can reveal a new song reusing an alias's old path.
                        for old in list(renamed):
                            if old in known:
                                del renamed[old]
                    for entry in self.state["playlists"].values():
                        entry["tracks"] = list(dict.fromkeys(moved.get(t, t) for t in entry["tracks"]))
                    for session in self.state["sessions"].values():
                        session["order"] = [moved.get(t, t) for t in session["order"]]
                        session["orderHash"] = core.order_hash(session["order"])
                    plays_changed = False
                    for plays in self.state["plays"].values():
                        for old, new in moved.items():
                            value = plays.pop(old, None)
                            if value is not None:
                                core.merge_plays(plays, {new: value})
                                plays_changed = True
                    if plays_changed:
                        self.state["playsRev"] += 1
                    listening_changed = False
                    for listened in self.listening.values():
                        for old, new in moved.items():
                            for month, heard in listened.items():
                                value = heard.pop(old, None)
                                if value is not None:
                                    core.merge_listening(listened, {month: {new: value}})
                                    listening_changed = True
                    self._bump()
                    self._save()
                    if listening_changed:
                        self._save_listening(now=True)
            out = {"ok": not failed, "moved": moved}
            if failed:
                out["error"] = f"couldn't move {failed} of them; a file with the same name may already be there"
            return out

    def delete_tracks(self, body: dict) -> dict:
        """Takes songs out of the library for good: the files go to the hub's trash (so a slip can be
        undone there), and out of every hand-made playlist. Syncthing, if it shares the folder,
        then removes the copies on the other devices."""
        tracks = body.get("tracks")
        if not isinstance(tracks, list) or not tracks or not self.library:
            return {"ok": False, "error": "tracks are required"}
        asked = list(dict.fromkeys(str(t) for t in tracks))
        known = set(self.library.ids())
        wanted = [t for t in asked if t in known and self.library.path(t)]
        gone = self.trash(wanted) if wanted else []
        failed = len(asked) - len(gone)
        if gone:
            self.library.forget(gone)
            dropped = set(gone)
            with self.changed:
                for entry in self.state["playlists"].values():
                    entry["tracks"] = [t for t in entry["tracks"] if t not in dropped]
                self._bump()
                self._save()
        out = {"ok": not failed, "deleted": gone}
        if failed:
            out["error"] = f"couldn't delete {failed} of them"
        return out

    def trash(self, tracks: list) -> list:
        """Moves the tracks' files to the desktop's trash (`gio trash` uses the drive's own, so it's a
        rename however big the files), or else to a folder of ours. Returns the ones that went."""
        root = self.library.root
        if self.use_gio and shutil.which("gio"):
            try:
                subprocess.run(["gio", "trash", "--", *(os.path.join(root, t) for t in tracks)], capture_output=True, timeout=60)
            except (OSError, subprocess.SubprocessError):
                pass
        gone = []
        stamp = os.path.join(self.trash_dir, time.strftime("%Y-%m-%d %H%M%S"))
        for track in tracks:
            path = os.path.join(root, track)
            if os.path.lexists(path):
                # Kept under its own path, so two songs with the same file name don't overwrite each other.
                dest = os.path.join(stamp, track)
                try:
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    if os.path.lexists(dest):
                        continue
                    shutil.move(path, dest)
                except OSError:
                    continue
            gone.append(track)
        return gone

    def library_changed(self):
        with self.changed:
            # A new file at an alias's old path is a new song, not the one that used to be there.
            known = set(self._track_ids())
            stale = [old for old in self.state["renamed"] if old in known]
            for old in stale:
                del self.state["renamed"][old]
            self._bump()
            if stale:
                self._save()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "doppler/" + __version__
    hub: Hub = None  # set by serve()
    web: str = ""

    def log_message(self, *args):
        pass

    # --- plumbing

    def _send(self, status: int, body: bytes, kind: str, extra: dict | None = None):
        if len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", "") and kind.startswith(("application/json", "text/")):
            body = gzip.compress(body, 5)
            extra = dict(extra or {}, **{"Content-Encoding": "gzip"})
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass   # the device hung up first (a long poll it gave up on)

    def _json(self, data, status: int | None = None, extra: dict | None = None):
        if status is None:
            status = 400 if isinstance(data, dict) and data.get("error") else 200
        self._send(status, json.dumps(data, separators=(",", ":")).encode(), "application/json", extra)

    def _allow_write(self) -> bool:
        """Native clients send no Origin. A browser may write only to the origin it came from."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            source = urlparse(origin)
            destination = urlparse("//" + self.headers.get("Host", ""))
            default_port = 443 if source.scheme == "https" else 80
            source_port = source.port or default_port
            # A TLS proxy can preserve a portless Host; its default must follow the browser's scheme.
            destination_port = destination.port or default_port
            same = (source.scheme in ("http", "https") and source.hostname and destination.hostname
                    and source.hostname.casefold() == destination.hostname.casefold()
                    and source_port == destination_port
                    and source.path in ("", "/") and not source.query and not source.fragment)
        except ValueError:
            same = False
        if same:
            return True
        # The unread request body must not be mistaken for another request on this connection.
        self.close_connection = True
        self._json({"error": "cross-origin writes are not allowed"}, 403, {"Connection": "close"})
        return False

    def _body(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        if self.headers.get_content_type() != "application/json":
            self.rfile.read(length)
            self._json({"error": "a JSON body is required"}, 415)
            return None
        try:
            data = json.loads(self.rfile.read(length))
        except ValueError:
            self._json({"error": "invalid JSON body"}, 400)
            return None
        if not isinstance(data, dict):
            self._json({"error": "a JSON object is required"}, 400)
            return None
        return data

    def _file(self, path: str, kind: str):
        size = os.path.getsize(path)
        start, end, status = 0, size - 1, 200
        spec = self.headers.get("Range", "")
        if spec.startswith("bytes="):
            first, _, last = spec[6:].split(",")[0].partition("-")
            try:
                if first:
                    start = int(first)
                    end = min(int(last), size - 1) if last else size - 1
                else:
                    start = max(0, size - int(last))
                status = 206
            except ValueError:
                status = 200
            if status == 206 and (start > end or start >= size):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as handle:
            handle.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = handle.read(min(256 * 1024, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    # --- routes

    def do_OPTIONS(self):
        # No CORS permission: in particular, a browser cannot preflight a destructive API call.
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = unquote(url.path)
        hub, library = self.hub, self.hub.library
        if path in ("/api/state", "/api/wait", "/api/library") and library and library.scan():
            hub.library_changed()
        if path == "/api/state":
            return self._json(hub.public())
        if path == "/api/wait":
            timeout = min(max(float(query.get("timeout", 50)), 0), 55)
            return self._json(hub.wait(int(query.get("rev", 0)), timeout))
        if path == "/api/plays":
            return self._json({"playsRev": hub.state["playsRev"], "plays": hub.plays()})
        if path == "/api/listening":
            return self._json({"months": hub.listening_months()})
        if path == "/api/wrapped":
            try:
                year = int(query.get("year", ""))
            except ValueError:
                return self._json({"error": "year is required"}, 400)
            return self._json(hub.year_in_music(year))
        if path == "/api/session":
            return self._json(hub.session(query.get("playlist", ""), query.get("have")))
        if path == "/api/library":
            tag = f'"{library.rev}"'
            if self.headers.get("If-None-Match") == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self._json(library.public(), extra={"ETag": tag})
        if path.startswith("/file/"):
            track = path[6:]
            full = library.path(track)
            if not full or not core.is_audio(full):
                return self._json({"error": "no such track"}, 404)
            return self._file(full, MIME.get(full.rsplit(".", 1)[-1].lower(), "application/octet-stream"))
        if path.startswith("/art/"):
            try:
                size = int(query.get("s", 640))
            except ValueError:
                size = 640
            data = library.art(path[5:], size)
            if data is None:
                return self._json({"error": "no art"}, 404)
            kind = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
            return self._send(200, data, kind, {"Cache-Control": "max-age=86400"})
        if self.web:
            name = "index.html" if path == "/" else path.lstrip("/")
            full = os.path.realpath(os.path.join(self.web, name))
            if full.startswith(os.path.realpath(self.web) + os.sep) and os.path.isfile(full):
                kind = mimetypes.guess_type(full)[0] or "application/octet-stream"
                with open(full, "rb") as handle:
                    return self._send(200, handle.read(), kind)
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._allow_write():
            return
        path = unquote(urlparse(self.path).path)
        body = self._body()
        if body is None:
            return
        if path == "/api/session":
            return self._json(self.hub.report(body), 200)
        if path == "/api/playlists":
            return self._json(self.hub.put_playlist(None, body))
        if path == "/api/plays":
            return self._json(self.hub.add_plays(body))
        if path == "/api/tracks/delete":
            return self._json(self.hub.delete_tracks(body))
        if path == "/api/tracks/move":
            return self._json(self.hub.move_tracks(body))
        if path == "/api/rescan":
            if self.hub.library.scan(force=True):
                self.hub.library_changed()
            return self._json({"ok": True, "count": len(self.hub.library.ids())})
        self._json({"error": "not found"}, 404)

    def do_PUT(self):
        if not self._allow_write():
            return
        path = unquote(urlparse(self.path).path)
        body = self._body()
        if body is None:
            return
        if path.startswith("/api/playlists/"):
            return self._json(self.hub.put_playlist(path[15:], body))
        if path == "/api/slots":
            return self._json(self.hub.set_slots(body))
        if path == "/api/mode":
            return self._json(self.hub.set_mode(body))
        self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        if not self._allow_write():
            return
        if self._body() is None:
            return
        path = unquote(urlparse(self.path).path)
        if path.startswith("/api/playlists/"):
            return self._json(self.hub.delete_playlist(path[15:]))
        self._json({"error": "not found"}, 404)


def make_server(hub: Hub, host: str, port: int, web: str = "") -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"hub": hub, "web": web})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def serve(root: str, host: str, port: int, data_dir: str, cache_dir: str):
    library = Library(root, cache_dir)
    hub = Hub(data_dir, library)

    def first_scan():
        if library.scan(force=True):
            hub.library_changed()

    threading.Thread(target=first_scan, daemon=True).start()
    web = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
    server = make_server(hub, host, port, web if os.path.isdir(web) else "")

    def keep_fresh():
        while True:
            time.sleep(60)
            try:
                if library.scan():
                    hub.library_changed()
                hub.flush()
            except Exception:
                pass

    threading.Thread(target=keep_fresh, daemon=True).start()

    def stopped(signum, frame):
        raise KeyboardInterrupt

    previous_sigterm = signal.signal(signal.SIGTERM, stopped)
    print(f"doppler hub: {root} on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        server.server_close()
        hub.flush()
