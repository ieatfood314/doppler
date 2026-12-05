import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

from doppler.player import Api, Player, ThreadingHTTPServer, load_config


class Counting(unittest.TestCase):
    """mpv never starts here: position() falls back to the spot being headed for."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        config = {"hub": "", "device": "desk", "root": "", "eq": {}, "port": 0}
        self.player = Player(config, self.dir.name + "/state", self.dir.name + "/run")
        p = self.player
        p.library = {t: {"id": t, "title": t, "duration": 200} for t in ("1/a.flac", "1/b.flac")}
        p.current, p.order, p.index, p.playing, p.listen = "f:1", ["1/a.flac", "1/b.flac"], 0, True, 1

    def tearDown(self):
        self.dir.cleanup()

    def plays(self, track="1/a.flac"):
        return self.player._plays_of(track)[0]

    def test_a_play_counts_after_half_the_track_once_per_listen(self):
        p = self.player
        p.target = 99.0
        p._check_play()
        self.assertEqual(self.plays(), 0)
        p.target = 100.0
        p._check_play()
        p._check_play()
        self.assertEqual(self.plays(), 1)
        p.listen += 1  # played again from the top
        p._check_play()
        self.assertEqual(self.plays(), 2)

    def test_time_heard_goes_to_the_track_that_was_sounding(self):
        import time
        from unittest import mock
        p = self.player
        month = time.strftime("%Y-%m")
        clock = [1000.0]
        with mock.patch("doppler.player.time.monotonic", lambda: clock[0]):
            p.core_idle = False
            p._tally()
            clock[0] += 30
            p._tally()
            p.index = 1  # moved on
            clock[0] += 5
            p._tally()
            p.core_idle = True  # buffering
            p._tally()
            clock[0] += 50
            p._tally()
        self.assertEqual(p.listened[month], {"1/a.flac": [35.0, 0]})
        p.target = 150.0
        p._check_play()
        self.assertEqual(p.listened[month]["1/b.flac"], [0.0, 1])
        months = p._listening_named(None)["months"]
        self.assertEqual(months[0]["top"][0]["id"], "1/a.flac")
        self.assertEqual(months[0]["top"][0]["seconds"], 35)

    def test_old_months_not_yet_sent_survive_a_restart(self):
        p = self.player
        p.listened = {"2020-01": {"1/a.flac": [90.0, 1]}}
        p._save()
        config = dict(p.config, hub="http://127.0.0.1:9")
        again = Player(config, self.dir.name + "/state", self.dir.name + "/run")
        self.assertEqual(again.listened, {"2020-01": {"1/a.flac": [90.0, 1]}})
        self.assertEqual(again._listened_out, {"2020-01": {"1/a.flac": [90.0, 1]}})

    def test_recent_is_newest_first_and_skips_unplayed(self):
        p = self.player
        p.library["1/c.flac"] = {"id": "1/c.flac", "title": "c", "duration": 200}
        p.hub_plays = {"1/a.flac": [3, 100.0], "1/b.flac": [1, 300.0]}
        self.assertEqual([t["id"] for t in p.recent_view()], ["1/b.flac", "1/a.flac"])
        self.assertEqual(p.recent_view()[1]["plays"], 3)

    def test_up_next_wraps_round_from_the_current_song(self):
        p = self.player
        p.order, p.index = ["1/a.flac", "1/b.flac", "1/c.flac"], 1
        self.assertEqual(p.up_next("f:1"), ["1/b.flac", "1/c.flac", "1/a.flac"])
        p.sessions["f:2"] = {"order": ["2/a.flac", "2/b.flac"], "index": 1}
        self.assertEqual(p.up_next("f:2"), ["2/b.flac", "2/a.flac"])
        self.assertIsNone(p.up_next("f:missing"))

    def test_playing_to_the_end_counts_even_if_never_checked_midway(self):
        self.player.target = 0.0
        self.player._check_play(ended=True)
        self.assertEqual(self.plays(), 1)

    def test_counts_are_kept_across_restarts_and_shown_with_the_tracks(self):
        self.player.target = 150.0
        self.player._check_play()
        again = Player(self.player.config, self.dir.name + "/state", self.dir.name + "/run")
        self.assertEqual(again.plays["1/a.flac"][0], 1)
        self.assertEqual(again.source, self.player.source)
        again.library = self.player.library
        views = {v["id"]: v for v in again.tracks_view("f:1")}
        self.assertEqual((views["1/a.flac"]["plays"], views["1/b.flac"]["plays"]), (1, 0))

    def test_saved_queue_and_unsent_history_follow_a_folder_move(self):
        from doppler import core
        p = self.player
        p.sessions["f:1"] = {"order": p.order, "index": 0, "position": 20.0}
        p.plays = {"1/a.flac": [3, 100.0]}
        p.listened = {"2026-11": {"1/a.flac": [90.0, 1]}}
        p.hub_state = {"renamed": {"1/a.flac": "2/a.flac"}}
        p._save()
        again = Player(p.config, self.dir.name + "/state", self.dir.name + "/run")
        self.assertEqual(again.order, ["2/a.flac", "1/b.flac"])
        self.assertEqual(again.sessions["f:1"]["orderHash"], core.order_hash(again.order))
        self.assertEqual(again.plays, {"2/a.flac": [3, 100.0]})
        self.assertEqual(again._plays_out, again.plays)
        self.assertEqual(again.listened, {"2026-11": {"2/a.flac": [90.0, 1]}})
        self.assertEqual(again._listened_out, again.listened)


class Connect(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.dir.name + "/config"})
        self.env.start()
        config = {"hub": "", "device": "mars", "root": "/music", "eq": {"f:1": "rock"}, "port": 4636}
        self.player = Player(config, self.dir.name + "/state", self.dir.name + "/run")
        self.player._start_hub = mock.Mock()

    def tearDown(self):
        self.env.stop()
        self.dir.cleanup()

    def test_connect_saves_and_applies_the_hub_without_a_restart(self):
        p = self.player
        reply = p.connect(" https://hub.example/ ")
        self.assertEqual(reply, {"ok": True, "hub": "https://hub.example", "device": "mars"})
        self.assertEqual(p.hub.base, "https://hub.example")
        self.assertEqual(p.view()["hub"], {"url": "https://hub.example", "online": False})
        p._start_hub.assert_called_once_with()
        saved = load_config()
        self.assertEqual(saved["hub"], "https://hub.example")
        self.assertEqual((saved["root"], saved["eq"], saved["port"]), ("/music", {"f:1": "rock"}, 4636))

    def test_a_bad_address_does_not_replace_the_saved_hub(self):
        p = self.player
        reply = p.connect("hub.example")
        self.assertFalse(reply["ok"])
        self.assertEqual(p.hub.base, "")
        self.assertEqual(load_config()["hub"], "")
        p._start_hub.assert_not_called()

    def test_a_new_hub_forces_a_library_refresh(self):
        p = self.player
        p.library_rev = "old-rev"
        p.hub_state = {"slots": {"1": "f:old"}}
        p.hub_online = True
        p.connect("https://new.example")
        self.assertEqual(p.library_rev, "")
        self.assertIsNone(p.hub_state)
        self.assertFalse(p.hub_online)

    def test_the_sender_is_not_duplicated_when_a_hub_changes(self):
        p = self.player
        p._start_hub = Player._start_hub.__get__(p)
        with mock.patch("doppler.player.threading.Thread") as thread:
            thread.return_value.start = mock.Mock()
            p._start_hub()
            p._start_hub()
        targets = [call.kwargs["target"] for call in thread.call_args_list]
        self.assertEqual(targets.count(p._sender), 1)
        self.assertEqual(targets.count(p._watcher), 2)


class Outbox(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        config = {"hub": "http://hub.invalid", "device": "desk", "root": "", "eq": {}, "port": 0}
        self.player = Player(config, self.dir.name + "/state", self.dir.name + "/run")

    def tearDown(self):
        self.dir.cleanup()

    def test_unsent_reports_keep_their_order_and_claim_age_across_a_restart(self):
        p = self.player
        with mock.patch("doppler.player.time.monotonic", return_value=100.0), \
                mock.patch("doppler.player.time.time", return_value=1000.0):
            p.current, p.order, p.index, p.playing = "f:1", ["1/a.flac"], 0, True
            p._report(claim=True)
        with mock.patch("doppler.player.time.monotonic", return_value=110.0), \
                mock.patch("doppler.player.time.time", return_value=1010.0):
            p.current, p.order = "f:2", ["2/a.flac"]
            p._report()

        with mock.patch("doppler.player.time.monotonic", return_value=130.0), \
                mock.patch("doppler.player.time.time", return_value=1030.0):
            again = Player(p.config, self.dir.name + "/state", self.dir.name + "/run")
            self.assertEqual(list(again._outbox), ["f:1", "f:2"])
            first, second = again._outbox.values()
            self.assertTrue(first["claim"])
            self.assertFalse(second["claim"])
            self.assertAlmostEqual(130.0 - first["at"], 30.0)
            self.assertAlmostEqual(130.0 - second["at"], 20.0)
            self.assertIs(first["session"], again.sessions["f:1"])
            self.assertIs(second["session"], again.sessions["f:2"])
            del again._outbox["f:1"]  # the sender takes it before reporting the hub's acknowledgement
            again._on_reported("f:1", first["session"], {"ok": True})
            delivered = Player(p.config, self.dir.name + "/state", self.dir.name + "/run")
            self.assertEqual(list(delivered._outbox), ["f:2"])
            self.assertFalse(delivered.sessions["f:1"]["unsent"])

    def test_a_dequeued_report_stays_durable_until_its_acknowledgement(self):
        p = self.player
        with mock.patch("doppler.player.time.monotonic", return_value=100.0), \
                mock.patch("doppler.player.time.time", return_value=1000.0):
            p.current, p.order, p.index, p.playing = "f:1", ["1/a.flac"], 0, True
            p._report(claim=True)
            item = p._outbox.pop("f:1")  # the sender has taken it, but the hub has not answered
        with mock.patch("doppler.player.time.monotonic", return_value=110.0), \
                mock.patch("doppler.player.time.time", return_value=1010.0):
            p._save()  # an unrelated library or play-count save while the request is in flight

        with mock.patch("doppler.player.time.monotonic", return_value=130.0), \
                mock.patch("doppler.player.time.time", return_value=1030.0):
            again = Player(p.config, self.dir.name + "/state", self.dir.name + "/run")
            self.assertEqual(list(again._outbox), ["f:1"])
            restored = again._outbox["f:1"]
            self.assertTrue(restored["claim"])
            self.assertAlmostEqual(130.0 - restored["at"], 30.0)
            self.assertIs(restored["session"], again.sessions["f:1"])

        with mock.patch("doppler.player.time.monotonic", return_value=140.0), \
                mock.patch("doppler.player.time.time", return_value=1040.0):
            again._report()  # a newer position is queued while the restored request is still unanswered
            again._on_reported("f:1", restored["session"], {"ok": True})
            self.assertEqual(list(again._outbox), ["f:1"])
            newer = again._outbox["f:1"]
            self.assertIsNot(newer["session"], restored["session"])
            self.assertTrue(newer["claim"])
            self.assertAlmostEqual(140.0 - newer["at"], 40.0)

            again._outbox.pop("f:1")
            again._on_reported("f:1", newer["session"], {"ok": True})
            delivered = Player(p.config, self.dir.name + "/state", self.dir.name + "/run")
            self.assertEqual(delivered._outbox, {})

    def test_a_cancelled_in_flight_report_is_not_resurrected_by_a_failure(self):
        p = self.player
        p.current, p.order, p.index, p.playing = "f:1", ["1/a.flac"], 0, True
        p.mpv.set = mock.Mock()
        p._report(claim=True)
        entered, release = threading.Event(), threading.Event()

        def request(method, path, body):
            entered.set()
            release.wait(2)
            raise OSError("the hub went away")

        p.hub.request = mock.Mock(side_effect=request)
        threading.Thread(target=p._sender, daemon=True).start()
        self.assertTrue(entered.wait(1), "the sender did not dequeue the report")
        try:
            p._yield_to("phone")
        finally:
            release.set()
        kind, _ = p.events.get(timeout=1)  # wait until the sender has handled the OSError
        self.assertEqual(kind, "hub-offline")
        self.assertEqual(p._outbox, {})
        self.assertEqual(p._outbox_pending, {})
        p._save()  # crash after the failed request, before any acknowledgement
        again = Player(p.config, self.dir.name + "/state", self.dir.name + "/run")
        self.assertEqual(again._outbox, {})
        self.assertEqual(again._outbox_pending, {})
        self.assertFalse(again.sessions["f:1"]["unsent"])

    def test_a_failed_pending_report_requeues_the_same_durable_item(self):
        p = self.player
        p.current, p.order, p.index, p.playing = "f:1", ["1/a.flac"], 0, True
        p._report(claim=True)
        item = p._outbox_pending["f:1"]
        entered, release = threading.Event(), threading.Event()

        def request(method, path, body):
            entered.set()
            release.wait(2)
            raise OSError("the hub went away")

        p.hub.request = mock.Mock(side_effect=request)
        threading.Thread(target=p._sender, daemon=True).start()
        self.assertTrue(entered.wait(1))
        release.set()
        kind, _ = p.events.get(timeout=1)
        self.assertEqual(kind, "hub-offline")
        self.assertIs(p._outbox["f:1"], item)
        self.assertIs(p._outbox_pending["f:1"], item)
        p._save()
        again = Player(p.config, self.dir.name + "/state", self.dir.name + "/run")
        self.assertTrue(again._outbox["f:1"]["claim"])
        self.assertEqual(again._outbox["f:1"]["session"]["playlist"], "f:1")

    def test_a_listening_only_backlog_wakes_the_sender(self):
        p = self.player
        p.playing = False
        sent = threading.Event()

        def request(method, path, body):
            sent.set()
            return {"plays": {}}

        p.hub.request = mock.Mock(side_effect=request)
        threading.Thread(target=p._sender, daemon=True).start()
        p._credit("1/a.flac", seconds=5.0)
        self.assertTrue(sent.wait(1), "listening time alone did not wake the sender")
        body = p.hub.request.call_args.args[2]
        self.assertEqual(body["plays"], {})
        self.assertEqual(body["listened"], p.listened)

    def test_an_early_listening_backlog_goes_back_to_sleep(self):
        p = self.player
        p.playing = True
        p._listened_sent = 100.0
        p.hub.request = mock.Mock()
        waiting = threading.Event()
        original_wait = p._outbox_ready.wait

        def wait(timeout=None):
            waiting.set()
            return original_wait(timeout)

        p._outbox_ready.wait = wait
        with mock.patch("doppler.player.time.monotonic", return_value=100.0):
            threading.Thread(target=p._sender, daemon=True).start()
            self.assertTrue(waiting.wait(1))
            waiting.clear()
            p._credit("1/a.flac", seconds=5.0)
            self.assertTrue(waiting.wait(1), "the sender spun instead of waiting for the listening interval")
        p.hub.request.assert_not_called()


class LocalApi(unittest.TestCase):
    def setUp(self):
        self.player = mock.Mock()
        self.player.call.side_effect = lambda function, *args: function(*args)
        self.player.step.return_value = {"ok": True}
        self.player.hub.request.return_value = {"ok": True}
        handler = type("TestApi", (Api,), {"player": self.player})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def post(self, path, body, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        payload = body if isinstance(body, bytes) else json.dumps(body)
        connection.request("POST", path, payload, headers or {})
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()
        return response.status, data

    def test_a_cross_origin_form_cannot_forward_a_destructive_hub_write(self):
        body = {"method": "DELETE", "path": "/api/playlists/c:secret", "body": {}}
        status, _ = self.post("/hub", body, {"Origin": "https://evil.example", "Content-Type": "text/plain"})
        self.assertEqual(status, 403)
        self.player.hub.request.assert_not_called()

    def test_posts_require_json(self):
        status, _ = self.post("/next", {}, {"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        self.player.step.assert_not_called()

    def test_malformed_json_is_a_bad_request(self):
        status, _ = self.post("/next", b'{"', {"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.player.step.assert_not_called()

    def test_non_object_json_is_a_bad_request(self):
        for body in ([], "next", None, 1):
            with self.subTest(body=body):
                status, _ = self.post("/next", body, {"Content-Type": "application/json"})
                self.assertEqual(status, 400)
                self.player.step.assert_not_called()

    def test_a_rebound_host_cannot_write(self):
        status, _ = self.post("/next", {}, {"Host": "evil.example", "Content-Type": "application/json"})
        self.assertEqual(status, 403)
        self.player.step.assert_not_called()

    def test_a_native_json_hub_write_still_works(self):
        body = {"method": "PUT", "path": "/api/slots", "body": {"1": "f:1"}}
        status, reply = self.post("/hub", body, {"Content-Type": "application/json; charset=utf-8"})
        self.assertEqual((status, reply), (200, {"ok": True}))
        self.player.hub.request.assert_called_once_with("PUT", "/api/slots", {"1": "f:1"})

    def test_the_cli_still_uses_the_local_api(self):
        from doppler import cli
        with mock.patch("doppler.cli._port", return_value=self.server.server_port):
            self.assertEqual(cli._ask("/next", {}), {"ok": True})
        self.player.step.assert_called_once_with(1)

    def test_a_qml_style_get_with_a_loopback_hostname_still_works(self):
        self.player.view.return_value = {"ok": True}
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        connection.request("GET", "/state", headers={"Host": f"localhost:{self.server.server_port}"})
        response = connection.getresponse()
        self.assertEqual((response.status, json.loads(response.read())), (200, {"ok": True}))
        connection.close()


class PlayNext(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        config = {"hub": "", "device": "desk", "root": "", "eq": {}, "port": 0}
        self.player = Player(config, self.dir.name + "/state", self.dir.name + "/run")
        p = self.player
        p.current, p.order, p.index, p.playing = "f:1", ["a", "b", "c", "d"], 1, True
        p.target = 12.0
        p.mpv.alive = mock.Mock(return_value=True)
        p.mpv.get = mock.Mock(return_value=4)
        p.mpv.command = mock.Mock()
        self.report = p._report
        p._report = mock.Mock()

    def tearDown(self):
        self.dir.cleanup()

    def test_later_track_moves_next_without_moving_the_current_song(self):
        self.assertEqual(self.player.play_next("d"), {"ok": True})
        p = self.player
        self.assertEqual((p.order, p.index, p.target), (["a", "b", "d", "c"], 1, 12.0))
        p.mpv.command.assert_called_once_with("playlist-move", 3, 2)
        p._report.assert_called_once_with()
        self.assertEqual(p.up_next("f:1"), ["b", "d", "c", "a"])
        view = p.view()
        self.assertEqual((view["run"], view["playNext"]), (p.order, True))
        self.assertEqual(len(view["orderHash"]), 12)

    def test_earlier_track_moves_next_and_keeps_the_current_index_on_the_same_song(self):
        p = self.player
        p.index = 2
        self.assertEqual(p.play_next("a"), {"ok": True})
        self.assertEqual((p.order, p.index), (["b", "c", "a", "d"], 1))
        self.assertEqual(p.order[p.index], "c")
        # mpv targets the entry currently at index 3; after the removal, that puts "a" at final index 2.
        p.mpv.command.assert_called_once_with("playlist-move", 0, 3)

    def test_earlier_track_can_move_after_the_last_current_song(self):
        p = self.player
        p.index = 3
        self.assertEqual(p.play_next("a"), {"ok": True})
        self.assertEqual((p.order, p.index), (["b", "c", "d", "a"], 2))
        p.mpv.command.assert_called_once_with("playlist-move", 0, 4)

    def test_changed_run_is_saved_for_a_restart(self):
        p = self.player
        p._report = self.report
        self.assertEqual(p.play_next("d"), {"ok": True})
        again = Player(p.config, self.dir.name + "/state", self.dir.name + "/run")
        self.assertEqual(again.sessions["f:1"]["order"], ["a", "b", "d", "c"])
        self.assertEqual(again.sessions["f:1"]["index"], 1)

    def test_current_next_and_missing_songs_are_noops(self):
        p = self.player
        for track in ("b", "c", "missing"):
            self.assertEqual(p.play_next(track), {"ok": True})
        p.mpv.command.assert_not_called()
        p._report.assert_not_called()

    def test_a_paused_offline_run_keeps_its_local_ownership(self):
        p = self.player
        p.playing = False
        p.hub.base = "http://hub.invalid"
        p.sessions[p.current] = {"device": "desk"}
        self.assertEqual(p.play_next("d"), {"ok": True})
        p.mpv.command.assert_called_once_with("playlist-move", 3, 2)

    def test_a_run_taken_over_elsewhere_cannot_be_reordered(self):
        p = self.player
        p.playing = False
        p._yield_to("phone")
        p.mpv.command.reset_mock()
        self.assertEqual(p.play_next("d"), {"ok": False, "error": "the current run is playing elsewhere"})
        p.mpv.command.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class Tagged(unittest.TestCase):
    def test_artists_and_albums_are_listed_and_playable(self):
        with tempfile.TemporaryDirectory() as d:
            config = {"hub": "", "device": "desk", "root": "", "eq": {}, "port": 0}
            p = Player(config, d + "/state", d + "/run")
            p.library = {
                "1/a.flac": {"id": "1/a.flac", "title": "A", "artist": "Queen", "albumartist": "Queen", "album": "Jazz", "n": 2},
                "2/b.flac": {"id": "2/b.flac", "title": "B", "artist": "Queen", "albumartist": "Queen", "album": "Jazz", "n": 1},
            }
            self.assertEqual(p.tracks_of("b:Jazz\tQueen"), ["2/b.flac", "1/a.flac"])
            self.assertEqual(p.tracks_of("a:queen"), ["2/b.flac", "1/a.flac"])
            listed = {v["id"]: v for v in p.view()["playlists"]}
            self.assertEqual(listed["a:Queen"]["kind"], "artist")
            self.assertEqual((listed["b:Jazz\tQueen"]["name"], listed["b:Jazz\tQueen"]["by"]), ("Jazz", "Queen"))
            self.assertEqual(listed["f:1"]["by"], "")
            self.assertEqual(p.tracks_view("f:1")[0]["albumArtist"], "Queen")
