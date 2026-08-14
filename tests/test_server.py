import contextlib
import io
import os
import struct
import tempfile
import unittest

from pathlib import Path

from pg_walviz import __version__
from pg_walviz.parser import crc32c
from pg_walviz.server import (
    WalvizHandler,
    build_argument_parser,
    parse_range,
    public_snapshot,
    validate_record_crc,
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

    def test_record_crc_is_validated_on_demand(self):
        payload = b"record payload"
        total_length = 24 + len(payload)
        header = bytearray(
            struct.pack("<IIQBB2xI", total_length, 42, 0, 0, 0, 0)
        )
        checksum = crc32c((payload, header[:20]))
        struct.pack_into("<I", header, 20, checksum)
        raw = bytes(header) + payload

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "000000010000000000000001")
            split = 13
            second_offset = 128
            data = bytearray(second_offset + len(raw) - split)
            data[:split] = raw[:split]
            data[second_offset:] = raw[split:]
            with open(path, "wb") as stream:
                stream.write(data)
            record = {
                "id": 3,
                "total_length": total_length,
                "crc": "0x%08X" % checksum,
                "calculated_crc": None,
                "crc_valid": None,
                "crc_source": None,
                "fragments": [
                    {"segment_id": 0, "file_offset": 0, "size": split},
                    {
                        "segment_id": 0,
                        "file_offset": second_offset,
                        "size": len(raw) - split,
                    },
                ],
            }

            validate_record_crc(record, {0: path})
            self.assertEqual(record["calculated_crc"], "0x%08X" % checksum)
            self.assertTrue(record["crc_valid"])
            self.assertEqual(record["crc_source"], "on demand")

            invalid = dict(record)
            invalid["crc"] = "0x00000000"
            invalid["calculated_crc"] = None
            invalid["crc_valid"] = None
            invalid["crc_source"] = None
            validate_record_crc(invalid, {0: path})
            self.assertFalse(invalid["crc_valid"])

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
