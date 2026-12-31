import hashlib
import io
import time
import unittest
from contextlib import redirect_stdout

from common import box, settings
from tests import helpers


class Box(unittest.TestCase):
    def setUp(self):
        self.box = helpers.SmallBox(self)
        helpers.use(self, {"RD_BOX_PATIENCE_S": "2", "RD_BOX_FIRST_WAIT_S": "0.01", "RD_BOX_LONGEST_WAIT_S": "0.05",
                           "RD_BOX_TIMEOUT_S": "2"})


class Base(Box):
    def test_picks_box(self):
        self.assertEqual(box.base(), self.box.url + "/box")

    def test_no_box_connection(self):
        self.box.connections = [c for c in self.box.connections if c["upstream_host"] != "api.box.com"]
        with self.assertRaises(box.BoxSignin):
            box.base()

    def test_box_only_in_other_lists(self):
        self.box.connections = []
        with self.assertRaises(box.BoxSignin):
            box.base()

    def test_gateway_unreadable(self):
        for body in (b"not json", b"[]", b'{"connections": "x"}', b'{"connections": [1]}'):
            self.box.script = [{"match": "/v1/gateway/list", "body": body}]
            with self.assertRaises(box.BoxUnavailable, msg=body):
                box.base()

    def test_gateway_not_there(self):
        helpers.use(self, {"RD_GATEWAY_URL": f"http://127.0.0.1:{helpers.free_port()}/v1/gateway/list"})
        with self.assertRaises(box.BoxUnavailable):
            box.base()


class Folder(Box):
    def test_new_folder(self):
        made = box.folder("restore-drill", "0")
        self.assertEqual(self.box.folder_named("restore-drill"), made)

    def test_existing_folder_is_reused(self):
        old = self.box.add_folder("Restore-Drill", "0")        # Box ignores case, so this is a 409
        self.assertEqual(box.folder("restore-drill", "0"), old)
        self.assertEqual(len(self.box.folders), 2)
        self.assertEqual(self.box.requests[-1][0], "POST")      # it asked to make one, and took the answer

    def test_a_file_with_that_name(self):
        self.box.add_file("backups", "0", b"x")
        with self.assertRaises(box.BoxError):
            box.folder("backups", "0")

    def test_odd_names_go_as_json(self):
        name = 'a "quoted" \\ name / ünï'
        self.assertEqual(self.box.folders[box.folder(name, "0")]["name"], name)


class Items(Box):
    def test_two_pages(self):
        folder = self.box.add_folder("many", "0")
        for n in range(1001):
            self.box.add_file(f"f{n}", folder, b"")
        found = box.items(folder)
        self.assertEqual(sorted(e["name"] for e in found), sorted(f"f{n}" for n in range(1001)))
        lists = [r[1] for r in self.box.requests if "/items" in r[1]]
        self.assertEqual(len(lists), 2)
        self.assertIn("limit=1000", lists[0])
        self.assertIn("offset=1000", lists[1])
        self.assertIn("sha1", lists[0])                  # the fields we need are asked for

    def test_empty_folder(self):
        self.assertEqual(box.items(self.box.add_folder("empty", "0")), [])

    def test_a_short_page_ends_it(self):
        # total_count can be stale: an empty page ends the list instead of asking for ever
        folder = self.box.add_folder("x", "0")
        self.box.add_file("a", folder, b"")
        self.box.script = [{"match": "/items", "body": b'{"total_count": 5000, "entries": [{"id": "1", "name": "a"}]}'},
                           {"match": "/items", "body": b'{"total_count": 5000, "entries": []}'}]
        self.assertEqual([e["name"] for e in box.items(folder)], ["a"])

    def test_odd_list(self):
        folder = self.box.add_folder("x", "0")
        self.box.script = [{"match": "/items", "body": b'{"entries": "x"}'}]
        with self.assertRaises(box.BoxError):
            box.items(folder)


class Download(Box):
    def setUp(self):
        super().setUp()
        self.data = bytes(range(256)) * 40 + b"tail"
        self.file = self.box.add_file("memos.dump", self.box.add_folder("x", "0"), self.data)
        self.sha1 = hashlib.sha1(self.data).hexdigest()

    def downloads(self):
        return [r for r in self.box.requests if r[1].endswith("/content") and r[0] == "GET"]

    def test_in_parts(self):
        helpers.use(self, {"RD_BOX_PART_BYTES": "1000"})
        self.assertEqual(box.download(self.file, len(self.data), self.sha1), self.data)
        ranges = [r[2]["Range"] for r in self.downloads()]
        self.assertEqual(len(ranges), 11)
        self.assertEqual(ranges[0], "bytes=0-999")
        self.assertEqual(ranges[-1], f"bytes=10000-{len(self.data) - 1}")

    def test_in_one_part(self):
        self.assertEqual(box.download(self.file, len(self.data), self.sha1), self.data)
        self.assertEqual(len(self.downloads()), 1)

    def test_damaged_once(self):
        self.box.damage = 1
        self.assertEqual(box.download(self.file, len(self.data), self.sha1), self.data)

    def test_damaged_twice(self):
        self.box.damage = 2
        with self.assertRaises(box.TransferFailed):
            box.download(self.file, len(self.data), self.sha1)
        self.assertEqual(len(self.downloads()), 2)

    def test_cut_short(self):
        # Box answers, but with fewer bytes than the size it gave
        self.box.script = [{"match": "/content", "body": self.data[:-1]}] * 2
        with self.assertRaises(box.TransferFailed):
            box.download(self.file, len(self.data), self.sha1)

    def test_part_damaged_then_good(self):
        helpers.use(self, {"RD_BOX_PART_BYTES": "4000"})
        self.box.damage = 1
        self.assertEqual(box.download(self.file, len(self.data), self.sha1), self.data)

    def test_empty_file(self):
        empty = self.box.add_file("empty", "0", b"")
        self.assertEqual(box.download(empty, 0, hashlib.sha1(b"").hexdigest()), b"")


class Waiting(Box):
    def setUp(self):
        super().setUp()
        self.folder = self.box.add_folder("x", "0")

    def test_not_ready_yet(self):
        self.box.script = [{"match": "/items", "status": 202, "headers": {"Retry-After": "0"}}] * 3
        self.assertEqual(box.items(self.folder), [])
        self.assertEqual(len([r for r in self.box.requests if "/items" in r[1]]), 4)

    def test_too_many_requests(self):
        self.box.script = [{"match": "/items", "status": 429, "headers": {"Retry-After": "1"}}]
        began = time.monotonic()
        self.assertEqual(box.items(self.folder), [])
        self.assertGreaterEqual(time.monotonic() - began, 1)        # it waited as long as Box asked

    def test_sign_in_being_renewed(self):
        self.box.script = [{"match": "/items", "status": 500, "body": b"gateway error: :oauth_unreachable"}] * 4
        self.assertEqual(box.items(self.folder), [])

    def test_upload_not_ready(self):
        self.box.script = [{"match": "/upload", "status": 202, "headers": {"Retry-After": "0"}}]
        self.assertEqual(box.upload(self.folder, "a", b"a")["name"], "a")
        self.assertEqual(self.box.names(self.folder), ["a"])

    def test_box_stays_down(self):
        helpers.use(self, {"RD_BOX_PATIENCE_S": "0.3"})
        self.box.script = [{"match": "/items", "status": 503}] * 1000
        began = time.monotonic()
        with self.assertRaises(box.BoxUnavailable):
            box.items(self.folder)
        self.assertLess(time.monotonic() - began, 1.5)

    def test_gateway_stays_down(self):
        helpers.use(self, {"RD_BOX_PATIENCE_S": "0.3",
                           "RD_GATEWAY_URL": f"http://127.0.0.1:{helpers.free_port()}/v1/gateway/list"})
        with self.assertRaises(box.BoxUnavailable):
            box.items(self.folder)

    def test_no_answer_stays(self):
        helpers.use(self, {"RD_BOX_PATIENCE_S": "0.3"})
        self.box.script = [{"match": "/items", "drop": True}] * 1000
        with self.assertRaises(box.BoxUnavailable):
            box.items(self.folder)

    def test_wait_longer_than_patience(self):
        # Box asks for longer than is left: give up now rather than sleep past the deadline
        helpers.use(self, {"RD_BOX_PATIENCE_S": "1"})
        self.box.script = [{"match": "/items", "status": 429, "headers": {"Retry-After": "600"}}]
        began = time.monotonic()
        with self.assertRaises(box.BoxUnavailable):
            box.items(self.folder)
        self.assertLess(time.monotonic() - began, 1.5)

    def test_odd_retry_after(self):
        self.box.script = [{"match": "/items", "status": 429, "headers": {"Retry-After": "soon"}}]
        self.assertEqual(box.items(self.folder), [])


class Refused(Box):
    def test_refused_at_once(self):
        folder = self.box.add_folder("x", "0")
        for status in (401, 403, 404):
            self.box.requests.clear()
            self.box.script = [{"match": "/items", "status": status}] * 5
            began = time.monotonic()
            with self.assertRaises(box.BoxSignin, msg=status):
                box.items(folder)
            self.assertEqual(len([r for r in self.box.requests if "/items" in r[1]]), 1, status)
            self.assertLess(time.monotonic() - began, 0.5)

    def test_too_big(self):
        helpers.use(self, {"RD_MAX_FILE_BYTES": "10"})
        folder = self.box.add_folder("x", "0")
        box.upload(folder, "ten", b"0123456789")
        self.box.requests.clear()
        with self.assertRaises(ValueError) as caught:
            box.upload(folder, "eleven", b"0123456789A")
        self.assertIn("10", str(caught.exception))
        self.assertEqual(self.box.requests, [])          # stopped before sending

    def test_the_limit(self):
        self.assertEqual(settings.MAX_FILE_BYTES, 30_000_000)


class Backups(Box):
    def backup(self, name, files=("memos.dump", "files.tar.gz", "manifest.json")):
        root = self.box.folder_named("restore-drill") or self.box.add_folder("restore-drill", "0")
        backups = self.box.folder_named("restore-drill", "backups") or self.box.add_folder("backups", root)
        folder = self.box.add_folder(name, backups)
        for file in files:
            self.box.add_file(file, folder, file.encode())
        return folder

    def test_finished_and_not(self):
        done = self.backup("2027-01-01T020003Z")
        self.backup("2027-01-02T020003Z", files=("memos.dump", "files.tar.gz"))
        found = box.backups()
        self.assertEqual([(b.backup_id, b.finished) for b in found],
                         [("2027-01-02T020003Z", False), ("2027-01-01T020003Z", True)])     # newest first
        self.assertEqual(found[1].folder_id, done)
        self.assertEqual(set(found[1].files), {"memos.dump", "files.tar.gz", "manifest.json"})
        self.assertEqual(found[1].files["memos.dump"]["sha1"], hashlib.sha1(b"memos.dump").hexdigest())

    def test_nothing_yet(self):
        self.assertEqual(box.backups(), [])
        self.box.add_folder("restore-drill", "0")
        self.assertEqual(box.backups(), [])
        self.assertEqual(len(self.box.folders), 2)          # reading makes no folders

    def test_only_backup_folders(self):
        self.backup("2027-01-01T020003Z")
        self.backup("notes from me")
        self.backup("2027-13-01T020003Z")
        backups = self.box.folder_named("restore-drill", "backups")
        self.box.add_file("2027-01-03T020003Z", backups, b"a file, not a folder")
        self.assertEqual([b.backup_id for b in box.backups()], ["2027-01-01T020003Z"])

    def test_manifest_as_a_folder(self):
        folder = self.backup("2027-01-01T020003Z", files=("memos.dump", "files.tar.gz"))
        self.box.add_folder("manifest.json", folder)
        self.assertFalse(box.backups()[0].finished)

    def test_root_name_in_any_case(self):
        self.box.add_folder("Restore-Drill", "0")
        self.backup("2027-01-01T020003Z")
        self.assertEqual(len(box.backups()), 1)


class Probe(Box):
    def test_probe(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(box.main(["probe"]), 0)
        probe = self.box.folder_named("restore-drill", "probe")
        [name] = self.box.names(probe)
        [stored] = self.box.files.values()
        self.assertEqual(len(stored["data"]), 1024 * 1024)
        self.assertIn("SHA-1 matches", out.getvalue())
        self.assertIn(name, out.getvalue())

    def test_twice_makes_two_files(self):
        with redirect_stdout(io.StringIO()):
            box.main(["probe"])
            box.main(["probe"])
        self.assertEqual(len(self.box.files), 2)          # never the same name, so nothing is replaced

    def test_damaged_on_the_way_back(self):
        self.box.damage = 2
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(box.main(["probe"]), 1)
        self.assertIn("FAILED", out.getvalue())


class Upload(Box):
    def setUp(self):
        super().setUp()
        self.folder = self.box.add_folder("x", "0")

    def test_upload(self):
        data = bytes(range(256)) * 3 + b"\r\n--not-a-boundary\r\n"
        entry = box.upload(self.folder, "memos.dump", data)
        self.assertEqual(entry["sha1"], hashlib.sha1(data).hexdigest())
        [stored] = self.box.files.values()
        self.assertEqual((stored["name"], stored["parent"], stored["data"]), ("memos.dump", self.folder, data))
        method, path, headers, body = self.box.requests[-1]
        self.assertEqual((method, path), ("POST", "/box/upload/files/content"))
        self.assertEqual(headers["Content-MD5"], hashlib.sha1(data).hexdigest())
        self.assertNotIn("Authorization", headers)
        self.assertLess(body.index(b'name="attributes"'), body.index(b'name="file"'))

    def test_same_file_again(self):
        first = box.upload(self.folder, "memos.dump", b"same bytes")
        self.assertEqual(box.upload(self.folder, "memos.dump", b"same bytes")["id"], first["id"])
        self.assertEqual(len(self.box.files), 1)

    def test_lost_reply(self):
        self.box.lose_reply = 1                       # stored, then the connection ends with no answer
        entry = box.upload(self.folder, "memos.dump", b"same bytes")
        self.assertEqual(entry["sha1"], hashlib.sha1(b"same bytes").hexdigest())
        self.assertEqual(len(self.box.files), 1)

    def test_other_bytes_raise(self):
        box.upload(self.folder, "memos.dump", b"old bytes")
        with self.assertRaises(box.BoxError):
            box.upload(self.folder, "MEMOS.DUMP", b"new bytes")
        [stored] = self.box.files.values()
        self.assertEqual(stored["data"], b"old bytes")         # never replaced
        self.assertEqual({(r[0], r[1]) for r in self.box.requests if r[0] != "GET"},
                         {("POST", "/box/upload/files/content")})      # no replace, rename or delete

    def test_a_folder_with_that_name(self):
        self.box.add_folder("memos.dump", self.folder)
        with self.assertRaises(box.BoxError):
            box.upload(self.folder, "memos.dump", b"x")

    def test_empty_file(self):
        self.assertEqual(box.upload(self.folder, "empty", b"")["sha1"], hashlib.sha1(b"").hexdigest())


if __name__ == "__main__":
    unittest.main()
