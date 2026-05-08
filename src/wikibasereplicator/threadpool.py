# standard library
from typing import TYPE_CHECKING
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

if TYPE_CHECKING:
    import sqlite3


# third-party
import structlog
from wikibaseintegrator.entities import PropertyEntity, ItemEntity
from wikibaseintegrator.wbi_exceptions import MWApiError  # , MissingEntityException

# project
from usr_config import CFG  # this must be 1st
import db_config as db  # then everything else
import wbi_actions
from pydantic_models import ImporterBaseModel

log = structlog.get_logger()


class ThreadPoolResult(ImporterBaseModel):
    successful: dict[str, str]  # {wikidata_pid: local_pid}
    failed: list[str]


def send_built_props_to_thread_pool(
    props: dict[str, PropertyEntity],
    failed_pids: list[str],
    pass_num: int,
    conn: sqlite3.Connection | None = None,
) -> ThreadPoolResult:
    """
    Args:
        props: A dict of {wikidata_pid: PropertyEntity}
        failed_pids: A list to add PIDs that failed to import.
        pass_num: The current pass number.
        conn: The database connection object. Only need for Pass 1.
    """

    log.info(
        "Pass %d: starting to send %d properties to the thread pool.",
        pass_num,
        len(props),
    )

    abort = threading.Event()
    successful_pids: dict[str, str] = {}
    executor = ThreadPoolExecutor(max_workers=CFG.thread_pool_size)
    futures = {
        executor.submit(wbi_actions.write_entity, prop, abort): wikidata_pid
        for wikidata_pid, prop in props.items()
    }

    # Note above: futures could be a list, but in our case we want to keep
    # track of which future matches which wikidata PID, so we use a dict.

    # as_completed(futures) is a generator that yields each future as it
    # finishes, regardless of the order they were submitted.
    for future in as_completed(futures):
        wikidata_pid = futures[future]
        try:
            # future.result() either returns the return value of the future,
            # or re-raises whatever exception it threw.
            returned_prop = future.result()
        except Exception as e:
            log.error(
                "Pass %s: failed to write %s. Exception type: %s | Message: %s",
                pass_num,
                wikidata_pid,
                type(e).__name__,
                str(e),
            )
            if isinstance(e, MWApiError):
                # If this happens its because we've passed in an update that was
                # invalid or had a conflict in some way. The error_dict is a special
                # addition on the MWApiError class that contains all info we need.
                log.error("MWApiError error. Full error: %s", e)
                for key, value in e.error_dict.items():
                    log.error("MWApiError: %s: %s", key, value)
                log.error(
                    "MWApiError conflicting entity ids: %s", e.get_conflicting_entity_ids
                )

            if CFG.crash_on_failure:
                abort.set()
                executor.shutdown(wait=False, cancel_futures=True)
                raise
            failed_pids.append(wikidata_pid)
            continue
        else:
            # returned_prop here is similar to original `prop` but now with the rest
            # of the data from the server - for new objects it will now have a new PID.
            local_pid = returned_prop.id
            assert local_pid is not None

            if pass_num == 1:
                assert (
                    conn is not None
                ), f"Pass {pass_num} should not be run without a DB connection"
                try:
                    db.record_mapping(
                        conn=conn,
                        original_id=wikidata_pid,
                        local_id=local_pid,
                        entity_type=db.EntityType.PROPERTY,
                    )
                except Exception as e:
                    log.error("Pass %s: Failed to record mapping", pass_num, exc_info=e)
                    failed_pids.append(wikidata_pid)
                    continue

            successful_pids[wikidata_pid] = local_pid

            # Code below is just for logging
            label = returned_prop.labels.get(language="en")
            if label is not None:
                label = label.value

            if pass_num == 0:
                log.info(
                    "Added %s -> %s | %s | %s",
                    wikidata_pid,
                    local_pid,
                    label,
                    str(returned_prop.labels),
                )
            elif pass_num == 1:
                assert isinstance(returned_prop, PropertyEntity)
                log.info(
                    "Added %s -> %s | %s | %s",
                    wikidata_pid,
                    local_pid,
                    label,
                    str(returned_prop.datatype),
                )
            elif pass_num == 2:
                assert isinstance(returned_prop, ItemEntity)
                log.info(
                    "Updated local prop %s (Wikidata: %s) | %s | claims: %s",
                    local_pid,
                    wikidata_pid,
                    label,
                    len(returned_prop.claims),
                )

    executor.shutdown()
    return ThreadPoolResult(
        successful=successful_pids,
        failed=failed_pids,
    )
