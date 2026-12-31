"""Telegram WebAppData verification and purpose-separated, revocable shift sessions."""

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import HTTPException

INIT_MAX_AGE = 300
FUTURE_SKEW = 30
SESSION_TTL = 7200
MAX_INIT_SIZE = 16384
PURPOSE = "chaika-shift-telegram-v1"
INVALID = "Откройте «Смена сейчас» заново через Telegram."
UNBOUND = "Нет доступа. Проверьте привязку Telegram в «Мой профиль» и права dashboard."


def reject():
    raise HTTPException(401, INVALID)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_field")
        result[key] = value
    return result


def strict_json(raw):
    def invalid_constant(_):
        raise ValueError("nonfinite_json")

    return json.loads(raw, object_pairs_hook=unique_fields, parse_constant=invalid_constant)


def validate_init_data(raw, bot_token, *, now=None):
    now = int(time.time()) if now is None else now
    if (
        not isinstance(raw, str)
        or not 1 <= len(raw) <= MAX_INIT_SIZE
        or not bot_token
        or not raw.isascii()
        or any(ord(char) < 33 or ord(char) > 126 for char in raw)
        or re.search(r"%(?![0-9a-fA-F]{2})", raw)
    ):
        reject()
    try:
        pairs = parse_qsl(
            raw,
            keep_blank_values=True,
            strict_parsing=True,
            encoding="utf-8",
            errors="strict",
            max_num_fields=32,
        )
        fields = unique_fields(pairs)
        if any(
            not re.fullmatch(r"[a-z_][a-z0-9_]{0,63}", key)
            or len(value) > 8192
            or any(char in value for char in "\r\n\x00")
            for key, value in pairs
        ):
            reject()
        received = fields.pop("hash", "")
        if not re.fullmatch(r"[a-f0-9]{64}", received):
            reject()
        # Telegram's token-based scheme signs ALL received fields except hash,
        # including signature when present. The Ed25519 third-party scheme differs.
        data = "\n".join(f"{key}={fields[key]}" for key in sorted(fields)).encode()
        key = hmac.digest(b"WebAppData", bot_token.encode(), "sha256")
        if not hmac.compare_digest(hmac.new(key, data, hashlib.sha256).hexdigest(), received):
            reject()
        raw_date = fields.get("auth_date", "")
        if not re.fullmatch(r"[1-9][0-9]{0,10}", raw_date):
            reject()
        auth_date = int(raw_date)
        if not now - INIT_MAX_AGE <= auth_date <= now + FUTURE_SKEW:
            reject()
        user = strict_json(fields.get("user", ""))
        if (
            not isinstance(user, dict)
            or type(user.get("id")) is not int
            or not 0 < user["id"] < 2**52
            or user.get("is_bot", False) is not False
        ):
            reject()
        return user["id"], auth_date
    except (ValueError, UnicodeError, RecursionError):
        reject()


def binding(service, telegram_id):
    """Read all matching identities; inactive or orphaned duplicates are ambiguous too."""
    with service.database.connection(readonly=True) as db:
        rows = db.execute(
            "SELECT u.id AS user_id,u.is_active,l.supabase_id,l.revision,p.active AS portal_active "
            "FROM authentication_user u LEFT JOIN portal_documents_userlink l ON l.user_id=u.id "
            "LEFT JOIN portal_access p ON p.id=l.supabase_id "
            "WHERE u.telegram_id=%s ORDER BY u.id LIMIT 2",
            (telegram_id,),
        ).fetchall()
    if len(rows) != 1 or rows[0]["is_active"] is not True or rows[0]["portal_active"] is not True:
        raise HTTPException(403, UNBOUND)
    row = rows[0]
    try:
        portal_id = UUID(str(row["supabase_id"]))
        if (
            not portal_id.int
            or type(row["user_id"]) is not int
            or not 0 < row["user_id"] < 2**63
            or type(row["revision"]) is not int
            or not 1 <= row["revision"] < 2**63
        ):
            raise ValueError("invalid_binding")
    except (ValueError, TypeError):
        raise HTTPException(403, UNBOUND) from None
    return {
        "tg": telegram_id,
        "user": row["user_id"],
        "portal": str(portal_id),
        "revision": row["revision"],
    }


def _session_key(bot_token):
    return hmac.digest(bot_token.encode(), PURPOSE.encode(), "sha256")


def issue_session(identity, auth_date, bot_token):
    claims = {**identity, "auth": auth_date, "expires": auth_date + SESSION_TTL, "purpose": PURPOSE}
    data = json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()
    encoded = base64.urlsafe_b64encode(data).rstrip(b"=").decode()
    signature = hmac.new(_session_key(bot_token), encoded.encode(), hashlib.sha256).hexdigest()
    return encoded + "." + signature


def validate_session(raw, bot_token, *, now=None):
    now = int(time.time()) if now is None else now
    if (
        not isinstance(raw, str)
        or not bot_token
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,1024}\.[a-f0-9]{64}", raw)
    ):
        reject()
    encoded, received = raw.split(".")
    expected = hmac.new(_session_key(bot_token), encoded.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(received, expected):
        reject()
    try:
        data = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(data).rstrip(b"=").decode() != encoded:
            reject()
        claims = strict_json(data)
        if not isinstance(claims, dict) or set(claims) - {"scope"} != {
            "tg",
            "user",
            "portal",
            "revision",
            "auth",
            "expires",
            "purpose",
        }:
            reject()
        if claims["purpose"] != PURPOSE:
            reject()
        for value in (claims["portal"], claims.get("scope", claims["portal"])):
            if not isinstance(value, str):
                reject()
            profile_id = UUID(value)
            if not profile_id.int or str(profile_id) != value:
                reject()
        for field, limit in (
            ("tg", 2**52),
            ("user", 2**63),
            ("revision", 2**63),
            ("auth", 2**53),
            ("expires", 2**53),
        ):
            if type(claims[field]) is not int or not 0 < claims[field] < limit:
                reject()
        if (
            claims["auth"] > now + FUTURE_SKEW
            or claims["expires"] != claims["auth"] + SESSION_TTL
            or claims["expires"] <= now
        ):
            reject()
        return claims
    except (ValueError, UnicodeError, RecursionError, binascii.Error):
        reject()
