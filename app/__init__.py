"""CSI volume attach/detach drill application."""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_STATE_FILE = Path(__file__).resolve().parent.parent / "data" / "drill-state.json"


def create_app(config: dict | None = None):
    # Imported lazily so the pure store can be used/tested without Flask.
    from flask import Flask

    from .routes import bp
    from .store import DrillStore

    app = Flask(
        __name__,
        static_folder="../static",
        template_folder="../templates",
    )
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
    app.json.ensure_ascii = False
    app.secret_key = os.environ.get("DRILL_SECRET_KEY", "csi-drill-dev-secret")
    if config:
        app.config.update(config)

    state_file = (
        app.config.get("DRILL_STATE_FILE")
        or os.environ.get("DRILL_STATE_FILE")
        or str(DEFAULT_STATE_FILE)
    )
    app.extensions["drill_store"] = DrillStore(state_file)
    app.register_blueprint(bp)
    return app
