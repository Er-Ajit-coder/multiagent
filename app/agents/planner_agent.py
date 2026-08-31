"""planner_agent — forwarding re-export for backward compatibility.

Legacy tests monkeypatch attributes like `load_products` and `call_llm` on this
import path. We expose all patchable names while the actual implementation lives
in the domain module.

Update new imports to use: from app.domains.campaign.agents.planner import planner_agent
"""

from app.config import call_llm, get_last_llm_warning
from app.domains.campaign.agents.planner import (
    _match_products,
    _select_package,
    load_products,
    planner_agent,
)

__all__ = [
    "planner_agent",
    "load_products",
    "_match_products",
    "_select_package",
    "call_llm",
    "get_last_llm_warning",
]
