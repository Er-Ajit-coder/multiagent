"""Domain packages for article-writing and campaign-management workflows.

These modules keep domain-specific graph/state/agent code separated from shared
runtime and integration code while preserving compatibility re-exports in the
legacy app-level modules.
"""

__all__ = ["article", "campaign"]
