"""build_campaign_plan_report — forwarding re-export for backward compatibility.

This module will be deprecated after the domain restructuring is complete.
Update imports to use: from app.domains.campaign.reports.plan import build_campaign_plan_report
"""

from app.domains.campaign.reports.plan import build_campaign_plan_report

__all__ = ["build_campaign_plan_report"]
