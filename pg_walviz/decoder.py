"""Adapter for PostgreSQL's version-matched pg_waldump."""

from __future__ import division

import os
import re
import shutil
import subprocess

from .parser import format_lsn


LINE_RE = re.compile(
    r"^rmgr:\s+(?P<rmgr>.*?)\s+"
    r"len \(rec/tot\):\s+(?P<record_len>\d+)/\s*(?P<total_len>\d+),\s+"
    r"tx:\s+(?P<xid>\d+),\s+"
    r"lsn:\s+(?P<lsn>[0-9A-F]+/[0-9A-F]+),\s+"
    r"prev\s+(?P<prev>[0-9A-F]+/[0-9A-F]+),\s+"
    r"desc:\s+(?P<description>.*)$"
)


def resolve_pg_waldump(supplied=None):
    if supplied == "none":
        return None
    candidate = supplied or shutil.which("pg_waldump")
    if not candidate:
        return None
    candidate = os.path.abspath(os.path.expanduser(candidate))
    if not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
        raise ValueError("pg_waldump is not executable: %s" % candidate)
    return candidate


def _version(executable):
    process = subprocess.run(
        [executable, "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        check=False,
    )
    return (process.stdout or process.stderr).strip()


def _record_type(description):
    if not description:
        return None
    if description.startswith("UNKNOWN"):
        close = description.find(")")
        return description[: close + 1] if close >= 0 else "UNKNOWN"
    return description.split(None, 1)[0].rstrip(",")


def _refresh_crc_summary(snapshot):
    snapshot["summary"]["crc_failures"] = sum(
        1 for record in snapshot["records"] if record["crc_valid"] is False
    )
    snapshot["summary"]["crc_unchecked"] = sum(
        1 for record in snapshot["records"] if record["crc_valid"] is None
    )


def enrich_snapshot(snapshot, executable):
    if not executable:
        snapshot["decoder"] = {
            "available": False,
            "version": None,
            "message": "pg_waldump was not found; physical decoding is still available",
        }
        return snapshot

    # The internal parser owns physical boundaries. pg_waldump contributes
    # logical names and descriptions.
    descriptions = {}
    errors = []
    for segment in snapshot["segments"]:
        directory = os.path.dirname(segment["path"])
        end_lsn = format_lsn(segment["base_lsn_value"] + segment["size"])
        command = [
            executable,
            "-p",
            directory,
            "-e",
            end_lsn,
            segment["name"],
        ]
        process = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=False,
        )
        for line in process.stdout.splitlines():
            match = LINE_RE.match(line)
            if not match:
                continue
            item = match.groupdict()
            descriptions[item["lsn"]] = {
                "rmgr": item["rmgr"].strip(),
                "record_length": int(item["record_len"]),
                "total_length": int(item["total_len"]),
                "xid": int(item["xid"]),
                "previous_lsn": item["prev"],
                "description": item["description"],
                "record_type": _record_type(item["description"]),
            }
        if process.stderr.strip():
            errors.append(process.stderr.strip().splitlines()[-1])

    # LSN is the stable key shared by the two independent decoders.
    matched = 0
    for record in snapshot["records"]:
        decoded = descriptions.get(record["lsn"])
        if not decoded:
            continue
        matched += 1
        record["record_type"] = decoded["record_type"]
        record["description"] = decoded["description"]
        record["resource_manager_length"] = decoded["record_length"]
        record["rmgr"] = decoded["rmgr"]
        if record["crc_valid"] is None:
            record["crc_valid"] = True
            record["crc_source"] = "pg_waldump"

    _refresh_crc_summary(snapshot)

    snapshot["decoder"] = {
        "available": True,
        "version": _version(executable),
        "executable": executable,
        "matched_records": matched,
        "message": errors[-1] if errors else None,
    }
    return snapshot
