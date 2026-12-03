"""Run the bundle web app: python -m bundle_app"""

import logging
import os
from urllib.parse import urlsplit

import uvicorn

from bundle_app.api import create_app
from bundle_app.config import AppSettings
from portal.client import PortalClient


def main() -> None:
    settings = AppSettings.from_env()
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("bundle_app").info(
        "Portal environment: %s (%s)", settings.environment, urlsplit(settings.portal.base_url).netloc
    )
    app = create_app(PortalClient(settings.portal), settings)
    # One process only: sessions live in its memory.
    uvicorn.run(app, host=os.environ.get("APP_HOST", "127.0.0.1"), port=int(os.environ.get("APP_PORT", "8100")), workers=1)


if __name__ == "__main__":
    main()
