import requests
from typing import Any

from usr_config import CFG

def get_local_wikibase_stats() -> dict[str, Any]:

    data = {
        "action": "query",
        "meta": "siteinfo",
        "siprop": "statistics",
        "format": "json",
    }

    response = requests.get(CFG.local_api_url, params=data)
    response.raise_for_status()
    results = response.json()

    assert isinstance(results, dict)
    stats = results["query"]["statistics"]
    assert isinstance(stats, dict)
    assert isinstance(stats["jobs"], int)
    return stats


if __name__ == "__main__":
    stats = get_local_wikibase_stats()
    print("Current jobs:  %d" % stats["jobs"])
    print("Pages:         %d" % stats["pages"])
    print("Articles:      %d" % stats["articles"])
    print("Edits:         %d" % stats["edits"])