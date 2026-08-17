"""Physical and logical PostgreSQL WAL record parser."""

from __future__ import division

import datetime
import os
import re
import struct

# These values mirror PostgreSQL generic WAL structures. Resource manager
# payloads are intentionally left opaque.

SHORT_PAGE_HEADER = 24
LONG_PAGE_HEADER = 40
RECORD_HEADER = 24
MAX_RECORD_SIZE = 1020 * 1024 * 1024
MAX_BLOCK_ID = 32

XLP_FIRST_IS_CONTRECORD = 0x0001
XLP_LONG_HEADER = 0x0002

BLOCK_ID_DATA_SHORT = 255
BLOCK_ID_DATA_LONG = 254
BLOCK_ID_ORIGIN = 253
BLOCK_ID_TOPLEVEL_XID = 252

BKPBLOCK_FORK_MASK = 0x0F
BKPBLOCK_HAS_IMAGE = 0x10
BKPBLOCK_HAS_DATA = 0x20
BKPBLOCK_WILL_INIT = 0x40
BKPBLOCK_SAME_REL = 0x80

BKPIMAGE_HAS_HOLE = 0x01

WAL_NAME_RE = re.compile(r"^[0-9A-F]{24}(?:\.partial)?$")

BASE_RMGR_NAMES = (
    "XLOG",
    "Transaction",
    "Storage",
    "CLOG",
    "Database",
    "Tablespace",
    "MultiXact",
    "RelMap",
    "Standby",
    "Heap2",
    "Heap",
    "Btree",
    "Hash",
    "Gin",
    "Gist",
    "Sequence",
    "SPGist",
    "BRIN",
    "CommitTs",
    "ReplicationOrigin",
    "Generic",
    "LogicalMessage",
)


def _format_profile(
    version,
    page_all_flags,
    page_overwrite_flag,
    page_backup_removable_flag,
    image_all_flags,
    image_apply_flag,
    image_compression_methods,
    rmgr_names=BASE_RMGR_NAMES,
    custom_rmgr_min=128,
):
    return {
        "version": version,
        "page_all_flags": page_all_flags,
        "page_overwrite_flag": page_overwrite_flag,
        "page_backup_removable_flag": page_backup_removable_flag,
        "image_all_flags": image_all_flags,
        "image_apply_flag": image_apply_flag,
        "image_compression_methods": image_compression_methods,
        "rmgr_names": rmgr_names,
        "custom_rmgr_min": custom_rmgr_min,
    }


LEGACY_PAGE_FLAGS = {
    "page_all_flags": 0x000F,
    "page_overwrite_flag": 0x0008,
    "page_backup_removable_flag": 0x0004,
}
CURRENT_PAGE_FLAGS = {
    "page_all_flags": 0x0007,
    "page_overwrite_flag": 0x0004,
    "page_backup_removable_flag": 0,
}
PG14_IMAGE_FLAGS = {
    "image_all_flags": 0x07,
    "image_apply_flag": 0x04,
    "image_compression_methods": ((0x02, "pglz"),),
}
CURRENT_IMAGE_FLAGS = {
    "image_all_flags": 0x1F,
    "image_apply_flag": 0x02,
    "image_compression_methods": (
        (0x04, "pglz"),
        (0x08, "lz4"),
        (0x10, "zstd"),
    ),
}

# Page magic selects version specific flags. Unknown magic is rejected.
FORMAT_PROFILES = {
    0xD10D: _format_profile(
        "PostgreSQL 14",
        custom_rmgr_min=None,
        **LEGACY_PAGE_FLAGS,
        **PG14_IMAGE_FLAGS
    ),
    0xD110: _format_profile(
        "PostgreSQL 15", **LEGACY_PAGE_FLAGS, **CURRENT_IMAGE_FLAGS
    ),
    0xD113: _format_profile(
        "PostgreSQL 16", **LEGACY_PAGE_FLAGS, **CURRENT_IMAGE_FLAGS
    ),
    0xD116: _format_profile(
        "PostgreSQL 17", **LEGACY_PAGE_FLAGS, **CURRENT_IMAGE_FLAGS
    ),
    0xD118: _format_profile(
        "PostgreSQL 18", **LEGACY_PAGE_FLAGS, **CURRENT_IMAGE_FLAGS
    ),
    0xD121: _format_profile(
        "PostgreSQL 19 or 20devel",
        rmgr_names=BASE_RMGR_NAMES + ("XLOG2",),
        **CURRENT_PAGE_FLAGS,
        **CURRENT_IMAGE_FLAGS
    ),
}

FORK_NAMES = ["main", "fsm", "vm", "init"]


class WalFormatError(Exception):
    """Raised when an input cannot be recognized as a WAL segment."""


def align(value, alignment=8):
    return (value + alignment - 1) & ~(alignment - 1)


def format_lsn(value):
    return "%X/%08X" % (value >> 32, value & 0xFFFFFFFF)


def _is_power_of_two(value):
    return value > 0 and value & (value - 1) == 0


def _crc32c_table():
    table = []
    polynomial = 0x82F63B78
    for value in range(256):
        crc = value
        for _ in range(8):
            crc = (crc >> 1) ^ polynomial if crc & 1 else crc >> 1
        table.append(crc & 0xFFFFFFFF)
    return table


CRC32C_TABLE = _crc32c_table()


def crc32c(chunks):
    crc = 0xFFFFFFFF
    for chunk in chunks:
        for value in bytearray(chunk):
            crc = CRC32C_TABLE[(crc ^ value) & 0xFF] ^ (crc >> 8)
    return (crc ^ 0xFFFFFFFF) & 0xFFFFFFFF


def discover_segments(paths):
    result = []
    seen = set()
    for supplied in paths:
        path = os.path.abspath(os.path.expanduser(supplied))
        if os.path.isdir(path):
            nested = os.path.join(path, "pg_wal")
            directory = nested if os.path.isdir(nested) else path
            candidates = [
                os.path.join(directory, name)
                for name in sorted(os.listdir(directory))
                if WAL_NAME_RE.match(name)
            ]
        elif os.path.isfile(path):
            candidates = [path]
        else:
            raise WalFormatError("input does not exist: %s" % supplied)
        for candidate in candidates:
            real = os.path.realpath(candidate)
            if real not in seen:
                seen.add(real)
                result.append(real)
    if not result:
        raise WalFormatError("no WAL segment files found")
    return result


def _detect_format(data, path):
    if len(data) < LONG_PAGE_HEADER:
        raise WalFormatError("%s is too short for a WAL long page header" % path)
    candidates = []
    recognized_magic = False
    # Try both byte orders. The long page header provides segment geometry
    # and the base LSN.
    for endian, label in (("<", "little"), (">", "big")):
        magic, info, timeline, pageaddr, remaining = struct.unpack_from(
            endian + "HHIQI", data, 0
        )
        profile = FORMAT_PROFILES.get(magic)
        if profile is None:
            continue
        recognized_magic = True
        if (
            info & ~profile["page_all_flags"]
            or not info & XLP_LONG_HEADER
        ):
            continue
        system_id, segment_size, block_size = struct.unpack_from(
            endian + "QII", data, SHORT_PAGE_HEADER
        )
        if (
            timeline == 0
            or not _is_power_of_two(segment_size)
            or segment_size < 1024 * 1024
            or segment_size > 1024 * 1024 * 1024
            or not _is_power_of_two(block_size)
            or block_size < 512
            or block_size > 65536
            or len(data) > segment_size
        ):
            continue
        score = 0
        score += 3 if block_size == 8192 else 0
        score += 2 if len(data) == segment_size else 0
        score += 2 if pageaddr % segment_size == 0 else 0
        candidates.append(
            (
                score,
                {
                    "endian": endian,
                    "byte_order": label,
                    "magic": magic,
                    "timeline": timeline,
                    "pageaddr": pageaddr,
                    "remaining": remaining,
                    "system_id": system_id,
                    "segment_size": segment_size,
                    "block_size": block_size,
                    "profile": profile,
                },
            )
        )
    if not candidates:
        if not recognized_magic:
            little_magic = struct.unpack_from("<H", data, 0)[0]
            big_magic = struct.unpack_from(">H", data, 0)[0]
            supported = ", ".join(
                "0x%04X" % magic for magic in sorted(FORMAT_PROFILES)
            )
            raise WalFormatError(
                "%s has unsupported WAL page magic 0x%04X"
                " (byte-swapped 0x%04X); supported values are %s"
                % (path, little_magic, big_magic, supported)
            )
        raise WalFormatError("%s has no recognizable WAL long page header" % path)
    return sorted(candidates, key=lambda item: item[0], reverse=True)[0][1]


class WalParser(object):
    def __init__(self, paths, validate_crc=True, retain_record_details=True):
        self.paths = discover_segments(paths)
        self.validate_crc = validate_crc
        self.retain_record_details = retain_record_details
        self.segments = []
        self.pages = []
        self.records = []
        self.regions = []
        self.diagnostics = []
        self._page_by_lsn = {}
        self._coverage_by_page = {}
        self._region_id = 0

    def parse(self):
        # Index pages before records because a record can cross page and
        # segment boundaries.
        for index, path in enumerate(self.paths):
            self._load_segment(index, path)
        self.segments.sort(key=lambda item: (item["base_lsn_value"], item["name"]))
        for index, segment in enumerate(self.segments):
            segment["id"] = index
            for page in segment["_pages"]:
                page["segment_id"] = index
                page["id"] = len(self.pages)
                self.pages.append(page)
                if page["valid"]:
                    self._page_by_lsn[page["lsn_value"]] = page
                    self._add_region(
                        index,
                        "page-header",
                        page["file_offset"],
                        page["header_size"],
                        "WAL page header",
                        page_id=page["id"],
                        details={
                            "flags": page["flag_names"],
                            "remaining_length": page["remaining_length"],
                        },
                    )

        # Only contiguous compatible segments can satisfy record continuations.
        for group in self._segment_groups():
            self._parse_group(group)
        # Classify remaining gaps after records and proven padding are known.
        self._fill_unclassified_ranges()

        for segment in self.segments:
            segment["page_count"] = len(segment["_pages"])
            segment["record_count"] = sum(
                1 for record in self.records if record["segment_id"] == segment["id"]
            )
            segment["padding_bytes"] = sum(
                record["alignment_padding"]
                for record in self.records
                if record["alignment_segment_id"] == segment["id"]
            )
            segment["zero_fill_bytes"] = sum(
                region["size"]
                for region in self.regions
                if region["segment_id"] == segment["id"]
                and region["kind"] == "zero-fill"
            )
            del segment["_data"]
            del segment["_pages"]
            del segment["_endian"]
            del segment["_profile"]

        crc_failures = sum(
            1 for record in self.records if record["crc_valid"] is False
        )
        crc_unchecked = sum(
            1 for record in self.records if record["crc_valid"] is None
        )
        return {
            "schema_version": 1,
            "created_at": datetime.datetime.utcnow().replace(microsecond=0).isoformat()
            + "Z",
            "summary": {
                "segment_count": len(self.segments),
                "page_count": len(self.pages),
                "record_count": len(self.records),
                "record_bytes": sum(r["total_length"] for r in self.records),
                "full_page_images": sum(r["full_page_images"] for r in self.records),
                "full_page_image_bytes": sum(
                    r["full_page_image_bytes"] for r in self.records
                ),
                "padding_bytes": sum(
                    r["alignment_padding"] for r in self.records
                ),
                "crc_failures": crc_failures,
                "crc_unchecked": crc_unchecked,
            },
            "segments": self.segments,
            "pages": self.pages,
            "records": self.records,
            "regions": self.regions,
            "diagnostics": self.diagnostics,
            "decoder": {"available": False, "version": None, "message": None},
        }

    def _load_segment(self, original_id, path):
        with open(path, "rb") as stream:
            data = stream.read()
        detected = _detect_format(data, path)
        segment = {
            "id": original_id,
            "name": os.path.basename(path),
            "path": path,
            "size": len(data),
            "declared_size": detected["segment_size"],
            "block_size": detected["block_size"],
            "magic": "0x%04X" % detected["magic"],
            "magic_value": detected["magic"],
            "format_version": detected["profile"]["version"],
            "byte_order": detected["byte_order"],
            "timeline": detected["timeline"],
            "base_lsn": format_lsn(detected["pageaddr"]),
            "base_lsn_value": detected["pageaddr"],
            "system_id": str(detected["system_id"]),
            "partial": len(data) < detected["segment_size"]
            or path.endswith(".partial"),
            "_data": data,
            "_endian": detected["endian"],
            "_profile": detected["profile"],
            "_pages": [],
        }
        self._parse_pages(segment)
        self.segments.append(segment)

    def _parse_pages(self, segment):
        data = segment["_data"]
        block_size = segment["block_size"]
        endian = segment["_endian"]
        profile = segment["_profile"]
        magic_expected = segment["magic_value"]
        for page_index, file_offset in enumerate(range(0, len(data), block_size)):
            available = min(block_size, len(data) - file_offset)
            page = {
                "id": -1,
                "segment_id": segment["id"],
                "index": page_index,
                "file_offset": file_offset,
                "size": available,
                "lsn": format_lsn(segment["base_lsn_value"] + file_offset),
                "lsn_value": segment["base_lsn_value"] + file_offset,
                "valid": False,
                "header_size": 0,
                "timeline": None,
                "flags": 0,
                "flag_names": [],
                "remaining_length": 0,
            }
            if available < SHORT_PAGE_HEADER:
                self._diagnostic(
                    "warning",
                    "short-page",
                    "Page %d is shorter than a WAL page header" % page_index,
                    segment_id=segment["id"],
                    file_offset=file_offset,
                )
                segment["_pages"].append(page)
                continue
            header = data[file_offset : file_offset + SHORT_PAGE_HEADER]
            if not any(bytearray(header)):
                segment["_pages"].append(page)
                continue
            magic, info, timeline, pageaddr, remaining = struct.unpack_from(
                endian + "HHIQI", data, file_offset
            )
            header_size = (
                LONG_PAGE_HEADER if info & XLP_LONG_HEADER else SHORT_PAGE_HEADER
            )
            valid = (
                magic == magic_expected
                and info & ~profile["page_all_flags"] == 0
                and pageaddr == page["lsn_value"]
                and available >= header_size
            )
            names = []
            if info & XLP_FIRST_IS_CONTRECORD:
                names.append("continuation")
            if info & XLP_LONG_HEADER:
                names.append("long-header")
            if (
                profile["page_backup_removable_flag"]
                and info & profile["page_backup_removable_flag"]
            ):
                names.append("backup-removable")
            if info & profile["page_overwrite_flag"]:
                names.append("overwrite-continuation")
            page.update(
                {
                    "valid": valid,
                    "header_size": header_size if valid else 0,
                    "timeline": timeline,
                    "flags": info,
                    "flag_names": names,
                    "remaining_length": remaining,
                }
            )
            if not valid:
                self._diagnostic(
                    "error",
                    "invalid-page-header",
                    "Invalid WAL page header at file offset 0x%X" % file_offset,
                    segment_id=segment["id"],
                    file_offset=file_offset,
                )
            segment["_pages"].append(page)

    def _segment_groups(self):
        groups = []
        current = []
        for segment in self.segments:
            if current:
                previous = current[-1]
                contiguous = (
                    previous["base_lsn_value"] + previous["declared_size"]
                    == segment["base_lsn_value"]
                    and previous["block_size"] == segment["block_size"]
                    and previous["magic_value"] == segment["magic_value"]
                    and previous["byte_order"] == segment["byte_order"]
                )
                if not contiguous:
                    groups.append(current)
                    current = []
            current.append(segment)
        if current:
            groups.append(current)
        return groups

    def _normalize_record_start(self, lsn):
        page = self._page_by_lsn.get(lsn - lsn % self._block_size_for_lsn(lsn))
        if page is None:
            return None
        page_start = page["lsn_value"]
        data_start = page_start + page["header_size"]
        if lsn == page_start:
            return data_start
        if lsn < data_start:
            return None
        return lsn

    def _block_size_for_lsn(self, lsn):
        for segment in self.segments:
            start = segment["base_lsn_value"]
            if start <= lsn < start + segment["size"]:
                return segment["block_size"]
        return 8192

    def _parse_group(self, group):
        first = group[0]
        first_page = first["_pages"][0]
        if not first_page["valid"]:
            return
        current = first_page["lsn_value"] + first_page["header_size"]
        # A supplied segment group may begin in the middle of a record.
        # Consume that continuation before looking for the first record header.
        if first_page["flags"] & XLP_FIRST_IS_CONTRECORD:
            try:
                _, fragments, end_lsn = self._read_logical(
                    current, first_page["remaining_length"], check_continuations=False
                )
                self._regions_for_fragments(
                    fragments,
                    0,
                    first_page["remaining_length"],
                    "continuation",
                    "Record continuation from previous segment",
                )
                current = align(end_lsn)
            except WalFormatError as error:
                self._diagnostic(
                    "warning",
                    "incomplete-continuation",
                    str(error),
                    segment_id=first["id"],
                    file_offset=first_page["header_size"],
                )
                return

        group_end = group[-1]["base_lsn_value"] + group[-1]["size"]
        while current < group_end:
            normalized = self._normalize_record_start(current)
            if normalized is None:
                break
            current = normalized
            try:
                prefix, _, _ = self._read_logical(
                    current, 4, check_continuations=False
                )
            except WalFormatError:
                break
            total_length = struct.unpack(first["_endian"] + "I", prefix)[0]
            if total_length == 0:
                break
            if total_length < RECORD_HEADER or total_length > MAX_RECORD_SIZE:
                segment, offset = self._locate_lsn(current)
                self._diagnostic(
                    "warning",
                    "invalid-record-length",
                    "Invalid record length %d at %s"
                    % (total_length, format_lsn(current)),
                    segment_id=segment["id"] if segment else None,
                    file_offset=offset,
                )
                break
            try:
                record_data, fragments, end_lsn = self._read_logical(
                    current, total_length, check_continuations=True
                )
            except WalFormatError as error:
                segment, offset = self._locate_lsn(current)
                self._diagnostic(
                    "warning",
                    "incomplete-record",
                    str(error),
                    segment_id=segment["id"] if segment else None,
                    file_offset=offset,
                )
                break
            record = self._decode_record(current, record_data, fragments, first)
            self.records.append(record)
            self._cover_fragments(record["fragments"])
            padded_end = align(end_lsn)
            record["alignment_padding"] = padded_end - end_lsn
            record["alignment_segment_id"] = record["fragments"][-1]["segment_id"]
            if padded_end > end_lsn:
                try:
                    _, padding_fragments, _ = self._read_logical(
                        end_lsn,
                        padded_end - end_lsn,
                        check_continuations=False,
                    )
                    self._cover_fragments(padding_fragments)
                    record["alignment_segment_id"] = padding_fragments[-1][
                        "segment_id"
                    ]
                except WalFormatError:
                    pass
            current = padded_end

    def _locate_lsn(self, lsn):
        for segment in self.segments:
            start = segment["base_lsn_value"]
            if start <= lsn < start + segment["size"]:
                return segment, lsn - start
        return None, None

    def _read_logical(self, start_lsn, length, check_continuations):
        result = bytearray()
        fragments = []
        position = start_lsn
        remaining = length
        logical_offset = 0
        first_fragment = True
        # WAL page headers interrupt physical storage but are not record bytes.
        # Preserve fragments so logical offsets can be mapped back to files.
        while remaining:
            segment, file_offset = self._locate_lsn(position)
            if segment is None:
                raise WalFormatError(
                    "record at %s continues outside supplied segments"
                    % format_lsn(start_lsn)
                )
            block_size = segment["block_size"]
            page_lsn = position - position % block_size
            page = self._page_by_lsn.get(page_lsn)
            if page is None or not page["valid"]:
                raise WalFormatError(
                    "record at %s reaches an invalid WAL page at %s"
                    % (format_lsn(start_lsn), format_lsn(page_lsn))
                )
            data_start = page_lsn + page["header_size"]
            if position == page_lsn:
                position = data_start
                segment, file_offset = self._locate_lsn(position)
            if position < data_start:
                raise WalFormatError("record data overlaps a WAL page header")
            if not first_fragment and check_continuations:
                if not page["flags"] & XLP_FIRST_IS_CONTRECORD:
                    raise WalFormatError(
                        "record at %s has no continuation flag at %s"
                        % (format_lsn(start_lsn), format_lsn(page_lsn))
                    )
                if page["remaining_length"] != remaining:
                    raise WalFormatError(
                        "record at %s expected continuation length %d, found %d"
                        % (
                            format_lsn(start_lsn),
                            remaining,
                            page["remaining_length"],
                        )
                    )
            page_end = min(page_lsn + block_size, segment["base_lsn_value"] + segment["size"])
            take = min(remaining, page_end - position)
            if take <= 0:
                raise WalFormatError("record has no readable bytes at page boundary")
            offset = position - segment["base_lsn_value"]
            result.extend(segment["_data"][offset : offset + take])
            fragments.append(
                {
                    "segment_id": segment["id"],
                    "file_offset": offset,
                    "lsn": format_lsn(position),
                    "lsn_value": position,
                    "logical_offset": logical_offset,
                    "size": take,
                    "page_id": page["id"],
                }
            )
            position += take
            logical_offset += take
            remaining -= take
            first_fragment = False
        return bytes(result), fragments, position

    def _decode_record(self, lsn, data, fragments, format_segment):
        endian = format_segment["_endian"]
        total_length, xid, previous, info, rmid, stored_crc = struct.unpack_from(
            endian + "IIQBB2xI", data, 0
        )
        calculated_crc = (
            crc32c((data[RECORD_HEADER:], data[:20]))
            if self.validate_crc
            else None
        )
        record_id = len(self.records)
        segment, file_offset = self._locate_lsn(lsn)
        profile = format_segment["_profile"]
        components, blocks, main_length, decode_error = self.decode_layout(
            data, endian, profile, format_segment["block_size"]
        )
        rmgr_names = profile["rmgr_names"]
        if rmid < len(rmgr_names):
            rmgr = rmgr_names[rmid]
        elif (
            profile["custom_rmgr_min"] is not None
            and rmid >= profile["custom_rmgr_min"]
        ):
            rmgr = "custom-%d" % rmid
        else:
            rmgr = "unknown-%d" % rmid
        record = {
            "id": record_id,
            "segment_id": segment["id"],
            "file_offset": file_offset,
            "lsn": format_lsn(lsn),
            "lsn_value": lsn,
            "end_lsn": format_lsn(fragments[-1]["lsn_value"] + fragments[-1]["size"]),
            "total_length": total_length,
            "physical_span": fragments[-1]["lsn_value"]
            + fragments[-1]["size"]
            - lsn,
            "xid": xid,
            "previous_lsn": format_lsn(previous),
            "previous_lsn_value": previous,
            "info": info,
            "rmid": rmid,
            "rmgr": rmgr,
            "crc": "0x%08X" % stored_crc,
            "calculated_crc": (
                "0x%08X" % calculated_crc if calculated_crc is not None else None
            ),
            "crc_valid": (
                stored_crc == calculated_crc if calculated_crc is not None else None
            ),
            "crc_source": "native" if calculated_crc is not None else None,
            "fragments": fragments,
            "block_count": len(blocks),
            "full_page_images": sum(1 for block in blocks if block["has_image"]),
            "full_page_image_bytes": sum(
                block["image_length"] for block in blocks if block["has_image"]
            ),
            "main_data_length": main_length,
            "decode_error": decode_error,
            "record_type": None,
            "description": None,
            "resource_manager_length": None,
        }
        if self.retain_record_details:
            record["components"] = components
            record["blocks"] = blocks
        if calculated_crc is not None and stored_crc != calculated_crc:
            self._diagnostic(
                "error",
                "crc-mismatch",
                "CRC mismatch for record at %s" % record["lsn"],
                segment_id=segment["id"],
                file_offset=file_offset,
                record_id=record_id,
            )
        if decode_error:
            self._diagnostic(
                "warning",
                "layout-decode",
                "Could not fully decode record at %s: %s"
                % (record["lsn"], decode_error),
                segment_id=segment["id"],
                file_offset=file_offset,
                record_id=record_id,
            )
        return record

    @classmethod
    def decode_layout(cls, data, endian, profile, block_size):
        total = len(data)
        cursor = RECORD_HEADER
        data_total = 0
        blocks = []
        main_length = 0
        components = [
            {
                "kind": "record-header",
                "label": "XLogRecord header",
                "logical_offset": 0,
                "size": RECORD_HEADER,
            }
        ]
        locator = None
        # Block reference headers precede every payload in a WAL record.
        # data_total tracks the payload sizes and identifies where headers end.
        try:
            while total - cursor > data_total:
                block_id = data[cursor]
                if not isinstance(block_id, int):
                    block_id = ord(block_id)
                header_start = cursor
                cursor += 1
                if block_id == BLOCK_ID_DATA_SHORT:
                    cls._require(data, cursor, 1)
                    main_length = data[cursor]
                    if not isinstance(main_length, int):
                        main_length = ord(main_length)
                    cursor += 1
                    data_total += main_length
                    components.append(
                        {
                            "kind": "main-data-header",
                            "label": "Short main-data header",
                            "logical_offset": header_start,
                            "size": 2,
                        }
                    )
                    break
                if block_id == BLOCK_ID_DATA_LONG:
                    cls._require(data, cursor, 4)
                    main_length = struct.unpack_from(endian + "I", data, cursor)[0]
                    cursor += 4
                    data_total += main_length
                    components.append(
                        {
                            "kind": "main-data-header",
                            "label": "Long main-data header",
                            "logical_offset": header_start,
                            "size": 5,
                        }
                    )
                    break
                if block_id == BLOCK_ID_ORIGIN:
                    cls._require(data, cursor, 2)
                    origin = struct.unpack_from(endian + "H", data, cursor)[0]
                    cursor += 2
                    components.append(
                        {
                            "kind": "origin-header",
                            "label": "Replication origin %d" % origin,
                            "logical_offset": header_start,
                            "size": 3,
                        }
                    )
                    continue
                if block_id == BLOCK_ID_TOPLEVEL_XID:
                    cls._require(data, cursor, 4)
                    top_xid = struct.unpack_from(endian + "I", data, cursor)[0]
                    cursor += 4
                    components.append(
                        {
                            "kind": "toplevel-xid-header",
                            "label": "Top-level XID %d" % top_xid,
                            "logical_offset": header_start,
                            "size": 5,
                        }
                    )
                    continue
                if block_id > MAX_BLOCK_ID:
                    raise WalFormatError("invalid block ID %d" % block_id)
                cls._require(data, cursor, 3)
                fork_flags = data[cursor]
                if not isinstance(fork_flags, int):
                    fork_flags = ord(fork_flags)
                data_length = struct.unpack_from(endian + "H", data, cursor + 1)[0]
                cursor += 3
                components.append(
                    {
                        "kind": "block-header",
                        "label": "Block reference #%d header" % block_id,
                        "logical_offset": header_start,
                        "size": 4,
                    }
                )
                has_image = bool(fork_flags & BKPBLOCK_HAS_IMAGE)
                has_data = bool(fork_flags & BKPBLOCK_HAS_DATA)
                block = {
                    "id": block_id,
                    "fork": FORK_NAMES[fork_flags & BKPBLOCK_FORK_MASK]
                    if (fork_flags & BKPBLOCK_FORK_MASK) < len(FORK_NAMES)
                    else "fork-%d" % (fork_flags & BKPBLOCK_FORK_MASK),
                    "flags": fork_flags,
                    "has_image": has_image,
                    "has_data": has_data,
                    "will_init": bool(fork_flags & BKPBLOCK_WILL_INIT),
                    "same_relation": bool(fork_flags & BKPBLOCK_SAME_REL),
                    "data_length": data_length,
                    "image_length": 0,
                    "image_hole_offset": 0,
                    "image_hole_length": 0,
                    "image_compression": None,
                    "image_apply": False,
                    "relation": None,
                    "block_number": None,
                }
                if has_data != (data_length > 0):
                    raise WalFormatError(
                        "block %d has inconsistent data flags" % block_id
                    )
                data_total += data_length
                if has_image:
                    image_start = cursor
                    cls._require(data, cursor, 5)
                    image_length, hole_offset, image_info = struct.unpack_from(
                        endian + "HHB", data, cursor
                    )
                    cursor += 5
                    if image_info & ~profile["image_all_flags"]:
                        raise WalFormatError(
                            "block %d has invalid image flags 0x%02X"
                            % (block_id, image_info)
                        )
                    hole_length = 0
                    compression = [
                        name
                        for flag, name in profile["image_compression_methods"]
                        if image_info & flag
                    ]
                    if len(compression) > 1:
                        raise WalFormatError(
                            "block %d has multiple image compression methods"
                            % block_id
                        )
                    compression = compression[0] if compression else None
                    if compression and image_info & BKPIMAGE_HAS_HOLE:
                        cls._require(data, cursor, 2)
                        hole_length = struct.unpack_from(endian + "H", data, cursor)[0]
                        cursor += 2
                    elif not compression and image_info & BKPIMAGE_HAS_HOLE:
                        hole_length = block_size - image_length
                        if hole_length < 0:
                            raise WalFormatError(
                                "block %d image is larger than block size"
                                % block_id
                            )
                    block.update(
                        {
                            "image_length": image_length,
                            "image_hole_offset": hole_offset,
                            "image_hole_length": hole_length,
                            "image_compression": compression,
                            "image_apply": bool(
                                image_info & profile["image_apply_flag"]
                            ),
                        }
                    )
                    data_total += image_length
                    components.append(
                        {
                            "kind": "image-header",
                            "label": "Block %d full-page image header" % block_id,
                            "logical_offset": image_start,
                            "size": cursor - image_start,
                        }
                    )
                if not fork_flags & BKPBLOCK_SAME_REL:
                    locator_start = cursor
                    cls._require(data, cursor, 12)
                    locator = struct.unpack_from(endian + "III", data, cursor)
                    cursor += 12
                    components.append(
                        {
                            "kind": "relation-locator",
                            "label": "Relation %d/%d/%d" % locator,
                            "logical_offset": locator_start,
                            "size": 12,
                        }
                    )
                elif locator is None:
                    raise WalFormatError(
                        "block %d uses SAME_REL without a previous relation" % block_id
                    )
                block_number_start = cursor
                cls._require(data, cursor, 4)
                block_number = struct.unpack_from(endian + "I", data, cursor)[0]
                cursor += 4
                block["relation"] = {
                    "tablespace": locator[0],
                    "database": locator[1],
                    "relation": locator[2],
                }
                block["block_number"] = block_number
                components.append(
                    {
                        "kind": "block-number",
                        "label": "Block %d number" % block_id,
                        "logical_offset": block_number_start,
                        "size": 4,
                    }
                )
                blocks.append(block)

            if total - cursor != data_total:
                raise WalFormatError(
                    "fragment lengths account for %d bytes, but %d remain"
                    % (data_total, total - cursor)
                )
            # Payloads follow the metadata: image and block data for each block,
            # followed by the resource manager main data.
            payload = cursor
            for block in blocks:
                if block["has_image"]:
                    components.append(
                        {
                            "kind": "full-page-image",
                            "label": "Block %d full-page image" % block["id"],
                            "logical_offset": payload,
                            "size": block["image_length"],
                        }
                    )
                    payload += block["image_length"]
                if block["has_data"]:
                    components.append(
                        {
                            "kind": "block-data",
                            "label": "Block %d data" % block["id"],
                            "logical_offset": payload,
                            "size": block["data_length"],
                        }
                    )
                    payload += block["data_length"]
            if main_length:
                components.append(
                    {
                        "kind": "main-data",
                        "label": "Resource-manager main data",
                        "logical_offset": payload,
                        "size": main_length,
                    }
                )
                payload += main_length
            if payload != total:
                raise WalFormatError(
                    "decoded payload ends at %d, record ends at %d" % (payload, total)
                )
            return components, blocks, main_length, None
        except (IndexError, struct.error, WalFormatError) as error:
            consumed = min(cursor, total)
            if consumed < total:
                components.append(
                    {
                        "kind": "record-data",
                        "label": "Undecoded record data",
                        "logical_offset": consumed,
                        "size": total - consumed,
                    }
                )
            return components, blocks, main_length, str(error)

    @staticmethod
    def _require(data, offset, size):
        if offset + size > len(data):
            raise WalFormatError("record ends inside a fragment header")

    def _cover_fragments(self, fragments):
        for fragment in fragments:
            self._coverage_by_page.setdefault(fragment["page_id"], []).append(
                (
                    fragment["file_offset"],
                    fragment["file_offset"] + fragment["size"],
                )
            )

    def _regions_for_fragments(
        self,
        fragments,
        logical_offset,
        size,
        kind,
        label,
        record_id=None,
    ):
        logical_end = logical_offset + size
        for fragment in fragments:
            start = max(logical_offset, fragment["logical_offset"])
            end = min(
                logical_end, fragment["logical_offset"] + fragment["size"]
            )
            if start >= end:
                continue
            self._add_region(
                fragment["segment_id"],
                kind,
                fragment["file_offset"] + start - fragment["logical_offset"],
                end - start,
                label,
                record_id=record_id,
                page_id=fragment["page_id"],
                details={
                    "logical_offset": start,
                    "fragmented": len(fragments) > 1,
                },
            )

    def _add_region(
        self,
        segment_id,
        kind,
        file_offset,
        size,
        label,
        record_id=None,
        page_id=None,
        details=None,
    ):
        if size <= 0:
            return
        if page_id is not None and kind not in (
            "page-header",
            "zero-fill",
            "unparsed",
        ):
            self._coverage_by_page.setdefault(page_id, []).append(
                (file_offset, file_offset + size)
            )
        self.regions.append(
            {
                "id": self._region_id,
                "segment_id": segment_id,
                "kind": kind,
                "file_offset": file_offset,
                "size": size,
                "label": label,
                "record_id": record_id,
                "page_id": page_id,
                "details": details or {},
            }
        )
        self._region_id += 1

    def _fill_unclassified_ranges(self):
        # Merge known coverage before deciding whether each remaining range
        # is zero fill or unparsed data.
        for segment in self.segments:
            for page in segment["_pages"]:
                page_start = page["file_offset"]
                page_end = page_start + page["size"]
                if not page["valid"]:
                    raw = segment["_data"][page_start:page_end]
                    kind = "zero-fill" if not any(bytearray(raw)) else "unparsed"
                    self._add_region(
                        segment["id"],
                        kind,
                        page_start,
                        page["size"],
                        "Zero-filled page" if kind == "zero-fill" else "Unparsed bytes",
                        page_id=page["id"],
                    )
                    continue
                data_start = page_start + page["header_size"]
                intervals = []
                for covered_start, covered_end in self._coverage_by_page.get(
                    page["id"], []
                ):
                    start = max(data_start, covered_start)
                    end = min(page_end, covered_end)
                    if start < end:
                        intervals.append((start, end))
                intervals.sort()
                merged = []
                for start, end in intervals:
                    if merged and start <= merged[-1][1]:
                        merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                    else:
                        merged.append((start, end))
                cursor = data_start
                for start, end in merged + [(page_end, page_end)]:
                    if cursor < start:
                        raw = segment["_data"][cursor:start]
                        kind = "zero-fill" if not any(bytearray(raw)) else "unparsed"
                        self._add_region(
                            segment["id"],
                            kind,
                            cursor,
                            start - cursor,
                            "Zero-filled WAL space"
                            if kind == "zero-fill"
                            else "Unparsed WAL bytes",
                            page_id=page["id"],
                        )
                    cursor = max(cursor, end)

    def _diagnostic(
        self,
        severity,
        code,
        message,
        segment_id=None,
        file_offset=None,
        record_id=None,
    ):
        self.diagnostics.append(
            {
                "severity": severity,
                "code": code,
                "message": message,
                "segment_id": segment_id,
                "file_offset": file_offset,
                "record_id": record_id,
            }
        )


def parse_segments(paths, validate_crc=True, retain_record_details=True):
    return WalParser(
        paths,
        validate_crc=validate_crc,
        retain_record_details=retain_record_details,
    ).parse()
