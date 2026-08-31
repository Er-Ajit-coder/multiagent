"""campaign_prompt — forwarding re-export for backward compatibility.

This module will be deprecated after the domain restructuring is complete.
Update imports to use: from app.domains.campaign.prompts.content import ...
"""

from app.domains.campaign.prompts.content import (
    APPROVED_PLACEHOLDERS,
    CAMPAIGN_SYSTEM_PROMPT,
    build_template_generation_prompt,
)

__all__ = ["CAMPAIGN_SYSTEM_PROMPT", "build_template_generation_prompt", "APPROVED_PLACEHOLDERS"]
