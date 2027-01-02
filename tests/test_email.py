"""
Email channel.

Address validation, SMTP send (stub server, no network), collect-only mode,
settings validation, and Y/N replies read from the mailbox.
"""

import datetime as dt
import email
import email.policy
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import getaddresses

import pytest

from opennight import channels
from opennight.channels import email as email_channel
from opennight.channels import inbox
from opennight.channels.base import NotifierError
from opennight.config import Settings
from opennight.db import AlertLog, Observation, Recipient, Subscription, utcnow

ADDR = "friend@example.com"


# ── Address handling ──────────────────────────────────────────────────────────


class TestNormalize:
    def test_lowercases_and_strips(self):
        assert channels.normalize_recipient("email", "  Friend@Example.COM ") == ADDR

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "friend",
            "friend@",
            "@example.com",
            "a@b",
            "a b@example.com",
            "a@example.com\nBcc: x@y.com",
            "Name <a@example.com>",
            "a@@example.com",
        ],
    )
    def test_rejects(self, raw):
        with pytest.raises(ValueError, match="plain address"):
            channels.normalize_recipient("email", raw)

    def test_mask_keeps_first_letter_and_domain(self):
        assert channels.mask_recipient(ADDR) == "f...@example.com"


# ── Sending ───────────────────────────────────────────────────────────────────


class FakeSMTP:
    instances: list["FakeSMTP"] = []
    fail_login = False

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.context = None
        self.started_tls = False
        self.logged_in = None
        self.sent: list[EmailMessage] = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.started_tls = True
        self.context = context

    def login(self, user, password):
        if self.fail_login:
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")
        self.logged_in = (user, password)

    def send_message(self, msg):
        self.sent.append(msg)


class FakeSMTPSSL(FakeSMTP):
    # Only SMTP_SSL takes the context when it connects; SMTP takes it in starttls.
    def __init__(self, host, port, timeout=None, context=None):
        super().__init__(host, port, timeout)
        self.context = context


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.instances = []
    FakeSMTP.fail_login = False
    monkeypatch.setattr(email_channel.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(email_channel.smtplib, "SMTP_SSL", FakeSMTPSSL)
    cfg = Settings(
        smtp_host="smtp.example.com", smtp_user="aurora@example.com", smtp_password="pw"
    )
    monkeypatch.setattr(email_channel, "settings", cfg)
    return cfg


class TestSend:
    def test_sends_alert_with_reply_to(self, smtp):
        mid = channels.get_notifier("email").send(
            ADDR, "Aurora alert", "OpenNight aurora alert, N Utah: 72% chance."
        )
        conn = FakeSMTP.instances[0]
        assert (conn.host, conn.port) == ("smtp.example.com", 587)
        assert conn.started_tls and conn.logged_in == ("aurora@example.com", "pw")
        (msg,) = conn.sent
        assert msg["To"] == ADDR and msg["From"] == "aurora@example.com"
        assert (
            msg["Reply-To"] == "aurora@example.com" and msg["Subject"] == "Aurora alert"
        )
        assert (
            msg.get_content().strip() == "OpenNight aurora alert, N Utah: 72% chance."
        )
        assert mid == msg["Message-ID"] and mid.endswith("@example.com>")

    def test_an_alert_carries_the_link_that_stops_it(self, smtp):
        url = "https://aurora.example.net/api/member/unsubscribe/" + "A-_b" * 11
        body = "OpenNight aurora alert, N Utah: 72% chance. Saw it? Reply Y or N"
        channels.deliver("email", ADDR, "Aurora alert", body, url)
        channels.deliver("email", ADDR, "Aurora alert", body)
        with_link, without = (
            FakeSMTP.instances[0].sent[0],
            FakeSMTP.instances[1].sent[0],
        )
        # As sent: a long link must not be folded into encoded words.
        wire = with_link.as_bytes().decode().splitlines()
        assert f"List-Unsubscribe: <{url}>" in wire
        assert "List-Unsubscribe-Post: List-Unsubscribe=One-Click" in wire
        assert with_link.get_content() == (
            f"{body}\n\nStop these emails: "
            f"https://aurora.example.net/account#stop={'A-_b' * 11}\n"
        )
        assert without.get_content() == f"{body}\n"
        assert "List-Unsubscribe" not in without
        assert "List-Unsubscribe-Post" not in without

    def test_smtp_from_overrides_user(self, smtp, monkeypatch):
        monkeypatch.setattr(
            email_channel,
            "settings",
            smtp.model_copy(update={"smtp_from": "alerts@example.com"}),
        )
        channels.get_notifier("email").send(ADDR, "s", "b")
        assert FakeSMTP.instances[0].sent[0]["From"] == "alerts@example.com"

    @pytest.mark.parametrize("port", [587, 465])
    def test_the_servers_certificate_is_checked(self, smtp, monkeypatch, port):
        # smtplib's own default accepts any certificate.
        monkeypatch.setattr(
            email_channel, "settings", smtp.model_copy(update={"smtp_port": port})
        )
        channels.get_notifier("email").send(ADDR, "s", "b")
        context = FakeSMTP.instances[0].context
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname

    def test_smtp_from_may_carry_a_name(self, smtp, monkeypatch):
        monkeypatch.setattr(
            email_channel,
            "settings",
            smtp.model_copy(update={"smtp_from": "OpenNight <alerts@example.com>"}),
        )
        mid = channels.get_notifier("email").send(ADDR, "s", "b")
        msg = FakeSMTP.instances[0].sent[0]
        (sender,) = msg["From"].addresses
        assert (sender.display_name, sender.addr_spec) == (
            "OpenNight",
            "alerts@example.com",
        )
        assert msg["Reply-To"] == "OpenNight <alerts@example.com>"
        # The id is built from the address's domain: built from "example.com>" it is
        # only valid because Python repairs it, and the header records that defect.
        assert mid.endswith("@example.com>") and not msg["Message-ID"].defects
        # smtplib takes the envelope sender from this header.
        assert getaddresses([msg["From"]])[0][1] == "alerts@example.com"

    def test_port_465_uses_implicit_tls(self, smtp, monkeypatch):
        monkeypatch.setattr(
            email_channel, "settings", smtp.model_copy(update={"smtp_port": 465})
        )
        channels.get_notifier("email").send(ADDR, "s", "b")
        conn = FakeSMTP.instances[0]
        assert isinstance(conn, FakeSMTPSSL) and not conn.started_tls

    def test_smtp_failure_is_a_notifier_error(self, smtp):
        FakeSMTP.fail_login = True
        with pytest.raises(NotifierError, match="SMTP send failed"):
            channels.get_notifier("email").send(ADDR, "s", "b")

    def test_deliver_reports_failure_without_raising(self, smtp):
        FakeSMTP.fail_login = True
        result = channels.deliver("email", ADDR, "s", "b")
        assert not result.ok and "SMTP send failed" in result.error

    def test_collect_only_logs_and_returns_none(self, monkeypatch, caplog):
        monkeypatch.setattr(email_channel, "settings", Settings())
        monkeypatch.setattr(
            email_channel.smtplib,
            "SMTP",
            lambda *a, **k: pytest.fail("must not connect"),
        )
        with caplog.at_level("INFO"):
            assert channels.get_notifier("email").send(ADDR, "s", "the body") is None
        assert "Would have sent" in caplog.text and "the body" in caplog.text
        assert channels.deliver("email", ADDR, "s", "b").ok


class TestSettings:
    def test_all_or_none(self):
        assert not Settings().email_enabled
        assert Settings(smtp_host="h", smtp_user="u", smtp_password="p").email_enabled
        with pytest.raises(ValueError, match="SMTP_HOST, SMTP_USER, SMTP_PASSWORD"):
            Settings(smtp_host="h")


# ── Replies ───────────────────────────────────────────────────────────────────


class FakeImap:
    """Filters SEARCH ... FROM "<addr>" so only that sender's unseen mail matches."""

    def __init__(self, messages: dict[bytes, EmailMessage]):
        self.messages = {uid: m.as_bytes() for uid, m in messages.items()}
        self.senders = {uid: m["From"] for uid, m in messages.items()}
        self.seen: set[bytes] = set()

    def select(self, folder):
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "SEARCH":
            if "garmin.com" in " ".join(str(a) for a in args):
                return "OK", [b""]
            wanted = args[-1].strip('"')
            uids = [
                u
                for u, frm in self.senders.items()
                if wanted in frm and u not in self.seen
            ]
            return "OK", [b" ".join(uids)]
        if command == "FETCH":
            return "OK", [
                (b"1 (UID " + args[0] + b" BODY[] {n}", self.messages[args[0]]),
                b")",
            ]
        if command == "STORE":
            self.seen.add(args[0])
            return "OK", [b""]
        raise AssertionError(command)

    def logout(self):
        pass


# As Fastmail writes it (seen 2027-01-02); the last of its four headers.
CONFIRMED = (
    "mx-08.example.net; dkim2=none (no signatures found); "
    "dkim=pass (2048-bit rsa key sha256) header.d=example.com header.i=@example.com "
    "header.b=abc header.a=rsa-sha256 header.s=1; "
    "dmarc=pass policy.published-domain-policy=none "
    "(p=none,sp=quarantine,d=none,d.eval=none) policy.policy-from=p "
    "header.from=example.com; spf=pass smtp.mailfrom=friend@example.com"
)


def reply(
    text: str, sender: str = ADDR, date: str | None = None, auth: str | None = None
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = f"Friend <{sender}>"
    msg["To"] = "aurora@example.com"
    msg["Subject"] = "Re: Aurora alert"
    if date:
        msg["Date"] = date
    msg["Authentication-Results"] = CONFIRMED if auth is None else auth
    msg.set_content(
        f"{text}\n\nOn Sat, Aurora wrote:\n> OpenNight aurora alert, N Utah: 72% chance."
    )
    return msg


@pytest.fixture
def poll(memory_db, monkeypatch):
    monkeypatch.setattr(memory_db, "close", lambda: None)

    def run(imap):
        return inbox.poll_once(connect=lambda: imap, session_factory=lambda: memory_db)

    return run


def _email_sub(db, address=ADDR, active=True):
    sub = Subscription(
        channel="email",
        recipient=address,
        address="N Utah",
        lat=41.7,
        lon=-111.8,
        active=active,
    )
    db.add(sub)
    db.commit()
    snap = AlertLog(
        subscription_id=sub.id,
        checked_at=utcnow() - dt.timedelta(minutes=30),
        visibility_score=70.0,
        alerted=True,
    )
    db.add(snap)
    db.commit()
    return sub, snap


class TestEmailReplies:
    def test_yes_reply_records_linked_observation(self, memory_db, poll):
        sub, snap = _email_sub(memory_db)
        imap = FakeImap({b"3": reply("Y - saw green arcs")})
        assert [r.action for r in poll(imap)] == ["observation"]
        obs = memory_db.query(Observation).one()
        assert obs.source == "email_reply" and obs.saw_aurora is True
        assert obs.recipient == ADDR and obs.phone is None
        assert obs.alert_log_id == snap.id and obs.subscription_id == sub.id
        assert imap.seen == {b"3"}

    def test_no_reply(self, memory_db, poll):
        _email_sub(memory_db)
        poll(FakeImap({b"3": reply("no, clouded out")}))
        assert memory_db.query(Observation).one().saw_aurora is False

    def test_reply_date_is_observed_at(self, memory_db, poll):
        _email_sub(memory_db)
        poll(FakeImap({b"3": reply("Y", date="Sat, 07 Nov 2026 03:10:00 +0000")}))
        assert memory_db.query(Observation).one().observed_at == dt.datetime(
            2026, 11, 7, 3, 10
        )

    def test_html_reply_with_a_style_block(self, memory_db, poll):
        _email_sub(memory_db)
        msg = reply("")
        msg.set_content(
            "<html><head><title>Re: Aurora alert</title>\n"
            "<style>P {margin-top:0;}</style></head>"
            "<body><STYLE>div {color:red}</STYLE><p>Y</p></body></html>",
            subtype="html",
        )
        imap = FakeImap({b"3": msg})
        assert [r.action for r in poll(imap)] == ["observation"]
        assert memory_db.query(Observation).one().saw_aurora is True

    @pytest.mark.parametrize(("answer", "saw"), [("Y", True), ("n", False)])
    def test_reply_that_quotes_the_stop_link(self, memory_db, poll, answer, saw):
        _email_sub(memory_db)
        msg = reply("")
        msg.set_content(
            f"{answer}\n\nOn Sat, Aurora wrote:\n"
            "> OpenNight aurora alert, N Utah: 72% chance. Saw it? Reply Y or N\n>\n"
            "> Stop these emails: https://aurora.example.net/account#stop=tok\n"
        )
        assert [r.action for r in poll(FakeImap({b"3": msg}))] == ["observation"]
        assert memory_db.query(Observation).one().saw_aurora is saw

    # Python does not know the first, and cannot read a text with the other two.
    @pytest.mark.parametrize("charset", ["unknown-8bit", "idna", "undefined"])
    def test_reply_in_a_charset_python_cannot_read(self, memory_db, poll, charset):
        _email_sub(memory_db)
        msg = reply("Y")
        msg.set_param("charset", charset)
        imap = FakeImap({b"3": msg})
        assert [r.action for r in poll(imap)] == ["observation"]
        assert memory_db.query(Observation).one().saw_aurora is True
        assert imap.seen == {b"3"}

    def test_not_a_yes_no_is_marked_seen_without_a_label(self, memory_db, poll):
        _email_sub(memory_db)
        imap = FakeImap({b"3": reply("thanks, will look tonight")})
        assert [r.action for r in poll(imap)] == ["message"]
        assert memory_db.query(Observation).count() == 0 and imap.seen == {b"3"}

    def test_other_senders_are_left_alone(self, memory_db, poll):
        _email_sub(memory_db)
        imap = FakeImap({b"3": reply("Y", sender="stranger@example.org")})
        assert poll(imap) == []
        assert memory_db.query(Observation).count() == 0 and imap.seen == set()

    def test_lookalike_sender_is_not_trusted(self, memory_db, poll):
        # IMAP FROM matches substrings: notfriend@example.com contains friend@example.com.
        _email_sub(memory_db)
        imap = FakeImap({b"3": reply("Y", sender="notfriend@example.com")})
        assert poll(imap) == []
        assert memory_db.query(Observation).count() == 0 and imap.seen == set()

    def test_inactive_subscription_is_not_polled(self, memory_db, poll):
        _email_sub(memory_db, active=False)
        assert poll(FakeImap({b"3": reply("Y")})) == []
        assert memory_db.query(Observation).count() == 0

    def test_a_reply_after_stopping_the_alerts_still_counts(self, memory_db, poll):
        """Alerted, then paused or stopped by the link: the answer to that alert is read."""
        sub, snap = _email_sub(memory_db, active=False)
        sub.last_alerted_at = snap.checked_at
        memory_db.commit()
        assert [r.action for r in poll(FakeImap({b"3": reply("N")}))] == ["observation"]
        assert memory_db.query(Observation).one().alert_log_id == snap.id
        # Not for ever: only while a reply would still link to the alert.
        memory_db.query(Observation).delete()
        sub.last_alerted_at = utcnow() - dt.timedelta(hours=25)
        memory_db.commit()
        assert poll(FakeImap({b"4": reply("N")})) == []

    def test_a_closed_account_is_not_read_after_its_last_alert(self, memory_db, poll):
        sub, snap = _email_sub(memory_db, active=False)
        sub.last_alerted_at = snap.checked_at
        who = Recipient(channel="email", address=sub.recipient, barred_at=utcnow())
        memory_db.add(who)
        memory_db.flush()
        sub.recipient_id = who.id
        memory_db.commit()
        assert poll(FakeImap({b"3": reply("Y")})) == []
        assert memory_db.query(Observation).count() == 0

    def test_only_the_start_of_a_huge_mail_is_read(self, monkeypatch):
        tags = "<p>Y</p>" + "<b></b>" * 300_000  # 2 MB
        msg = EmailMessage()
        msg.set_content(tags, subtype="html")
        fed = []
        feed = inbox._HtmlText.feed
        monkeypatch.setattr(
            inbox._HtmlText, "feed", lambda self, s: (fed.append(len(s)), feed(self, s))
        )
        assert inbox.parse_reply(inbox.message_text(msg)) is True
        assert fed == [inbox._TEXT_BYTES]


def confirmed(*fields: str, address: str = ADDR) -> bool:
    """Whether a mail with these Authentication-Results, the top one first, is from *address*."""
    lines = "".join(f"Authentication-Results: {f}\r\n" for f in fields)
    raw = f"{lines}From: {address}\r\n\r\nY".encode()
    return inbox.sender_confirmed(
        email.message_from_bytes(raw, policy=email.policy.default), address
    )


class TestSenderConfirmed:
    """Anyone can write any address into From; the mail provider says who sent it."""

    def test_an_unconfirmed_reply_is_not_counted(self, memory_db, poll, caplog):
        _email_sub(memory_db)
        forged = reply("Y", auth="mx; dmarc=fail header.from=example.com")
        imap = FakeImap({b"3": forged})
        assert [r.action for r in poll(imap)] == ["ignored"]
        assert memory_db.query(Observation).count() == 0
        assert imap.seen == {b"3"}  # once is enough: the header does not change
        assert "did not confirm its sender" in caplog.text

    @pytest.mark.parametrize(
        "line", ["From: a@example.com", "From : a@example.com", "From\t: a@example.com"]
    )
    @pytest.mark.parametrize("place", ["first", "middle", "last"])
    def test_a_mail_with_two_senders_is_not_counted(self, memory_db, poll, line, place):
        _email_sub(memory_db)
        imap = FakeImap({b"3": reply("Y")})
        head, _, body = imap.messages[b"3"].partition(b"\n\n")
        lines = head.split(b"\n")
        at = {"first": 0, "middle": 2, "last": len(lines)}[place]
        lines.insert(at, line.encode())
        imap.messages[b"3"] = b"\n".join(lines) + b"\n\n" + body
        poll(imap)
        assert memory_db.query(Observation).count() == 0

    @pytest.mark.parametrize(
        "head",
        [
            # A lone carriage return ends the headers for Python alone.
            "Subject: a\rFrom: x@evil.org\r\rY",
            "no header",
            "From: " + '"' * 20_000,
            "From: " + "(" * 400,
            "Content-Type: " + "(" * 900,
            "Content-Type: text/plain; " + "a;" * 2_000,
            "Content-Type: text/plain;\n " + "a;\n " * 2_000 + "a",
            "X: " + "a" * 300_000,
            # In a part of the body, and behind a lone carriage return there.
            'Content-Type: multipart/mixed; boundary="b"\n\n--b\nContent-Type: '
            + "(" * 900,
            'Content-Type: multipart/mixed; boundary="b"\n\n--b\rContent-Type: '
            + "(" * 900,
            'Content-Type: multipart/mixed; boundary="b"\n\n'
            + ("--b\nContent-Type: text/plain; " + "a;" * 200 + "\n\n") * 100,
        ],
    )
    def test_a_hostile_mail_does_not_keep_the_next_one_from_being_read(
        self, memory_db, poll, head
    ):
        _email_sub(memory_db)
        imap = FakeImap({b"3": reply("Y"), b"4": reply("Y")})
        imap.messages[b"3"] = head.encode() + b"\n" + imap.messages[b"3"]
        start = time.perf_counter()
        assert [r.action for r in poll(imap)] == ["observation"]
        assert time.perf_counter() - start < 2
        assert imap.seen == {b"3", b"4"}
        assert memory_db.query(Observation).count() == 1

    def test_a_mail_the_parser_fails_on_does_not_keep_the_next_one_from_being_read(
        self, memory_db, poll, monkeypatch
    ):
        _email_sub(memory_db)
        parse = email.message_from_bytes

        def fails_on_the_first(raw, **kw):
            if b"Subject: broken" in raw:
                raise IndexError
            return parse(raw, **kw)

        monkeypatch.setattr(email, "message_from_bytes", fails_on_the_first)
        broken = reply("Y")
        broken.replace_header("Subject", "broken")
        imap = FakeImap({b"3": broken, b"4": reply("Y")})
        assert [r.action for r in poll(imap)] == ["observation"]
        assert imap.seen == {b"4"}

    def test_a_reply_with_many_attachments_is_counted(self, memory_db, poll):
        _email_sub(memory_db)
        mail = reply("Y")
        for n in range(20):
            name = f"a picture of the aurora with a long name {n}.jpg"
            mail.add_attachment(b"x", maintype="image", subtype="jpeg", filename=name)
        imap = FakeImap({b"3": mail})
        assert [r.action for r in poll(imap)] == ["observation"]

    @pytest.mark.parametrize(
        ("sender", "counts"),
        [
            (f"{ADDR};.evil.org", False),
            (f"{ADDR}(.evil.org", False),
            (f"{ADDR} <x@evil.org>", False),
            (f"<{ADDR}>;.evil.org", False),
            (ADDR.upper(), True),
            (f'"Friend, A." <{ADDR}> ', True),
        ],
    )
    def test_a_from_line_that_can_be_read_in_two_ways_is_not_counted(
        self, memory_db, sender, counts
    ):
        _email_sub(memory_db)
        raw = f"Authentication-Results: {CONFIRMED}\nFrom: {sender}\n\nY".encode()
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        result = inbox._process_email_reply(memory_db, msg, ADDR)
        # None where Python finds no address in the line, else "ignored".
        assert (result is not None and result.action == "observation") is counts
        assert memory_db.query(Observation).count() == counts

    @pytest.mark.parametrize(
        "fields",
        [
            (CONFIRMED,),
            # Fastmail's others come first; the last came with the mail.
            (
                "mx-08.example.net; x-csa=none; x-me-sender=none",
                "mx-08.example.net; bimi=skipped (DMARC Policy is not at enforcement)",
                CONFIRMED,
                "dkim=none (message not signed) header.d=none;dmarc=none action=none "
                "header.from=example.com;",
            ),
            # Folded, in capitals, with a version.
            (
                "MX.example.net 1;\r\n\tDMARC=Pass (p=none (sp=none))"
                "\r\n\theader.from=Example.com",
            ),
            # Microsoft's names no server.
            (
                "spf=pass smtp.mailfrom=x; dmarc=pass action=none header.from=example.com;",
            ),
            (
                "mx; dmarc=pass action=none header.from=example.com;compauth=pass reason=100",
            ),
            # What an earlier server found, repeated in a comment.
            (
                "mx; arc=pass (i=1 spf=pass dmarc=pass fromdomain=example.com); "
                "dmarc=pass (p=NONE) header.from=example.com",
            ),
            (
                "mx; arc=pass (0 oda=1 dmarc=[1,1,header.from=example.com]); "
                'dmarc=pass header.from="example.com"',
            ),
            # OpenDKIM quotes the signature; a value may have "=" in it.
            (
                'mx; dkim=pass (2048-bit key; unprotected) header.d=x.org header.b="a/b"; '
                'spf=pass smtp.mailfrom="b=c@x.org"; dmarc=pass header.from=example.com',
            ),
            ("mx; x-dmarc=fail; dmarc=pass header.from=example.com",),
            ("mx; dmarc=pass x-header.from=x.org header.from=example.com",),
            # Two programs of one server, in either order.
            ("mx; dmarc=pass header.from=example.com", "mx; dkim=pass header.d=x.org"),
            ("mx; dkim=pass header.d=x.org", "mx; dmarc=pass header.from=example.com"),
        ],
    )
    def test_confirmed(self, fields):
        assert confirmed(*fields)

    @pytest.mark.parametrize(
        "fields",
        [
            (),
            ("",),
            ("mx; none",),
            ("mx; spf=pass smtp.mailfrom=friend@example.com",),
            ("mx; dmarc=fail header.from=example.com",),
            ("mx; dmarc=none header.from=example.com",),
            ("mx; dmarc=bestguesspass header.from=example.com",),
            ("mx; dmarc=pass",),
            ("mx; dkim=pass header.d=example.com; dmarc=fail header.from=example.com",),
            # The provider wrote no DMARC result, and the sender tries to.
            ("mx; dkim=pass header.s=/dmarc=pass/header.from=example.com",),
            (
                'mx; spf=pass smtp.mailfrom="; dmarc=pass header.from=example.com ;"@x.org',
            ),
            (
                r'mx; spf=pass smtp.mailfrom="a=\"; dmarc=pass header.from=example.com ;"',
            ),
            ('mx; dkim=pass header.i="; dmarc=pass header.from=example.com ;"@x.org',),
            ('mx; spf=pass (of "a); dmarc=pass header.from=example.com (b"@x.org)',),
            (
                "mx; spf=pass smtp.mailfrom==?utf-8?q?=3B_dmarc=3Dpass_header=2Efrom"
                "=3Dexample=2Ecom_=3B?=@x.org",
            ),
            (
                "spf.local; spf=pass smtp.helo=/dmarc=pass/header.from=example.com",
                "mx; dmarc=fail header.from=example.com",
            ),
            # Passed, for another domain.
            ("mx; dmarc=pass header.from=evil.org",),
            ("mx; dmarc=pass header.from=example.com.evil.org",),
            ("mx; dmarc=pass header.from=example.com(.evil.org",),
            ("mx; dmarc=pass header.from=example.com@evil.org",),
            ("mx; dmarc=pass header.from=sub.example.com",),
            # Made up by the sender, so below the provider's.
            ("mx; dmarc=fail header.from=example.com", CONFIRMED),
            (
                "mx; dmarc=fail header.from=example.com",
                "mx; dmarc=pass header.from=example.com",
            ),
            ("mx; spf=fail", CONFIRMED),
            # Hidden in what the sender may choose: the mailbox, quoted, with an
            # escape, encoded or ending a comment; the selector; the HELO name.
            *(
                (f"mx; spf=pass {chosen}; dmarc={real}",)
                for real in (
                    "fail header.from=example.com",
                    "pass header.from=evil.org",
                )
                for chosen in (
                    'smtp.mailfrom="; dmarc=pass header.from=example.com ;"@evil.org',
                    r'smtp.mailfrom="\"; dmarc=pass header.from=example.com ;"@evil.org',
                    "smtp.mailfrom==?utf-8?q?=3B_dmarc=3Dpass_header=2Efrom"
                    "=3Dexample=2Ecom_=3B?=@evil.org",
                    '(domain of "a); dmarc=pass header.from=example.com (b"@evil.org)',
                    "header.s=header.from=example.com header.d=example.com",
                )
            ),
            (
                'mx; x-ptr=fail smtp.helo="; dmarc=pass header.from=example.com"',
                "mx; dmarc=fail header.from=example.com",
            ),
        ],
    )
    def test_not_confirmed(self, fields):
        assert not confirmed(*fields)

    def test_a_huge_header_does_not_hold_up_the_server(self):
        start = time.perf_counter()
        for text in (
            "(",
            '"',
            r"\(",
            r'"\"',
            "a (",
            "dmarc=",
            "header.from=",
            ";",
            "=",
        ):
            confirmed("mx; dkim=pass " + text * 50_000)
        confirmed(*["mx; dmarc=pass header.from=example.com"] * 5_000)
        assert time.perf_counter() - start < 2
