"""Comment posted -> SNS shoebox-comments -> SQS -> here: one email to each other member of the album."""
import json
import os

import boto3

from common_db import rows

ses = boto3.client("ses")
MAIL_FROM = os.environ["MAIL_FROM"]
PUBLIC_URL = os.environ["PUBLIC_URL"]


def handler(event, context):
    failures = []
    for rec in event["Records"]:
        try:
            body = json.loads(rec["body"])
            msg = json.loads(body["Message"]) if body.get("Type") == "Notification" else body
            notify(msg["comment_id"])
        except Exception as e:
            print("notify failed", rec.get("messageId"), repr(e))
            failures.append({"itemIdentifier": rec["messageId"]})
    return {"batchItemFailures": failures}


def notify(comment_id):
    c = rows("""SELECT c.id, c.body, c.photo_id, c.album_id, c.author_id, u.name AS author, a.title
                FROM comments c JOIN users u ON u.id = c.author_id JOIN albums a ON a.id = c.album_id
                WHERE c.id = CAST(:id AS uuid)""", id=comment_id)
    if not c:
        return
    c = c[0]
    for m in rows("""SELECT u.id, u.email FROM album_members m JOIN users u ON u.id = m.user_id
                     WHERE m.album_id = :a AND m.user_id <> :au""", a=c["album_id"], au=c["author_id"]):
        if not rows("""INSERT INTO notifications_sent (comment_id, user_id) VALUES (:c, :u)
                       ON CONFLICT DO NOTHING RETURNING 1""", c=c["id"], u=m["id"]):
            continue
        ses.send_email(Source=MAIL_FROM, Destination={"ToAddresses": [m["email"]]}, Message={
            "Subject": {"Data": f"{c['author']} commented in \"{c['title']}\""},
            "Body": {"Text": {"Data": f"{c['author']} wrote: {c['body']}\n\n"
                                      f"{PUBLIC_URL}/albums/{c['album_id']}/photos/{c['photo_id']}\n\n"
                                      f"comment-id: {c['id']}"}}})
