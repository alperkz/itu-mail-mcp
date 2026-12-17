"""Offline tests: a fake IMAP connection stands in for imap.itu.edu.tr."""

from contextlib import contextmanager
from email import policy
from email.message import EmailMessage

import pytest

from itu_mail_mcp import imap_client
from itu_mail_mcp.imap_client import MailClient, MailError, decode_mutf7, encode_mutf7


def _raw_message() -> bytes:
    msg = EmailMessage()
    msg["From"] = "Öğrenci İşleri <registrar@example.edu>"
    msg["To"] = "student@example.edu"
    msg["Subject"] = "Ders kaydı hakkında"
    msg["Date"] = "Wed, 29 Oct 2026 10:00:00 +0300"
    msg.set_content("Düz metin\ngövde")
    msg.add_alternative("<html><body><p>HTML <b>gövde</b></p><script>x()</script></body></html>", subtype="html")
    msg.add_attachment(b"%PDF-1.4 test", maintype="application", subtype="pdf", filename="../../evil/program.pdf")
    # Real servers send CRLF and fold long headers onto a continuation line.
    return b"Message-ID:\r\n <abc@example.edu>\r\n" + msg.as_bytes(policy=policy.SMTP)


class FakeConn:
    def __init__(self) -> None:
        self.literal = None
        self.calls = []
        self.raw = _raw_message()
        self.header = b"From: =?utf-8?q?=C3=96=C4=9Frenci?= <registrar@example.edu>\r\nSubject: Merhaba\r\nDate: Wed, 29 Oct 2026 10:00:00 +0300\r\n\r\n"

    def uid(self, command, *args):
        self.calls.append((command, args, self.literal))
        self.literal = None
        if command == "SEARCH":
            return "OK", [b"3 12 7"]
        if command == "FETCH" and "BODY.PEEK[]" in args[1]:
            return "OK", [(b"1 (UID 12 FLAGS (\\Seen) BODY[] {%d}" % len(self.raw), self.raw), b")"]
        if command == "FETCH":
            return "OK", [
                (b"1 (UID 12 RFC822.SIZE 900 BODY[HEADER.FIELDS (FROM)] {10}", self.header),
                b" FLAGS (\\Flagged))",
                (b"2 (UID 7 FLAGS () RFC822.SIZE 100 BODY[HEADER.FIELDS (FROM)] {10}", self.header),
                b")",
            ]
        return "OK", [None]

    capabilities = ("IMAP4REV1",)  # pre-login list, as imaplib keeps it

    def capability(self):
        return "OK", [b"IMAP4rev1 UIDPLUS MOVE"]

    def select(self, mailbox, readonly=True):
        self.calls.append(("SELECT", (mailbox, readonly), None))
        return "OK", [b"3"]

    def create(self, mailbox):
        self.calls.append(("CREATE", (mailbox,), None))
        return "OK", [b"done"]

    def subscribe(self, mailbox):
        self.calls.append(("SUBSCRIBE", (mailbox,), None))
        return "OK", [b"done"]

    def unsubscribe(self, mailbox):
        self.calls.append(("UNSUBSCRIBE", (mailbox,), None))
        return "OK", [b"done"]

    message_count = 0

    def status(self, mailbox, items):
        return "OK", [b"%s (MESSAGES %d)" % (mailbox.encode(), self.message_count)]

    def delete(self, mailbox):
        self.calls.append(("DELETE", (mailbox,), None))
        return "OK", [b"done"]

    def rename(self, old, new):
        self.calls.append(("RENAME", (old, new), None))
        return "OK", [b"done"]

    def append(self, mailbox, flags, date_time, message):
        self.calls.append(("APPEND", (mailbox, flags), None))
        self.appended = message
        return "OK", [b"done"]

    def list(self):
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Drafts) "/" Drafts',
            (b'(\\HasNoChildren) "/" {14}', b"&AMc-al&ATE-_ma"),
        ]


@pytest.fixture
def client(tmp_path, monkeypatch):
    conn = FakeConn()
    c = MailClient(state_dir=tmp_path)

    @contextmanager
    def fake_folder(name, readonly=True):
        yield conn

    monkeypatch.setattr(c, "folder", fake_folder)
    monkeypatch.setattr(c, "connect", lambda credentials=None: fake_folder("INBOX"))
    c.conn = conn
    return c


def test_mutf7_roundtrip():
    for name in ["INBOX", "Gönderilmiş Öğeler", "A&B", "Çalışma/İş"]:
        assert decode_mutf7(encode_mutf7(name)) == name
    assert encode_mutf7("A&B") == "A&-B"


def test_list_folders(client):
    names = [f["name"] for f in client.list_folders()]
    assert names == ["INBOX", "Drafts", "Çalı_ma"]


def test_list_messages_newest_first_and_trailing_flags(client):
    result = client.list_messages(limit=2)
    assert result["total"] == 3
    assert [m["uid"] for m in result["messages"]] == ["12", "7"]
    first = result["messages"][0]
    assert first["flagged"] and first["unread"]
    assert first["from"].startswith("Öğrenci")


def test_search_turkish_goes_as_literal(client):
    client.search(subject="ödev", from_="hoca", since="2026-10-01")
    command, args, literal = client.conn.calls[0]
    assert args[:2] == ("CHARSET", "UTF-8")
    assert args[-1] == "SUBJECT" and literal == "ödev".encode()
    assert "01-Oct-2026" in args


def test_search_rejects_two_turkish_fields(client):
    with pytest.raises(MailError):
        client.search(subject="ödev", text="sınav")


def test_get_message_prefers_plain_and_lists_attachments(client):
    msg = client.get_message("12")
    assert msg["body"] == "Düz metin\ngövde" and msg["body_format"] == "plain"
    assert msg["message_id"] == "<abc@example.edu>"
    assert msg["unread"] is False
    assert msg["attachments"][0]["content_type"] == "application/pdf"


def test_download_attachment_stays_in_state_dir(client, tmp_path):
    first = client.download_attachment("12", 0)
    second = client.download_attachment("12", 0)
    assert first["path"].startswith(str(tmp_path / "attachments" / "12"))
    assert first["path"].endswith("program.pdf") and second["path"].endswith("program (1).pdf")
    import os, stat
    assert stat.S_IMODE(os.stat(first["path"]).st_mode) == 0o600


def test_html_to_text():
    assert imap_client._html_to_text("<p>a</p><script>bad()</script><p>b</p>") == "a\nb"


def test_create_subfolder_uses_server_delimiter(client):
    result = client.create_folder("Ödevler", parent="INBOX")
    assert result == {"folder": "INBOX/Ödevler", "created": True, "delimiter": "/"}
    assert client.conn.calls[0] == ("CREATE", ('"INBOX/&ANY-devler"',), None)


def test_create_existing_folder_is_noop(client):
    assert client.create_folder("Drafts")["created"] is False
    assert not client.conn.calls


def test_create_folder_rejects_unknown_parent(client):
    with pytest.raises(MailError):
        client.create_folder("X", parent="Yok")


def test_move_reports_missing_and_uses_uid_move(client):
    result = client.move_messages(["7", "12", "99"], "INBOX", "Drafts")
    assert result["moved"] == ["7", "12"]
    assert result["not_found"] == ["99"]
    move = [c for c in client.conn.calls if c[0] == "MOVE"]
    assert move[0][1] == ("7,12", '"Drafts"')


def test_move_requires_existing_destination(client):
    with pytest.raises(MailError):
        client.move_messages(["12"], "INBOX", "Yok")


def test_flag_and_unflag(client):
    assert client.set_flagged(["12"])["flagged"] is True
    client.set_flagged(["12"], flagged=False)
    stores = [c[1] for c in client.conn.calls if c[0] == "STORE"]
    assert stores == [("12", "+FLAGS", "(\\Flagged)"), ("12", "-FLAGS", "(\\Flagged)")]


def test_flag_rejects_bad_uids(client):
    with pytest.raises(MailError):
        client.set_flagged(["abc"])


def test_delete_empty_folder(client):
    assert client.delete_folder("Çalı_ma") == {"deleted": "Çalı_ma"}
    assert ("DELETE", ('"&AMc-al&ATE-_ma"',), None) in client.conn.calls


def test_delete_refuses_non_empty_folder(client):
    client.conn.message_count = 4
    with pytest.raises(MailError, match="4 message"):
        client.delete_folder("Çalı_ma")
    assert not [c for c in client.conn.calls if c[0] == "DELETE"]


def test_delete_and_rename_protect_system_folders(client):
    for name in ["INBOX", "Drafts"]:
        with pytest.raises(MailError):
            client.delete_folder(name)
        with pytest.raises(MailError):
            client.rename_folder(name, "X")


def test_rename_folder(client):
    assert client.rename_folder("Çalı_ma", "Arşiv.Çalışma") == {"renamed": "Çalı_ma", "to": "Arşiv.Çalışma"}
    with pytest.raises(MailError):
        client.rename_folder("Çalı_ma", "Drafts")


def test_list_messages_ignores_negative_offset(client):
    assert [m["uid"] for m in client.list_messages(limit=1, offset=-1)["messages"]] == ["12"]


def test_move_fallback_reports_failed_expunge(client, monkeypatch):
    monkeypatch.setattr(client.conn, "capability", lambda: ("OK", [b"IMAP4rev1 UIDPLUS"]))
    original = client.conn.uid

    def uid(command, *args):
        if command == "EXPUNGE":
            return "NO", [b"nope"]
        return original(command, *args)

    monkeypatch.setattr(client.conn, "uid", uid)
    with pytest.raises(MailError, match="could not remove"):
        client.move_messages(["12"], "INBOX", "Drafts")


def _original(**headers) -> bytes:
    msg = EmailMessage()
    msg["From"] = headers.get("From", "Ali Hoca <ali@itu.edu.tr>")
    msg["To"] = headers.get("To", "sekreter@itu.edu.tr, ogr123@itu.edu.tr")
    msg["Cc"] = "kulup@itu.edu.tr, Ayşe Hoca <ayse@itu.edu.tr>"
    msg["Subject"] = headers.get("Subject", "Kitap kulübü")
    msg["Date"] = "Thu, 03 Dec 2026 12:42:15 +0300"
    if headers.get("Message-ID", "<orig@itu.edu.tr>"):
        msg["Message-ID"] = headers.get("Message-ID", "<orig@itu.edu.tr>")
    msg["References"] = "<root@itu.edu.tr>"
    msg.set_content("Merhaba,\n\nDestek rica ediyoruz.")
    return msg.as_bytes(policy=policy.SMTP)


@pytest.fixture
def drafts(client, monkeypatch):
    monkeypatch.setattr(imap_client, "load_credentials", lambda: imap_client.Credentials("ogr123", "x", "env"))

    def saved():
        return imap_client.email.message_from_bytes(client.conn.appended, policy=policy.default)

    client.saved = saved
    return client


def test_save_draft_new_mail(drafts):
    result = drafts.save_draft("a@example.edu", "Konu", "Metin")
    msg = drafts.saved()
    assert ("APPEND", ('"Drafts"', "(\\Draft \\Seen)"), None) in drafts.conn.calls
    assert msg["To"] == "a@example.edu" and msg["Subject"] == "Konu"
    assert msg["In-Reply-To"] is None and "in_reply_to" not in result
    assert msg.get_content().strip() == "Metin"


def test_save_draft_needs_to_and_subject_for_new_mail(drafts):
    with pytest.raises(MailError, match="reply_to_uid"):
        drafts.save_draft(None, "Konu", "Metin")
    assert not [c for c in drafts.conn.calls if c[0] == "APPEND"]


def test_reply_is_threaded_and_quotes_original(drafts):
    drafts.conn.raw = _original()
    result = drafts.save_draft(None, None, "Teşekkürler, destek oluruz.", reply_to_uid="12")
    msg = drafts.saved()
    assert msg["In-Reply-To"] == "<orig@itu.edu.tr>"
    assert msg["References"] == "<root@itu.edu.tr> <orig@itu.edu.tr>"
    assert msg["Subject"] == "Re: Kitap kulübü"
    assert msg["To"] == "Ali Hoca <ali@itu.edu.tr>" and msg["Cc"] is None
    body = msg.get_content()
    assert body.startswith("Teşekkürler, destek oluruz.\n\nOn Thu, 03 Dec 2026 12:42:15 +0300, Ali Hoca")
    assert "> Merhaba,\n>\n> Destek rica ediyoruz." in body
    assert result["in_reply_to"] == "<orig@itu.edu.tr>"
    fetch = [c for c in drafts.conn.calls if c[0] == "FETCH"]
    assert "BODY.PEEK[]" in fetch[0][1][1]  # reading the original must not mark it read


def test_reply_all_copies_others_but_not_me(drafts):
    drafts.conn.raw = _original()
    drafts.save_draft(None, None, "Tamam", cc="bolum@itu.edu.tr", reply_to_uid="12", reply_all=True, quote=False)
    msg = drafts.saved()
    cc = [a.addr_spec for a in msg["Cc"].addresses]
    assert cc == ["bolum@itu.edu.tr", "sekreter@itu.edu.tr", "kulup@itu.edu.tr", "ayse@itu.edu.tr"]
    assert msg["Cc"].addresses[-1].display_name == "Ayşe Hoca"
    assert msg.get_content().strip() == "Tamam"


def test_reply_to_own_mail_goes_to_its_recipients_and_keeps_prefix(drafts):
    drafts.conn.raw = _original(**{"From": "ogr123@itu.edu.tr", "To": "hoca@itu.edu.tr", "Subject": "Ynt: Soru"})
    drafts.save_draft(None, None, "Ek bilgi", reply_to_uid="12", quote=False)
    msg = drafts.saved()
    assert msg["To"] == "hoca@itu.edu.tr" and msg["Subject"] == "Ynt: Soru"


def test_reply_without_message_id_warns(drafts):
    drafts.conn.raw = _original(**{"Message-ID": ""})
    result = drafts.save_draft(None, "Konu", "Metin", reply_to_uid="12")
    assert "warning" in result and drafts.saved()["In-Reply-To"] is None


def test_server_turns_connection_errors_into_error_dict():
    from itu_mail_mcp import server

    def boom():
        raise TimeoutError("timed out")

    assert "timed out" in server._run(boom)["error"]


# ------------------------------------------------------------ draft attachments


def test_save_draft_attaches_files_with_turkish_names(drafts, tmp_path, monkeypatch):
    import unicodedata

    monkeypatch.setenv("HOME", str(tmp_path))
    nfd_name = unicodedata.normalize("NFD", "Ödev raporu – Ayşe.pdf")  # as macOS stores it
    (tmp_path / nfd_name).write_bytes(b"%PDF-1.4 rapor")
    (tmp_path / "veri.bin").write_bytes(b"\x00\x01")
    result = drafts.save_draft("a@example.edu", "Rapor", "Ekte.", attachments=[f"~/{nfd_name}", str(tmp_path / "veri.bin")])
    msg = drafts.saved()
    parts = list(msg.iter_attachments())
    assert [p.get_filename() for p in parts] == ["Ödev raporu – Ayşe.pdf", "veri.bin"]
    assert [p.get_content_type() for p in parts] == ["application/pdf", "application/octet-stream"]
    assert parts[0].get_payload(decode=True) == b"%PDF-1.4 rapor"
    assert "filename*=utf-8''%C3%96dev" in drafts.conn.appended.decode().replace("\r\n ", " ").replace("*0*", "*")
    assert msg.get_body(("plain",)).get_content().strip() == "Ekte."
    assert result["attachments"] == [
        {"filename": "Ödev raporu – Ayşe.pdf", "size": 14, "content_type": "application/pdf"},
        {"filename": "veri.bin", "size": 2, "content_type": "application/octet-stream"},
    ]


def test_save_draft_rejects_missing_attachment(drafts, tmp_path):
    with pytest.raises(MailError, match="not found"):
        drafts.save_draft("a@example.edu", "Konu", "Metin", attachments=[str(tmp_path / "yok.pdf")])
    assert not [c for c in drafts.conn.calls if c[0] == "APPEND"]


def test_save_draft_rejects_attachments_over_limit(drafts, tmp_path, monkeypatch):
    monkeypatch.setattr(imap_client, "MAX_ATTACHMENT_BYTES", 10)
    (tmp_path / "a.txt").write_bytes(b"123456")
    (tmp_path / "b.txt").write_bytes(b"123456")
    with pytest.raises(MailError, match="limit"):
        drafts.save_draft("a@example.edu", "Konu", "Metin", attachments=[str(tmp_path / "a.txt"), str(tmp_path / "b.txt")])
    assert not [c for c in drafts.conn.calls if c[0] == "APPEND"]


# ------------------------------------------------- in-memory mailbox for drafts etc.

import email as _email
import re as _re
from email.policy import compat32
from email.utils import parsedate_to_datetime


def _unquote(value: str) -> str:
    if value.startswith('"') and value.endswith('"'):
        return value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return value


def _raw_params(header) -> str:
    """Header parameters as Dovecot puts them in BODYSTRUCTURE: raw, keys upper-cased."""
    pairs = []
    for piece in str(header or "").split(";")[1:]:
        key, _, value = piece.strip().partition("=")
        if key:
            pairs.append('"%s" "%s"' % (key.upper(), value.strip().strip('"')))
    return "(" + " ".join(pairs) + ")" if pairs else "NIL"


def _internaldate(raw) -> str:
    """INTERNALDATE as the fake server reports it: the Date header, so copies keep it."""
    try:
        when = parsedate_to_datetime(_email.message_from_bytes(raw, policy=compat32)["Date"])
    except (TypeError, ValueError):
        return "01-Jan-2026 00:00:00 +0000"
    return when.strftime("%d-%b-%Y %H:%M:%S %z")


def _in_uid_set(uid, spec, star):
    """IMAP sequence-set test: "3,7:9,12:*"; "*" is the highest uid, so "N:*" always
    includes it, even when it is below N (as on a real server)."""
    for piece in spec.split(","):
        bounds = [star if b == "*" else int(b) for b in piece.split(":")]
        if min(bounds) <= int(uid) <= max(bounds):
            return True
    return False


def _fake_bodystructure(part) -> str:
    if part.is_multipart():
        children = "".join(_fake_bodystructure(p) for p in part.get_payload())
        return '(%s "%s" %s NIL NIL NIL)' % (children, part.get_content_subtype().upper(), _raw_params(part["Content-Type"]))
    maintype, subtype = part.get_content_maintype().upper(), part.get_content_subtype().upper()
    payload = part.get_payload()
    fields = ['"%s"' % maintype, '"%s"' % subtype, _raw_params(part["Content-Type"]), "NIL", "NIL",
              '"%s"' % (part["Content-Transfer-Encoding"] or "7BIT").upper(), str(len(payload))]
    if maintype == "TEXT":
        fields.append(str(payload.count("\n")))
    fields.append("NIL")  # md5
    disposition = part["Content-Disposition"]
    fields.append('("%s" %s)' % (str(disposition).split(";")[0].strip().upper(), _raw_params(disposition))
                  if disposition else "NIL")
    fields += ["NIL", "NIL"]
    return "(" + " ".join(fields) + ")"


class FakeMailbox:
    """A tiny IMAP server: real messages in folders, with enough SEARCH, FETCH, STORE,
    EXPUNGE and APPEND for the client. Matching is a plain case-insensitive substring,
    like Dovecot without full-text search (so "Ogretmen" does not find "Öğretmen")."""

    def __init__(self, capabilities="IMAP4rev1 UIDPLUS MOVE", appenduid=True):
        self.boxes = {"INBOX": {}, "Sent": {}, "Drafts": {}, "Dersler": {}}
        self.specials = {"Sent": "\\Sent", "Drafts": "\\Drafts"}
        self.noselect = {"Dersler"}
        self.caps, self.appenduid = capabilities, appenduid
        self.next_uid = 1
        self.selected, self.readonly, self.literal = None, True, None
        self.calls = []

    def add(self, folder, raw, flags=()):
        self.boxes.setdefault(folder, {})
        uid = str(self.next_uid)
        self.next_uid += 1
        self.boxes[folder][uid] = [raw, set(flags)]
        return uid

    def message(self, folder, uid):
        return _email.message_from_bytes(self.boxes[folder][uid][0], policy=policy.default)

    # -- protocol
    def list(self):
        lines = []
        for name in self.boxes:
            flags = ["\\HasNoChildren"] + ([self.specials[name]] if name in self.specials else [])
            flags += ["\\Noselect"] if name in self.noselect else []
            lines.append(b'(%s) "." "%s"' % (" ".join(flags).encode(), encode_mutf7(name).encode()))
        return "OK", lines

    def capability(self):
        return "OK", [self.caps.encode()]

    def select(self, mailbox, readonly=True):
        name = decode_mutf7(_unquote(mailbox))
        self.calls.append(("SELECT", name, readonly))
        if name not in self.boxes or name in self.noselect:
            return "NO", [b"Mailbox doesn't exist"]
        self.selected, self.readonly = name, readonly
        return "OK", [str(len(self.boxes[name])).encode()]

    def append(self, mailbox, flags, date_time, message):
        name = decode_mutf7(_unquote(mailbox))
        uid = self.add(name, message, flags.strip("()").split())
        self.calls.append(("APPEND", name, uid))
        if self.appenduid:
            return "OK", [b"[APPENDUID 1 %s] Append completed." % uid.encode()]
        return "OK", [b"Append completed."]

    def uid(self, command, *args):
        literal, self.literal = self.literal, None
        self.calls.append((command, self.selected, args, literal))
        box = self.boxes[self.selected]
        if command == "SEARCH":
            self.star = max((int(u) for u in box), default=0)
            tokens = list(args)
            if tokens[:2] == ["CHARSET", "UTF-8"]:
                tokens = tokens[2:]
            preds = []
            while tokens:
                preds.append(self._criterion(tokens, literal))
            hits = [uid for uid, (raw, flags) in box.items() if all(p(raw, flags, uid) for p in preds)]
            return "OK", [" ".join(hits).encode()]
        if command == "FETCH":
            out = []
            for uid in args[0].split(","):
                if uid not in box:
                    continue
                raw, flags = box[uid]
                if "BODYSTRUCTURE" in args[1]:
                    structure = _fake_bodystructure(_email.message_from_bytes(raw, policy=compat32))
                    out.append(("%s (UID %s BODYSTRUCTURE %s)" % (len(out) + 1, uid, structure)).encode())
                    continue
                fields = _re.search(r"HEADER\.FIELDS \(([^)]*)\)", args[1])
                if fields:
                    names = set(fields.group(1).upper().split())
                    parsed = _email.message_from_bytes(raw, policy=compat32)
                    data = "".join(f"{k}: {v}\r\n" for k, v in parsed.items() if k.upper() in names).encode() + b"\r\n"
                else:
                    data = raw
                meta = b'1 (UID %s FLAGS (%s) RFC822.SIZE %d INTERNALDATE "%s" BODY[] {%d}' % (
                    uid.encode(), " ".join(sorted(flags)).encode(), len(raw), _internaldate(raw).encode(), len(data))
                out += [(meta, data), b")"]
            return "OK", out
        if command == "STORE":
            if self.readonly:
                return "NO", [b"read-only"]
            for uid in args[0].split(","):
                if uid in box:
                    box[uid][1].update(args[2].strip("()").split())
            return "OK", [None]
        if command == "MOVE":
            if self.readonly:
                return "NO", [b"read-only"]
            target = decode_mutf7(_unquote(args[1]))
            if target not in self.boxes:
                return "NO", [b"[TRYCREATE] Mailbox doesn't exist"]
            for uid in args[0].split(","):
                if uid in box:
                    raw, flags = box.pop(uid)
                    self.add(target, raw, flags)
            return "OK", [b"Move completed."]
        if command == "EXPUNGE":
            if self.readonly:
                return "NO", [b"read-only"]
            for uid in args[0].split(","):
                if uid in box and "\\Deleted" in box[uid][1]:
                    del box[uid]
            return "OK", [None]
        return "BAD", [b"unknown"]

    def _criterion(self, tokens, literal):
        key = tokens.pop(0).upper()
        if key == "ALL":
            return lambda raw, flags, uid: True
        if key == "UNSEEN":
            return lambda raw, flags, uid: "\\Seen" not in flags
        if key in ("SINCE", "BEFORE"):
            tokens.pop(0)
            return lambda raw, flags, uid: True
        if key in ("LARGER", "SMALLER"):
            size = int(tokens.pop(0))
            if key == "LARGER":
                return lambda raw, flags, uid: len(raw) > size
            return lambda raw, flags, uid: len(raw) < size
        if key == "UID":
            spec, star = tokens.pop(0), self.star
            return lambda raw, flags, uid: _in_uid_set(uid, spec, star)
        if key == "OR":
            a, b = self._criterion(tokens, literal), self._criterion(tokens, literal)
            return lambda raw, flags, uid: a(raw, flags, uid) or b(raw, flags, uid)
        header = tokens.pop(0) if key == "HEADER" else None
        needle = (_unquote(tokens.pop(0)) if tokens else literal.decode()).casefold()

        def match(raw, flags, uid):
            msg = _email.message_from_bytes(raw, policy=policy.default)
            if key == "TEXT":
                hay = " ".join(str(v) for v in msg.values()) + " " + imap_client._body_text(msg)[0]
            else:
                hay = str(msg.get(header or key, ""))
            return needle in hay.casefold()

        return match


def _mail(subject, frm="Ali Öğretmen <ali@itu.edu.tr>", to="ogr123@itu.edu.tr", date="Mon, 30 Nov 2026 10:00:00 +0300",
          msgid=None, in_reply_to=None, references=None, body="Merhaba", cc=None, attachments=()):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Date"] = frm, to, subject, date
    if cc:
        msg["Cc"] = cc
    if msgid:
        msg["Message-ID"] = msgid
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body)
    for name, data in attachments:
        msg.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    return msg.as_bytes(policy=policy.SMTP)


@pytest.fixture
def box(tmp_path, monkeypatch):
    fake = FakeMailbox()
    c = MailClient(state_dir=tmp_path)

    @contextmanager
    def connect(credentials=None):
        # The real connect() holds a non-reentrant lock: a nested connect would hang.
        if not c._lock.acquire(blocking=False):
            raise AssertionError("connect() called while a connection is open")
        try:
            yield fake
        finally:
            c._lock.release()

    monkeypatch.setattr(c, "connect", connect)
    monkeypatch.setattr(imap_client, "load_credentials", lambda: imap_client.Credentials("ogr123", "x", "env"))
    c.fake = fake
    return c


# ---------------------------------------------------------- update/delete draft


def _reply_draft(box):
    return box.fake.add(
        "Drafts",
        _mail("Re: Proje raporu", frm="ogr123@itu.edu.tr", to="Ali Öğretmen <ali@itu.edu.tr>",
              cc="ayse@itu.edu.tr", msgid="<d1@itu.edu.tr>", in_reply_to="<orig@itu.edu.tr>",
              references="<root@itu.edu.tr> <orig@itu.edu.tr>", body="İlk taslak",
              attachments=[("Ara rapor.pdf", b"%PDF old"), ("Ek-2 Şema.pdf", b"%PDF sema")]),
        flags=["\\Draft", "\\Seen"],
    )


def test_update_draft_changes_body_and_keeps_the_rest(box):
    old = _reply_draft(box)
    result = box.update_draft(old, body="Düzeltilmiş metin")
    assert old not in box.fake.boxes["Drafts"]
    assert result["uid"] in box.fake.boxes["Drafts"] and result["replaced_uid"] == old
    msg = box.fake.message("Drafts", result["uid"])
    assert msg["In-Reply-To"] == "<orig@itu.edu.tr>"
    assert msg["References"] == "<root@itu.edu.tr> <orig@itu.edu.tr>"
    assert msg["To"] == "Ali Öğretmen <ali@itu.edu.tr>" and msg["Cc"] == "ayse@itu.edu.tr"
    assert msg["Subject"] == "Re: Proje raporu" and msg["From"] == "ogr123@itu.edu.tr"
    assert msg.get_body(("plain",)).get_content().strip() == "Düzeltilmiş metin"
    assert [p.get_filename() for p in msg.iter_attachments()] == ["Ara rapor.pdf", "Ek-2 Şema.pdf"]
    assert list(msg.iter_attachments())[1].get_payload(decode=True) == b"%PDF sema"
    assert box.fake.boxes["Drafts"][result["uid"]][1] >= {"\\Draft", "\\Seen"}


def test_update_draft_swaps_attachments_and_clears_cc(box, tmp_path):
    old = _reply_draft(box)
    (tmp_path / "Son rapor.pdf").write_bytes(b"%PDF new")
    result = box.update_draft(old, cc="", subject="Re: Proje raporu (son)",
                              add_attachments=[str(tmp_path / "Son rapor.pdf")], remove_attachments=["Ara rapor.pdf"])
    msg = box.fake.message("Drafts", result["uid"])
    assert msg["Cc"] is None and msg["Subject"] == "Re: Proje raporu (son)"
    assert msg.get_body(("plain",)).get_content().strip() == "İlk taslak"
    assert [a["filename"] for a in result["attachments"]] == ["Ek-2 Şema.pdf", "Son rapor.pdf"]
    assert [p.get_filename() for p in msg.iter_attachments()] == ["Ek-2 Şema.pdf", "Son rapor.pdf"]


def test_update_draft_unknown_attachment_changes_nothing(box):
    old = _reply_draft(box)
    with pytest.raises(MailError, match="no attachment"):
        box.update_draft(old, remove_attachments=["yok.pdf"])
    assert list(box.fake.boxes["Drafts"]) == [old]


def test_update_draft_counts_kept_attachments_in_limit(box, tmp_path, monkeypatch):
    old = _reply_draft(box)
    monkeypatch.setattr(imap_client, "MAX_ATTACHMENT_BYTES", 20)
    (tmp_path / "x.pdf").write_bytes(b"0123456789")
    with pytest.raises(MailError, match="limit"):
        box.update_draft(old, add_attachments=[str(tmp_path / "x.pdf")])
    assert list(box.fake.boxes["Drafts"]) == [old]


def test_update_draft_without_appenduid_finds_new_uid(box):
    box.fake.appenduid = False
    old = _reply_draft(box)
    result = box.update_draft(old, subject="Yeni konu")
    assert list(box.fake.boxes["Drafts"]) == [result["uid"]]


def test_update_draft_only_reads_drafts(box):
    uid = box.fake.add("INBOX", _mail("Gelen"))
    with pytest.raises(MailError, match="No message"):
        box.update_draft(uid, body="x")  # uid is looked up in Drafts, not INBOX
    assert uid in box.fake.boxes["INBOX"]


def test_delete_draft(box):
    old = _reply_draft(box)
    keep = box.fake.add("Drafts", _mail("Başka"), flags=["\\Deleted"])  # must survive: UID EXPUNGE only
    assert box.delete_draft(old) == {"deleted": old, "folder": "Drafts", "subject": "Re: Proje raporu"}
    assert list(box.fake.boxes["Drafts"]) == [keep]


def test_delete_draft_refuses_other_folders(box):
    uid = box.fake.add("INBOX", _mail("Gelen"))
    with pytest.raises(MailError, match="not the Drafts folder"):
        box.delete_draft(uid, folder="INBOX")
    assert uid in box.fake.boxes["INBOX"]
    assert not [c for c in box.fake.calls if c[0] in ("STORE", "EXPUNGE")]


def test_delete_draft_needs_uidplus(box):
    box.fake.caps = "IMAP4rev1"
    old = _reply_draft(box)
    with pytest.raises(MailError, match="UIDPLUS"):
        box.delete_draft(old)
    assert old in box.fake.boxes["Drafts"]


# ------------------------------------------------------------ all-folder search


def test_search_all_folders_merges_by_date(box):
    box.fake.boxes["Duyurular.Bölüm"] = {}
    old = box.fake.add("INBOX", _mail("Staj duyurusu", date="Mon, 02 Nov 2026 09:00:00 +0300"))
    box.fake.add("INBOX", _mail("Başka konu"))
    new = box.fake.add("Duyurular.Bölüm", _mail("Staj başvuruları", date="Tue, 01 Dec 2026 09:00:00 +0300"))
    mid = box.fake.add("Sent", _mail("Re: staj", date="Fri, 20 Nov 2026 12:00:00 +0000"))
    result = box.search("*", subject="staj")
    assert [(m["folder"], m["uid"]) for m in result["messages"]] == [
        ("Duyurular.Bölüm", new), ("Sent", mid), ("INBOX", old)]
    assert result["total_matches"] == 3
    assert result["matches_per_folder"] == {"INBOX": 1, "Sent": 1, "Duyurular.Bölüm": 1}
    selected = [c[1] for c in box.fake.calls if c[0] == "SELECT"]
    assert "Dersler" not in selected  # \Noselect folders are skipped
    assert "Duyurular.Bölüm" in selected


def test_search_all_folders_applies_limit_to_total(box):
    for i in range(3):
        box.fake.add("INBOX", _mail(f"Rapor {i}", date=f"Mon, 0{i + 1} Nov 2026 10:00:00 +0300"))
        box.fake.add("Sent", _mail(f"Rapor yanıt {i}", date=f"Mon, 0{i + 1} Dec 2026 10:00:00 +0300"))
    result = box.search("*", text="Rapor", limit=4)
    assert result["total_matches"] == 6
    assert [m["subject"] for m in result["messages"]] == ["Rapor yanıt 2", "Rapor yanıt 1", "Rapor yanıt 0", "Rapor 2"]


def test_search_single_folder_unchanged(box):
    box.fake.add("INBOX", _mail("Staj"))
    box.fake.add("Sent", _mail("Staj"))
    result = box.search("INBOX", subject="Staj")
    assert result["total_matches"] == 1 and "folder" not in result["messages"][0]


# ------------------------------------------------------ Turkish/ASCII tolerance


def test_turkish_to_ascii():
    assert imap_client.turkish_to_ascii("Öğretmen Ayşe Bilgisayarlı İTÜ Çalışma Günü") == "Ogretmen Ayse Bilgisayarli ITU Calisma Gunu"


def test_search_turkish_also_finds_ascii_spelling(box):
    a = box.fake.add("INBOX", _mail("Toplantı", frm="Ali Öğretmen <ali@itu.edu.tr>"))
    b = box.fake.add("INBOX", _mail("Meeting", frm="Ali Ogretmen <aogretmen@example.org>"))
    box.fake.add("INBOX", _mail("Diğer", frm="Biri <biri@itu.edu.tr>"))
    result = box.search(from_="Öğretmen", text="e")
    assert sorted(m["uid"] for m in result["messages"]) == sorted([a, b])
    assert result["total_matches"] == 2 and result["also_searched"] == "Ogretmen"
    searches = [c for c in box.fake.calls if c[0] == "SEARCH"]
    assert searches[0][2][-1] == "FROM" and searches[0][3] == "Öğretmen".encode()  # literal path unchanged
    assert searches[1][2][-2:] == ("FROM", '"Ogretmen"') and searches[1][3] is None
    assert '"e"' in searches[1][2]  # other criteria kept


def test_search_ascii_variant_in_all_folders(box):
    a = box.fake.add("INBOX", _mail("Bilgisayarlı görü"))
    b = box.fake.add("Sent", _mail("Re: Bilgisayarli goru"))
    result = box.search("*", subject="Bilgisayarlı")
    assert sorted((m["folder"], m["uid"]) for m in result["messages"]) == [("INBOX", a), ("Sent", b)]


def test_search_ascii_input_runs_once(box):
    box.search(subject="Ogretmen")
    assert len([c for c in box.fake.calls if c[0] == "SEARCH"]) == 1


def test_search_mixed_non_ascii_variant_stays_literal(box):
    box.search(subject="Café Ayşe")
    searches = [c for c in box.fake.calls if c[0] == "SEARCH"]
    assert [s[3] for s in searches] == ["Café Ayşe".encode(), "Café Ayse".encode()]


# ---------------------------------------------------------------- lookup_contact


def _contacts_box(box):
    box.fake.add("INBOX", _mail("A", frm="Ali Öğretmen <ali@itu.edu.tr>", cc="Ayşe Hoca <ayse.h@itu.edu.tr>"))
    box.fake.add("INBOX", _mail("B", frm="Ali Öğretmen <ali@itu.edu.tr>"))
    box.fake.add("INBOX", _mail("C", frm="ali@itu.edu.tr"))
    box.fake.add("INBOX", _mail("D", frm='"Hoca, Ayse" <ayse@example.org>'))
    box.fake.add("Sent", _mail("E", frm="ogr123@itu.edu.tr", to="Ayşe H. <ayse.h@itu.edu.tr>"))
    box.fake.add("Sent", _mail("F", frm="ogr123@itu.edu.tr", to="Ayşe <Ayse.H@itu.edu.tr>"))


def test_lookup_contact_accent_insensitive_and_ranked(box):
    _contacts_box(box)
    result = box.lookup_contact("ayse")
    assert [(m["address"].lower(), m["count"]) for m in result["matches"]] == [
        ("ayse.h@itu.edu.tr", 3), ("ayse@example.org", 1)]
    assert result["matches"][1]["name"] == "Hoca, Ayse"
    assert result["matches"][1]["contact"] == '"Hoca, Ayse" <ayse@example.org>'
    assert result["messages_scanned"] == 6


def test_lookup_contact_matches_name_parts_and_address(box):
    _contacts_box(box)
    ali = box.lookup_contact("ALİ ogretmen")["matches"]
    assert ali == [{"name": "Ali Öğretmen", "address": "ali@itu.edu.tr", "count": 3,
                       "contact": "Ali Öğretmen <ali@itu.edu.tr>"}]
    assert box.lookup_contact("example.org")["matches"][0]["address"] == "ayse@example.org"
    assert box.lookup_contact("ogr123")["matches"] == []  # never suggests the user's own address


def test_lookup_contact_is_cached(box, monkeypatch):
    _contacts_box(box)
    box.lookup_contact("ayse")
    fetches = len([c for c in box.fake.calls if c[0] == "FETCH"])
    box.lookup_contact("öğretmen")
    assert len([c for c in box.fake.calls if c[0] == "FETCH"]) == fetches
    box.fake.add("INBOX", _mail("G", frm="Yeni Kişi <yeni@itu.edu.tr>"))
    assert box.lookup_contact("yeni")["matches"] == []
    assert box.lookup_contact("yeni", refresh=True)["matches"][0]["address"] == "yeni@itu.edu.tr"


def test_lookup_contact_scans_only_recent_mail(box, monkeypatch):
    monkeypatch.setattr(imap_client, "CONTACT_SCAN_LIMIT", 1)
    _contacts_box(box)
    assert box.lookup_contact("ayse")["messages_scanned"] == 2  # newest of INBOX and of Sent


def test_lookup_contact_rejects_empty_query(box):
    with pytest.raises(MailError):
        box.lookup_contact("  ")


# -------------------------------------------------------------------- get_thread


def test_get_thread_follows_replies_across_folders(box):
    root = box.fake.add("INBOX", _mail("Proje toplantısı", msgid="<root@itu.edu.tr>", date="Mon, 02 Nov 2026 09:00:00 +0300"))
    mine = box.fake.add("Sent", _mail("Re: Proje toplantısı", frm="ogr123@itu.edu.tr", msgid="<r1@itu.edu.tr>",
                                       in_reply_to="<root@itu.edu.tr>", references="<root@itu.edu.tr>",
                                       date="Mon, 02 Nov 2026 11:00:00 +0300"))
    # Cites only its parent, so it is found in the second round via <r1@itu.edu.tr>.
    answer = box.fake.add("INBOX", _mail("Re: Re: Proje toplantısı", msgid="<r2@itu.edu.tr>", in_reply_to="<r1@itu.edu.tr>",
                                         date="Tue, 03 Nov 2026 08:00:00 +0300"))
    draft = box.fake.add("Drafts", _mail("Re: Re: Proje toplantısı", frm="ogr123@itu.edu.tr", msgid="<d@itu.edu.tr>",
                                         in_reply_to="<r2@itu.edu.tr>", references="<root@itu.edu.tr> <r1@itu.edu.tr> <r2@itu.edu.tr>",
                                         date="Wed, 04 Nov 2026 08:00:00 +0300"), flags=["\\Draft"])
    box.fake.add("INBOX", _mail("Başka konu", msgid="<other@itu.edu.tr>"))
    result = box.get_thread(answer)
    assert [(m["folder"], m["uid"]) for m in result["messages"]] == [
        ("INBOX", root), ("Sent", mine), ("INBOX", answer), ("Drafts", draft)]
    assert set(result["messages"][0]) == {"uid", "folder", "from", "date", "subject"}
    assert result["count"] == 4


def test_get_thread_from_the_root_finds_descendants(box):
    root = box.fake.add("Sent", _mail("Soru", frm="ogr123@itu.edu.tr", msgid="<q@itu.edu.tr>"))
    reply = box.fake.add("INBOX", _mail("Re: Soru", msgid="<a@itu.edu.tr>", references="<q@itu.edu.tr>",
                                        date="Tue, 01 Dec 2026 10:00:00 +0300"))
    result = box.get_thread(root, folder="Sent")
    assert [(m["folder"], m["uid"]) for m in result["messages"]] == [("Sent", root), ("INBOX", reply)]


def test_get_thread_without_headers_returns_the_message(box):
    raw = _mail("Eski")
    uid = box.fake.add("INBOX", raw)
    result = box.get_thread(uid)
    assert [m["uid"] for m in result["messages"]] == [uid] and "note" in result


def test_get_thread_unknown_uid(box):
    with pytest.raises(MailError, match="No message"):
        box.get_thread("999")


def test_get_thread_finds_replies_filed_in_other_folders(box):
    box.fake.boxes["Duyurular.Bölüm"] = {}
    box.fake.boxes["Trash"] = {}
    box.fake.specials["Trash"] = "\\Trash"
    mine = box.fake.add("Sent", _mail("Ödev sorusu", frm="ogrenci@itu.edu.tr", msgid="<q@itu.edu.tr>",
                                      date="Mon, 30 Nov 2026 09:00:00 +0300"))
    # The sorter filed the instructor's answer away from INBOX.
    answer = box.fake.add("Duyurular.Bölüm", _mail("Re: Ödev sorusu", msgid="<a@itu.edu.tr>", in_reply_to="<q@itu.edu.tr>",
                                                   date="Tue, 01 Dec 2026 10:00:00 +0300"))
    box.fake.add("Trash", _mail("Re: Ödev sorusu", msgid="<t@itu.edu.tr>", in_reply_to="<q@itu.edu.tr>"))
    result = box.get_thread(mine, folder="Sent")
    assert [(m["folder"], m["uid"]) for m in result["messages"]] == [("Sent", mine), ("Duyurular.Bölüm", answer)]
    selected = {c[1] for c in box.fake.calls if c[0] == "SELECT"}
    assert "Trash" not in selected and "Dersler" not in selected


def test_get_thread_can_start_in_trash(box):
    box.fake.boxes["Trash"] = {}
    box.fake.specials["Trash"] = "\\Trash"
    root = box.fake.add("INBOX", _mail("Soru", msgid="<q@itu.edu.tr>"))
    gone = box.fake.add("Trash", _mail("Re: Soru", msgid="<a@itu.edu.tr>", in_reply_to="<q@itu.edu.tr>",
                                       date="Tue, 01 Dec 2026 10:00:00 +0300"))
    result = box.get_thread(gone, folder="Trash")
    assert [(m["folder"], m["uid"]) for m in result["messages"]] == [("INBOX", root), ("Trash", gone)]


def test_get_thread_combines_ids_into_one_search_per_folder(box):
    box.fake.add("INBOX", _mail("X", msgid="<x@itu.edu.tr>", references="<a@itu.edu.tr> <b@itu.edu.tr> <c@itu.edu.tr>"))
    box.get_thread("1")
    searches = [c for c in box.fake.calls if c[0] == "SEARCH" and c[1] == "INBOX"]
    assert len(searches) == 1  # 4 known ids, one SEARCH; nothing new turns up
    assert searches[0][2].count("OR") == 11


# ------------------------------------------------------- OR / size / attachments


def test_search_several_senders_is_or(box):
    a = box.fake.add("INBOX", _mail("Rapor", frm="Ali Öğretmen <ali@itu.edu.tr>", date="Mon, 02 Nov 2026 09:00:00 +0300"))
    b = box.fake.add("INBOX", _mail("Toplantı", frm="Ayşe Hoca <ayse@itu.edu.tr>", date="Tue, 03 Nov 2026 09:00:00 +0300"))
    box.fake.add("INBOX", _mail("Reklam", frm="shop@example.com"))
    result = box.search("INBOX", from_=["Öğretmen", "Ayşe"])
    assert [m["uid"] for m in result["messages"]] == [b, a]
    assert result["also_searched"] == ["Ogretmen", "Ayse"]


def test_search_or_works_in_all_folders(box):
    a = box.fake.add("INBOX", _mail("Bir", frm="a@itu.edu.tr", date="Mon, 02 Nov 2026 09:00:00 +0300"))
    b = box.fake.add("Sent", _mail("İki", frm="x@itu.edu.tr", to="b@itu.edu.tr", date="Tue, 03 Nov 2026 09:00:00 +0300"))
    result = box.search("*", from_=["a@itu.edu.tr", "x@itu.edu.tr"], to="itu.edu.tr")
    assert [(m["folder"], m["uid"]) for m in result["messages"]] == [("Sent", b), ("INBOX", a)]


def test_search_caps_alternatives(box):
    with pytest.raises(MailError, match="alternatives"):
        box.search("INBOX", from_=[f"k{i}" for i in range(5)], to=[f"t{i}" for i in range(3)])


def test_search_by_size(box):
    small = box.fake.add("INBOX", _mail("Kısa"))
    big = box.fake.add("INBOX", _mail("Büyük", attachments=[("veri.pdf", b"x" * 300_000)]))
    assert [m["uid"] for m in box.search("INBOX", larger_than="200K")["messages"]] == [big]
    assert [m["uid"] for m in box.search("INBOX", smaller_than=100_000)["messages"]] == [small]
    larger = [c for c in box.fake.calls if c[0] == "SEARCH" and "LARGER" in c[2]][0][2]
    assert larger[larger.index("LARGER") + 1] == str(200 * 1024)


@pytest.mark.parametrize("value, size", [(2048, 2048), ("500K", 512000), ("5M", 5 * 1024**2), ("1,5 MB", 1572864), ("3kb", 3072)])
def test_parse_size(value, size):
    assert imap_client._parse_size(value) == size


def test_parse_size_rejects_nonsense():
    with pytest.raises(MailError):
        imap_client._parse_size("çok büyük")


def test_search_has_attachment(box):
    plain = box.fake.add("INBOX", _mail("Düz"))
    pdf = box.fake.add("INBOX", _mail("Ekli", attachments=[("Ara rapor.pdf", b"%PDF")]))
    assert [m["uid"] for m in box.search("INBOX", has_attachment=True)["messages"]] == [pdf]
    assert [m["uid"] for m in box.search("INBOX", has_attachment=False)["messages"]] == [plain]


def test_search_attachment_name_is_accent_insensitive(box):
    box.fake.add("INBOX", _mail("Bir", attachments=[("Ara rapor.pdf", b"%PDF")]))
    sema = box.fake.add("INBOX", _mail("İki", attachments=[("Ek-2 Şema.pdf", b"%PDF")]))
    result = box.search("INBOX", attachment_name="sema")
    assert [m["uid"] for m in result["messages"]] == [sema]
    assert box.search("*", attachment_name="RAPOR")["total_matches"] == 1


def test_search_attachment_scan_is_capped(box, monkeypatch):
    monkeypatch.setattr(imap_client, "ATTACHMENT_SCAN_LIMIT", 2)
    for i in range(3):
        box.fake.add("INBOX", _mail(f"M{i}", attachments=[("a.pdf", b"%PDF")]))
    result = box.search("INBOX", has_attachment=True)
    assert result["total_matches"] == 2
    assert result["attachment_scan"] == {"scanned": 2, "candidates": 3}


def test_search_attachment_name_with_has_attachment_false_is_refused(box):
    with pytest.raises(MailError):
        box.search("INBOX", has_attachment=False, attachment_name="x")


def test_bodystructure_with_literal_and_encoded_names():
    # Dovecot sends a non-ASCII parameter as a literal; RFC 2231 and 2047 names both appear.
    data = [
        (b'1 (UID 5 BODYSTRUCTURE (("TEXT" "PLAIN" ("CHARSET" "utf-8") NIL NIL "8BIT" 10 1 NIL NIL NIL NIL)'
         b'("APPLICATION" "PDF" ("NAME" {12}', "Ödev 1.pdf".encode()),
        b') NIL NIL "BASE64" 100 NIL ("ATTACHMENT" ("FILENAME*" "utf-8\'\'%C5%9Eema.pdf")) NIL NIL)'
        b'("IMAGE" "PNG" ("NAME" "=?utf-8?B?bG9nby5wbmc=?=") NIL NIL "BASE64" 50 NIL ("INLINE" NIL) NIL NIL)'
        b'("MESSAGE" "RFC822" NIL NIL NIL "7BIT" 300 (NIL "Konu" NIL NIL NIL NIL NIL NIL NIL NIL)'
        b' ("TEXT" "PLAIN" NIL NIL NIL "7BIT" 5 1 NIL NIL NIL NIL) 3 NIL NIL NIL NIL)'
        b' "MIXED" ("BOUNDARY" "b") NIL NIL NIL))',
        b'2 (UID 6 BODYSTRUCTURE ("TEXT" "PLAIN" ("CHARSET" "utf-8") NIL NIL "7BIT" 4 1 NIL NIL NIL NIL))',
    ]
    structures = imap_client._bodystructures(data)
    assert imap_client._attachments_in(structures["5"]) == ["Şema.pdf", None]
    assert imap_client._attachments_in(structures["6"]) == []
    assert imap_client._decode_param({"name": "=?utf-8?B?bG9nby5wbmc=?="}, "name") == "logo.png"
    assert imap_client._decode_param({"filename*0": "uzun ", "filename*1": "ad.pdf"}, "filename") == "uzun ad.pdf"


# ------------------------------------------------------------------- list_drafts


def test_list_drafts_shows_recipients_attachments_and_answered_mail(box):
    box.fake.boxes["Duyurular.Bölüm"] = {}
    original = box.fake.add("Duyurular.Bölüm", _mail("Staj formu", msgid="<orig@itu.edu.tr>",
                                                     date="Mon, 30 Nov 2026 09:00:00 +0300"))
    new_mail = box.fake.add("Drafts", _mail("Yeni konu", frm="ogrenci@itu.edu.tr", to="hoca@itu.edu.tr",
                                            date="Tue, 01 Dec 2026 09:00:00 +0300"), flags=["\\Draft"])
    reply = box.fake.add("Drafts", _mail("Re: Staj formu", frm="ogrenci@itu.edu.tr", to="Ali Öğretmen <ali@itu.edu.tr>",
                                         cc="ayse@itu.edu.tr", in_reply_to="<orig@itu.edu.tr>",
                                         attachments=[("Ek-2 Şema.pdf", b"%PDF")]), flags=["\\Draft"])
    orphan = box.fake.add("Drafts", _mail("Re: Silinen", frm="ogrenci@itu.edu.tr", to="x@itu.edu.tr",
                                          in_reply_to="<gone@itu.edu.tr>"), flags=["\\Draft"])
    result = box.list_drafts()
    assert result["folder"] == "Drafts" and result["total"] == 3
    by_uid = {d["uid"]: d for d in result["drafts"]}
    assert [d["uid"] for d in result["drafts"]] == [orphan, reply, new_mail]
    assert by_uid[reply]["attachments"] == ["Ek-2 Şema.pdf"]
    assert by_uid[reply]["cc"] == "ayse@itu.edu.tr"
    assert by_uid[reply]["reply_to"] == {
        "folder": "Duyurular.Bölüm", "uid": original, "from": "Ali Öğretmen <ali@itu.edu.tr>",
        "date": "2026-11-30T09:00:00+03:00", "subject": "Staj formu"}
    assert by_uid[new_mail]["reply_to"] is None and by_uid[new_mail]["attachments"] == []
    assert by_uid[orphan]["reply_to"] == {"message_id": "<gone@itu.edu.tr>", "found": False}


def test_list_drafts_limit_and_no_lookup(box):
    for i in range(3):
        box.fake.add("Drafts", _mail(f"T{i}", in_reply_to="<x@itu.edu.tr>"), flags=["\\Draft"])
    result = box.list_drafts(limit=2, resolve_replies=False)
    assert result["total"] == 3 and len(result["drafts"]) == 2
    assert result["drafts"][0]["reply_to"] == {"message_id": "<x@itu.edu.tr>"}
    assert {c[1] for c in box.fake.calls if c[0] == "SELECT"} == {"Drafts"}


def test_list_drafts_empty(box):
    assert box.list_drafts() == {"folder": "Drafts", "total": 0, "drafts": []}


# ------------------------------------------------------------------------ trash


@pytest.fixture
def trash_box(box):
    box.fake.boxes["Trash"] = {}
    box.fake.specials["Trash"] = "\\Trash"
    box.fake.boxes["Duyurular.Bölüm"] = {}
    return box


def _in(box, folder):
    return {box.fake.message(folder, uid)["Subject"]: uid for uid in box.fake.boxes[folder]}


def test_trash_moves_and_untrash_restores_to_origin(trash_box):
    a = trash_box.fake.add("INBOX", _mail("Reklam", msgid="<ad@x.com>"))
    b = trash_box.fake.add("Duyurular.Bölüm", _mail("Eski duyuru", msgid="<old@itu.edu.tr>"))
    first = trash_box.trash_messages([a, "999"], "INBOX")
    assert first["trashed"] == [a] and first["not_found"] == ["999"] and first["to"] == "Trash"
    trash_box.trash_messages([b], "Duyurular.Bölüm")
    assert not trash_box.fake.boxes["INBOX"] and set(_in(trash_box, "Trash")) == {"Reklam", "Eski duyuru"}

    in_trash = _in(trash_box, "Trash")
    result = trash_box.untrash_messages([in_trash["Reklam"], in_trash["Eski duyuru"]])
    assert result["restored"] == {"INBOX": [in_trash["Reklam"]], "Duyurular.Bölüm": [in_trash["Eski duyuru"]]}
    assert "Reklam" in _in(trash_box, "INBOX") and "Eski duyuru" in _in(trash_box, "Duyurular.Bölüm")
    assert not trash_box.fake.boxes["Trash"]
    assert trash_box._load_origins() == {}  # restored mail is forgotten


def test_trash_never_deletes(trash_box):
    a = trash_box.fake.add("INBOX", _mail("X", msgid="<x@itu.edu.tr>"))
    trash_box.trash_messages([a])
    commands = {c[0] for c in trash_box.fake.calls}
    assert "EXPUNGE" not in commands and "STORE" not in commands


def test_trash_refuses_trash_folder(trash_box):
    with pytest.raises(MailError, match="already"):
        trash_box.trash_messages(["1"], "Trash")


def test_trash_without_trash_folder(box):
    box.fake.add("INBOX", _mail("X"))
    with pytest.raises(MailError, match="No Trash"):
        box.trash_messages(["1"])


def test_untrash_unknown_origin_needs_destination(trash_box):
    stray = trash_box.fake.add("Trash", _mail("Telefondan silindi", msgid="<p@itu.edu.tr>"))
    result = trash_box.untrash_messages([stray, "999"])
    assert result["unknown_origin"] == [stray] and result["restored"] == {} and result["not_found"] == ["999"]
    assert stray in trash_box.fake.boxes["Trash"]
    result = trash_box.untrash_messages([stray], destination="INBOX")
    assert list(result["restored"]) == ["INBOX"] and "Telefondan silindi" in _in(trash_box, "INBOX")


def test_untrash_reports_vanished_origin_folder(trash_box):
    a = trash_box.fake.add("Duyurular.Bölüm", _mail("Duyuru", msgid="<d@itu.edu.tr>"))
    trash_box.trash_messages([a], "Duyurular.Bölüm")
    del trash_box.fake.boxes["Duyurular.Bölüm"]
    result = trash_box.untrash_messages(list(trash_box.fake.boxes["Trash"]))
    assert "Duyurular.Bölüm" in result["failed"] and result["restored"] == {}


def test_trash_origins_are_capped(trash_box, monkeypatch):
    monkeypatch.setattr(imap_client, "TRASH_ORIGINS_MAX", 2)
    for i in range(3):
        uid = trash_box.fake.add("INBOX", _mail(f"M{i}", msgid=f"<m{i}@itu.edu.tr>"))
        trash_box.trash_messages([uid])
    assert list(trash_box._load_origins()) == ["<m1@itu.edu.tr>", "<m2@itu.edu.tr>"]


def test_credentials_fall_back_to_system_keyring(monkeypatch):
    import sys
    import types

    from itu_mail_mcp import credentials

    fake = types.ModuleType("keyring")
    fake.get_password = lambda service, user: "secret" if (service, user) == ("itu-mail-mcp", "ogr123") else None
    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.setattr(credentials, "_keychain_password", lambda username: None)
    monkeypatch.setenv("ITU_MAIL_USERNAME", "ogr123")
    monkeypatch.delenv("ITU_MAIL_PASSWORD", raising=False)
    creds = credentials.load_credentials()
    assert (creds.password, creds.source) == ("secret", "keyring")


def test_credentials_skip_keyring_when_not_installed(monkeypatch):
    import sys

    from itu_mail_mcp import credentials

    monkeypatch.setitem(sys.modules, "keyring", None)
    monkeypatch.setattr(credentials, "_keychain_password", lambda username: None)
    monkeypatch.setenv("ITU_MAIL_USERNAME", "ogr123")
    monkeypatch.setenv("ITU_MAIL_PASSWORD", "from-env")
    creds = credentials.load_credentials()
    assert (creds.password, creds.source) == ("from-env", "env")


# ------------------------------------------------- server did it, reply was lost


def _lose_reply_once(box, monkeypatch, command, server_does=None):
    """The next `command` gets no answer (a read timeout), after the server ran
    `server_does(*args)`: a slow server that does the work but never confirms it."""
    fake, original = box.fake, box.fake.uid
    lost = []

    def uid(cmd, *args):
        if cmd == command and not lost:
            lost.append(args)
            if server_does:
                server_does(*args)
            raise TimeoutError("The read operation timed out")
        return original(cmd, *args)

    monkeypatch.setattr(fake, "uid", uid)
    return lost


def _copy_only(fake):
    """A MOVE cut off half way: the copies are in the destination, the originals still here."""
    def run(uid_set, target):
        for uid in uid_set.split(","):
            raw, flags = fake.boxes[fake.selected][uid]
            fake.add(decode_mutf7(_unquote(target)), raw, flags)
    return run


def _whole_move(fake):
    def run(uid_set, target):
        for uid in uid_set.split(","):
            raw, flags = fake.boxes[fake.selected].pop(uid)
            fake.add(decode_mutf7(_unquote(target)), raw, flags)
    return run


def _subjects(box, folder):
    return sorted(box.fake.message(folder, uid)["Subject"] for uid in box.fake.boxes[folder])


@pytest.mark.parametrize("server_did", [_copy_only, _whole_move])
def test_move_retried_after_lost_reply_leaves_one_copy(box, monkeypatch, server_did):
    box.fake.noselect.clear()
    a = box.fake.add("INBOX", _mail("Duyuru A", msgid="<a@itu.edu.tr>"))
    b = box.fake.add("INBOX", _mail("Duyuru B", msgid="<b@itu.edu.tr>"))
    _lose_reply_once(box, monkeypatch, "MOVE", server_did(box.fake))
    with pytest.raises(TimeoutError):
        box.move_messages([a, b], "INBOX", "Dersler")

    result = box.move_messages([a, b], "INBOX", "Dersler")  # the caller's retry
    assert _subjects(box, "Dersler") == ["Duyuru A", "Duyuru B"]
    assert not box.fake.boxes["INBOX"]
    if server_did is _copy_only:
        assert result["moved"] == [a, b] and result["already_in_destination"] == [a, b]
        assert not [c for c in box.fake.calls if c[0] == "MOVE"]  # finished by removing the originals
    else:
        assert result["moved"] == [] and result["not_found"] == [a, b]


def test_move_after_partial_copy_moves_only_the_rest(box, monkeypatch):
    box.fake.noselect.clear()
    a = box.fake.add("INBOX", _mail("A", msgid="<a@itu.edu.tr>"))
    b = box.fake.add("INBOX", _mail("B", msgid="<b@itu.edu.tr>"))
    box.fake.add("Dersler", box.fake.boxes["INBOX"][a][0])  # only A got there before the cut
    result = box.move_messages([a, b], "INBOX", "Dersler")
    assert result["already_in_destination"] == [a] and result["moved"] == [a, b]
    assert _subjects(box, "Dersler") == ["A", "B"] and not box.fake.boxes["INBOX"]
    assert [c[2][0] for c in box.fake.calls if c[0] == "MOVE"] == [b]


def test_move_same_message_id_but_different_mail_still_moves(box):
    box.fake.noselect.clear()
    box.fake.add("Dersler", _mail("Eski", msgid="<same@itu.edu.tr>", body="başka bir gövde, başka boyut"))
    a = box.fake.add("INBOX", _mail("Yeni", msgid="<same@itu.edu.tr>"))
    result = box.move_messages([a], "INBOX", "Dersler")
    assert "already_in_destination" not in result and result["moved"] == [a]
    assert _subjects(box, "Dersler") == ["Eski", "Yeni"]


def test_move_without_message_id_moves_as_before(box):
    box.fake.noselect.clear()
    a = box.fake.add("INBOX", _mail("Kimliksiz"))
    assert box.move_messages([a], "INBOX", "Dersler")["moved"] == [a]
    assert _subjects(box, "Dersler") == ["Kimliksiz"]


def test_move_without_uidplus_never_copies_twice(box):
    box.fake.noselect.clear()
    box.fake.caps = "IMAP4rev1 MOVE"
    a = box.fake.add("INBOX", _mail("A", msgid="<a@itu.edu.tr>"))
    box.fake.add("Dersler", box.fake.boxes["INBOX"][a][0])
    result = box.move_messages([a], "INBOX", "Dersler")
    assert result["left_in_source"] == [a] and result["moved"] == [] and "note" in result
    assert _subjects(box, "Dersler") == ["A"] and a in box.fake.boxes["INBOX"]
    assert not {"MOVE", "STORE", "EXPUNGE"} & {c[0] for c in box.fake.calls}


def test_trash_retried_after_lost_reply_leaves_one_copy(trash_box, monkeypatch):
    a = trash_box.fake.add("INBOX", _mail("Reklam", msgid="<ad@x.com>"))
    _lose_reply_once(trash_box, monkeypatch, "MOVE", _copy_only(trash_box.fake))
    with pytest.raises(TimeoutError):
        trash_box.trash_messages([a])
    assert trash_box.trash_messages([a])["trashed"] == [a]
    assert _subjects(trash_box, "Trash") == ["Reklam"] and not trash_box.fake.boxes["INBOX"]
    assert trash_box._load_origins() == {"<ad@x.com>": "INBOX"}


def _lose_append_reply(box, monkeypatch, stored=True):
    fake, original = box.fake, box.fake.append

    def append(mailbox, flags, date_time, message):
        monkeypatch.setattr(fake, "append", original)  # only the first APPEND
        if stored:
            original(mailbox, flags, date_time, message)
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(fake, "append", append)


def test_save_draft_lost_reply_but_saved_reports_it_once(box, monkeypatch):
    _lose_append_reply(box, monkeypatch, stored=True)
    result = box.save_draft("a@example.edu", "Konu", "Metin")
    assert list(box.fake.boxes["Drafts"]) == [result["uid"]]
    assert result["saved_to"] == "Drafts" and "recovered" in result
    assert box.fake.message("Drafts", result["uid"])["Subject"] == "Konu"


def test_save_draft_lost_reply_and_not_saved_is_an_error(box, monkeypatch):
    _lose_append_reply(box, monkeypatch, stored=False)
    with pytest.raises(MailError, match="nothing was saved"):
        box.save_draft("a@example.edu", "Konu", "Metin")
    assert not box.fake.boxes["Drafts"]


def test_save_draft_lost_reply_and_server_gone_says_check_first(box, monkeypatch):
    _lose_append_reply(box, monkeypatch, stored=True)
    real_connect = box.connect
    attempts = []

    @contextmanager
    def connect(credentials=None):
        attempts.append(1)
        if len(attempts) > 1:
            raise MailError("Cannot reach imap.itu.edu.tr: timed out")
        with real_connect() as conn:
            yield conn

    monkeypatch.setattr(box, "connect", connect)
    with pytest.raises(MailError, match="list_drafts"):
        box.save_draft("a@example.edu", "Konu", "Metin")


def test_update_draft_lost_reply_but_saved_replaces_once(box, monkeypatch):
    old = _reply_draft(box)
    _lose_append_reply(box, monkeypatch, stored=True)
    result = box.update_draft(old, body="Son hali")
    assert list(box.fake.boxes["Drafts"]) == [result["uid"]] and result["replaced_uid"] == old
    assert box.fake.message("Drafts", result["uid"]).get_body(("plain",)).get_content().strip() == "Son hali"


def test_update_draft_lost_reply_and_not_saved_keeps_old(box, monkeypatch):
    old = _reply_draft(box)
    _lose_append_reply(box, monkeypatch, stored=False)
    with pytest.raises(MailError, match="nothing was saved"):
        box.update_draft(old, body="Son hali")
    assert list(box.fake.boxes["Drafts"]) == [old]
