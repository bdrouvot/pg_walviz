import contextlib
import io
import os
import struct
import tempfile
import unittest

from pathlib import Path
from unittest import mock

from pg_walviz import __version__
from pg_walviz.parser import crc32c
from pg_walviz.server import (
    WalvizHandler,
    WalvizServer,
    build_argument_parser,
    build_segment_maps,
    parse_range,
    public_snapshot,
    record_detail,
    validate_record_crc,
    viewer_directory,
)


def metadata_snapshot():
    records = []
    specifications = (
        (0, 40, 0, 0, "XLOG", "CHECKPOINT", "first record", 1, 20, True, 0),
        (1, 80, 0, 10, "Heap", "INSERT", "second insert", 2, 24, False, 1),
        (2, 160, 1, 10, "Heap", "UPDATE", "third update", 3, 20, None, 0),
    )
    for (
        record_id,
        file_offset,
        page_id,
        rmid,
        rmgr,
        record_type,
        description,
        xid,
        size,
        crc_valid,
        full_page_images,
    ) in specifications:
        records.append(
            {
                "id": record_id,
                "segment_id": 0,
                "file_offset": file_offset,
                "lsn": "0/%08X" % file_offset,
                "lsn_value": file_offset,
                "total_length": size,
                "physical_span": size,
                "alignment_padding": 0,
                "xid": xid,
                "previous_lsn": "0/00000000",
                "info": 0,
                "rmid": rmid,
                "rmgr": rmgr,
                "crc_valid": crc_valid,
                "record_type": record_type,
                "description": description,
                "block_count": full_page_images,
                "full_page_images": full_page_images,
                "main_data_length": 0,
                "fragments": [
                    {
                        "segment_id": 0,
                        "page_id": page_id,
                        "file_offset": file_offset,
                        "size": size,
                    }
                ],
            }
        )
    return {
        "schema_version": 1,
        "created_at": "2026-08-13T00:00:00Z",
        "summary": {
            "segment_count": 1,
            "page_count": 2,
            "record_count": 3,
            "record_bytes": 64,
            "full_page_images": 1,
            "padding_bytes": 0,
            "crc_failures": 1,
            "crc_unchecked": 1,
        },
        "segments": [
            {
                "id": 0,
                "name": "000000010000000000000001",
                "path": "/tmp/000000010000000000000001",
                "size": 256,
                "block_size": 128,
                "record_count": 3,
                "page_count": 2,
            }
        ],
        "pages": [
            {
                "id": 0,
                "segment_id": 0,
                "index": 0,
                "file_offset": 0,
                "size": 128,
            },
            {
                "id": 1,
                "segment_id": 0,
                "index": 1,
                "file_offset": 128,
                "size": 128,
            },
        ],
        "records": records,
        "regions": [],
        "diagnostics": [],
        "decoder": {"available": False},
    }


def metadata_server():
    with mock.patch(
        "pg_walviz.server.ThreadingHTTPServer.__init__",
        return_value=None,
    ):
        return WalvizServer(("127.0.0.1", 0), metadata_snapshot())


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

    def test_record_layout_is_reconstructed_on_demand(self):
        payload = b"record payload"
        total_length = 24 + len(payload)
        header = bytearray(
            struct.pack("<IIQBB2xI", total_length, 42, 0, 0, 0, 0)
        )
        checksum = crc32c((payload, header[:20]))
        struct.pack_into("<I", header, 20, checksum)

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "000000010000000000000001")
            with open(path, "wb") as stream:
                stream.write(bytes(header) + payload)
            record = {
                "id": 0,
                "total_length": total_length,
                "crc": "0x%08X" % checksum,
                "calculated_crc": None,
                "crc_valid": None,
                "crc_source": None,
                "fragments": [
                    {"segment_id": 0, "file_offset": 0, "size": total_length}
                ],
            }
            segment = {
                "magic_value": 0xD121,
                "byte_order": "little",
                "block_size": 8192,
            }

            detail = record_detail(record, segment, {0: path})

        self.assertTrue(detail["crc_valid"])
        self.assertIn("components", detail)
        self.assertIn("blocks", detail)
        self.assertEqual(detail["components"][0]["kind"], "record-header")

    def test_public_snapshot_defers_record_metadata(self):
        snapshot = metadata_snapshot()
        maps = build_segment_maps(snapshot, bin_count=4)
        public = public_snapshot(snapshot, maps)

        self.assertEqual(public["schema_version"], 2)
        self.assertNotIn("records", public)
        self.assertEqual(public["resource_managers"], ["Heap", "XLOG"])
        self.assertEqual(public["segments"][0]["map_bins"], [0, 10, 10, -1])

    def test_fragment_queries_are_scoped_filtered_and_paginated(self):
        server = metadata_server()
        page = server.query_fragments(0, page_index=0)
        self.assertEqual(page["total"], 2)
        self.assertEqual(
            [item["record"]["id"] for item in page["items"]],
            [0, 1],
        )

        window = server.query_fragments(0, offset=1, limit=1)
        self.assertEqual(window["total"], 3)
        self.assertEqual(window["items"][0]["record"]["id"], 1)

        heap = server.query_fragments(0, rmgr="Heap")
        self.assertEqual(heap["total"], 2)
        insert = server.query_fragments(0, search="insert")
        self.assertEqual(insert["total"], 1)
        fpi = server.query_fragments(0, fpi=True)
        self.assertEqual(fpi["items"][0]["record"]["id"], 1)
        crc = server.query_fragments(0, crc_failure=True)
        self.assertEqual(crc["items"][0]["record"]["id"], 1)

    def test_record_at_offset_supports_page_fallback(self):
        server = metadata_server()
        exact = server.record_at(0, 85)
        self.assertEqual(exact["record"]["id"], 1)
        self.assertIsNone(server.record_at(0, 70))
        fallback = server.record_at(0, 70, fallback=True)
        self.assertEqual(fallback["record"]["id"], 0)


if __name__ == "__main__":
    unittest.main()
