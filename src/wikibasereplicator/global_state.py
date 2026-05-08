from typing import Any
from dataclasses import dataclass, field, asdict

@dataclass
class GlobalState:
    local_login_time: float = 0
    wikidata_login_time: float = 0
    last_batch_start_time: float = 0
    last_batch_end_time: float = 0
    local_limits: bool = False
    wikidata_limits: bool = False
    local_username: str = "not_set"
    wikidata_username: str = "not_set"
    local_rights: list[str] = field(default_factory=list)
    wikidata_rights: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def __str__(self) -> str:
        as_dict = self.as_dict()
        as_dict["local_rights"] = f"{len(self.local_rights)} rights"
        as_dict["wikidata_rights"] = f"{len(self.wikidata_rights)} rights"
        return f"GlobalState({as_dict})"

g_state = GlobalState()