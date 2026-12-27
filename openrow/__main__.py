"""Entrypoint for `python -m openrow`."""

import uvicorn

from .config import AppConfig


def main() -> None:
    cfg = AppConfig()
    uvicorn.run(
        "openrow.server:app",
        host=cfg.host,
        port=cfg.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
