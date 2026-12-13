# Offline test of GET /attachments/{id} (auth, 404, bytes + filename header),
# the mail_get_attachment tool, and MailClient.get_attachment's selection:
#   python tests/test_download_route.py   (needs httpx + imap-tools)
import sys
from types import SimpleNamespace

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
from starlette.testclient import TestClient

from icloud_mcp import mail as mailmod
from icloud_mcp import server as srv
from icloud_mcp.config import Config

cfg = Config(apple_id="id@example.com", apple_pw="x", bearer_token="tok", imap_email="me@icloud.com",
             mail_from="me@icloud.com", attachment_max_bytes=1000)
mcp = srv.build(cfg)
app = mcp.streamable_http_app()
app.add_middleware(srv.BearerAuth, token=cfg.bearer_token)
srv.add_upload_route(app, cfg, mcp._icloud_store)
srv.add_download_route(app, cfg, mcp._icloud_store)
c = TestClient(app)
auth = {"Authorization": "Bearer tok"}

# the tool is registered
tools = [t.name for t in mcp._tool_manager.list_tools()]
assert "mail_get_attachment" in tools, tools

# store a file, then download it back verbatim
meta = mcp._icloud_store.put("Rechnung 2024.pdf", "application/pdf", b"%PDF-1.7 hi")
assert c.get(f"/attachments/{meta['id']}").status_code == 401        # no bearer
r = c.get(f"/attachments/{meta['id']}", headers=auth)
assert r.status_code == 200 and r.content == b"%PDF-1.7 hi", r.status_code
assert r.headers["content-type"].startswith("application/pdf")
assert 'filename="Rechnung 2024.pdf"' in r.headers["content-disposition"], r.headers
assert c.get("/attachments/nope", headers=auth).status_code == 404   # unknown id

# MailClient.get_attachment: picks by name, by index, the lone one, and errors
def msg(atts):
    return SimpleNamespace(attachments=[
        SimpleNamespace(filename=f, content_type=t, payload=d) for f, t, d in atts])


class FakeBox:
    msg = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    @property
    def folder(self):
        return SimpleNamespace(set=lambda _f: None)

    def fetch(self, *a, **k):
        return [FakeBox.msg] if FakeBox.msg else []


client = mailmod.MailClient(cfg)
client._box = lambda: FakeBox()

FakeBox.msg = msg([("a.pdf", "application/pdf", b"A"), ("b.txt", "text/plain", b"BB")])
assert client.get_attachment("1", name="B.TXT") == ("b.txt", "text/plain", b"BB")   # case-insensitive
assert client.get_attachment("1", index=0) == ("a.pdf", "application/pdf", b"A")
try:
    client.get_attachment("1"); raise AssertionError("ambiguous should error")
except ValueError as e:
    assert "pass name or index" in str(e), e
try:
    client.get_attachment("1", name="missing.doc"); raise AssertionError("missing should error")
except ValueError as e:
    assert "no attachment named" in str(e), e

FakeBox.msg = msg([("only.csv", "text/csv", b"x,y")])
assert client.get_attachment("1") == ("only.csv", "text/csv", b"x,y")   # lone attachment, no selector

FakeBox.msg = msg([])
try:
    client.get_attachment("1"); raise AssertionError("none should error")
except ValueError as e:
    assert "no attachments" in str(e), e

print("ok")
