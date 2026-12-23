"""Package web server entrypoint (`drugagent-web` or `uvicorn drugagent.web:app`)."""
from __future__ import annotations

import uvicorn

from drugagent.api import create_app
from drugagent.config import Settings

app = create_app()


def main() -> None:
    cfg = Settings.from_env()
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
