"""Run the public portal on the container platform's assigned HTTP port."""

import os

import uvicorn

from app.archive_verify import verify_archive_startup


def main() -> None:
    raw_port = os.environ.get("PORT", "").strip() or "8000"
    try:
        port = int(raw_port)
    except ValueError:
        raise SystemExit("PORT must be an integer between 1 and 65535.") from None
    if not 1 <= port <= 65535:
        raise SystemExit("PORT must be an integer between 1 and 65535.")

    kwargs: dict[str, object] = {
        "host": "0.0.0.0",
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
