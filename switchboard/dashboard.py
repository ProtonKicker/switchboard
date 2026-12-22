"""PLAN 9.1 — built-in dashboard (thin re-export façade).

The implementation lives in ``dashboard_data.py`` (log parsing + aggregates),
``ui_assets.py`` (shared CSS/JS/nav), and ``dashboard_view.py`` (the viewing
page). ``control_view.py`` / ``control_api.py`` provide the control panel.
"""

from switchboard.dashboard_data import (
    DEFAULT_LOG_PATH,
    LOG_PATH_ENV,
    MODEL_HEALTH_WINDOW,
    RECENT_REQUEST_LIMIT,
    Clock,
    RequestRecord,
    breaker_state_label,
    build_dashboard_data,
    collect_dashboard_data,
    history_page,
    load_rows,
    parse_request_record,
    resolve_log_path,
)
from switchboard.dashboard_view import render_dashboard_html

__all__ = [
    "DEFAULT_LOG_PATH",
    "LOG_PATH_ENV",
    "MODEL_HEALTH_WINDOW",
    "RECENT_REQUEST_LIMIT",
    "Clock",
    "RequestRecord",
    "breaker_state_label",
    "build_dashboard_data",
    "collect_dashboard_data",
    "history_page",
    "load_rows",
    "parse_request_record",
    "render_dashboard_html",
    "resolve_log_path",
]
