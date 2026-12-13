# iCloud MCP

A small [Model Context Protocol](https://modelcontextprotocol.io) server that
exposes **iCloud Calendar** (CalDAV) and **iCloud Mail** (IMAP/SMTP) as tools
over **Streamable HTTP**, guarded by a static bearer token. Built to run as a
networked service (e.g. in Kubernetes) so the Apple credentials stay in one
place and clients only hold the server URL + token.

> **Reminders are out of scope.** Modern iCloud Reminders aren't reachable over
> standard CalDAV (Apple "upgraded" the lists); reaching them reliably needs a
> Mac/AppleScript or the private CloudKit API. This server sticks to Calendar
> and Mail, which work cleanly over open protocols.

## Tools

| Tool | What it does |
|---|---|
| `cal_list_calendars` | List the account's calendars |
| `cal_create_event` | Create an event (ISO times or all-day, optional reminders, optional attendees) |
| `cal_list_events` | List events in a time range (with organizer and attendees) |
| `cal_update_event` | Change fields of an event in place by UID; attendees, alarms etc. stay (shared events keep their invitees); `add_attendees` / `remove_attendees` invite or drop people |
| `cal_get_event` | Read-only: an event's raw iCalendar data (ICS) and URL |
| `cal_delete_event` | Delete an event by UID |
| `mail_list_folders` | List IMAP folders |
| `mail_search` | Search a folder (unseen / since / from / subject / text) |
| `mail_get` | Fetch a full message (body + attachment list) |
| `mail_get_attachment` | Download one attachment of a message (by `name` or `index`); held in memory for `GET /attachments/<id>`, or returned base64 with `inline=True` |
| `mail_send` | Send a plain-text email (logged with its Message-ID; a copy goes to the Sent folder, like a mail client would store it); optional `from_address` (default or a configured alias) and `attachment_ids` (files uploaded to `POST /attachments`) |
| `mail_senders` | The From addresses `mail_send` accepts |

Disable any tool with `ICLOUD_MCP_DISABLED_TOOLS` (comma-separated), e.g.
`ICLOUD_MCP_DISABLED_TOOLS=mail_send`.

## Configuration (environment)

| Var | Required | Default |
|---|---|---|
| `APPLE_ID` | yes | — (your Apple ID email) |
| `APPLE_APP_PW` | yes | — ([app-specific password](https://appleid.apple.com)) |
| `MCP_BEARER_TOKEN` | yes | — (token clients must present) |
| `CALDAV_URL` | no | `https://caldav.icloud.com` |
| `IMAP_HOST` / `IMAP_PORT` | no | `imap.mail.me.com` / `993` |
| `SMTP_HOST` / `SMTP_PORT` | no | `smtp.mail.me.com` / `587` |
| `MAIL_FROM` | no | the IMAP address (default sender) |
| `MAIL_FROM_ALIASES` | no | — (comma-separated extra senders: aliases / custom-domain addresses set up on the iCloud account; iCloud rejects others) |
| `SENT_FOLDER` | no | — (the folder flagged `\Sent`, iCloud: `Sent Messages`): where a copy of every sent mail is stored |
| `ATTACHMENT_TTL_SECONDS` / `ATTACHMENT_MAX_BYTES` | no | `3600` / `20971520` (uploaded attachments: lifetime, total size in memory) |
| `ICLOUD_MCP_DISABLED_TOOLS` | no | — |
| `HOST` / `PORT` | no | `0.0.0.0` / `8080` |

Create the app-specific password at appleid.apple.com → *Sign-In and Security →
App-Specific Passwords* (requires 2FA). It is revocable there at any time.

## Run

```bash
pip install -r requirements.txt
APPLE_ID=you@icloud.com APPLE_APP_PW=xxxx-xxxx-xxxx-xxxx MCP_BEARER_TOKEN=$(openssl rand -hex 24) \
  python -m icloud_mcp
# MCP endpoint: http://localhost:8080/mcp   health: /healthz
```

Docker:

```bash
docker build -t icloud-mcp .
docker run -p 8080:8080 -e APPLE_ID=... -e APPLE_APP_PW=... -e MCP_BEARER_TOKEN=... icloud-mcp
```

## Endpoints

- `POST /mcp` — Streamable HTTP MCP (requires `Authorization: Bearer <token>`)
- `POST /attachments?filename=<name>` — upload a file for `mail_send` (same bearer
  token; raw body, `Content-Type` = the file's type). Returns `{"id", "filename",
  "size", "expires_in"}`; pass the id in `attachment_ids`. Uploads live in memory
  only, expire after `ATTACHMENT_TTL_SECONDS` and are deleted once sent.
  ```bash
  curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/pdf" \
       --data-binary @invoice.pdf "http://icloud-mcp.mcp:8080/attachments?filename=invoice.pdf"
  ```
- `GET /attachments/<id>` — download a stored attachment's raw bytes (same bearer
  token): either a file uploaded for `mail_send`, or one fetched from a message by
  `mail_get_attachment`. The id comes from the tool/upload result; files expire
  after `ATTACHMENT_TTL_SECONDS`. `-OJ` saves it under its original name.
  ```bash
  curl -H "Authorization: Bearer $TOKEN" -OJ "http://icloud-mcp.mcp:8080/attachments/<id>"
  ```
- `GET /healthz` — unauthenticated liveness/readiness probe

## Client config

Any MCP client that supports a remote HTTP server, e.g.:

```json
{ "type": "http", "url": "http://icloud-mcp.mcp:8080/mcp",
  "headers": { "Authorization": "Bearer <MCP_BEARER_TOKEN>" } }
```

## agents-operator plugin

With `AGENTS_OPERATOR_URL` and `AGENTS_OPERATOR_PLUGIN_TOKEN` set, icloud-mcp
is also an [agents-operator](https://github.com/dseif0x/agents-operator)
plugin (contract: `docs/PLUGINS.md` there): it registers as `icloud`
("iCloud"), re-sends its manifest every 10 minutes as the heartbeat, and pushes
events the hub's routines (trigger `plugin`) turn into agent work. Without the
two variables nothing changes: a plain MCP server with the same tools, port
and settings.

| Event | When | `data` |
|---|---|---|
| `mail.received` | a new message in a watched folder (IMAP IDLE on the first folder, every folder polled) | `folder`, `uid`, `message_id`, `from`, `to`, `cc`, `subject`, `date`, `has_attachments`, `attachment_names` |
| `calendar.event.created` / `.updated` / `.deleted` | an event in one of the account's event calendars changed (CalDAV poll, UID + ETag) | `calendar`, `uid`, `summary`, `start`, `end`, `location`, `change` |

Mail events carry `From/To/Subject/Date` and the first 4000 characters of the
plain-text body (HTML stripped when there is no text part) as `text`; mail is
only examined (`BODY.PEEK`), never marked as seen. Only what arrives after the
start is sent: the mail cursor begins at each folder's UIDNEXT, the first
calendar poll is just a snapshot. Delivery is at least once (the cursor moves
once the hub has the events; `dedupe_key` = `mail:<Message-ID>`, or
`mail:<folder>:<UIDVALIDITY>:<UID>` without one, and `cal:<uid>:<etag>` /
`cal:<uid>:deleted:<etag>`). Watcher errors are logged and retried with a
backoff; they never stop the MCP server.

| Var | Default |
|---|---|
| `AGENTS_OPERATOR_URL` | — (the hub, e.g. `http://agents-operator.agents-operator.svc`) |
| `AGENTS_OPERATOR_PLUGIN_TOKEN` | — (the plugin's token from the hub) |
| `PLUGIN_EVENTS` | `mail,calendar` (which watchers run) |
| `PLUGIN_MAIL_FOLDERS` | `INBOX` (comma-separated) |
| `PLUGIN_MAIL_POLL_SECONDS` | `60` (polling fallback / IDLE renewal) |
| `PLUGIN_CALENDAR_POLL_SECONDS` | `300` |
| `PLUGIN_MCP_URL` | — (the URL agent sessions reach `/mcp` at, e.g. `http://icloud-mcp.mcp:8080/mcp`; sent in the manifest together with `MCP_BEARER_TOKEN`, so the hub offers this server to the owner's agents; omitted when unset) |

`icloud_mcp/plugin_client.py` is a dependency-free client for the contract
(register, heartbeat, emit with retries) that other plugins can copy as is.

## Security notes

- An app-specific password grants broad iCloud access (mail/calendar/contacts)
  over DAV/IMAP; the control is instant revocation at appleid.apple.com.
- Keep the Apple password only in the server's secret — clients never see it.
- The bearer token is the only thing standing in front of your mailbox; treat it
  like a password and serve the endpoint on a trusted network.
- In plugin mode, mail and calendar content goes to the hub (other people can
  write it: the hub hands it to agents as untrusted data). With `PLUGIN_MCP_URL`
  set, the hub also gets `MCP_BEARER_TOKEN`.

See [`deploy/`](deploy/) for example Kubernetes manifests.
