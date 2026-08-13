import contextlib
import io
import os
import unittest

from pathlib import Path

from pg_walviz import __version__
from pg_walviz.server import (
    WalvizHandler,
    build_argument_parser,
    parse_range,
    public_snapshot,
    viewer_directory,
)


class RangeTest(unittest.TestCase):
    def test_closed_range(self):
        self.assertEqual(parse_range("bytes=10-19", 100), (10, 19))

    def test_open_range(self):
        self.assertEqual(parse_range("bytes=90-", 100), (90, 99))

    def test_suffix_range(self):
        self.assertEqual(parse_range("bytes=-8", 100), (92, 99))

    def test_outside_range(self):
        with self.assertRaises(IndexError):
            parse_range("bytes=100-110", 100)

    def test_viewer_assets_exist(self):
        root = Path(viewer_directory())
        for name in ("index.html", "style.css", "app.js"):
            self.assertTrue((root / name).is_file(), name)

    def test_command_script_exists(self):
        command = Path(__file__).resolve().parents[1] / "bin" / "pg_walviz"
        self.assertTrue(command.is_file())
        self.assertTrue(os.access(str(command), os.X_OK))

    def test_version_option(self):
        output = io.StringIO()
        with self.assertRaises(SystemExit) as raised:
            with contextlib.redirect_stdout(output):
                build_argument_parser().parse_args(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(output.getvalue().strip().split()[-1], __version__)

    def test_http_server_version(self):
        self.assertEqual(
            WalvizHandler.server_version,
            "pg_walviz/%s" % __version__,
        )

    def test_public_snapshot_includes_record_fragments(self):
        snapshot = {
            "schema_version": 1,
            "created_at": "2026-08-13T00:00:00Z",
            "summary": {},
            "segments": [],
            "pages": [],
            "records": [
                {
                    "id": 7,
                    "segment_id": 0,
                    "file_offset": 8160,
                    "lsn": "0/01001FE0",
                    "lsn_value": 0x01001FE0,
                    "total_length": 64,
                    "physical_span": 88,
                    "alignment_padding": 0,
                    "xid": 42,
                    "previous_lsn": "0/00000000",
                    "info": 0,
                    "rmid": 0,
                    "rmgr": "XLOG",
                    "crc_valid": True,
                    "record_type": "TEST",
                    "description": "TEST record",
                    "blocks": [{"has_image": True}],
                    "main_data_length": 40,
                    "fragments": [
                        {
                            "segment_id": 0,
                            "page_id": 3,
                            "file_offset": 8160,
                            "size": 32,
                            "logical_offset": 0,
                            "lsn": "0/01001FE0",
                        },
                        {
                            "segment_id": 0,
                            "page_id": 4,
                            "file_offset": 8216,
                            "size": 32,
                            "logical_offset": 32,
                            "lsn": "0/01002018",
                        },
                    ],
                }
            ],
            "regions": [],
            "diagnostics": [],
            "decoder": {"available": False},
        }

        compact = public_snapshot(snapshot)["records"][0]

        self.assertEqual(
            compact["fragments"],
            [
                {
                    "segment_id": 0,
                    "page_id": 3,
                    "file_offset": 8160,
                    "size": 32,
                },
                {
                    "segment_id": 0,
                    "page_id": 4,
                    "file_offset": 8216,
                    "size": 32,
                },
            ],
        )


if __name__ == "__main__":
    unittest.main()
