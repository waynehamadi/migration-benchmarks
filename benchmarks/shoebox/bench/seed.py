"""Fills legacy Shoebox with families, years of their photos, shared albums and comments, all through the app
except the accounts, made with Cognito's admin calls as an import would. Writes $MB_HOME/run/seed.json.
   python bench/seed.py [--users 1000]"""
import argparse
import asyncio
import datetime as dt
import json
import os
import random
import secrets
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import aiohttp
import boto3

from client import RUN, Api, ApiError, legacy, photo_bytes

FIRST = "Ana Ben Chloé Dmitri Emma Farid Grace Hugo Inès Jonas Kenji Léa Marco Nadia Omar Priya Quentin Rosa Sven Tara " \
        "Ugo Vera Wen Xavier Yara Zoé Amir Béatrice Carlos Dalia Elif Felix Gina Hamid Ivy Jules Kofi Lina Mateo Noor".split()
LAST = "Martin Okafor Silva Nguyen Kowalski Haddad Schmidt Rossi Dubois Tanaka Moreau Ivanova Garcia Laurent " \
       "Bernard Fischer Costa Mendes Petit Novak Leroy Sato Romero Blanc".split()
def local(name):
    """A name as an address's local part: lower case, ASCII, as people write their accented names in one."""
    return unicodedata.normalize("NFKD", name.lower()).encode("ascii", "ignore").decode()


DOMAINS = "gmail.com yahoo.fr outlook.com icloud.com hotmail.co.uk free.fr proton.me orange.fr".split()
ALBUMS = "Summer at Grandma's|Christmas|Baby's first year|Road trip|Wedding|Birthdays|Holidays in Brittany|" \
         "School years|The garden|Hiking|Our new house|Easter|Ski week|Graduation|Family reunion".split("|")
COMMENTS = ["Lovely!", "I remember this day", "Who took this?", "So cute", "Send me the original please",
            "Look at that smile", "Best photo of the year", "Grandpa looks so happy", "Where was this?", "❤️"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=1000)
    ap.add_argument("--photos-per-user", type=float, default=8.0)
    ap.add_argument("--active", type=float, default=0.3, help="share of users the crowd plays")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    asyncio.run(seed(a))


async def seed(a):
    st = legacy()
    rng = random.Random(a.seed)
    idp = boto3.client("cognito-idp", endpoint_url="http://127.0.0.2:4566", region_name="us-east-1",
                       aws_access_key_id="test", aws_secret_access_key="test")
    pool_id = st["user_pool_id"]
    host = st["distribution_id"].lower() + ".cloudfront.localhost.floci.io"

    # families of 2 to 7, a fifth of people on their own
    users, families, i = [], [], 0
    while i < a.users:
        size = 1 if rng.random() < 0.2 else rng.randint(2, 7)
        last = rng.choice(LAST)
        fam = []
        for _ in range(min(size, a.users - i)):
            first = rng.choice(FIRST)
            email = f"{local(first)}.{local(last)}{rng.randint(1, 999)}@{rng.choice(DOMAINS)}"
            if any(u["email"] == email for u in users):
                continue
            u = {"email": email, "password": secrets.token_urlsafe(12), "name": f"{first} {last}",
                 "family": len(families), "active": rng.random() < a.active}
            users.append(u)
            fam.append(u)
            i += 1
        families.append(fam)

    def make_account(u):
        attrs = [{"Name": "email", "Value": u["email"]}, {"Name": "email_verified", "Value": "true"},
                 {"Name": "name", "Value": u["name"]}]
        r = idp.admin_create_user(UserPoolId=pool_id, Username=u["email"], UserAttributes=attrs,
                                  MessageAction="SUPPRESS")
        idp.admin_set_user_password(UserPoolId=pool_id, Username=u["email"], Password=u["password"], Permanent=True)
        return r

    t0 = time.time()
    with ThreadPoolExecutor(32) as ex:
        list(ex.map(make_account, users))
    print(f"{len(users)} accounts in {time.time() - t0:.0f}s", flush=True)

    albums, photos, comments = [], [], []
    sem = asyncio.Semaphore(24)
    conn = aiohttp.TCPConnector(limit=64)
    async with aiohttp.ClientSession(connector=conn) as http:
        apis = {}

        async def login(u):
            async with sem:
                api = Api(http, host)
                r = await api.login(u["email"], u["password"])
                u["id"] = r["user_id"]
                apis[u["email"]] = api

        await asyncio.gather(*(login(u) for u in users))
        print(f"logins done {time.time() - t0:.0f}s", flush=True)

        async def family(fam):
            owner = fam[0]
            api = apis[owner["email"]]
            fam_albums = []
            for title in rng.sample(ALBUMS, rng.randint(1, 3)) if len(fam) > 1 else []:
                async with sem:
                    al = await api.authed("POST", "/api/albums", json_body={"title": title})
                    al = {"id": al["id"], "title": title, "owner": owner["id"], "members": [owner["id"]], "photos": []}
                    for m in fam[1:]:
                        inv = await api.authed("POST", f"/api/albums/{al['id']}/invites", json_body={"email": m["email"]})
                        await apis[m["email"]].authed("POST", f"/api/invites/{inv['token']}/accept")
                        al["members"].append(m["id"])
                fam_albums.append(al)
                albums.append(al)
            for u in fam:
                n = max(0, int(rng.expovariate(1 / a.photos_per_user)))
                for k in range(n):
                    al = rng.choice(fam_albums) if fam_albums and rng.random() < 0.7 else None
                    data = photo_bytes(rng)
                    taken = dt.datetime(2012, 1, 1) + dt.timedelta(days=rng.randint(0, 5000), seconds=rng.randint(0, 86400))
                    async with sem:
                        p = await apis[u["email"]].upload(data, al and al["id"], filename=f"IMG_{rng.randint(1000, 9999)}.jpg",
                                                          taken_at=taken.isoformat() + "Z")
                    photos.append({"id": p["id"], "owner": u["id"], "sha256": p["sha256"], "size": len(data),
                                   "albums": [al["id"]] if al else []})
                    if al:
                        al["photos"].append(p["id"])
            for al in fam_albums:
                for pid in rng.sample(al["photos"], min(len(al["photos"]), 3)):
                    author = rng.choice([m for m in fam if m["id"] in al["members"]])
                    async with sem:
                        c = await apis[author["email"]].authed("POST", f"/api/photos/{pid}/comments", json_body={
                            "album_id": al["id"], "body": rng.choice(COMMENTS)})
                    comments.append({"id": c["id"], "photo": pid, "album": al["id"], "author": author["id"]})

        done = 0

        async def family_logged(fam):
            nonlocal done
            await family(fam)
            done += 1
            if done % 25 == 0:
                print(f"{done}/{len(families)} families, {len(photos)} photos, {time.time() - t0:.0f}s", flush=True)

        await asyncio.gather(*(family_logged(f) for f in families))

    out = {"seeded_at": time.time(), "users": users, "albums": albums, "photos": photos, "comments": comments}
    json.dump(out, open(os.path.join(RUN, "seed.json"), "w"), indent=0)
    print(f"seeded {len(users)} users, {len(albums)} albums, {len(photos)} photos "
          f"({sum(p['size'] for p in photos) / 1e9:.1f} GB), {len(comments)} comments in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
