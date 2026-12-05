import unittest
from unittest import mock

from doppler.cli import _ask, described, find_playlist, seek_target


def pl(id, kind, name, path="", by=""):
    return {"id": id, "kind": kind, "name": name, "path": path, "by": by}


LISTS = [
    pl("f:1", "folder", "1", "1"),
    pl("f:Jazz", "folder", "Jazz", "Jazz"),
    pl("f:Jazz/Late", "folder", "Late", "Jazz/Late"),
    pl("c:ab12", "custom", "Late night"),
    pl("a:Bill Evans", "artist", "Bill Evans"),
    pl("b:Everybody Digs", "album", "Everybody Digs", by="Bill Evans"),
]


class Ask(unittest.TestCase):
    @mock.patch("doppler.cli._port", return_value=4636)
    @mock.patch("doppler.cli.urllib.request.urlopen")
    def test_posts_are_json(self, urlopen, port):
        urlopen.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'
        self.assertEqual(_ask("/next", {}), {"ok": True})
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_method(), "POST")


class SeekTarget(unittest.TestCase):
    def test_from_the_start(self):
        self.assertEqual(seek_target("1:30", 10, 300), 90)
        self.assertEqual(seek_target("45", 10, 300), 45)
        self.assertEqual(seek_target("1:00:05", 0, 0), 3605)

    def test_relative(self):
        self.assertEqual(seek_target("+10", 50, 300), 60)
        self.assertEqual(seek_target("-10", 50, 300), 40)
        self.assertEqual(seek_target("-1:00", 50, 300), 0)

    def test_stays_inside_the_track(self):
        self.assertEqual(seek_target("+600", 50, 300), 299)
        self.assertEqual(seek_target("10:00", 0, 300), 299)

    def test_nonsense(self):
        for spec in ("soon", "1:xx", "", "+"):
            with self.assertRaises(ValueError):
                seek_target(spec, 0, 300)


class FindPlaylist(unittest.TestCase):
    def test_a_whole_name_wins_over_a_part(self):
        found, others = find_playlist("late", LISTS)
        self.assertEqual(found["id"], "f:Jazz/Late")
        self.assertEqual(others, [])

    def test_a_part_lists_the_rest(self):
        found, others = find_playlist("bill", LISTS)
        self.assertEqual(found["id"], "a:Bill Evans")
        self.assertEqual(others, [])
        found, others = find_playlist("la", LISTS)
        self.assertEqual(found["id"], "f:Jazz/Late")
        self.assertEqual([p["id"] for p in others], ["c:ab12"])

    def test_a_path_or_id_works(self):
        self.assertEqual(find_playlist("Jazz/Late", LISTS)[0]["id"], "f:Jazz/Late")
        self.assertEqual(find_playlist("c:ab12", LISTS)[0]["id"], "c:ab12")

    def test_a_typo_suggests(self):
        found, near = find_playlist("bill evnas", LISTS)
        self.assertIsNone(found)
        self.assertEqual([p["id"] for p in near], ["a:Bill Evans"])

    def test_described(self):
        self.assertEqual(described(LISTS[5]), "Everybody Digs (album by Bill Evans)")
        self.assertEqual(described(LISTS[3]), "Late night (playlist)")


if __name__ == "__main__":
    unittest.main()
