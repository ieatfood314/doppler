"""The desktop player: a background process with no window. It plays through mpv, keeps the hub
up to date, hands over when another device starts playing, and answers the `doppler` command,
the media keys (MPRIS), the tray icon and the window when it is open."""

from __future__ import annotations

import ipaddress
import json
import os
import queue
import random
import shutil
import socket as socketlib
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import __version__, core
from .mpv import Mpv

HEARTBEAT = 15.0          # seconds between position reports while playing
LISTENED_EVERY = 300.0    # listening time goes to the hub at least this often while playing
MPV_LINGER = 20 * 60.0    # a paused mpv is shut down after this long; the spot is kept
DEFAULT_PORT = 4636


def config_path() -> str:
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "doppler", "config.json")


def load_config() -> dict:
    config = {"hub": "", "device": socketlib.gethostname().split(".")[0], "root": "", "eq": {}, "port": DEFAULT_PORT}
    try:
        with open(config_path()) as handle:
            config.update(json.load(handle))
    except (OSError, ValueError):
        pass
    config["hub"] = config["hub"].rstrip("/")
    return config


def save_config(config: dict):
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        json.dump(config, handle, indent=2)
        handle.write("\n")


class HubClient:
    def __init__(self, base: str):
        self.base = base

    def request(self, method: str, path: str, body=None, timeout: float = 4.0):
        if not self.base:
            raise OSError("no hub set")
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as error:
            try:
                return json.loads(error.read())
            except ValueError:
                raise OSError(f"hub answered {error.code}")
        except (urllib.error.URLError, TimeoutError, ValueError, ConnectionError) as error:
            raise OSError(str(error))

    def get(self, path: str, timeout: float = 4.0):
        return self.request("GET", path, timeout=timeout)

    def file_url(self, track: str) -> str:
        return self.base + "/file/" + quote(track)

    def art_url(self, track: str, size: int = 640) -> str:
        return f"{self.base}/art/{quote(track)}?s={size}"


class Player:
    def __init__(self, config: dict, state_dir: str, runtime_dir: str, mpv_extra=(), rng: random.Random | None = None):
        self.config = config
        self.device = config["device"]
        self.hub = HubClient(config["hub"])
        self.rng = rng or random.Random()
        self.state_dir = state_dir
        self.runtime_dir = runtime_dir
        os.makedirs(state_dir, exist_ok=True)
        os.makedirs(runtime_dir, exist_ok=True)
        # SimpleQueue because the SIGTERM handler puts into it on the main thread, which may be holding a
        # Queue's lock right then; a Queue deadlocks there, a SimpleQueue's put is safe in a signal handler.
        self.events: queue.SimpleQueue = queue.SimpleQueue()
        self.mpv = Mpv(os.path.join(runtime_dir, "mpv.sock"), lambda e: self.events.put(("mpv", e)), mpv_extra)
        self.library: dict[str, dict] = {}
        self.library_rev = ""
        self.hub_state: dict | None = None
        self.hub_online = False
        self.hub_offset = 0.0
        self.sessions: dict[str, dict] = {}
        self.current: str | None = None
        self.order: list[str] = []
        self.index = 0
        self.playing = False
        self.current_yielded = False
        self.paused_at: float | None = None
        self.claimed_at = 0.0
        self.started = False
        self.ended = 0
        self.eq_applied: str | None = None
        self.message = ""
        self.target: float | None = None   # where a load or seek is heading, until mpv gets there
        self.ui_rev = 1
        self.ui_changed = threading.Condition()
        self.mpris = None
        self.tray = None
        self._outbox: dict[str, dict] = {}
        self._outbox_pending: dict[str, dict] = {}  # includes in-flight reports, until the hub answers
        self._outbox_ready = threading.Condition()
        self._sender_started = False
        self._dir_cache: dict[str, tuple[float, set]] = {}
        self.plays: dict[str, list] = {}       # this install's own counts: {track: [count, last played]}
        self.hub_plays: dict[str, list] = {}   # everyone's, as the hub last said
        self.hub_plays_rev = -1
        self.plays_rev = 0                     # for the window: bumped when any count changes
        self.listen = 0                        # bumped each time a track starts over...
        self.counted = -1                      # ...and set to it once that listen has been counted
        self._plays_out: dict[str, list] = {}
        self.listened: dict[str, dict] = {}    # this install's own time heard: {month: {track: [seconds, plays]}}
        self._listened_out: dict[str, dict] = {}
        self._listened_sent = 0.0
        self.core_idle = True                  # mpv's word for "no sound coming out" (paused, loading, buffering)
        self._heard: tuple[str, float] | None = None  # the track sounding since then, by the monotonic clock
        self._load_saved()
        self._rename_tracks((self.hub_state or {}).get("renamed", {}))
        self.source = self._source()
        self._plays_out.update({t: list(v) for t, v in self.plays.items()})
        core.merge_listening(self._listened_out, self.listened)  # queued first, so pruning keeps what's unsent
        self._prune_listened()

    # --- small things

    def hub_now(self) -> float:
        return time.time() + self.hub_offset

    def _source(self) -> str:
        """This install's own id for play counts. Unlike the device name, it never repeats."""
        path = os.path.join(self.state_dir, "source")
        try:
            with open(path) as handle:
                value = handle.read().strip()
            if value:
                return value
        except OSError:
            pass
        value = f"{self.device}-{random.getrandbits(48):012x}"
        with open(path, "w") as handle:
            handle.write(value)
        return value

    def _load_saved(self):
        try:
            with open(os.path.join(self.state_dir, "player.json")) as handle:
                saved = json.load(handle)
            self.sessions = saved.get("sessions", {})
            self.library = saved.get("library", {})
            self.library_rev = saved.get("library_rev", "")
            self.hub_state = saved.get("hub_state")
            self.plays = saved.get("plays", {})
            self.hub_plays = saved.get("hub_plays", {})
            self.listened = saved.get("listened", {})
            now = time.monotonic()
            elapsed = max(0.0, time.time() - saved.get("outbox_saved_at", time.time()))
            for playlist, item in saved.get("outbox", {}).items():
                session = item["session"]
                session["unsent"] = True
                self.sessions[playlist] = session  # keep acknowledgement's identity check working
                restored = {"session": session, "claim": bool(item["claim"]),
                            "at": now - float(item["age"]) - elapsed}
                self._outbox[playlist] = self._outbox_pending[playlist] = restored
            # State written before outboxes were persisted still gets its unsent sessions delivered.
            for playlist, session in self.sessions.items():
                if session.get("unsent") and playlist not in self._outbox_pending:
                    restored = {"session": session, "claim": False, "at": now}
                    self._outbox[playlist] = self._outbox_pending[playlist] = restored
            last = saved.get("current")
            if last in self.sessions:
                self.current = last
                self.order = self.sessions[last]["order"]
                self.index = self.sessions[last]["index"]
        except (OSError, ValueError, KeyError):
            pass

    def _save(self):
        tmp = os.path.join(self.state_dir, "player.json.tmp")
        now = time.monotonic()
        with self._outbox_ready:
            outbox = {playlist: {"session": item["session"], "claim": item["claim"],
                                 "age": max(0.0, now - item["at"])}
                      for playlist, item in self._outbox_pending.items()}
        with open(tmp, "w") as handle:
            json.dump({"sessions": self.sessions, "library": self.library, "library_rev": self.library_rev,
                       "hub_state": self.hub_state, "current": self.current, "outbox": outbox,
                       "outbox_saved_at": time.time(), "plays": self.plays, "hub_plays": self.hub_plays,
                       "listened": self.listened}, handle)
        os.replace(tmp, os.path.join(self.state_dir, "player.json"))

    def bump(self):
        with self.ui_changed:
            self.ui_rev += 1
            self.ui_changed.notify_all()
        if self.mpris:
            self.mpris.update(self.mpris_state())
        if self.tray:
            self.tray.update(self.mpris_state())

    def scan_local(self):
        """With no hub, the library is just the folder on this machine, named from its files."""
        from .library import walk
        root = self.config.get("root")
        if not root or not os.path.isdir(root):
            return
        found = walk(root)
        if found and set(found) != set(self.library):
            library = {}
            for track in found:
                artist, title = core.split_title(track)
                library[track] = {"id": track, "title": title, "artist": artist, "album": "", "duration": 0, "art": False}
            self.library = library
            self.bump()

    def custom(self) -> dict:
        return {p["id"]: p for p in (self.hub_state or {}).get("playlists", [])}

    def modes(self) -> dict:
        return (self.hub_state or {}).get("modes", {})

    def slots(self) -> dict:
        # Worked out again only when the library changes: the tray asks on every report.
        if getattr(self, "_folder_ids", (None,))[0] is not self.library:
            self._folder_ids = (self.library, set(core.folders(self.library)))
        slots = dict(core.default_slots(self._folder_ids[1]))
        slots.update((self.hub_state or {}).get("slots", {}))
        return slots

    def tagged(self):
        """Every artist and album, worked out again only when the library changes."""
        if getattr(self, "_tagged", (None,))[0] is not self.library:
            self._tagged = (self.library, core.tagged(self.library))
        return self._tagged[1]

    def tracks_of(self, playlist: str) -> list[str]:
        return core.playlist_tracks(playlist, list(self.library), self.custom(), self.library)

    def duration(self, track: str) -> float:
        return float((self.library.get(track) or {}).get("duration") or 0)

    def position(self) -> float:
        if self.target is not None:
            return self.target
        if self.current and self.mpv.alive():
            value = self.mpv.get("time-pos")
            if isinstance(value, (int, float)):
                return max(0.0, float(value))
        session = self.sessions.get(self.current or "")
        return float(session["position"]) if session else 0.0

    def locate(self, track: str) -> str:
        """The copy on this machine if there is one, otherwise the hub's."""
        root = self.config.get("root")
        if root:
            folder, _, name = track.rpartition("/")
            full_dir = os.path.join(root, folder)
            cached = self._dir_cache.get(full_dir)
            if not cached or time.monotonic() - cached[0] > 30:
                try:
                    cached = (time.monotonic(), set(os.listdir(full_dir)))
                except OSError:
                    cached = (time.monotonic(), set())
                self._dir_cache[full_dir] = cached
            if name in cached[1]:
                return os.path.join(root, track)
        return self.hub.file_url(track)

    def _rename_tracks(self, moves: dict):
        """Follow folder moves in everything this device saved or loaded, including unsent history."""
        if not moves:
            return
        changed, queue_changed = False, False
        position = self.position() if self.current and self.mpv.alive() else 0.0
        paused = self.mpv.get("pause", not self.playing) if self.current and self.mpv.alive() else True

        def rename(track):
            return moves.get(track, track)

        new_order = [rename(t) for t in self.order]
        if new_order != self.order:
            self.order, changed, queue_changed = new_order, True, True
        for session in self.sessions.values():
            order = [rename(t) for t in session.get("order", [])]
            if order != session.get("order", []):
                session["order"] = order
                session["orderHash"] = core.order_hash(order)
                changed = True
        for counts in (self.plays, self.hub_plays, self._plays_out):
            for old, new in moves.items():
                value = counts.pop(old, None)
                if value is not None:
                    core.merge_plays(counts, {new: value})
                    changed = True
        for listened in (self.listened, self._listened_out):
            for old, new in moves.items():
                for month, tracks in listened.items():
                    value = tracks.pop(old, None)
                    if value is not None:
                        core.merge_listening(listened, {month: {new: value}})
                        changed = True
        if self._heard:
            track, since = self._heard
            if track in moves:
                self._heard = (rename(track), since)
                changed = True
        if not changed:
            return
        if queue_changed and self.current and self.mpv.alive():
            try:
                self._dir_cache.clear()
                listing = os.path.join(self.runtime_dir, "queue.m3u")
                with open(listing, "w") as handle:
                    handle.write("\n".join(self.locate(t) for t in self.order) + "\n")
                self.mpv.set("playlist-start", self.index)
                self.mpv.set("start", f"{position:.2f}" if position > 0.5 else "none")
                self.mpv.command("loadlist", listing, "replace")
                self.mpv.set("pause", paused)
            except RuntimeError:
                pass
        self._save()

    # --- talking to the hub

    def _report(self, claim: bool = False):
        """Note where we are, and queue it for the hub."""
        self._tally()
        if not self.current:
            return
        position = self.position()
        session = {
            "playlist": self.current, "order": self.order, "orderHash": core.order_hash(self.order),
            "index": self.index, "position": position, "playing": self.playing, "device": self.device,
            "updated": self.hub_now(), "unsent": True,
        }
        self.sessions[self.current] = session
        with self._outbox_ready:
            waiting = self._outbox_pending.get(self.current)
            # A claim still waiting to go keeps the time it was made, so a newer press elsewhere still beats it.
            held = bool(waiting and waiting["claim"])
            item = {"session": session, "claim": claim or held,
                    "at": waiting["at"] if held and not claim else time.monotonic()}
            self._outbox[self.current] = self._outbox_pending[self.current] = item
            # Save before the sender can take it: a restart must still see the claim and its original age.
            self._save()
            self._outbox_ready.notify()
        self.bump()

    def _sender(self):
        """Deliver reports in the background so a slow network never holds up playback."""
        while True:
            with self._outbox_ready:
                while not self._outbox and not self._plays_out:
                    # A listening-only backlog wakes a paused sender, or a playing one when its upload is due.
                    # Otherwise leave it queued and asleep: waking on it before then would spin until the interval ends.
                    if self._listened_out and (not self.playing
                                               or time.monotonic() - self._listened_sent >= LISTENED_EVERY):
                        break
                    self._outbox_ready.wait()
                plays, self._plays_out = self._plays_out, {}
                playlist, item = next(iter(self._outbox.items())) if self._outbox else (None, None)
                if playlist is not None:
                    del self._outbox[playlist]
                # Time heard rides along with plays and pauses, and every few minutes in between.
                listened = {}
                if self._listened_out and (plays or not self.playing
                                           or time.monotonic() - self._listened_sent >= LISTENED_EVERY):
                    listened, self._listened_out = self._listened_out, {}
            if plays or listened:
                hub = self.hub
                try:
                    body = {"source": self.source, "plays": plays}
                    if listened:
                        body["listened"] = listened
                    reply = hub.request("POST", "/api/plays", body)
                    if listened:
                        self._listened_sent = time.monotonic()
                    if plays:
                        self.events.put(("plays", (hub, reply.get("plays") or {}, False)))
                except OSError:
                    with self._outbox_ready:
                        core.merge_plays(self._plays_out, plays)
                        core.merge_listening(self._listened_out, listened)
                    if hub is self.hub:
                        self.events.put(("hub-offline", hub))
            if playlist is None:
                # Couldn't send them: wait before trying again (including a listening-only backlog).
                if (plays or listened) and (self._plays_out or self._listened_out) and hub is self.hub:
                    time.sleep(5)
                continue
            session = item["session"]
            body = {k: session[k] for k in ("playlist", "index", "position", "playing", "orderHash")}
            body.update(device=self.device, claim=item["claim"], age=time.monotonic() - item["at"])
            if item["claim"]:
                body["order"] = session["order"]
            hub = self.hub
            try:
                reply = hub.request("POST", "/api/session", body)
                if reply.get("needOrder"):
                    body["order"] = session["order"]
                    body["age"] = time.monotonic() - item["at"]
                    reply = hub.request("POST", "/api/session", body)
            except OSError:
                # Retry only if this report is still pending: a newer report replaced it, or a takeover cancelled it.
                with self._outbox_ready:
                    if self._outbox_pending.get(playlist) is item:
                        self._outbox[playlist] = item
                if hub is self.hub:
                    self.events.put(("hub-offline", hub))
                    time.sleep(5)
                with self._outbox_ready:
                    self._outbox_ready.notify()
                continue
            self.events.put(("reported", (hub, playlist, session, reply)))

    def _start_hub(self):
        """Start syncing, including when Settings adds a hub after the player was already running."""
        if not self._sender_started:
            self._sender_started = True
            threading.Thread(target=self._sender, daemon=True).start()
        # A changed address gets a fresh watcher. The old one leaves after its outstanding request.
        threading.Thread(target=self._watcher, args=(self.hub,), daemon=True).start()

    def _watcher(self, hub: HubClient):
        """Hold a request open on the hub; it answers the moment anything changes."""
        rev, wait = 0, 2.0
        while hub is self.hub:
            try:
                state = hub.get(f"/api/wait?rev={rev}&timeout=50", timeout=65) if rev else hub.get("/api/state")
                library = None
                if state["library"]["rev"] != self.library_rev:
                    library = hub.get("/api/library", timeout=20)
                if hub is not self.hub:
                    return
                rev, wait = state["rev"], 2.0
                self.events.put(("hub", (hub, state, library, time.time())))
                if state.get("playsRev", 0) != self.hub_plays_rev:
                    reply = hub.get("/api/plays", timeout=20)
                    if hub is not self.hub:
                        return
                    self.hub_plays_rev = reply.get("playsRev", 0)
                    self.events.put(("plays", (hub, reply.get("plays") or {}, True)))
            except (OSError, KeyError, TypeError):
                if hub is not self.hub:
                    return
                self.events.put(("hub-offline", hub))
                rev = 0
                time.sleep(wait)
                wait = min(wait * 2, 60)

    def connect(self, url: str):
        """Point this running player at a hub, and keep the choice for the next start."""
        url = url.strip().rstrip("/")
        parsed = urlparse(url)
        if url and (parsed.scheme not in ("http", "https") or not parsed.netloc):
            return {"ok": False, "error": "use an http:// or https:// hub address"}
        self.config["hub"] = url
        save_config(self.config)
        self.hub = HubClient(url)
        self.hub_online = False
        self.hub_offset = 0.0
        self.hub_state = None
        self.hub_plays = {}
        self.hub_plays_rev = -1
        self.library_rev = ""  # fetch the newly chosen hub's tags even if its rev matches the old one's
        self.plays_rev += 1
        self.message = ""
        if url:
            self._start_hub()
        else:
            self.scan_local()
        self.bump()
        return {"ok": True, "hub": url, "device": self.device}

    def _on_hub(self, state: dict, library: dict | None, received: float):
        self.hub_offset = state["now"] - received
        self.hub_online = True
        self.hub_state = state
        if library:
            self.library = {t["id"]: t for t in library["tracks"]}
            self.library_rev = library["rev"]
            self._save()
        self._rename_tracks(state.get("renamed", {}))
        active = state.get("active")
        if self.playing and active and active["device"] != self.device and active["since"] > self.claimed_at:
            self._yield_to(active["device"])
        self.bump()

    def _on_plays(self, plays: dict, everything: bool):
        """Counts from the hub: all of them, or the ones it just took from us."""
        if everything:
            if plays == self.hub_plays:
                return
            self.hub_plays = plays
        elif not core.merge_plays(self.hub_plays, plays):
            return
        self.plays_rev += 1
        self._save()
        self.bump()

    # --- listening time

    def _sounding(self) -> str | None:
        """The track that can be heard right now, if any."""
        if self.playing and not self.core_idle and self.current and 0 <= self.index < len(self.order):
            return self.order[self.index]
        return None

    def _tally(self):
        """Credit the time since the last look to the track that was sounding then, and look again.
        Called before and after anything that changes the track or stops the sound."""
        now = time.monotonic()
        if self._heard:
            track, since = self._heard
            if 0 < now - since < 3600:  # longer means the machine slept in between
                self._credit(track, now - since)
        track = self._sounding()
        self._heard = (track, now) if track else None

    def _credit(self, track: str, seconds: float = 0.0, plays: int = 0):
        month = time.strftime("%Y-%m")
        if month not in self.listened:
            self._prune_listened()
        core.add_listening(self.listened, month, track, seconds, plays)
        if self.hub.base:
            with self._outbox_ready:
                self._listened_out.setdefault(month, {})[track] = list(self.listened[month][track])
                self._outbox_ready.notify()

    def _prune_listened(self):
        """Keep this month and last; the hub has the rest (or anything still waiting goes first)."""
        year, month = map(int, time.strftime("%Y %m").split())
        keep = {f"{year:04d}-{month:02d}", f"{year - (month == 1):04d}-{(month - 2) % 12 + 1:02d}"}
        with self._outbox_ready:
            keep.update(self._listened_out)
        self.listened = {m: t for m, t in self.listened.items() if m in keep}

    def listening_view(self) -> dict:
        """Month by month, from the hub, or from this install's own count when the hub can't be reached.
        Called from the API's thread, so the hub's slowness never holds up the player."""
        reply = None
        if self.hub.base:
            try:
                reply = self.hub.get("/api/listening", timeout=10)
            except OSError:
                pass
        return self.call(self._listening_named, reply)

    def _listening_named(self, reply: dict | None) -> dict:
        """The top songs with their titles, for the window and the command."""
        if reply is None:
            reply = {"months": core.listening_months({"here": self.listened}, self.library), "local": True}
        for month in reply.get("months", []):
            month["top"] = [dict(self._track_view(t), seconds=s, plays=p) for t, s, p in month.get("top", [])]
        return reply

    def wrapped_view(self, year: int) -> dict:
        """The year's story, from the hub, or from this install's own count when it can't be reached."""
        reply = None
        if self.hub.base:
            try:
                reply = self.hub.get(f"/api/wrapped?year={year}", timeout=10)
            except OSError:
                pass
        return self.call(self._wrapped_named, year, reply)

    def _wrapped_named(self, year: int, reply: dict | None) -> dict:
        if not isinstance(reply, dict) or "top" not in reply:
            reply = dict(core.year_in_music({"here": self.listened}, self.library, year), local=True)
        reply["top"] = [dict(self._track_view(t), seconds=s, plays=p) for t, s, p in reply.get("top", [])]
        return reply

    def _check_play(self, ended: bool = False):
        """Count the track that's on as played, once per listen, when enough of it has been heard
        (or it played to its end)."""
        self._tally()
        if not self.current or self.counted == self.listen or not 0 <= self.index < len(self.order):
            return
        track = self.order[self.index]
        if not ended and not (self.playing and core.counts_as_play(self.position(), self.duration(track))):
            return
        self.counted = self.listen
        now = self.hub_now()
        mine = self.plays.get(track) or [0, 0.0]
        self.plays[track] = [mine[0] + 1, now]
        theirs = self.hub_plays.get(track) or [0, 0.0]
        self.hub_plays[track] = [theirs[0] + 1, now]
        self._credit(track, plays=1)
        self.plays_rev += 1
        if self.hub.base:
            with self._outbox_ready:
                self._plays_out[track] = list(self.plays[track])
                self._outbox_ready.notify()
        self._save()

    def _yield_to(self, device: str):
        """Another device has started playing: stop here, quietly, and leave its session alone."""
        self._tally()
        self.playing = False
        self.current_yielded = True
        self._heard = None
        self.paused_at = time.monotonic()
        try:
            self.mpv.set("pause", True)
        except RuntimeError:
            pass
        if self.current in self.sessions:
            self.sessions[self.current]["unsent"] = False
        with self._outbox_ready:
            self._outbox.pop(self.current, None)
            self._outbox_pending.pop(self.current, None)
        self._save()
        self.message = f"Playing on {device} now"
        self.bump()

    def _acknowledge(self, playlist: str, session: dict):
        """Forget only the report the hub answered; a newer one for this playlist still needs sending."""
        with self._outbox_ready:
            item = self._outbox_pending.get(playlist)
            if not item or item["session"] is not session:
                return
            del self._outbox_pending[playlist]
        self._save()

    def _on_reported(self, playlist: str, session: dict, reply: dict):
        self.hub_online = True
        if reply.get("ok"):
            if self.sessions.get(playlist) is session:
                session["unsent"] = False
            self._acknowledge(playlist, session)
            return
        if reply.get("superseded") and playlist == self.current and self.playing:
            self._yield_to((reply.get("active") or {}).get("device", "another device"))
        elif self.sessions.get(playlist) is session:
            session["unsent"] = False
            self._acknowledge(playlist, session)

    # --- playing

    def _owns_current(self) -> bool:
        if self.playing:
            return True
        if self.current_yielded:
            return False
        if not self.hub.base:
            return True
        remote = (self.hub_state or {}).get("sessions", {}).get(self.current)
        if remote:
            return remote.get("device") == self.device
        local = self.sessions.get(self.current) or {}
        return local.get("device") == self.device

    def _can_play_next(self) -> bool:
        if not self.current or not self.order or not 0 <= self.index < len(self.order) or not self._owns_current():
            return False
        try:
            return self.mpv.alive() and self.mpv.get("playlist-count") == len(self.order)
        except RuntimeError:
            return False

    def play_next(self, track: str):
        """Put a song after the current one without interrupting it, and save the changed run."""
        if not self._owns_current():
            return {"ok": False, "error": "the current run is playing elsewhere"}
        if not self._can_play_next():
            return {"ok": False, "error": "there's no current run on this computer"}
        current = self.order[self.index]
        source = self.order.index(track) if track in self.order else -1
        if source < 0 or source in (self.index, self.index + 1):
            return {"ok": True}
        # Moving an earlier song shifts the current one down a place first.
        destination = self.index if source < self.index else self.index + 1
        order = self.order.copy()
        order.insert(destination, order.pop(source))
        # mpv targets the entry at the destination before removing the source, so it shifts when moving forward.
        self.mpv.command("playlist-move", source, destination + (1 if source < destination else 0))
        self.order = order
        self.index = order.index(current)
        self._report()
        return {"ok": True}

    def _fetch_session(self, playlist: str):
        """The hub's view of a playlist, or None when it can't be reached in time."""
        have = (self.sessions.get(playlist) or {}).get("orderHash", "")
        try:
            sent = time.time()
            reply = self.hub.get(f"/api/session?playlist={quote(playlist)}&have={have}", timeout=1.5)
        except OSError:
            return None
        self.hub_offset = reply["now"] - (sent + time.time()) / 2
        remote = reply.get("session")
        if remote and "order" not in remote:
            remote["order"] = self.sessions[playlist]["order"]
        return remote

    def play(self, playlist: str, track: str | None = None, fresh: bool = False):
        """Start a playlist where it was left, on whichever device that was."""
        if not self.hub.base:
            self.scan_local()
        tracks = self.tracks_of(playlist)
        if not tracks:
            self.message = "Nothing to play there"
            self.bump()
            return {"ok": False, "error": "that playlist has no tracks on this device"}
        self._check_play()
        mode = self.modes().get(playlist, "shuffle")
        base = None
        if not fresh:
            remote = self._fetch_session(playlist)
            local = self.sessions.get(playlist)
            if remote and local and local.get("unsent") and local["updated"] > remote["updated"]:
                base = local
            else:
                base = remote or local
        if base and base.get("order"):
            position = core.live_position(base, self.hub_now(), self.device)
            order, index, same = core.reconcile(base["order"], base["index"], tracks, mode, self.rng)
            if track in order:
                index, position = order.index(track), 0.0
            else:
                index, position = core.resume_point(order, index, position, self.duration(order[index]), same)
        else:
            order = core.new_order(tracks, mode, self.rng, first=track)
            index, position = (order.index(track) if track in order else 0), 0.0
        self._quiet_others()
        here = self.position()
        same_list = self.current == playlist and self.order == order and self.mpv.alive() \
            and self.mpv.get("playlist-count") == len(order)
        try:
            if same_list and self.index == index and abs(here - position) < 3 and not track:
                self.mpv.set("pause", False)
            elif same_list:
                self.target = position
                if self.index != index or track:
                    self.index = index
                    self.listen += 1
                    self.mpv.set("start", f"{position:.2f}" if position > 0.5 else "none")
                    self.mpv.command("playlist-play-index", index)
                else:
                    self.mpv.command("seek", position, "absolute")
                self.mpv.set("pause", False)
            else:
                self.target = position
                self._load(playlist, order, index, position)
        except RuntimeError as error:
            self.target = None
            self.message = str(error)
            self.bump()
            return {"ok": False, "error": str(error)}
        self.playing = True
        self.current_yielded = False
        self.paused_at = None
        self.message = ""
        self.claimed_at = self.hub_now()
        self._apply_eq(playlist)
        self._report(claim=True)
        return {"ok": True}

    def _load(self, playlist: str, order: list[str], index: int, position: float):
        self.mpv.start()
        listing = os.path.join(self.runtime_dir, "queue.m3u")
        with open(listing, "w") as handle:
            handle.write("\n".join(self.locate(t) for t in order) + "\n")
        self.current, self.order, self.index = playlist, order, index
        self.started, self.ended = False, 0
        self.listen += 1
        self.mpv.set("pause", False)
        self.mpv.set("playlist-start", index)
        self.mpv.set("start", f"{position:.2f}" if position > 0.5 else "none")
        self.mpv.command("loadlist", listing, "replace")

    def _quiet_others(self):
        """cmus is what doppler replaced here; if it is still playing, pause it rather than play over it."""
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        if runtime and os.path.exists(os.path.join(runtime, "cmus-socket")) and shutil.which("cmus-remote"):
            subprocess.run(["cmus-remote", "-U"], capture_output=True, timeout=2)

    def _apply_eq(self, playlist: str):
        """Load the EasyEffects preset tied to a playlist, if the config names one."""
        preset = (self.config.get("eq") or {}).get(playlist)
        if not preset or preset == self.eq_applied or not shutil.which("easyeffects"):
            return
        self.eq_applied = preset

        def run():
            try:
                if subprocess.run(["pgrep", "-x", "easyeffects"], capture_output=True).returncode != 0:
                    # In its own scope, not this service's: restarting the player must not take the EQ with it.
                    launch = ["easyeffects", "--gapplication-service"]
                    if shutil.which("systemd-run"):
                        launch = ["systemd-run", "--user", "--scope", "--collect", "--quiet"] + launch
                    subprocess.Popen(launch, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    time.sleep(1.5)
                subprocess.run(["easyeffects", "-l", preset], capture_output=True, timeout=10)
            except Exception:
                pass

        threading.Thread(target=run, daemon=True).start()

    def pause(self):
        if not self.playing:
            return {"ok": True}
        self._check_play()
        self.playing = False
        self.paused_at = time.monotonic()
        try:
            self.mpv.set("pause", True)
        except RuntimeError:
            pass
        self._report()
        return {"ok": True}

    def resume(self):
        """Play again: the playlist this device last had, else whichever played last anywhere, else slot 1."""
        if self.playing:
            return {"ok": True}
        playlist = self.current
        if not playlist:
            active = (self.hub_state or {}).get("active")
            playlist = active["playlist"] if active else self.slots().get("1")
        if not playlist:
            return {"ok": False, "error": "nothing to play yet"}
        return self.play(playlist)

    def toggle(self):
        return self.pause() if self.playing else self.resume()

    def slot(self, number: str):
        """The 1 and 2 keys: play that playlist, or pause it if it is what's playing here."""
        playlist = self.slots().get(str(number))
        if not playlist:
            return {"ok": False, "error": f"nothing is on key {number} yet", "unset": True}
        if self.playing and self.current == playlist:
            return self.pause()
        return self.play(playlist)

    def step(self, by: int):
        if not self.current or not self.order:
            return self.resume()
        if not self.mpv.alive() or not self.playing:
            # Not loaded: move the saved spot, then play from there.
            session = self.sessions.get(self.current)
            if session:
                session["index"] = (session["index"] + by) % len(session["order"])
                session["position"] = 0.0
                session["updated"] = self.hub_now()
                session["unsent"] = True
                session["playing"] = False
                session["device"] = self.device
            return self.play(self.current)
        self._check_play()
        if by < 0 and self.position() > 4:
            result = self.seek(0.0)
            self.listen += 1
            return result
        target = self.index + by
        if target >= len(self.order):
            self._wrap()
        else:
            self.target = 0.0
            self.mpv.set("start", "none")
            self.mpv.command("playlist-play-index", max(target, 0))
        return {"ok": True}

    def seek(self, position: float):
        if not self.current or not self.mpv.alive():
            return {"ok": False, "error": "nothing is loaded"}
        position = max(0.0, float(position))
        self._check_play()
        try:
            self.mpv.command("seek", position, "absolute")
        except RuntimeError:
            return {"ok": False, "error": "that track is still loading"}
        self.target = position
        self._report()
        return {"ok": True}

    def _wrap(self):
        """The end of a run: shuffle again (or start over, for a playlist played in order)."""
        playlist = self.current
        tracks = self.tracks_of(playlist)
        if not tracks:
            self.playing = False
            self._report()
            return
        mode = self.modes().get(playlist, "shuffle")
        last = self.order[self.index] if 0 <= self.index < len(self.order) else None
        order = core.new_order(tracks, mode, self.rng, avoid_first=last)
        self.target = 0.0
        self._load(playlist, order, 0, 0.0)
        self._report(claim=True)

    def _on_mpv(self, event: dict):
        name = event.get("event")
        if name == "doppler-mpv-gone":
            self._tally()
            self.core_idle = True
            self._heard = None
            self.target = None
            if self.playing:
                # mpv died under us (crashed, or killed): say so, and tell the hub the music stopped here
                self.playing = False
                self.paused_at = time.monotonic()
                self.message = "The music stopped: mpv quit"
                self._report()
            return
        if name == "playback-restart":
            self.target = None
        elif name == "file-loaded":
            self.started = True
            # `start` was for the track we resumed into; the ones after it begin at the beginning.
            try:
                self.mpv.set("start", "none")
            except RuntimeError:
                pass
        elif name == "end-file":
            self.ended += 1
            if event.get("reason") == "error":
                self.target = None
                try:
                    self.mpv.set("start", "none")
                except RuntimeError:
                    pass
        elif name == "property-change":
            prop, value = event.get("name"), event.get("data")
            if prop == "playlist-pos" and isinstance(value, int) and value >= 0 and self.current:
                if value != self.index and value < len(self.order):
                    # mpv moving on by itself means the last track played to its end
                    self._check_play(ended=self.target is None and value == self.index + 1)
                    self.index = value
                    self.listen += 1
                    if self.target is None:
                        self.target = 0.0
                    self._report()
            elif prop == "core-idle" and isinstance(value, bool):
                self._tally()
                self.core_idle = value
                self._tally()
            elif prop == "pause" and self.current and isinstance(value, bool):
                if (not value) != self.playing and self.started:
                    self.playing = not value
                    self.paused_at = None if self.playing else time.monotonic()
                    self._report(claim=self.playing)
            elif prop == "idle-active" and value is True and self.current and self.playing and self.ended:
                if not self.started:
                    self.playing = False
                    self.message = "None of those files could be opened"
                    self._report()
                else:
                    self._check_play(ended=True)
                    self._wrap()

    # --- the loop

    def call(self, function, *args, timeout: float = 10.0):
        """Run something on the player's own thread and wait for its answer."""
        done = threading.Event()
        box = {}
        self.events.put(("call", (function, args, box, done)))
        if not done.wait(timeout):
            return {"ok": False, "error": "the player is busy"}
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def run(self):
        if self.hub.base:
            self._start_hub()
        else:
            self.scan_local()
        next_beat = time.monotonic() + HEARTBEAT
        while True:
            try:
                kind, data = self.events.get(timeout=max(0.05, next_beat - time.monotonic()) if self.playing else 60)
            except queue.Empty:
                kind = None
            try:
                if kind == "call":
                    function, args, box, done = data
                    try:
                        box["result"] = function(*args)
                    except Exception as error:  # hand it to the caller
                        box["error"] = error
                    done.set()
                elif kind == "mpv":
                    self._on_mpv(data)
                elif kind == "hub":
                    hub, state, library, received = data
                    if hub is self.hub:
                        self._on_hub(state, library, received)
                elif kind == "hub-offline":
                    if data is self.hub and self.hub_online:
                        self.hub_online = False
                        self.bump()
                elif kind == "reported":
                    hub, playlist, session, reply = data
                    if hub is self.hub:
                        self._on_reported(playlist, session, reply)
                elif kind == "plays":
                    hub, plays, everything = data
                    if hub is self.hub:
                        self._on_plays(plays, everything)
                elif kind == "quit":
                    break
                now = time.monotonic()
                if self.playing and now >= next_beat:
                    self._check_play()
                    self._report()
                if now >= next_beat or not self.playing:
                    next_beat = now + HEARTBEAT
                if not self.playing and self.paused_at and self.mpv.alive() and now - self.paused_at > MPV_LINGER:
                    if self.current in self.sessions:
                        self.sessions[self.current]["position"] = self.position()
                    self.mpv.stop()
                    self.paused_at = None
            except Exception as error:
                self.message = f"{type(error).__name__}: {error}"
        self.mpv.stop()

    # --- what the window and the command see

    def _track_view(self, track: str | None):
        if not track:
            return None
        meta = self.library.get(track) or {}
        artist, title = core.split_title(track)
        return {"id": track, "title": meta.get("title") or title, "artist": meta.get("artist") or artist,
                "album": meta.get("album", ""), "albumArtist": meta.get("albumartist", ""),
                "duration": meta.get("duration", 0),
                "art": self.hub.art_url(track) if meta.get("art") and self.hub.base else ""}

    def _plays_of(self, track: str) -> list:
        """Everyone's count, or this install's own when the hub hasn't heard it yet."""
        theirs, mine = self.hub_plays.get(track), self.plays.get(track)
        return max(theirs or [0, 0.0], mine or [0, 0.0])

    def view(self) -> dict:
        state = self.hub_state or {}
        custom = self.custom()
        slots = self.slots()
        by_slot = {v: k for k, v in slots.items()}
        remote_sessions = state.get("sessions", {})
        playlists = []
        folder_map = core.folders(self.library)
        for playlist in sorted(folder_map, key=lambda p: core.natural_key(p[2:])):
            playlists.append((playlist, "folder", len(folder_map[playlist])))
        for playlist, entry in custom.items():
            playlists.append((playlist, "custom", len(self.tracks_of(playlist))))
        artists, albums = self.tagged()
        for kind, found in (("artist", artists), ("album", albums)):
            for playlist in sorted(found, key=lambda p: core.natural_key(p[2:])):
                playlists.append((playlist, kind, len(found[playlist])))
        out = []
        for playlist, kind, count in playlists:
            session = self.sessions.get(playlist) if (self.sessions.get(playlist) or {}).get("unsent") else None
            session = session or remote_sessions.get(playlist) or self.sessions.get(playlist)
            where = None
            if session:
                track = session.get("track") or (session["order"][session["index"]] if session.get("order") else None)
                where = {"device": session["device"], "playing": session["playing"], "updated": session.get("updated", 0),
                         "index": session["index"], "track": self._track_view(track)}
            out.append({"id": playlist, "kind": kind, "name": core.playlist_name(playlist, custom),
                        "path": playlist[2:] if kind == "folder" else "", "count": count,
                        "by": core.album_by(playlist, albums[playlist], self.library) if kind == "album" else "",
                        "slot": by_slot.get(playlist, ""), "mode": self.modes().get(playlist, "shuffle"),
                        "session": where})
        active = state.get("active")
        elsewhere = None
        if active and active["device"] != self.device:
            session = remote_sessions.get(active["playlist"])
            if session and session["device"] == active["device"]:
                elsewhere = {"device": active["device"], "playlist": active["playlist"],
                             "name": core.playlist_name(active["playlist"], custom),
                             "playing": session["playing"], "track": self._track_view(session.get("track"))}
        track = self.order[self.index] if self.current and 0 <= self.index < len(self.order) else None
        return {
            "rev": self.ui_rev, "version": __version__, "device": self.device,
            "hub": {"url": self.hub.base, "online": self.hub_online},
            "playing": self.playing, "playlist": self.current or "",
            "playlistName": core.playlist_name(self.current, custom) if self.current else "",
            "track": self._track_view(track), "index": self.index, "count": len(self.order),
            "run": self.order, "orderHash": core.order_hash(self.order), "playNext": self._can_play_next(),
            "position": self.position(), "at": time.time(),
            "slots": slots, "playlists": out, "elsewhere": elsewhere, "message": self.message,
            "libraryCount": len(self.library), "playsRev": self.plays_rev,
        }

    def tracks_view(self, playlist: str) -> list:
        out = []
        for track in self.tracks_of(playlist):
            view = self._track_view(track)
            view["plays"], view["last"] = self._plays_of(track)
            out.append(view)
        return out

    def up_next(self, playlist: str) -> list | None:
        """A playlist's run from its current song, then round to the songs already played."""
        if playlist == self.current and self.order:
            order, index = self.order, self.index
        else:
            session = self.sessions.get(playlist)
            if not session:
                return None
            order, index = session.get("order") or [], session.get("index", 0)
        if not order or not 0 <= index < len(order):
            return None
        return order[index:] + order[:index]

    def recent_view(self, limit: int = 60) -> list:
        """The songs played last, newest first, with the folder each one plays from."""
        played = []
        for track in self.library:
            count, last = self._plays_of(track)
            if last:
                played.append((last, track, count))
        played.sort(reverse=True)
        out = []
        for last, track, count in played[:limit]:
            view = self._track_view(track)
            view["plays"], view["last"] = count, last
            out.append(view)
        return out

    def mpris_state(self) -> dict:
        track = self.order[self.index] if self.current and 0 <= self.index < len(self.order) else None
        custom = self.custom()
        slots = {k: core.playlist_name(v, custom) for k, v in self.slots().items() if v}
        return {"playing": self.playing, "loaded": bool(track), "track": self._track_view(track),
                "position": self.position(), "index": self.index, "slots": slots}


class Api(BaseHTTPRequestHandler):
    """The player's own door, on localhost only: the `doppler` command and the window use it."""
    protocol_version = "HTTP/1.1"
    player: Player = None

    def log_message(self, *args):
        pass

    @staticmethod
    def _loopback(name):
        try:
            return name == "localhost" or ipaddress.ip_address(name).is_loopback
        except (TypeError, ValueError):
            return False

    def _valid_host(self):
        try:
            url = urlparse("//" + self.headers.get("Host", ""))
            url.port  # reject a non-numeric port too
            clean = not (url.path or url.query or url.fragment or url.username or url.password)
            return clean and self._loopback(url.hostname)
        except ValueError:
            return False

    def _reject(self, status: int, error: str):
        self.close_connection = True  # don't parse an unread rejected body as another request
        self._json({"error": error}, status)

    def _json(self, data, status: int = 200):
        body = json.dumps(data, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            data = json.loads(self.rfile.read(length))
        except ValueError:
            self._json({"error": "invalid JSON body"}, 400)
            return None
        if not isinstance(data, dict):
            self._json({"error": "a JSON object is required"}, 400)
            return None
        return data

    def do_GET(self):
        if not self._valid_host():
            return self._reject(403, "a loopback Host is required")
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        player = self.player
        if url.path == "/state":
            return self._json(player.call(player.view))
        if url.path == "/wait":
            rev = int(query.get("rev", 0))
            deadline = time.monotonic() + min(float(query.get("timeout", 50)), 55)
            with player.ui_changed:
                while player.ui_rev <= rev:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    player.ui_changed.wait(left)
            return self._json(player.call(player.view))
        if url.path == "/recent":
            return self._json(player.call(player.recent_view))
        if url.path == "/listening":
            return self._json(player.listening_view())
        if url.path == "/wrapped":
            try:
                return self._json(player.wrapped_view(int(query.get("year", ""))))
            except ValueError:
                return self._json({"error": "year is required"}, 400)
        if url.path == "/tracks":
            return self._json(player.call(player.tracks_view, unquote(query.get("playlist", "f:"))))
        if url.path == "/up-next":
            return self._json({"next": player.call(player.up_next, unquote(query.get("playlist", "")))})
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._valid_host():
            return self._reject(403, "a loopback Host is required")
        origin = self.headers.get("Origin")
        if origin:
            try:
                origin_url = urlparse(origin)
                origin_url.port
                local = origin_url.scheme in ("http", "https") and self._loopback(origin_url.hostname)
            except ValueError:
                local = False
            if not local:
                return self._reject(403, "cross-origin writes are not allowed")
        if self.headers.get_content_type() != "application/json":
            return self._reject(415, "Content-Type must be application/json")
        path = urlparse(self.path).path
        body = self._body()
        if body is None:
            return
        player = self.player
        simple = {"/pause": player.pause, "/resume": player.resume, "/toggle": player.toggle}
        try:
            if path in simple:
                return self._json(player.call(simple[path]))
            if path == "/slot":
                return self._json(player.call(player.slot, str(body.get("slot", "1"))))
            if path == "/play":
                return self._json(player.call(player.play, str(body.get("playlist", "")), body.get("track"),
                                              bool(body.get("fresh"))))
            if path == "/play-next":
                return self._json(player.call(player.play_next, str(body.get("track", ""))))
            if path == "/next":
                return self._json(player.call(player.step, 1))
            if path == "/prev":
                return self._json(player.call(player.step, -1))
            if path == "/seek":
                return self._json(player.call(player.seek, float(body.get("position", 0))))
            if path == "/connect":
                url = str(body.get("hub", "")).strip().rstrip("/")
                parsed = urlparse(url)
                if url and (parsed.scheme not in ("http", "https") or not parsed.netloc):
                    return self._json({"ok": False, "error": "use an http:// or https:// hub address"})
                if url:
                    try:
                        state = HubClient(url).get("/api/state")
                    except OSError as error:
                        return self._json({"ok": False, "error": f"can't reach the hub: {error}"})
                    if not isinstance(state, dict) or "library" not in state:
                        return self._json({"ok": False, "error": "that address isn't a doppler hub"})
                return self._json(player.call(player.connect, url))
            if path == "/hub":
                # Pass playlist, slot and mode edits straight through to the hub.
                reply = player.hub.request(str(body.get("method", "POST")), str(body.get("path", "")), body.get("body"))
                return self._json(reply)
        except OSError as error:
            return self._json({"ok": False, "error": f"can't reach the hub: {error}"})
        except RuntimeError as error:
            return self._json({"ok": False, "error": str(error)})
        self._json({"error": "not found"}, 404)


def run(mpv_extra=()):
    config = load_config()
    runtime = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "doppler")
    state = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "doppler")
    player = Player(config, state, runtime, mpv_extra)
    handler = type("BoundApi", (Api,), {"player": player})
    server = ThreadingHTTPServer(("127.0.0.1", int(config.get("port") or DEFAULT_PORT)), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        from .mpris import Mpris
        player.mpris = Mpris(player)
    except Exception as error:  # no D-Bus here: media keys and the tray won't reach us
        print(f"doppler: media keys are off ({error})", flush=True)
    if player.mpris:  # the tray shares MPRIS's GLib loop
        try:
            from .tray import Tray
            player.tray = Tray(player)
        except Exception as error:  # AppIndicator isn't installed: the rest of the player is unaffected
            print(f"doppler: tray icon is off ({error})", flush=True)
    import signal
    signal.signal(signal.SIGTERM, lambda *_: player.events.put(("quit", None)))
    signal.signal(signal.SIGINT, lambda *_: player.events.put(("quit", None)))
    print(f"doppler player: {config['device']} -> {config['hub'] or 'no hub'}", flush=True)
    try:
        player.run()
    finally:
        player.mpv.stop()
