from __future__ import annotations

import os
import uvicorn

from app.config import get_settings
from app.main import create_app

app = create_app(start_background=True)


if __name__ == "__main__":
    settings = get_settings()
    kwargs = {
        "host": settings.app_host,
        "port": settings.app_port,
        "log_level": "info",
    }
    if settings.ssl_certfile and settings.ssl_keyfile:
        if os.path.isfile(settings.ssl_certfile) and os.path.isfile(settings.ssl_keyfile):
            kwargs["ssl_certfile"] = settings.ssl_certfile
            kwargs["ssl_keyfile"] = settings.ssl_keyfile
    uvicorn.run(app, **kwargs)
