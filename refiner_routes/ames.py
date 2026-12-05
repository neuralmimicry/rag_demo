from __future__ import annotations

from typing import Callable


def register_ames_routes(
    app,
    *,
    ames_api: Callable,
    ames_ui_redirect: Callable,
    ames_ui: Callable,
) -> None:
    """Register the AMES proxy routes.

    Paths are preserved: ``/api/ames/<rest>`` and ``/ames/<rest>`` go to the
    same paths on ``REFINER_AMES_API_BASE``.
    """
    app.add_url_rule("/api/ames/<path:rest>", view_func=ames_api, methods=["GET", "POST", "HEAD"])
    app.add_url_rule("/ames", view_func=ames_ui_redirect, methods=["GET", "HEAD"])
    app.add_url_rule("/ames/", view_func=ames_ui, methods=["GET", "HEAD"], defaults={"rest": ""})
    app.add_url_rule("/ames/<path:rest>", view_func=ames_ui, methods=["GET", "HEAD"])
