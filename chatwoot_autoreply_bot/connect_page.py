"""Server-rendered HTML for the Connect page. No scripts and one hashed stylesheet; every value is escaped."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import escape

from chatwoot_autoreply_bot.connect_form import MAX_PROMPT_LENGTH
from chatwoot_autoreply_bot.events import InboxRef
from chatwoot_autoreply_bot.keystore import Connection

TITLE = "Auto-reply LLM keys"
HOST_NOT_ALLOWED = "host no longer allowed, reconnect"
REFILLED_FIELDS = ("inbox_id", "base_url", "model", "prompt")
NAME_PENDING = "Name appears after the first message"
ACCOUNT_PENDING = "Not seen yet"
NOT_CONNECTED = "not connected"
PROMPT_NOT_SET = "not set"
PROMPT_HELP = (
    f"What the business does and what customers usually ask, at most {MAX_PROMPT_LENGTH} characters. "
    "The bot answers from it but always stays on the business's own support."
)
NO_INBOXES = (
    "No inboxes seen yet. An inbox shows up here after its first message reaches the bot; "
    "you can still connect a key by inbox id below."
)
TABLE_COLUMNS = (
    "Inbox",
    "Name",
    "Account",
    "Provider host",
    "Model",
    "Key",
    "About this business",
    "Set by",
    "Set at",
    "",
)
STYLESHEET = """
:root{color-scheme:light dark;--bg:#f8fafc;--card:#fff;--text:#1f2d3d;--muted:#6b7280;--border:#e5e7eb;
--head:#f1f5f9;--primary:#1f93ff;--primary-hover:#1667b3;--button:#1a73c8;--danger:#e0353a;--danger-bg:#fdecec;
--danger-border:#f5c2c3;--info-bg:#e8f4ff;--info-border:#bcdcfb;--input:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#0f1419;--card:#1a2129;--text:#e5e7eb;--muted:#9ca3af;
--border:#2d3743;--head:#212a34;--primary:#3aa0ff;--primary-hover:#1667b3;--button:#1a73c8;--danger:#f87171;--danger-bg:#3a1d1f;
--danger-border:#6b2a2d;--info-bg:#132a40;--info-border:#24496d;--input:#11171d}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",
Inter,Roboto,sans-serif;-webkit-font-smoothing:antialiased}
main{max-width:960px;margin:0 auto;padding:32px 16px}
h1{font-size:22px;font-weight:600;margin:0 0 20px}
h2{font-size:16px;font-weight:600;margin:0 0 16px}
a{color:var(--primary)}
.card{background:var(--card);border:1px solid var(--border);border-radius:8px;
box-shadow:0 1px 3px rgba(15,23,42,.06);padding:24px;margin-bottom:20px}
.banner{border:1px solid;border-radius:6px;padding:12px 16px;margin-bottom:20px}
.banner-error{background:var(--danger-bg);border-color:var(--danger-border);color:var(--danger)}
.banner-info{background:var(--info-bg);border-color:var(--info-border)}
.table-wrap{overflow-x:auto;border:1px solid var(--border);border-radius:6px}
table{width:100%;border-collapse:collapse;white-space:nowrap}
th,td{padding:10px 12px;text-align:left;vertical-align:middle;border-bottom:1px solid var(--border)}
th{background:var(--head);color:var(--text);font-size:12px;font-weight:600;text-transform:uppercase;
letter-spacing:.03em}
tbody tr:last-child td{border-bottom:0}
td form{margin:0}
.muted,.help{color:var(--muted)}
.help{font-size:13px;margin:6px 0 0}
.field{margin-bottom:16px}
label{display:block;font-weight:500;margin-bottom:6px}
input,textarea{width:100%;padding:9px 12px;font:inherit;color:var(--text);background:var(--input);
border:1px solid var(--border);border-radius:6px}
textarea{min-height:120px;resize:vertical;white-space:pre-wrap}
input:focus,textarea:focus{outline:2px solid var(--primary);outline-offset:-1px;border-color:var(--primary)}
.actions{display:flex;gap:8px;align-items:center}
a.button{text-decoration:none}
.button-secondary{background:transparent;color:var(--primary);border-color:var(--border);padding:5px 12px;
font-size:13px}
.button-secondary:hover{background:var(--head)}
.button{display:inline-block;padding:9px 16px;font:inherit;font-weight:500;border-radius:6px;
border:1px solid transparent;cursor:pointer}
.button-primary{background:var(--button);color:#fff}
.button-primary:hover{background:var(--primary-hover)}
.button-danger{background:transparent;color:var(--danger);border-color:var(--danger-border);padding:5px 12px;
font-size:13px}
.button-danger:hover{background:var(--danger-bg)}
@media (max-width:600px){main{padding:16px}.card{padding:16px}.button-primary{width:100%}}
"""
STYLE_SRC = f"'sha256-{base64.b64encode(hashlib.sha256(STYLESHEET.encode()).digest()).decode()}'"


@dataclass(frozen=True)
class PageView:
    csrf_token: str
    allowed_hosts: Collection[str]
    connections: Sequence[Connection] = ()
    inboxes: Sequence[InboxRef] = ()
    error: str | None = None
    values: Mapping[str, str] = field(default_factory=dict)
    editing: PromptEdit | None = None


@dataclass(frozen=True)
class PromptEdit:
    inbox_id: int
    prompt: str


@dataclass(frozen=True)
class InboxRow:
    inbox_id: int
    inbox: InboxRef | None
    connection: Connection | None


@dataclass(frozen=True)
class Cell:
    text: str
    muted: bool = False


def inbox_rows(inboxes: Sequence[InboxRef], connections: Sequence[Connection]) -> list[InboxRow]:
    known = {inbox.inbox_id: inbox for inbox in inboxes}
    connected = {connection.inbox_id: connection for connection in connections}
    return [InboxRow(inbox_id, known.get(inbox_id), connected.get(inbox_id)) for inbox_id in sorted(known | connected)]


def render_connect_page(view: PageView) -> str:
    body = "\n".join(
        [
            f"<h1>{TITLE}</h1>",
            _error(view.error),
            _prompt_card(view.editing, view.csrf_token),
            _card(
                "Inboxes",
                _inbox_table(inbox_rows(view.inboxes, view.connections), view.csrf_token, view.allowed_hosts),
            ),
            _card("Connect a key", _connect_form(view)),
        ]
    )
    return _document(body)


def render_notice(message: str) -> str:
    return _document(f'<h1>{TITLE}</h1>\n<div class="banner banner-info">{escape(message)}</div>')


def _document(body: str) -> str:
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{TITLE}</title>\n<style>{STYLESHEET}</style>\n</head>\n"
        f"<body>\n<main>\n{body}\n</main>\n</body>\n</html>\n"
    )


def _card(heading: str, content: str) -> str:
    return f'<section class="card">\n<h2>{heading}</h2>\n{content}\n</section>'


def _error(message: str | None) -> str:
    return f'<div class="banner banner-error" role="alert"><strong>{escape(message)}</strong></div>' if message else ""


def _inbox_table(rows: Sequence[InboxRow], csrf_token: str, allowed_hosts: Collection[str]) -> str:
    if not rows:
        return f'<p class="muted">{escape(NO_INBOXES)}</p>'
    header = "".join(f"<th>{name}</th>" for name in TABLE_COLUMNS)
    lines = "\n".join(_inbox_row(row, csrf_token, allowed_hosts) for row in rows)
    return (
        f'<div class="table-wrap">\n<table>\n<thead><tr>{header}</tr></thead>\n<tbody>\n{lines}\n'
        "</tbody>\n</table>\n</div>"
    )


def _inbox_row(row: InboxRow, csrf_token: str, allowed_hosts: Collection[str]) -> str:
    cells = [Cell(str(row.inbox_id)), *_inbox_cells(row.inbox), *_connection_cells(row.connection, allowed_hosts)]
    action = _row_actions(row.inbox_id, csrf_token) if row.connection else ""
    return f"<tr>{''.join(_td(cell) for cell in cells)}<td>{action}</td></tr>"


def _td(cell: Cell) -> str:
    css = ' class="muted"' if cell.muted else ""
    return f"<td{css}>{escape(cell.text)}</td>"


def _inbox_cells(inbox: InboxRef | None) -> list[Cell]:
    name = Cell(inbox.name) if inbox and inbox.name else Cell(NAME_PENDING, muted=True)
    account = Cell(str(inbox.account_id)) if inbox and inbox.account_id else Cell(ACCOUNT_PENDING, muted=True)
    return [name, account]


def _connection_cells(connection: Connection | None, allowed_hosts: Collection[str]) -> list[Cell]:
    if connection is None:
        return [Cell(""), Cell(""), Cell(NOT_CONNECTED, muted=True), Cell(""), Cell(""), Cell("")]
    key = f"ending {connection.key_hint}" if connection.key_hint else "set"
    return [
        Cell(_host_cell(connection.host, allowed_hosts)),
        Cell(connection.model),
        Cell(key),
        _prompt_cell(connection.prompt_length),
        Cell(connection.set_by),
        Cell(_timestamp(connection.set_at)),
    ]


def _prompt_cell(prompt_length: int) -> Cell:
    return Cell(f"set, {prompt_length} characters") if prompt_length else Cell(PROMPT_NOT_SET, muted=True)


def _host_cell(host: str, allowed_hosts: Collection[str]) -> str:
    return host if host in allowed_hosts else f"{host} ({HOST_NOT_ALLOWED})"


def _timestamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M UTC") if epoch else ""


def _row_actions(inbox_id: int, csrf_token: str) -> str:
    edit = f'<a class="button button-secondary" href="/connect?prompt_inbox={inbox_id}#about">Edit description</a>'
    return f'<div class="actions">{edit}{_delete_form(inbox_id, csrf_token)}</div>'


def _prompt_card(editing: PromptEdit | None, csrf_token: str) -> str:
    if editing is None:
        return ""
    form = "\n".join(
        [
            f'<form method="post" action="/connect/{editing.inbox_id}/prompt">',
            _csrf_input(csrf_token),
            _textarea(
                "edit-prompt", "About this business", f"{PROMPT_HELP} Leave it empty to remove it.", editing.prompt
            ),
            '<button type="submit" class="button button-primary">Save description</button>',
            "</form>",
        ]
    )
    return (
        f'<section class="card" id="about">\n<h2>About this business, inbox {editing.inbox_id}</h2>\n{form}\n</section>'
    )


def _textarea(element_id: str, label: str, help_text: str, value: str) -> str:
    return (
        f'<div class="field"><label for="{element_id}">{label}</label>'
        f'<textarea id="{element_id}" name="prompt" maxlength="{MAX_PROMPT_LENGTH}">{escape(value)}</textarea>'
        f'<p class="help">{escape(help_text)}</p></div>'
    )


def _delete_form(inbox_id: int, csrf_token: str) -> str:
    return (
        f'<form method="post" action="/connect/{inbox_id}/delete">{_csrf_input(csrf_token)}'
        '<button type="submit" class="button button-danger">Remove key</button></form>'
    )


def _csrf_input(csrf_token: str) -> str:
    return f'<input type="hidden" name="csrf_token" value="{escape(csrf_token)}">'


def _field(label: str, name: str, attributes: str, help_text: str = "") -> str:
    help_html = f'<p class="help">{help_text}</p>' if help_text else ""
    return (
        f'<div class="field"><label for="field-{name}">{label}</label>'
        f'<input id="field-{name}" name="{name}" {attributes}>{help_html}</div>'
    )


def _connect_form(view: PageView) -> str:
    values = {name: escape(view.values.get(name, "")) for name in REFILLED_FIELDS}
    options = "".join(f'<option value="{inbox.inbox_id}">{escape(inbox.name)}</option>' for inbox in view.inboxes)
    hosts = escape(", ".join(sorted(view.allowed_hosts)))
    return "\n".join(
        [
            '<form method="post" action="/connect">',
            _csrf_input(view.csrf_token),
            _field(
                "Inbox id",
                "inbox_id",
                f'inputmode="numeric" list="known-inboxes" required value="{values["inbox_id"]}"',
            ),
            f'<datalist id="known-inboxes">{options}</datalist>',
            _field(
                "Base URL",
                "base_url",
                'type="url" required maxlength="500" placeholder="https://api.openai.com/v1" '
                f'value="{values["base_url"]}"',
                f"Allowed hosts: {hosts}",
            ),
            _field("Model", "model", f'required maxlength="200" value="{values["model"]}"'),
            _field(
                "API key",
                "api_key",
                'type="password" autocomplete="off" required maxlength="500"',
                "The key is checked with one small request before it is saved, and is never shown again.",
            ),
            _textarea(
                "field-prompt",
                "About this business (optional)",
                f"{PROMPT_HELP} Leave it empty to keep the inbox's current description.",
                view.values.get("prompt", ""),
            ),
            '<button type="submit" class="button button-primary">Check and save</button>',
            "</form>",
        ]
    )
