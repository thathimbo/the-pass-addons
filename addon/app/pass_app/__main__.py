import logging

import uvicorn

from .config import Settings
from .web import create_app


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s: %(message)s")
    s = Settings.from_env()
    print(f"HTC (Himbo Task Control) on http://{s.host}:{s.port}  (projector: /  scanner: /scanner  desk: /desk  API docs: /docs)")
    uvicorn.run(create_app(s), host=s.host, port=s.port, log_level="info")


if __name__ == "__main__":
    main()
