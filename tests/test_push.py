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
    ],
)
def test_only_a_browsers_push_service_is_an_address_to_send_to(endpoint, allowed):
    assert push.is_push_service(endpoint) is allowed


def test_the_key_pair_the_command_prints_signs_and_encrypts_a_push(
    capsys, notifier, member, memory_db, monkeypatch, tmp_path
):
    """The real library, stopped before it sends (``curl=True``)."""
    monkeypatch.chdir(tmp_path)  # where it leaves the encrypted body
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    push.main([])
    lines = dict(line.split("=", 1) for line in capsys.readouterr().out.split())
    assert list(lines) == ["VAPID_PRIVATE_KEY", "VAPID_PUBLIC_KEY"]
    # The public half as a browser takes it: 65 bytes, base64url without padding.
    assert len(lines["VAPID_PUBLIC_KEY"]) == 87 and "=" not in lines["VAPID_PUBLIC_KEY"]
    monkeypatch.setattr(settings, "vapid_private_key", lines["VAPID_PRIVATE_KEY"])
    # A phone's own keys, as its browser would make them.
    phone = ec.generate_private_key(ec.SECP256R1()).public_key()
    device = _device(memory_db, member, FCM)
    device.p256dh = push._b64(
        phone.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    )
    device.auth = push._b64(b"0123456789abcdef")
    memory_db.commit()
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
