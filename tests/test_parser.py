import os
import struct
import tempfile
import unittest

from pg_walviz.parser import (
    BKPBLOCK_HAS_IMAGE,
    BLOCK_ID_DATA_LONG,
    BLOCK_ID_DATA_SHORT,
    FORMAT_PROFILES,
    XLP_FIRST_IS_CONTRECORD,
    XLP_LONG_HEADER,
    crc32c,
    parse_segments,
)


MAGIC = 0xD121
BLOCK_SIZE = 8192
SEGMENT_SIZE = 1024 * 1024
BASE_LSN = 0x01000000

SUPPORTED_FORMATS = (
    (0xD10D, "PostgreSQL 14"),
    (0xD110, "PostgreSQL 15"),
    (0xD113, "PostgreSQL 16"),
    (0xD116, "PostgreSQL 17"),
    (0xD118, "PostgreSQL 18"),
    (0xD121, "PostgreSQL 19 or 20devel"),
)


def page_header(page_lsn, flags, remaining=0, magic=MAGIC):
    header = bytearray(40 if flags & XLP_LONG_HEADER else 24)
    struct.pack_into("<HHIQI", header, 0, magic, flags, 1, page_lsn, remaining)
    if flags & XLP_LONG_HEADER:
        struct.pack_into("<QII", header, 24, 123456789, SEGMENT_SIZE, BLOCK_SIZE)
    return bytes(header)


def record(xid, payload, info=0, rmid=0, previous=0):
    total = 24 + len(payload)
    header = bytearray(struct.pack("<IIQBB2xI", total, xid, previous, info, rmid, 0))
    checksum = crc32c((payload, header[:20]))
    struct.pack_into("<I", header, 20, checksum)
    return bytes(header) + payload


def write_segment(directory, data):
    path = os.path.join(directory, "000000010000000000000001.partial")
    with open(path, "wb") as stream:
        stream.write(data)
    return path


def parse_one_record(
    magic,
    payload,
    page_flags=XLP_LONG_HEADER,
    rmid=0,
    validate_crc=True,
    retain_record_details=True,
):
    with tempfile.TemporaryDirectory() as directory:
        data = bytearray(BLOCK_SIZE)
        data[:40] = page_header(BASE_LSN, page_flags, magic=magic)
        raw = record(42, payload, rmid=rmid)
        data[40 : 40 + len(raw)] = raw
        return parse_segments(
            [write_segment(directory, data)],
            validate_crc=validate_crc,
            retain_record_details=retain_record_details,
        )


def image_payload(image_info, compression_hole_length=None):
    image = b"i" * 32
    payload = bytearray(struct.pack("<BBH", 0, BKPBLOCK_HAS_IMAGE, 0))
    payload.extend(struct.pack("<HHB", len(image), 16, image_info))
    if compression_hole_length is not None:
        payload.extend(struct.pack("<H", compression_hole_length))
    payload.extend(struct.pack("<III", 1663, 5, 12345))
    payload.extend(struct.pack("<I", 7))
    payload.extend(image)
    return bytes(payload)


class ParserTest(unittest.TestCase):
    def test_crc32c_standard_vector_and_chunks(self):
        self.assertEqual(crc32c((b"123456789",)), 0xE3069283)
        self.assertEqual(crc32c((b"1234", b"56789")), 0xE3069283)

    def test_crc_validation_can_be_deferred(self):
        snapshot = parse_one_record(
            MAGIC,
            bytes([BLOCK_ID_DATA_SHORT, 3]) + b"abc",
            validate_crc=False,
        )

        parsed = snapshot["records"][0]
        self.assertIsNone(parsed["calculated_crc"])
        self.assertIsNone(parsed["crc_valid"])
        self.assertIsNone(parsed["crc_source"])
        self.assertEqual(snapshot["summary"]["crc_unchecked"], 1)

    def test_record_details_can_be_deferred(self):
        snapshot = parse_one_record(
            MAGIC,
            image_payload(0x02 | 0x04),
            retain_record_details=False,
        )

        parsed = snapshot["records"][0]
        self.assertNotIn("components", parsed)
        self.assertNotIn("blocks", parsed)
        self.assertEqual(parsed["block_count"], 1)
        self.assertEqual(parsed["full_page_images"], 1)
        self.assertEqual(parsed["full_page_image_bytes"], 32)

    def test_recognizes_every_supported_format(self):
        self.assertEqual(
            tuple(sorted(FORMAT_PROFILES)),
            tuple(sorted(magic for magic, _ in SUPPORTED_FORMATS)),
        )
        for magic, version in SUPPORTED_FORMATS:
            with self.subTest(version=version):
                snapshot = parse_one_record(
                    magic, bytes([BLOCK_ID_DATA_SHORT, 3]) + b"abc"
                )
                self.assertEqual(snapshot["segments"][0]["format_version"], version)
                self.assertEqual(snapshot["summary"]["record_count"], 1)
                self.assertTrue(snapshot["records"][0]["crc_valid"])

    def test_pg14_page_flags(self):
        snapshot = parse_one_record(
            0xD10D,
            bytes([BLOCK_ID_DATA_SHORT, 1]) + b"x",
            XLP_LONG_HEADER | 0x0004 | 0x0008,
        )

        page = snapshot["pages"][0]
        self.assertTrue(page["valid"])
        self.assertIn("backup-removable", page["flag_names"])
        self.assertIn("overwrite-continuation", page["flag_names"])

    def test_current_page_overwrite_flag(self):
        snapshot = parse_one_record(
            0xD121,
            bytes([BLOCK_ID_DATA_SHORT, 1]) + b"x",
            XLP_LONG_HEADER | 0x0004,
        )

        page = snapshot["pages"][0]
        self.assertTrue(page["valid"])
        self.assertNotIn("backup-removable", page["flag_names"])
        self.assertIn("overwrite-continuation", page["flag_names"])

    def test_pg14_uncompressed_full_page_image(self):
        snapshot = parse_one_record(
            0xD10D,
            image_payload(0x01 | 0x04),
        )

        parsed = snapshot["records"][0]
        self.assertIsNone(parsed["decode_error"])
        self.assertEqual(len(parsed["blocks"]), 1)
        block = parsed["blocks"][0]
        self.assertTrue(block["image_apply"])
        self.assertIsNone(block["image_compression"])
        self.assertEqual(block["image_hole_length"], BLOCK_SIZE - 32)

    def test_pg14_compressed_full_page_image(self):
        snapshot = parse_one_record(
            0xD10D,
            image_payload(0x01 | 0x02 | 0x04, compression_hole_length=7000),
        )

        block = snapshot["records"][0]["blocks"][0]
        self.assertTrue(block["image_apply"])
        self.assertEqual(block["image_compression"], "pglz")
        self.assertEqual(block["image_hole_length"], 7000)

    def test_modern_full_page_image_profiles(self):
        for magic, version in SUPPORTED_FORMATS[1:]:
            with self.subTest(version=version):
                snapshot = parse_one_record(
                    magic,
                    image_payload(
                        0x01 | 0x02 | 0x04, compression_hole_length=7000
                    ),
                )
                parsed = snapshot["records"][0]
                self.assertIsNone(parsed["decode_error"])
                block = parsed["blocks"][0]
                self.assertTrue(block["image_apply"])
                self.assertEqual(block["image_compression"], "pglz")
                self.assertEqual(block["image_hole_length"], 7000)

    def test_modern_full_page_image_compression_methods(self):
        methods = ((0x04, "pglz"), (0x08, "lz4"), (0x10, "zstd"))
        for magic, version in SUPPORTED_FORMATS[1:]:
            for compression_flag, compression_name in methods:
                with self.subTest(
                    version=version, compression=compression_name
                ):
                    snapshot = parse_one_record(
                        magic,
                        image_payload(
                            0x01 | 0x02 | compression_flag,
                            compression_hole_length=7000,
                        ),
                    )
                    parsed = snapshot["records"][0]
                    self.assertIsNone(parsed["decode_error"])
                    self.assertEqual(
                        parsed["blocks"][0]["image_compression"],
                        compression_name,
                    )

    def test_xlog2_resource_manager_is_versioned(self):
        old = parse_one_record(
            0xD118, bytes([BLOCK_ID_DATA_SHORT, 1]) + b"x", rmid=22
        )
        current = parse_one_record(
            0xD121, bytes([BLOCK_ID_DATA_SHORT, 1]) + b"x", rmid=22
        )

        self.assertEqual(old["records"][0]["rmgr"], "unknown-22")
        self.assertEqual(current["records"][0]["rmgr"], "XLOG2")

    def test_single_page_record_and_padding(self):
        with tempfile.TemporaryDirectory() as directory:
            data = bytearray(BLOCK_SIZE)
            data[:40] = page_header(BASE_LSN, XLP_LONG_HEADER)
            raw = record(42, bytes([BLOCK_ID_DATA_SHORT, 3]) + b"abc")
            data[40 : 40 + len(raw)] = raw
            snapshot = parse_segments([write_segment(directory, data)])

        self.assertEqual(snapshot["summary"]["record_count"], 1)
        parsed = snapshot["records"][0]
        self.assertEqual(parsed["lsn"], "0/01000028")
        self.assertEqual(parsed["xid"], 42)
        self.assertEqual(parsed["main_data_length"], 3)
        self.assertEqual(parsed["alignment_padding"], 3)
        self.assertTrue(parsed["crc_valid"])
        self.assertEqual(
            [item["kind"] for item in parsed["components"]],
            ["record-header", "main-data-header", "main-data"],
        )
        self.assertEqual(snapshot["summary"]["padding_bytes"], 3)
        self.assertFalse(
            any(
                region["kind"] == "alignment-padding"
                for region in snapshot["regions"]
            )
        )

    def test_record_crosses_page_header(self):
        with tempfile.TemporaryDirectory() as directory:
            main_data = b"x" * 8171
            payload = bytes([BLOCK_ID_DATA_LONG]) + struct.pack("<I", len(main_data))
            payload += main_data
            raw = record(7, payload)
            self.assertEqual(len(raw), 8200)

            data = bytearray(BLOCK_SIZE * 2)
            data[:40] = page_header(BASE_LSN, XLP_LONG_HEADER)
            first_length = BLOCK_SIZE - 40
            data[40:BLOCK_SIZE] = raw[:first_length]
            remaining = len(raw) - first_length
            data[BLOCK_SIZE : BLOCK_SIZE + 24] = page_header(
                BASE_LSN + BLOCK_SIZE,
                XLP_FIRST_IS_CONTRECORD,
                remaining,
            )
            data[BLOCK_SIZE + 24 : BLOCK_SIZE + 24 + remaining] = raw[first_length:]
            snapshot = parse_segments([write_segment(directory, data)])

        self.assertEqual(snapshot["summary"]["record_count"], 1)
        parsed = snapshot["records"][0]
        self.assertTrue(parsed["crc_valid"])
        self.assertEqual(len(parsed["fragments"]), 2)
        self.assertEqual(parsed["physical_span"], len(raw) + 24)
        self.assertEqual(parsed["main_data_length"], len(main_data))
        headers = [
            region
            for region in snapshot["regions"]
            if region["kind"] == "page-header"
        ]
        self.assertEqual([region["size"] for region in headers], [40, 24])

    def test_rejects_non_wal_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = write_segment(directory, b"not wal")
            with self.assertRaisesRegex(Exception, "too short"):
                parse_segments([path])

    def test_rejects_unsupported_wal_magic(self):
        with tempfile.TemporaryDirectory() as directory:
            data = bytearray(BLOCK_SIZE)
            data[:40] = page_header(BASE_LSN, XLP_LONG_HEADER, magic=0xD122)
            path = write_segment(directory, data)
            with self.assertRaisesRegex(Exception, "unsupported WAL page magic"):
                parse_segments([path])


if __name__ == "__main__":
    unittest.main()
