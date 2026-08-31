"""article_graph — forwarding re-export for backward-compat import paths.

Update imports to use: from app.domains.article.graph import article_graph, build_article_workflow
"""

from app.domains.article.graph import article_graph, build_article_workflow

__all__ = ["article_graph", "build_article_workflow"]
