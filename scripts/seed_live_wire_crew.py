"""Seed the Live Wire Crew demo bot (EVA showcase site).

Synthetic tenant + bot for the demo website at /demo/live-wire-crew/: rebranded
appearance (electrician yellow, teaser bubbles), 8 electrician FAQs, a verified
origin for the site host. Mirrors scripts/seed_widget_bot.py: the API creates the
tenant/bot/FAQ versions; the domain row is inserted directly (verification needs a
TXT record, and the demo host is our own box).

Usage: python scripts/seed_live_wire_crew.py --base http://127.0.0.1 --origin http://100.112.196.48
Prints: bot_id public_id
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid

import httpx
import psycopg

BOT_NAME = "Live Wire Crew"
WELCOME = "Hi! Ask me about service hours, emergency callouts, panel upgrades or pricing."
APPEARANCE = {
    "primaryColor": "#f5c400",
    "position": "bottom-right",
    "headerText": "Live Wire Crew",
    "teaserGreeting": "Hey there \U0001f44b",
    "teaserQuestion": "How can I help you today?",
}
FAQS = [
    ("What are your service hours?",
     "Live Wire Crew answers the phone Monday to Friday, 7am to 7pm, and Saturday 8am "
     "to 2pm local time. Emergency callouts are available 24/7."),
    ("Do you offer emergency callouts?",
     "Yes. We run a 24/7 emergency line for outages, burning smells, sparking outlets "
     "and exposed wiring. A licensed electrician is dispatched the same day, usually "
     "within two hours."),
    ("Do you install EV chargers?",
     "Yes. We install and commission Level 2 home EV chargers, including the dedicated "
     "circuit, permit filing and inspection. Most installs take one day."),
    ("Can you upgrade an old electrical panel?",
     "Yes. We replace undersized and outdated panels and install new ones to current "
     "code, including the subpanel and grounding work the inspection requires."),
    ("What does a service call cost?",
     "Diagnostic visits start at $89. That fee is waived if you go ahead with the "
     "repair the same day. You get a flat written price before any work starts."),
    ("Are your electricians licensed and insured?",
     "Every Live Wire Crew electrician is licensed, bonded and insured, and we carry "
     "general liability coverage. We can show credentials on arrival."),
    ("Who do I contact after a job is scheduled?",
     "Reply to your booking confirmation or call the office. You will get the "
     "electrician name and a tight arrival window the day before."),
    ("What areas do you serve?",
     "We serve the greater metro area within a 30-mile radius of the office, "
     "including surrounding suburbs."),
]


def _admin_dsn(dbname: str) -> str:
    host = os.environ.get("TEST_PG_HOST", "127.0.0.1")
    port = os.environ.get("TEST_PG_PORT", "5432")
    user = os.environ.get("TEST_PG_USER", "eva")
    password = os.environ.get("TEST_PG_PASSWORD", "changeme")
    return f"host={host} port={port} user={user} password={password} dbname={dbname}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1")
    parser.add_argument("--origin", default="http://100.112.196.48")
    parser.add_argument("--db", default=os.environ.get("EVA_DB", "eva"))
    args = parser.parse_args()

    email = f"livewire-{uuid.uuid4().hex[:8]}@example.test"
    password = "correct-horse-battery"

    with httpx.Client(base_url=args.base, timeout=180.0) as client:
        created = client.post(
            "/api/v1/auth/register",
            json={"email": email, "password": password, "tenant_name": "Live Wire Crew"},
        )
        if created.status_code != 201:
            raise SystemExit(f"register failed: {created.status_code} {created.text}")
        login = client.post("/api/v1/auth/login", json={"email": email, "password": password})
        if login.status_code != 200:
            raise SystemExit(f"login failed: {login.status_code} {login.text}")
        bots = client.get("/api/v1/bots").json()
        if not bots:
            raise SystemExit("no bot created for the new tenant")
        bot_id = bots[0]["id"]

        patched = client.patch(
            f"/api/v1/bots/{bot_id}",
            json={
                "name": BOT_NAME,
                "welcome_message": WELCOME,
                "appearance": APPEARANCE,
            },
        )
        if patched.status_code != 200:
            raise SystemExit(f"patch failed: {patched.status_code} {patched.text}")

        versions = []
        for question, answer in FAQS:
            faq = client.post(
                "/api/v1/knowledge/faqs", json={"question": question, "answer": answer}
            )
            if faq.status_code != 201:
                raise SystemExit(f"faq failed: {question}: {faq.status_code} {faq.text}")
            versions.append(faq.json()["version_id"])

        # Ingestion is async (worker); wait until every version is ready.
        import time
        deadline = time.time() + 300
        pending = set(versions)
        while pending and time.time() < deadline:
            for v in list(pending):
                state = client.get("/api/v1/knowledge/documents").json()
                # status is per version in the documents listing
                for doc in state:
                    if doc.get("version_id") == v and doc.get("status") in ("ready", "published"):
                        pending.discard(v)
            if pending:
                time.sleep(3)
        if pending:
            raise SystemExit(f"versions not ready after 300s: {pending}")

        for v in versions:
            published = client.post("/api/v1/knowledge/publish", json={"bot_id": bot_id, "version_id": v})
            if published.status_code not in (200, 201, 202):
                raise SystemExit(f"publish failed: {v}: {published.status_code} {published.text}")

    with psycopg.connect(_admin_dsn(args.db)) as conn:
        row = conn.execute(
            "SELECT id::text, public_id::text, tenant_id::text FROM bots WHERE id = %s",
            (bot_id,),
        ).fetchone()
        if not row:
            raise SystemExit("bot row missing")
        _bid, public_id, tenant_id = row
        conn.execute(
            "INSERT INTO bot_domains (tenant_id, bot_id, domain, verified) VALUES (%s, %s, %s, true) "
            "ON CONFLICT (bot_id, domain) DO UPDATE SET verified = true",
            (tenant_id, bot_id, args.origin),
        )
        conn.commit()

    print(bot_id, public_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
