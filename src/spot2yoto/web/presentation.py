"""Format stored UTC timestamps and structured, operator-safe data."""

import json
from datetime import UTC, datetime


def install(app):
    @app.template_filter("stamp")
    def stamp(value):
        if not value:
            return "—"
        return datetime.fromtimestamp(value, UTC).strftime("%d %b %Y, %H:%M UTC")

    @app.template_filter("json_decode")
    def json_decode(value):
        return json.loads(value) if isinstance(value, str) else value
