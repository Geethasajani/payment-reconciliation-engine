import hashlib
import hmac
import json
import os
import sys

import httpx

URL = "http://127.0.0.1:8000/webhooks/razorpay"
SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET")
if not SECRET:
    sys.exit("Set RAZORPAY_WEBHOOK_SECRET in this terminal first.")


def make_event(n):
    payload = {
        "entity": "event",
        "event": "payment.captured",
        "payload": {"payment": {"entity": {
            "id": f"pay_{n}", "amount": 100000, "currency": "INR", "order_id": f"order_{n}"}}},
    }
    return f"evt_{n}", json.dumps(payload).encode()


def send(event_id, body):
    signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-Razorpay-Signature": signature,
        "X-Razorpay-Event-Id": event_id,
    }
    r = httpx.post(URL, content=body, headers=headers)
    print(f"{event_id}: {r.status_code} {r.json()}")


print("--- sending 3 new events ---")
for n in (1, 2, 3):
    send(*make_event(n))

print("--- replaying the same 3 events ---")
for n in (1, 2, 3):
    send(*make_event(n))

print("--- sending an event with a WRONG signature ---")
event_id, body = make_event(4)
headers = {"Content-Type": "application/json",
           "X-Razorpay-Signature": "this_is_fake", "X-Razorpay-Event-Id": event_id}
r = httpx.post(URL, content=body, headers=headers)
print(f"{event_id}: {r.status_code} {r.json()}")
