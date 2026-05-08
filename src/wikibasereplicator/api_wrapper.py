from typing import Any
import time

from wikibaseintegrator import WikibaseIntegrator, wbi_helpers
import structlog

from usr_config import CFG

log = structlog.get_logger()


def wbi_helper_helper(
    wbi: WikibaseIntegrator, data: dict[str, Any]
) -> dict[str, Any]:
    """Helper function to wrap the WikibaseIntegrator helper function.
    Remember you generally should not wrap this in a try/except block.
    The mediawiki_api_call_helper function already handles retries and logging.
    """

    if not wbi.login:
        raise RuntimeError("wbi.login is None")

    if wbi.login.mediawiki_api_url == CFG.wikidata_api_url:
        user_agent = CFG.wikidata_agent_header
        log.debug("Detected using Wikidata (Source) API")
    elif wbi.login.mediawiki_api_url == CFG.local_api_url:
        user_agent = CFG.local_agent_header
        log.debug("Detected using local (Target) API")
    else:
        raise RuntimeError(
            "wbi.login.mediawiki_api_url does not match "
            "CFG.wikidata_api_url or CFG.local_api_url"
        )

    start_time = time.time()

    # ? results here is the response.json() from the requests library
    results = wbi_helpers.mediawiki_api_call_helper(
        data=data,
        login=wbi.login,
        user_agent=user_agent,
        mediawiki_api_url=wbi.login.mediawiki_api_url,
        max_retries=CFG.wikidata_api_attempts,
        retry_after=CFG.wikidata_rate_limited_wait,
    )

    log.info("Request completed. Time taken: %s", f"{time.time() - start_time:.2f}")

    return results