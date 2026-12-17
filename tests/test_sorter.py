"""Rule matching and the INBOX watcher in examples/mail-sorter."""

import copy
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "mail-sorter"))

import watch_mail  # noqa: E402
from itu_mail_mcp.imap_client import MailClient  # noqa: E402
from sort_mail import classify, match, plan  # noqa: E402
from test_offline import FakeMailbox, _copy_only, _mail  # noqa: E402

RULES = [
    {"name": "both", "from_addr_contains": "github.com", "subject_contains": "security", "folder": "A"},
    {"name": "addr", "from_addr_contains": "github.com", "folder": "B"},
    {"name": "name", "from_name_contains": "ninova", "folder": "C"},
]


def mail(frm, subject=""):
    return {"uid": "1", "from": frm, "subject": subject}


def test_all_conditions_must_hold_and_first_rule_wins():
    assert classify(mail("GitHub <noreply@github.com>", "Security alert"), RULES)["folder"] == "A"
    assert classify(mail("GitHub <noreply@github.com>", "New issue"), RULES)["folder"] == "B"


def test_matching_is_case_insensitive_and_uses_display_name():
    assert classify(mail("NINOVA <ninova@example.edu>"), RULES)["folder"] == "C"
    assert classify(mail("Someone <ninova@example.edu>"), RULES) is None


def test_rule_without_conditions_never_matches():
    assert not match({"folder": "X"}, mail("a@b.c", "anything"))


def test_plan_groups_by_folder():
    groups = plan([mail("x <a@github.com>"), mail("y <b@github.com>"), mail("z <c@d.e>")], RULES)
    assert {k: len(v) for k, v in groups.items()} == {"B": 2}


# ------------------------------------------------------------------ watch_mail


@pytest.fixture
def sorter(tmp_path, monkeypatch):
    """The watcher on a fake server: its own read-only INBOX session, like run() opens."""
    fake = FakeMailbox()
    fake.boxes.update({"Bultenler": {}, "Dersler": {}})
    fake.noselect.clear()
    client = MailClient(state_dir=tmp_path)

    @contextmanager
    def connect(credentials=None):
        yield fake

    monkeypatch.setattr(client, "connect", connect)
    monkeypatch.setattr(watch_mail, "STATE_PATH", tmp_path / "sorter.json")
    monkeypatch.setattr(watch_mail, "load_rules", lambda: [
        {"name": "Newsletters", "subject_contains": "bülten", "folder": "Bultenler"},
        {"name": "Ninova", "from_name_contains": "ninova", "folder": "Dersler"},
    ])
    watcher_conn = copy.copy(fake)  # shares the mailboxes, keeps its own selected folder
    watcher_conn.select('"INBOX"', readonly=True)

    def cycle():
        """One connect-and-sort round of run(): state comes from disk each time."""
        state = watch_mail.load_state()
        watch_mail.process_new(client, client, watcher_conn, state)

    return fake, cycle


def _arrive(fake):
    return [
        fake.add("INBOX", _mail("Haftalık bülten", msgid="<b1@itu.edu.tr>")),
        fake.add("INBOX", _mail("Ders duyurusu", frm="Ninova <ninova@itu.edu.tr>", msgid="<n1@itu.edu.tr>")),
        fake.add("INBOX", _mail("Kişisel mail", frm="someone@example.com", msgid="<o1@example.com>")),
        fake.add("INBOX", _mail("Etkinlik bülteni", msgid="<b2@itu.edu.tr>")),
    ]


def _lose_move_replies(fake, monkeypatch, times):
    """The server copies but never answers (nor removes the originals) `times` times."""
    original, server_does, lost = fake.uid, _copy_only(fake), []

    def uid(cmd, *args):
        if cmd == "MOVE" and len(lost) < times:
            lost.append(args)
            server_does(*args)
            raise TimeoutError("The read operation timed out")
        return original(cmd, *args)

    monkeypatch.setattr(fake, "uid", uid)
    return lost


def _subjects(fake, folder):
    return sorted(fake.message(folder, uid)["Subject"] for uid in fake.boxes[folder])


def test_watcher_rounds_after_timeouts_make_no_duplicates(sorter, monkeypatch):
    fake, cycle = sorter
    uids = _arrive(fake)
    lost = _lose_move_replies(fake, monkeypatch, times=3)
    timeouts = 0
    while True:  # as run() does: reconnect and go again after each timeout
        try:
            cycle()
            break
        except TimeoutError:
            timeouts += 1
            assert timeouts < 10
    # One MOVE per folder; each retry found the copies already there and only removed the originals.
    assert [args[1] for args in lost] == ['"Bultenler"', '"Dersler"'] and timeouts == 2
    assert _subjects(fake, "Bultenler") == ["Etkinlik bülteni", "Haftalık bülten"]
    assert _subjects(fake, "Dersler") == ["Ders duyurusu"]
    assert _subjects(fake, "INBOX") == ["Kişisel mail"]
    # The round that finished saw uids up to the last one still in INBOX; uids are never reused.
    assert watch_mail.load_state()["last_uid"] == int(uids[2])
    cycle()  # nothing new: nothing changes
    assert len(fake.boxes["Bultenler"]) == 2 and len(fake.boxes["Dersler"]) == 1


def test_watcher_saves_progress_per_batch(sorter, monkeypatch):
    fake, cycle = sorter
    monkeypatch.setattr(watch_mail, "FETCH_BATCH", 2)
    uids = _arrive(fake)
    original = fake.uid
    moves = []

    def uid(cmd, *args):
        if cmd == "MOVE":
            moves.append(args[0])
            if moves.count(uids[3]) == 1 and args[0] == uids[3]:  # the second batch's first try fails
                raise TimeoutError("The read operation timed out")
        return original(cmd, *args)

    monkeypatch.setattr(fake, "uid", uid)
    with pytest.raises(TimeoutError):
        cycle()
    assert watch_mail.load_state()["last_uid"] == int(uids[1])  # first batch is recorded as done
    cycle()
    assert moves == [uids[0], uids[1], uids[3], uids[3]]  # the retry starts at the second batch
    assert watch_mail.load_state()["last_uid"] == int(uids[3])
    assert _subjects(fake, "INBOX") == ["Kişisel mail"]
