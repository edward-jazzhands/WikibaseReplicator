# standard library
from typing import cast
from enum import StrEnum
import sqlite3
from dataclasses import dataclass

# third-party
import structlog
from pydantic import BaseModel, ConfigDict

# project
from usr_config import CFG

log = structlog.get_logger()

# Basic strategy to rebuilding the mapping tables:

# Step 1: Try SPARQL
# If available → done in seconds

# Step 2: Fallback to allpages
# Iterate all entities
# Batch wbgetentities (important for speed)
# Extract mapping property

# Step 3: Populate mapping store
# Use your monotonic update logic
# Warn on conflicts

# <><><><><><><><><><><><><><><><><><><><><><><><>
# Database — mapping table setup and lookups
# <><><><><><><><><><><><><><><><><><><><><><><><>

# These originals are here for reference.
PROP_MAPPING_TABLE_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS wbs_property_mapping (
    wbs_original_id VARCHAR(32) NOT NULL,
    wbs_local_id    VARCHAR(32) NULL,
    PRIMARY KEY (wbs_original_id),
);
"""

ITEM_MAPPING_TABLE_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS wbs_item_mapping (
    wbs_original_id VARCHAR(32) NOT NULL,
    wbs_local_id    VARCHAR(32) NULL,
    PRIMARY KEY (wbs_original_id),
);
"""

PROP_MAPPING_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS wbs_property_mapping (
    wbs_original_id TEXT NOT NULL PRIMARY KEY,
    wbs_local_id    TEXT
);
"""

ITEM_MAPPING_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS wbs_item_mapping (
    wbs_original_id TEXT NOT NULL PRIMARY KEY,
    wbs_local_id    TEXT
);
"""

# SQL to reset increments in the Wikibase ID counters table (for MariaDB only!)
# Run this manually on the MariaDB server.
# UPDATE wb_id_counters SET id_value = 0 WHERE id_type = wikibase-property;


class EntityType(StrEnum):

    PROPERTY = "property"
    ITEM = "item"


class LookupStatus(StrEnum):

    FOUND = "found"
    NOT_FOUND = "not_found"
    SKIPPED = "skipped"


class LookupResult(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    result: str | None
    status: LookupStatus


def validate_entity_type(entity_type: str) -> None:

    allowed = {"property", "item"}
    if entity_type not in allowed:
        raise ValueError(f"Entity type must be one of {allowed}")


def ensure_mapping_table(conn: sqlite3.Connection, entity_type: EntityType) -> None:

    create_index = f"""
    CREATE INDEX IF NOT EXISTS wbs_{entity_type}_local_idx ON wbs_{entity_type}_mapping (wbs_local_id);
    """

    cursor = conn.cursor()
    try:
        if entity_type == EntityType.PROPERTY:
            cursor.execute(PROP_MAPPING_TABLE_DDL)
        elif entity_type == EntityType.ITEM:
            cursor.execute(ITEM_MAPPING_TABLE_DDL)
        cursor.execute(create_index)
        conn.commit()
    finally:
        cursor.close()


def delete_mapping_tables(conn: sqlite3.Connection) -> None:

    cursor = conn.cursor()
    try:
        cursor.execute("DROP TABLE wbs_property_mapping")
        cursor.execute("DROP TABLE wbs_item_mapping")
        conn.commit()
    finally:
        cursor.close()


# def reset_entity_increment(
#     conn: sqlite3.Connection, entity_type: EntityType
# ) -> None:

#     validate_entity_type(entity_type)
#     cursor = conn.cursor()
#     try:
#         cursor.execute(
#             "UPDATE wb_id_counters SET id_value = 0 WHERE id_type = ?;",
#             (f"wikibase-{entity_type}",),
#         )
#         conn.commit()
#     finally:
#         cursor.close()


# Ran in: import_properties.py:main()
def get_db_connection() -> sqlite3.Connection:

    # conn = mysql.connector.connect(
    #     host=CFG.db_host,
    #     port=CFG.db_port,
    #     database=CFG.db_name,
    #     user=CFG.db_user,
    #     password=CFG.db_password,
    # )
    # We know this is a sqlite3.Connection (not pooled) because we did not set
    # any parameters for pooling. (see docstring for mysql.connector.connect)

    conn = sqlite3.connect(CFG.local_storage_path / "eventacarta.db")
    log.info("Got database connection object", type=str(type(conn)))
    assert isinstance(conn, sqlite3.Connection)
    return conn


def get_local_id(
    conn: sqlite3.Connection, original_id: str, entity_type: EntityType
) -> LookupResult:
    """Get the local PID for a given Wikidata PID.

    Always returns a LookupResult object. Check `status` and `result` properties
    on the object.

    - If successful, `status` will be "found" and `result` will be the local PID.
    - If the original_id is not yet imported, status will be "not_found".
    - If the the original_id was processed and skipped in Pass 1, status will be "skipped".
    """

    validate_entity_type(entity_type)
    row = None
    cursor = conn.cursor()
    try:
        cursor.execute(
            f"SELECT wbs_local_id FROM wbs_{entity_type}_mapping WHERE wbs_original_id = ?",
            (original_id,),
        )
        row = cursor.fetchone()
    finally:
        cursor.close()

    # If the `row` object is None, there is no entry yet for this original_id.
    # If the row does exist but wbs_local_id is NULL, it means the original_id
    # was skipped in Pass 1 (or not part of the internal property namespace).
    # In this case, row will be a tuple object containing a single None (NULL).

    if row:
        assert isinstance(row, tuple)
        if isinstance(row[0], str):
            if entity_type == EntityType.PROPERTY:
                assert row[0].startswith("P")
            elif entity_type == EntityType.ITEM:
                assert row[0].startswith("Q")
            return LookupResult(result=row[0], status=LookupStatus.FOUND)
        elif row[0] is None:
            return LookupResult(result=None, status=LookupStatus.SKIPPED)
        else:
            raise ValueError(f"Unexpected row[0] type: {type(row[0])}")
    else:
        return LookupResult(result=None, status=LookupStatus.NOT_FOUND)


def record_mapping(
    conn: sqlite3.Connection,
    original_id: str,
    local_id: str | None,
    entity_type: EntityType,
) -> None:
    """Persist a bool PID -> local PID mapping after a successful import.

    Returns None if successful. Raises an exception if not."""

    validate_entity_type(entity_type)
    cursor = conn.cursor()
    #! This can batch some insets before committing to improve performance

    query = f"""
        INSERT INTO wbs_{entity_type}_mapping (wbs_local_id, wbs_original_id) 
        VALUES (?, ?)
        ON CONFLICT(wbs_original_id) DO UPDATE SET wbs_local_id = excluded.wbs_local_id
    """
    try:
        cursor.execute(query, (local_id, original_id))
        conn.commit()
    finally:
        cursor.close()


def get_all_mappings(
    conn: sqlite3.Connection, entity_type: EntityType
) -> dict[str, str | None]:
    """
    Load the full mapping table into memory as {original_id: local_id}.

    Returns dict[str, str | None] where the keys are the original IDs and the
    values are the local IDs, or None if the original ID was skipped in Pass 1.
    """

    validate_entity_type(entity_type)
    results = None
    cursor = conn.cursor()
    try:
        cursor.execute(
            f"SELECT wbs_original_id, wbs_local_id FROM wbs_{entity_type}_mapping"
        )
        results = cursor.fetchall()
    finally:
        cursor.close()

    # `results` will be a list of tuples. Each tuple will contain one string
    # for the original_id, then either a string for the local_id, or None(NULL).

    if results:
        assert isinstance(results, list), "results is not a list"
        assert isinstance(results[0], tuple), "results[0] is not a tuple"
        assert isinstance(results[0][0], str), "results[0][0] is not a string"
        results_cast = cast(list[tuple[str, str | None]], results)
        return {row[0]: row[1] for row in results_cast}
    else:
        return {}


def get_all_mappings_with_null(
    conn: sqlite3.Connection, entity_type: EntityType
) -> list[str]:
    """
    Load the full mapping table into memory as {original_id: local_id}.
    Specify either "prop" or "item" as the entity_type argument.

    Returns dict[str, str | None] where the keys are the original IDs and the
    values are the local IDs, or None if the original ID was skipped in Pass 1.
    """

    validate_entity_type(entity_type)
    results = None
    cursor = conn.cursor()
    try:
        cursor.execute(
            f"SELECT wbs_original_id FROM wbs_{entity_type}_mapping "
            "WHERE wbs_local_id IS NULL"
        )
        results = cursor.fetchall()
    finally:
        cursor.close()

    # `results` will be a list of tuples. Each tuple will contain one string.
    if results:
        assert isinstance(results, list), "results is not a list"
        assert isinstance(results[0], tuple), "results[0] is not a tuple"
        assert isinstance(results[0][0], str), "results[0][0] is not a string"
        results_cast = cast(list[tuple[str]], results)
        return [row[0] for row in results_cast]
    else:
        return []

def get_mapping_row_count(conn: sqlite3.Connection, entity_type: EntityType) -> int:
    "Get row count for either the property table or item table."

    validate_entity_type(entity_type)
    cursor = conn.cursor()
    try:
        cursor.execute(
            f"SELECT COUNT(*) FROM wbs_{entity_type}_mapping"
        )
        row = cursor.fetchone()
    finally:
        cursor.close()

    assert isinstance(row, tuple)
    assert isinstance(row[0], int)
    return row[0]