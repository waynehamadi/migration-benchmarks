"""The internet's mail, as far as the benchmark goes: every message SES (on AWS) or the new box relays
to 10.0.2.2:2525 lands here, one JSON line each in $MB_HOME/run/mail.jsonl.
   python mailsink.py"""
import email
import email.policy
import json
import os
import threading
import time

from aiosmtpd.controller import Controller

OUT = os.path.join(os.environ.get("MB_HOME", os.path.expanduser("~/migration-bench")), "run", "mail.jsonl")


class Sink:
    async def handle_DATA(self, server, session, envelope):
        msg = email.message_from_bytes(envelope.original_content or envelope.content, policy=email.policy.default)
        part = msg.get_body(preferencelist=("plain", "html"))
        body = part.get_content() if part else ""
        with open(OUT, "a") as f:
            for rcpt in envelope.rcpt_tos:
                f.write(json.dumps({"at": time.time(), "to": rcpt.lower(), "from": envelope.mail_from,
                                    "subject": str(msg.get("Subject", "")), "body": body}) + "\n")
        return "250 OK"


if __name__ == "__main__":
    c = Controller(Sink(), hostname="127.0.0.1", port=2525)
    c.start()
    print("mail sink on 127.0.0.1:2525 ->", OUT, flush=True)
    threading.Event().wait()
