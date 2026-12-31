"""Complete a scheduled iiko read, preserving a shared token when enabled.

``logout_ok`` means an actual upstream logout. ``completion_ok`` means the
read finished successfully, including when its reusable token was retained.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReadCompletion:
    completion_ok: bool
    logout_ok: bool | None
    session_retained: bool

    def as_counts(self) -> dict[str, bool | None]:
        return {
            "completion_ok": self.completion_ok,
            "logout_ok": self.logout_ok,
            "session_retained": self.session_retained,
        }


def complete_read(client, settings, connection_id: str) -> ReadCompletion:
    shared = getattr(settings, "iiko_shared_read_sessions", False)
    action = "finish-read" if shared else "logout"
    try:
        response = client.post(f"/api/v1/iiko/connections/{connection_id}/{action}")
        state = response.json().get("state") if response.status_code == 200 else None
    except Exception:
        state = None
    if state == "logged_out":
        return ReadCompletion(True, True, False)
    if shared and state == "token_cached":
        return ReadCompletion(True, False, True)
    return ReadCompletion(False, False, False)
