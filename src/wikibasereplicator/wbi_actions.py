# standard library
from typing import Any, cast
import time
import json
from pathlib import Path
import threading
import sqlite3

# third-party
import requests
import structlog
from pydantic import ConfigDict
from wikibaseintegrator import WikibaseIntegrator
from wikibaseintegrator import datatypes as wbi_datatypes
from wikibaseintegrator.wbi_enums import ActionIfExists
from wikibaseintegrator.models import Claim
import wikibaseintegrator.wbi_helpers as wbi_helpers
from wikibaseintegrator.entities import PropertyEntity, ItemEntity  # , BaseEntity
from wikibaseintegrator.datatypes import BaseDataType
from wikibaseintegrator.wbi_enums import WikibaseSnakType
from wikibaseintegrator.wbi_exceptions import (
    MWApiError,
    ModificationFailed,
    SaveFailed,
    NonExistentEntityError,
    MaxRetriesReachedException,
    MissingEntityException,
    SearchError,
)

# project
from usr_config import CFG
import db_config as db
import wbi_config
from pydantic_models import ImporterBaseModel
from api_wrapper import wbi_helper_helper
from global_state import g_state

log = structlog.get_logger()


class PlaceholderClaim(BaseDataType):
    DTYPE = "placeholder"

    def __init__(self, local_pid: str, wikidata_qid: str, **kwargs: Any):
        super().__init__(prop_nr=None, **kwargs)

        self.local_pid = local_pid
        self.wikidata_qid = wikidata_qid


# ╔═════════════════════════════╗
# ║   Data fetching functions   ║
# ╚═════════════════════════════╝

def get_wikibase_stats(wbi: WikibaseIntegrator) -> dict[str, Any]:
    """Request stats from whatever instance the WBI object is logged in to.
    Will raise an error if the WBI object is not logged in."""

    if not wbi.login:
        raise RuntimeError("wbi.login is None")

    data = {
        "action": "query",
        "meta": "siteinfo",
        "siprop": "statistics",
        "format": "json",
    }

    result = wbi_helper_helper(wbi, data)

    assert isinstance(result, dict)
    stats = result["query"]["statistics"]
    assert isinstance(stats, dict)
    assert isinstance(stats["pages"], int)
    return stats


def get_all_ids_wbi(
    namespace_id: int, 
    wbi: WikibaseIntegrator,
) -> list[str]:

    all_ids: list[str] = []
    params: dict[str, Any] = {
        'action': 'query',
        'list': 'allpages',
        'apnamespace': namespace_id,
        'aplimit': 'max', # Use 'max' to leverage admin status
        'apfilterredir': 'nonredirects'
    }

    #! Last thought: Gotta test out how fast this thing can go on a local instance
    # where we have admin rights.

    while True:
        response = wbi_helper_helper(wbi, params)
        
        try:
            query = response['query']['allpages']
        except KeyError:
            log.error("wbi_helper_helper response is missing either 'query' or 'allpages'")
            raise

        for page in query['allpages']:
            title = page['title']
            # Strips "Property:" prefix if in property namespace
            entity_id = title.split(':')[-1] if ':' in title else title
            all_ids.append(entity_id)

        # pagination
        if 'continue' in response:
            params.update(response['continue'])
        else:
            break
            
    return all_ids


def fetch_all_property_ids(wikidata_wbi: WikibaseIntegrator) -> list[str]:
    """
    Query Wikidata's SPARQL endpoint for all non-ExternalId property IDs.
    ExternalId properties (IMDB, etc.) are excluded since they reference
    external systems that won't exist in a local instance.

    Returns:
        A list of all internal property PIDs as strings. (ie ["P6", "P10"...])
    """

    query = Path("main_backend/sparql/all_internal_props.sparql").read_text()

    file_path = CFG.local_storage_path / "all_internal_props.json"
    if file_path.exists():
        with open(file_path, "r") as f:
            results_str = f.read()
            results = json.loads(results_str)
        log.info("Using cached results from %s", file_path)

    else:
        start_time = time.time()
        log.info("Starting query for all non-ExternalId properties...")

        # ? results here is the return of response.json() from requests library
        try:
            results = wbi_helpers.execute_sparql_query(
                query=query,
                user_agent=CFG.wikidata_agent_header,
                max_retries=CFG.wikidata_api_attempts,
                retry_after=CFG.wikidata_rate_limited_wait,
            )
        except Exception as e:
            log.error(
                "Failed to execute SPARQL query after %d attempts",
                CFG.wikidata_api_attempts,
            )
            raise

        log.info("Request completed. Time taken: %s", f"{time.time() - start_time:.2f}")

        # save the results in case we need to run the script again
        with open(file_path, "w") as f:
            f.write(json.dumps(results))
        log.info("Wrote %s to disk", file_path)

    assert isinstance(results, dict)
    bindings = results["results"]["bindings"]

    # # Extract the PID as string with leading P from the full URI:
    # # e.g. "http://www.wikidata.org/entity/P31" -> "P31"
    pids = [entry["prop"]["value"].split("/")[-1] for entry in bindings]
    return pids



def fetch_properties_batch(
    wbi: WikibaseIntegrator, pids: list[str], file_name: str
) -> dict[str, dict[Any, Any]]:
    """
    Fetch a batch of up to 500 properties using a WikibaseIntegrator instance.
    Returns the raw 'entities' dict from the API response.

    If the login has the apihighlimits right, the batch size can be up to 500.
    Otherwise, the batch size is limited to 50.

    Args:
        wbi: The WikibaseIntegrator instance to use for the API call.
        pids: A list of PIDs to fetch
        file_name: The name of the file to write the results to (if USED_CACHED_RESULTS).
        Do not include the trailing ".json" extension.
    """

    assert wbi.login is not None
    wikidata: bool = (wbi.login.mediawiki_api_url == CFG.wikidata_api_url)
    batch_length = len(pids)
    if batch_length > 50 and not g_state.wikidata_limits:
        log.warning(
            "You don't have apihighlimits for this login. Fetching %d properties "
            "will return an error.", batch_length
        )
        input("Press Enter to continue (this will likely crash)...")

    log.info("Fetching %d properties...", batch_length)

    file_path = CFG.local_storage_path / f"{file_name}.json"
    if CFG.use_cached_results and file_path.exists():
        with open(file_path, "r") as f:
            results_str = f.read()
            results = json.loads(results_str)
        log.info("Using cached results from %s", file_path)

    else:
        data={
            "action": "wbgetentities",
            "ids": "|".join(pids),
            "format": "json",
            "languages": "en",  # fetch all languages by omitting this
        }

        results = wbi_helper_helper(wbi, data)

        with open(file_path, "w") as f:
            f.write(json.dumps(results))
        log.info("Wrote %s to disk", file_path)

    assert isinstance(results, dict)
    entities = results["entities"]
    assert isinstance(entities, dict)
    entities = cast(dict[str, dict[Any, Any]], entities)
    return entities


# ╔═════════════════════════════╗
# ║      Writing functions      ║
# ╚═════════════════════════════╝

def write_entity(
    entity: PropertyEntity | ItemEntity, abort_event: threading.Event
) -> PropertyEntity | ItemEntity:
    """This will take either a PropertyEntity or an ItemEntity, perform the write, then
    return the full entity it receives back from the server, which contains the existing
    data in addition to whatever changes were just written. For a new entity this would
    thus return a mostly identical entity, but with the new PID/QID.

    Returns a PropertyEntity or ItemEntity if it succeeds, otherwise raises an exception.
    """

    delay = CFG.local_write_delay
    for attempt in range(CFG.local_write_attempts):
        if abort_event.is_set():
            log.warning("Write aborted for PID: %s", entity.id)
            break
        try:
            return entity.write()
        # If its one of the following exceptions, it definitely won't work
        # regardless of retry attempts, so we can just raise it.
        except (
            MWApiError,
            MaxRetriesReachedException,
            MissingEntityException,
            SearchError,
        ) as e:
            raise
        # If its not one of the above exceptions, it might be something like
        # an OS error or network error, so we'll log it and try again.
        except Exception as e:
            log.warning("Failed to write item", exc_info=e)
            if CFG.crash_on_failure:
                raise
            if attempt == CFG.local_write_attempts - 1:
                raise
            time.sleep(delay)
            delay *= 2
    raise RuntimeError("Failed to write item")


def import_entities(
    wbi: WikibaseIntegrator, placeholders: dict[str, PlaceholderClaim]
) -> dict[str, str]:
    """
    Import all entities that are referenced by the placeholder claims.
    Returns a dict of {wikidata_pid: local_pid} for all entities that were
    successfully imported.
    """
    return {}


# ╔═════════════════════════════╗
# ║     Building functions      ║
# ╚═════════════════════════════╝


def build_claim(
    mainsnak: dict[str, Any],
    prop_local_pid: str,
    prop_mapping: dict[str, str | None],
    item_mapping: dict[str, str | None],
) -> BaseDataType | None:
    """
    Attempt to construct one WikibaseIntegrator claim from a raw Wikidata mainsnak dict.
    Returns None if the claim can't be built (unknown datatype, missing mapping, etc.).

    `BaseDataType` inherits from `Claim`, and WikibaseIntegrator's datatypes
    all inherit from `BaseDataType` and are thus all types of `Claim`.

    Only handles mainsnak values - qualifiers and references are omitted for now
    since they add significant complexity and property-level claims rarely need them.
    """

    # The `mainsnak` dict is the value of a "mainsnak".
    # A mainsnak might look like this:

    # "mainsnak": {
    #     "snaktype": "value",
    #     "property": "P2559",
    #     "hash": "d98f89610c1786c577c8c02571a57f8e1e94637b",
    #     "datavalue": {
    #         "value": {
    #             "text": "blanda inte ihop med P186",
    #             "language": "sv"
    #         },
    #         "type": "monolingualtext"
    #     },
    #     "datatype": "monolingualtext"
    # }

    snaktype = mainsnak.get("snaktype")  # above example: "value"
    datatype = mainsnak.get("datatype", "")  # above example: "monolingualtext"
    datavalue = mainsnak.get("datavalue", {})  # above: dict with "value" and "type"
    value = datavalue.get("value")  # above: dict with "text" and "language"

    # First handle the novalue and somevalue snaktypes. These appear sometimes
    # if someone has specifically made a claim that some value is missing or
    # unknown. Sometimes this is useful for ontological reasons.
    # WikibaseIntegrator doesn't have a specific datatype for these claims,
    # you just use the BaseDataType with snaktype NO_VALUE or UNKNOWN_VALUE.

    if snaktype == "novalue":
        return BaseDataType(prop_nr=prop_local_pid, snaktype=WikibaseSnakType.NO_VALUE)

    elif snaktype == "somevalue":
        return BaseDataType(
            prop_nr=prop_local_pid, snaktype=WikibaseSnakType.UNKNOWN_VALUE
        )

    elif snaktype != "value" or value is None:
        log.debug("Skipping claim with invalid snaktype '%s'", snaktype)
        return None

    try:
        if datatype == "wikibase-item":
            # value is a dict like {"entity-type": "item", "numeric-id": 123, "id": "Q123"}
            # We extract the QID string from "id".
            wikidata_qid = value["id"]
            assert isinstance(wikidata_qid, str)
            assert wikidata_qid.startswith("Q")

            #! Note: Its maybe not a good idea to rely on the item mapping table here
            #! instead of just querying Wikibase directly
            local_qid = item_mapping.get(value["id"])
            if local_qid is None:
                # If it's not in the mapping then this item has not been imported yet.
                return PlaceholderClaim(
                    local_pid=prop_local_pid, wikidata_qid=wikidata_qid
                )
            else:
                return wbi_datatypes.Item(value=local_qid, prop_nr=prop_local_pid)

        elif datatype == "wikibase-property":
            # value is a dict like {"entity-type": "property", "numeric-id": 123, "id": "P123"}
            # We look up the local PID in the mapping (Wikidata PID -> local PID).
            local_pid = prop_mapping.get(value["id"], "notfound")
            if local_pid is None:
                # If it's not in the mapping, the property was skipped during import
                # (e.g. ExternalId properties are not cloned), so we can't build this claim.
                return None
            return wbi_datatypes.Property(value=local_pid, prop_nr=prop_local_pid)

        elif datatype == "string":
            # For plain strings, the Wikidata API returns value as a bare string,
            # not a nested dict. This is one of the few datatypes where datavalue.value
            # is not a JSON object. So value here is already the string we want.
            return wbi_datatypes.String(value=value, prop_nr=prop_local_pid)

        elif datatype == "url":
            # Same as string — datavalue.value is a bare string containing the URL.
            return wbi_datatypes.URL(value=value, prop_nr=prop_local_pid)

        elif datatype == "monolingualtext":
            # value is a dict like {"text": "some text", "language": "en"}
            # This is demonstrated in the example above.
            # We extract both fields explicitly since MonolingualText needs them separately.
            return wbi_datatypes.MonolingualText(
                text=value["text"], language=value["language"], prop_nr=prop_local_pid
            )

        elif datatype == "quantity":
            # value is a dict like:
            # {"amount": "+3", "unit": "1", "upperBound": "+3", "lowerBound": "+3"}
            # amount is a string with a leading + or - sign (e.g. "+42", "-3.5").
            # We only pass amount here, ignoring unit and bounds — unit is a full item URL
            # on Wikidata (e.g. "http://www.wikidata.org/entity/Q11573") which would need
            # its own rewriting to be meaningful on the local instance.
            return wbi_datatypes.Quantity(amount=value["amount"], prop_nr=prop_local_pid)

        elif datatype == "time":
            # value is a dict like:
            # {"time": "+2012-01-01T00:00:00Z", "precision": 9, "calendarmodel": "..."}
            # precision is an integer (0-14) representing granularity: 9=year, 10=month, 11=day etc.
            # calendarmodel and timezone are ignored here for simplicity.
            return wbi_datatypes.Time(
                time=value["time"],
                precision=value["precision"],
                prop_nr=prop_local_pid,
            )

        elif datatype == "globe-coordinate":
            # value is a dict like:
            # {"latitude": 51.5, "longitude": -0.1, "precision": 0.01, "globe": "..."}
            # precision here is a float representing coordinate precision in degrees.
            # globe (which planet/body) is ignored — defaults to Earth in WikibaseIntegrator.
            return wbi_datatypes.GlobeCoordinate(
                latitude=value["latitude"],
                longitude=value["longitude"],
                precision=value["precision"],
                prop_nr=prop_local_pid,
            )

        else:
            # Unhandled datatype (e.g. "math", "musical-notation", "tabular-data",
            # "geo-shape", "lexeme", "form", "sense"). These are rare on property pages
            # and would need special handling if encountered.
            log.debug("Unhandled datatype '%s'", datatype)
            return None

    except Exception as e:
        log.debug("Could not build claim for datatype '%s'", datatype, exc_info=e)
        return None

class BuildPropertyShellsResult(ImporterBaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    props: dict[str, PropertyEntity]
    null_mappings: list[str]
    failed_pids: list[str]


def build_batch_of_property_shells(
    wbi: WikibaseIntegrator,
    conn: sqlite3.Connection,
    batch: list[str],
    entities: dict[str, dict[Any, Any]],
    prop_mapping: dict[str, str | None],  # {wikidata_id: local_id}
) -> BuildPropertyShellsResult:
    """
    Create properties on the local instance with only their metadata (no claims).
    We deliberately omit claims here because claims reference other properties
    by PID, and during Pass 1 those local PIDs may not exist yet.

    Returns a list of the successful newly assigned local PIDs.
    """

    # One entity_data dict looks like this:

    # "P169": {
    #   "pageid": 5345293,
    #   "ns": 120,
    #   "title": "Property:P169",
    #   "lastrevid": 2460806261,
    #   "modified": "2026-02-05T05:35:26Z",
    #   "type": "property",
    #   "datatype": "wikibase-item",
    #   "id": "P169",
    #   "labels": {
    #     "en": {
    #       "language": "en",
    #       "value": "chief executive officer"
    #     }
    #   },
    #   "descriptions": {
    #     "en": {
    #       "language": "en",
    #       "value": "highest-ranking corporate officer appointed as the CEO within an organization"
    #     }
    #   },
    #   "aliases": {
    #     "en": [
    #       {
    #         "language": "en",
    #         "value": "CEO"
    #       },
    #       {
    #         "language": "en",
    #         "value": "chief executive"
    #       },
    #       {
    #         "language": "en",
    #         "value": "executive director"
    #       }
    #     ]
    #   },
    #   "claims": {
    #     "P31": [
    #       {
    #         "mainsnak": {
    #           ...

    # * First we want to build a list of PropertyEntities, one for each PID,
    # * so we can submit them all at once.

    props: dict[str, PropertyEntity] = {}
    null_mappings: list[str] = []
    failed_pids: list[str] = []
    for wikidata_pid in batch:

        # Every key in the 'entities' dict is a PID as a string
        entity_data = entities.get(wikidata_pid)
        if entity_data is None or "missing" in entity_data:
            # AFAIK this should not happen here, but it's a good habit to check.
            log.error("Pass 1: %s not found in API response, failing", wikidata_pid)
            failed_pids.append(wikidata_pid)
            continue

        datatype_value = entity_data["datatype"]
        datatype_cls = wbi_config.DATATYPE_MAP.get(datatype_value)
        log1 = log.bind(datatype=datatype_value)

        if datatype_cls is None:

            # ? Anything we hit at this stage should be a PID that is not already
            # in the database. The prefiltering should have already skipped it.
            # Logically this should be impossible, but we'll check anyway.
            if prop_mapping.get(wikidata_pid):
                raise RuntimeError(
                    "Pass 1: PID %s already in mapping table", wikidata_pid
                )
            try:
                db.record_mapping(
                    conn=conn,
                    original_id=wikidata_pid,
                    local_id=None,
                    entity_type=db.EntityType.PROPERTY,
                )
            except Exception as e:
                log1.error("Pass 1: Failed to record mapping", exc_info=e)
                failed_pids.append(wikidata_pid)
                continue
            null_mappings.append(wikidata_pid)
            continue

        # * Create the new property object
        prop: PropertyEntity = wbi.property.new(datatype=datatype_cls.DTYPE)

        # Available claim actions:
        # - KEEP: The original claim will be kept and the new one will not be added
        #   if there is already one with this property number
        # - APPEND_OR_REPLACE: The new claim will be added only if the new one is different
        #   (by comparing values)
        # - FORCE_APPEND: The new claim will be added even if already exists
        # - REPLACE_ALL: The new claim will replace the old one
        # - MERGE_REFS_OR_APPEND (*new?): Add the new element to the property if it does not,
        #   exist otherwise merge the references, adding the references for the new claim as
        #   a new reference block.

        # Because we checked for which properties already existed before passing the
        # 'batch' list to this function, we know that all the properties being created
        # here should be new/not in DB yet. By using the KEEP action here,
        # if it encounters any existing properties, the write action should fail,
        # and be added to the "failed_pids" list at write time.

        for lang, label_data in entity_data.get("labels", {}).items():
            prop.labels.set(
                language=lang,
                value=label_data["value"],
                action_if_exists=ActionIfExists.KEEP,
            )

        for lang, desc_data in entity_data.get("descriptions", {}).items():
            desc_value = desc_data["value"]
            if len(desc_value) > 250:
                log1.debug("Truncating description for %s", wikidata_pid)
                desc_value = desc_value[:232] + "...[limit reached]"
            prop.descriptions.set(
                language=lang,
                value=desc_data["value"][:250],
                action_if_exists=ActionIfExists.KEEP,
            )

        for lang, alias_list in entity_data.get("aliases", {}).items():
            for alias_data in alias_list:
                prop.aliases.set(
                    language=lang,
                    values=alias_data["value"],
                    action_if_exists=ActionIfExists.KEEP,
                )

        props[wikidata_pid] = prop
        log1.debug("Added %s to props", wikidata_pid)

    return BuildPropertyShellsResult(
        props=props,
        null_mappings=null_mappings,
        failed_pids=failed_pids,
    )


class BuildPropertyClaimsResult(ImporterBaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    props: dict[str, PropertyEntity]
    failed_pids: list[str]
    # null_mappings: list[str]


def build_batch_of_property_claims(
    wbi: WikibaseIntegrator,
    batch: list[str],
    entities: dict[str, dict[Any, Any]],
    prop_mapping: dict[str, str | None],  # {wikidata_id: local_id}
    item_mapping: dict[str, str | None],  # {wikidata_id: local_id}
) -> BuildPropertyClaimsResult:
    """
    Load the already-created local property and attach any claims from the
    Wikidata entity, rewriting all PIDs to their local equivalents.
    """

    # "P10672": {
    #   ...
    #   "type": "property",
    #   "datatype": "wikibase-item",
    #   "id": "P10672",
    #   ...
    #   "claims": {
    #     "P3254": [
    #       {
    #         "mainsnak": {
    #           "snaktype": "value",
    #           "property": "P3254",
    #           "hash": "93c5d8c5e0ec192e58f247cc0bf5716908792f35",
    #           "datavalue": {
    #             "value": "https://www.wikidata.org/wiki/Wikidata:Property_proposal/uses_natural_resource",
    #             "type": "string"
    #           },
    #           "datatype": "url"
    #         },
    #         "type": "statement",
    #         "id": "P10672$35db2c49-4ac3-b082-6d5f-f04371391714",
    #         "rank": "normal"
    #       }
    #     ],
    #     "P31": [
    #       {
    #         "mainsnak": {
    #           ...

    # ? Q: What are claims?
    # ? A: Claims are triples of the form (subject -> property -> value).
    # In the API Response, "claims" is a dict where the keys are PIDs
    # (as strings) and the values are lists of dicts (JSON objects).
    # The 'claim_pid' below is the property being used for the claim (NOT
    # the PID of the subject, which in this case is the parent property).
    # eg. Our 'subject' (wikidata_pid) has a 'claims' dict, which contains
    # 'claim_pid's, each with a value of a list of 'snaks'.

    props: dict[str, PropertyEntity] = {}

    # outer key is wikidata PID, inner key is claim PID
    placeholders: dict[str, dict[str, PlaceholderClaim]] = {}

    # skipped_pids: list[str] = []
    skipped_claim_pids: list[str] = []
    failed_claim_pids: list[str] = []
    claims_counter: int = 0

    for wikidata_pid in batch:

        entity_data = entities[wikidata_pid]

        raw_claims = entity_data.get("claims")
        if raw_claims is None:
            # This would probably be unusual for most things, but it's possible.
            log.warning("No claims found for %s", wikidata_pid)
            continue

        assert isinstance(raw_claims, dict)

        log.debug("Starting work on: %s -- raw claims: %s", wikidata_pid, len(raw_claims))

        # * TO recap mentally: raw_claims is the property type for each statement.
        # Each one can have multiple statements, each with a mainsnak and qualifiers.
        # For example "instance of (P31)" will be a single raw claim, sometimes
        # containing multiple statements.

        claims: list[Claim] = []
        placeholders_counter = 0
        for claim_pid, snak_list in raw_claims.items():

            # We gotta check to see if the claim PID is in the mapping table.
            # If not, it's a PID that was skipped in Pass 1 (or not part of the
            # internal property namespace), so we can skip it here.
            local_claim_pid = prop_mapping.get(claim_pid)
            if local_claim_pid is None:
                log.debug("Skipping claim with unknown PID: %s", claim_pid)
                skipped_claim_pids.append(wikidata_pid)
                continue

            assert isinstance(snak_list, list)
            log.debug(
                "raw_claims for PID %s has %d statements", wikidata_pid, len(snak_list)
            )
            for snak_entry in snak_list:
                # we only want the mainsnak of each claim, which avoids the qualifiers
                assert isinstance(snak_entry, dict)
                snak_entry = cast(dict[str, Any], snak_entry)

                mainsnak = snak_entry["mainsnak"]  # mainsnak is always present

                try:
                    claim = build_claim(
                        mainsnak=mainsnak,
                        prop_local_pid=local_claim_pid,
                        prop_mapping=prop_mapping,
                        item_mapping=item_mapping,
                    )
                except Exception as e:
                    log.error("Failed to build claim", exc_info=e)
                    failed_claim_pids.append(wikidata_pid)
                    if CFG.crash_on_failure:
                        raise
                    continue
                if claim is None:
                    log.debug(
                        "Invalid or Unsupported claim of type '%s' for PID: %s",
                        mainsnak["datatype"],
                        wikidata_pid,
                    )
                    skipped_claim_pids.append(wikidata_pid)
                else:
                    claims.append(claim)

                # If claim is a placeholder, we deal with these separately
                if isinstance(claim, PlaceholderClaim):
                    log.debug("Adding placeholder claim for PID: %s", wikidata_pid)

                    claims_dict = placeholders.get(wikidata_pid)
                    if claims_dict is None:
                        placeholders[wikidata_pid] = {}
                    placeholders[wikidata_pid][claim_pid] = claim
                    placeholders_counter += 1

        if not claims:
            continue

        # * This is the point we create the property object.
        local_pid = prop_mapping[wikidata_pid]
        assert local_pid is not None, "Local PID is None in mapping"
        prop = wbi.property.get(entity_id=local_pid)

        prop.claims.add(claims, action_if_exists=ActionIfExists.KEEP)
        claims_counter += len(claims)
        props[wikidata_pid] = prop
        log.info(
            "Prepared %d claims and %d placeholders to be submitted for PID: %s",
            len(claims),
            placeholders_counter,
            wikidata_pid,
        )

    # Before starting the properties import, we need to import all the entities
    # required for the claims that are wikibase-items (Otherwise those claims
    # will fail to be written to the local instance).
    # We'll pass in the list of Wikidata PIDs that are wikibase-items, and
    # get back a list of new local PIDs for those entities.
    amt_of_placeholders = 0
    for wikidata_pid, claims_dict in placeholders.items():
        amt_of_placeholders += len(claims_dict)

    log.info(
        "Claims in this batch: %d | Placeholder claims: %d | Total: %d",
        claims_counter,
        amt_of_placeholders,
        claims_counter + amt_of_placeholders,
    )

    return BuildPropertyClaimsResult(
        props=props,
        failed_pids=failed_claim_pids,
        # null_mappings=null_mappings,
    )

