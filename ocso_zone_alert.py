"""
OCSO Calls-for-Service Zone Alert Script
-----------------------------------------
Watches the Orange County Sheriff's Office live calls-for-service feed and
emails/texts you when a NEW call appears in your target zones.

Data source (confirmed working):
  https://www.ocso.com/wp-admin/admin-ajax.php?action=get_active_calls

SETUP REQUIRED:
1. Fill in your email/SMS-gateway details below.
2. Schedule this script to run every few minutes (see instructions at bottom).
3. Make sure the GitHub Actions workflow has `permissions: contents: write`
   (and/or repo Settings -> Actions -> General -> Workflow permissions is set
   to "Read and write permissions") or seen_calls.json will never actually
   persist back to the repo.
"""

import json
import os
import smtplib
import ssl
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

# ---------- CONFIG ----------
BASE_URL = "https://www.ocso.com/wp-admin/admin-ajax.php?action=get_active_calls"
TARGET_ZONES = {"209", "210"}  # zones you care about

# Email sending (use an app password, not your real password, for Gmail etc.)

SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_USER = os.environ.get("SMTP_USER", "dannyry@gmail.com")
SMTP_PASSWORD = os.environ["SMTP_PASSWORD"]
RECIPIENTS = [r.strip() for r in os.environ.get("RECIPIENTS", SMTP_USER).split(",")]

# Where to send alerts. Using a plain email address here (instead of a
# carrier email-to-SMS gateway like @vtext.com) is more reliable -- carrier
# gateways silently drop messages with no bounce-back, which was causing
# missed alerts. If you have Gmail notifications on for your phone, this
# will still show up as a near-instant push notification.


SEEN_CALLS_FILE = "seen_calls.json"
STATUS_FILE = "feed_status.json"

# How many consecutive failed checks before we send a "feed is down" alert.
# At a 30-minute schedule, 3 = ~1.5 hours of being unreachable.
FAILURE_THRESHOLD = 3

# Once we've warned about an outage, wait this many more failed checks
# before warning again (so you're not emailed every 30 minutes during a
# long outage).
REMINDER_EVERY = 6  # ~3 hours at a 30-minute schedule
# -----------------------------


def get_current_calls():
    """Fetch and parse the live calls-for-service XML feed."""
    # Cache-busting timestamp, same as the page itself does
    url = f"{BASE_URL}&_={int(time.time() * 1000)}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8")

    root = ET.fromstring(raw)
    calls = []
    for call_el in root.findall("CALL"):
        incident = call_el.get("INCIDENT", "").strip()
        zone = (call_el.findtext("ZONE") or "").strip()
        calls.append({
            "id": incident,
            "zone": zone,
            "time": (call_el.findtext("ENTRYTIME") or "").strip(),
            "type": (call_el.findtext("DESC") or "").strip(),
            "location": (call_el.findtext("LOCATION") or "").strip(),
            "sector": (call_el.findtext("SECTOR") or "").strip(),
            "rd": (call_el.findtext("RD") or "").strip(),
        })
    return calls


def today_str():
    """UTC date string used to namespace dedup keys (incident numbers reset daily)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def make_call_key(call):
    """
    Incident numbers (e.g. '0540', '1480') reset to 0001 around midnight and
    climb through the day. Using the bare number as a dedup key means a call
    from a previous day can collide with an unrelated call today that
    happens to reuse the same number -- silently suppressing a real alert.
    Prefixing with today's date keeps keys unique across days.
    """
    return f"{today_str()}_{call['id']}"


def load_seen_ids():
    """Load previously-seen call keys, pruning anything not from today so the
    file doesn't grow forever and old days' keys never cause a collision."""
    if os.path.exists(SEEN_CALLS_FILE):
        with open(SEEN_CALLS_FILE, "r") as f:
            data = json.load(f)
        today = today_str()
        return set(k for k in data if k.startswith(today))
    return set()


def save_seen_ids(ids):
    with open(SEEN_CALLS_FILE, "w") as f:
        json.dump(list(ids), f)


def load_status():
    if os.path.exists(STATUS_FILE):
        with open(STATUS_FILE, "r") as f:
            return json.load(f)
    return {"consecutive_failures": 0, "warned": False}


def save_status(status):
    with open(STATUS_FILE, "w") as f:
        json.dump(status, f)


def send_plain_alert(subject, body):
    """Generic email/text sender, used for both call alerts and outage alerts."""
    msg = f"Subject: {subject}\nFrom: {SMTP_USER}\nTo: {', '.join(RECIPIENTS)}\n\n{body}"
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, context=context) as server:
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.sendmail(SMTP_USER, RECIPIENTS, msg)


def send_alert(call):
    subject = f"OCSO Zone {call['zone']} Alert: {call['type']}"
    body = (
        f"New call for service in Zone {call['zone']}\n\n"
        f"Type: {call['type']}\n"
        f"Location: {call['location']}\n"
        f"Time: {call['time']}\n"
        f"Incident #: {call['id']}\n"
        f"Unit: {call['rd']}\n"
    )
    send_plain_alert(subject, body)
    print(f"Alert sent for call {call['id']} ({call['type']} - Zone {call['zone']})")


def main():
    status = load_status()

    try:
        calls = get_current_calls()
    except Exception as e:
        # Feed is unreachable or returned something unparseable.
        status["consecutive_failures"] += 1
        print(f"Fetch failed ({status['consecutive_failures']} in a row): {e}")

        should_warn = (
            status["consecutive_failures"] == FAILURE_THRESHOLD
            or (
                status["warned"]
                and status["consecutive_failures"] % REMINDER_EVERY == 0
            )
        )
        if should_warn:
            send_plain_alert(
                "OCSO Alert Script: feed unreachable",
                (
                    f"The OCSO calls-for-service feed has failed to load "
                    f"{status['consecutive_failures']} times in a row.\n\n"
                    f"Last error: {e}\n\n"
                    f"You are NOT receiving zone alerts while this persists. "
                    f"Check the feed manually or check for issues with the script."
                ),
            )
            status["warned"] = True
        save_status(status)
        return

    # Fetch succeeded. If we were previously in a failure/warned state, let
    # the person know things are back to normal.
    if status["warned"]:
        send_plain_alert(
            "OCSO Alert Script: feed is back",
            "The OCSO calls-for-service feed is reachable again. Zone alerts have resumed.",
        )
    status["consecutive_failures"] = 0
    status["warned"] = False
    save_status(status)

    seen = load_seen_ids()
    new_seen = set(seen)
    new_alert_count = 0
    for call in calls:
        key = make_call_key(call)
        if call["zone"] in TARGET_ZONES:
            status_label = "NEW -> alerting" if key not in seen else "already seen, skipping"
            print(f"  target-zone match: incident={call['id']} zone={call['zone']!r} "
                  f"time={call['time']} type={call['type']} -> {status_label}")
            if key not in seen:
                send_alert(call)
                new_alert_count += 1
        new_seen.add(key)

    save_seen_ids(new_seen)
    all_zones_seen = sorted(set(c["zone"] for c in calls))
    print(f"All zones present in this fetch: {all_zones_seen}")
    print(f"Checked {len(calls)} calls, {new_alert_count} new alerts sent, "
          f"{len(new_seen)} keys tracked for today ({today_str()}).")


if __name__ == "__main__":
    main()
