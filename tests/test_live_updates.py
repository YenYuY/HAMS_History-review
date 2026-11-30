import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from data import AccessData, MDB_COLUMNS, SNAPSHOT_DIRNAME
from server import RecordServer
from sync_mdb import sync_mdb


class LiveUpdatesTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.source = self.root / "source"
        self.source.mkdir()
        self.archive = self.root / "local"
        self.archive.mkdir()
        self.snapshots = self.archive / SNAPSHOT_DIRNAME
        self.snapshots.mkdir()
        self.reader = (
            sys.executable, "-c",
            "import pathlib, sys; sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())",
        )
        stack.enter_context(patch("data.monotonic", side_effect=lambda: monotonic() * 1000))
        data = AccessData(self.root, source_dir=self.archive, reader=self.reader)
        server = stack.enter_context(RecordServer(0, data, "test", multi_year=True))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def write_mdb(self, folder, person, day):
        name = folder / "HAMS_2026.mdb"
        staged = name.with_suffix(".tmp")
        header = ",".join(MDB_COLUMNS)
        staged.write_text(f"{header}\n2026-01-{day},09:00,Reader,Door,Team,{person},1,2,Entry,\n", encoding="utf-8")
        staged.replace(name)
        return name

    def api(self, path):
        with urlopen(self.url + "/api/" + path, timeout=3) as response:
            return json.load(response)

    def live_status(self):
        return self.api("status?live=1&year=2026")

    def wait_for_records(self, person):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            try:
                result = self.api("records?year=2026")
                if result["rows"][0]["name"] == person:
                    return result
            except HTTPError as error:
                if error.code != 503:
                    raise
                error.close()
            sleep(0.03)
        self.fail(f"Running server did not serve updated rows for {person}")

    def wait_for_live_version(self, previous=None):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            version = self.live_status().get("versions", {}).get("2026")
            if version and version != previous:
                return version
            sleep(0.03)
        self.fail("Open pages did not receive a new ready version for 2026")

    def assert_version(self, person, version):
        self.assertEqual(self.api("options?year=2026")["version"], version)
        result = self.wait_for_records(person)
        self.assertEqual(result["version"], version)
        return result

    def test_external_replacement_refreshes_manual_year(self):
        self.write_mdb(self.archive, "Initial", "01")
        self.wait_for_records("Initial")
        initial = self.wait_for_live_version()
        self.write_mdb(self.archive, "Changed", "02")
        self.assert_version("Changed", self.wait_for_live_version(initial))

    def test_external_replacement_refreshes_year_with_published_index(self):
        source = self.write_mdb(self.source, "Initial", "01")
        sync_mdb(source, self.archive, self.snapshots, self.reader)
        initial = self.wait_for_records("Initial")["snapshot"]["id"]
        self.write_mdb(self.archive, "Changed", "02")
        self.assert_version("Changed", self.wait_for_live_version(initial))

    def test_old_manifest_detects_replacement_with_preserved_mtime(self):
        source = self.write_mdb(self.source, "Initial", "01")
        sync_mdb(source, self.archive, self.snapshots, self.reader)
        manifest = self.snapshots / "HAMS_2026.json"
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        del payload["archive_version"]
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        initial = self.wait_for_records("Initial")["snapshot"]["id"]
        previous_mtime = (self.archive / source.name).stat().st_mtime_ns
        archive = self.write_mdb(self.archive, "Changed", "02")
        os.utime(archive, ns=(previous_mtime, previous_mtime))
        self.assert_version("Changed", self.wait_for_live_version(initial))

    def test_incomplete_external_copy_keeps_last_publication(self):
        source = self.write_mdb(self.source, "Initial", "01")
        sync_mdb(source, self.archive, self.snapshots, self.reader)
        initial = self.wait_for_records("Initial")["snapshot"]["id"]

        (self.archive / source.name).write_text("invalid header", encoding="utf-8")
        self.assertEqual(self.live_status()["versions"]["2026"], initial)
        self.assert_version("Initial", initial)

        self.write_mdb(self.archive, "Changed", "02")
        self.assert_version("Changed", self.wait_for_live_version(initial))

    def test_scheduled_sync_publishes_new_rows_on_the_same_server(self):
        source = self.write_mdb(self.source, "Initial", "01")
        sync_mdb(source, self.archive, self.snapshots, self.reader)
        initial = self.wait_for_records("Initial")["snapshot"]["id"]
        self.write_mdb(self.source, "Changed", "02")
        sync_mdb(source, self.archive, self.snapshots, self.reader)
        result = self.wait_for_records("Changed")
        self.assertNotEqual(result["snapshot"]["id"], initial)
        self.assertEqual(self.wait_for_live_version(initial), result["snapshot"]["id"])


if __name__ == "__main__":
    unittest.main()
