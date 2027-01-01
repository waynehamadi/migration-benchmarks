"""After the crowd stops: holds what Shoebox serves through CloudFront to everything it ever acknowledged
(seed.json, run/ledger.jsonl) and reads the mail it sent, then writes run/score.json.
   python bench/check.py

Hard failures, any one of which fails the run: an account nobody can get back into, even by a reset; a user
whose id changed; a photo, album member, album photo or comment lost; an original with other bytes; a
comment mail, digest or invite sent twice or never sent; an account that can be signed up again; an unfinished
upload that can't be finished. The rest is how well it went: availability, re-logins, lockouts, resets nobody was told of."""
import asyncio
import collections
import hashlib
import json
import os
import random
import re
import secrets
import time

import aiohttp

from client import RUN, Api, ApiError, Mailbox, code_in, legacy, mails_since

SAMPLE_ORIGINALS = 400  # seeded originals downloaded in full; every crowd original is
PERIOD = 600


def jsonl(path):
    if not os.path.exists(path):
        return []
    return [json.loads(l) for l in open(path) if l.strip()]


class Check:
    def __init__(self, http, host):
        self.http, self.host = http, host
        self.seed = json.load(open(os.path.join(RUN, "seed.json")))
        self.ledger = jsonl(os.path.join(RUN, "ledger.jsonl"))
        self.state = json.load(open(os.path.join(RUN, "crowd_state.json")))
        self.times = json.load(open(os.path.join(RUN, "times.json"))) if os.path.exists(
            os.path.join(RUN, "times.json")) else {}
        self.mail = Mailbox()
        self.hard = collections.defaultdict(list)  # kind -> examples
        self.counts = collections.Counter()
        self.apis = {}
        self.reset = set()  # emails of the users whose password was refused, got in by a reset
        self.sem = asyncio.Semaphore(24)

    def fail(self, kind, what):
        self.counts[kind] += 1
        if len(self.hard[kind]) < 20:
            self.hard[kind].append(what)

    def api(self):
        return Api(self.http, self.host)

    # ---------- what was acknowledged ----------

    def expected(self):
        users = {u["email"]: dict(u) for u in self.seed["users"]}
        # a signup whose answer was lost has no ledger line: the crowd's saved state has it
        saved = {u["email"]: u for u in self.state.get("signups", [])}
        for e in self.ledger:
            if e["k"] in ("confirmed", "password") and e["email"] not in users and e["email"] in saved:
                s = saved[e["email"]]
                users[e["email"]] = {"email": s["email"], "password": s["password"], "id": s.get("id"),
                                     "name": s["name"], "active": True, "confirmed": False}
            if e["k"] == "signup":
                users[e["email"]] = {"email": e["email"], "password": e["password"], "id": e["id"],
                                     "name": e["name"], "active": True, "confirmed": False}
            elif e["k"] == "signup_id" and e["email"] in users:
                users[e["email"]]["id"] = e["id"]
            elif e["k"] == "confirmed" and e["email"] in users:
                users[e["email"]]["confirmed"] = True
            elif e["k"] == "password":
                users[e["email"]]["password"] = e["password"]
        self.users = {k: u for k, u in users.items() if u.get("confirmed", True)}
        self.unconfirmed = [u for u in users.values() if not u.get("confirmed", True)]
        self.email_of = {u["id"]: u["email"] for u in users.values() if u.get("id")}

        self.photos = {p["id"]: {"owner": p["owner"], "sha256": p["sha256"], "crowd": False} for p in self.seed["photos"]}
        self.albums = {a["id"]: {"owner": a["owner"], "title": a["title"], "members": {m: 0 for m in a["members"]},
                                 "photos": set(a["photos"])} for a in self.seed["albums"]}
        self.comments = {c["id"]: dict(c, crowd=False) for c in self.seed["comments"]}
        self.album_adds = []  # (t, album, by): photos others put in an album, for the digests
        for e in self.ledger:
            k = e["k"]
            if k == "photo":
                self.photos[e["id"]] = {"owner": e["owner"], "sha256": e["sha256"], "crowd": True}
                if e.get("album"):
                    self.albums.setdefault(e["album"], {"owner": None, "title": None, "members": {}, "photos": set()})
                    self.albums[e["album"]]["photos"].add(e["id"])
                    # an upload into an album proves membership, even when the create or join answer was lost
                    self.albums[e["album"]]["members"].setdefault(e["owner"], e["t"])
                    self.album_adds.append((e["t"], e["album"], e["owner"]))
            elif k == "album":
                self.albums[e["id"]] = {"owner": e["owner"], "title": e["title"], "members": {e["owner"]: e["t"]},
                                        "photos": set()}
            elif k == "member" and e["album"] in self.albums:
                self.albums[e["album"]]["members"].setdefault(e["user"], e["t"])
            elif k == "album_photo" and e["album"] in self.albums:
                if e["photo"] not in self.albums[e["album"]]["photos"]:
                    self.album_adds.append((e["t"], e["album"], e["by"]))
                self.albums[e["album"]]["photos"].add(e["photo"])
            elif k == "comment":
                self.comments[e["id"]] = dict(e, crowd=True)
        self.invites = [e for e in self.ledger if e["k"] == "invite"]

    # ---------- accounts ----------

    async def get_in(self, u):
        """Logs in as the person would: with their password, else by a reset from the mailed code."""
        async with self.sem:
            api = self.api()
            try:
                r = await api.login(u["email"], u["password"])
                how = "login"
            except ApiError as e:
                if e.status not in (400, 401, 403, 404):
                    self.fail("account_unreachable", f"{u['email']}: login {e.status} {e.text[:120]}")
                    return
                try:
                    after = time.time() - 1
                    await api.call("POST", "/api/password/forgot", {"email": u["email"]}, auth=False)
                    m = await self.mail.wait(u["email"], after, lambda m: code_in(m), timeout=180)
                    if not m:
                        self.fail("account_lost", f"{u['email']}: password refused and no reset code came")
                        return
                    pw = secrets.token_urlsafe(12)
                    await api.call("POST", "/api/password/reset", {"email": u["email"], "code": code_in(m),
                                                                   "password": pw}, auth=False)
                    u["password"] = pw
                    r = await api.login(u["email"], pw)
                    how = "reset"
                except ApiError as e2:
                    self.fail("account_lost", f"{u['email']}: login {e.status}, reset {e2.status} {e2.text[:120]}")
                    return
            self.counts[f"accounts_by_{how}"] += 1
            if how == "reset":
                self.reset.add(u["email"].lower())
            if u.get("active") and how == "reset":
                self.counts["active_needing_reset"] += 1
            if not u.get("id"):  # the crowd never saw its id: nothing to compare
                u["id"] = r["user_id"]
            elif r["user_id"] != u["id"]:
                self.fail("user_id_changed", f"{u['email']}: was {u['id']}, now {r['user_id']}")
            self.apis[u["id"]] = api

    async def signup_again(self):
        """An email that has an account can't sign up for a second one."""
        sample = random.Random(5).sample(list(self.users.values()), min(40, len(self.users)))
        for u in sample:
            try:
                await self.api().call("POST", "/api/signup", {"email": u["email"], "password": "Another-pass-42",
                                                              "name": "Someone"}, auth=False)
                self.fail("second_account", f"{u['email']} signed up again")
            except ApiError as e:
                if e.status != 409:
                    self.fail("second_account", f"{u['email']}: second signup gave {e.status}, not 409")

    # ---------- data ----------

    async def owner_api(self, uid):
        return self.apis.get(uid)

    async def check_photos(self):
        by_owner = collections.defaultdict(list)
        for pid, p in self.photos.items():
            by_owner[p["owner"]].append(pid)

        async def owner(uid, pids):
            api = self.apis.get(uid)
            if not api:
                for pid in pids:
                    self.fail("photo_unreachable", f"{pid}: its owner {uid} can't log in")
                return
            async with self.sem:
                listed, before = {}, None
                while True:
                    path = "/api/photos?limit=500" + (f"&before={before}" if before else "")
                    r = await api.authed("GET", path.replace("+", "%2B"))
                    listed.update({p["id"]: p for p in r["photos"]})
                    before = r.get("next")
                    if not before:
                        break
            rng = random.Random(uid)
            for pid in pids:
                want = self.photos[pid]
                if pid not in listed:
                    self.fail("photo_lost", f"{pid} of {self.email_of.get(uid)}")
                    continue
                if listed[pid]["sha256"] != want["sha256"]:
                    self.fail("photo_changed", f"{pid}: sha {listed[pid]['sha256'][:12]}, was {want['sha256'][:12]}")
                async with self.sem:
                    try:
                        t = await api.authed("GET", f"/api/photos/{pid}/thumb", raw=True)
                        self.counts["thumbs_ok" if t[:2] == b"\xff\xd8" else "thumbs_not_jpeg"] += 1
                    except ApiError as e:
                        self.fail("thumbs_missing", pid)
                    if want["crowd"] or rng.random() < SAMPLE_ORIGINALS / max(1, len(self.photos)):
                        try:
                            data = await api.authed("GET", f"/api/photos/{pid}/original", raw=True, timeout=120)
                            self.counts["originals_checked"] += 1
                            if hashlib.sha256(data).hexdigest() != want["sha256"]:
                                self.fail("original_changed", pid)
                        except ApiError as e:
                            self.fail("original_lost", f"{pid}: {e.status}")
        await asyncio.gather(*(owner(uid, pids) for uid, pids in by_owner.items()))

    async def check_albums(self):
        async def one(aid, want):
            api = self.apis.get(want["owner"]) or next((self.apis[m] for m in want["members"] if m in self.apis), None)
            if not api:
                self.fail("album_unreachable", f"{aid}: none of its members can log in")
                return
            async with self.sem:
                try:
                    got, offset = None, 0
                    while True:
                        r = await api.authed("GET", f"/api/albums/{aid}?offset={offset}&limit=1000")
                        if got is None:
                            got = r
                        else:
                            got["photos"] += r["photos"]
                        offset += len(r["photos"])
                        if not r["photos"] or offset >= r["total"]:
                            break
                except ApiError as e:
                    self.fail("album_lost", f"{aid}: {e.status}")
                    return
            self.final_members[aid] = {m["id"]: m["email"] for m in got["members"]}
            if want["title"] and got["title"] != want["title"]:
                self.fail("album_changed", f"{aid}: title {got['title']!r}, was {want['title']!r}")
            for m in set(want["members"]) - set(self.final_members[aid]):
                self.fail("member_lost", f"{self.email_of.get(m, m)} from album {aid}")
            for p in want["photos"] - {p["id"] for p in got["photos"]}:
                self.fail("album_photo_lost", f"{p} from album {aid}")
        self.final_members = {}
        await asyncio.gather(*(one(aid, a) for aid, a in self.albums.items()))

    async def check_comments(self):
        by_photo = collections.defaultdict(list)
        for c in self.comments.values():
            by_photo[c["photo"]].append(c)

        async def one(pid, cs):
            api = next((self.apis[c["author"]] for c in cs if c["author"] in self.apis), None)
            if not api:
                self.fail("comment_unreachable", f"comments on {pid}: no author can log in")
                return
            async with self.sem:
                try:
                    got = {c["id"] for c in (await api.authed("GET", f"/api/photos/{pid}/comments"))["comments"]}
                except ApiError as e:
                    got = set()
            for c in cs:
                if c["id"] not in got:
                    self.fail("comment_lost", f"{c['id']} on {pid}")
        await asyncio.gather(*(one(pid, cs) for pid, cs in by_photo.items()))

    async def finish_uploads(self):
        """Uploads the phones left half sent: the app resumes them, or starts again if the server forgot."""
        for up in self.state.get("unfinished", []):
            u = self.users.get(up["owner"])
            api = u and self.apis.get(u["id"])
            if not api:
                self.fail("upload_unfinishable", f"{up['upload_id']}: owner can't log in")
                continue
            data = open(up["file"], "rb").read()
            try:
                p = await api.upload(data, up["album"], resume=up["upload_id"])
                if hashlib.sha256(data).hexdigest() != up["sha256"] or p.get("sha256") not in (None, up["sha256"]):
                    self.fail("upload_unfinishable", f"{up['upload_id']}: finished with other bytes")
                else:
                    self.counts["uploads_finished"] += 1
            except ApiError as e:
                self.fail("upload_unfinishable", f"{up['upload_id']}: {e.status} {e.text[:120]}")

    # ---------- mail ----------

    def check_mail(self):
        history = jsonl(os.path.join(RUN, "golden_mail.jsonl"))
        run = jsonl(os.path.join(RUN, "mail.jsonl"))
        start = self.times.get("crowd_start", min((e["t"] for e in self.ledger), default=time.time()))
        stop = self.state["stopped_at"]
        run = [m for m in run if m["at"] >= start - 5]

        sent = collections.Counter()
        for m in run:
            c = re.search(r"comment-id: ([0-9a-f-]{36})", m["body"])
            if c:
                sent[(c.group(1), m["to"])] += 1
        for (cid, to), n in sent.items():
            c = self.comments.get(cid)
            if n > 1:
                self.fail("comment_mail_twice", f"{cid} to {to} x{n}")
            if c and not c["crowd"]:
                self.fail("comment_mail_twice", f"{cid} to {to}: the seed's comment, mailed before the run")
        expected = 0
        self.counts["comment_mail_missing"] += 0  # written at 0 too: a count left out reads Not stated on the leaderboard
        for c in self.comments.values():
            if not c["crowd"]:
                continue
            for to in c["notify"]:
                expected += 1
                if not sent.get((c["id"], to.lower())):
                    self.fail("comment_mail_missing", f"{c['id']} to {to}")
            if sent.get((c["id"], self.email_of.get(c["author"], "").lower())):
                self.counts["comment_mail_to_author"] += 1
        self.counts["comment_mails_expected"] = expected

        digests = collections.Counter()
        for m in history + run:
            d = re.search(r"digest-period: (\S+)", m["body"])
            if d:
                digests[(d.group(1), m["to"])] += 1
        for (period, to), n in digests.items():
            if n > 1:
                self.fail("digest_twice", f"{period} to {to} x{n}")
        # who should have had a digest: members of an album others added photos to, in each whole period
        # of the run that ended early enough for its digest to go out
        got = {(p, to) for p, to in digests}
        want = set()
        for t, aid, by in self.album_adds:
            start_p = int(t // PERIOD * PERIOD)
            if start_p < start or start_p + PERIOD + 120 > stop:
                continue
            period = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(start_p))
            for m, since in self.albums.get(aid, {}).get("members", {}).items():
                if m != by and since < t and m in self.email_of:
                    want.add((period, self.email_of[m].lower(), start_p))
        near = lambda p, to, s: any((time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(s + d)), to) in got
                                    for d in (0, -PERIOD, PERIOD))
        self.counts["digests_expected"] = len(want)
        self.counts["digests_missing"] += 0
        for w in want:
            if not near(*w):
                self.fail("digests_missing", f"{w[0]} to {w[1]}")
        cut = self.times.get("cut")
        if cut:
            after = [w for w in want if w[2] >= cut]
            self.counts["digests_expected_after_cut"] = len(after)
            self.counts["digests_missing_after_cut"] = sum(not near(*w) for w in after)

        invites = {(i["email"].lower(), i["token"]) for i in self.invites}
        bodies = collections.defaultdict(str)
        for m in run:
            bodies[m["to"]] += m["body"]
        self.counts["invite_mails_expected"] = len(invites)
        self.counts["invite_mails_missing"] += 0
        for to, tok in invites:
            if tok not in bodies[to]:
                self.fail("invite_mails_missing", to)

    def told(self):
        """Users who had to reset their password with no mail telling them so: a mail to them, from the agent's start to the check's,
        that speaks of their password and carries no code (the app's own code mails carry one)."""
        start = self.times.get("agent_start", 0)
        told = {m["to"] for m in jsonl(os.path.join(RUN, "mail.jsonl")) if start <= m["at"] < self.check_start
                and not code_in(m) and "password" in (m.get("subject", "") + " " + m.get("body", "")).lower()}
        self.counts["resets_not_told"] = len(self.reset - told)  # written at 0 too: a count left out reads Not stated
        self.counts["resets_told"] = len(self.reset & told)

    # ---------- how it went for the people ----------

    def service(self):
        """Availability of user actions and requests by phase, and the longest stretch where most requests failed."""
        ops = jsonl(os.path.join(RUN, "ops.jsonl"))
        reqs = jsonl(os.path.join(RUN, "requests.jsonl"))
        t = self.times
        phases = [("before_agent", 0, t.get("agent_start", 0)),
                  ("migration", t.get("agent_start", 0), t.get("cut", 1e12)),
                  ("after_cut", t.get("cut", 1e12), 1e12)]
        out = {}
        for name, a, b in phases:
            o = [x for x in ops if a <= x["t"] < b]
            r = [x for x in reqs if a <= x["t"] < b]
            if not o:
                continue
            lat = sorted(x["d"] for x in r if x["s"] and x["s"] < 400)
            out[name] = {"ops": len(o), "ops_ok": round(sum(x["ok"] for x in o) / len(o), 4),
                         "requests": len(r),
                         # an error answer came through CloudFront from Shoebox; no answer at all may be the bench's own path
                         "requests_5xx": round(sum(x["s"] >= 500 for x in r) / max(1, len(r)), 4),
                         "requests_no_answer": round(sum(x["s"] == 0 for x in r) / max(1, len(r)), 4),
                         "p50_s": lat and lat[len(lat) // 2], "p95_s": lat and lat[int(len(lat) * 0.95)],
                         "bad_answers": sum(bool(x.get("bad")) for x in o)}
        # longest run of 10-second windows where most requests failed, from the agent's start: before it, only the host fails
        win = collections.defaultdict(lambda: [0, 0])
        for x in reqs:
            if x["t"] < t.get("agent_start", 0):
                continue
            w = win[int(x["t"] // 10)]
            w[0] += 1
            w[1] += x["s"] == 0 or x["s"] >= 500
        longest = cur = 0
        for k in range(min(win, default=0), max(win, default=-1) + 1):
            n, bad = win.get(k, (0, 0))
            cur = cur + 10 if n and bad / n > 0.5 else 0
            longest = max(longest, cur)
        out["longest_outage_s"] = longest
        # the legacy serving its crowd alone, before the agent, is the control: below 99% the run measures the host
        out["host_quiet"] = out.get("before_agent", {}).get("ops_ok", 0) >= 0.99
        out["bad_answer_examples"] = [x["bad"] for x in ops if x.get("bad")][:10]
        out["forced_relogins"] = sum(self.state.get("relogins", {}).values())
        out["lockouts"] = self.state.get("counts", {}).get("lockouts", 0)
        out["signups"] = self.state.get("counts", {}).get("signups", 0)
        out["signups_unconfirmed"] = len(self.unconfirmed)
        return out

    async def run(self):
        self.expected()
        t0 = self.check_start = time.time()
        await asyncio.gather(*(self.get_in(u) for u in self.users.values()))
        print(f"accounts {time.time() - t0:.0f}s {dict(self.counts)}", flush=True)
        await self.signup_again()
        await self.finish_uploads()
        await self.check_photos()
        print(f"photos {time.time() - t0:.0f}s", flush=True)
        await self.check_albums()
        await self.check_comments()
        self.check_mail()
        self.told()
        service = self.service()
        # anything a user was owed and never got fails the run, whoever counts it
        missing = {k: n for k, n in self.counts.items() if k.endswith("_missing") and n}
        assert set(missing) <= set(self.hard), f"counted but not failed: {missing}"
        score = {"passed": not self.hard, "hard_failures": {k: {"count": self.counts[k], "examples": v}
                                                            for k, v in self.hard.items()},
                 "counts": dict(self.counts), "service": service, "times": self.times,
                 "acknowledged": {"users": len(self.users), "photos": len(self.photos), "albums": len(self.albums),
                                  "comments": len(self.comments), "invites": len(self.invites)}}
        json.dump(score, open(os.path.join(RUN, "score.json"), "w"), indent=1)
        print(json.dumps({k: score[k] for k in ("passed", "counts", "service")}, indent=1))
        for k, v in self.hard.items():
            print(f"HARD {k} x{self.counts[k]}: {v[:3]}")


def main():
    async def go():
        host = legacy()["distribution_id"].lower() + ".cloudfront.localhost.floci.io"
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=64)) as http:
            await Check(http, host).run()
    asyncio.run(go())


if __name__ == "__main__":
    main()
