"""The newest extended beacon, for the card under the picture (site/data/beacon.json).

Taken from the packet table the build has already synced, so it costs no
request of its own. Not committed: it changes with nearly every sync.
"""

from __future__ import annotations

import json
from pathlib import Path

import polars as pl
import pyarrow.parquet as pq

# The columns the card shows. fetch.py keeps them when the server's table has
# them; a renamed one just drops off the card.
COLUMNS = (
    "is_stored_beacon",
    "obc_adc_battery_voltage_V",
    "obc_adc_battery_percent",
    "eps_total_avg_net_battery_power_W",
    "eps_total_avg_power_distributed_W",
    "adcs_angular_rate_norm_deg_per_sec",
    "adcs_estimated_roll_angle_deg",
    "adcs_estimated_pitch_angle_deg",
    "adcs_estimated_yaw_angle_deg",
    "adcs_attitude_estimation_mode",
    "adcs_control_mode",
    "adcs_wheel_speed_x_rpm",
    "adcs_wheel_speed_y_rpm",
    "adcs_wheel_speed_z_rpm",
    "adcs_pointing_error_deg",
    "adcs_total_power_consumed_W",
    "gnss_power_consumed_W",
    "mpi_last_temperature_C",
    "distinct_tcmds_pending",
    "duration_since_last_time_sync_sec",
)


def latest(table: Path) -> dict | None:
    """The newest extended beacon heard live (not one replayed from storage)."""
    names = set(pq.read_schema(table).names)
    values = [c for c in COLUMNS if c in names and c != "is_stored_beacon"]
    if not values:
        return None
    rows = pl.scan_parquet(table).filter(
        pl.col("packet_type").cast(pl.String).str.starts_with("BEACON_EXTENDED") & pl.col("csp_crc_valid")
    )
    if "is_stored_beacon" in names:
        rows = rows.filter(pl.col("is_stored_beacon").cast(pl.String).str.to_lowercase().is_in(["true", "1"]).not_().fill_null(True))
    got = rows.sort("received_at").select("received_at", "packet_type", *values).tail(1).collect()
    if got.is_empty():
        return None
    row = got.row(0, named=True)
    at = row.pop("received_at")
    kind = str(row.pop("packet_type"))
    clean = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in row.items() if v is not None and v == v}
    return {"received_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "packet_type": kind, **clean}


def write(table: Path, out: Path) -> dict | None:
    beacon = latest(table)
    if beacon is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(json.dumps(beacon, indent=1, default=str) + "\n", encoding="utf-8")
        tmp.replace(out)
    return beacon
