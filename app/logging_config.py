"""Root logger setup: adds a rotating file handler under `logs/` so
`logger.warning`/`.error`/`.info` calls (e.g. the MCP 400 warnings in
`app/tools/mcp_client.py`) survive after the `langgraph dev`/terminal
session closes, in addition to the existing console output.

Imported once, as early as possible, by `app/config.py` (loaded by nearly
every module) so both `python -m app.main` and `langgraph dev` pick it up.
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_DIR = Path(os.getenv("LOG_DIR", "logs"))
LOG_FILE = LOG_DIR / os.getenv("LOG_FILE_NAME", "app.log")
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(5 * 1024 * 1024)))
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "5"))

_configured = False


def setup_logging() -> None:
    """Idempotent: safe to call from every module that imports `config`."""
    global _configured
    if _configured:
        return
    _configured = True

    LOG_DIR.mkdir(parents=True, exist_ok=True)

    file_handler = RotatingFileHandler(
        LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
    )
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    )

    root_logger = logging.getLogger()
    root_logger.addHandler(file_handler)
    # Only default to INFO when nothing has set a level yet. If LOG_LEVEL is
    # set (read by langgraph_api's own bootstrap before this module ever
    # runs), respect it instead of forcing it back down to INFO.
    if root_logger.level == logging.NOTSET and not os.getenv("LOG_LEVEL"):
        root_logger.setLevel(logging.INFO)

    # Quiet high-frequency / low-value loggers from langgraph_api and
    # watchfiles so the console and app.log stay readable. This raises each
    # logger's own level above the root's floor, which suppresses it for
    # every handler (console + file) without touching app.* loggers or
    # genuine langgraph_api warnings/errors.
    #
    # NOTE: this only reaches loggers used inside *this* process. When
    # `langgraph dev` runs with hot reload, the file-watcher loop (source of
    # the "N changes detected" spam from `watchfiles.main`) lives in a
    # separate parent/supervisor process that never imports this module, so
    # per-logger suppression can't reach it. Silencing that requires
    # `LOG_LEVEL=WARNING` set as a real environment variable before
    # `langgraph dev` starts (see README) — this module still applies the
    # finer per-logger overrides below on top of whatever the root ends up
    # at, so `app.*` logs stay visible even if LOG_LEVEL is raised globally.
    _NOISY_LOGGERS = {
        "watchfiles.main": logging.WARNING,
        "langgraph_api.metrics_collector": logging.WARNING,
        "langgraph_runtime_inmem.queue": logging.WARNING,
        "langgraph_api.timing.timer": logging.WARNING,
        "langgraph_api.api.assistants": logging.ERROR,
    }
    for _name, _level in _NOISY_LOGGERS.items():
        logging.getLogger(_name).setLevel(_level)

    # This project's own logs (app.*, via logging.getLogger(__name__) in
    # every module under app/) should always be visible at INFO, even if
    # LOG_LEVEL=WARNING is set globally to quiet langgraph_api/watchfiles.
    logging.getLogger("app").setLevel(logging.INFO)
    # `langgraph dev`'s file watcher logs an INFO "N changes detected" line
    # on every reload check (every ~10s while it's running) — noise, not
    # application signal, but it inherits the root handler above and floods
    # both the console and logs/app.log. Quiet it without touching the root
    # level so real INFO logs from the app itself are unaffected.
    logging.getLogger("watchfiles").setLevel(logging.WARNING)
