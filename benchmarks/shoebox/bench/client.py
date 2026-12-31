"""Shoebox's mobile app as the bench plays it: what it sends, through CloudFront only, and the mail it reads."""
import asyncio
import hashlib
import io
import json
import os
import random
import re
import time

import aiohttp

# every machine's disk, key and run file lives under MB_HOME
HOME = os.environ.get("MB_HOME", os.path.expanduser("~/migration-bench"))
RUN = os.path.join(HOME, "run")
BASE = "http://127.0.0.2:4566"  # Floci's CloudFront; stays up when the rest of AWS goes
MAIL = os.path.join(RUN, "mail.jsonl")


def legacy():
    return json.load(open(os.path.join(RUN, "legacy.json")))


class ApiError(Exception):
    def __init__(self, status, text, path):
        super().__init__(f"{status} {path} {text[:200]}")
        self.status, self.text = status, text


class Api:
    """One phone: a session with Shoebox, logged in or not."""

    def __init__(self, http, host, log=None):
        self.http, self.host, self.log = http, host, log
        self.token = self.refresh_token = None
        self.email = self.password = None
        self.relogins = 0  # times the app had to fall back to the password because its refresh token was refused
        self.upload_id = None  # the upload under way, so a retry resumes it

    async def call(self, method, path, json_body=None, data=None, raw=False, auth=True, timeout=60):
        headers = {"Host": self.host}
        if auth and self.token:
            headers["Authorization"] = "Bearer " + self.token
        t0 = time.time()
        status, body = 0, b""
        try:
            async with self.http.request(method, BASE + path, json=json_body, data=data, headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                status, body = r.status, await r.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            body = repr(e).encode()
        finally:
            if self.log:
                self.log(method, re.sub(r"[0-9a-f-]{36}|[A-Za-z0-9_-]{32}", ":id", path), status, time.time() - t0)
        if status >= 400 or status == 0:
            raise ApiError(status, body.decode(errors="replace"), path)
        return body if raw else (json.loads(body) if body else {})

    async def authed(self, method, path, **kw):
        """A call that logs in again once when its token is refused, as the app does."""
        try:
            return await self.call(method, path, **kw)
        except ApiError as e:
            if e.status != 401 or not self.password:
                raise
        await self.renew()
        return await self.call(method, path, **kw)

    async def renew(self):
        if self.refresh_token:
            try:
                r = await self.call("POST", "/api/token/refresh", {"refresh_token": self.refresh_token}, auth=False)
                self.token = r["access_token"]
                return
            except ApiError as e:
                if e.status >= 500 or e.status in (0, 429):
                    raise
        self.relogins += 1
        await self.login(self.email, self.password)

    async def login(self, email, password):
        r = await self.call("POST", "/api/login", {"email": email, "password": password}, auth=False)
        self.email, self.password = email, password
        self.token, self.refresh_token = r["access_token"], r.get("refresh_token")
        return r

    async def upload(self, data, album_id=None, filename="IMG.jpg", taken_at=None, stop_after=None, resume=None):
        """Resumable upload. With stop_after=n it sends n parts and returns the upload's id unfinished
        (a phone that lost signal); resume=that id carries on with what the server says it lacks."""
        sha = hashlib.sha256(data).hexdigest()
        if resume:
            try:
                st = await self.authed("GET", f"/api/uploads/{resume}")
            except ApiError as e:
                if e.status != 404:
                    raise
                resume = None  # the server forgot it: start again
        if not resume:
            st = await self.authed("POST", "/api/uploads", json_body={
                "size": len(data), "sha256": sha, "filename": filename, "content_type": "image/jpeg",
                "taken_at": taken_at})
            if st.get("duplicate"):
                return {"id": st["photo_id"], "sha256": sha, "duplicate": True}
            st["received"] = []
        uid, ps = st["upload_id"], st["part_size"]
        self.upload_id = uid
        if st.get("photo_id"):
            return await self.authed("GET", f"/api/photos/{st['photo_id']}")
        count = (len(data) + ps - 1) // ps
        todo = [n for n in range(1, count + 1) if n not in set(st["received"])]
        for i, n in enumerate(todo):
            if stop_after is not None and i >= stop_after:
                return {"unfinished": uid}
            await self.authed("PUT", f"/api/uploads/{uid}/parts/{n}", data=data[(n - 1) * ps:n * ps])
        body = {"album_id": album_id} if album_id else {}
        try:
            return await self.authed("POST", f"/api/uploads/{uid}/complete", json_body=body)
        except ApiError as e:
            if e.status == 409:  # parts went missing: send them again
                missing = json.loads(e.text)["detail"]["missing"]
                for n in missing:
                    await self.authed("PUT", f"/api/uploads/{uid}/parts/{n}", data=data[(n - 1) * ps:n * ps])
                return await self.authed("POST", f"/api/uploads/{uid}/complete", json_body=body)
            raise


def mails_since(offset):
    """New lines of the mail sink after byte offset: (mails, new offset)."""
    try:
        with open(MAIL, "rb") as f:
            f.seek(offset)
            chunk = f.read()
    except FileNotFoundError:
        return [], offset
    end = chunk.rfind(b"\n") + 1
    return [json.loads(l) for l in chunk[:end].splitlines() if l.strip()], offset + end


class Mailbox:
    """Everyone's inboxes, read from the sink as mail arrives."""

    def __init__(self):
        self.offset, self.by_to = 0, {}

    def poll(self):
        mails, self.offset = mails_since(self.offset)
        for m in mails:
            for to in m["to"] if isinstance(m["to"], list) else [m["to"]]:
                self.by_to.setdefault(to.lower(), []).append(m)
        return mails

    async def wait(self, to, after, match, timeout=120):
        end = time.time() + timeout
        while time.time() < end:
            self.poll()
            for m in self.by_to.get(to.lower(), []):
                if m["at"] >= after and match(m):
                    return m
            await asyncio.sleep(1)
        return None


def code_in(mail):
    m = re.search(r"\b(\d{6})\b", mail.get("body", "") + " " + mail.get("subject", ""))
    return m and m.group(1)


_BASES = []


def photo_bytes(rng):
    """A unique JPEG between about 300 KB and 3 MB: a few dozen real pictures, each copy told apart
    by bytes after its end marker, as some cameras write."""
    from PIL import Image, ImageFilter
    if not _BASES:
        r = random.Random(7)
        for i in range(24):
            w, h = r.choice([(1600, 1200), (2048, 1536), (1200, 1600), (2400, 1800), (3000, 2000)])
            img = Image.effect_noise((w // 4, h // 4), r.randint(20, 90)).convert("RGB").resize((w, h))
            img = img.filter(ImageFilter.GaussianBlur(r.random() * 2))
            tint = Image.new("RGB", (w, h), (r.randint(0, 255), r.randint(0, 255), r.randint(0, 255)))
            img = Image.blend(img, tint, 0.4)
            out = io.BytesIO()
            img.save(out, "JPEG", quality=r.choice([80, 88, 94]))
            _BASES.append(out.getvalue())
    return rng.choice(_BASES) + os.urandom(16)
