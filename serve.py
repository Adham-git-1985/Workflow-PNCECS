"""Production network entry point for the PNCECS application server."""

import os

from waitress import serve

from app import app, start_background_jobs_once


if __name__ == "__main__":
    # Prime all maintenance workers before Waitress accepts the first user
    # request.  This keeps service startup cost out of the Portal navigation.
    start_background_jobs_once()
    serve(
        app,
        host=os.getenv("APP_HOST", "10.10.10.204"),
        port=int(os.getenv("APP_PORT", "5000")),
        threads=int(os.getenv("APP_SERVER_THREADS", "8")),
    )
