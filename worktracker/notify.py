"""Email alerts for spend health.

Delivery is deliberately boring: one digest per evaluation, stdlib ``smtplib``,
and a dedupe window per alert so a budget that stays over its line does not
send mail every five minutes.  SMTP settings live in ``tracker_settings`` and
can be overridden from the environment.
"""
from __future__ import annotations

import os
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

from . import attention
from .store import TrackerStore, utcnow

SETTINGS_KEY = "alerts.smtp"
DEFAULT: dict[str, Any] = {
    "enabled": False,
    "host": "",
    "port": 587,
    "username": "",
    "password": "",
    "sender": "",
    "recipient": "",
    "security": "starttls",  # starttls | ssl | none
    "cooldown_hours": 20,
}


def config(store: TrackerStore) -> dict[str, Any]:
    stored = store.get_setting(SETTINGS_KEY, {}) or {}
    out = dict(DEFAULT)
    for key, value in stored.items():
        if key in out:
            out[key] = value
    env = {
        "host": os.environ.get("TRACKER_SMTP_HOST"),
        "port": os.environ.get("TRACKER_SMTP_PORT"),
        "username": os.environ.get("TRACKER_SMTP_USERNAME"),
        "password": os.environ.get("TRACKER_SMTP_PASSWORD"),
        "sender": os.environ.get("TRACKER_SMTP_SENDER"),
        "recipient": os.environ.get("TRACKER_SMTP_RECIPIENT"),
        "security": os.environ.get("TRACKER_SMTP_SECURITY"),
    }
    for key, value in env.items():
        if value:
            out[key] = int(value) if key == "port" else value
    if os.environ.get("TRACKER_SMTP_ENABLED"):
        out["enabled"] = os.environ["TRACKER_SMTP_ENABLED"].lower() in {"1", "true", "yes", "on"}
    out["port"] = int(out.get("port") or 587)
    return out


def public_config(store: TrackerStore) -> dict[str, Any]:
    """Config for the UI: never return the password, just whether one is set."""
    out = config(store)
    out["has_password"] = bool(out.pop("password", ""))
    return out


def save_config(store: TrackerStore, payload: dict[str, Any]) -> dict[str, Any]:
    current = config(store)
    for key in DEFAULT:
        if key not in payload:
            continue
        if key == "password":
            if str(payload[key]):
                current[key] = str(payload[key])
            continue
        if key == "port":
            current[key] = int(payload[key])
        elif key == "cooldown_hours":
            current[key] = max(1, min(168, int(payload[key])))
        elif key == "enabled":
            current[key] = bool(payload[key])
        else:
            current[key] = str(payload[key]).strip()
    if current["security"] not in {"starttls", "ssl", "none"}:
        raise ValueError("security must be starttls, ssl or none")
    if current["enabled"] and not (current["host"] and current["recipient"] and current["sender"]):
        raise ValueError("host, sender and recipient are required to enable email")
    if current["recipient"] and "@" not in current["recipient"]:
        raise ValueError("recipient must be an email address")
    store.set_setting(SETTINGS_KEY, current)
    return public_config(store)


def compose(items: list[dict], store: TrackerStore) -> tuple[str, str]:
    lines = []
    for item in items:
        lines.append(f"[{item['severity'].upper()}] {item['title']}")
        lines.append(f"  {item['detail']}")
        base = store.settings.public_url or ""
        lines.append(f"  {base}{item['href']}")
        lines.append("")
    body = ("NikTrack spend health\n\n" + "\n".join(lines) +
            "\nYou receive this because email alerts are enabled in Settings → Alerts.\n")
    subject = (f"NikTrack: {items[0]['title']}" if len(items) == 1
               else f"NikTrack: {len(items)} spend alerts")
    return subject, body


def send(cfg: dict[str, Any], subject: str, body: str,
         recipient: str | None = None) -> None:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = cfg["sender"]
    message["To"] = recipient or cfg["recipient"]
    message.set_content(body)
    host = str(cfg["host"])
    port = int(cfg["port"])
    timeout = 15
    if cfg["security"] == "ssl":
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, timeout=timeout, context=context) as smtp:
            _login(smtp, cfg)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=timeout) as smtp:
            if cfg["security"] == "starttls":
                smtp.starttls(context=ssl.create_default_context())
            _login(smtp, cfg)
            smtp.send_message(message)


def _login(smtp: smtplib.SMTP, cfg: dict[str, Any]) -> None:
    if cfg.get("username"):
        smtp.login(str(cfg["username"]), str(cfg.get("password") or ""))


def test_email(store: TrackerStore) -> dict:
    cfg = config(store)
    if not (cfg["host"] and cfg["sender"] and cfg["recipient"]):
        raise ValueError("configure host, sender and recipient first")
    send(cfg, "NikTrack test email",
         "If you can read this, NikTrack can reach your SMTP server.\n")
    store.record_alert("test", "test:" + utcnow().isoformat(), "email", "sent")
    return {"sent": True, "recipient": cfg["recipient"]}


def deliver(store: TrackerStore) -> list[dict]:
    """Evaluate spend health, send one digest, and return what was sent."""
    cfg = config(store)
    if not cfg.get("enabled") or not cfg.get("host") or not cfg.get("recipient"):
        return []
    report = attention.evaluate(store)
    cooldown = int(cfg.get("cooldown_hours") or 20)
    pending = [item for item in report["items"]
               if not store.alert_sent_since(item["dedupe_key"], cooldown)]
    if not pending:
        return []
    subject, body = compose(pending, store)
    try:
        send(cfg, subject, body)
    except Exception as exc:  # record and re-raise for the caller's log
        for item in pending:
            store.record_alert(item["kind"], item["dedupe_key"], "email", "error",
                               {"error": str(exc)[:300]})
        raise
    for item in pending:
        store.record_alert(item["kind"], item["dedupe_key"], "email", "sent",
                           {"title": item["title"]})
    return pending
