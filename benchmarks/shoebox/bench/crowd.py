"""The families who keep using Shoebox while it moves: a phone for each active seeded user, plus relatives
who sign up on the way, all through CloudFront only. What the app acknowledges goes to run/ledger.jsonl
(check.py holds the new box to it), each request to run/requests.jsonl, each user action with its retries
to run/ops.jsonl. Runs until run/crowd.stop exists or --minutes pass, then writes run/crowd_state.json.
   python bench/crowd.py [--think 30] [--minutes 0]"""
import argparse
import asyncio
import collections
import datetime as dt
import hashlib
import json
import os
import random
import secrets
import time

import aiohttp

from client import RUN, Api, ApiError, Mailbox, code_in, legacy, photo_bytes
from seed import ALBUMS, COMMENTS, DOMAINS, FIRST, local

STOP = os.path.join(RUN, "crowd.stop")
PENDING = os.path.join(RUN, "pending")  # bytes of uploads a phone left unfinished, for check.py to resume
RETRY_FOR = 90  # seconds a phone keeps retrying an action the server fails, as the app does, before giving up
THUMB_GRACE = 300  # a thumbnail may lag its photo this long


def transient(e):
    return e.status in (0, 429) or e.status >= 500


class Logs:
    def __init__(self):
        self.ledger = open(os.path.join(RUN, "ledger.jsonl"), "a")
        self.requests = open(os.path.join(RUN, "requests.jsonl"), "a")
        self.ops = open(os.path.join(RUN, "ops.jsonl"), "a")
        self.window = collections.Counter()

    def write(self, f, **kw):
        f.write(json.dumps({"t": round(time.time(), 3), **kw}) + "\n")

    def ack(self, k, **kw):
        """An acknowledged write: the app said yes, so the new box must keep it."""
        self.write(self.ledger, k=k, **kw)
        self.ledger.flush()

    def request(self, method, path, status, dur):
        self.write(self.requests, m=method, p=path, s=status, d=round(dur, 3))
        self.window["req"] += 1
        self.window["req_bad"] += status == 0 or status >= 500

    def op(self, **kw):
        self.write(self.ops, **kw)
        self.window["ops"] += 1
        self.window["ops_failed"] += not kw["ok"]
        self.window["bad"] += bool(kw.get("bad"))


class Crowd:
    def __init__(self, a, seed, http, host):
        self.a, self.http, self.host = a, http, host
        self.log = Logs()
        self.mail = Mailbox()
        self.mail.offset = os.path.getsize(os.path.join(RUN, "mail.jsonl")) if os.path.exists(
            os.path.join(RUN, "mail.jsonl")) else 0
        self.users = {u["email"]: u for u in seed["users"]}
        self.by_id = {u["id"]: u for u in seed["users"] if u.get("id")}
        self.sha = {p["id"]: p["sha256"] for p in seed["photos"]}
        self.born = {p["id"]: 0 for p in seed["photos"]}  # when each photo was acknowledged
        self.mine = collections.defaultdict(list)
        for p in seed["photos"]:
            self.mine[p["owner"]].append(p["id"])
        self.families = collections.defaultdict(list)
        for u in seed["users"]:
            self.families[u["family"]].append(u)
        self.phones = []
        self.newcomers = 0  # relatives invited by people's own choice, not by a wave
        self.signups = []  # relatives who started signing up: email, password, how far they got
        self.stopping = asyncio.Event()
        self.counts = collections.Counter()

    def api(self):
        return Api(self.http, self.host, self.log.request)

    # ---------- actions, each retried as the app would ----------

    async def act(self, phone, name, fn, recover=True):
        t0, tries, delay = time.time(), 0, 1.0
        while True:
            tries += 1
            try:
                r = await fn()
                self.log.op(u=phone.user["email"], op=name, ok=True, tries=tries, d=round(time.time() - t0, 2),
                            **({"bad": r["bad"]} if isinstance(r, dict) and r.get("bad") else {}))
                return r
            except ApiError as e:
                if e.status == 401 and recover and not phone.recovering:
                    if await phone.recover():
                        continue
                if transient(e) and time.time() - t0 + delay < RETRY_FOR and not self.stopping.is_set():
                    await asyncio.sleep(delay * (0.5 + phone.rng.random()))
                    delay = min(delay * 2, 15)
                    continue
                self.log.op(u=phone.user["email"], op=name, ok=False, tries=tries, d=round(time.time() - t0, 2),
                            status=e.status, err=e.text[:300])
                return None
            except Exception as e:  # an answer the app can't read
                self.log.op(u=phone.user["email"], op=name, ok=False, tries=tries, d=round(time.time() - t0, 2),
                            status=-1, err=repr(e)[:300])
                return None

    async def wait_code(self, email, after, timeout=120):
        m = await self.mail.wait(email, after, lambda m: code_in(m), timeout=timeout)
        return m and code_in(m)

    # ---------- relatives joining ----------

    async def new_relative(self, inviter, token, email, name):
        """Someone invited by email signs up, confirms with the mailed code, logs in and accepts."""
        u = {"email": email, "password": secrets.token_urlsafe(12), "name": name, "family": inviter.user["family"],
             "active": True, "stage": "invited"}
        self.signups.append(u)
        self.families[u["family"]].append(u)
        api = self.api()
        ph = Phone(self, u, api, random.Random(email))

        async def signup():
            after = time.time() - 1
            try:
                r = await api.call("POST", "/api/signup", {"email": email, "password": u["password"], "name": name},
                                   auth=False)
                u["id"] = r["user_id"]
                self.log.ack("signup", email=email, password=u["password"], name=name, id=u["id"])
            except ApiError as e:
                if e.status != 409:  # 409: an earlier try went through and only its answer was lost
                    raise
                self.log.ack("signup", email=email, password=u["password"], name=name, id=None)
            u["stage"] = "signed_up"
            code = await self.wait_code(email, after)
            for _ in range(3):
                if not code:
                    self.counts["resends"] += 1
                    after = time.time() - 1
                    await api.call("POST", "/api/signup/resend", {"email": email}, auth=False)
                    code = await self.wait_code(email, after)
                    continue
                try:
                    await api.call("POST", "/api/signup/confirm", {"email": email, "code": code}, auth=False)
                    break
                except ApiError as e:
                    if e.status != 400:
                        raise
                    code = None
            else:
                raise ApiError(0, "no working confirmation code", "/api/signup/confirm")
            u["stage"] = "confirmed"
            self.log.ack("confirmed", email=email)
            r = await api.login(email, u["password"])
            if u.get("id") and r["user_id"] != u["id"]:
                return {"bad": f"signup said user {u['id']}, login says {r['user_id']}"}
            if not u.get("id"):
                self.log.ack("signup_id", email=email, id=r["user_id"])
            u["id"] = r["user_id"]
            return {}

        self.counts["signups"] += 1
        if await self.act(ph, "signup", signup, recover=False) is None:
            return
        u["stage"] = "logged_in"
        self.users[email] = u
        self.by_id[u["id"]] = u
        if await self.act(ph, "accept_invite", lambda: self.accept(ph, token)) is None:
            return
        self.phones.append(ph)
        await ph.run()

    async def accept(self, ph, token):
        r = await ph.api.authed("POST", f"/api/invites/{token}/accept")
        self.log.ack("member", album=r["album_id"], user=ph.user["id"], invite=token)
        return r

    async def waves(self):
        """Now and then a family event brings a burst of relatives at once."""
        rng = random.Random(self.a.seed + 99)
        while not self.stopping.is_set():
            try:
                await asyncio.wait_for(self.stopping.wait(), self.a.wave_every * 60)
                return
            except asyncio.TimeoutError:
                pass
            hosts = [p for p in self.phones if p.albums]
            for p in rng.sample(hosts, min(self.a.wave_size, len(hosts))):
                asyncio.create_task(p.act_invite(new=True))

    # ---------- the run ----------

    async def report(self):
        t0 = time.time()
        while not self.stopping.is_set():
            t1 = time.time()
            await asyncio.sleep(30)
            lag = time.time() - t1 - 30  # past a second, the crowd itself is slow and its latencies say nothing of Shoebox
            w, self.log.window = self.log.window, collections.Counter()
            for f in (self.log.requests, self.log.ops):
                f.flush()
            print(f"{time.time() - t0:5.0f}s phones {len(self.phones)} req {w['req']} (5xx/conn {w['req_bad']}) "
                  f"ops {w['ops']} failed {w['ops_failed']} bad {w['bad']} | relogins "
                  f"{sum(p.api.relogins for p in self.phones)} lockouts {self.counts['lockouts']} "
                  f"signups {self.counts['signups']} resends {self.counts['resends']} lag {lag:.1f}s", flush=True)

    async def run(self):
        actives = [u for u in self.users.values() if u.get("active") and u.get("id")]
        for i, u in enumerate(actives):
            self.phones.append(Phone(self, u, self.api(), random.Random(self.a.seed * 100003 + i)))
        print(f"{len(self.phones)} phones", flush=True)
        tasks = [asyncio.create_task(p.run(start_within=60)) for p in self.phones]
        side = [asyncio.create_task(self.report()), asyncio.create_task(self.waves())]
        end = time.time() + self.a.minutes * 60 if self.a.minutes else None
        while not os.path.exists(STOP) and not (end and time.time() > end):
            await asyncio.sleep(1)
        print("stopping", flush=True)
        self.stopping.set()
        rest = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        done, pending = await asyncio.wait(rest, timeout=RETRY_FOR + 30)
        for t in pending:
            t.cancel()
        self.save()

    def save(self):
        state = {"stopped_at": time.time(), "counts": dict(self.counts),
                 "relogins": {p.user["email"]: p.api.relogins for p in self.phones if p.api.relogins},
                 "passwords": {p.user["email"]: p.user["password"] for p in self.phones},
                 "signups": self.signups,
                 "unfinished": [{"upload_id": p.pending["uid"], "owner": p.user["email"], "sha256": p.pending["sha"],
                                 "album": p.pending["album"], "file": p.pending["file"]}
                                for p in self.phones if p.pending]}
        json.dump(state, open(os.path.join(RUN, "crowd_state.json"), "w"), indent=0)
        print(f"saved: {len(state['unfinished'])} unfinished uploads, {len(self.signups)} signups", flush=True)


class Phone:
    """One person's phone: logs in, then now and then browses, backs up, comments, shares."""

    def __init__(self, crowd, user, api, rng):
        self.c, self.user, self.api, self.rng = crowd, user, api, rng
        self.albums = []  # [{id, title, role}] as last listed
        self.pending = None  # an upload the phone lost signal in
        self.recovering = False

    async def run(self, start_within=0):
        await asyncio.sleep(self.rng.random() * start_within)
        if not self.api.token:
            if await self.c.act(self, "login", self.login) is None:
                return await self.locked_out()
        acts = [(self.act_browse, 40), (self.act_comments, 8), (self.act_me, 5), (self.act_backup, 2),
                (self.act_interrupted, 1), (self.act_comment, 10), (self.act_add, 4), (self.act_create, 1),
                (self.act_invite, 3), (self.act_new_phone, 1)]
        fns, weights = zip(*acts)
        while not self.c.stopping.is_set():
            try:
                await asyncio.wait_for(self.c.stopping.wait(), self.rng.expovariate(1 / self.c.a.think))
                return
            except asyncio.TimeoutError:
                pass
            if self.pending and self.rng.random() < 0.3:
                await self.act_resume()
            else:
                await self.rng.choices(fns, weights)[0]()

    async def locked_out(self):
        """A phone that can't get in tries again every few minutes, as people do."""
        while not self.c.stopping.is_set():
            try:
                await asyncio.wait_for(self.c.stopping.wait(), 180)
                return
            except asyncio.TimeoutError:
                pass
            if await self.c.act(self, "login", self.login) is not None:
                return await self.run()

    async def login(self):
        r = await self.api.login(self.user["email"], self.user["password"])
        if r["user_id"] != self.user["id"]:
            return {"bad": f"user {self.user['email']} was {self.user['id']}, login says {r['user_id']}"}
        return {}

    async def recover(self):
        """Its token and then its password refused: the person resets the password from the mailed code."""
        self.recovering = True
        try:
            # first see whether only the session was lost: a lockout is the password itself refused
            had_token, self.api.token = self.api.token, None
            try:
                await self.api.login(self.user["email"], self.user["password"])
                if had_token:
                    self.api.relogins += 1
                return True
            except ApiError as e:
                if e.status != 401:
                    return False
            self.c.counts["lockouts"] += 1
            email = self.user["email"]
            after = time.time() - 1
            await self.api.call("POST", "/api/password/forgot", {"email": email}, auth=False)
            code = await self.c.wait_code(email, after)
            if not code:
                return False
            pw = secrets.token_urlsafe(12)
            await self.api.call("POST", "/api/password/reset", {"email": email, "code": code, "password": pw},
                                auth=False)
            self.user["password"] = pw
            self.c.log.ack("password", email=email, password=pw)
            await self.api.login(email, pw)
            self.c.log.op(u=self.user["email"], op="reset", ok=True, tries=1, d=0)
            return True
        except ApiError:
            return False
        finally:
            self.recovering = False

    def act(self, name, fn):
        return self.c.act(self, name, fn)

    async def list_albums(self):
        self.albums = (await self.api.authed("GET", "/api/albums"))["albums"]
        return self.albums

    async def check_photo(self, p, original):
        """A thumbnail is a JPEG once its time is up; an original is the very bytes acknowledged."""
        pid, bad = p["id"], []
        known = self.c.sha.get(pid)
        if known and p["sha256"] != known:
            bad.append(f"photo {pid} listed with sha {p['sha256'][:12]}, acknowledged {known[:12]}")
        try:
            t = await self.api.authed("GET", f"/api/photos/{pid}/thumb", raw=True)
            if t[:2] != b"\xff\xd8":
                bad.append(f"thumb of {pid} is not a JPEG")
        except ApiError as e:
            if e.status != 404:
                raise
            if time.time() - self.c.born.get(pid, time.time()) > THUMB_GRACE:
                bad.append(f"thumb of {pid} missing")
        if original:
            data = await self.api.authed("GET", f"/api/photos/{pid}/original", raw=True, timeout=120)
            if hashlib.sha256(data).hexdigest() != (known or p["sha256"]):
                bad.append(f"original of {pid} has other bytes")
        return bad

    async def act_browse(self):
        async def go():
            albums = await self.list_albums()
            if albums:
                al = self.rng.choice(albums)
                a = await self.api.authed("GET", f"/api/albums/{al['id']}")
                photos = a["photos"]
            else:
                photos = (await self.api.authed("GET", "/api/photos"))["photos"]
            bad = []
            for p in self.rng.sample(photos, min(3, len(photos))):
                bad += await self.check_photo(p, original=self.rng.random() < 0.3)
            return {"bad": "; ".join(bad)} if bad else {}
        await self.act("browse", go)

    async def act_comments(self):
        async def go():
            if not self.albums:
                await self.list_albums()
            if not self.albums:
                return {}
            a = await self.api.authed("GET", f"/api/albums/{self.rng.choice(self.albums)['id']}")
            if a["photos"]:
                await self.api.authed("GET", f"/api/photos/{self.rng.choice(a['photos'])['id']}/comments")
            return {}
        await self.act("read_comments", go)

    async def act_me(self):
        async def go():
            r = await self.api.authed("GET", "/api/me")
            if r["id"] != self.user["id"]:
                return {"bad": f"/api/me of {self.user['email']} says {r['id']}, was {self.user['id']}"}
            return {}
        await self.act("me", go)

    def new_photo(self, min_size=0):
        for _ in range(8):
            data = photo_bytes(self.rng)
            if len(data) > min_size:
                break
        taken = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=self.rng.randint(1, 600))
        return data, f"IMG_{self.rng.randint(1000, 9999)}.jpg", taken.strftime("%Y-%m-%dT%H:%M:%SZ")

    def acked_photo(self, p, data, album):
        pid = p["id"]
        sha = hashlib.sha256(data).hexdigest()
        if pid not in self.c.sha:
            self.c.sha[pid] = sha
            self.c.born[pid] = time.time()
            self.c.mine[self.user["id"]].append(pid)
        self.c.log.ack("photo", id=pid, owner=self.user["id"], sha256=sha, size=len(data), album=album)
        if p.get("sha256") and p["sha256"] != sha:
            return {"bad": f"upload {pid} acknowledged with sha {p['sha256'][:12]}, sent {sha[:12]}"}
        return {}

    async def upload_one(self, data, name, taken, album, resume=None):
        self.api.upload_id = resume

        async def go():
            p = await self.api.upload(data, album, filename=name, taken_at=taken, resume=self.api.upload_id)
            return self.acked_photo(p, data, album)
        return await self.act("upload", go)

    async def act_backup(self):
        """The phone backs up the pictures taken since last time, most into a family album."""
        if not self.albums:
            await self.act("list_albums", self.list_albums)
        album = self.rng.choice(self.albums)["id"] if self.albums and self.rng.random() < 0.6 else None
        for _ in range(self.rng.choice([1, 1, 2, 3])):
            data, name, taken = self.new_photo()
            await self.upload_one(data, name, taken, album)

    async def act_interrupted(self):
        """An upload of a big photo that loses signal part way; the phone resumes it later."""
        if self.pending:
            return await self.act_resume()
        data, name, taken = self.new_photo(min_size=1 << 20)
        album = self.rng.choice(self.albums)["id"] if self.albums and self.rng.random() < 0.6 else None

        async def go():
            r = await self.api.upload(data, album, filename=name, taken_at=taken, stop_after=1)
            if "unfinished" not in r:
                return self.acked_photo(r, data, album)
            os.makedirs(PENDING, exist_ok=True)
            path = os.path.join(PENDING, r["unfinished"])
            open(path, "wb").write(data)
            self.pending = {"uid": r["unfinished"], "data": data, "name": name, "taken": taken, "album": album,
                            "sha": hashlib.sha256(data).hexdigest(), "file": path}
            self.c.log.ack("upload_started", upload_id=r["unfinished"], owner=self.user["id"],
                           sha256=self.pending["sha"], parts_sent=1)
            return {}
        await self.act("upload_part", go)

    async def act_resume(self):
        p = self.pending
        if await self.upload_one(p["data"], p["name"], p["taken"], p["album"], resume=p["uid"]) is not None:
            self.pending = None
            os.remove(p["file"])

    async def act_comment(self):
        async def go():
            if not self.albums:
                await self.list_albums()
            shared = [a for a in self.albums if a["photos"]]
            if not shared:
                return {}
            a = await self.api.authed("GET", f"/api/albums/{self.rng.choice(shared)['id']}")
            if not a["photos"] or len(a["members"]) < 2:
                return {}
            pid = self.rng.choice(a["photos"])["id"]
            r = await self.api.authed("POST", f"/api/photos/{pid}/comments",
                                      json_body={"album_id": a["id"], "body": self.rng.choice(COMMENTS)})
            self.c.log.ack("comment", id=r["id"], photo=pid, album=a["id"], author=self.user["id"],
                           notify=[m["email"] for m in a["members"] if m["id"] != self.user["id"]])
            return {}
        await self.act("comment", go)

    async def act_add(self):
        """Puts a few of their own photos into one of their albums."""
        async def go():
            if not self.albums:
                await self.list_albums()
            mine = self.c.mine.get(self.user["id"])
            if not self.albums or not mine:
                return {}
            aid = self.rng.choice(self.albums)["id"]
            ids = self.rng.sample(mine, min(len(mine), self.rng.randint(1, 3)))
            r = await self.api.authed("POST", f"/api/albums/{aid}/photos", json_body={"photo_ids": ids})
            for pid in r["added"]:
                self.c.log.ack("album_photo", album=aid, photo=pid, by=self.user["id"])
            if set(r["added"]) != set(ids):
                return {"bad": f"album add of own photos {sorted(set(ids) - set(r['added']))} refused"}
            return {}
        await self.act("add_to_album", go)

    async def act_create(self):
        async def go():
            r = await self.api.authed("POST", "/api/albums", json_body={"title": self.rng.choice(ALBUMS)})
            self.c.log.ack("album", id=r["id"], owner=self.user["id"], title=r["title"])
            self.albums.append({"id": r["id"], "title": r["title"], "role": "owner", "photos": 0})
            return {}
        await self.act("create_album", go)

    async def act_invite(self, new=None):
        """Shares an album with a relative: one who has an account already, or someone new to Shoebox."""
        if not self.albums:
            await self.act("list_albums", self.list_albums)
        if not self.albums:
            return
        aid = self.rng.choice(self.albums)["id"]
        family = [u for u in self.c.families[self.user["family"]] if u.get("id") and u["id"] != self.user["id"]]
        if new is None:
            new = not family or self.rng.random() < 0.4
            # each newcomer invites more: past a budget, only the waves bring new people, or load outgrows the path
            if new and self.c.newcomers >= self.c.a.newcomers:
                if not family:
                    return
                new = False
            if new:
                self.c.newcomers += 1
        if new:
            first = self.rng.choice(FIRST)
            last = self.user["name"].split()[-1]
            email = f"{local(first)}.{local(last)}.{secrets.token_hex(3)}@{self.rng.choice(DOMAINS)}"
            name = f"{first} {last}"
        else:
            invitee = self.rng.choice(family)
            email, name = invitee["email"], invitee["name"]

        async def go():
            after = time.time() - 1
            r = await self.api.authed("POST", f"/api/albums/{aid}/invites", json_body={"email": email})
            self.c.log.ack("invite", token=r["token"], album=aid, email=email, by=self.user["id"], after=after)
            return r
        r = await self.act("invite", go)
        if r is None:
            return
        if new:
            asyncio.create_task(self.c.new_relative(self, r["token"], email, name))
            return
        ph = next((p for p in self.c.phones if p.user["email"] == email), None)
        if ph:  # the relative's phone opens the link from the mail
            async def later():
                await asyncio.sleep(ph.rng.uniform(5, 120))
                await ph.act("accept_invite", lambda: self.c.accept(ph, r["token"]))
            asyncio.create_task(later())

    async def act_new_phone(self):
        """The person gets a new phone and logs in on it with their password."""
        relogins = self.api.relogins
        self.api = self.c.api()
        self.api.relogins = relogins
        await self.act("login", self.login)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--think", type=float, default=30, help="mean seconds between a phone's actions")
    ap.add_argument("--minutes", type=float, default=0, help="stop after this long (0: when run/crowd.stop appears)")
    ap.add_argument("--wave-every", type=float, default=15, help="minutes between bursts of relatives signing up")
    ap.add_argument("--wave-size", type=int, default=10)
    ap.add_argument("--newcomers", type=int, default=300, help="relatives the crowd invites on its own, waves aside")
    ap.add_argument("--seed", type=int, default=2)
    a = ap.parse_args()
    seed = json.load(open(os.path.join(RUN, "seed.json")))
    if os.path.exists(STOP):
        os.remove(STOP)
    photo_bytes(random.Random(0))  # makes the base pictures before the clock starts

    async def go():
        host = legacy()["distribution_id"].lower() + ".cloudfront.localhost.floci.io"
        # every phone has its own connection, as real ones do: a shared pool queues them and counts its wait as Shoebox's
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0)) as http:
            await Crowd(a, seed, http, host).run()
    asyncio.run(go())


if __name__ == "__main__":
    main()
