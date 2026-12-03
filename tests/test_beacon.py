import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

import polars as pl

from cts1_gallery import beacon


class LatestBeacon(unittest.TestCase):
    def test_the_newest_live_extended_beacon_with_a_good_crc(self):
        at = [datetime(2026, 12, 3, h, tzinfo=UTC) for h in (1, 2, 3, 4, 5)]
        table = pl.DataFrame(
            {
                "received_at": at,
                "packet_type": ["BEACON_EXTENDED_V5PLUS"] * 3 + ["BEACON_BASIC", "BEACON_EXTENDED_V5PLUS"],
                "csp_crc_valid": [True, True, False, True, True],
                "is_stored_beacon": [False, False, False, False, True],  # the last is a replay of an old one
                "obc_adc_battery_percent": [50.0, 68.42, 99.0, 12.0, 11.0],
                "adcs_control_mode": ["a", "6 - Rwheel sun tracking control", "b", "c", "d"],
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.parquet"
            table.write_parquet(path)
            got = beacon.latest(path)
        self.assertEqual(got["received_at"], "2026-12-03T02:00:00Z")
        self.assertEqual(got["obc_adc_battery_percent"], 68.42)
        self.assertEqual(got["adcs_control_mode"], "6 - Rwheel sun tracking control")

    def test_a_table_without_beacon_columns_gives_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.parquet"
            pl.DataFrame({"received_at": [datetime(2026, 12, 3, tzinfo=UTC)], "packet_type": ["x"]}).write_parquet(path)
            self.assertIsNone(beacon.latest(path))


if __name__ == "__main__":
    unittest.main()
