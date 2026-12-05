import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from doppler.hub import Hub, make_server


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def report(hub, device, playlist="f:1", **kw):
    body = {"device": device, "playlist": playlist, "index": 0, "position": 0.0, "playing": True}
    body.update(kw)
    return hub.report(body)


class Sessions(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.dir = tempfile.TemporaryDirectory()
        self.hub = Hub(self.dir.name, clock=self.clock)
        self.order = ["1/a.flac", "1/b.flac", "1/c.flac"]

    def tearDown(self):
        self.dir.cleanup()

    def test_claim_makes_a_device_the_one_playing(self):
        self.assertTrue(report(self.hub, "desk", claim=True, order=self.order)["ok"])
        state = self.hub.public()
        self.assertEqual(state["active"]["device"], "desk")
        self.assertEqual(state["sessions"]["f:1"]["track"], "1/a.flac")
        self.assertNotIn("order", state["sessions"]["f:1"])

    def test_heartbeat_needs_no_order_once_the_hub_has_it(self):
        first = report(self.hub, "desk", claim=True, order=self.order)
        self.assertTrue(first["ok"])
        from doppler.core import order_hash
        beat = report(self.hub, "desk", index=0, position=20.0, orderHash=order_hash(self.order))
        self.assertTrue(beat["ok"])
        self.assertEqual(beat["rev"], first["rev"], "a position report alone wakes nobody")
        self.assertEqual(self.hub.session("f:1")["session"]["position"], 20.0)
        self.assertTrue(report(self.hub, "desk", orderHash="wrong")["needOrder"])

    def test_track_change_and_pause_wake_listeners(self):
        from doppler.core import order_hash
        rev = report(self.hub, "desk", claim=True, order=self.order)["rev"]
        h = order_hash(self.order)
        self.assertGreater(report(self.hub, "desk", index=1, orderHash=h)["rev"], rev)
        rev = self.hub.public()["rev"]
        self.assertGreater(report(self.hub, "desk", index=1, playing=False, orderHash=h)["rev"], rev)

    def test_a_second_device_takes_over_and_the_first_is_told(self):
        from doppler.core import order_hash
        report(self.hub, "desk", claim=True, order=self.order)
        self.clock.now += 30
        self.assertTrue(report(self.hub, "phone", claim=True, order=self.order, index=1, position=5.0)["ok"])
        beat = report(self.hub, "desk", position=40.0, orderHash=order_hash(self.order))
        self.assertTrue(beat["superseded"])
        self.assertEqual(beat["active"]["device"], "phone")
        self.assertEqual(self.hub.session("f:1")["session"]["index"], 1, "the loser's report changed nothing")
        # ...and its pause afterwards doesn't overwrite the new owner either
        self.assertFalse(report(self.hub, "desk", playing=False, position=41.0, orderHash=order_hash(self.order))["ok"])
        self.assertEqual(self.hub.session("f:1")["session"]["device"], "phone")

    def test_playing_a_different_playlist_elsewhere_also_takes_over(self):
        from doppler.core import order_hash
        report(self.hub, "desk", claim=True, order=self.order)
        self.clock.now += 5
        report(self.hub, "phone", "f:2", claim=True, order=["2/x.mp3"])
        self.assertTrue(report(self.hub, "desk", position=9.0, orderHash=order_hash(self.order))["superseded"])
        self.assertEqual(self.hub.session("f:1")["session"]["device"], "desk", "its own session stays its own")

    def test_offline_listening_is_brought_in_when_it_is_the_newest(self):
        report(self.hub, "desk", claim=True, order=self.order, playing=False)
        self.clock.now += 3600
        # the phone played offline and paused ten minutes ago
        self.assertTrue(report(self.hub, "phone", claim=True, order=self.order, index=2, position=7.0,
                               playing=False, age=600)["ok"])
        session = self.hub.session("f:1")["session"]
        self.assertEqual((session["index"], session["device"], session["updated"]), (2, "phone", 4000.0))

    def test_but_not_when_someone_has_listened_since(self):
        report(self.hub, "phone", claim=True, order=self.order, playing=False)
        self.clock.now += 3600
        report(self.hub, "desk", claim=True, order=self.order, index=1)
        self.clock.now += 60
        late = report(self.hub, "phone", claim=True, order=self.order, index=2, playing=True, age=1800)
        self.assertFalse(late["ok"])
        self.assertTrue(late["stale"])
        self.assertTrue(late["superseded"])
        self.assertEqual(self.hub.session("f:1")["session"]["index"], 1)

    def test_a_delayed_report_from_the_same_device_cannot_roll_back_or_pause_it(self):
        from doppler.core import order_hash
        report(self.hub, "desk", claim=True, order=self.order)
        self.clock.now += 60
        report(self.hub, "desk", index=2, position=50.0, orderHash=order_hash(self.order))
        self.clock.now += 10
        late = report(self.hub, "desk", index=1, position=20.0, playing=False, age=30,
                      orderHash=order_hash(self.order))
        self.assertFalse(late["ok"])
        self.assertTrue(late["stale"])
        session = self.hub.session("f:1")["session"]
        self.assertEqual((session["index"], session["position"], session["playing"]), (2, 50.0, True))

    def test_a_delayed_report_cannot_reactivate_an_older_playlist(self):
        from doppler.core import order_hash
        report(self.hub, "phone", claim=True, order=self.order)
        self.clock.now += 60
        report(self.hub, "phone", "f:2", claim=True, order=["2/x.mp3"])
        self.clock.now += 10
        late = report(self.hub, "phone", index=1, position=20.0, age=60,
                      orderHash=order_hash(self.order))
        self.assertFalse(late["ok"])
        self.assertTrue(late["stale"])
        self.assertFalse(late["superseded"], "a delayed report must not make the device yield to itself")
        state = self.hub.public()
        self.assertEqual(state["active"]["playlist"], "f:2")
        self.assertFalse(state["sessions"]["f:1"]["playing"])
        self.assertTrue(state["sessions"]["f:2"]["playing"])

    def test_a_newer_offline_claim_and_its_exact_replay_are_accepted(self):
        report(self.hub, "desk", claim=True, order=self.order)
        self.clock.now += 3600
        claim = dict(claim=True, order=self.order, index=2, position=7.0, playing=False, age=600)
        self.assertTrue(report(self.hub, "desk", **claim)["ok"])
        self.assertTrue(report(self.hub, "desk", **claim)["ok"], "an idempotent replay is not stale")
        session = self.hub.session("f:1")["session"]
        self.assertEqual((session["index"], session["position"], session["updated"]), (2, 7.0, 4000.0))

    def test_a_press_of_play_beats_the_other_devices_heartbeat_that_got_there_first(self):
        from doppler.core import order_hash
        report(self.hub, "desk", claim=True, order=self.order)
        self.clock.now += 600
        # the phone's claim was made two seconds ago; a heartbeat from the desk landed in between
        report(self.hub, "desk", position=600.0, orderHash=order_hash(self.order))
        claim = report(self.hub, "phone", claim=True, order=self.order, index=0, position=598.0, age=2)
        self.assertTrue(claim["ok"])
        self.assertEqual(self.hub.public()["active"]["device"], "phone")

    def test_a_claim_queued_offline_loses_to_a_later_press_on_the_device_that_already_had_it(self):
        report(self.hub, "desk", claim=True, order=self.order)
        self.clock.now += 86400
        report(self.hub, "desk", claim=True, order=self.order, index=1)
        self.clock.now += 900
        # the phone pressed play twenty minutes ago, offline, five minutes before the desk's press
        late = report(self.hub, "phone", claim=True, order=self.order, index=2, playing=False, age=1200)
        self.assertFalse(late["ok"])
        self.assertEqual(self.hub.public()["active"]["device"], "desk")
        self.assertEqual(self.hub.session("f:1")["session"]["index"], 1)

    def test_moving_to_another_playlist_stops_the_old_one_playing(self):
        report(self.hub, "phone", claim=True, order=self.order)
        self.clock.now += 60
        report(self.hub, "phone", "f:2", claim=True, order=["2/x.mp3"])
        sessions = self.hub.public()["sessions"]
        self.assertFalse(sessions["f:1"]["playing"])
        self.assertTrue(sessions["f:2"]["playing"])

    def test_a_device_that_went_quiet_is_not_playing(self):
        report(self.hub, "phone", claim=True, order=self.order)
        self.clock.now += 60
        self.assertTrue(self.hub.public()["sessions"]["f:1"]["playing"])
        self.clock.now += 600
        self.assertFalse(self.hub.public()["sessions"]["f:1"]["playing"])

    def test_session_fetch_skips_an_order_the_caller_already_has(self):
        from doppler.core import order_hash
        report(self.hub, "desk", claim=True, order=self.order)
        self.assertNotIn("order", self.hub.session("f:1", order_hash(self.order))["session"])
        self.assertEqual(self.hub.session("f:1", "other")["session"]["order"], self.order)
        self.assertIsNone(self.hub.session("f:9")["session"])

    def test_state_survives_a_restart(self):
        report(self.hub, "desk", claim=True, order=self.order, index=2, position=12.0)
        self.hub.flush()
        again = Hub(self.dir.name, clock=self.clock)
        self.assertEqual(again.session("f:1")["session"]["index"], 2)

    def test_wait_returns_when_something_changes(self):
        rev = self.hub.public()["rev"]
        got = {}
        waiter = threading.Thread(target=lambda: got.update(self.hub.wait(rev, 5)))
        waiter.start()
        time.sleep(0.05)
        report(self.hub, "desk", claim=True, order=self.order)
        waiter.join(2)
        self.assertFalse(waiter.is_alive())
        self.assertGreater(got["rev"], rev)


class Playlists(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.hub = Hub(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def test_make_edit_and_delete(self):
        made = self.hub.put_playlist(None, {"name": "Road", "tracks": ["1/a.flac", "1/a.flac", "1/b.flac"]})["playlist"]
        self.assertEqual(made["tracks"], ["1/a.flac", "1/b.flac"])
        self.hub.put_playlist(made["id"], {"add": ["2/x.mp3"], "remove": ["1/a.flac"]})
        self.assertEqual(self.hub.public()["playlists"][0]["tracks"], ["1/b.flac", "2/x.mp3"])
        self.hub.set_slots({"2": made["id"]})
        self.assertEqual(self.hub.public()["slots"]["2"], made["id"])
        self.assertTrue(self.hub.delete_playlist(made["id"])["ok"])
        self.assertNotIn("2", self.hub.public()["slots"])

    def test_folders_cannot_be_edited(self):
        self.assertFalse(self.hub.put_playlist("f:1", {"tracks": []})["ok"])

    def test_modes(self):
        self.assertTrue(self.hub.set_mode({"playlist": "f:Album", "mode": "order"})["ok"])
        self.assertEqual(self.hub.session("f:Album")["mode"], "order")
        self.hub.set_mode({"playlist": "f:Album", "mode": "shuffle"})
        self.assertEqual(self.hub.public()["modes"], {})
        self.assertFalse(self.hub.set_mode({"playlist": "f:Album", "mode": "sideways"})["ok"])


class MoveTracks(unittest.TestCase):
    def setUp(self):
        import os
        from doppler.library import Library
        self.dir = tempfile.TemporaryDirectory()
        self.music = os.path.join(self.dir.name, "music")
        for folder in ("1", "2"):
            os.makedirs(os.path.join(self.music, folder))
        for track in ("1/a.mp3", "2/x.mp3"):
            with open(os.path.join(self.music, track), "wb") as handle:
                handle.write(track.encode())
        self.library = Library(self.music, os.path.join(self.dir.name, "cache"))
        self.library.scan(force=True)
        self.hub = Hub(os.path.join(self.dir.name, "data"), self.library)

    def tearDown(self):
        self.dir.cleanup()

    def test_moving_a_song_puts_it_in_a_folder_and_keeps_its_history(self):
        import os
        made = self.hub.put_playlist(None, {"name": "Mix", "tracks": ["2/x.mp3"]})["playlist"]
        report(self.hub, "phone", "f:2", claim=True, order=["2/x.mp3"])
        self.hub.add_plays({"source": "phone", "plays": {"2/x.mp3": [3, 100]},
                            "listened": {"2026-11": {"2/x.mp3": [120, 1]}}})
        reply = self.hub.move_tracks({"folder": "1", "tracks": ["2/x.mp3"]})
        self.assertEqual(reply, {"ok": True, "moved": {"2/x.mp3": "1/x.mp3"}})
        self.assertFalse(os.path.exists(os.path.join(self.music, "2/x.mp3")))
        self.assertTrue(os.path.exists(os.path.join(self.music, "1/x.mp3")))
        self.assertEqual(self.hub.state["playlists"][made["id"]]["tracks"], ["1/x.mp3"])
        self.assertEqual(self.hub.state["sessions"]["f:2"]["order"], ["1/x.mp3"])
        self.assertEqual(self.hub.state["plays"]["phone"], {"1/x.mp3": [3, 100]})
        self.assertEqual(self.hub.listening["phone"]["2026-11"], {"1/x.mp3": [120, 1]})
        self.assertIn("1/x.mp3", self.library.ids())
        self.assertEqual(self.hub.public()["renamed"], {"2/x.mp3": "1/x.mp3"})

    def test_late_reports_and_counts_follow_the_new_path_without_double_counting(self):
        made = self.hub.put_playlist(None, {"name": "Mix", "tracks": ["2/x.mp3"]})["playlist"]
        report(self.hub, "phone", "f:2", claim=True, order=["2/x.mp3"])
        self.hub.add_plays({"source": "phone", "plays": {"2/x.mp3": [3, 100]},
                            "listened": {"2026-11": {"2/x.mp3": [120, 1]}}})
        self.hub.move_tracks({"folder": "1", "tracks": ["2/x.mp3"]})
        reply = report(self.hub, "phone", "f:2", order=["2/x.mp3"], orderHash="stale")
        self.assertTrue(reply["ok"])
        self.assertEqual(self.hub.state["sessions"]["f:2"]["order"], ["1/x.mp3"])
        self.hub.add_plays({"source": "phone", "plays": {"2/x.mp3": [4, 110]},
                            "listened": {"2026-11": {"2/x.mp3": [150, 1]}}})
        self.assertEqual(self.hub.state["plays"]["phone"], {"1/x.mp3": [4, 110]})
        self.assertEqual(self.hub.listening["phone"]["2026-11"], {"1/x.mp3": [150.0, 1]})
        self.assertEqual(self.hub.state["playlists"][made["id"]]["tracks"], ["1/x.mp3"])
        self.hub.put_playlist(made["id"], {"add": ["2/x.mp3"]})
        self.assertEqual(self.hub.state["playlists"][made["id"]]["tracks"], ["1/x.mp3"])
        other = self.hub.put_playlist(None, {"name": "Other", "tracks": ["2/x.mp3"]})["playlist"]
        self.assertEqual(other["tracks"], ["1/x.mp3"])
        self.hub.put_playlist(other["id"], {"remove": ["2/x.mp3"]})
        self.assertEqual(self.hub.state["playlists"][other["id"]]["tracks"], [])

    def test_a_second_move_collapses_aliases_and_an_old_path_can_be_reused(self):
        import os
        with open(os.path.join(self.music, "2/keep.mp3"), "wb") as handle:
            handle.write(b"keep folder 2")
        self.library.scan(force=True)
        self.hub.move_tracks({"folder": "1", "tracks": ["2/x.mp3"]})
        self.hub.move_tracks({"folder": "2", "tracks": ["1/x.mp3"]})
        self.assertEqual(self.hub.public()["renamed"], {"1/x.mp3": "2/x.mp3"})
        self.hub.move_tracks({"folder": "1", "tracks": ["2/x.mp3"]})
        with open(os.path.join(self.music, "2/x.mp3"), "wb") as handle:
            handle.write(b"different song")
        self.library.scan(force=True)
        self.hub.library_changed()
        self.assertEqual(self.hub.public()["renamed"], {})

    def test_the_move_scan_retires_an_alias_when_its_old_path_is_reused(self):
        from unittest import mock
        import doppler.library
        real_walk = doppler.library.walk
        def reuse_old_path(root):
            with open(os.path.join(self.music, "2/x.mp3"), "wb") as handle:
                handle.write(b"a different song now has this path")
            return real_walk(root)
        with mock.patch("doppler.library.walk", side_effect=reuse_old_path):
            reply = self.hub.move_tracks({"folder": "1", "tracks": ["2/x.mp3"]})
        self.assertTrue(reply["ok"])
        self.assertEqual(set(self.library.ids()), {"1/a.mp3", "1/x.mp3", "2/x.mp3"})
        self.assertEqual(self.hub.public()["renamed"], {})

    def test_a_background_scan_cannot_publish_before_a_move_or_erase_its_alias(self):
        from unittest import mock
        import doppler.library
        with open(os.path.join(self.music, "2/later.mp3"), "wb") as handle:
            handle.write(b"make the background scan different")
        entered, release = threading.Event(), threading.Event()
        file_moved, move_done = threading.Event(), threading.Event()
        real_walk = doppler.library.walk
        real_move = self.hub._move_file
        real_lock = self.library.scan_lock
        class ReleaseScanForMove:
            def acquire(self, blocking=True):
                return real_lock.acquire(blocking=blocking)
            def release(self):
                real_lock.release()
            def __enter__(self):
                if threading.current_thread() is move:
                    release.set()
                real_lock.acquire()
                return self
            def __exit__(self, *args):
                real_lock.release()
        def snapshot_before_move(root):
            found = real_walk(root)
            entered.set()
            self.assertTrue(release.wait(5))
            return found
        def moved(source, dest):
            real_move(source, dest)
            file_moved.set()
        def background_scan():
            if self.library.scan(force=True):
                self.assertTrue(move_done.wait(5))
                self.hub.library_changed()
        def move_track():
            try:
                self.hub.move_tracks({"folder": "1", "tracks": ["2/x.mp3"]})
            finally:
                move_done.set()
        move = threading.Thread(target=move_track)
        with mock.patch("doppler.library.walk", side_effect=snapshot_before_move), \
                mock.patch.object(self.hub, "_move_file", side_effect=moved), \
                mock.patch.object(self.library, "scan_lock", ReleaseScanForMove()):
            background = threading.Thread(target=background_scan)
            background.start()
            self.assertTrue(entered.wait(2))
            move.start()
            self.assertTrue(file_moved.wait(2))
            release.set()
            background.join(5)
            move.join(5)
        self.assertFalse(background.is_alive())
        self.assertFalse(move.is_alive())
        self.assertTrue(move_done.is_set())
        self.assertEqual(set(self.library.ids()), {"1/a.mp3", "1/x.mp3", "2/later.mp3"})
        self.assertEqual(self.hub.public()["renamed"], {"2/x.mp3": "1/x.mp3"})

    def test_a_scan_starting_during_the_file_moves_cannot_publish_its_snapshot(self):
        from unittest import mock
        import doppler.library
        with open(os.path.join(self.music, "2/later.mp3"), "wb") as handle:
            handle.write(b"make the intermediate scan different")
        move_entered, finish_move = threading.Event(), threading.Event()
        background_attempt, scan_walked = threading.Event(), threading.Event()
        release_scan, move_scan_started = threading.Event(), threading.Event()
        move_holds_lock = threading.Event()
        real_walk = doppler.library.walk
        real_move = self.hub._move_file
        real_scan = self.library.scan
        real_lock = self.library.scan_lock
        published = []
        class ObservedLock:
            def acquire(self, blocking=True):
                return real_lock.acquire(blocking=blocking)
            def release(self):
                real_lock.release()
            def __enter__(self):
                real_lock.acquire()
                if threading.current_thread() is move:
                    move_holds_lock.set()
                return self
            def __exit__(self, *args):
                real_lock.release()
        def moving(source, dest):
            move_entered.set()
            if not finish_move.wait(5):
                raise RuntimeError("timed out waiting to finish the move")
            real_move(source, dest)
        def walk_during_move(root):
            found = real_walk(root)
            scan_walked.set()
            if not release_scan.wait(5):
                raise RuntimeError("timed out waiting to finish the scan")
            return found
        def scanning(force=False):
            if threading.current_thread() is background:
                background_attempt.set()
            if threading.current_thread() is move:
                move_scan_started.set()
            return real_scan(force=force)
        def background_scan():
            if self.library.scan(force=True):
                published.append(set(self.library.ids()))
        def move_track():
            self.hub.move_tracks({"folder": "1", "tracks": ["2/x.mp3"]})
        move = threading.Thread(target=move_track)
        background = threading.Thread(target=background_scan)
        with mock.patch("doppler.library.walk", side_effect=walk_during_move), \
                mock.patch.object(self.hub, "_move_file", side_effect=moving), \
                mock.patch.object(self.library, "scan", side_effect=scanning), \
                mock.patch.object(self.library, "scan_lock", ObservedLock()):
            move.start()
            self.assertTrue(move_entered.wait(2), "the first invalidation precedes this point")
            background.start()
            self.assertTrue(background_attempt.wait(2))
            if move_holds_lock.is_set():
                finish_move.set()
                release_scan.set()
            else:
                self.assertTrue(scan_walked.wait(2), "the scan started while the file move was blocked")
                finish_move.set()
                self.assertTrue(move_scan_started.wait(2), "the move finished changing files")
                release_scan.set()
            background.join(5)
            move.join(5)
        self.assertFalse(background.is_alive())
        self.assertFalse(move.is_alive())
        self.assertEqual(published, [], "a scan that walked during the move published an intermediate snapshot")
        self.assertEqual(set(self.library.ids()), {"1/a.mp3", "1/x.mp3", "2/later.mp3"})
        self.assertEqual(self.hub.public()["renamed"], {"2/x.mp3": "1/x.mp3"})

    def test_no_scan_publishes_between_two_files_of_one_move(self):
        from unittest import mock
        import doppler.library
        with open(os.path.join(self.music, "2/y.mp3"), "wb") as handle:
            handle.write(b"the second file")
        self.library.scan(force=True)
        second_entered, finish_second = threading.Event(), threading.Event()
        background_attempt, scan_walked = threading.Event(), threading.Event()
        release_scan, background_done = threading.Event(), threading.Event()
        move_holds_lock = threading.Event()
        real_walk = doppler.library.walk
        real_move = self.hub._move_file
        real_scan = self.library.scan
        real_lock = self.library.scan_lock
        published = []
        class ObservedLock:
            def acquire(self, blocking=True):
                return real_lock.acquire(blocking=blocking)
            def release(self):
                real_lock.release()
            def __enter__(self):
                real_lock.acquire()
                if threading.current_thread() is move:
                    move_holds_lock.set()
                return self
            def __exit__(self, *args):
                real_lock.release()
        def moving(source, dest):
            if source.endswith("/x.mp3"):
                real_move(source, dest)
                return
            second_entered.set()
            if not finish_second.wait(5):
                raise RuntimeError("timed out waiting to move the second file")
            real_move(source, dest)
        def walk_during_move(root):
            found = real_walk(root)
            if threading.current_thread() is background:
                scan_walked.set()
                if not release_scan.wait(5):
                    raise RuntimeError("timed out waiting to publish the scan")
            return found
        def scanning(force=False):
            if threading.current_thread() is background:
                background_attempt.set()
            return real_scan(force=force)
        def background_scan():
            try:
                if self.library.scan(force=True):
                    published.append(set(self.library.ids()))
            finally:
                background_done.set()
        def move_track():
            self.hub.move_tracks({"folder": "1", "tracks": ["2/x.mp3", "2/y.mp3"]})
        move = threading.Thread(target=move_track)
        background = threading.Thread(target=background_scan)
        with mock.patch("doppler.library.walk", side_effect=walk_during_move), \
                mock.patch.object(self.hub, "_move_file", side_effect=moving), \
                mock.patch.object(self.library, "scan", side_effect=scanning), \
                mock.patch.object(self.library, "scan_lock", ObservedLock()):
            move.start()
            self.assertTrue(second_entered.wait(2), "the first file moved and the second is blocked")
            background.start()
            self.assertTrue(background_attempt.wait(2))
            if move_holds_lock.is_set():
                finish_second.set()
                release_scan.set()
            else:
                self.assertTrue(scan_walked.wait(2), "the scan captured the intermediate library")
                release_scan.set()
                self.assertTrue(background_done.wait(2), "the intermediate scan published")
                finish_second.set()
            background.join(5)
            move.join(5)
        self.assertFalse(background.is_alive())
        self.assertFalse(move.is_alive())
        self.assertEqual(published, [], "a scan published between the two file moves")
        self.assertEqual(set(self.library.ids()), {"1/a.mp3", "1/x.mp3", "1/y.mp3"})
        self.assertEqual(self.hub.public()["renamed"], {"2/x.mp3": "1/x.mp3", "2/y.mp3": "1/y.mp3"})

    def test_moving_never_overwrites_or_leaves_the_library(self):
        import os
        with open(os.path.join(self.music, "1/x.mp3"), "wb") as handle:
            handle.write(b"already here")
        reply = self.hub.move_tracks({"folder": "1", "tracks": ["2/x.mp3"]})
        self.assertFalse(reply["ok"])
        with open(os.path.join(self.music, "1/x.mp3"), "rb") as handle:
            self.assertEqual(handle.read(), b"already here")
        self.assertTrue(os.path.exists(os.path.join(self.music, "2/x.mp3")))
        self.assertFalse(self.hub.move_tracks({"folder": "../", "tracks": ["2/x.mp3"]})["ok"])
        self.assertFalse(self.hub.move_tracks({"folder": "1", "tracks": ["2/./x.mp3"]})["ok"])

    def test_cross_filesystem_moves_copy_exclusively_and_clean_up_failures(self):
        import errno
        import os
        from unittest import mock
        with mock.patch("doppler.hub.os.link", side_effect=OSError(errno.EXDEV, "different mount")):
            reply = self.hub.move_tracks({"folder": "1", "tracks": ["2/x.mp3"]})
        self.assertTrue(reply["ok"])
        with open(os.path.join(self.music, "1/x.mp3"), "rb") as handle:
            self.assertEqual(handle.read(), b"2/x.mp3")
        with open(os.path.join(self.music, "2/y.mp3"), "wb") as handle:
            handle.write(b"do not lose this")
        self.library.scan(force=True)
        with mock.patch("doppler.hub.os.link", side_effect=OSError(errno.EXDEV, "different mount")), \
                mock.patch("doppler.hub.shutil.copyfileobj", side_effect=OSError("disk full")):
            reply = self.hub.move_tracks({"folder": "1", "tracks": ["2/y.mp3"]})
        self.assertFalse(reply["ok"])
        self.assertTrue(os.path.exists(os.path.join(self.music, "2/y.mp3")))
        self.assertFalse(os.path.exists(os.path.join(self.music, "1/y.mp3")))

    def test_two_racing_moves_cannot_replace_each_other(self):
        import os
        os.makedirs(os.path.join(self.music, "3"))
        for folder in ("2", "3"):
            with open(os.path.join(self.music, folder, "same.mp3"), "wb") as handle:
                handle.write(folder.encode())
        self.library.scan(force=True)
        start = threading.Barrier(3)
        def move(folder):
            start.wait()
            return self.hub.move_tracks({"folder": "1", "tracks": [f"{folder}/same.mp3"]})
        results = []
        lock = threading.Lock()
        def collect(folder):
            result = move(folder)
            with lock:
                results.append(result)
        threads = [threading.Thread(target=collect, args=(folder,)) for folder in ("2", "3")]
        for thread in threads:
            thread.start()
        start.wait()
        for thread in threads:
            thread.join(5)
        self.assertEqual(sorted(r["ok"] for r in results), [False, True])
        with open(os.path.join(self.music, "1/same.mp3"), "rb") as handle:
            self.assertIn(handle.read(), (b"2", b"3"))
        remaining = [folder for folder in ("2", "3") if os.path.exists(os.path.join(self.music, folder, "same.mp3"))]
        self.assertEqual(len(remaining), 1)


class DeleteTracks(unittest.TestCase):
    def setUp(self):
        import os
        from doppler.library import Library
        self.dir = tempfile.TemporaryDirectory()
        self.music = os.path.join(self.dir.name, "music")
        os.makedirs(os.path.join(self.music, "1"))
        for name in ("a.mp3", "b.mp3"):
            open(os.path.join(self.music, "1", name), "wb").close()
        self.library = Library(self.music, os.path.join(self.dir.name, "cache"))
        self.library.scan(force=True)
        self.hub = Hub(os.path.join(self.dir.name, "data"), self.library)
        self.hub.use_gio = False

    def tearDown(self):
        self.dir.cleanup()

    def test_a_deleted_song_goes_to_the_trash_and_out_of_playlists(self):
        import os
        made = self.hub.put_playlist(None, {"name": "Mix", "tracks": ["1/a.mp3", "1/b.mp3"]})["playlist"]
        rev, lib = self.hub.public()["rev"], self.library.rev
        reply = self.hub.delete_tracks({"tracks": ["1/a.mp3"]})
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["deleted"], ["1/a.mp3"])
        self.assertFalse(os.path.exists(os.path.join(self.music, "1", "a.mp3")))
        trashed = [f for _, _, files in os.walk(self.hub.trash_dir) for f in files]
        self.assertEqual(trashed, ["a.mp3"])
        self.assertEqual(self.library.ids(), ["1/b.mp3"])
        self.assertNotEqual(self.library.rev, lib, "devices must fetch the library again")
        self.assertGreater(self.hub.public()["rev"], rev)
        self.assertEqual(self.hub.state["playlists"][made["id"]]["tracks"], ["1/b.mp3"])

    def test_two_songs_with_the_same_file_name_both_keep_their_copy_in_the_trash(self):
        import os
        os.makedirs(os.path.join(self.music, "2"))
        with open(os.path.join(self.music, "2", "a.mp3"), "wb") as handle:
            handle.write(b"two")
        self.library.scan(force=True)
        self.assertTrue(self.hub.delete_tracks({"tracks": ["1/a.mp3", "2/a.mp3"]})["ok"])
        sizes = sorted(os.path.getsize(os.path.join(base, f)) for base, _, files in os.walk(self.hub.trash_dir) for f in files)
        self.assertEqual(sizes, [0, 3])

    def test_only_songs_in_the_library(self):
        import os
        open(os.path.join(self.music, "1", "cover.jpg"), "wb").close()
        self.assertFalse(self.hub.delete_tracks({"tracks": ["1/cover.jpg", "1/./b.mp3"]})["ok"])
        self.assertTrue(os.path.exists(os.path.join(self.music, "1", "cover.jpg")))
        self.assertTrue(os.path.exists(os.path.join(self.music, "1", "b.mp3")))

    def test_nothing_outside_the_library(self):
        import os
        outside = os.path.join(self.dir.name, "secret.mp3")
        open(outside, "wb").close()
        self.assertFalse(self.hub.delete_tracks({"tracks": ["../secret.mp3"]})["ok"])
        self.assertTrue(os.path.exists(outside))
        self.assertFalse(self.hub.delete_tracks({"tracks": []})["ok"])


class Plays(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.hub = Hub(self.dir.name, clock=Clock())

    def tearDown(self):
        self.dir.cleanup()

    def test_counts_from_every_device_add_up(self):
        reply = self.hub.add_plays({"source": "desk-1", "plays": {"1/a.flac": [2, 100.0]}})
        self.assertEqual(reply["plays"], {"1/a.flac": [2, 100.0]})
        self.hub.add_plays({"source": "phone-1", "plays": {"1/a.flac": [1, 200.0]}})
        self.assertEqual(self.hub.plays(), {"1/a.flac": [3, 200.0]})

    def test_a_resent_or_late_report_counts_once(self):
        self.hub.add_plays({"source": "desk-1", "plays": {"1/a.flac": [2, 100.0]}})
        rev = self.hub.public()["playsRev"]
        self.hub.add_plays({"source": "desk-1", "plays": {"1/a.flac": [2, 100.0]}})
        self.hub.add_plays({"source": "desk-1", "plays": {"1/a.flac": [1, 50.0]}})
        self.assertEqual(self.hub.plays(), {"1/a.flac": [2, 100.0]})
        self.assertEqual(self.hub.public()["playsRev"], rev)

    def test_counts_survive_a_restart(self):
        self.hub.add_plays({"source": "desk-1", "plays": {"1/a.flac": [2, 100.0]}})
        self.assertEqual(Hub(self.dir.name, clock=Clock()).plays(), {"1/a.flac": [2, 100.0]})

    def test_needs_a_source(self):
        self.assertFalse(self.hub.add_plays({"plays": {}})["ok"])

    def test_listening_time_adds_up_and_survives_a_restart(self):
        rev = self.hub.public()["playsRev"]
        self.assertTrue(self.hub.add_plays({"source": "desk-1", "listened": {"2026-11": {"1/a.flac": [120.0, 1]}}})["ok"])
        self.assertEqual(self.hub.public()["playsRev"], rev, "time alone wakes nobody")
        self.hub.add_plays({"source": "phone-1", "plays": {}, "listened": {"2026-11": {"1/a.flac": [60.0, 0]}}})
        self.hub.add_plays({"source": "desk-1", "listened": {"2026-11": {"1/a.flac": [100.0, 1]}}})
        self.assertEqual(self.hub.listening_months()[0]["seconds"], 180)
        self.hub.flush()
        self.assertEqual(Hub(self.dir.name, clock=Clock()).listening_months()[0]["seconds"], 180)
        self.assertEqual(self.hub.year_in_music(2026)["seconds"], 180)
        self.assertEqual(self.hub.year_in_music(2025)["seconds"], 0)


class ApiSecurity(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.hub = Hub(self.dir.name)
        self.server = make_server(self.hub, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.dir.cleanup()

    def request(self, method, path, body=None, headers=None):
        headers = dict(headers or {})
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            headers.setdefault("Content-Type", "application/json")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        out = (response.status, {k.lower(): v for k, v in response.getheaders()},
               json.loads(raw) if raw else None)
        connection.close()
        return out

    def test_cross_origin_writes_are_rejected_without_cors_preflight(self):
        status, headers, _ = self.request("POST", "/api/playlists", {"name": "CSRF"},
                                          {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.hub.state["playlists"], {})
        self.assertNotIn("access-control-allow-origin", headers)
        status, headers, _ = self.request("OPTIONS", "/api/tracks/delete", headers={
            "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
        self.assertEqual(status, 204)
        self.assertNotIn("access-control-allow-origin", headers)
        self.assertNotIn("access-control-allow-methods", headers)
        self.assertNotIn("access-control-allow-headers", headers)

    def test_native_and_same_origin_writes_still_work(self):
        status, _, made = self.request("POST", "/api/playlists", {"name": "Native"})
        self.assertEqual(status, 200)
        playlist = made["playlist"]["id"]
        origin = f"http://127.0.0.1:{self.port}"
        status, _, _ = self.request("PUT", f"/api/playlists/{playlist}", {"name": "Same origin"},
                                    {"Origin": origin})
        self.assertEqual(status, 200)
        status, _, _ = self.request("DELETE", f"/api/playlists/{playlist}", headers={"Origin": origin})
        self.assertEqual(status, 200)
        self.assertEqual(self.hub.state["playlists"], {})

    def test_https_same_origin_writes_work_through_a_proxy(self):
        status, _, made = self.request("POST", "/api/playlists", {"name": "Native"})
        self.assertEqual(status, 200)
        playlist = made["playlist"]["id"]
        host = "music.tail1234.ts.net"
        status, _, _ = self.request("PUT", f"/api/playlists/{playlist}", {"name": "HTTPS"},
                                    {"Origin": f"https://{host}", "Host": host})
        self.assertEqual(status, 200)
        self.assertEqual(self.hub.state["playlists"][playlist]["name"], "HTTPS")

    def test_body_bearing_writes_require_json(self):
        body = json.dumps({"name": "Not JSON media type"}).encode()
        status, _, _ = self.request("POST", "/api/playlists", body, {"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        self.assertEqual(self.hub.state["playlists"], {})
        status, _, _ = self.request("POST", "/api/playlists", body)
        self.assertEqual(status, 415)
        self.assertEqual(self.hub.state["playlists"], {})
        status, _, _ = self.request("POST", "/api/playlists", body,
                                    {"Content-Type": "application/json; charset=utf-8"})
        self.assertEqual(status, 200)


class Shutdown(unittest.TestCase):
    def test_sigterm_flushes_deferred_session_and_listening_state(self):
        with tempfile.TemporaryDirectory() as d:
            music = os.path.join(d, "music")
            os.makedirs(music)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = dict(os.environ, XDG_DATA_HOME=os.path.join(d, "data"), XDG_CACHE_HOME=os.path.join(d, "cache"))
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            process = subprocess.Popen([sys.executable, os.path.join(root, "bin", "doppler"), "serve", music,
                                        "--host", "127.0.0.1", "--port", str(port)],
                                       cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            def request(path, body=None):
                data = json.dumps(body).encode() if body is not None else None
                headers = {"Content-Type": "application/json"} if data is not None else {}
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                connection.request("POST" if data is not None else "GET", path, body=data, headers=headers)
                response = connection.getresponse()
                payload = json.loads(response.read())
                connection.close()
                return payload
            out, err = "", ""
            try:
                deadline = time.monotonic() + 5
                while True:
                    if process.poll() is not None:
                        break
                    try:
                        request("/api/state")
                        break
                    except (OSError, http.client.HTTPException):
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.05)
                session = {"device": "desk", "playlist": "f:1", "order": ["1/a.mp3"], "index": 0,
                           "position": 1.0, "playing": True, "claim": True}
                request("/api/session", session)
                session.update(position=42.0, claim=False)
                request("/api/session", session)
                request("/api/plays", {"source": "desk-1", "plays": {},
                                       "listened": {"2026-12": {"1/a.mp3": [1.0, 0]}}})
                request("/api/plays", {"source": "desk-1", "plays": {},
                                       "listened": {"2026-12": {"1/a.mp3": [42.0, 1]}}})
                data_dir = os.path.join(d, "data", "doppler")
                with open(os.path.join(data_dir, "hub.json")) as handle:
                    before = json.load(handle)["sessions"]["f:1"]["position"]
                with open(os.path.join(data_dir, "listening.json")) as handle:
                    listening_before = json.load(handle)["desk-1"]["2026-12"]["1/a.mp3"]
                process.send_signal(signal.SIGTERM)
                out, err = process.communicate(timeout=10)
            finally:
                if process.poll() is None:
                    process.kill()
                    out, err = process.communicate(timeout=5)
            self.assertEqual(before, 1.0, "the new position was deferred before shutdown")
            self.assertEqual(listening_before, [1.0, 0], "the new listening totals were deferred before shutdown")
            with open(os.path.join(data_dir, "hub.json")) as handle:
                saved = json.load(handle)
            self.assertEqual(saved["sessions"]["f:1"]["position"], 42.0)
            with open(os.path.join(data_dir, "listening.json")) as handle:
                listened = json.load(handle)
            self.assertEqual(listened["desk-1"]["2026-12"]["1/a.mp3"], [42.0, 1])
            self.assertEqual(process.returncode, 0, f"stdout: {out}\nstderr: {err}")


if __name__ == "__main__":
    unittest.main()
