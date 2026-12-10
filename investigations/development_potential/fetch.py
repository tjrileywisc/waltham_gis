
import geopandas as gpd
import numpy as np
import pandas as pd

from pathlib import Path
from shapely import affinity
from sqlalchemy import text
from data.connect_db import get_db

# Per-zone dimensional rules, loaded once at import time
_ZONE_RULES: pd.DataFrame = pd.read_csv(
    Path(__file__).resolve().parent.parent.parent / "data" / "zoning_rules_table.csv",
    skipinitialspace=True,
).set_index("District").apply(pd.to_numeric, errors="coerce")

_ZONE_MAX_DUA: pd.Series = _ZONE_RULES["max DUA"]
_ZONE_FAR: pd.Series = _ZONE_RULES["FAR by right"]
_ZONE_MAX_COVERAGE: pd.Series = _ZONE_RULES["max lot coverage"]
_ZONE_STORIES: pd.Series = _ZONE_RULES["stories"]
_ZONE_HEIGHT: pd.Series = _ZONE_RULES["height"]

# MCMOD (MBTA Communities Multi-Family Overlay District) dimensional limits,
# Zoning Ordinance Sec. 8.843 / 8.846 -- used in place of the base zone's
# limits for parcels overridden by apply_mbta_3a_override, since the base
# zone's footprint/height don't govern MCMOD development.
_MCMOD_MAX_COVERAGE = 0.40
_MCMOD_MAX_STORIES = 4
_MCMOD_MAX_HEIGHT_FT = 48

_SQFT_PER_SQM = 10.7639104167
_FT_PER_M = 3.280839895

# USE_CODEs at or above this are tax-exempt (government/institutional). The
# ZBA rule making housing an allowed use everywhere applies to everything
# else, per CLAUDE.md.
EXEMPT_USE_CODE_MIN = 900

# Simplifying assumption for converting buildable floor area into a unit
# count in zones with no defined max DUA. Override per-run as needed.
AVG_UNIT_SQFT = 1000

_ASSESS_TABLE = "M308Assess_CY26_FY26"
_ZONED_PARCELS_VIEW = "vw_waltham_zoned_parcels_2026"
_MBTA_3A_TABLE = "waltham_mbta_3a_parcels"


def fetch_parcel_capacity_inputs() -> gpd.GeoDataFrame:
    """Return per-parcel inputs for by-right unit capacity, for all non-government parcels.

    Zone comes from vw_waltham_zoned_parcels_2026, which already resolves each
    parcel to the zoning district with the greatest area of overlap (handles
    parcels straddling a zone boundary better than a centroid-in-polygon join).

    A single LOC_ID can span several assessor rows (e.g. one land parcel
    under a condo complex with a row per unit), so assessor fields are
    aggregated per LOC_ID -- SUM(UNITS) to get the parcel's total existing
    units, MAX/MIN otherwise -- the same pattern development_regression's
    fetch.py uses for the same reason.

    Returns a GeoDataFrame with columns: LOC_ID, MAP_PAR_ID, zone, USE_CODE,
    UNITS, LOT_SIZE (acres), BLD_AREA, geom (EPSG:26986).
    """
    engine = get_db()
    gdf = gpd.read_postgis(
        text(f"""
            SELECT
                v."LOC_ID",
                v."MAP_PAR_ID",
                v."NAME" AS zone,
                MIN(a."USE_CODE"::integer) AS "USE_CODE",
                SUM(a."UNITS") AS "UNITS",
                MAX(a."LOT_SIZE") AS "LOT_SIZE",
                MAX(a."BLD_AREA") AS "BLD_AREA",
                v.geom
            FROM "{_ZONED_PARCELS_VIEW}" v
            JOIN "{_ASSESS_TABLE}" a ON a."LOC_ID" = v."LOC_ID"
            WHERE a."USE_CODE"::integer < {EXEMPT_USE_CODE_MIN}
            GROUP BY v."LOC_ID", v."MAP_PAR_ID", v."NAME", v.geom
        """),
        engine,
        geom_col="geom",
    )
    return gdf


def compute_capacity(df: pd.DataFrame) -> pd.DataFrame:
    """Add by-right unit capacity columns to a parcel DataFrame from fetch_parcel_capacity_inputs.

    Three candidate caps are computed per parcel, one per zoning constraint,
    each NaN where its zone leaves that constraint undefined:
        dua_based_units       = zone max DUA x lot acres
        far_based_units       = zone FAR by right x lot sqft / AVG_UNIT_SQFT
        coverage_based_units  = zone max lot coverage x stories x lot sqft / AVG_UNIT_SQFT

    byright_unit_capacity is the row-wise min of whichever of the three are
    defined for that parcel's zone (NaN, flagged via capacity_unknown, only
    if all three are undefined). potential_new_units is
    max(byright_unit_capacity - existing UNITS, 0), gross by-right capacity
    only -- no adjustment for existing building footprint or demolition cost.
    """
    df = df.copy()
    lot_acres = df["LOT_SIZE"]
    lot_sqft = lot_acres * 43_560

    df["dua_based_units"] = lot_acres * df["zone"].map(_ZONE_MAX_DUA)
    df["far_based_units"] = (lot_sqft * df["zone"].map(_ZONE_FAR)) / AVG_UNIT_SQFT
    df["coverage_based_units"] = (
        lot_sqft * df["zone"].map(_ZONE_MAX_COVERAGE) * df["zone"].map(_ZONE_STORIES)
    ) / AVG_UNIT_SQFT

    candidate_cols = ["dua_based_units", "far_based_units", "coverage_based_units"]
    df["byright_unit_capacity"] = df[candidate_cols].min(axis=1, skipna=True)
    df["capacity_unknown"] = df["byright_unit_capacity"].isna()

    existing_units = pd.to_numeric(df["UNITS"], errors="coerce").fillna(0)
    potential = (df["byright_unit_capacity"] - existing_units).clip(lower=0)
    df["potential_new_units"] = potential.mask(df["capacity_unknown"])

    return df


def fetch_mbta_3a_capacity() -> pd.DataFrame:
    """Return LOC_ID -> F_L_M__, the final unit capacity from Waltham's MBTA
    Communities Act (Sec 3A) compliance model, as submitted to and verified
    by the state (EOHLC). Also brings along the model's own parcel area
    (PRCL_SF), since M308Assess's LOT_SIZE is 0 for a couple of these
    parcels -- a data gap, not an actual zero-size lot.
    """
    engine = get_db()
    df = pd.read_sql(
        text(f'''
            SELECT "LOC_ID", "F_L_M__" AS mbta_3a_capacity, "PRCL_SF" AS mbta_3a_parcel_sqft
            FROM "{_MBTA_3A_TABLE}"
        '''),
        engine,
    )
    return df


def apply_mbta_3a_override(df: pd.DataFrame) -> pd.DataFrame:
    """Override byright_unit_capacity with the state-verified MBTA Communities
    Act capacity, for parcels inside Waltham's MCMOD.

    waltham_mbta_3a_parcels' F_L_M__ is a known value, not an estimate --
    it supersedes our own DUA/FAR/coverage formula for these parcels rather
    than being combined with it (the dua/far/coverage candidate columns are
    left as-is, since they're only informative for the by-constraint
    breakdown, not used again here).
    """
    df = df.copy()
    mbta = fetch_mbta_3a_capacity()
    df = df.merge(mbta, on="LOC_ID", how="left")

    has_mbta = df["mbta_3a_capacity"].notna()
    df["byright_unit_capacity"] = df["byright_unit_capacity"].mask(has_mbta, df["mbta_3a_capacity"])
    df["capacity_unknown"] = df["capacity_unknown"] & ~has_mbta
    df["mbta_3a_verified"] = has_mbta

    existing_units = pd.to_numeric(df["UNITS"], errors="coerce").fillna(0)
    potential = (df["byright_unit_capacity"] - existing_units).clip(lower=0)
    df["potential_new_units"] = potential.mask(df["capacity_unknown"])

    return df


def compute_building_volume(df: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Add a synthetic building footprint and minimized height to a parcel
    GeoDataFrame already run through compute_capacity (and optionally
    apply_mbta_3a_override).

    This is a massing sketch, not a site plan. The footprint is the parcel
    polygon scaled down about its centroid to the zone's max-lot-coverage
    area (the MCMOD's own 40% coverage limit for MBTA-overridden parcels,
    per Sec. 8.846, rather than the base zone's). Zones with no defined max
    lot coverage (C, I) fall back to the full parcel as the footprint.

    Height is the fewest floors needed to fit potential_new_units (at
    AVG_UNIT_SQFT each) within that footprint, using each zone's own
    height/stories ratio to convert floors to feet (the MCMOD's 48 ft / 4
    stories for MBTA-overridden parcels). This is guaranteed by
    construction to be <= the zone's max stories: coverage_based_units is
    itself footprint_sqft x max_stories / AVG_UNIT_SQFT, and
    potential_new_units <= byright_unit_capacity <= coverage_based_units.

    Adds columns: footprint_sqm, floors, height_ft, height_m, and
    footprint_geom (a geometry column in the same CRS as the input,
    intended to replace geom before exporting for 3D viewing in QGIS).
    """
    df = df.copy()
    lot_sqft = df["LOT_SIZE"] * 43_560

    max_coverage = df["zone"].map(_ZONE_MAX_COVERAGE)
    floor_height_ft = df["zone"].map(_ZONE_HEIGHT) / df["zone"].map(_ZONE_STORIES)

    if "mbta_3a_verified" in df.columns:
        is_mcmod = df["mbta_3a_verified"]
        max_coverage = max_coverage.mask(is_mcmod, _MCMOD_MAX_COVERAGE)
        floor_height_ft = floor_height_ft.mask(is_mcmod, _MCMOD_MAX_HEIGHT_FT / _MCMOD_MAX_STORIES)
        if "mbta_3a_parcel_sqft" in df.columns:
            # LOT_SIZE is 0 for a couple of MBTA-overridden parcels (a gap
            # in M308Assess), so fall back to the MBTA model's own parcel
            # area for those rather than dividing by zero.
            needs_fallback = is_mcmod & (lot_sqft <= 0)
            lot_sqft = lot_sqft.mask(needs_fallback, df["mbta_3a_parcel_sqft"])

    footprint_sqft = (lot_sqft * max_coverage).fillna(lot_sqft)
    floors = np.ceil(df["potential_new_units"] * AVG_UNIT_SQFT / footprint_sqft).clip(lower=1)

    df["footprint_sqm"] = footprint_sqft / _SQFT_PER_SQM
    df["floors"] = floors
    df["height_ft"] = floors * floor_height_ft
    df["height_m"] = df["height_ft"] / _FT_PER_M

    parcel_sqm = df.geometry.area
    scale_factor = (df["footprint_sqm"] / parcel_sqm).clip(upper=1.0)

    def _scale(geom, factor):
        if pd.isna(factor) or factor >= 1.0:
            return geom
        return affinity.scale(geom, xfact=factor, yfact=factor, origin="centroid")

    df["footprint_geom"] = gpd.GeoSeries(
        [_scale(geom, f) for geom, f in zip(df.geometry, scale_factor)],
        crs=df.crs,
        index=df.index,
    )

    return df
