"""planner_prompt — forwarding re-export for backward compatibility.

This module will be deprecated after the domain restructuring is complete.
Update imports to use: from app.domains.campaign.prompts.planner import ...
"""

from app.domains.campaign.prompts.planner import (
    PLANNER_SYSTEM_PROMPT,
    build_product_matching_prompt,
    build_strategy_prompt,
)

__all__ = ["PLANNER_SYSTEM_PROMPT", "build_product_matching_prompt", "build_strategy_prompt"]
