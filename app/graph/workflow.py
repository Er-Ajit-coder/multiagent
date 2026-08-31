"""workflow — forwarding re-export for backward compatibility.

This module will be deprecated after the domain restructuring is complete.
Update imports to use: from app.domains.campaign.graph import graph, build_workflow
"""

from app.domains.campaign.graph import build_workflow, graph

__all__ = ["graph", "build_workflow"]
