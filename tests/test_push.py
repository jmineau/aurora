"""
Notifications from the site: the notifier (channels/push.py).

No push service is reached: the notifier's HTTP call is a fake.  The member
page's routes for them are in test_member.py, the check cycle's part in
test_check_cycle.py.
"""

import json
from types import SimpleNamespace

import pytest
from pywebpush import WebPushException, webpush
from sqlalchemy.orm import sessionmaker

from opennight import channels
from opennight.channels import push
from opennight.config import Settings, settings
from opennight.db import PushDevice, Recipient

ADDR = "ada@example.com"
FCM = "https://fcm.googleapis.com/fcm/send/abc"
APPLE = "https://web.push.apple.com/QGd"


def _refused(status: int) -> WebPushException:
    return WebPushException(
        "Push failed", response=SimpleNamespace(status_code=status, text="no such")
    )


@pytest.fixture()
def notifier(memory_db, monkeypatch):
    """A notifier with keys, on memory_db, whose pushes land in ``.sent``."""
    monkeypatch.setattr(settings, "vapid_private_key", "private")
    monkeypatch.setattr(settings, "vapid_public_key", "public")
    monkeypatch.setattr(settings, "vapid_subject", "mailto:host@example.net")
    n = push.PushNotifier(session_factory=sessionmaker(bind=memory_db.get_bind()))
    n.sent = []
    n.refuse = {}  # endpoint -> the exception its push service answers with

    def post(**call):
        endpoint = call["subscription_info"]["endpoint"]
        if endpoint in n.refuse:
            raise n.refuse[endpoint]
        n.sent.append(call)

    n.post = post
    return n


@pytest.fixture()
def member(memory_db):
    who = Recipient(channel="email", address=ADDR)
    memory_db.add(who)
    memory_db.commit()
    return who


def _device(db, member, endpoint, label="Chrome on Android"):
    device = PushDevice(
        recipient_id=member.id, endpoint=endpoint, p256dh="p", auth="a", label=label
    )
    db.add(device)
    db.commit()
    return device


def _with_real_keys(monkeypatch) -> dict[str, str]:
    """Give the server the key pair that ``opennight push-keys`` prints."""
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        push.main([])
    lines = dict(line.split("=", 1) for line in out.getvalue().split())
    monkeypatch.setattr(settings, "vapid_private_key", lines["VAPID_PRIVATE_KEY"])
    monkeypatch.setattr(settings, "vapid_public_key", lines["VAPID_PUBLIC_KEY"])
    monkeypatch.setattr(settings, "vapid_subject", "mailto:host@example.net")
    return lines


def _device_with_real_keys(db, member, endpoint):
    """A device with keys as a phone's browser would make them."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    phone = ec.generate_private_key(ec.SECP256R1()).public_key()
    device = _device(db, member, endpoint)
    device.p256dh = push._b64(
        phone.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    )
    device.auth = push._b64(b"0123456789abcdef")
    db.commit()
    return device


def test_an_alert_goes_to_every_device_of_the_member_with_a_key_to_answer_it(
    notifier, member, memory_db
):
    other = Recipient(channel="email", address="bob@example.com")
    memory_db.add(other)
    memory_db.commit()
    _device(memory_db, member, FCM)
    _device(memory_db, member, APPLE, "Safari on iPhone")
    _device(memory_db, other, "https://fcm.googleapis.com/fcm/send/bob")

    key = notifier.send(ADDR, "Aurora alert", "N Utah: 72% chance.")

    assert [c["subscription_info"]["endpoint"] for c in notifier.sent] == [FCM, APPLE]
    first = notifier.sent[0]
    assert first["subscription_info"]["keys"] == {"p256dh": "p", "auth": "a"}
    assert json.loads(first["data"]) == {
        "title": "Aurora alert",
        "body": "N Utah: 72% chance.",
        "key": key,
    }
    # Kept two hours for a phone that is off, and shown at once by one asleep.
    assert first["ttl"] == 7200 and first["headers"] == {"Urgency": "high"}
    assert first["vapid_private_key"] == "private"
    assert first["vapid_claims"] == {"sub": "mailto:host@example.net"}
    assert len(key) >= 32
    memory_db.expire_all()
    sent_at = {d.endpoint: d.last_sent_at for d in memory_db.query(PushDevice)}
    assert (
        sent_at[FCM] and sent_at[APPLE] and sent_at[FCM.replace("abc", "bob")] is None
    )


@pytest.mark.parametrize("status", [404, 410])
def test_a_device_its_push_service_no_longer_knows_is_not_tried_again(
    notifier, member, memory_db, status
):
    _device(memory_db, member, FCM)
    _device(memory_db, member, APPLE)
    notifier.refuse[FCM] = _refused(status)

    assert notifier.push(ADDR, {"title": "t"}) == 1
    memory_db.expire_all()
    gone = {d.endpoint: d.gone_at for d in memory_db.query(PushDevice)}
    assert gone[FCM] is not None and gone[APPLE] is None

    del notifier.refuse[FCM]
    notifier.sent.clear()
    notifier.push(ADDR, {"title": "t"})
    assert [c["subscription_info"]["endpoint"] for c in notifier.sent] == [APPLE]


def test_a_push_service_that_is_down_leaves_the_device_for_the_next_alert(
    notifier, member, memory_db
):
    _device(memory_db, member, FCM)
    notifier.refuse[FCM] = _refused(503)
    with pytest.raises(channels.NotifierError, match="HTTP 503 no such"):
        notifier.push(ADDR, {"title": "t"})
    memory_db.expire_all()
    assert memory_db.query(PushDevice).one().gone_at is None


def test_it_fails_when_no_device_took_it_and_never_names_a_device_address(
    notifier, member, memory_db, monkeypatch
):
    _device(memory_db, member, FCM)
    notifier.refuse[FCM] = ConnectionError(f"could not reach {FCM}")
    with pytest.raises(channels.NotifierError) as e:
        notifier.send(ADDR, "s", "b")
    assert str(e.value) == (
        "No device took the notification: Chrome on Android: ConnectionError"
    )
    # Through deliver() it is a failed send like any other channel's.
    monkeypatch.setitem(channels._REGISTRY, "push", notifier)
    delivery = channels.deliver("push", ADDR, "s", "b")
    assert (delivery.ok, delivery.status) == (False, "failed")
    assert FCM not in delivery.error and ADDR not in delivery.error


def test_a_member_without_a_device_is_a_failed_send(notifier, member):
    with pytest.raises(channels.NotifierError, match="no device"):
        notifier.send(ADDR, "s", "b")


def test_without_keys_nothing_is_sent_and_nothing_is_pretended(
    notifier, member, memory_db, monkeypatch
):
    _device(memory_db, member, FCM)
    monkeypatch.setattr(settings, "vapid_private_key", "")
    assert not notifier.enabled
    assert notifier.send(ADDR, "s", "b") is None
    assert notifier.sent == []
    assert channels.enabled_channels()["push"] is False


def test_it_is_not_a_kind_of_subscription(memory_db):
    assert "push" in channels.CHANNELS
    with pytest.raises(ValueError, match="My sky"):
        channels.get_notifier("push").register_recipient(memory_db, ADDR)


@pytest.mark.parametrize(
    ("endpoint", "allowed"),
    [
        (FCM, True),
        (APPLE, True),
        ("https://updates.push.services.mozilla.com/wpush/v2/gAAA", True),
        ("https://wns2-by3p.notify.windows.com/w/?token=x", True),
        ("http://fcm.googleapis.com/fcm/send/abc", False),  # not https
        ("https://fcm.googleapis.com:8443/fcm/send/abc", False),
        ("https://192.168.8.2/admin", False),  # a machine on the host's network
        ("https://fcm.googleapis.com.example.net/x", False),
        ("https://examplepush.apple.com/x", False),
        ("https://fcm.googleapis.com@192.168.8.2/x", False),
        ("https://[::1/x", False),
        ("", False),
        ("https://fcm.googleapis.com:443/fcm/send/abc", True),
        ("https://fcm.googleapis.com", True),
        # Read one way by a careful parser and another by the HTTP client, which
        # took these two to 192.168.8.1 and to 127.0.0.1.
        ("https://192.168.8.1\\.push.apple.com/x", False),
        ("https://127.0.0.1\\@fcm.googleapis.com/x", False),
        ("https://fcm.googleapis.com/x\\y", False),  # a backslash anywhere
        ("https://user@fcm.googleapis.com/x", False),
        ("https://user:pw@fcm.googleapis.com/x", False),
        ("https://fcm.googleapis.com:/x", False),
        ("https://fcm.googleapis.com:80/x", False),
        ("https://fcm.googleapis.com /x", False),
        ("https://fcm.googleapis.com/x y", False),
        (" https://fcm.googleapis.com/x", False),
        ("https://fcm.googleapis.com/x\n", False),
        ("https://fcm.googleapis.com/x\t", False),
        ("https://fcm.googleapis.com/\x00", False),
        ("https://fcm.googleapis.com/x\x7f", False),
        ("https://fcm.googleapis.com/é", False),
        ("https://fcm.googleapis.com?x", False),  # no path before the query
        ("https://fcm.googleapis.com#x", False),
        ("https://FCM.googleapis.com/x", False),  # a browser gives it in small letters
        ("HTTPS://fcm.googleapis.com/x", False),
        ("https://fcm.googleapis.com%2e192.168.8.1/x", False),
        ("https://fcm_googleapis.com/x", False),
        ("https://[fe80::1].push.apple.com/x", False),
        ("https:///fcm.googleapis.com/x", False),
        ("https:fcm.googleapis.com/x", False),
        ("https://.push.apple.com/x", False),  # a host that is only the ending
        ("https://-x.push.apple.com/x", False),
    ],
)
def test_only_a_browsers_push_service_is_an_address_to_send_to(endpoint, allowed):
    assert push.is_push_service(endpoint) is allowed


def test_an_address_is_checked_again_when_it_is_sent_to(notifier, member, memory_db):
    """A row from before the check, or put there by hand, is not trusted."""
    _device(memory_db, member, "https://192.168.8.1\\.push.apple.com/x", "By hand")
    _device(memory_db, member, FCM)
    assert notifier.push(ADDR, {"title": "t"}) == 1
    assert [c["subscription_info"]["endpoint"] for c in notifier.sent] == [FCM]
    memory_db.expire_all()
    gone = {d.label: d.gone_at for d in memory_db.query(PushDevice)}
    assert gone["By hand"] is not None and gone["Chrome on Android"] is None


def test_a_redirect_from_a_push_service_is_not_followed(
    member, memory_db, monkeypatch, tmp_path
):
    """The real library and the real HTTP client, on a connection that is a stand-in."""
    import requests
    from requests.adapters import BaseAdapter

    asked = []

    class Redirecting(BaseAdapter):
        def send(self, request, **_):
            asked.append(request.url)
            answer = requests.Response()
            answer.status_code = 307
            answer.headers["Location"] = "http://192.168.8.1:8123/api/x"
            answer.url, answer.request = request.url, request
            return answer

        def close(self):
            pass

    def http():
        session = push._session()
        session.adapters.clear()
        session.mount("https://", Redirecting())
        session.mount("http://", Redirecting())
        return session

    monkeypatch.chdir(tmp_path)
    _with_real_keys(monkeypatch)
    _device_with_real_keys(memory_db, member, FCM)
    notifier = push.PushNotifier(
        session_factory=sessionmaker(bind=memory_db.get_bind()), http=http
    )
    with pytest.raises(channels.NotifierError, match="TooManyRedirects|HTTP 307"):
        notifier.push(ADDR, {"title": "t"})
    # One request, to the push service: nothing went where the answer pointed.
    assert asked == [FCM]
    # A failed send, and the device is tried again at the next alert.
    memory_db.expire_all()
    assert memory_db.query(PushDevice).one().gone_at is None


def test_a_send_that_was_taken_counts_when_noting_it_fails(
    notifier, member, memory_db, monkeypatch
):
    """The phone may show it already: its key must still reach the alert."""
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session as OrmSession

    _device(memory_db, member, FCM)

    def locked(self):
        raise OperationalError(
            "UPDATE push_devices", {}, Exception("database is locked")
        )

    monkeypatch.setattr(OrmSession, "commit", locked)
    assert notifier.push(ADDR, {"title": "t"}) == 1


def test_the_key_pair_the_command_prints_signs_and_encrypts_a_push(
    notifier, member, memory_db, monkeypatch, tmp_path
):
    """The real library, stopped before it sends (``curl=True``)."""
    monkeypatch.chdir(tmp_path)  # where it leaves the encrypted body
    lines = _with_real_keys(monkeypatch)
    assert list(lines) == ["VAPID_PRIVATE_KEY", "VAPID_PUBLIC_KEY"]
    # The public half as a browser takes it: 65 bytes, base64url without padding.
    assert len(lines["VAPID_PUBLIC_KEY"]) == 87 and "=" not in lines["VAPID_PUBLIC_KEY"]
    _device_with_real_keys(memory_db, member, FCM)
    commands = []
    notifier.post = lambda **call: commands.append(webpush(curl=True, **call))

    notifier.send(ADDR, "Aurora alert", "N Utah: 72% chance.")

    (command,) = commands
    assert FCM in command and "vapid t=" in command and "aes128gcm" in command


def test_the_three_key_settings_go_together():
    with pytest.raises(ValueError, match="VAPID_PRIVATE_KEY, VAPID_PUBLIC_KEY"):
        Settings(vapid_private_key="x", _env_file=None)
    with pytest.raises(ValueError, match="mailto: or https://"):
        Settings(
            vapid_private_key="x",
            vapid_public_key="y",
            vapid_subject="host@example.net",
            _env_file=None,
        )
    on = Settings(
        vapid_private_key="x",
        vapid_public_key="y",
        vapid_subject="mailto:host@example.net",
        _env_file=None,
    )
    assert on.push_enabled and not Settings(_env_file=None).push_enabled


def test_a_server_without_the_keys_does_not_call_notifications_collect_only(
    api, caplog
):
    """Nothing is logged in their place: the alert goes as the email alone."""
    # ``api``: without it the start would open the real database and run a check.
    from fastapi.testclient import TestClient

    import opennight.main as main

    caplog.clear()
    with TestClient(main.app):
        pass
    assert "Channel 'email' not configured – collect-only" in caplog.text
    assert "'push'" not in caplog.text
    # /health says what really sends, and this does not.
    assert api.get("/health").json()["channels"]["push"] is False
