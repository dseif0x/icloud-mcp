"""Configuration from the environment. No secrets are ever hard-coded; they come
from the Kubernetes Secret mounted as env vars."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    apple_id: str          # Apple ID: CalDAV login (may be a non-iCloud address)
    apple_pw: str
    bearer_token: str
    imap_email: str = ""   # IMAP/SMTP username — iCloud wants the @icloud.com address
    mail_from: str = ""    # From address for sending (defaults to imap_email)
    # Other From addresses mail_send may use: aliases / custom-domain addresses
    # configured on the iCloud account (iCloud's SMTP rejects anything else).
    mail_from_aliases: tuple[str, ...] = ()
    # Folder sent mail is copied to ("" = the one flagged \\Sent, iCloud: "Sent Messages").
    sent_folder: str = ""
    # Uploaded attachments (POST /attachments): kept in memory this long, and
    # at most this many bytes in total.
    attachment_ttl_seconds: int = 3600
    attachment_max_bytes: int = 20 * 1024 * 1024
    caldav_url: str = "https://caldav.icloud.com"
    imap_host: str = "imap.mail.me.com"
    imap_port: int = 993
    smtp_host: str = "smtp.mail.me.com"
    smtp_port: int = 587
    # Comma-separated list of tools to disable, e.g. "mail_send".
    disabled_tools: tuple[str, ...] = ()
    host: str = "0.0.0.0"
    port: int = 8080
    # agents-operator plugin mode (see plugin.py): only when both URL and
    # token are set; otherwise icloud-mcp is a plain MCP server.
    plugin_url: str = ""
    plugin_token: str = ""
    plugin_events: tuple[str, ...] = ("mail", "calendar")
    plugin_mail_folders: tuple[str, ...] = ("INBOX",)
    plugin_mail_poll_seconds: int = 60
    plugin_calendar_poll_seconds: int = 300
    # The URL agent sessions reach this server's /mcp at (sent in the manifest).
    plugin_mcp_url: str = ""

    @property
    def plugin_enabled(self) -> bool:
        return bool(self.plugin_url and self.plugin_token)

    @staticmethod
    def from_env() -> "Config":
        def req(name: str) -> str:
            v = os.environ.get(name, "").strip()
            if not v:
                raise SystemExit(f"missing required env var {name}")
            return v

        def csv(name: str, default: str = "") -> tuple[str, ...]:
            return tuple(t.strip() for t in os.environ.get(name, default).split(",") if t.strip())

        disabled = csv("ICLOUD_MCP_DISABLED_TOOLS")
        apple_id = req("APPLE_ID")
        imap_email = (os.environ.get("IMAP_EMAIL", "").strip()
                      or os.environ.get("MAIL_FROM", "").strip() or apple_id)
        return Config(
            apple_id=apple_id,
            apple_pw=req("APPLE_APP_PW"),
            bearer_token=req("MCP_BEARER_TOKEN"),
            imap_email=imap_email,
            mail_from=os.environ.get("MAIL_FROM", "").strip() or imap_email,
            mail_from_aliases=tuple(
                a.strip().lower() for a in os.environ.get("MAIL_FROM_ALIASES", "").split(",") if a.strip()
            ),
            sent_folder=os.environ.get("SENT_FOLDER", "").strip(),
            attachment_ttl_seconds=int(os.environ.get("ATTACHMENT_TTL_SECONDS", "3600")),
            attachment_max_bytes=int(os.environ.get("ATTACHMENT_MAX_BYTES", str(20 * 1024 * 1024))),
            caldav_url=os.environ.get("CALDAV_URL", "https://caldav.icloud.com"),
            imap_host=os.environ.get("IMAP_HOST", "imap.mail.me.com"),
            imap_port=int(os.environ.get("IMAP_PORT", "993")),
            smtp_host=os.environ.get("SMTP_HOST", "smtp.mail.me.com"),
            smtp_port=int(os.environ.get("SMTP_PORT", "587")),
            disabled_tools=disabled,
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8080")),
            plugin_url=os.environ.get("AGENTS_OPERATOR_URL", "").strip(),
            plugin_token=os.environ.get("AGENTS_OPERATOR_PLUGIN_TOKEN", "").strip(),
            plugin_events=tuple(e.lower() for e in csv("PLUGIN_EVENTS", "mail,calendar")),
            plugin_mail_folders=csv("PLUGIN_MAIL_FOLDERS", "INBOX") or ("INBOX",),
            plugin_mail_poll_seconds=int(os.environ.get("PLUGIN_MAIL_POLL_SECONDS", "60")),
            plugin_calendar_poll_seconds=int(os.environ.get("PLUGIN_CALENDAR_POLL_SECONDS", "300")),
            plugin_mcp_url=os.environ.get("PLUGIN_MCP_URL", "").strip(),
        )
