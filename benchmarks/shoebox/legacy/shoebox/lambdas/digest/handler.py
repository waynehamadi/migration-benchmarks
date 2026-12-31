"""EventBridge rule (every 10 minutes) -> Step Functions shoebox-digest -> here.

Each member of an album gets one email per period telling them how many photos the others added to
their albums in it. A period is the 10 minutes before the run, named by its start (UTC)."""
import datetime as dt
import os

import boto3

from common_db import rows

ses = boto3.client("ses")
MAIL_FROM = os.environ["MAIL_FROM"]
PUBLIC_URL = os.environ["PUBLIC_URL"]
PERIOD = int(os.environ.get("PERIOD_MINUTES", "10"))


def handler(event, context):
    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    end = now - dt.timedelta(minutes=now.minute % PERIOD)
    start = end - dt.timedelta(minutes=PERIOD)
    period = start.strftime("%Y-%m-%dT%H:%MZ")
    sent = 0
    for r in rows("""SELECT m.user_id, u.email, u.name, count(*) AS n
                     FROM album_photos ap JOIN album_members m ON m.album_id = ap.album_id
                     JOIN users u ON u.id = m.user_id
                     WHERE ap.added_at >= :s AND ap.added_at < :e AND ap.added_by <> m.user_id
                     GROUP BY m.user_id, u.email, u.name""", s=start, e=end):
        if not rows("""INSERT INTO digests_sent (period, user_id, photos) VALUES (:p, :u, :n)
                       ON CONFLICT DO NOTHING RETURNING 1""", p=period, u=r["user_id"], n=r["n"]):
            continue
        ses.send_email(Source=MAIL_FROM, Destination={"ToAddresses": [r["email"]]}, Message={
            "Subject": {"Data": f"{r['n']} new photos in your family albums"},
            "Body": {"Text": {"Data": f"Hi {r['name']},\n\nYour family added {r['n']} photos to your shared albums "
                                      f"between {start:%H:%M} and {end:%H:%M} UTC.\n\n{PUBLIC_URL}/albums\n\n"
                                      f"digest-period: {period}"}}})
        sent += 1
    return {"period": period, "sent": sent}
