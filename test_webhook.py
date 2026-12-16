import hashlib
import hmac
import json
import random

import pytest
from fastapi.testclient import TestClient

from ledger import connect
from main import app

SECRET = "test_secret_123"
URL = "/webhooks/razorpay"


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", SECRET)
    c = connect()
    c.execute("TRUNCATE raw_events RESTART IDENTITY CASCADE")
    c.close()


@pytest.fixture
def client():
    return TestClient(app)


def count_events():
    c = connect()
    n = c.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
    c.close()
    return n


def make_event(n):
    body = json.dumps(
        {"event": "payment.captured", "payload": {"payment": {"entity": {"id": f"pay_{n}", "amount": 100000}}}}
    ).encode()
    return f"evt_{n}", body


def sign(body, secret=SECRET):
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def send(client, event_id, body, signature=None, with_event_id=True):
    headers = {"X-Razorpay-Signature": signature if signature is not None else sign(body),
               "Content-Type": "application/json"}
    if with_event_id:
        headers["X-Razorpay-Event-Id"] = event_id
    return client.post(URL, content=body, headers=headers)


def test_valid_webhook_is_stored(client):
    event_id, body = make_event(1)
    r = send(client, event_id, body)
    assert r.status_code == 200
    assert r.json() == {"status": "received"}
    assert count_events() == 1


def test_duplicate_webhook_is_acknowledged_but_not_stored_twice(client):
    event_id, body = make_event(1)
    send(client, event_id, body)
    r = send(client, event_id, body)
    assert r.status_code == 200
    assert r.json() == {"status": "duplicate"}
    assert count_events() == 1


def test_wrong_signature_is_rejected(client):
    event_id, body = make_event(1)
    r = send(client, event_id, body, signature=sign(body, "wrong_secret"))
    assert r.status_code == 401
    assert count_events() == 0


def test_missing_signature_is_rejected(client):
    event_id, body = make_event(1)
    r = client.post(URL, content=body, headers={"X-Razorpay-Event-Id": event_id})
    assert r.status_code == 401
    assert count_events() == 0


def test_tampered_body_is_rejected(client):
    event_id, body = make_event(1)
    good_signature = sign(body)
    tampered = body.replace(b"100000", b"999999")
    r = send(client, event_id, tampered, signature=good_signature)
    assert r.status_code == 401
    assert count_events() == 0


def test_missing_event_id_is_rejected(client):
    event_id, body = make_event(1)
    r = send(client, event_id, body, with_event_id=False)
    assert r.status_code == 400
    assert count_events() == 0


def test_replay_storm_stores_each_event_exactly_once(client):
    events = [make_event(n) for n in range(1, 6)]
    storm = events * 3
    random.shuffle(storm)
    for event_id, body in storm:
        assert send(client, event_id, body).status_code == 200
    assert count_events() == 5
