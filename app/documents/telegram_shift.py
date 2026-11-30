"""Private launch button for the primary dashboard's read-only shift Mini App."""

import os

PRIMARY_ORIGIN = "https://dashboard.chaika.team"
MINI_APP_URL = PRIMARY_ORIGIN + "/telegram/shift-now"
BOT_USERNAME = "iikostats_bot"


def available(settings):
    token = getattr(settings, "bot_token", None)
    configured_bot = settings.bot_username.strip().lstrip("@").casefold()
    return bool(
        os.environ.get("RESTCONTROL_RUNTIME_MODE") != "tenant"
        and getattr(settings, "native_enabled", False)
        and configured_bot in {"", BOT_USERNAME}
        and token
        and token.get_secret_value()
        and getattr(settings, "dashboard_url", "").rstrip("/") == PRIMARY_ORIGIN
    )


def handle_update(service, bot, update):
    message = update.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("text"), str):
        return False
    parts = message["text"].split()
    if not parts:
        return False
    command, _, target = parts[0].partition("@")
    requested = command == "/shift" or (command == "/start" and parts[1:2] == ["shift"])
    if not requested:
        return False
    if not available(service.settings):
        return True
    if target and target.casefold() != BOT_USERNAME:
        return True
    if parts[1:] != ([] if command == "/shift" else ["shift"]):
        return True
    sender, chat = message.get("from"), message.get("chat")
    if (
        not isinstance(sender, dict)
        or not isinstance(chat, dict)
        or chat.get("type") != "private"
        or type(sender.get("id")) is not int
        or not 0 < sender["id"] < 2**52
        or type(chat.get("id")) is not int
        or chat["id"] != sender["id"]
        or sender.get("is_bot", False) is not False
    ):
        return True
    bot.call(
        "sendMessage",
        chat_id=sender["id"],
        text="Откройте сводку текущей смены.",
        reply_markup={
            "inline_keyboard": [
                [
                    {
                        "text": "Смена сейчас",
                        "web_app": {"url": MINI_APP_URL},
                    }
                ]
            ]
        },
    )
    return True
