# standard library
from typing import Any
import time
import threading

# third-party
import requests
import structlog
from pydantic import BaseModel, ConfigDict
from wikibaseintegrator import WikibaseIntegrator, wbi_login, datatypes
from wikibaseintegrator.wbi_config import config as wbi_config_dict

# project
from usr_config import CFG
from global_state import g_state
from api_wrapper import wbi_helper_helper

log = structlog.get_logger()

# Not every Wikidata datatype has a direct local equivalent (e.g. geo-shape
# references Wikimedia Commons). We skip any datatype we can't map cleanly
# rather than importing a property with the wrong type.

DATATYPE_MAP: dict[str, type[datatypes.BaseDataType]] = {
    "string": datatypes.String,
    "monolingualtext": datatypes.MonolingualText,
    "quantity": datatypes.Quantity,
    "time": datatypes.Time,
    "globe-coordinate": datatypes.GlobeCoordinate,
    "url": datatypes.URL,
    "commonsMedia": datatypes.CommonsMedia,
    "wikibase-item": datatypes.Item,
    "wikibase-property": datatypes.Property,
}


# Ran in import_properties.py:main()
def make_wikibase_integrators() -> tuple[WikibaseIntegrator, WikibaseIntegrator]:
    """
    Authenticate against the local Wikibase instance and return a
    WikibaseIntegrator instance pointed at it, logged in with the
    credentials in CFG.

    Returns:
        A tuple of two WikibaseIntegrator instances: the first pointed at the local
        instance, the second pointed at the Wikidata (Source) instance.
    Raises:
        RuntimeError if any wbi_config endpoint is unreachable.
    """

    # wbi_config_dict["MEDIAWIKI_API_URL"] = f"{CFG.local_mediawiki_url}/w/api.php"
    # wbi_config_dict["SPARQL_ENDPOINT_URL"] = f"{CFG.local_wdqs_endpoint}/bigdata/sparql"
    # wbi_config_dict["WIKIBASE_URL"] = CFG.local_mediawiki_url
    # wbi_config_dict["USER_AGENT"] = CFG.local_agent_header

    test_result = test_wikibase_endpoints()
    log.info("local endpoints test completed. Test result: %s", test_result)
    if test_result is False:
        raise RuntimeError("wbi_config test failed")

    local_login: wbi_login.Login = wbi_login.Login(
        user=CFG.local_bot_username,
        password=CFG.local_bot_password,
        mediawiki_api_url=CFG.local_api_url,
        token_renew_period=1800,  # ? this is the default - 30 min
        user_agent=CFG.local_agent_header,
    )

    wikidata_login: wbi_login.Login = wbi_login.Login(
        user=CFG.wikidata_bot_username,
        password=CFG.wikidata_bot_password,
        mediawiki_api_url=CFG.wikidata_api_url,
        token_renew_period=1800,
        user_agent=CFG.wikidata_agent_header,
    )

    local_username = CFG.local_bot_username.split("@")[0]
    g_state.local_username = local_username

    wikidata_username = CFG.wikidata_bot_username.split("@")[0]
    g_state.wikidata_username = wikidata_username

    try:
        local_wbi = get_validated_wbi_obj(
            login=local_login, username=local_username, is_local=True
        )
    except Exception as e:
        log.error("Failed to get local WikibaseIntegrator object. Aborting.", exc_info=e)
        raise

    log.info("Logged in successfully to local Wikibase instance")

    if CFG.pause_on_errors:
        input("Press Enter to log into Wikidata...")

    try:
        wikidata_wbi = get_validated_wbi_obj(
            login=wikidata_login, username=wikidata_username, is_local=False
        )
    except Exception as e:
        log.error(
            "Failed to get Wikidata WikibaseIntegrator object. Aborting.", exc_info=e
        )
        raise

    log.info("Logged in successfully to Wikidata (Source) Wikibase instance")

    return local_wbi, wikidata_wbi


def test_wikibase_endpoints() -> bool:
    """
    Sanity-check the local API URLs before doing any real work. This is
    done using the requests library so WikibaseIntegrator is not involved.
    Returns True if successful, False if not.

    Raises:
        RuntimeError with a descriptive message if any check fails.
    """

    log.debug("Testing local wikibase endpoints...")

    # meta: siteinfo is a sub-parameter of query that asks for general metadata
    # about the wiki itself — its name, language, software version, etc.
    siteinfo_query = {"action": "query", "meta": "siteinfo", "format": "json"}

    checks: dict[str, tuple] = {
        "Local Wikibase API": (
            CFG.local_api_url,
            siteinfo_query
        )

    }

    if CFG.local_wdqs_enabled:
        checks["Local SPARQL endpoint"] = (
            wbi_config_dict["SPARQL_ENDPOINT_URL"],
            # The ?s ?p ?o pattern means "match any triple at all" — all three are
            # unbound variables, so it's essentially "give me any one row from the database."
            # If the database is empty this will just return an empty result set.
            {"query": "SELECT ?s WHERE { ?s ?p ?o } LIMIT 1", "format": "json"},
        )

    test_result = True
    for label, (url, params) in checks.items():
        log1 = log.bind(url=url)
        try:
            resp = requests.get(url, params=params, timeout=5)
            resp.raise_for_status()
        except requests.exceptions.ConnectionError as e:
            log1.error("Failed to connect to %s", label, exc_info=e)
            test_result = False
        except requests.exceptions.Timeout as e:
            log1.error("Request to %s timed out", label, exc_info=e)
            test_result = False
        except requests.exceptions.HTTPError as e:
            log1.error("HTTP %s from %s", e.response.status_code, label, exc_info=e)
            test_result = False
        else:
            log1.info("%s OK. Response: %s...", label, resp.text[:120])

    return test_result


def get_validated_wbi_obj(
    login: wbi_login.Login, username: str, is_local: bool
) -> WikibaseIntegrator:
    "is_local: True for local, False for source"

    wbi_instance = "local" if is_local else "source"

    try:
        wbi = WikibaseIntegrator(login=login)
    except Exception as e:
        log.error(
            "Failed to login to %s wikibase (%s). Aborting. | Error: %s",
            wbi_instance,
            login.mediawiki_api_url,
            str(e),
            exc_info=e,
        )
        raise

    if is_local:
        g_state.local_login_time = time.time()
    else:
        g_state.wikidata_login_time = time.time()

    log.info(
        "WikibaseIntegrator logged in to %s wikibase (%s) Successfully. Testing...",
        wbi_instance,
        login.mediawiki_api_url,
    )

    data={
        "action": "query",
        "meta": "userinfo",
        "uiprop": "rights",
        "format": "json",
    }
    if is_local:
        url = CFG.local_api_url
        agent = CFG.local_agent_header
    else:
        url = CFG.wikidata_api_url
        agent = CFG.wikidata_agent_header
    try:

        # this will error if credentials are wrong or the session is invalid
        response = wbi_helper_helper(
            wbi=wbi,
            data=data
        )
    except Exception as e:
        log.error("Error while testing wbi session", exc_info=e)
        raise

    log.debug("Test: wbi session received response", response=response)

    # `response` will look like this:
    # {
    #     "warnings": {"main": {"*": "Unrecognized parameter: token."}},
    #     "batchcomplete": "",
    #     "query": {"userinfo": {"id": 2, "name": "Brent"}},
    # }

    try:
        userinfo = response["query"]["userinfo"]
    except KeyError:
        log.error(
            "wbi session userinfo check failed. Response is missing keys for "
            "either 'query' or 'userinfo'.",
            response=response,
        )
        raise

    # userinfo looks like this: {"id": 2, "name": "Brent"}
    try:
        usr_name = userinfo["name"]
    except KeyError:
        log.error(
            "wbi session userinfo check failed. Response is missing key: 'name'.",
            response=response,
        )
        raise

    assert isinstance(usr_name, str)
    usr_name = usr_name.replace(" ", "_")
    if usr_name != username:
        log.error(
            "wbi session returned unexpected username. Expected '%s' but " "got: '%s'.",
            username,
            userinfo["name"],
        )
        raise ValueError("wbi session returned unexpected username: %s" % usr_name)

    try:
        rights = response["query"]["userinfo"]["rights"]
    except KeyError:
        log.error(
            "wbi session userinfo check failed. Response is missing key 'rights'.",
            response=response,
        )
        raise
    log.debug("Test: wbi session rights: %s", rights)

    has_highlimits = "apihighlimits" in rights
    if is_local:
        g_state.local_rights = rights
        g_state.local_limits = has_highlimits
    else:
        g_state.wikidata_rights = rights
        g_state.wikidata_limits = has_highlimits
    
    if has_highlimits:
        log.info("Bot session for %s has apihighlimits", username)
    else:
        log.warning("Bot session for %s does not have apihighlimits", username)

    return wbi
