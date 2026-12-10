"""Start the API locally: python run_dev.py (from backend/).

On Windows, asyncio's default loop is the ProactorEventLoop, which async psycopg
cannot use, so we create the SelectorEventLoop ourselves and hand uvicorn the
running loop instead of relying on its --loop option.
"""

import asyncio
import sys

import uvicorn


def main() -> None:
    config = uvicorn.Config("app.main:app", host="127.0.0.1", port=8000)
    server = uvicorn.Server(config)
    if sys.platform == "win32":
        asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(server.serve())


if __name__ == "__main__":
    main()
