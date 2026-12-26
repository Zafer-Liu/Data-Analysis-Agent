"""Loopback-only browser leases for the frozen desktop launcher."""

from __future__ import annotations

import os
import re

from flask import Blueprint, abort

from infrastructure.desktop_lifecycle import desktop_clients
from .local_access import is_local_request_trusted


bp = Blueprint("desktop", __name__)
_CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


def _allow_desktop_lifecycle(client_id: str) -> None:
    if os.environ.get("BAA_DESKTOP_LIFECYCLE") != "1":
        abort(404)
    if not _CLIENT_ID.fullmatch(client_id) or not is_local_request_trusted():
        abort(404)


@bp.post("/api/desktop/clients/<client_id>/heartbeat")
def desktop_heartbeat(client_id: str):
    _allow_desktop_lifecycle(client_id)
    desktop_clients.heartbeat(client_id)
    return "", 204


@bp.post("/api/desktop/clients/<client_id>/disconnect")
def desktop_disconnect(client_id: str):
    _allow_desktop_lifecycle(client_id)
    desktop_clients.disconnect(client_id)
    return "", 204
