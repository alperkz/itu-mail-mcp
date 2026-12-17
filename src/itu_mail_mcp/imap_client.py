"""Thin IMAP client for İTÜ mail (Dovecot at imap.itu.edu.tr)."""

from __future__ import annotations

import base64
import email
import email.header
import email.utils
import imaplib
import json
import mimetypes
import os
import re
import ssl
import threading
import time
import unicodedata
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timezone
from email import policy
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote_to_bytes

from bs4 import BeautifulSoup

from .credentials import Credentials, load_credentials

# Host is fixed on purpose: credentials are only ever sent to İTÜ's IMAP server.
IMAP_HOST = "imap.itu.edu.tr"
IMAP_PORT = 993
DEFAULT_TIMEOUT = 30
HEADER_FIELDS = "FROM TO CC SUBJECT DATE MESSAGE-ID"
# Folders the mail clients rely on; they are never renamed or deleted.
SPECIAL_USE_FLAGS = {"\\Sent", "\\Drafts", "\\Trash", "\\Junk", "\\Archive", "\\All"}
# İTÜ's mail server rejects messages over 25 MB; attachments past that make an unsendable draft.
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
# lookup_contact reads the From/To/Cc of this many recent mails per folder (INBOX, Sent).
CONTACT_SCAN_LIMIT = 2000
CONTACT_CACHE_SECONDS = 3600
# get_thread follows reply links at most this many hops and stops past this many Message-IDs.
THREAD_MAX_ROUNDS = 4
THREAD_MAX_IDS = 200
# search_messages with has_attachment/attachment_name reads the structure of at most this many
# of the newest matches per folder (IMAP SEARCH cannot look at attachments itself).
ATTACHMENT_SCAN_LIMIT = 500
ATTACHMENT_FETCH_BATCH = 100
# search_messages runs one search per from/to combination; this caps how many.
MAX_SEARCH_ALTERNATIVES = 12
# trash_message remembers where this many trashed mails came from, for untrash_message.
TRASH_ORIGINS_MAX = 5000
# Message-IDs combined into one OR search; keeps each SEARCH command a sensible length.
THREAD_IDS_PER_SEARCH = 20
# Folders whose mail is not part of a live conversation: get_thread skips them.
NON_MAIL_FLAGS = {"\\Trash", "\\Junk", "\\Noselect", "\\NonExistent"}
NON_MAIL_NAMES = {"trash", "junk", "junk e-mail", "spam", "deleted messages"}


class MailError(RuntimeError):
    pass


class _AppendUnconfirmed(MailError):
    """The connection failed during an APPEND: the server may have stored the message anyway."""


# --------------------------------------------------------------- modified UTF-7


def decode_mutf7(name: str) -> str:
    """Decode an IMAP folder name (RFC 3501 modified UTF-7), e.g. 'Gelen &AT8-...'."""

    def _decode(match: re.Match[str]) -> str:
        chunk = match.group(1)
        if not chunk:
            return "&"
        chunk = chunk.replace(",", "/")
        chunk += "=" * (-len(chunk) % 4)
        return base64.b64decode(chunk).decode("utf-16-be")

    return re.sub(r"&([^-]*)-", _decode, name)


def encode_mutf7(name: str) -> str:
    out: list[str] = []
    buffer: list[str] = []

    def _flush() -> None:
        if buffer:
            raw = "".join(buffer).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            buffer.clear()

    for char in name:
        if 0x20 <= ord(char) <= 0x7E:
            _flush()
            out.append("&-" if char == "&" else char)
        else:
            buffer.append(char)
    _flush()
    return "".join(out)


_TURKISH_ASCII = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")


def turkish_to_ascii(value: str) -> str:
    """Öğretmen -> Ogretmen, Ayşe -> Ayse: how Turkish names often appear in mail typed on
    English keyboards or by foreign systems."""
    return value.translate(_TURKISH_ASCII)


def fold_for_match(value: str) -> str:
    """Accent- and case-insensitive form for matching names: "Ayşe" and "AYŞE" -> "ayse"."""
    value = unicodedata.normalize("NFKD", turkish_to_ascii(value))
    return "".join(c for c in value if not unicodedata.combining(c)).casefold()


def _any_of(alternatives: list[list[str]]) -> list[str]:
    """IMAP SEARCH criteria matching any of `alternatives` (prefix OR, nested)."""
    if not alternatives:
        raise ValueError("no alternatives")
    if len(alternatives) == 1:
        return list(alternatives[0])
    return ["OR", *alternatives[0], *_any_of(alternatives[1:])]


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _parse_size(value: str | int) -> int:
    """Bytes from 2048, "500K", "5M", "1.5 MB" (K/M/G are powers of 1024)."""
    if isinstance(value, int) and not isinstance(value, bool):
        number, unit = float(value), ""
    else:
        match = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*([kmg]?)(?:i?b)?\s*", str(value), re.IGNORECASE)
        if not match:
            raise MailError(f"Sizes look like 2048, 500K or 5M; got {value!r}.")
        number, unit = float(match.group(1).replace(",", ".")), match.group(2).lower()
    size = int(number * {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[unit])
    if size < 0:
        raise MailError("Sizes must not be negative.")
    return size


def _as_list(value: str | list[str] | None) -> list[str]:
    if value is None:
        return []
    values = [value] if isinstance(value, str) else list(value)
    return [v for v in (v.strip() for v in values) if v]


def _imap_date(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise MailError(f"Dates must be YYYY-MM-DD, got {value!r}.") from exc
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return f"{parsed.day:02d}-{months[parsed.month - 1]}-{parsed.year}"


# ------------------------------------------------------------------ parsing


_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.*)$')


def _parse_list_line(item: Any) -> dict[str, Any] | None:
    if isinstance(item, tuple):  # name sent as a literal
        meta, name_bytes = item
        match = _LIST_RE.match(meta)
        raw_name = name_bytes.decode()
    else:
        if item is None:
            return None
        match = _LIST_RE.match(item)
        raw_name = match.group("name").decode() if match else ""
    if not match:
        return None
    if raw_name.startswith('"') and raw_name.endswith('"'):
        raw_name = raw_name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    flags = match.group("flags").decode().split()
    delim = match.group("delim").decode()
    return {
        "name": decode_mutf7(raw_name),
        "flags": flags,
        "delimiter": None if delim == "NIL" else delim[1:-1],
    }


def _group_fetch(data: list[Any]) -> list[tuple[bytes, bytes]]:
    """Turn imaplib FETCH output into (metadata, literal) pairs.

    Metadata after the literal (e.g. a trailing ' FLAGS (...))') is appended to the
    pair's metadata so UID/FLAGS are found wherever the server put them.
    """
    records: list[list[bytes]] = []
    for item in data:
        if isinstance(item, tuple):
            records.append([item[0], item[1]])
        elif isinstance(item, bytes) and records:
            records[-1][0] += b" " + item
    return [(meta, literal) for meta, literal in records]


# ------------------------------------------------------------- BODYSTRUCTURE

_TOKEN_RE = re.compile(rb'\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|([^\s()"]+))')


def _tokenize(data: bytes) -> list[Any]:
    """IMAP response tokens: "(" and ")" as bytes markers, strings as str, NIL as None."""
    tokens: list[Any] = []
    pos = 0
    while pos < len(data):
        match = _TOKEN_RE.match(data, pos)
        if not match or match.end() == pos:
            break
        pos = match.end()
        if match.group(1):
            tokens.append(b"(")
        elif match.group(2):
            tokens.append(b")")
        elif match.group(3) is not None:
            raw = re.sub(rb"\\(.)", rb"\1", match.group(3))
            tokens.append(raw.decode("utf-8", "replace"))
        else:
            atom = match.group(4).decode("utf-8", "replace")
            tokens.append(None if atom.upper() == "NIL" else atom)
    return tokens


def _fetch_tokens(data: list[Any]) -> list[Any]:
    """Tokens of a whole imaplib FETCH reply; literals ({n} + bytes) become strings."""
    tokens: list[Any] = []
    for item in data:
        if isinstance(item, tuple):
            tokens += _tokenize(re.sub(rb"\{\d+\}\s*$", b"", item[0]))
            tokens.append(item[1].decode("utf-8", "replace"))
        elif isinstance(item, bytes):
            tokens += _tokenize(item)
    return tokens


def _nest(tokens: list[Any]) -> list[Any]:
    root: list[Any] = []
    stack = [root]
    for token in tokens:
        if token == b"(":
            child: list[Any] = []
            stack[-1].append(child)
            stack.append(child)
        elif token == b")":
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1].append(token)
    return root


def _bodystructures(data: list[Any]) -> dict[str, Any]:
    """uid -> parsed BODYSTRUCTURE from a FETCH (UID BODYSTRUCTURE) reply."""
    out: dict[str, Any] = {}
    for item in _nest(_fetch_tokens(data)):
        if not isinstance(item, list):
            continue  # the message sequence number before each "(...)"
        fields = {str(item[i]).upper(): item[i + 1] for i in range(0, len(item) - 1, 2) if isinstance(item[i], str)}
        uid, structure = fields.get("UID"), fields.get("BODYSTRUCTURE")
        if uid and isinstance(structure, list):
            out[uid] = structure
    return out


def _decode_param(params: dict[str, str], key: str) -> str | None:
    """A Content-Type/Disposition parameter, with RFC 2231 and RFC 2047 decoding."""
    if key in params:
        value = params[key]
        try:
            return str(email.header.make_header(email.header.decode_header(value)))
        except (HeaderParseError, LookupError, ValueError):
            return value
    pieces = sorted(
        (int(m.group(1) or 0), bool(m.group(2)), v)
        for k, v in params.items()
        if (m := re.fullmatch(re.escape(key) + r"(?:\*(\d+))?(\*)?", k)) and (m.group(1) or m.group(2))
    )
    if not pieces:
        return None
    if not any(encoded for _, encoded, _ in pieces):
        return "".join(v for _, _, v in pieces)
    joined = "".join(v for _, _, v in pieces)
    charset, _, rest = joined.partition("'")
    _, _, encoded_text = rest.partition("'")
    try:
        return unquote_to_bytes(encoded_text).decode(charset or "utf-8", "replace")
    except LookupError:
        return encoded_text


def _param_dict(value: Any) -> dict[str, str]:
    if not isinstance(value, list):
        return {}
    return {
        str(value[i]).lower(): value[i + 1]
        for i in range(0, len(value) - 1, 2)
        if isinstance(value[i], str) and isinstance(value[i + 1], str)
    }


def _attachments_in(structure: Any) -> list[str | None]:
    """File names (None when unnamed) of the attachments in a BODYSTRUCTURE."""
    if not isinstance(structure, list) or not structure:
        return []
    if isinstance(structure[0], list):  # multipart: children first, then the subtype
        found: list[str | None] = []
        for child in structure:
            if not isinstance(child, list):
                break
            found += _attachments_in(child)
        return found
    if len(structure) < 7 or not isinstance(structure[0], str):
        return []
    kind = f"{structure[0]}/{structure[1]}".lower()
    type_params = _param_dict(structure[2])
    disposition, disp_params = None, {}
    for field in structure[7:]:
        if (
            isinstance(field, list) and len(field) == 2 and isinstance(field[0], str)
            and field[0].lower() in {"attachment", "inline"} and (field[1] is None or isinstance(field[1], list))
        ):
            disposition, disp_params = field[0].lower(), _param_dict(field[1])
            break
    name = _decode_param(disp_params, "filename") or _decode_param(type_params, "name")
    if disposition == "attachment" or kind == "message/rfc822":
        return [name]
    if disposition is None and name and not kind.startswith("text/"):
        return [name]
    return []


def _meta_value(meta: bytes, key: bytes) -> str | None:
    match = re.search(key + rb" (\d+)", meta)
    return match.group(1).decode() if match else None


def _meta_flags(meta: bytes) -> list[str]:
    match = re.search(rb"FLAGS \(([^)]*)\)", meta)
    return match.group(1).decode().split() if match else []


def _header(msg: EmailMessage, name: str) -> str:
    try:
        value = msg.get(name)
    except Exception:  # malformed header
        value = msg.get_all(name, failobj=[""])[0] if name in msg else ""
    # Folded headers (e.g. "Message-ID:\r\n <...>") keep the fold's leading space.
    return str(value).strip() if value is not None else ""


def _iso_date(raw: str) -> str | None:
    if not raw:
        return None
    try:
        return email.utils.parsedate_to_datetime(raw).isoformat()
    except (TypeError, ValueError):
        return raw


def _internal_date(raw: str) -> datetime | str:
    """An IMAP INTERNALDATE ("02-Mar-2026 09:15:00 +0300") as a comparable time."""
    try:
        return datetime.strptime(raw.strip(), "%d-%b-%Y %H:%M:%S %z")
    except ValueError:
        return raw


def _html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    text = soup.get_text("\n")
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _body_text(msg: EmailMessage) -> tuple[str, str | None]:
    """The message body as text (plain preferred, HTML converted) and its source format."""
    body_part = msg.get_body(preferencelist=("plain", "html"))
    body, body_format = "", None
    if body_part is not None:
        try:
            content = body_part.get_content()
        except (LookupError, UnicodeDecodeError):
            content = body_part.get_payload(decode=True).decode("utf-8", "replace")
        if body_part.get_content_subtype() == "html":
            body, body_format = _html_to_text(content), "html→text"
        else:
            body, body_format = content.strip(), "plain"
    return body.replace("\r\n", "\n").replace("\r", "\n"), body_format


_MSG_ID_RE = re.compile(r"<[^<>\s]+>")
_REPLY_PREFIX_RE = re.compile(r"^\s*(re|ynt)\s*:", re.IGNORECASE)


def _thread_headers(original: EmailMessage) -> tuple[str | None, str | None]:
    """In-Reply-To and References for a reply to `original` (RFC 5322 section 3.6.4)."""
    parent_id = _MSG_ID_RE.search(_header(original, "Message-ID"))
    if not parent_id:
        return None, None
    ancestors = _MSG_ID_RE.findall(_header(original, "References"))
    if not ancestors:
        ancestors = _MSG_ID_RE.findall(_header(original, "In-Reply-To"))[:1]
    chain = list(dict.fromkeys([*ancestors, parent_id.group()]))
    return parent_id.group(), " ".join(chain)


def _addresses(*values: str | None) -> list[tuple[str, str]]:
    """(name, address) pairs from address header values, first occurrence of each address kept."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for name, addr in email.utils.getaddresses([v for v in values if v]):
        key = addr.strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append((name, addr.strip()))
    return out


def _format_addresses(pairs: list[tuple[str, str]]) -> str:
    out = []
    for name, addr in pairs:
        try:  # Address keeps Turkish names readable and quotes them only when needed
            out.append(str(Address(display_name=name, addr_spec=addr)))
        except (ValueError, IndexError, HeaderParseError):
            out.append(addr)
    return ", ".join(out)


def _quoted(original: EmailMessage) -> str:
    text, _ = _body_text(original)
    quoted = "\n".join(f"> {line}" if line else ">" for line in text.split("\n"))
    return f"On {_header(original, 'Date')}, {_header(original, 'From')} wrote:\n{quoted}"


def _date_key(iso: str | None) -> float:
    """Sort key for _summary dates; unparseable dates sort last."""
    try:
        parsed = datetime.fromisoformat(iso or "")
    except ValueError:
        return float("-inf")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _summary(uid: str, flags: list[str], size: str | None, header_bytes: bytes) -> dict[str, Any]:
    msg = email.message_from_bytes(header_bytes, policy=policy.default)
    return {
        "uid": uid,
        "date": _iso_date(_header(msg, "Date")),
        "from": _header(msg, "From"),
        "to": _header(msg, "To"),
        "cc": _header(msg, "Cc") or None,
        "subject": _header(msg, "Subject"),
        "unread": "\\Seen" not in flags,
        "flagged": "\\Flagged" in flags,
        "size": int(size) if size else None,
    }


def _safe_filename(name: str | None, fallback: str) -> str:
    cleaned = Path(name or "").name.strip().replace("\x00", "")
    cleaned = re.sub(r"[\\/:*?\"<>|\r\n\t]", "_", cleaned).lstrip(".")
    return cleaned[:150] or fallback


def _read_attachments(paths: list[str] | None, already: int = 0) -> list[dict[str, Any]]:
    """Load local files for attaching. `already` is the size of attachments kept from before."""
    files: list[tuple[Path, str]] = []
    total = already
    for raw in paths or []:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise MailError(f"Attachment not found (or not a file): {raw}")
        total += path.stat().st_size
        files.append((path, raw))
    if total > MAX_ATTACHMENT_BYTES:
        raise MailError(
            f"Attachments total {total / 1024 / 1024:.1f} MB; the limit is "
            f"{MAX_ATTACHMENT_BYTES // 1024 // 1024} MB."
        )
    out = []
    for path, _ in files:
        content_type, encoding = mimetypes.guess_type(path.name)
        if content_type is None or encoding is not None:  # e.g. .tar.gz is not a plain tar
            content_type = "application/octet-stream"
        data = path.read_bytes()
        out.append({
            # macOS hands out decomposed (NFD) names; mail clients expect composed ones.
            "filename": unicodedata.normalize("NFC", path.name),
            "content_type": content_type,
            "data": data,
            "size": len(data),
        })
    return out


def _add_attachments(msg: EmailMessage, files: list[dict[str, Any]]) -> None:
    for item in files:
        maintype, subtype = item["content_type"].split("/", 1)
        # EmailMessage writes non-ASCII names as RFC 2231 (filename*=utf-8''...).
        msg.add_attachment(item["data"], maintype=maintype, subtype=subtype, filename=item["filename"])


def _attachment_summary(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"filename": f["filename"], "size": f["size"], "content_type": f["content_type"]} for f in files]


def _old_draft_kept(uid: str, new_uid: str | None, exc: Exception) -> str:
    return (
        f"Saved the edited draft (uid {new_uid}) but could not remove the old one (uid {uid}): {exc}. "
        "Do not run update_draft again; remove the old one with delete_draft."
    )


# ------------------------------------------------------------------- client


class MailClient:
    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = Path(
            state_dir or os.getenv("ITU_MAIL_STATE_DIR", "~/.itu_mail_state")
        ).expanduser()
        self._lock = threading.Lock()
        self._contacts: tuple[float, list[dict[str, Any]], int] | None = None

    @contextmanager
    def connect(self, credentials: Credentials | None = None) -> Iterator[imaplib.IMAP4_SSL]:
        credentials = credentials or load_credentials()
        with self._lock:
            try:
                conn = imaplib.IMAP4_SSL(
                    IMAP_HOST,
                    IMAP_PORT,
                    ssl_context=ssl.create_default_context(),
                    timeout=DEFAULT_TIMEOUT,
                )
            except OSError as exc:
                raise MailError(f"Cannot reach {IMAP_HOST}: {exc}") from exc
            try:
                try:
                    conn.login(credentials.username, credentials.password)
                except imaplib.IMAP4.error as exc:
                    raise MailError(f"İTÜ mail login failed: {exc}") from exc
                yield conn
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass

    @contextmanager
    def folder(self, name: str, readonly: bool = True) -> Iterator[imaplib.IMAP4_SSL]:
        with self.connect() as conn:
            self._select(conn, name, readonly)
            yield conn

    @staticmethod
    def _select(conn: imaplib.IMAP4_SSL, name: str, readonly: bool = True) -> None:
        status, data = conn.select(_quote(encode_mutf7(name)), readonly=readonly)
        if status != "OK":
            raise MailError(f"Cannot open folder {name!r}: {data}")

    @staticmethod
    def _capabilities(conn: imaplib.IMAP4_SSL) -> set[str]:
        # imaplib keeps the pre-login list; MOVE/UIDPLUS are only advertised after login.
        _, caps = conn.capability()
        return set(caps[-1].decode().upper().split()) if caps and caps[-1] else set()

    # -------------------------------------------------------------- read

    def status(self) -> dict[str, Any]:
        credentials = load_credentials()
        with self.connect(credentials) as conn:
            _, data = conn.status("INBOX", "(MESSAGES UNSEEN)")
        counts = dict(re.findall(rb"(MESSAGES|UNSEEN) (\d+)", data[0]))
        return {
            "authenticated": True,
            "host": IMAP_HOST,
            "username": credentials.username,
            "password_source": credentials.source,
            "inbox_messages": int(counts.get(b"MESSAGES", 0)),
            "inbox_unread": int(counts.get(b"UNSEEN", 0)),
        }

    def list_folders(self, include_counts: bool = False) -> list[dict[str, Any]]:
        with self.connect() as conn:
            _, data = conn.list()
            folders = [f for f in (_parse_list_line(item) for item in data) if f]
            for folder in folders:
                folder.pop("delimiter", None)
            if include_counts:
                for folder in folders:
                    if "\\Noselect" in folder["flags"]:
                        continue
                    status, info = conn.status(
                        _quote(encode_mutf7(folder["name"])), "(MESSAGES UNSEEN)"
                    )
                    if status == "OK":
                        counts = dict(re.findall(rb"(MESSAGES|UNSEEN) (\d+)", info[0]))
                        folder["messages"] = int(counts.get(b"MESSAGES", 0))
                        folder["unread"] = int(counts.get(b"UNSEEN", 0))
        return folders

    def _fetch_summaries(self, conn: imaplib.IMAP4_SSL, uids: list[str]) -> list[dict[str, Any]]:
        if not uids:
            return []
        _, data = conn.uid(
            "FETCH",
            ",".join(uids),
            f"(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])",
        )
        by_uid = {}
        for meta, literal in _group_fetch(data):
            uid = _meta_value(meta, b"UID")
            if uid:
                by_uid[uid] = _summary(uid, _meta_flags(meta), _meta_value(meta, b"RFC822.SIZE"), literal)
        return [by_uid[uid] for uid in uids if uid in by_uid]

    def _search_uids(self, conn: imaplib.IMAP4_SSL, criteria: list[str], literal: str | None) -> list[str]:
        args = ["CHARSET", "UTF-8", *criteria] if literal is not None else criteria
        if literal is not None:
            conn.literal = literal.encode("utf-8")
        status, data = conn.uid("SEARCH", *args)
        if status != "OK":
            raise MailError(f"Search failed: {data}")
        return data[0].decode().split() if data and data[0] else []

    def list_messages(
        self, folder: str = "INBOX", limit: int = 20, offset: int = 0, unread_only: bool = False
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 100))
        offset = max(0, offset)
        with self.folder(folder) as conn:
            uids = self._search_uids(conn, ["UNSEEN" if unread_only else "ALL"], None)
            uids.sort(key=int, reverse=True)
            page = uids[offset : offset + limit]
            messages = self._fetch_summaries(conn, page)
        return {"folder": folder, "total": len(uids), "offset": offset, "messages": messages}

    def search(
        self,
        folder: str = "INBOX",
        text: str | None = None,
        from_: str | list[str] | None = None,
        to: str | list[str] | None = None,
        subject: str | None = None,
        since: str | None = None,
        before: str | None = None,
        unread_only: bool = False,
        limit: int = 20,
        *,
        larger_than: str | int | None = None,
        smaller_than: str | int | None = None,
        has_attachment: bool | None = None,
        attachment_name: str | None = None,
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 100))
        base: list[str] = []
        if unread_only:
            base.append("UNSEEN")
        if since:
            base += ["SINCE", _imap_date(since)]
        if before:
            base += ["BEFORE", _imap_date(before)]
        if larger_than is not None:
            base += ["LARGER", str(_parse_size(larger_than))]
        if smaller_than is not None:
            base += ["SMALLER", str(_parse_size(smaller_than))]

        senders, recipients = _as_list(from_) or [None], _as_list(to) or [None]
        if len(senders) * len(recipients) > MAX_SEARCH_ALTERNATIVES:
            raise MailError(
                f"Too many from/to alternatives ({len(senders)} x {len(recipients)}); "
                f"keep it to {MAX_SEARCH_ALTERNATIVES} combinations or fewer."
            )
        # Several senders or recipients mean OR: one search each, hits merged. Separate
        # searches (not IMAP OR) keep the one-Turkish-literal-per-command rule workable.
        searches: list[tuple[list[str], str | None]] = []
        also_searched: list[str] = []
        for sender in senders:
            for recipient in recipients:
                more, variant = self._field_searches(base, text, sender, recipient, subject)
                searches += more
                if variant and variant not in also_searched:
                    also_searched.append(variant)

        attachment_name = (attachment_name or "").strip() or None
        if attachment_name and has_attachment is False:
            raise MailError("attachment_name needs mail with attachments; drop has_attachment=false.")
        attachments = (True if attachment_name else has_attachment, attachment_name)
        if attachments == (None, None):
            attachments = None

        if folder == "*":
            result = self._search_all_folders(searches, limit, attachments)
        else:
            with self.folder(folder) as conn:
                uids = self._union_search(conn, searches)
                scanned = None
                if attachments:
                    uids, scanned = self._filter_attachments(conn, uids, *attachments)
                messages = self._fetch_summaries(conn, uids[:limit])
            result = {"folder": folder, "total_matches": len(uids), "messages": messages}
            if scanned:
                result["attachment_scan"] = scanned
        if also_searched:
            result["also_searched"] = also_searched[0] if len(also_searched) == 1 else also_searched
        return result

    @staticmethod
    def _field_searches(
        base: list[str], text: str | None, from_: str | None, to: str | None, subject: str | None
    ) -> tuple[list[tuple[list[str], str | None]], str | None]:
        """The SEARCH commands for one set of text fields, plus the ASCII spelling tried."""
        criteria = list(base)
        # imaplib sends at most one literal, and only at the end of the command,
        # so the single non-ASCII value (common with Turkish text) goes last.
        literal: str | None = None
        text_fields = [("TEXT", text), ("FROM", from_), ("TO", to), ("SUBJECT", subject)]
        for key, value in text_fields:
            if not value:
                continue
            if value.isascii():
                criteria += [key, _quote(value)]
            elif literal is None:
                literal_key, literal = key, value
            else:
                raise MailError(
                    "Only one search field may contain non-ASCII (e.g. Turkish) characters; "
                    "narrow the others to ASCII or search in two steps."
                )
        ascii_variant: str | None = None
        if literal is not None:
            # Also look for the ASCII spelling (Öğretmen -> Ogretmen) and merge the hits.
            ascii_variant = turkish_to_ascii(literal)
            if ascii_variant == literal:
                ascii_variant = None
            criteria.append(literal_key)
        elif any(value for _, value in text_fields):
            criteria = ["CHARSET", "UTF-8", *criteria]
        if not criteria:
            criteria = ["ALL"]
        searches = [(criteria, literal)]
        if ascii_variant is not None:
            base_criteria = criteria[:-1]  # still starts with CHARSET UTF-8, which is harmless
            if ascii_variant.isascii():
                searches.append(([*base_criteria, literal_key, _quote(ascii_variant)], None))
            else:  # other non-ASCII letters remain (e.g. "é"): still needs a literal
                searches.append(([*base_criteria, literal_key], ascii_variant))
        return searches, ascii_variant

    def _filter_attachments(
        self, conn: imaplib.IMAP4_SSL, uids: list[str], wanted: bool, name: str | None
    ) -> tuple[list[str], dict[str, int] | None]:
        """Keep the uids (newest first) whose attachments match. Reads BODYSTRUCTURE of at
        most ATTACHMENT_SCAN_LIMIT of them; the second value reports a cut-off scan."""
        scan = uids[:ATTACHMENT_SCAN_LIMIT]
        needle = fold_for_match(name) if name else None
        kept: list[str] = []
        for start in range(0, len(scan), ATTACHMENT_FETCH_BATCH):
            batch = scan[start : start + ATTACHMENT_FETCH_BATCH]
            status, data = conn.uid("FETCH", ",".join(batch), "(UID BODYSTRUCTURE)")
            if status != "OK":
                raise MailError(f"Could not read message structure: {data}")
            structures = _bodystructures(data)
            for uid in batch:
                names = _attachments_in(structures.get(uid))
                if needle is not None:
                    match = any(n and needle in fold_for_match(n) for n in names)
                else:
                    match = bool(names) == wanted
                if match:
                    kept.append(uid)
        cut = {"scanned": len(scan), "candidates": len(uids)} if len(uids) > len(scan) else None
        return kept, cut

    def _union_search(self, conn: imaplib.IMAP4_SSL, searches: list[tuple[list[str], str | None]]) -> list[str]:
        """UIDs matching any of the searches in the selected folder, newest first."""
        uids: set[str] = set()
        for criteria, literal in searches:
            uids.update(self._search_uids(conn, criteria, literal))
        return sorted(uids, key=int, reverse=True)

    def _search_all_folders(
        self,
        searches: list[tuple[list[str], str | None]],
        limit: int,
        attachments: tuple[bool | None, str | None] | None = None,
    ) -> dict[str, Any]:
        found: list[dict[str, Any]] = []
        per_folder: dict[str, int] = {}
        skipped: list[str] = []
        cut_scans: dict[str, dict[str, int]] = {}
        with self.connect() as conn:
            folders = [
                f["name"] for f in self._folder_index(conn).values()
                if not {"\\Noselect", "\\NonExistent"} & set(f["flags"])
            ]
            for name in folders:
                try:
                    self._select(conn, name)
                    uids = self._union_search(conn, searches)
                    if attachments and uids:
                        uids, cut = self._filter_attachments(conn, uids, *attachments)
                        if cut:
                            cut_scans[name] = cut
                except (MailError, imaplib.IMAP4.error):
                    skipped.append(name)
                    continue
                if not uids:
                    continue
                per_folder[name] = len(uids)
                # UIDs only order mail within one folder, so take each folder's newest
                # `limit` and order the merged list by date.
                for message in self._fetch_summaries(conn, uids[:limit]):
                    message["folder"] = name
                    found.append(message)
        found.sort(key=lambda m: _date_key(m["date"]), reverse=True)
        result: dict[str, Any] = {
            "folder": "*",
            "total_matches": sum(per_folder.values()),
            "matches_per_folder": per_folder,
            "messages": found[:limit],
        }
        if skipped:
            result["skipped_folders"] = skipped
        if cut_scans:
            result["attachment_scan"] = cut_scans
        return result

    def _fetch_message(self, conn: imaplib.IMAP4_SSL, uid: str) -> tuple[EmailMessage, list[str]]:
        if not uid.isdigit():
            raise MailError("uid must be numeric.")
        _, data = conn.uid("FETCH", uid, "(UID FLAGS BODY.PEEK[])")
        records = _group_fetch(data)
        if not records:
            raise MailError(f"No message with UID {uid} in this folder.")
        meta, raw = records[0]
        return email.message_from_bytes(raw, policy=policy.default), _meta_flags(meta)

    def get_message(self, uid: str, folder: str = "INBOX", max_chars: int = 20000) -> dict[str, Any]:
        with self.folder(folder) as conn:
            msg, flags = self._fetch_message(conn, uid)

        body, body_format = _body_text(msg)
        truncated = len(body) > max_chars

        return {
            "uid": uid,
            "folder": folder,
            "date": _iso_date(_header(msg, "Date")),
            "from": _header(msg, "From"),
            "to": _header(msg, "To"),
            "cc": _header(msg, "Cc") or None,
            "reply_to": _header(msg, "Reply-To") or None,
            "subject": _header(msg, "Subject"),
            "message_id": _header(msg, "Message-ID") or None,
            "unread": "\\Seen" not in flags,
            "body_format": body_format,
            "body": body[:max_chars],
            "truncated": truncated,
            "attachments": [
                {
                    "index": index,
                    "filename": part.get_filename(),
                    "content_type": part.get_content_type(),
                    "size": len(part.get_payload(decode=True) or b""),
                }
                for index, part in enumerate(msg.iter_attachments())
            ],
        }

    def download_attachment(self, uid: str, index: int, folder: str = "INBOX") -> dict[str, Any]:
        with self.folder(folder) as conn:
            msg, _ = self._fetch_message(conn, uid)
        attachments = list(msg.iter_attachments())
        if not 0 <= index < len(attachments):
            raise MailError(f"Message {uid} has {len(attachments)} attachment(s); index {index} is invalid.")
        part = attachments[index]
        payload = part.get_payload(decode=True) or b""

        # Always under the state dir: a mail cannot steer a write elsewhere on disk.
        target_dir = self.state_dir / "attachments" / uid
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        filename = _safe_filename(part.get_filename(), f"attachment-{index}")
        target = target_dir / filename
        stem, suffix, n = target.stem, target.suffix, 1
        while target.exists():
            target = target_dir / f"{stem} ({n}){suffix}"
            n += 1
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        return {"path": str(target), "content_type": part.get_content_type(), "size": len(payload)}

    # ------------------------------------------------------------- write

    def _folder_index(self, conn: imaplib.IMAP4_SSL) -> dict[str, dict[str, Any]]:
        _, data = conn.list()
        return {f["name"]: f for f in (_parse_list_line(item) for item in data) if f}

    def _special_folder(self, conn: imaplib.IMAP4_SSL, flag: str, fallback: str) -> str:
        return next((f["name"] for f in self._folder_index(conn).values() if flag in f["flags"]), fallback)

    def _drafts_folder(self, conn: imaplib.IMAP4_SSL) -> str:
        return self._special_folder(conn, "\\Drafts", "Drafts")

    def _append_draft(self, conn: imaplib.IMAP4_SSL, drafts: str, msg: EmailMessage) -> str | None:
        """APPEND msg to drafts; returns its uid when the server reports it (UIDPLUS).
        Raises _AppendUnconfirmed if the connection fails once the APPEND is under way."""
        try:
            status, data = conn.append(
                _quote(encode_mutf7(drafts)),
                "(\\Draft \\Seen)",
                imaplib.Time2Internaldate(time.time()),
                msg.as_bytes(),
            )
            if status != "OK":
                raise MailError(f"Could not save draft: {data}")
            match = re.search(rb"APPENDUID \d+ (\d+)", b" ".join(d for d in data if isinstance(d, bytes)))
            if match:
                return match.group(1).decode()
            # No UIDPLUS: look the draft up by its fresh Message-ID.
            status, _ = conn.select(_quote(encode_mutf7(drafts)), readonly=True)
            if status != "OK":
                return None
            uids = self._search_uids(conn, ["HEADER", "Message-ID", _quote(msg["Message-ID"])], None)
            return uids[-1] if uids else None
        except (OSError, imaplib.IMAP4.abort) as exc:
            raise _AppendUnconfirmed(str(exc)) from exc

    def _confirm_append(self, msg: EmailMessage, exc: _AppendUnconfirmed) -> tuple[str, str]:
        """After an APPEND without an answer, look in Drafts on a new connection: a server
        can store the draft and still time out. Returns (drafts folder, uid) if it is there;
        raises if it is not, or if Drafts cannot be checked."""
        try:
            with self.connect() as conn:
                drafts = self._drafts_folder(conn)
                self._select(conn, drafts)
                uids = self._search_uids(conn, ["HEADER", "Message-ID", _quote(msg["Message-ID"])], None)
        except (MailError, OSError, imaplib.IMAP4.error) as again:
            raise MailError(
                f"Saving the draft got no answer from the server ({exc}), and Drafts could not be "
                f"checked afterwards ({again}). It may have been saved anyway: look with list_drafts "
                "before saving it again."
            ) from again
        if not uids:
            raise MailError(f"Saving the draft failed ({exc}); it is not in {drafts!r}, so nothing was saved.")
        return drafts, uids[-1]

    def create_folder(self, name: str, parent: str | None = None) -> dict[str, Any]:
        name = name.strip()
        if not name:
            raise MailError("Folder name must not be empty.")
        with self.connect() as conn:
            folders = self._folder_index(conn)
            delimiter = next((f["delimiter"] for f in folders.values() if f["delimiter"]), "/")
            if parent:
                if parent not in folders:
                    raise MailError(f"Parent folder {parent!r} does not exist.")
                if delimiter in name:
                    raise MailError(f"With parent set, name must not contain {delimiter!r}.")
                full_name = f"{parent}{delimiter}{name}"
            else:
                full_name = name
            if full_name in folders:
                return {"folder": full_name, "created": False, "note": "Folder already exists."}
            mailbox = _quote(encode_mutf7(full_name))
            status, data = conn.create(mailbox)
            if status != "OK":
                raise MailError(f"Could not create folder {full_name!r}: {data}")
            conn.subscribe(mailbox)
        return {"folder": full_name, "created": True, "delimiter": delimiter}

    def _check_changeable(self, name: str, folders: dict[str, dict[str, Any]]) -> dict[str, Any]:
        folder = folders.get(name)
        if folder is None:
            raise MailError(f"Folder {name!r} does not exist.")
        special = [flag for flag in folder["flags"] if flag in SPECIAL_USE_FLAGS]
        if name.upper() == "INBOX" or special:
            raise MailError(f"{name!r} is a system folder ({', '.join(special) or 'INBOX'}); leave it as is.")
        return folder

    def delete_folder(self, name: str) -> dict[str, Any]:
        with self.connect() as conn:
            folders = self._folder_index(conn)
            folder = self._check_changeable(name, folders)
            delimiter = folder["delimiter"] or "."
            children = [f for f in folders if f.startswith(name + delimiter)]
            if children:
                raise MailError(f"{name!r} has subfolders ({', '.join(children)}); delete or move them first.")
            mailbox = _quote(encode_mutf7(name))
            status, data = conn.status(mailbox, "(MESSAGES)")
            if status != "OK":
                raise MailError(f"Cannot read folder {name!r}: {data}")
            count = int(dict(re.findall(rb"(MESSAGES) (\d+)", data[0])).get(b"MESSAGES", 0))
            if count:
                raise MailError(f"{name!r} still holds {count} message(s); only empty folders can be deleted.")
            conn.unsubscribe(mailbox)
            status, data = conn.delete(mailbox)
            if status != "OK":
                raise MailError(f"Could not delete folder {name!r}: {data}")
        return {"deleted": name}

    def rename_folder(self, name: str, new_name: str) -> dict[str, Any]:
        new_name = new_name.strip()
        if not new_name:
            raise MailError("New folder name must not be empty.")
        with self.connect() as conn:
            folders = self._folder_index(conn)
            self._check_changeable(name, folders)
            if new_name in folders:
                raise MailError(f"A folder named {new_name!r} already exists.")
            old_box, new_box = _quote(encode_mutf7(name)), _quote(encode_mutf7(new_name))
            status, data = conn.rename(old_box, new_box)
            if status != "OK":
                raise MailError(f"Could not rename {name!r} to {new_name!r}: {data}")
            conn.unsubscribe(old_box)
            conn.subscribe(new_box)
        return {"renamed": name, "to": new_name}

    def _copy_keys(self, conn: imaplib.IMAP4_SSL, uids: list[str]) -> dict[str, tuple[str, str, Any]]:
        """uid -> (Message-ID, size, internal date) in the selected folder. MOVE and COPY keep
        all three, so two messages with the same key are copies of one mail. Mail without a
        Message-ID is left out."""
        if not uids:
            return {}
        _, data = conn.uid(
            "FETCH", ",".join(uids), "(UID RFC822.SIZE INTERNALDATE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
        )
        keys = {}
        for meta, literal in _group_fetch(data):
            uid, size = _meta_value(meta, b"UID"), _meta_value(meta, b"RFC822.SIZE")
            when = re.search(rb'INTERNALDATE "([^"]+)"', meta)
            own = _MSG_ID_RE.search(_header(email.message_from_bytes(literal, policy=policy.default), "Message-ID"))
            if uid and size and when and own:
                keys[uid] = (own.group(), size, _internal_date(when.group(1).decode()))
        return keys

    def _copies_in(self, conn: imaplib.IMAP4_SSL, folder: str, keys: dict[str, tuple[str, str, Any]]) -> set:
        """Which of these copy keys are already in `folder` (left selected, read-only)."""
        self._select(conn, folder)
        ids = sorted({key[0] for key in keys.values()})
        hits: set[str] = set()
        for i in range(0, len(ids), THREAD_IDS_PER_SEARCH):
            chunk = ids[i : i + THREAD_IDS_PER_SEARCH]
            hits.update(self._search_uids(conn, _any_of([["HEADER", "Message-ID", _quote(m)] for m in chunk]), None))
        return set(self._copy_keys(conn, sorted(hits, key=int)).values())

    @staticmethod
    def _remove_uids(conn: imaplib.IMAP4_SSL, uid_set: str) -> tuple[str, Any]:
        # UID EXPUNGE (UIDPLUS) removes only these messages, never other \Deleted mail.
        status, data = conn.uid("STORE", uid_set, "+FLAGS.SILENT", "(\\Deleted)")
        if status == "OK":
            status, data = conn.uid("EXPUNGE", uid_set)
        return status, data

    def move_messages(self, uids: list[str], source: str, destination: str) -> dict[str, Any]:
        """Move mail between folders. Safe to repeat after a dropped connection: mail whose
        copy is already in the destination (from a move the server did but never confirmed)
        is not copied again; only its original is removed, which finishes that move."""
        if not uids or not all(uid.isdigit() for uid in uids):
            raise MailError("uids must be a non-empty list of numeric UIDs.")
        if source == destination:
            raise MailError("Source and destination folders are the same.")
        with self.connect() as conn:
            if destination not in self._folder_index(conn):
                raise MailError(f"Destination folder {destination!r} does not exist; create it first.")
            self._select(conn, source, readonly=False)
            present = set(self._search_uids(conn, ["UID", ",".join(uids)], None))
            found = [uid for uid in uids if uid in present]
            missing = [uid for uid in uids if uid not in present]
            keys = self._copy_keys(conn, found)
            done: list[str] = []
            if keys:
                copied = self._copies_in(conn, destination, keys)
                done = [uid for uid in found if keys.get(uid) in copied]
                self._select(conn, source, readonly=False)
            pending = [uid for uid in found if uid not in done]
            capabilities = self._capabilities(conn)
            left: list[str] = []
            if done:
                if "UIDPLUS" in capabilities:
                    status, data = self._remove_uids(conn, ",".join(done))
                    if status != "OK":
                        raise MailError(f"Already in {destination!r} but could not remove from {source!r}: {data}")
                else:
                    left = done  # no way to remove just these; never copy them a second time
            if pending:
                target = _quote(encode_mutf7(destination))
                uid_set = ",".join(pending)
                if "MOVE" in capabilities:
                    status, data = conn.uid("MOVE", uid_set, target)
                    if status != "OK":
                        raise MailError(f"Move failed: {data}")
                elif "UIDPLUS" in capabilities:
                    status, data = conn.uid("COPY", uid_set, target)
                    if status != "OK":
                        raise MailError(f"Copy failed: {data}")
                    status, data = self._remove_uids(conn, uid_set)
                    if status != "OK":
                        raise MailError(
                            f"Copied to {destination!r} but could not remove from {source!r}: {data}"
                        )
                else:
                    raise MailError("Server supports neither MOVE nor UIDPLUS; cannot move safely.")
        result: dict[str, Any] = {
            "from": source,
            "to": destination,
            "moved": [uid for uid in found if uid not in left],
            "not_found": missing,
        }
        if done:
            result["already_in_destination"] = done
        if left:
            result["left_in_source"] = left
            result["note"] = (
                f"A copy of these is already in {destination!r}; the server cannot remove only "
                f"them from {source!r}, so they were left there."
            )
        return result

    # ------------------------------------------------------------- trash

    def _trash_folder(self, conn: imaplib.IMAP4_SSL) -> str:
        folders = self._folder_index(conn)
        name = next((f["name"] for f in folders.values() if "\\Trash" in f["flags"]), None)
        if name is None:
            name = next((f for f in folders if f.casefold() == "trash"), None)
        if name is None:
            raise MailError("No Trash folder found on the server.")
        return name

    def _message_ids(self, conn: imaplib.IMAP4_SSL, uids: list[str]) -> dict[str, str]:
        """uid -> Message-ID in the selected folder (mail without one is left out)."""
        return {uid: own for uid, (own, _) in self._thread_links(conn, uids).items() if own}

    def _origins_path(self) -> Path:
        return self.state_dir / "trash_origins.json"

    def _load_origins(self) -> dict[str, str]:
        try:
            data = json.loads(self._origins_path().read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_origins(self, origins: dict[str, str]) -> None:
        if len(origins) > TRASH_ORIGINS_MAX:  # dicts keep insertion order: drop the oldest
            origins = dict(list(origins.items())[-TRASH_ORIGINS_MAX:])
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self._origins_path().with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(origins, handle, ensure_ascii=False)
        os.replace(tmp, self._origins_path())

    def trash_messages(self, uids: list[str], folder: str = "INBOX") -> dict[str, Any]:
        """Move mail to Trash (never deletes) and remember where it came from."""
        if not uids or not all(uid.isdigit() for uid in uids):
            raise MailError("uids must be a non-empty list of numeric UIDs.")
        with self.connect() as conn:
            trash = self._trash_folder(conn)
            if folder == trash:
                raise MailError(f"These messages are already in {trash!r}.")
            self._select(conn, folder)
            ids = self._message_ids(conn, uids)
        result = self.move_messages(uids, folder, trash)
        origins = self._load_origins()
        for uid in result["moved"]:
            if uid in ids:
                origins.pop(ids[uid], None)
                origins[ids[uid]] = folder
        self._save_origins(origins)
        return {
            "from": folder,
            "to": trash,
            "trashed": result["moved"],
            "not_found": result["not_found"],
            "note": "Moved to Trash, not deleted; untrash_message puts them back. Their uids in Trash are new.",
        }

    def untrash_messages(self, uids: list[str], destination: str | None = None) -> dict[str, Any]:
        """Move mail out of Trash, to where trash_message took it from (or `destination`)."""
        if not uids or not all(uid.isdigit() for uid in uids):
            raise MailError("uids must be a non-empty list of numeric UIDs.")
        with self.connect() as conn:
            trash = self._trash_folder(conn)
            self._select(conn, trash)
            present = set(self._search_uids(conn, ["UID", ",".join(uids)], None))
            ids = self._message_ids(conn, [u for u in uids if u in present])
        origins = self._load_origins()
        groups: dict[str, list[str]] = {}
        unknown: list[str] = []
        for uid in uids:
            if uid not in present:
                continue
            target = destination or origins.get(ids.get(uid, ""))
            if target:
                groups.setdefault(target, []).append(uid)
            else:
                unknown.append(uid)
        restored: dict[str, list[str]] = {}
        failed: dict[str, str] = {}
        for target, group in groups.items():
            try:
                moved = self.move_messages(group, trash, target)["moved"]
            except MailError as exc:
                failed[target] = str(exc)
                continue
            restored[target] = moved
            for uid in moved:
                origins.pop(ids.get(uid, ""), None)
        self._save_origins(origins)
        result: dict[str, Any] = {
            "restored": restored,
            "not_found": [u for u in uids if u not in present],
        }
        if unknown:
            result["unknown_origin"] = unknown
            result["note"] = (
                "Where these came from is not known (trashed elsewhere or without a Message-ID); "
                "pass destination to move them."
            )
        if failed:
            result["failed"] = failed
        return result

    def set_read(self, uids: list[str], read: bool = True, folder: str = "INBOX") -> dict[str, Any]:
        if not uids or not all(uid.isdigit() for uid in uids):
            raise MailError("uids must be a non-empty list of numeric UIDs.")
        with self.folder(folder, readonly=False) as conn:
            status, data = conn.uid("STORE", ",".join(uids), "+FLAGS" if read else "-FLAGS", "(\\Seen)")
        if status != "OK":
            raise MailError(f"Could not update flags: {data}")
        return {"folder": folder, "uids": uids, "read": read}

    def set_flagged(self, uids: list[str], flagged: bool = True, folder: str = "INBOX") -> dict[str, Any]:
        if not uids or not all(uid.isdigit() for uid in uids):
            raise MailError("uids must be a non-empty list of numeric UIDs.")
        with self.folder(folder, readonly=False) as conn:
            status, data = conn.uid("STORE", ",".join(uids), "+FLAGS" if flagged else "-FLAGS", "(\\Flagged)")
        if status != "OK":
            raise MailError(f"Could not update flags: {data}")
        return {"folder": folder, "uids": uids, "flagged": flagged}

    def save_draft(
        self,
        to: str | None,
        subject: str | None,
        body: str,
        cc: str | None = None,
        *,
        reply_to_uid: str | None = None,
        reply_folder: str = "INBOX",
        reply_all: bool = False,
        quote: bool = True,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Save a draft. With reply_to_uid it is a threaded reply to that message: to and
        subject default to the sender and "Re: <subject>", reply_all copies the other
        recipients into Cc, and quote appends the original text. attachments are local
        file paths."""
        files = _read_attachments(attachments)  # fail before touching the server
        credentials = load_credentials()
        sender = credentials.username if "@" in credentials.username else f"{credentials.username}@itu.edu.tr"
        in_reply_to = references = None

        if reply_to_uid is not None:
            with self.folder(reply_folder) as conn:
                original, _ = self._fetch_message(conn, reply_to_uid)
            in_reply_to, references = _thread_headers(original)
            if to:
                to_pairs = _addresses(to)
            else:
                # Replying to my own mail (e.g. from Sent) goes to its recipients, as webmail does.
                author = _addresses(_header(original, "Reply-To") or _header(original, "From"))
                to_pairs = [p for p in author if p[1].lower() != sender.lower()]
                to_pairs = to_pairs or _addresses(_header(original, "To"))
            cc_pairs = _addresses(cc)
            if reply_all:
                taken = {sender.lower(), *(addr.lower() for _, addr in to_pairs + cc_pairs)}
                cc_pairs += [
                    pair
                    for pair in _addresses(_header(original, "To"), _header(original, "Cc"))
                    if pair[1].lower() not in taken
                ]
            if not subject:
                original_subject = _header(original, "Subject")
                subject = original_subject if _REPLY_PREFIX_RE.match(original_subject) else f"Re: {original_subject}"
            if quote:
                body = f"{body.rstrip()}\n\n{_quoted(original)}\n"
            to, cc = _format_addresses(to_pairs), _format_addresses(cc_pairs) or None
            if not to:
                raise MailError(f"Could not tell who message {reply_to_uid} came from; pass `to`.")
        elif not to or not subject:
            raise MailError("to and subject are required unless reply_to_uid is given.")

        msg = EmailMessage()
        msg["From"] = sender
        msg["To"] = to
        if cc:
            msg["Cc"] = cc
        msg["Subject"] = subject
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg["Message-ID"] = email.utils.make_msgid(domain="itu.edu.tr")
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = references
        msg.set_content(body)
        _add_attachments(msg, files)

        recovered = False
        try:
            with self.connect() as conn:
                drafts = self._drafts_folder(conn)
                uid = self._append_draft(conn, drafts, msg)
        except _AppendUnconfirmed as exc:
            drafts, uid = self._confirm_append(msg, exc)
            recovered = True
        result = {"saved_to": drafts, "uid": uid, "to": to, "cc": cc, "subject": subject}
        if recovered:
            result["recovered"] = "The server's answer was lost, but the draft is in Drafts (saved once)."
        if files:
            result["attachments"] = _attachment_summary(files)
        if reply_to_uid is not None:
            result["in_reply_to"] = in_reply_to
            if not in_reply_to:
                result["warning"] = "The original has no Message-ID, so the draft is not threaded."
        result["note"] = "Not sent. Review and send it from webmail."
        return result

    # ------------------------------------------------------------ drafts

    def _open_drafts(self, conn: imaplib.IMAP4_SSL, folder: str | None = None) -> str:
        """Select the Drafts folder read-write; refuse any other folder."""
        drafts = self._drafts_folder(conn)
        if folder is not None and folder != drafts:
            raise MailError(f"Only drafts can be changed; {folder!r} is not the Drafts folder ({drafts!r}).")
        self._select(conn, drafts, readonly=False)
        return drafts

    def _expunge_uid(self, conn: imaplib.IMAP4_SSL, uid: str) -> None:
        if "UIDPLUS" not in self._capabilities(conn):
            raise MailError("Server does not support UIDPLUS; cannot delete a single message safely.")
        status, data = self._remove_uids(conn, uid)
        if status != "OK":
            raise MailError(f"Could not delete message {uid}: {data}")

    def delete_draft(self, uid: str, folder: str | None = None) -> dict[str, Any]:
        with self.connect() as conn:
            drafts = self._open_drafts(conn, folder)
            msg, _ = self._fetch_message(conn, uid)
            self._expunge_uid(conn, uid)
        return {"deleted": uid, "folder": drafts, "subject": _header(msg, "Subject")}

    def update_draft(
        self,
        uid: str,
        to: str | None = None,
        cc: str | None = None,
        subject: str | None = None,
        body: str | None = None,
        add_attachments: list[str] | None = None,
        remove_attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Replace a draft with an edited copy. Fields left as None keep their old value
        (cc="" clears Cc); attachments are kept unless named in remove_attachments."""
        with self.connect() as conn:
            drafts = self._open_drafts(conn)
            old, _ = self._fetch_message(conn, uid)

            kept = list(old.iter_attachments())
            names = [unicodedata.normalize("NFC", part.get_filename() or "") for part in kept]
            for name in remove_attachments or []:
                wanted = unicodedata.normalize("NFC", name)
                if wanted not in names:
                    raise MailError(f"Draft {uid} has no attachment {name!r}; it has {names or 'none'}.")
                index = names.index(wanted)
                del kept[index], names[index]
            kept_size = sum(len(part.get_payload(decode=True) or b"") for part in kept)
            files = _read_attachments(add_attachments, already=kept_size)

            msg = EmailMessage()
            msg["From"] = _header(old, "From")
            new_to = to if to is not None else _header(old, "To")
            new_cc = cc if cc is not None else _header(old, "Cc")
            new_subject = subject if subject is not None else _header(old, "Subject")
            if new_to:
                msg["To"] = new_to
            if new_cc:
                msg["Cc"] = new_cc
            msg["Subject"] = new_subject
            msg["Date"] = email.utils.formatdate(localtime=True)
            msg["Message-ID"] = email.utils.make_msgid(domain="itu.edu.tr")
            for name in ("In-Reply-To", "References"):
                if _header(old, name):
                    msg[name] = _header(old, name)

            if body is not None:
                msg.set_content(body)
            else:
                plain, html = old.get_body(("plain",)), old.get_body(("html",))
                if plain is not None:
                    msg.set_content(plain.get_content())
                    if html is not None:
                        msg.add_alternative(html.get_content(), subtype="html")
                elif html is not None:
                    msg.set_content(html.get_content(), subtype="html")
                else:
                    msg.set_content("")
            if kept:
                msg.make_mixed()
                for part in kept:  # attached as they were: same bytes, type and name
                    msg.attach(part)
            _add_attachments(msg, files)

            # New copy first, so a failure never leaves the user without the draft.
            try:
                new_uid, lost = self._append_draft(conn, drafts, msg), None
            except _AppendUnconfirmed as exc:
                new_uid, lost = None, exc
            if lost is None:
                try:
                    self._select(conn, drafts, readonly=False)
                    self._expunge_uid(conn, uid)
                except (MailError, OSError, imaplib.IMAP4.error) as exc:
                    raise MailError(_old_draft_kept(uid, new_uid, exc)) from exc
        if lost is not None:
            # The edited copy may be stored even though the answer was lost: never save it twice.
            drafts, new_uid = self._confirm_append(msg, lost)
            try:
                with self.connect() as conn:
                    self._select(conn, drafts, readonly=False)
                    self._expunge_uid(conn, uid)
            except (MailError, OSError, imaplib.IMAP4.error) as exc:
                raise MailError(_old_draft_kept(uid, new_uid, exc)) from exc

        attachments = [
            {"filename": name, "size": len(part.get_payload(decode=True) or b""), "content_type": part.get_content_type()}
            for name, part in zip(names, kept)
        ] + _attachment_summary(files)
        return {
            "uid": new_uid,
            "replaced_uid": uid,
            "folder": drafts,
            "to": new_to,
            "cc": new_cc or None,
            "subject": new_subject,
            "in_reply_to": _header(old, "In-Reply-To") or None,
            "attachments": attachments,
            "note": "Not sent. Review and send it from webmail.",
        }

    # ---------------------------------------------------------- contacts

    def _contact_index(self, refresh: bool = False) -> tuple[list[dict[str, Any]], int]:
        """Everyone in the From/To/Cc of recent INBOX and Sent mail, most frequent first.
        Cached for the life of the process (CONTACT_CACHE_SECONDS)."""
        if self._contacts and not refresh and time.time() - self._contacts[0] < CONTACT_CACHE_SECONDS:
            return self._contacts[1], self._contacts[2]
        credentials = load_credentials()
        own = (credentials.username if "@" in credentials.username else f"{credentials.username}@itu.edu.tr").lower()
        counts: Counter[str] = Counter()
        names: dict[str, Counter[str]] = {}
        spelled: dict[str, str] = {}
        scanned = 0
        with self.connect() as conn:
            sent = self._special_folder(conn, "\\Sent", "Sent")
            for folder in dict.fromkeys(["INBOX", sent]):
                try:
                    self._select(conn, folder)
                except MailError:
                    continue
                uids = sorted(self._search_uids(conn, ["ALL"], None), key=int)[-CONTACT_SCAN_LIMIT:]
                for start in range(0, len(uids), 500):
                    _, data = conn.uid(
                        "FETCH", ",".join(uids[start : start + 500]), "(UID BODY.PEEK[HEADER.FIELDS (FROM TO CC)])"
                    )
                    for _, literal in _group_fetch(data):
                        scanned += 1
                        msg = email.message_from_bytes(literal, policy=policy.default)
                        pairs = _addresses(_header(msg, "From"), _header(msg, "To"), _header(msg, "Cc"))
                        for name, addr in pairs:
                            key = addr.lower()
                            if "@" not in key or key == own:
                                continue
                            counts[key] += 1
                            spelled.setdefault(key, addr)
                            name = name.strip().strip("'\"").strip()
                            if name and name.lower() != key:
                                names.setdefault(key, Counter())[name] += 1
        contacts = []
        for key, count in counts.most_common():
            name = names[key].most_common(1)[0][0] if key in names else ""
            contacts.append({"name": name, "address": spelled[key], "count": count})
        self._contacts = (time.time(), contacts, scanned)
        return contacts, scanned

    def lookup_contact(self, name: str, limit: int = 10, refresh: bool = False) -> dict[str, Any]:
        terms = fold_for_match(name).split()
        if not terms:
            raise MailError("Give part of a name or address to look up.")
        limit = max(1, min(limit, 50))
        contacts, scanned = self._contact_index(refresh)
        matches = []
        for contact in contacts:
            haystack = fold_for_match(f"{contact['name']} {contact['address']}")
            if all(term in haystack for term in terms):
                matches.append({**contact, "contact": _format_addresses([(contact["name"], contact["address"])])})
        return {"query": name, "matches": matches[:limit], "total_matches": len(matches), "messages_scanned": scanned}

    # ------------------------------------------------------------ threads

    def list_drafts(self, limit: int = 20, resolve_replies: bool = True) -> dict[str, Any]:
        """Drafts newest first, with recipients, attachments and the mail each one answers."""
        limit = max(1, min(limit, 50))
        with self.connect() as conn:
            drafts = self._drafts_folder(conn)
            self._select(conn, drafts)
            uids = sorted(self._search_uids(conn, ["ALL"], None), key=int, reverse=True)
            page = uids[:limit]
            items: list[dict[str, Any]] = []
            if page:
                _, data = conn.uid(
                    "FETCH", ",".join(page),
                    "(UID BODY.PEEK[HEADER.FIELDS (TO CC SUBJECT DATE IN-REPLY-TO)])",
                )
                headers = {
                    uid: email.message_from_bytes(literal, policy=policy.default)
                    for meta, literal in _group_fetch(data)
                    if (uid := _meta_value(meta, b"UID"))
                }
                _, data = conn.uid("FETCH", ",".join(page), "(UID BODYSTRUCTURE)")
                structures = _bodystructures(data)
                for uid in page:
                    msg = headers.get(uid)
                    if msg is None:
                        continue
                    parent = _MSG_ID_RE.search(_header(msg, "In-Reply-To"))
                    in_reply_to = parent.group() if parent else None
                    items.append({
                        "uid": uid,
                        "date": _iso_date(_header(msg, "Date")),
                        "to": _header(msg, "To") or None,
                        "cc": _header(msg, "Cc") or None,
                        "subject": _header(msg, "Subject"),
                        "attachments": [n or "(unnamed)" for n in _attachments_in(structures.get(uid))],
                        "in_reply_to": in_reply_to,
                    })
            wanted = {d["in_reply_to"] for d in items if d["in_reply_to"]}
            originals: dict[str, dict[str, Any]] = {}
            if resolve_replies and wanted:
                originals = self._find_by_message_id(conn, sorted(wanted), skip={drafts})
        for draft in items:
            message_id = draft.pop("in_reply_to")
            if message_id is None:
                draft["reply_to"] = None
            elif message_id in originals:
                draft["reply_to"] = originals[message_id]
            elif not resolve_replies:
                draft["reply_to"] = {"message_id": message_id}
            else:
                draft["reply_to"] = {"message_id": message_id, "found": False}
        return {"folder": drafts, "total": len(uids), "drafts": items}

    def _find_by_message_id(
        self, conn: imaplib.IMAP4_SSL, message_ids: list[str], skip: set[str]
    ) -> dict[str, dict[str, Any]]:
        """Message-ID -> {folder, uid, from, date, subject} of the first copy found."""
        found: dict[str, dict[str, Any]] = {}
        for name in self._conversation_folders(conn):
            pending = [m for m in message_ids if m not in found]
            if not pending:
                break
            if name in skip:
                continue
            try:
                self._select(conn, name)
            except MailError:
                continue
            uids: set[str] = set()
            for i in range(0, len(pending), THREAD_IDS_PER_SEARCH):
                chunk = pending[i : i + THREAD_IDS_PER_SEARCH]
                uids.update(self._search_uids(conn, _any_of([["HEADER", "Message-ID", _quote(m)] for m in chunk]), None))
            if not uids:
                continue
            ids = {u: own for u, (own, _) in self._thread_links(conn, sorted(uids, key=int)).items()}
            for summary in self._fetch_summaries(conn, sorted(uids, key=int)):
                own = ids.get(summary["uid"])
                if own in pending and own not in found:
                    found[own] = {
                        "folder": name,
                        "uid": summary["uid"],
                        "from": summary["from"],
                        "date": summary["date"],
                        "subject": summary["subject"],
                    }
        return found

    def _thread_links(self, conn: imaplib.IMAP4_SSL, uids: list[str]) -> dict[str, tuple[str | None, set[str]]]:
        """uid -> (its Message-ID, Message-IDs it points to) in the selected folder."""
        if not uids:
            return {}
        _, data = conn.uid("FETCH", ",".join(uids), "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID IN-REPLY-TO REFERENCES)])")
        links = {}
        for meta, literal in _group_fetch(data):
            uid = _meta_value(meta, b"UID")
            if not uid:
                continue
            msg = email.message_from_bytes(literal, policy=policy.default)
            own = _MSG_ID_RE.search(_header(msg, "Message-ID"))
            related = set(_MSG_ID_RE.findall(_header(msg, "References")))
            related.update(_MSG_ID_RE.findall(_header(msg, "In-Reply-To")))
            links[uid] = (own.group() if own else None, related)
        return links

    def _conversation_folders(self, conn: imaplib.IMAP4_SSL) -> list[str]:
        """Selectable folders that hold real mail: everything except Trash and Junk."""
        return [
            f["name"] for f in self._folder_index(conn).values()
            if not NON_MAIL_FLAGS & set(f["flags"]) and f["name"].casefold() not in NON_MAIL_NAMES
        ]

    def get_thread(self, uid: str, folder: str = "INBOX") -> dict[str, Any]:
        if not uid.isdigit():
            raise MailError("uid must be numeric.")
        with self.connect() as conn:
            others = self._conversation_folders(conn)
            preferred = ["INBOX", self._special_folder(conn, "\\Sent", "Sent"), self._drafts_folder(conn)]
            # The starting folder is always searched, even if it is Trash or Junk.
            folders = list(dict.fromkeys([folder, *(f for f in preferred if f in others), *others]))
            self._select(conn, folder)
            start = self._thread_links(conn, [uid])
            if uid not in start:
                raise MailError(f"No message with UID {uid} in {folder!r}.")
            own, related = start[uid]
            ids = ({own} if own else set()) | related
            found: dict[str, set[str]] = {name: set() for name in folders}
            found[folder].add(uid)
            skipped: list[str] = []

            # Anything whose Message-ID, In-Reply-To or References names a known id is in the
            # thread; its own links can reveal more ids (e.g. a reply that only cites its parent).
            searched: set[str] = set()
            for _ in range(THREAD_MAX_ROUNDS):
                pending = sorted(ids - searched)
                if not pending or len(searched) >= THREAD_MAX_IDS:
                    break
                searched.update(pending)
                for name in folders:
                    if name in skipped:
                        continue
                    try:
                        self._select(conn, name)
                    except MailError:
                        skipped.append(name)
                        continue
                    hits: set[str] = set()
                    for i in range(0, len(pending), THREAD_IDS_PER_SEARCH):
                        alternatives = []
                        for message_id in pending[i : i + THREAD_IDS_PER_SEARCH]:
                            q = _quote(message_id)
                            alternatives += [
                                ["HEADER", "Message-ID", q], ["HEADER", "In-Reply-To", q], ["HEADER", "References", q],
                            ]
                        hits.update(self._search_uids(conn, _any_of(alternatives), None))
                    new = sorted(hits - found[name], key=int)
                    found[name].update(new)
                    for linked_id, linked in self._thread_links(conn, new).values():
                        ids |= linked | ({linked_id} if linked_id else set())

            messages = []
            for name, uids in found.items():
                if not uids:
                    continue
                self._select(conn, name)
                for summary in self._fetch_summaries(conn, sorted(uids, key=int)):
                    messages.append({
                        "uid": summary["uid"],
                        "folder": name,
                        "from": summary["from"],
                        "date": summary["date"],
                        "subject": summary["subject"],
                    })
        messages.sort(key=lambda m: _date_key(m["date"]))
        result: dict[str, Any] = {"uid": uid, "folder": folder, "count": len(messages), "messages": messages}
        if skipped:
            result["skipped_folders"] = skipped
        if not ids:
            result["note"] = "This message has no Message-ID or reply headers, so no thread could be followed."
        return result
