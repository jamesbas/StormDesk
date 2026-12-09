"""Contoso site inventory: the ``Site`` model, CSV reader, and ``dbo.sites`` upsert (SPEC §2.6)."""

from __future__ import annotations

import csv
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Literal
from zoneinfo import ZoneInfo

import pyodbc
from pydantic import BaseModel, ConfigDict, Field

SiteType = Literal["cell_macro", "cell_small", "broadcast_tx", "data_center"]
BackupPower = Literal["none", "battery_4h", "generator_fixed", "generator_portable"]

EASTERN: Final = ZoneInfo("America/New_York")
CENTRAL: Final = ZoneInfo("America/Chicago")
# Counties on Central time; every other OH/IN/KY/WV/PA county is Eastern. (5-digit FIPS)
CENTRAL_TIME_COUNTIES: Final = frozenset(
    {
        # IN: Gibson, Jasper, Lake, LaPorte, Newton, Perry, Porter, Posey, Spencer, Starke,
        # Vanderburgh, Warrick
        "18051", "18073", "18089", "18091", "18111", "18123", "18127", "18129", "18147",
        "18149", "18163", "18173",
        # KY: the 41 western/south-central counties (Adair ... Webster)
        "21001", "21003", "21007", "21009", "21027", "21031", "21033", "21035", "21039",
        "21047", "21053", "21055", "21057", "21059", "21061", "21075", "21083", "21085",
        "21087", "21091", "21099", "21101", "21105", "21107", "21139", "21141", "21143",
        "21145", "21149", "21157", "21169", "21171", "21177", "21183", "21207", "21213",
        "21219", "21221", "21225", "21227", "21233",
    }
)  # fmt: skip


def site_timezone(county_fips: str) -> ZoneInfo:
    """Local time zone for a site, from its 6-digit SAME code."""
    return CENTRAL if county_fips[1:] in CENTRAL_TIME_COUNTIES else EASTERN


CSV_COLUMNS: Final = (
    "site_code",
    "site_type",
    "name",
    "state_code",
    "county_fips",
    "latitude",
    "longitude",
    "backup_power",
    "elevation_ft",
    "flood_zone",
    "tower_height_ft",
    "customers_served",
    "criticality",
)


class Site(BaseModel):
    model_config = ConfigDict(frozen=True)

    site_code: str = Field(pattern=r"^CW-[A-Z]{2}-\d{4}$")
    site_type: SiteType
    name: str = Field(min_length=1, max_length=100)
    state_code: str = Field(pattern=r"^[A-Z]{2}$")
    county_fips: str = Field(pattern=r"^\d{6}$", description="NWS SAME code: 0 + state + county")
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    backup_power: BackupPower
    elevation_ft: int | None = None
    flood_zone: bool = False
    tower_height_ft: int | None = None
    customers_served: int | None = None
    criticality: int = Field(ge=1, le=4)
    site_id: int | None = None


def read_sites_csv(path: Path) -> list[Site]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != CSV_COLUMNS:
            raise ValueError(f"{path}: expected columns {CSV_COLUMNS}, got {reader.fieldnames}")
        return [
            Site.model_validate({k: (v if v != "" else None) for k, v in row.items()})
            for row in reader
        ]


_STAGE_DDL: Final = """
CREATE TABLE #sites_stage (
    site_code        VARCHAR(20)   NOT NULL PRIMARY KEY,
    site_type        VARCHAR(20)   NOT NULL,
    name             NVARCHAR(100) NOT NULL,
    state_code       CHAR(2)       NOT NULL,
    county_fips      CHAR(6)       NOT NULL,
    latitude         FLOAT         NOT NULL,
    longitude        FLOAT         NOT NULL,
    backup_power     VARCHAR(20)   NOT NULL,
    elevation_ft     INT           NULL,
    flood_zone       BIT           NOT NULL,
    tower_height_ft  INT           NULL,
    customers_served INT           NULL,
    criticality      TINYINT       NOT NULL
);
"""

_STAGE_INSERT: Final = f"INSERT INTO #sites_stage ({', '.join(CSV_COLUMNS)}) VALUES ({', '.join('?' * len(CSV_COLUMNS))});"  # noqa: E501, S608 (constant column list, values are parameters)

_MERGE: Final = """
MERGE dbo.sites AS t
USING #sites_stage AS s ON t.site_code = s.site_code
WHEN MATCHED THEN UPDATE SET
    site_type = s.site_type, name = s.name, state_code = s.state_code,
    county_fips = s.county_fips, location = geography::Point(s.latitude, s.longitude, 4326),
    backup_power = s.backup_power, elevation_ft = s.elevation_ft, flood_zone = s.flood_zone,
    tower_height_ft = s.tower_height_ft, customers_served = s.customers_served,
    criticality = s.criticality
WHEN NOT MATCHED THEN INSERT
    (site_code, site_type, name, state_code, county_fips, location, backup_power,
     elevation_ft, flood_zone, tower_height_ft, customers_served, criticality)
VALUES
    (s.site_code, s.site_type, s.name, s.state_code, s.county_fips,
     geography::Point(s.latitude, s.longitude, 4326), s.backup_power,
     s.elevation_ft, s.flood_zone, s.tower_height_ft, s.customers_served, s.criticality);
DROP TABLE #sites_stage;
"""


def upsert_sites(conn: pyodbc.Connection, sites: Sequence[Site]) -> None:
    """Insert or update sites by ``site_code`` (never deletes; decisions reference site_id)."""
    cursor = conn.cursor()
    cursor.execute(_STAGE_DDL)
    cursor.fast_executemany = True
    cursor.executemany(
        _STAGE_INSERT, [tuple(getattr(site, column) for column in CSV_COLUMNS) for site in sites]
    )
    cursor.execute(_MERGE)
