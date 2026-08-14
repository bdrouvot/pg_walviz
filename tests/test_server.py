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
    build_record_statistics,
    build_spatial_heatmaps,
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
                "full_page_image_bytes": 8 if full_page_images else 0,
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
            "full_page_image_bytes": 8,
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
        heatmaps = build_spatial_heatmaps(snapshot, max_bins=2)
        statistics = build_record_statistics(snapshot)
        public = public_snapshot(snapshot, heatmaps, statistics)

        self.assertEqual(public["schema_version"], 5)
        self.assertNotIn("records", public)
        self.assertEqual(public["resource_managers"], ["Heap", "XLOG"])
        self.assertEqual(public["segments"][0]["heatmap"], heatmaps[0])
        self.assertEqual(
            public["segments"][0]["statistics"],
            statistics["segments"][0],
        )
        self.assertEqual(public["statistics"], statistics["all"])

    def test_record_statistics_separate_fpi_bytes(self):
        statistics = build_record_statistics(metadata_snapshot())

        self.assertEqual(statistics["all"]["record_count"], 3)
        self.assertEqual(statistics["all"]["record_bytes"], 56)
        self.assertEqual(statistics["all"]["fpi_bytes"], 8)
        self.assertEqual(statistics["all"]["combined_bytes"], 64)
        rows = {row["rmgr"]: row for row in statistics["all"]["rows"]}
        self.assertEqual(rows["XLOG"]["combined_bytes"], 20)
        self.assertEqual(rows["Heap"]["record_count"], 2)
        self.assertEqual(rows["Heap"]["record_bytes"], 36)
        self.assertEqual(rows["Heap"]["fpi_bytes"], 8)
        self.assertEqual(rows["Heap"]["combined_bytes"], 44)

    def test_record_statistics_attribute_records_to_start_segment(self):
        snapshot = metadata_snapshot()
        snapshot["segments"].append(
            dict(
                snapshot["segments"][0],
                id=1,
                name="000000010000000000000002",
                path="/tmp/000000010000000000000002",
            )
        )
        crossing = snapshot["records"][1]
        crossing["fragments"] = [
            dict(crossing["fragments"][0], size=12),
            {
                "segment_id": 1,
                "page_id": 2,
                "file_offset": 0,
                "size": 12,
            },
        ]
        second_segment_record = snapshot["records"][2]
        second_segment_record["segment_id"] = 1
        second_segment_record["fragments"][0]["segment_id"] = 1

        statistics = build_record_statistics(snapshot)

        self.assertEqual(statistics["all"]["record_count"], 3)
        self.assertEqual(statistics["segments"][0]["record_count"], 2)
        self.assertEqual(statistics["segments"][0]["combined_bytes"], 44)
        self.assertEqual(statistics["segments"][1]["record_count"], 1)
        self.assertEqual(statistics["segments"][1]["combined_bytes"], 20)

    def test_spatial_heatmap_aggregates_page_aligned_bins(self):
        heatmap = build_spatial_heatmaps(
            metadata_snapshot(), max_bins=2
        )[0]

        self.assertEqual(heatmap["bin_count"], 2)
        self.assertEqual(heatmap["pages_per_bin"], 1)
        self.assertEqual(heatmap["bin_size"], 128)
        self.assertEqual(heatmap["page_start"], 0)
        self.assertEqual(heatmap["page_end"], 1)
        self.assertEqual(heatmap["file_offset"], 0)
        self.assertEqual(heatmap["size"], 256)
        rows = {row["rmgr"]: row for row in heatmap["rows"]}
        self.assertEqual(rows["XLOG"]["bytes"], [20, 0])
        self.assertEqual(rows["XLOG"]["records"], [1, 0])
        self.assertEqual(rows["XLOG"]["first_offsets"], [40, -1])
        self.assertEqual(rows["Heap"]["bytes"], [24, 20])
        self.assertEqual(rows["Heap"]["records"], [1, 1])
        self.assertEqual(rows["Heap"]["first_offsets"], [80, 160])

    def test_spatial_heatmap_splits_fragments_at_bin_boundaries(self):
        snapshot = metadata_snapshot()
        record = snapshot["records"][0]
        record["file_offset"] = 120
        record["total_length"] = 20
        record["fragments"] = [
            {
                "segment_id": 0,
                "page_id": 0,
                "file_offset": 120,
                "size": 20,
            }
        ]
        snapshot["records"] = [record]

        row = build_spatial_heatmaps(snapshot, max_bins=2)[0]["rows"][0]

        self.assertEqual(row["bytes"], [8, 12])
        self.assertEqual(row["records"], [1, 1])
        self.assertEqual(row["first_offsets"], [120, 128])

    def test_spatial_heatmap_rebins_page_range(self):
        heatmap = metadata_server().spatial_heatmap(0, 1, 1)

        self.assertEqual(heatmap["page_start"], 1)
        self.assertEqual(heatmap["page_end"], 1)
        self.assertEqual(heatmap["page_count"], 1)
        self.assertEqual(heatmap["file_offset"], 128)
        self.assertEqual(heatmap["size"], 128)
        self.assertEqual(heatmap["bin_count"], 1)
        self.assertEqual(len(heatmap["rows"]), 1)
        self.assertEqual(heatmap["rows"][0]["rmgr"], "Heap")
        self.assertEqual(heatmap["rows"][0]["bytes"], [20])
        self.assertEqual(heatmap["rows"][0]["records"], [1])
        self.assertEqual(heatmap["rows"][0]["first_offsets"], [160])

        with self.assertRaises(IndexError):
            metadata_server().spatial_heatmap(0, 1, 2)

    def test_fragment_queries_are_scoped_filtered_and_paginated(self):
        server = metadata_server()
        page = server.query_fragments(0, page_index=0)
        self.assertEqual(page["total"], 2)
        self.assertEqual(
            [item["record"]["id"] for item in page["items"]],
            [0, 1],
        )

        page_range = server.query_fragments(
            0, page_start=0, page_end=1, offset=1, limit=1
        )
        self.assertEqual(page_range["total"], 3)
        self.assertEqual(page_range["items"][0]["record"]["id"], 1)
        second_page = server.query_fragments(0, page_start=1, page_end=1)
        self.assertEqual(second_page["total"], 1)
        self.assertEqual(second_page["items"][0]["record"]["id"], 2)
        range_heap = server.query_fragments(
            0, page_start=0, page_end=0, rmgr="Heap"
        )
        self.assertEqual(range_heap["total"], 1)
        self.assertEqual(range_heap["items"][0]["record"]["id"], 1)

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

        with self.assertRaises(ValueError):
            server.query_fragments(0, page_start=0)
        with self.assertRaises(ValueError):
            server.query_fragments(
                0, page_index=0, page_start=0, page_end=1
            )
        with self.assertRaises(IndexError):
            server.query_fragments(0, page_start=1, page_end=2)

    def test_record_at_offset_supports_page_fallback(self):
        server = metadata_server()
        exact = server.record_at(0, 85)
        self.assertEqual(exact["record"]["id"], 1)
        self.assertIsNone(server.record_at(0, 70))
        fallback = server.record_at(0, 70, fallback=True)
        self.assertEqual(fallback["record"]["id"], 0)


if __name__ == "__main__":
    unittest.main()
