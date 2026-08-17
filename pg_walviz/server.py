"""Local HTTP server and command line entry point for pg_walviz."""

from __future__ import print_function

import argparse
import json
import mimetypes
import os
import re
import sys
import threading
import webbrowser
from array import array
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .decoder import enrich_snapshot, resolve_pg_waldump
from .parser import (
    FORMAT_PROFILES,
    RECORD_HEADER,
    WalFormatError,
    WalParser,
    crc32c,
    parse_segments,
)


RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
HEATMAP_MAX_BINS = 256
DEFAULT_FRAGMENT_LIMIT = 200
MAX_FRAGMENT_LIMIT = 1000


def parse_range(value, size):
    if not value:
        return None
    match = RANGE_RE.match(value.strip())
    if not match or "," in value:
        raise ValueError("unsupported Range header")
    first, last = match.groups()
    if not first and not last:
        raise ValueError("empty Range header")
    if not first:
        length = int(last)
        if length <= 0:
            raise ValueError("invalid suffix range")
        start = max(0, size - length)
        end = size - 1
    else:
        start = int(first)
        end = int(last) if last else size - 1
    if start >= size or start > end:
        raise IndexError("range is outside the file")
    return start, min(end, size - 1)


def viewer_directory():
    return os.path.join(os.path.dirname(__file__), "viewer")


def compact_fragment(fragment):
    return {
        "segment_id": fragment["segment_id"],
        "page_id": fragment["page_id"],
        "file_offset": fragment["file_offset"],
        "size": fragment["size"],
    }


def compact_record(record):
    return {
        "id": record["id"],
        "segment_id": record["segment_id"],
        "file_offset": record["file_offset"],
        "lsn": record["lsn"],
        "lsn_value": record["lsn_value"],
        "total_length": record["total_length"],
        "physical_span": record["physical_span"],
        "alignment_padding": record["alignment_padding"],
        "xid": record["xid"],
        "previous_lsn": record["previous_lsn"],
        "info": record["info"],
        "rmid": record["rmid"],
        "rmgr": record["rmgr"],
        "crc_valid": record["crc_valid"],
        "record_type": record["record_type"],
        "description": record["description"],
        "block_count": record["block_count"],
        "full_page_images": record["full_page_images"],
        "main_data_length": record["main_data_length"],
        "fragments": [
            compact_fragment(fragment) for fragment in record["fragments"]
        ],
    }


def _new_spatial_heatmap(segment, page_start, page_end, max_bins):
    if max_bins < 1:
        raise ValueError("heatmap bin count must be positive")
    if (
        page_start < 0
        or page_end < page_start
        or page_end >= segment["page_count"]
    ):
        raise IndexError("unknown page range")

    page_count = page_end - page_start + 1
    pages_per_bin = max(1, (page_count + max_bins - 1) // max_bins)
    bin_count = (page_count + pages_per_bin - 1) // pages_per_bin
    file_offset = page_start * segment["block_size"]
    end = min(segment["size"], (page_end + 1) * segment["block_size"])
    return {
        "page_start": page_start,
        "page_end": page_end,
        "page_count": page_count,
        "file_offset": file_offset,
        "size": max(0, end - file_offset),
        "bin_count": bin_count,
        "pages_per_bin": pages_per_bin,
        "bin_size": pages_per_bin * segment["block_size"],
        "_rows": {},
    }


def _add_record_to_spatial_heatmap(heatmap, segment, record):
    view_start = heatmap["file_offset"]
    view_end = view_start + heatmap["size"]
    touched = set()
    # Count physical overlap, while counting a record only once in each bin
    # when it has multiple fragments there.
    for fragment in record["fragments"]:
        if fragment["segment_id"] != segment["id"]:
            continue
        start = max(view_start, fragment["file_offset"])
        end = min(
            view_end,
            segment["size"],
            fragment["file_offset"] + fragment["size"],
        )
        if start >= end:
            continue
        row = heatmap["_rows"].setdefault(
            record["rmid"],
            {
                "rmid": record["rmid"],
                "rmgr": record["rmgr"],
                "total_bytes": 0,
                "bytes": [0] * heatmap["bin_count"],
                "records": [0] * heatmap["bin_count"],
                "first_offsets": [-1] * heatmap["bin_count"],
            },
        )
        first_bin = min(
            heatmap["bin_count"] - 1,
            (start - view_start) // heatmap["bin_size"],
        )
        last_bin = min(
            heatmap["bin_count"] - 1,
            (max(start, end - 1) - view_start) // heatmap["bin_size"],
        )
        for bin_index in range(first_bin, last_bin + 1):
            bin_start = view_start + bin_index * heatmap["bin_size"]
            bin_end = min(view_end, bin_start + heatmap["bin_size"])
            overlap_start = max(start, bin_start)
            overlap = max(0, min(end, bin_end) - overlap_start)
            if not overlap:
                continue
            row["bytes"][bin_index] += overlap
            row["total_bytes"] += overlap
            if (
                row["first_offsets"][bin_index] < 0
                or overlap_start < row["first_offsets"][bin_index]
            ):
                row["first_offsets"][bin_index] = overlap_start
            touched.add(bin_index)

    if touched:
        row = heatmap["_rows"][record["rmid"]]
        for bin_index in touched:
            row["records"][bin_index] += 1


def _finish_spatial_heatmap(heatmap):
    rows = list(heatmap.pop("_rows").values())
    rows.sort(key=lambda row: (-row["total_bytes"], row["rmgr"].lower()))
    heatmap["rows"] = rows
    return heatmap


def build_spatial_heatmaps(snapshot, max_bins=HEATMAP_MAX_BINS):
    segments = {segment["id"]: segment for segment in snapshot["segments"]}
    heatmaps = {
        segment["id"]: _new_spatial_heatmap(
            segment,
            0,
            segment["page_count"] - 1,
            max_bins,
        )
        for segment in snapshot["segments"]
    }

    for record in snapshot["records"]:
        segment_ids = {
            fragment["segment_id"] for fragment in record["fragments"]
        }
        for segment_id in segment_ids:
            _add_record_to_spatial_heatmap(
                heatmaps[segment_id],
                segments[segment_id],
                record,
            )

    for segment_id, heatmap in heatmaps.items():
        heatmaps[segment_id] = _finish_spatial_heatmap(heatmap)
    return heatmaps


def build_record_statistics(snapshot):
    segment_rows = {
        segment["id"]: {} for segment in snapshot["segments"]
    }
    all_rows = {}

    for record in snapshot["records"]:
        fpi_bytes = record.get("full_page_image_bytes", 0)
        record_bytes = max(0, record["total_length"] - fpi_bytes)
        for rows in (segment_rows[record["segment_id"]], all_rows):
            row = rows.setdefault(
                record["rmid"],
                {
                    "rmid": record["rmid"],
                    "rmgr": record["rmgr"],
                    "record_count": 0,
                    "record_bytes": 0,
                    "fpi_bytes": 0,
                    "combined_bytes": 0,
                },
            )
            row["record_count"] += 1
            row["record_bytes"] += record_bytes
            row["fpi_bytes"] += fpi_bytes
            row["combined_bytes"] += record["total_length"]

    def finalize(rows):
        result = list(rows.values())
        result.sort(
            key=lambda row: (-row["combined_bytes"], row["rmgr"].lower())
        )
        return {
            "record_count": sum(row["record_count"] for row in result),
            "record_bytes": sum(row["record_bytes"] for row in result),
            "fpi_bytes": sum(row["fpi_bytes"] for row in result),
            "combined_bytes": sum(row["combined_bytes"] for row in result),
            "rows": result,
        }

    return {
        "all": finalize(all_rows),
        "segments": {
            segment_id: finalize(rows)
            for segment_id, rows in segment_rows.items()
        },
    }


def public_snapshot(snapshot, heatmaps=None, statistics=None):
    # Keep startup metadata compact. Fragment rows and record layouts are
    # requested only when needed.
    heatmaps = heatmaps or build_spatial_heatmaps(snapshot)
    statistics = statistics or build_record_statistics(snapshot)
    segments = []
    for segment in snapshot["segments"]:
        item = dict(segment)
        item["heatmap"] = heatmaps[segment["id"]]
        item["statistics"] = statistics["segments"][segment["id"]]
        segments.append(item)
    compact_kinds = {
        "continuation",
        "unparsed",
        "zero-fill",
    }
    regions = [
        {
            "id": region["id"],
            "segment_id": region["segment_id"],
            "kind": region["kind"],
            "file_offset": region["file_offset"],
            "size": region["size"],
            "label": region["label"],
            "record_id": region["record_id"],
            "page_id": region["page_id"],
        }
        for region in snapshot["regions"]
        if region["kind"] in compact_kinds
    ]
    return {
        "schema_version": 5,
        "created_at": snapshot["created_at"],
        "summary": snapshot["summary"],
        "segments": segments,
        "pages": snapshot["pages"],
        "regions": regions,
        "diagnostics": snapshot["diagnostics"],
        "decoder": snapshot["decoder"],
        "statistics": statistics["all"],
        "resource_managers": sorted(
            {record["rmgr"] for record in snapshot["records"]}
        ),
    }


def read_record_data(record, segment_paths):
    data = bytearray()
    for fragment in record["fragments"]:
        path = segment_paths[fragment["segment_id"]]
        with open(path, "rb") as stream:
            stream.seek(fragment["file_offset"])
            chunk = stream.read(fragment["size"])
        if len(chunk) != fragment["size"]:
            raise OSError("short read while loading record %d" % record["id"])
        data.extend(chunk)
    if len(data) != record["total_length"]:
        raise OSError(
            "record %d has %d bytes, expected %d"
            % (record["id"], len(data), record["total_length"])
        )
    return bytes(data)


def validate_record_crc(record, segment_paths, data=None):
    if record["crc_valid"] is not None:
        return record
    data = data if data is not None else read_record_data(record, segment_paths)
    calculated = crc32c((data[RECORD_HEADER:], data[:20]))
    record["calculated_crc"] = "0x%08X" % calculated
    record["crc_valid"] = int(record["crc"], 16) == calculated
    record["crc_source"] = "on demand"
    return record


def record_detail(record, segment, segment_paths):
    data = read_record_data(record, segment_paths)
    validate_record_crc(record, segment_paths, data=data)
    profile = FORMAT_PROFILES[segment["magic_value"]]
    endian = "<" if segment["byte_order"] == "little" else ">"
    components, blocks, main_length, decode_error = WalParser.decode_layout(
        data, endian, profile, segment["block_size"]
    )
    detail = dict(record)
    detail["components"] = components
    detail["blocks"] = blocks
    detail["main_data_length"] = main_length
    detail["decode_error"] = decode_error
    return detail


class WalvizServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, snapshot):
        self.snapshot = snapshot
        self.segment_paths = {
            segment["id"]: segment["path"] for segment in snapshot["segments"]
        }
        self.segments = {
            segment["id"]: segment for segment in snapshot["segments"]
        }
        self.pages_by_id = {page["id"]: page for page in snapshot["pages"]}
        self.pages_by_segment = {}
        for page in snapshot["pages"]:
            self.pages_by_segment.setdefault(page["segment_id"], []).append(page)
        for pages in self.pages_by_segment.values():
            pages.sort(key=lambda page: page["index"])
        # Compact integer pairs index each fragment without copying the full
        # record into every page and segment list.
        self.segment_fragment_refs = {
            segment_id: array("I") for segment_id in self.segments
        }
        self.page_fragment_refs = {
            page_id: array("I") for page_id in self.pages_by_id
        }
        for record in snapshot["records"]:
            for fragment_index, fragment in enumerate(record["fragments"]):
                reference = (record["id"], fragment_index)
                self.segment_fragment_refs[fragment["segment_id"]].extend(reference)
                self.page_fragment_refs[fragment["page_id"]].extend(reference)
        heatmaps = build_spatial_heatmaps(snapshot)
        statistics = build_record_statistics(snapshot)
        self.snapshot_bytes = json.dumps(
            public_snapshot(snapshot, heatmaps, statistics),
            separators=(",", ":"),
            sort_keys=False,
        ).encode("utf-8")
        self.record_bytes = {}
        self.record_lock = threading.Lock()
        super(WalvizServer, self).__init__(address, WalvizHandler)

    def _fragment_item(self, record_id, fragment_index):
        record = self.snapshot["records"][record_id]
        fragment = record["fragments"][fragment_index]
        page = self.pages_by_id[fragment["page_id"]]
        return {
            "record": compact_record(record),
            "fragment": compact_fragment(fragment),
            "page_index": page["index"],
        }

    @staticmethod
    def _matches(record, page, search, rmgr, fpi, crc_failure):
        if rmgr and record["rmgr"] != rmgr:
            return False
        if fpi and not record["full_page_images"]:
            return False
        if crc_failure and record["crc_valid"] is not False:
            return False
        if not search:
            return True
        text = " ".join(
            (
                str(page["index"]),
                "#%d" % record["id"],
                record["lsn"],
                record["rmgr"],
                record["record_type"] or "",
                record["description"] or "",
                str(record["xid"]),
            )
        ).lower()
        return search in text

    def spatial_heatmap(self, segment_id, page_start, page_end):
        segment = self.segments.get(segment_id)
        if segment is None:
            raise KeyError("unknown segment")
        heatmap = _new_spatial_heatmap(
            segment,
            page_start,
            page_end,
            HEATMAP_MAX_BINS,
        )
        seen_records = set()
        pages = self.pages_by_segment[segment_id]
        for page in pages[page_start:page_end + 1]:
            references = self.page_fragment_refs[page["id"]]
            for index in range(0, len(references), 2):
                record_id = references[index]
                if record_id in seen_records:
                    continue
                seen_records.add(record_id)
                _add_record_to_spatial_heatmap(
                    heatmap,
                    segment,
                    self.snapshot["records"][record_id],
                )
        return _finish_spatial_heatmap(heatmap)

    def query_fragments(
        self,
        segment_id,
        page_index=None,
        page_start=None,
        page_end=None,
        offset=0,
        limit=DEFAULT_FRAGMENT_LIMIT,
        search="",
        rmgr="",
        fpi=False,
        crc_failure=False,
    ):
        if segment_id not in self.segments:
            raise KeyError("unknown segment")
        if (page_start is None) != (page_end is None):
            raise ValueError("page range requires both endpoints")
        if page_index is not None and page_start is not None:
            raise ValueError("page and page range are mutually exclusive")

        pages = self.pages_by_segment[segment_id]
        if page_start is not None:
            if (
                page_start < 0
                or page_end < page_start
                or page_end >= len(pages)
            ):
                raise IndexError("unknown page range")
            reference_groups = [
                self.page_fragment_refs[page["id"]]
                for page in pages[page_start:page_end + 1]
            ]
        elif page_index is not None:
            if page_index < 0 or page_index >= len(pages):
                raise IndexError("unknown page")
            reference_groups = (
                self.page_fragment_refs[pages[page_index]["id"]],
            )
        else:
            reference_groups = (self.segment_fragment_refs[segment_id],)

        # Unfiltered references are already ordered, so page them without
        # constructing every result row.
        if not any((search, rmgr, fpi, crc_failure)):
            total = sum(len(references) // 2 for references in reference_groups)
            matched = []
            skip = min(offset, total)
            remaining = limit
            for references in reference_groups:
                group_count = len(references) // 2
                if skip >= group_count:
                    skip -= group_count
                    continue
                end = min(group_count, skip + remaining)
                for item_index in range(skip, end):
                    reference_index = item_index * 2
                    matched.append(
                        self._fragment_item(
                            references[reference_index],
                            references[reference_index + 1],
                        )
                    )
                remaining -= end - skip
                skip = 0
                if not remaining:
                    break
            return {"total": total, "offset": offset, "items": matched}

        matched = []
        total = 0
        for references in reference_groups:
            for index in range(0, len(references), 2):
                record_id = references[index]
                fragment_index = references[index + 1]
                record = self.snapshot["records"][record_id]
                fragment = record["fragments"][fragment_index]
                page = self.pages_by_id[fragment["page_id"]]
                if not self._matches(
                    record, page, search, rmgr, fpi, crc_failure
                ):
                    continue
                if offset <= total < offset + limit:
                    matched.append(self._fragment_item(record_id, fragment_index))
                total += 1
        return {"total": total, "offset": offset, "items": matched}

    def record_at(self, segment_id, file_offset, fallback=False):
        segment = self.segments.get(segment_id)
        if segment is None or file_offset < 0 or file_offset >= segment["size"]:
            raise IndexError("offset outside segment")
        page_index = file_offset // segment["block_size"]
        pages = self.pages_by_segment[segment_id]
        if page_index >= len(pages):
            return None
        references = self.page_fragment_refs[pages[page_index]["id"]]
        first = None
        for index in range(0, len(references), 2):
            record_id = references[index]
            fragment_index = references[index + 1]
            item = self._fragment_item(record_id, fragment_index)
            if first is None:
                first = item
            fragment = item["fragment"]
            if (
                fragment["file_offset"]
                <= file_offset
                < fragment["file_offset"] + fragment["size"]
            ):
                return item
        return first if fallback else None

    def record_payload(self, record):
        record_id = record["id"]
        # Decode layout and validate CRC once, then cache the resulting JSON.
        with self.record_lock:
            data = self.record_bytes.get(record_id)
            if data is None:
                segment = self.segments[record["segment_id"]]
                detail = record_detail(record, segment, self.segment_paths)
                data = json.dumps(detail, separators=(",", ":")).encode("utf-8")
                self.record_bytes[record_id] = data
            return data


class WalvizHandler(BaseHTTPRequestHandler):
    server_version = "pg_walviz/%s" % __version__

    def do_HEAD(self):
        self._dispatch(head_only=True)

    def do_GET(self):
        self._dispatch(head_only=False)

    def _dispatch(self, head_only):
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path == "/api/snapshot":
            return self._send_bytes(
                self.server.snapshot_bytes, "application/json", head_only
            )
        if path.startswith("/api/record/"):
            try:
                record_id = int(path.rsplit("/", 1)[1])
                record = self.server.snapshot["records"][record_id]
                if record["id"] != record_id:
                    raise KeyError
            except (ValueError, KeyError, IndexError):
                return self.send_error(404, "Unknown record")
            try:
                data = self.server.record_payload(record)
            except OSError as error:
                return self.send_error(500, str(error))
            return self._send_bytes(data, "application/json", head_only)
        if path.startswith("/api/segment/"):
            try:
                parts = path.strip("/").split("/")
                segment_id = int(parts[2])
                if len(parts) == 4 and parts[3] == "heatmap":
                    page_start = self._query_int(query, "page_start")
                    page_end = self._query_int(query, "page_end")
                    if page_start is None or page_end is None:
                        raise ValueError("missing page range")
                    result = self.server.spatial_heatmap(
                        segment_id,
                        page_start,
                        page_end,
                    )
                    data = json.dumps(
                        result, separators=(",", ":")
                    ).encode("utf-8")
                    return self._send_bytes(
                        data, "application/json", head_only
                    )
                if len(parts) == 4 and parts[3] == "fragments":
                    page = self._query_int(query, "page")
                    page_start = self._query_int(query, "page_start")
                    page_end = self._query_int(query, "page_end")
                    offset = self._query_int(query, "offset", 0)
                    limit = self._query_int(
                        query, "limit", DEFAULT_FRAGMENT_LIMIT
                    )
                    if offset < 0 or limit < 1 or limit > MAX_FRAGMENT_LIMIT:
                        raise ValueError("invalid fragment window")
                    result = self.server.query_fragments(
                        segment_id,
                        page_index=page,
                        page_start=page_start,
                        page_end=page_end,
                        offset=offset,
                        limit=limit,
                        search=self._query_text(query, "search").lower(),
                        rmgr=self._query_text(query, "rmgr"),
                        fpi=self._query_bool(query, "fpi"),
                        crc_failure=self._query_bool(query, "crc"),
                    )
                    data = json.dumps(
                        result, separators=(",", ":")
                    ).encode("utf-8")
                    return self._send_bytes(
                        data, "application/json", head_only
                    )
                if len(parts) == 4 and parts[3] == "record-at":
                    file_offset = self._query_int(query, "offset")
                    if file_offset is None:
                        raise ValueError("missing offset")
                    item = self.server.record_at(
                        segment_id,
                        file_offset,
                        fallback=self._query_bool(query, "fallback"),
                    )
                    data = json.dumps(
                        item, separators=(",", ":")
                    ).encode("utf-8")
                    return self._send_bytes(
                        data, "application/json", head_only
                    )
                if len(parts) != 3:
                    raise KeyError
                source = self.server.segment_paths[segment_id]
            except (ValueError, IndexError) as error:
                return self.send_error(400, str(error))
            except KeyError:
                return self.send_error(404, "Unknown segment")
            return self._send_file(source, "application/octet-stream", head_only)
        if path == "/":
            path = "/index.html"
        name = os.path.basename(path)
        if name not in ("index.html", "app.js", "style.css"):
            return self.send_error(404, "Not found")
        source = os.path.join(viewer_directory(), name)
        content_type = mimetypes.guess_type(source)[0] or "application/octet-stream"
        return self._send_file(source, content_type, head_only, allow_range=False)

    @staticmethod
    def _query_text(query, name):
        values = query.get(name)
        return values[0] if values else ""

    @classmethod
    def _query_int(cls, query, name, default=None):
        value = cls._query_text(query, name)
        return int(value) if value else default

    @classmethod
    def _query_bool(cls, query, name):
        return cls._query_text(query, name) in ("1", "true", "yes")

    def _send_file(self, path, content_type, head_only, allow_range=True):
        size = os.path.getsize(path)
        selected = None
        if allow_range:
            try:
                selected = parse_range(self.headers.get("Range"), size)
            except ValueError:
                return self.send_error(400, "Invalid Range header")
            except IndexError:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.end_headers()
                return
        start, end = selected or (0, size - 1)
        self.send_response(206 if selected else 200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(max(0, end - start + 1)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        if selected:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if head_only:
            return
        with open(path, "rb") as stream:
            stream.seek(start)
            remaining = end - start + 1
            while remaining:
                chunk = stream.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _send_bytes(self, data, content_type, head_only):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def log_message(self, message, *args):
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), message % args))


def build_argument_parser():
    parser = argparse.ArgumentParser(
        description="Inspect PostgreSQL WAL segments in a local browser"
    )
    parser.add_argument(
        "--version", action="version", version="%(prog)s " + __version__
    )
    parser.add_argument(
        "paths", nargs="+", help="WAL segment files, pg_wal directories, or data directories"
    )
    parser.add_argument(
        "--pg-waldump",
        metavar="PATH",
        help="matching pg_waldump executable, or 'none' for physical decoding only",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-open", action="store_true")
    return parser


def run_server(snapshot, host, port, open_browser):
    server = WalvizServer((host, port), snapshot)
    actual_port = server.server_address[1]
    url = "http://%s:%d/" % (host, actual_port)
    print("pg_walviz viewer: %s" % url)
    if open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping pg_walviz")
    finally:
        server.server_close()


def main(argv=None):
    arguments = build_argument_parser().parse_args(argv)
    try:
        executable = resolve_pg_waldump(arguments.pg_waldump)
        print("Reading WAL segments...", file=sys.stderr)
        snapshot = parse_segments(
            arguments.paths,
            validate_crc=False,
            retain_record_details=False,
        )
        if executable:
            print("Decoding record descriptions with pg_waldump...", file=sys.stderr)
        enrich_snapshot(snapshot, executable)
    except (OSError, ValueError, WalFormatError) as error:
        print("pg_walviz: %s" % error, file=sys.stderr)
        raise SystemExit(2)
    run_server(
        snapshot,
        arguments.host,
        arguments.port,
        not arguments.no_open,
    )


if __name__ == "__main__":
    main()
