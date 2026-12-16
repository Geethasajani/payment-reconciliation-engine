import hashlib
import hmac
import json
import os
import random
import sys
import time
from collections import Counter

import httpx

URL = "http://127.0.0.1:8000/webhooks/razorpay"
SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET")
if not SECRET:
    sys.exit("Set RAZORPAY_WEBHOOK_SECRET in this terminal first.")

n = int(sys.argv[1]) if len(sys.argv) > 1 else 30
run = int(time.time())

events = []
payments = []
total_sales = 0
total_refunds = 0

for i in range(1, n + 1):
    amount = random.choice([25000, 50000, 75000, 100000, 150000])
    payment_id = f"pay_{run}_{i}"
    payments.append((payment_id, amount))
    total_sales += amount
    events.append((f"evt_{run}_p{i}", {
        "event": "payment.captured",
        "payload": {"payment": {"entity": {
            "id": payment_id, "amount": amount, "order_id": f"order_{run}_{i}"}}}}))

for j, (payment_id, amount) in enumerate(random.sample(payments, k=max(1, n // 5)), 1):
    refund = amount // 4
    total_refunds += refund
    events.append((f"evt_{run}_r{j}", {
        "event": "refund.processed",
        "payload": {"refund": {"entity": {
            "id": f"rfnd_{run}_{j}", "payment_id": payment_id, "amount": refund}}}}))

random.shuffle(events)
deliveries = events + random.sample(events, k=len(events))
random.shuffle(deliveries)

results = Counter()
with httpx.Client() as client:
    for event_id, payload in deliveries:
        body = json.dumps(payload).encode()
        signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        r = client.post(URL, content=body, headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": signature,
            "X-Razorpay-Event-Id": event_id})
        results[r.json().get("status", r.status_code)] += 1

print(f"Sent {len(deliveries)} deliveries ({len(events)} unique events, each replayed once, shuffled)")
print(f"Server said: {dict(results)}")
print("\nAfter the worker finishes, the ledger should show (in INR):")
print(f"  Gateway receivable  {(total_sales - total_refunds) / 100:>12,.2f}")
print(f"  Refunds             {total_refunds / 100:>12,.2f}")
print(f"  Sales revenue       {-total_sales / 100:>12,.2f}")
