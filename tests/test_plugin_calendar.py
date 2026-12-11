# Offline test of the calendar.event.* events: change detection between two
# snapshots and the watcher against a fake CalDAV principal (first poll only
# snapshots, a failing calendar isn't reported as deleted, resend when the
# hub is down):  python -m pytest tests/test_plugin_calendar.py
import sys
from types import SimpleNamespace

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
from icloud_mcp import plugin
from icloud_mcp.config import Config


def ics(uid, summary, start="20261214T090000Z", location=""):
    loc = f"LOCATION:{location}\n" if location else ""
    return (f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:x\nBEGIN:VEVENT\nUID:{uid}\nSUMMARY:{summary}\n"
            f"DTSTART:{start}\nDTEND:20261214T100000Z\n{loc}DTSTAMP:20261201T000000Z\nEND:VEVENT\nEND:VCALENDAR\n")


def item(uid, etag, summary="x"):
    return plugin.CalItem(calendar="Privat", uid=uid, summary=summary, start="s", end="e", location="", etag=etag)


def test_changes_between_snapshots():
    old = {("c", "a"): item("a", '"1"'), ("c", "b"): item("b", '"1"'), ("c", "gone"): item("gone", '"5"', "Old")}
    new = {("c", "a"): item("a", '"1"'), ("c", "b"): item("b", '"2"', "B2"), ("c", "n"): item("n", '"1"', "New")}
    evs = {e["type"]: e for e in plugin.calendar_changes(old, new)}
    assert set(evs) == {"calendar.event.created", "calendar.event.updated", "calendar.event.deleted"}
    c, u, d = evs["calendar.event.created"], evs["calendar.event.updated"], evs["calendar.event.deleted"]
    assert c["dedupe_key"] == 'cal:n:"1"' and c["data"]["change"] == "created" and c["subject"] == "Event created: New"
    assert u["dedupe_key"] == 'cal:b:"2"' and u["data"]["summary"] == "B2"
    assert d["dedupe_key"] == 'cal:gone:deleted:"5"' and d["data"]["summary"] == "Old"
    assert set(d["data"]) == {"calendar", "uid", "summary", "start", "end", "location", "change"}
    assert plugin.calendar_changes(new, new) == []


def test_cal_item():
    it = plugin.cal_item("Privat", ics("u1", "Dentist", location="Hauptstr. 1"), '"e1"')
    assert it == plugin.CalItem("Privat", "u1", "Dentist", "2026-12-14T09:00:00+00:00",
                                "2026-12-14T10:00:00+00:00", "Hauptstr. 1", '"e1"')
    # no ETag from the server: a hash of the data, changing with the data
    a = plugin.cal_item("Privat", ics("u1", "Dentist"), None)
    b = plugin.cal_item("Privat", ics("u1", "Dentist moved"), None)
    assert a.etag.startswith("sha1:") and a.etag != b.etag
    assert plugin.cal_item("Privat", "garbage", None) is None


class FakeCal:
    def __init__(self, name, objs):
        self.url = f"https://caldav.example/{name}/"
        self.name = name
        self.objs = objs  # uid -> (etag, ics) | Exception

    def get_display_name(self):
        return self.name

    def get_supported_components(self):
        return ["VTODO"] if self.name == "Reminders" else ["VEVENT"]

    def events(self):
        if isinstance(self.objs, Exception):
            raise self.objs
        return [SimpleNamespace(data=data, props={"{DAV:}getetag": etag}) for etag, data in self.objs.values()]


def test_watcher():
    sent, ok = [], [True]

    def emit(events):
        if ok[0]:
            sent.extend(events)
        return ok[0]

    privat = FakeCal("Privat", {"a": ('"1"', ics("a", "A")), "b": ('"1"', ics("b", "B"))})
    work = FakeCal("Work", {"w": ('"1"', ics("w", "W"))})
    todo = FakeCal("Reminders", {"t": ('"1"', ics("t", "never seen"))})
    cals = [privat, work, todo]
    w = plugin.CalendarWatcher(Config(apple_id="a", apple_pw="x", bearer_token="t"), emit)
    w._cal._principal = SimpleNamespace(calendars=lambda: cals)

    w.poll()  # first poll: snapshot only
    assert sent == [] and len(w.snapshot) == 3

    privat.objs = {"a": ('"2"', ics("a", "A moved")), "c": ('"1"', ics("c", "C"))}
    work.objs = RuntimeError("503")  # can't load: no "deleted" for its events
    ok[0] = False
    w.poll()
    assert sent == []  # hub down: old snapshot kept, resent next poll
    ok[0] = True
    w.poll()
    got = sorted((e["type"], e["data"]["uid"]) for e in sent)
    assert got == [("calendar.event.created", "c"), ("calendar.event.deleted", "b"),
                   ("calendar.event.updated", "a")], got
    assert [e["data"]["calendar"] for e in sent] == ["Privat"] * 3

    sent.clear()
    work.objs = {}
    w.poll()
    assert [(e["type"], e["data"]["uid"]) for e in sent] == [("calendar.event.deleted", "w")]

    sent.clear()
    cals.remove(work)  # a calendar that is gone is dropped without events
    w.poll()
    assert sent == []


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
