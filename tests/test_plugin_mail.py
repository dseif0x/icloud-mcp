# Offline test of the mail.received events: building them from sample
# messages (text, HTML only, attachments, dedupe keys) and the watcher's
# cursor against a fake mailbox (no flood on start, resend when the hub is
# down):  python -m pytest tests/test_plugin_mail.py
import sys
from types import SimpleNamespace

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
from imap_tools import MailMessage

from icloud_mcp import plugin
from icloud_mcp.config import Config

TEXT_MAIL = b"""From: Shop <shop@example.com>
To: Dan <dan@icloud.com>, lea@example.com
Cc: office@example.com
Subject: Invoice 2026-12
Date: Thu, 10 Dec 2026 10:12:00 +0100
Message-ID: <CAF1x2y3@mail.example.com>
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="b1"

--b1
Content-Type: multipart/alternative; boundary="b2"

--b2
Content-Type: text/plain; charset=utf-8

Hello Dan,

your invoice is attached.
--b2
Content-Type: text/html; charset=utf-8

<p>Hello Dan,</p><p>your <b>invoice</b> is attached.</p>
--b2--

--b1
Content-Type: application/pdf; name="invoice-2026-12.pdf"
Content-Disposition: attachment; filename="invoice-2026-12.pdf"
Content-Transfer-Encoding: base64

JVBERi0xLjQK
--b1--
"""

HTML_MAIL = b"""From: news@example.com
To: dan@icloud.com
Subject: =?utf-8?q?Gr=C3=BC=C3=9Fe?=
Date: Thu, 10 Dec 2026 09:00:00 +0000
MIME-Version: 1.0
Content-Type: text/html; charset=utf-8

<html><head><style>p { color: red }</style><title>x</title></head>
<body><h1>Weekly</h1><p>Line&nbsp;one &amp; more</p><script>alert(1)</script><div>Line two</div></body></html>
"""

NO_ID_MAIL = b"""From: a@example.com
To: dan@icloud.com
Subject: no id

""" + b"x" * 5000


def test_text_mail_with_attachment():
    ev = plugin.mail_event(MailMessage.from_bytes(TEXT_MAIL), "INBOX", 7, uid="4711")
    assert ev["type"] == "mail.received"
    assert ev["dedupe_key"] == "mail:<CAF1x2y3@mail.example.com>"
    assert ev["subject"] == "Invoice 2026-12"
    assert ev["occurred_at"] == "2026-12-10T09:12:00Z"
    assert ev["text"].startswith(
        "From: Shop <shop@example.com>\nTo: Dan <dan@icloud.com>, lea@example.com\n"
        "Cc: office@example.com\nSubject: Invoice 2026-12\nDate: 2026-12-10T10:12:00+01:00\n\n"
        "Hello Dan,\n\nyour invoice is attached."), ev["text"]
    assert "<p>" not in ev["text"]  # the text part wins over the HTML part
    assert ev["data"] == {
        "folder": "INBOX", "uid": "4711", "message_id": "<CAF1x2y3@mail.example.com>",
        "from": "shop@example.com", "to": ["dan@icloud.com", "lea@example.com"], "cc": ["office@example.com"],
        "subject": "Invoice 2026-12", "date": "2026-12-10T10:12:00+01:00",
        "has_attachments": True, "attachment_names": ["invoice-2026-12.pdf"],
    }


def test_html_only_mail():
    ev = plugin.mail_event(MailMessage.from_bytes(HTML_MAIL), "Newsletter", 7, uid="12")
    assert ev["subject"] == "Grüße"
    body = ev["text"].split("\n\n", 1)[1]
    assert body == "Weekly\n\nLine one & more\n\nLine two", repr(body)
    assert ev["data"]["has_attachments"] is False and ev["data"]["attachment_names"] == []
    assert ev["data"]["message_id"] == ""
    assert ev["dedupe_key"] == "mail:Newsletter:7:12"  # no Message-ID: folder + UIDVALIDITY + UID


def test_no_message_id_and_preview_cap():
    ev = plugin.mail_event(MailMessage.from_bytes(NO_ID_MAIL), "INBOX", 3, uid="9")
    assert ev["dedupe_key"] == "mail:INBOX:3:9"
    assert "occurred_at" not in ev and ev["data"]["date"] == ""
    body = ev["text"].split("\n\n", 1)[1]
    assert len(body) <= plugin.BODY_PREVIEW + 4 and body.endswith("[…]")


def test_long_message_id_is_hashed():
    raw = TEXT_MAIL.replace(b"<CAF1x2y3@mail.example.com>", b"<" + b"a" * 300 + b"@example.com>")
    ev = plugin.mail_event(MailMessage.from_bytes(raw), "INBOX", 1, uid="1")
    assert len(ev["dedupe_key"]) <= 200 and ev["dedupe_key"].startswith("mail:sha256:")


class FakeBox:
    """Just enough of imap_tools.MailBox for MailWatcher.check: EXAMINE fills
    the untagged responses, uids() honours "n:*" like a real server (the
    newest message always matches), fetch() hands out messages."""

    def __init__(self):
        self.validity = 7
        self.messages = {}  # uid -> raw
        self.next = 100
        self.selected = []
        self.client = SimpleNamespace(untagged_responses={}, capabilities=("IMAP4REV1",))
        self.folder = SimpleNamespace(set=self._set)
        self.fetch_args = []

    def add(self, raw):
        self.messages[self.next] = raw
        self.next += 1

    def _set(self, folder, readonly=False):
        assert readonly, "the watcher must only EXAMINE"
        self.selected.append(folder)
        self.client.untagged_responses = {"UIDVALIDITY": [str(self.validity).encode()],
                                          "UIDNEXT": [str(self.next).encode()]}

    def uids(self, criteria):
        q = str(criteria)
        if "UID" not in q:
            return [str(u) for u in self.messages]
        lo = int(q.split("UID ")[1].split(":")[0])
        hits = [u for u in self.messages if u >= lo]
        if not hits and self.messages:
            hits = [max(self.messages)]
        return [str(u) for u in hits]

    def fetch(self, criteria, mark_seen=True, bulk=False):
        assert mark_seen is False
        self.fetch_args.append(str(criteria))
        want = {int(u) for u in str(criteria).split("UID ")[1].strip("()").split(",")}
        for u in sorted(want):
            m = MailMessage.from_bytes(self.messages[u])
            m.__dict__["uid"] = str(u)
            yield m


def test_watcher_cursor():
    sent, ok = [], [True]

    def emit(events):
        if ok[0]:
            sent.extend(events)
        return ok[0]

    box = FakeBox()
    box.add(TEXT_MAIL)  # old mail: never sent
    w = plugin.MailWatcher(Config(apple_id="a", apple_pw="x", bearer_token="t"), emit)
    w.check(box, "INBOX")
    assert sent == [] and w.cursors["INBOX"].next_uid == 101
    w.check(box, "INBOX")  # nothing new; "101:*" matches uid 100, filtered out
    assert sent == [] and box.fetch_args == []

    box.add(HTML_MAIL)
    box.add(NO_ID_MAIL)
    ok[0] = False  # hub down: cursor stays
    w.check(box, "INBOX")
    assert sent == [] and w.cursors["INBOX"].next_uid == 101
    ok[0] = True
    w.check(box, "INBOX")
    assert [e["data"]["uid"] for e in sent] == ["101", "102"] and w.cursors["INBOX"].next_uid == 103

    box.validity = 8  # mailbox rebuilt: start over from its end, no flood
    box.add(TEXT_MAIL)
    w.check(box, "INBOX")
    assert len(sent) == 2 and w.cursors["INBOX"].next_uid == 104


def test_manifest():
    cfg = Config(apple_id="a", apple_pw="x", bearer_token="t")
    m = plugin.manifest(cfg)
    assert m["name"] == "icloud" and m["title"] == "iCloud" and "mcp" not in m
    types = [e["type"] for e in m["events"]]
    assert types == ["mail.received", "calendar.event.created", "calendar.event.updated", "calendar.event.deleted"]
    assert all(e["example"]["type"] == e["type"] and e["example"]["dedupe_key"] for e in m["events"])
    m = plugin.manifest(Config(apple_id="a", apple_pw="x", bearer_token="t", plugin_events=("calendar",),
                               plugin_mcp_url="http://icloud-mcp.mcp:8080/mcp"))
    assert [e["type"] for e in m["events"]][0] == "calendar.event.created"
    assert m["mcp"] == {"url": "http://icloud-mcp.mcp:8080/mcp", "token": "t"}


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
