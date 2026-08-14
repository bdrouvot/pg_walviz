import types
import unittest

from unittest import mock

from pg_walviz.decoder import enrich_snapshot


class DecoderTest(unittest.TestCase):
    @mock.patch("pg_walviz.decoder.subprocess.run")
    def test_pg_waldump_marks_matched_record_crc_valid(self, run):
        line = (
            "rmgr: Heap        len (rec/tot):     54/    54, "
            "tx:         42, lsn: 0/01000028, prev 0/00000000, "
            "desc: INSERT off 1"
        )
        run.side_effect = [
            types.SimpleNamespace(stdout=line + "\n", stderr="", returncode=0),
            types.SimpleNamespace(
                stdout="pg_waldump (PostgreSQL) 20devel\n",
                stderr="",
                returncode=0,
            ),
        ]
        snapshot = {
            "segments": [
                {
                    "path": "/archive/000000010000000000000001",
                    "name": "000000010000000000000001",
                    "base_lsn_value": 0x01000000,
                    "size": 1024 * 1024,
                }
            ],
            "records": [
                {
                    "lsn": "0/01000028",
                    "crc_valid": None,
                    "crc_source": None,
                    "record_type": None,
                    "description": None,
                    "resource_manager_length": None,
                    "rmgr": "Heap",
                },
                {
                    "lsn": "0/01000060",
                    "crc_valid": None,
                    "crc_source": None,
                    "record_type": None,
                    "description": None,
                    "resource_manager_length": None,
                    "rmgr": "Heap",
                },
            ],
            "summary": {"crc_failures": 0, "crc_unchecked": 2},
            "decoder": {},
        }

        enrich_snapshot(snapshot, "/usr/bin/pg_waldump")

        record = snapshot["records"][0]
        self.assertTrue(record["crc_valid"])
        self.assertEqual(record["crc_source"], "pg_waldump")
        self.assertIsNone(snapshot["records"][1]["crc_valid"])
        self.assertEqual(snapshot["summary"]["crc_unchecked"], 1)
        self.assertEqual(snapshot["summary"]["crc_failures"], 0)


if __name__ == "__main__":
    unittest.main()
