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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .decoder import enrich_snapshot, resolve_pg_waldump
from .parser import RECORD_HEADER, WalFormatError, crc32c, parse_segments


RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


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


def public_snapshot(snapshot):
    records = []
    for record in snapshot["records"]:
        records.append(
            {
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
                "block_count": len(record["blocks"]),
                "full_page_images": sum(
                    1 for block in record["blocks"] if block["has_image"]
                ),
                "main_data_length": record["main_data_length"],
                "fragments": [
                    {
                        "segment_id": fragment["segment_id"],
                        "page_id": fragment["page_id"],
                        "file_offset": fragment["file_offset"],
                        "size": fragment["size"],
                    }
                    for fragment in record["fragments"]
                ],
            }
        )
    compact_kinds = {
        "alignment-padding",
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
        "schema_version": snapshot["schema_version"],
        "created_at": snapshot["created_at"],
        "summary": snapshot["summary"],
        "segments": snapshot["segments"],
        "pages": snapshot["pages"],
        "records": records,
        "regions": regions,
        "diagnostics": snapshot["diagnostics"],
        "decoder": snapshot["decoder"],
    }


def validate_record_crc(record, segment_paths):
    if record["crc_valid"] is not None:
        return record
    data = bytearray()
    for fragment in record["fragments"]:
        path = segment_paths[fragment["segment_id"]]
        with open(path, "rb") as stream:
            stream.seek(fragment["file_offset"])
            chunk = stream.read(fragment["size"])
        if len(chunk) != fragment["size"]:
            raise OSError(
                "short read while validating record %d" % record["id"]
            )
        data.extend(chunk)
    if len(data) != record["total_length"]:
        raise OSError(
            "record %d has %d bytes, expected %d"
            % (record["id"], len(data), record["total_length"])
        )
    calculated = crc32c((data[RECORD_HEADER:], data[:20]))
    record["calculated_crc"] = "0x%08X" % calculated
    record["crc_valid"] = int(record["crc"], 16) == calculated
    record["crc_source"] = "on demand"
    return record


class WalvizServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, snapshot):
        self.snapshot = snapshot
        self.snapshot_bytes = json.dumps(
            public_snapshot(snapshot), separators=(",", ":"), sort_keys=False
        ).encode("utf-8")
        self.record_bytes = {}
        self.record_lock = threading.Lock()
        self.segment_paths = {
            segment["id"]: segment["path"] for segment in snapshot["segments"]
        }
        super(WalvizServer, self).__init__(address, WalvizHandler)

    def record_payload(self, record):
        record_id = record["id"]
        with self.record_lock:
            data = self.record_bytes.get(record_id)
            if data is None:
                validate_record_crc(record, self.segment_paths)
                data = json.dumps(record, separators=(",", ":")).encode("utf-8")
                self.record_bytes[record_id] = data
            return data


class WalvizHandler(BaseHTTPRequestHandler):
    server_version = "pg_walviz/%s" % __version__

    def do_HEAD(self):
        self._dispatch(head_only=True)

    def do_GET(self):
        self._dispatch(head_only=False)

    def _dispatch(self, head_only):
        path = self.path.split("?", 1)[0]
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
                segment_id = int(path.rsplit("/", 1)[1])
                source = self.server.segment_paths[segment_id]
            except (ValueError, KeyError):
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
        snapshot = parse_segments(arguments.paths, validate_crc=False)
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
