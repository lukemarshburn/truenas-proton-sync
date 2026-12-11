"""Notifications: ntfy, Discord, Gotify, or any generic JSON webhook."""
import json
import logging
import urllib.request

from . import db

log = logging.getLogger("protonsync.notify")


def _post(url: str, body: bytes, headers: dict) -> None:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def send(title: str, message: str, level: str = "info", url: str | None = None) -> None:
    url = url or db.get_setting("notify_url", "")
    if not url:
        return
    try:
        if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
            body = json.dumps({"content": f"**{title}**\n{message}"[:1990]}).encode()
            _post(url, body, {"Content-Type": "application/json"})
        elif "/message" in url and "token=" in url:  # Gotify
            body = json.dumps({"title": title, "message": message,
                               "priority": 8 if level == "error" else 4}).encode()
            _post(url, body, {"Content-Type": "application/json"})
        elif "ntfy" in url or db.get_setting("notify_kind", "") == "ntfy":
            _post(url, message.encode(), {
                "Title": title.encode("ascii", "replace").decode(),
                "Priority": "high" if level == "error" else "default",
                "Tags": "warning" if level == "error" else "white_check_mark",
            })
        else:
            body = json.dumps({"title": title, "message": message, "level": level,
                               "source": "protonsync"}).encode()
            _post(url, body, {"Content-Type": "application/json"})
    except Exception as e:  # noqa: BLE001
        log.warning("notification failed: %s", e)
        raise


def event(kind: str, title: str, message: str, level: str = "info") -> None:
    """kind: success | failure | auth. Respects user toggles."""
    prefs = db.get_setting("notify_on", {"success": False, "failure": True, "auth": True})
    if not prefs.get(kind, False):
        return
    try:
        send(title, message, level)
    except Exception:  # noqa: BLE001
        pass
