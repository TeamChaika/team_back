"""Run the public portal on the container platform's assigned HTTP port."""

import asyncio
import os

import uvicorn

from app.archive_verify import verify_archive_startup
from app.runtime_roles import run_worker, runtime_role, stage_app


def main() -> None:
    # CHAIKA_RUNTIME_ROLE separates deployment staging, HTTP and persistent workers.
    role = runtime_role()
    if role == "stage":
        uvicorn.run(stage_app(), host="0.0.0.0", port=8000, workers=1, access_log=False)
        return
    if role == "worker":
        verify_archive_startup()
        from app.portal import app

        asyncio.run(run_worker(app))
        return
    raw_port = os.environ.get("PORT", "").strip() or "8000"
    try:
        port = int(raw_port)
    except ValueError:
        raise SystemExit("PORT must be an integer between 1 and 65535.") from None
    if not 1 <= port <= 65535:
        raise SystemExit("PORT must be an integer between 1 and 65535.")
    if role == "api" and port not in {18001, 18002}:
        raise SystemExit("API PORT must be 18001 or 18002.")

    kwargs: dict[str, object] = {
        "host": "127.0.0.1" if role == "api" else "0.0.0.0",
        "port": port,
        "workers": 1,
        "access_log": False,
    }
    forwarded_allow_ips = os.environ.get("CHAIKA_FORWARDED_ALLOW_IPS", "").strip()
    if forwarded_allow_ips:
        kwargs["forwarded_allow_ips"] = forwarded_allow_ips

    verify_archive_startup()
    uvicorn.run("app.portal:app", **kwargs)


if __name__ == "__main__":
    main()
