"""
import_properties.py

Bulk-imports all non-ExternalId properties from Wikidata into a local Wikibase instance.

Strategy:
  Pass 1 - Import every property with only its labels, descriptions, aliases, and datatype.
            This ensures all properties exist locally before we try to attach statements
            that reference other properties.
  Pass 2 - Re-visit every property and write its statements (claims), now that all
            properties they might reference are guaranteed to exist locally.

A SQLite table (wbs_property_mapping) tracks the Wikidata PID -> local PID mapping
so cross-references can be rewritten correctly.

"""

# standard library
import time
import sys
import threading
import sqlite3

# from typing import TYPE_CHECKING, cast, Any

# third-party
from pydantic import ConfigDict
import structlog
from wikibaseintegrator import WikibaseIntegrator
from wikibaseintegrator.entities import PropertyEntity #, ItemEntity
import wikibaseintegrator.datatypes as wbi_datatypes

# project
from usr_config import CFG  # this must be 1st
import log_config  # this must be 2nd
import db_config as db  # then everything else
import wbi_config
import wbi_actions
from pydantic_models import ImporterBaseModel
from threadpool import ThreadPoolResult, send_built_props_to_thread_pool
from global_state import g_state

# from rich import traceback
# traceback.install()

log = structlog.get_logger()

CFG.setup_local_storage(log)


def batch_a_list(pids: list[str], batch_size: int = 50) -> list[list[str]]:
    """Input a list, return a list of lists, each containing <batch_size> items."""

    return [pids[i : i + batch_size] for i in range(0, len(pids), batch_size)]


# ╔═════════════════════════╗
# ║   Inner Orchestrators   ║
# ╚═════════════════════════╝


class InitAndLoginsResult(ImporterBaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    conn: sqlite3.Connection
    local_wbi: WikibaseIntegrator
    wikidata_wbi: WikibaseIntegrator


def init_and_logins() -> InitAndLoginsResult:
    """
    The initialization pass. This pass:
    - Logs into both Wikibase instances
    - Creates the database connection
    - Resets the mapping table if flag is set
    - Ensures the mapping tables exist
    """

    try:
        local_wbi, wikidata_wbi = wbi_config.make_wikibase_integrators()
    except Exception as e:
        log.error(
            "Failed to make one or both WikibaseIntegrators. Error: %s",
            str(e),
        )
        raise

    stats = wbi_actions.get_wikibase_stats(local_wbi)
    log.info("Local Wikibase stats: %s", stats)

    try:
        conn = db.get_db_connection()
    except Exception as e:
        log.error("Failed to initialize database. Error: %s", str(e))
        raise

    log.info("Database connection established")
    
    try:
        prop_count = db.get_mapping_row_count(conn, db.EntityType.PROPERTY)
    except sqlite3.OperationalError as e:
        # This means the table does not exist yet. That's fine.abs
        log.info("Property mapping table does not exist yet.")
    else:
        log.info("Existing property mapping table row count: %d", prop_count)

    if CFG.reset_mapping_tables:
        input("reset_mapping_tables is set to True. Press Enter to delete mapping tables...")
        try:
            db.delete_mapping_tables(conn)
        except sqlite3.OperationalError as e:
            log.info("The table does not exist, there's nothing to delete.")
        except Exception as e:
            log.error("Failed to delete mapping tables. Error: %s", str(e))
            raise
        else:
            log.warning("! Deleted mapping tables ! Disable this next run.")

    try:
        db.ensure_mapping_table(conn, db.EntityType.PROPERTY)
        db.ensure_mapping_table(conn, db.EntityType.ITEM)
    except Exception as e:
        log.error("Failed to ensure mapping tables. Error: %s", str(e))
        raise

    log.info("Ensured mapping tables")

    return InitAndLoginsResult(
        conn=conn,
        local_wbi=local_wbi,
        wikidata_wbi=wikidata_wbi,
    )


def create_initial_properties(local_wbi: WikibaseIntegrator) -> None:
    """
    Create the first property on the local wikibase instance. This will
    always be the P1 (Wikidata) property, which is used to link to the original
    Wikidata PID or QID for that entity. This must run before importing any
    other properties.
    """

    # * We need to ensure this function is idempotent.

    assert local_wbi.login is not None
    existing_p1 = None
    try:
        existing_p1 = local_wbi.property.get(
            entity_id="P1", 
            allow_anonymous=False,
            login=local_wbi.login,
            mediawiki_api_url=local_wbi.login.mediawiki_api_url,
            user_agent=CFG.local_agent_header,
        )
        # existing_p2 = local_wbi.property.get(entity_id="P2", allow_anonymous=False)
    except Exception as e:
        #? Getting an error should be the expected behavior if the instance is empty?
        log.error("Failed to get P1 entity. Error: %s", str(e))

    log.info("Entity: %s", existing_p1)
    
    if CFG.insert_stage_pauses:
        input("Press Enter to continue create initial properties...")
    


    try:
        stats = wbi_actions.get_wikibase_stats(local_wbi)
    except Exception as e:
        log.error(
            "Failed to get local Wikibase stats. Error: %s",
            str(e),
        )
        raise

    pages = stats["pages"]
    if pages == 1:
        log.info("Confirmed local instance is empty")
    else:
        log.error("Local instance is not empty! (%d pages)", pages)
        raise RuntimeError("Local instance is not empty")

    props: dict[str, PropertyEntity] = {}

    # Create the P1 property
    p1 = local_wbi.property.new(datatype=wbi_datatypes.String)
    p1.labels.set(language="en", value="Wikidata ID")
    p1.descriptions.set(language="en", value="Wikidata ID")
    p1.aliases.set(language="en", values=["Wikidata ID", "ID", "wikidata"])
    props["P1"] = p1

    # Create the P2 property
    p2 = local_wbi.property.new(datatype=wbi_datatypes.URL)
    p2.labels.set(language="en", value="Wikidata URL")
    p2.descriptions.set(language="en", value="Wikidata URL")
    p2.aliases.set(language="en", values=["Wikidata URL", "URL", "wikidata"])
    props["P2"] = p2

    abort = threading.Event()
    try:
        prop1 = wbi_actions.write_entity(p1, abort_event=abort)
        prop2 = wbi_actions.write_entity(p2, abort_event=abort)
    except Exception as e:
        log.error("Failed to write initial properties", exc_info=e)
        raise

    assert isinstance(prop1, PropertyEntity)
    assert isinstance(prop2, PropertyEntity)
    log.info("Initial properties written successfully. PIDs: %s | %s", prop1.id, prop2.id)


def pre_pass_fetching(
    wikidata_wbi: WikibaseIntegrator,
    local_wbi: WikibaseIntegrator,
    conn: sqlite3.Connection,
) -> tuple[list[str], list[str]]:
    """
    This pass:
    - Fetches all non-ExternalId properties from Wikidata
    - Compares the PIDs in the database to the PIDs fetched from Wikidata
    - Separates the PIDs that have not been imported yet
    Returns:
        The list of all PIDs, and the list of PIDs that have not been imported yet
    """

    # First, fetch all non-ExternalId properties from Wikidata. This will
    # be a list of PIDs as integers. (ie. 31)
    try:
        pids = wbi_actions.fetch_all_property_ids(wikidata_wbi)
    except Exception as e:
        log.error(
            "Failed to fetch all non-ExternalId properties. Error: %s",
            str(e),
        )
        raise
    log.info("SPARQL returned %d non-ExternalId properties", len(pids))

    stats = wbi_actions.get_wikibase_stats(local_wbi)
    # stats dict looks like this:
    # {'pages': 101, 'articles': 0, 'edits': 385, 'images': 0, 'users': 1, 'activeusers': 1, 'admins': 1, 'jobs': 0, 'cirrussearch-article-words': 37}

    log.info("Page count: %d | Article count: %d", stats["pages"], stats["articles"])

    # Now we can see how many of these have already been imported.
    # Recall that already_imported will include Wikidata PIDs that were skipped,
    # those ones will have a value of NULL in the local PID column.
    # Thus, if Pass 1 was done already, the not_imported set should be empty.
    already_imported = db.get_all_mappings(conn, db.EntityType.PROPERTY)
    null_imported = db.get_all_mappings_with_null(conn, db.EntityType.PROPERTY)
    not_imported = set(pids) - set(already_imported.keys())

    if (stats["pages"] - 1) != len(already_imported):
        log.warning(
            "Pages count of %d does not match mapping count of %d",
            stats["pages"],
            len(already_imported),
        )
    else:
        log.info(
            "Pages count of %d matches mapping count of %d",
            stats["pages"],
            len(already_imported),
        )

    log.info(
        "PIDS already imported: %d | Null imported: %d | Imported minus Null: %d | Left to import: %d",
        len(already_imported),
        len(null_imported),
        len(already_imported) - len(null_imported),
        len(not_imported),
    )

    return pids, list(not_imported)


class PropertyImportResult(ImporterBaseModel):
    successful: dict[str, str]  # {wikidata_pid: local_pid}
    failed: list[str]
    null_mappings: list[str] = []
    skipped_claims: list[str] = []
    failed_claims: list[str] = []


def run_pass_1(
    wikidata_wbi: WikibaseIntegrator,
    conn: sqlite3.Connection,
    pids: list[str],
) -> PropertyImportResult | None:
    """
    Iterate over all target PIDs in batches, skipping any already in the
    mapping table (so the script is safe to re-run after an interruption).
    Then send the batches to build_batch_of_property_shells in a loop.
    """

    prop_mapping = db.get_all_mappings(
        conn, db.EntityType.PROPERTY
    )  # {wikidata_id: local_id}

    item_mapping = db.get_all_mappings(
        conn, db.EntityType.ITEM
    )  # {wikidata_id: local_id}
    log.info("Pass 2: property mapping table has existing %d entries", len(prop_mapping))
    log.info("Pass 2: item mapping table has existing %d entries", len(item_mapping))

    # ? Here we can compare the PIDs list to the mapping table to see which PIDs
    # ? have already been imported/processed.
    difference = set(pids) - set(prop_mapping)

    log.info("Total pids minus prop mapping: %d", len(difference))

    if g_state.wikidata_limits:
        log.info("Wikidata API limits are enabled. Setting batch size to 500.")
        batch_size = 500
    else:
        batch_size = 50
        log.info("Wikidata API limits are disabled. Setting batch size to 50.")

    list_of_batches = batch_a_list(sorted(difference), batch_size)
    total_batches = len(list_of_batches)
    batch_count = 0
    all_successful: dict[str, str] = {}
    all_null: list[str] = []
    all_failed: list[str] = []
    for batch in list_of_batches:
        if not batch:
            continue

        # Enable the below line to quit early for debugging
        if batch_count > CFG.batch_limit and CFG.batch_limit != 0:
            return

        batch_count += 1
        log.info("Pass 1: batch %d of %d", batch_count, total_batches)

        log.info(
            "Pass 1: length of batch is %d. Sleeping for %d seconds",
            len(batch),
            CFG.wikidata_api_delay,
        )
        time.sleep(CFG.wikidata_api_delay)

        # This will raise an exception after reaching CFG.wikidata_api_attempts
        entities = wbi_actions.fetch_properties_batch(
            wbi=wikidata_wbi,
            pids=batch,
            file_name=f"properties_batch_pass1_{batch_count}",
        )
        log.info("Pass 1: fetched %d entities", len(entities))

        built_shells_batch = wbi_actions.build_batch_of_property_shells(
            wbi=wikidata_wbi,
            conn=conn,
            batch=batch,
            entities=entities,
            prop_mapping=prop_mapping,
        )
        log.info("Built batch of %d properties", len(built_shells_batch.props))

        import_result: ThreadPoolResult = send_built_props_to_thread_pool(
            props=built_shells_batch.props,
            failed_pids=built_shells_batch.failed_pids,
            pass_num=1,
            conn=conn,
        )

        log.info("Pass 1: Property import batch completed", **import_result.get_lengths())

        all_successful.update(import_result.successful)
        all_failed += import_result.failed

    return PropertyImportResult(
        successful=all_successful,
        null_mappings=all_null,
        failed=all_failed,
    )


def run_pass_2(
    wikidata_wbi: WikibaseIntegrator,
    conn: sqlite3.Connection,
) -> PropertyImportResult | None:
    """
    Load the full mapping table once, then iterate over all PIDs and attach claims.
    Fetches from Wikidata in batches just like Pass 1.
    """

    log.info("Starting Pass 2")

    prop_mapping = db.get_all_mappings(
        conn, db.EntityType.PROPERTY
    )  # {wikidata_id: local_id}
    # prop_mapping_str = {k: v for k, v in prop_mapping.items()}

    item_mapping = db.get_all_mappings(
        conn, db.EntityType.ITEM
    )  # {wikidata_id: local_id}
    # item_mapping_str = {k: v for k, v in item_mapping.items()}

    log.info("Pass 2: property mapping table has existing %d entries", len(prop_mapping))
    log.info("Pass 2: item mapping table has existing %d entries", len(item_mapping))

    # All keys in mapping dict are the original wikidata IDs

    list_of_batches = batch_a_list(sorted(prop_mapping))
    total_batches = len(list_of_batches)
    batch_count = 0
    all_successful: dict[str, str] = {}
    all_skipped: list[str] = []
    all_failed: list[str] = []
    all_skipped_claims: list[str] = []
    all_failed_claims: list[str] = []
    for batch in list_of_batches:

        # Enable the below line to quit early for debugging
        if batch_count > CFG.batch_limit and CFG.batch_limit != 0:
            return

        batch_count += 1
        log.info("Pass 2: batch %d of %d", batch_count, total_batches)

        log.info("Pass 2: API Delay - Sleeping for %d seconds", CFG.wikidata_api_delay)
        time.sleep(CFG.wikidata_api_delay)

        entities = wbi_actions.fetch_properties_batch(
            wbi=wikidata_wbi,
            pids=batch,
            file_name=f"properties_batch_pass2_{batch_count}",
        )

        log.info("Pass 2: fetched %d entities", len(entities))

        built_shells_batch = wbi_actions.build_batch_of_property_claims(
            wbi=wikidata_wbi,
            batch=batch,
            entities=entities,
            prop_mapping=prop_mapping,
            item_mapping=item_mapping,
        )
        log.info("Built batch of %d properties", len(built_shells_batch.props))

        #! BUILD ME
        #! imported_entities = wbi_actions.import_entities(wbi, placeholders)

        import_result = send_built_props_to_thread_pool(
            props=built_shells_batch.props,
            failed_pids=built_shells_batch.failed_pids,
            pass_num=2,
            conn=conn,
        )

        log.info("Pass 2: Property import batch completed", **import_result.get_lengths())

        # return PropertyImportResult(
        #     successful=import_result.successful,
        #     failed=import_result.failed,
        #     skipped_claims=skipped_claim_pids,
        #     failed_claims=failed_claim_pids,
        # )

        all_successful.update(import_result.successful)
        all_failed += import_result.failed
        # all_skipped += import_result.skipped
        # all_skipped_claims += import_result.skipped_claims
        # all_failed_claims += import_result.failed_claims

    return PropertyImportResult(
        successful=all_successful,
        failed=all_failed,
        # skipped=all_skipped,
        skipped_claims=all_skipped_claims,
        failed_claims=all_failed_claims,
    )


# ╔═════════════════════════╗
# ║    Outer Orchestrator   ║
# ╚═════════════════════════╝


def main() -> int:

    log.info("Starting import_properties.py")
    log.info("Global state: %s", g_state)

    try:
        init_result = init_and_logins()
    except Exception as e:
        log.error("Failed to run pass 0. Aborting. | Error: %s", str(e), exc_info=e)
        return 1

    conn = init_result.conn
    local_wbi = init_result.local_wbi
    wikidata_wbi = init_result.wikidata_wbi

    log.info("init_and_logins completed.")
    log.info("Global state: %s", g_state)

    if CFG.insert_stage_pauses:
        input("Press Enter to create initial properties...")

    try:
        create_initial_properties(local_wbi)
    except Exception as e:
        log.error(
            "Failed to setup initial properties on local instance. Aborting. | Error: %s",
            str(e),
            exc_info=e,
        )
        return 1

    if CFG.insert_stage_pauses:
        input("Press Enter to start pre_pass_fetching...")

    try:
        pids, not_imported = pre_pass_fetching(
            wikidata_wbi=wikidata_wbi, local_wbi=local_wbi, conn=conn
        )
    except Exception as e:
        log.error("Failed to run pre-fetching. Aborting. | Error: %s", str(e), exc_info=e)
        return 1

    if CFG.insert_stage_pauses:
        input("Press Enter to start Pass 1...")

    if not_imported:  # if there's any items in not_imported
        try:
            pass1_result = run_pass_1(local_wbi, conn, pids)
        except Exception as e:
            log.error("Pass 1 failed. Aborting. | Error: %s", str(e), exc_info=e)
            return 1
        if pass1_result is None:
            log.warning("Pass 1 quitting early for debugging")
            return 0

        log.info("Pass 1 completed", **pass1_result.get_lengths())
    else:
        log.info("Skipping Pass 1. No new PIDs to import.")

    if CFG.insert_stage_pauses:
        input("Press Enter to start Pass 2...")

    try:
        pass2_result = run_pass_2(local_wbi, conn)
    except Exception as e:
        log.error(
            "Pass 2 encountered an error. Aborting. | Error: %s", str(e), exc_info=e
        )
        return 1

    if pass2_result is None:
        log.warning("Pass 2 quitting early for debugging")
        return 0

    log.info("Pass 2 completed", **pass2_result.get_lengths())

    # We should now have lists of all PIDs and claim PIDs that were skipped
    # or failed in pass2_result. We can pass these into the next Stage.

    log.info("=== Import complete ===")
    conn.close()
    return 0


def entrypoint() -> None:
    try:
        result: int = main()
        sys.exit(result)
    except KeyboardInterrupt:
        print("\nAborting.\n", flush=True)
        sys.exit(130)


if __name__ == "__main__":
    entrypoint()
