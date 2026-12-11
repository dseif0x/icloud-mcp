"""agents-operator plugin mode: with AGENTS_OPERATOR_URL and
AGENTS_OPERATOR_PLUGIN_TOKEN set, icloud-mcp also pushes events to the hub -
new mail (IMAP IDLE + polling) and calendar changes (CalDAV polling) - next to
the MCP server, which stays as it is. The watchers run in daemon threads and
never take the server down: a failure is logged and retried with a backoff.

Delivery is at least once: a watcher only moves its cursor (mail: the next
UID per folder; calendar: the last snapshot) once the hub has the events, and
the dedupe_keys make a resend harmless."""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
import threading
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Callable

from icalendar import Calendar
from imap_tools import AND, U, MailBox

from . import __version__
from .calendar import CalendarClient, _ical_value
from .config import Config
from .plugin_client import PluginClient

log = logging.getLogger("icloud-mcp.plugin")

BODY_PREVIEW = 4000  # characters of the mail body in an event's text
MAX_KEY = 200        # the hub's limit for a dedupe_key


# ---- Manifest -----------------------------------------------------------
def _calendar_example(change: str) -> dict[str, Any]:
    ev = {"calendar": "Privat", "uid": "9c060852-19e9-442b-874d-88780269b667", "summary": "Dentist",
          "start": "2026-12-14T09:00:00+01:00", "end": "2026-12-14T09:30:00+01:00",
          "location": "Hauptstr. 1", "change": change}
    key = f"cal:{ev['uid']}:" + ("deleted:" if change == "deleted" else "") + '"mjf3x1a2"'
    return {"type": f"calendar.event.{change}", "dedupe_key": key,
            "subject": f"Event {change}: Dentist",
            "text": f"Calendar event {change}: Dentist\nCalendar: Privat\n"
                    "Start: 2026-12-14T09:00:00+01:00\nEnd: 2026-12-14T09:30:00+01:00\nLocation: Hauptstr. 1",
            "data": ev}


def manifest(cfg: Config) -> dict[str, Any]:
    """The plugin's manifest: the event types of the enabled watchers and,
    with PLUGIN_MCP_URL set, this server's MCP endpoint and bearer token."""
    events: list[dict[str, Any]] = []
    if "mail" in cfg.plugin_events:
        events.append({
            "type": "mail.received",
            "title": "New mail",
            "description": "A new message arrived in a watched folder (" + ", ".join(cfg.plugin_mail_folders) + ")",
            "example": {
                "type": "mail.received",
                "dedupe_key": "mail:<CAF1x2y3@mail.example.com>",
                "subject": "Invoice 2026-12",
                "text": "From: Shop <shop@example.com>\nTo: dan@icloud.com\nSubject: Invoice 2026-12\n"
                        "Date: 2026-12-10T09:12:00+00:00\n\nHello, your invoice is attached.",
                "data": {"folder": "INBOX", "uid": "4711", "message_id": "<CAF1x2y3@mail.example.com>",
                         "from": "shop@example.com", "to": ["dan@icloud.com"], "cc": [],
                         "subject": "Invoice 2026-12", "date": "2026-12-10T09:12:00+00:00",
                         "has_attachments": True, "attachment_names": ["invoice-2026-12.pdf"]},
                "occurred_at": "2026-12-10T09:12:00Z",
            },
        })
    if "calendar" in cfg.plugin_events:
        for change, title, desc in (
            ("created", "Calendar event created", "An event was added to one of the account's calendars"),
            ("updated", "Calendar event updated", "An event changed (time, title, place, attendees, ...)"),
            ("deleted", "Calendar event deleted", "An event was removed from a calendar"),
        ):
            events.append({"type": f"calendar.event.{change}", "title": title, "description": desc,
                           "example": _calendar_example(change)})
    out: dict[str, Any] = {
        "name": "icloud",
        "title": "iCloud",
        "description": "Mail (IMAP) and calendars (CalDAV) of an iCloud account",
        "version": __version__,
        "events": events,
    }
    if cfg.plugin_mcp_url:
        # Agent sessions send this as "Authorization: Bearer <token>" (BearerAuth).
        out["mcp"] = {"url": cfg.plugin_mcp_url}
        if cfg.bearer_token:
            out["mcp"]["token"] = cfg.bearer_token
    return out


# ---- Mail ---------------------------------------------------------------
class _TextOfHTML(HTMLParser):
    """Visible text of an HTML mail: no script/style, line breaks at block
    elements."""

    _BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote", "hr"}
    _SKIP = {"script", "style", "head", "title"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _TextOfHTML()
    p.feed(html)
    p.close()
    lines = [re.sub(r"[ \t\r\f\v\xa0]+", " ", ln).strip() for ln in "".join(p.parts).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _key(prefix: str, value: str) -> str:
    """A dedupe_key within the hub's 200 characters (long ones hashed)."""
    k = prefix + value
    if len(k) <= MAX_KEY:
        return k
    return prefix + "sha256:" + hashlib.sha256(value.encode()).hexdigest()


def _rfc3339(d: dt.datetime) -> str:
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mail_event(msg: Any, folder: str, uidvalidity: int | None = None, uid: str | None = None) -> dict[str, Any]:
    """The mail.received event for an imap_tools MailMessage."""
    uid = str(uid or msg.uid or "")
    message_id = (msg.headers.get("message-id") or ("",))[0].strip()
    message_id = re.sub(r"\s+", "", message_id)  # folded long Message-IDs
    if message_id:
        dedupe = _key("mail:", message_id)
    else:
        dedupe = f"mail:{folder}:{uidvalidity or 0}:{uid}"
    has_date = bool(msg.date_str) and msg.date.year > 1900  # imap_tools: 1900-01-01 when unparsable
    date = msg.date.isoformat() if has_date else ""
    body = msg.text.strip() if msg.text and msg.text.strip() else html_to_text(msg.html or "")
    if len(body) > BODY_PREVIEW:
        body = body[:BODY_PREVIEW].rstrip() + "\n[…]"
    from_ = msg.from_values.full if msg.from_values else msg.from_
    to = [a.full for a in msg.to_values] if msg.to_values else list(msg.to)
    cc = [a.full for a in msg.cc_values] if msg.cc_values else list(msg.cc)
    head = f"From: {from_}\nTo: {', '.join(to)}\n"
    if cc:
        head += f"Cc: {', '.join(cc)}\n"
    head += f"Subject: {msg.subject}\nDate: {date or msg.date_str}\n\n"
    names = [a.filename for a in msg.attachments if a.filename]
    ev: dict[str, Any] = {
        "type": "mail.received",
        "dedupe_key": dedupe,
        "subject": msg.subject or "(no subject)",
        "text": head + body,
        "data": {
            "folder": folder,
            "uid": uid,
            "message_id": message_id,
            "from": msg.from_,
            "to": list(msg.to),
            "cc": list(msg.cc),
            "subject": msg.subject,
            "date": date,
            "has_attachments": bool(msg.attachments),
            "attachment_names": names,
        },
    }
    if has_date:
        ev["occurred_at"] = _rfc3339(msg.date)
    return ev


@dataclass
class _Cursor:
    uidvalidity: int
    next_uid: int   # the first UID not sent yet


class MailWatcher:
    """New mail in the watched folders -> mail.received. IDLE on the first
    folder (instant), every folder checked at least every poll_seconds; the
    connection is rebuilt after any error. The cursors start at the folders'
    UIDNEXT, so only mail arriving from now on is sent, and they survive
    reconnects (mail that came in meanwhile is sent then)."""

    def __init__(self, cfg: Config, emit: Callable[[list[dict[str, Any]]], bool],
                 stop: threading.Event | None = None):
        self._cfg = cfg
        self._emit = emit
        self._stop = stop or threading.Event()
        self.cursors: dict[str, _Cursor] = {}

    def _box(self) -> MailBox:
        return MailBox(self._cfg.imap_host, port=self._cfg.imap_port, timeout=60).login(
            self._cfg.imap_email, self._cfg.apple_pw
        )

    def run(self) -> None:
        backoff = 5
        while not self._stop.is_set():
            try:
                with self._box() as mb:
                    log.info("mail watcher connected (folders: %s)", ", ".join(self._cfg.plugin_mail_folders))
                    backoff = 5
                    self._loop(mb)
            except Exception as e:  # noqa: BLE001 - never let the watcher die
                log.warning("mail watcher: %s; reconnecting in %ds", e, backoff)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 300)

    def _loop(self, mb: MailBox) -> None:
        folders = self._cfg.plugin_mail_folders
        idle = b"IDLE" in _capabilities(mb)
        while not self._stop.is_set():
            for f in folders:
                self.check(mb, f)
            if idle:
                # Back as soon as the server reports anything (new mail,
                # flags, expunge) or after poll_seconds; the next round
                # looks at every folder again.
                mb.folder.set(folders[0], readonly=True)
                mb.idle.wait(timeout=self._cfg.plugin_mail_poll_seconds)
            else:
                self._stop.wait(self._cfg.plugin_mail_poll_seconds)

    def check(self, mb: Any, folder: str) -> None:
        """Sends the mail in `folder` past its cursor. Read-only (EXAMINE)
        and BODY.PEEK: nothing is marked as seen."""
        mb.folder.set(folder, readonly=True)
        validity = _untagged_int(mb, "UIDVALIDITY")
        uidnext = _untagged_int(mb, "UIDNEXT")
        cur = self.cursors.get(folder)
        if cur is None or cur.uidvalidity != validity:
            if cur is not None:
                log.info("mail watcher: %s has a new UIDVALIDITY, starting over from its current end", folder)
            if uidnext is None:
                uids = [int(u) for u in mb.uids(AND(all=True))]
                uidnext = max(uids, default=0) + 1
            self.cursors[folder] = _Cursor(validity or 0, uidnext)
            return
        if uidnext is not None and uidnext <= cur.next_uid:
            return
        # "n:*" always matches the newest message, even below n: filter.
        uids = sorted(int(u) for u in mb.uids(AND(uid=U(str(cur.next_uid), "*"))) if int(u) >= cur.next_uid)
        if not uids:
            if uidnext is not None:
                cur.next_uid = uidnext
            return
        events = []
        for msg in mb.fetch(AND(uid=[str(u) for u in uids]), mark_seen=False, bulk=False):
            events.append(mail_event(msg, folder, validity))
        log.info("mail watcher: %d new in %s", len(events), folder)
        if events and not self._emit(events):
            return  # keep the cursor: resent next round
        cur.next_uid = max(uids[-1] + 1, uidnext or 0)


def _capabilities(mb: Any) -> set[bytes]:
    caps = getattr(mb.client, "capabilities", ()) or ()
    return {c.encode() if isinstance(c, str) else c for c in caps}


def _untagged_int(mb: Any, name: str) -> int | None:
    """A number from the last SELECT/EXAMINE's untagged responses (imaplib
    resets them on every select), e.g. UIDNEXT or UIDVALIDITY."""
    vals = getattr(mb.client, "untagged_responses", {}).get(name) or []
    for v in reversed(vals):
        try:
            return int(v.decode() if isinstance(v, bytes) else v)
        except (ValueError, AttributeError):
            continue
    return None


# ---- Calendar -----------------------------------------------------------
@dataclass(frozen=True)
class CalItem:
    calendar: str
    uid: str
    summary: str
    start: str
    end: str
    location: str
    etag: str


def cal_item(calendar: str, data: str | bytes, etag: str | None) -> CalItem | None:
    """The snapshot entry of one calendar object resource (its master VEVENT).
    Without an ETag from the server, a hash of the data stands in."""
    if isinstance(data, str):
        data = data.encode()
    try:
        ical = Calendar.from_ical(data)
    except Exception:  # noqa: BLE001 - skip what can't be parsed
        return None
    vevents = list(ical.walk("VEVENT"))
    if not vevents:
        return None
    vev = next((v for v in vevents if v.get("recurrence-id") is None), vevents[0])
    uid = str(vev.get("uid", ""))
    if not uid:
        return None
    return CalItem(calendar=calendar, uid=uid, summary=str(vev.get("summary", "")),
                   start=_ical_value(vev.get("dtstart")), end=_ical_value(vev.get("dtend")),
                   location=str(vev.get("location", "")),
                   etag=etag or "sha1:" + hashlib.sha1(data).hexdigest())


Snapshot = dict[tuple[str, str], CalItem]  # (calendar URL, UID) -> item


def calendar_changes(old: Snapshot, new: Snapshot) -> list[dict[str, Any]]:
    """The calendar.event.* events between two snapshots: created (new key),
    updated (other ETag), deleted (key gone)."""
    out = []
    for k, it in new.items():
        before = old.get(k)
        if before is None:
            out.append(_cal_event("created", it, _key("cal:", f"{it.uid}:{it.etag}")))
        elif before.etag != it.etag:
            out.append(_cal_event("updated", it, _key("cal:", f"{it.uid}:{it.etag}")))
    for k, it in old.items():
        if k not in new:
            out.append(_cal_event("deleted", it, _key("cal:", f"{it.uid}:deleted:{it.etag}")))
    return out


def _cal_event(change: str, it: CalItem, key: str) -> dict[str, Any]:
    title = it.summary or "(no title)"
    lines = [f"Calendar event {change}: {title}", f"Calendar: {it.calendar}",
             f"Start: {it.start}", f"End: {it.end}"]
    if it.location:
        lines.append(f"Location: {it.location}")
    return {
        "type": f"calendar.event.{change}",
        "dedupe_key": key,
        "subject": f"Event {change}: {title}",
        "text": "\n".join(lines),
        "data": {"calendar": it.calendar, "uid": it.uid, "summary": it.summary, "start": it.start,
                 "end": it.end, "location": it.location, "change": change},
    }


class CalendarWatcher:
    """Polls the account's event calendars every poll_seconds and sends what
    changed since the last poll (UID + ETag). The first poll only takes the
    snapshot. A calendar that fails to load keeps its previous snapshot (no
    false "deleted"); a calendar that is gone (unsubscribed, removed) is
    dropped without events."""

    def __init__(self, cfg: Config, emit: Callable[[list[dict[str, Any]]], bool],
                 stop: threading.Event | None = None):
        self._cfg = cfg
        self._emit = emit
        self._stop = stop or threading.Event()
        self._cal = CalendarClient(cfg)
        self.snapshot: Snapshot | None = None

    def run(self) -> None:
        backoff = 30
        while not self._stop.is_set():
            try:
                self.poll()
                backoff = 30
                self._stop.wait(self._cfg.plugin_calendar_poll_seconds)
            except Exception as e:  # noqa: BLE001 - never let the watcher die
                log.warning("calendar watcher: %s; retrying in %ds", e, backoff)
                self._cal._principal = None  # log in again
                self._stop.wait(backoff)
                backoff = min(backoff * 2, max(300, self._cfg.plugin_calendar_poll_seconds))

    def poll(self) -> None:
        new = self.take_snapshot(self.snapshot or {})
        if self.snapshot is None:
            log.info("calendar watcher: snapshot of %d events", len(new))
            self.snapshot = new
            return
        events = calendar_changes(self.snapshot, new)
        if events:
            log.info("calendar watcher: %d changes", len(events))
            if not self._emit(events):
                return  # keep the old snapshot: resent next poll
        self.snapshot = new

    def take_snapshot(self, previous: Snapshot) -> Snapshot:
        out: Snapshot = {}
        for c in self._cal._principal_obj().calendars():
            if not self._cal._supports(c, "VEVENT"):
                continue
            url = str(c.url)
            name = self._cal._display_name(c)
            try:
                objs = (getattr(c, "get_events", None) or c.events)()  # caldav 3 renamed it
            except Exception as e:  # noqa: BLE001 - keep what we knew about it
                log.warning("calendar watcher: %s not loaded (%s), keeping its last snapshot", name, e)
                out.update({k: v for k, v in previous.items() if k[0] == url})
                continue
            for o in objs:
                it = cal_item(name, o.data, _etag(o))
                if it is not None:
                    out[(url, it.uid)] = it
        return out


def _etag(obj: Any) -> str | None:
    props = getattr(obj, "props", None) or {}
    for k, v in props.items():
        if str(k).endswith("getetag") and v:
            return str(v)
    return None


# ---- Wiring -------------------------------------------------------------
def start(cfg: Config) -> PluginClient:
    """Registers with the hub (and keeps the heartbeat going) and starts the
    watchers PLUGIN_EVENTS asks for, each in a daemon thread."""
    unknown = set(cfg.plugin_events) - {"mail", "calendar"}
    if unknown:
        log.warning("PLUGIN_EVENTS: ignoring unknown %s (known: mail, calendar)", ", ".join(sorted(unknown)))
    client = PluginClient(cfg.plugin_url, cfg.plugin_token)
    client.start(manifest(cfg))
    watchers = []
    if "mail" in cfg.plugin_events:
        watchers.append(("plugin-mail", MailWatcher(cfg, client.emit)))
    if "calendar" in cfg.plugin_events:
        watchers.append(("plugin-calendar", CalendarWatcher(cfg, client.emit)))
    for name, w in watchers:
        threading.Thread(target=w.run, name=name, daemon=True).start()
    log.info("agents-operator plugin: %s, events: %s", cfg.plugin_url,
             ", ".join(e["type"] for e in manifest(cfg)["events"]) or "none")
    return client
