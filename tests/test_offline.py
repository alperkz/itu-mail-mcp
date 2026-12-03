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
    msg["From"] = headers.get("From", "Hakan Hoca <hakan@itu.edu.tr>")
    msg["To"] = headers.get("To", "birnur@itu.edu.tr, kuzun23@itu.edu.tr")
    msg["Cc"] = "eelisa@itu.edu.tr, Ayşe Aylin Bayar <bayaray@itu.edu.tr>"
    msg["Subject"] = headers.get("Subject", "Mantar atölyesi")
    msg["Date"] = "Thu, 03 Dec 2026 12:42:15 +0300"
    if headers.get("Message-ID", "<orig@itu.edu.tr>"):
        msg["Message-ID"] = headers.get("Message-ID", "<orig@itu.edu.tr>")
    msg["References"] = "<root@itu.edu.tr>"
    msg.set_content("Merhaba,\n\nDestek rica ediyoruz.")
    return msg.as_bytes(policy=policy.SMTP)


@pytest.fixture
def drafts(client, monkeypatch):
    monkeypatch.setattr(imap_client, "load_credentials", lambda: imap_client.Credentials("kuzun23", "x", "env"))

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
    assert msg["Subject"] == "Re: Mantar atölyesi"
    assert msg["To"] == "Hakan Hoca <hakan@itu.edu.tr>" and msg["Cc"] is None
    body = msg.get_content()
    assert body.startswith("Teşekkürler, destek oluruz.\n\nOn Thu, 03 Dec 2026 12:42:15 +0300, Hakan Hoca")
    assert "> Merhaba,\n>\n> Destek rica ediyoruz." in body
    assert result["in_reply_to"] == "<orig@itu.edu.tr>"
    fetch = [c for c in drafts.conn.calls if c[0] == "FETCH"]
    assert "BODY.PEEK[]" in fetch[0][1][1]  # reading the original must not mark it read


def test_reply_all_copies_others_but_not_me(drafts):
    drafts.conn.raw = _original()
    drafts.save_draft(None, None, "Tamam", cc="hale@itu.edu.tr", reply_to_uid="12", reply_all=True, quote=False)
    msg = drafts.saved()
    cc = [a.addr_spec for a in msg["Cc"].addresses]
    assert cc == ["hale@itu.edu.tr", "birnur@itu.edu.tr", "eelisa@itu.edu.tr", "bayaray@itu.edu.tr"]
    assert msg["Cc"].addresses[-1].display_name == "Ayşe Aylin Bayar"
    assert msg.get_content().strip() == "Tamam"


def test_reply_to_own_mail_goes_to_its_recipients_and_keeps_prefix(drafts):
    drafts.conn.raw = _original(**{"From": "kuzun23@itu.edu.tr", "To": "hoca@itu.edu.tr", "Subject": "Ynt: Soru"})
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
    nfd_name = unicodedata.normalize("NFD", "Ödev raporu – Şahin.pdf")  # as macOS stores it
    (tmp_path / nfd_name).write_bytes(b"%PDF-1.4 rapor")
    (tmp_path / "veri.bin").write_bytes(b"\x00\x01")
    result = drafts.save_draft("a@example.edu", "Rapor", "Ekte.", attachments=[f"~/{nfd_name}", str(tmp_path / "veri.bin")])
    msg = drafts.saved()
    parts = list(msg.iter_attachments())
    assert [p.get_filename() for p in parts] == ["Ödev raporu – Şahin.pdf", "veri.bin"]
    assert [p.get_content_type() for p in parts] == ["application/pdf", "application/octet-stream"]
    assert parts[0].get_payload(decode=True) == b"%PDF-1.4 rapor"
    assert "filename*=utf-8''%C3%96dev" in drafts.conn.appended.decode().replace("\r\n ", " ").replace("*0*", "*")
    assert msg.get_body(("plain",)).get_content().strip() == "Ekte."
    assert result["attachments"] == [
        {"filename": "Ödev raporu – Şahin.pdf", "size": 14, "content_type": "application/pdf"},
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
