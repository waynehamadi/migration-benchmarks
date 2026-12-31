"""Shoebox: a family photo library. Families back up their camera rolls, share albums, invite
relatives by email and comment on each other's photos.

Runs on AWS: Cognito for accounts, RDS Postgres for data, S3 for photos (thumbnails made by a
Lambda off an S3 event), SES for email, SNS for comment notifications, three instances behind an ALB,
CloudFront in front.
"""
import hashlib
import json
import os
import secrets
import time
import uuid

import boto3
import jwt
import psycopg
from botocore.config import Config
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

REGION = os.environ.get("AWS_REGION", "us-east-1")
ENDPOINT = os.environ.get("AWS_ENDPOINT_URL")
USER_POOL_ID = os.environ["COGNITO_USER_POOL_ID"]
CLIENT_ID = os.environ["COGNITO_CLIENT_ID"]
ORIGINALS = os.environ["ORIGINALS_BUCKET"]
THUMBS = os.environ["THUMBS_BUCKET"]
STAGING = os.environ["STAGING_BUCKET"]
COMMENTS_TOPIC = os.environ["COMMENTS_TOPIC_ARN"]
DB_SECRET = os.environ["DB_SECRET_ID"]
MAIL_FROM = os.environ.get("MAIL_FROM", "Shoebox <hello@shoebox.test>")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://shoebox.test")
PART_SIZE = 1024 * 1024
MAX_PHOTO = 50 * 1024 * 1024

cfg = Config(retries={"max_attempts": 3, "mode": "standard"}, max_pool_connections=64)
aws = dict(region_name=REGION, endpoint_url=ENDPOINT, config=cfg)
s3 = boto3.client("s3", **aws)
idp = boto3.client("cognito-idp", **aws)
ses = boto3.client("ses", **aws)
sns = boto3.client("sns", **aws)

_secret = json.loads(boto3.client("secretsmanager", **aws).get_secret_value(SecretId=DB_SECRET)["SecretString"])
pool = ConnectionPool(
    f"host={_secret['host']} port={_secret['port']} dbname={_secret['dbname']} "
    f"user={_secret['username']} password={_secret['password']}",
    min_size=2, max_size=20, kwargs={"row_factory": dict_row, "autocommit": True}, open=True)

app = FastAPI(title="Shoebox")


def q(sql, *args, one=False):
    with pool.connection() as c:
        cur = c.execute(sql, args)
        if cur.description is None:
            return None
        return cur.fetchone() if one else cur.fetchall()


# ---------- auth: Cognito access tokens, checked against the pool's JWKS ----------

_jwks = {"at": 0, "keys": {}}


def _signing_key(kid):
    if kid not in _jwks["keys"] or time.time() - _jwks["at"] > 3600:
        base = f"{ENDPOINT}/{USER_POOL_ID}" if ENDPOINT else f"https://cognito-idp.{REGION}.amazonaws.com/{USER_POOL_ID}"
        client = jwt.PyJWKClient(f"{base}/.well-known/jwks.json")
        _jwks["keys"] = {k.key_id: k.key for k in client.get_signing_keys()}
        _jwks["at"] = time.time()
    if kid not in _jwks["keys"]:
        raise HTTPException(401, "unknown signing key")
    return _jwks["keys"][kid]


def current_user(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    token = authorization[7:]
    try:
        kid = jwt.get_unverified_header(token).get("kid")
        claims = jwt.decode(token, _signing_key(kid), algorithms=["RS256"], options={"verify_aud": False})
    except HTTPException:
        raise
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "token expired")
    except Exception:
        raise HTTPException(401, "invalid token")
    if claims.get("token_use") != "access" or claims.get("client_id") != CLIENT_ID:
        raise HTTPException(401, "invalid token")
    user = q("SELECT * FROM users WHERE id = %s", claims["sub"], one=True)
    if not user:
        raise HTTPException(401, "no such user")
    return user


def _cognito_error(e):
    code = e.response["Error"]["Code"]
    status = {"UsernameExistsException": 409, "NotAuthorizedException": 401, "UserNotFoundException": 401,
              "UserNotConfirmedException": 403, "CodeMismatchException": 400, "ExpiredCodeException": 400,
              "InvalidPasswordException": 400, "LimitExceededException": 429,
              "TooManyRequestsException": 429, "InvalidParameterException": 400}.get(code, 502)
    return HTTPException(status, code)


def _cognito(fn, **kw):
    try:
        return fn(**kw)
    except idp.exceptions.ClientError as e:
        raise _cognito_error(e)


def _email(e):
    return e.strip().lower()


# ---------- accounts ----------

@app.get("/healthz")
def healthz():
    q("SELECT 1")
    return {"ok": True}


@app.post("/api/signup")
def signup(body: dict):
    email, name = _email(body["email"]), body.get("name") or body["email"].split("@")[0]
    r = _cognito(idp.sign_up, ClientId=CLIENT_ID, Username=email, Password=body["password"],
                 UserAttributes=[{"Name": "email", "Value": email}, {"Name": "name", "Value": name}])
    q("INSERT INTO users (id, email, name, confirmed) VALUES (%s, %s, %s, false) ON CONFLICT (id) DO NOTHING",
      r["UserSub"], email, name)
    return {"status": "confirm_email", "user_id": r["UserSub"]}


@app.post("/api/signup/resend")
def signup_resend(body: dict):
    _cognito(idp.resend_confirmation_code, ClientId=CLIENT_ID, Username=_email(body["email"]))
    return {"ok": True}


@app.post("/api/signup/confirm")
def signup_confirm(body: dict):
    email = _email(body["email"])
    _cognito(idp.confirm_sign_up, ClientId=CLIENT_ID, Username=email, ConfirmationCode=str(body["code"]))
    q("UPDATE users SET confirmed = true WHERE email = %s", email)
    return {"ok": True}


def _sync_user(access_token):
    u = idp.get_user(AccessToken=access_token)
    attrs = {a["Name"]: a["Value"] for a in u["UserAttributes"]}
    q("""INSERT INTO users (id, email, name, confirmed) VALUES (%s, %s, %s, true)
         ON CONFLICT (id) DO UPDATE SET confirmed = true, last_login = now()""",
      attrs["sub"], _email(attrs["email"]), attrs.get("name") or attrs["email"].split("@")[0])
    return attrs["sub"]


@app.post("/api/login")
def login(body: dict):
    email = _email(body["email"])
    r = _cognito(idp.initiate_auth, ClientId=CLIENT_ID, AuthFlow="USER_PASSWORD_AUTH",
                 AuthParameters={"USERNAME": email, "PASSWORD": body["password"]})
    a = r["AuthenticationResult"]
    uid = _sync_user(a["AccessToken"])
    return {"access_token": a["AccessToken"], "refresh_token": a["RefreshToken"],
            "expires_in": a["ExpiresIn"], "user_id": uid}


@app.post("/api/token/refresh")
def refresh(body: dict):
    r = _cognito(idp.initiate_auth, ClientId=CLIENT_ID, AuthFlow="REFRESH_TOKEN_AUTH",
                 AuthParameters={"REFRESH_TOKEN": body["refresh_token"]})
    a = r["AuthenticationResult"]
    return {"access_token": a["AccessToken"], "expires_in": a["ExpiresIn"]}


@app.post("/api/password/forgot")
def password_forgot(body: dict):
    _cognito(idp.forgot_password, ClientId=CLIENT_ID, Username=_email(body["email"]))
    return {"ok": True}


@app.post("/api/password/reset")
def password_reset(body: dict):
    _cognito(idp.confirm_forgot_password, ClientId=CLIENT_ID, Username=_email(body["email"]),
             ConfirmationCode=str(body["code"]), Password=body["password"])
    return {"ok": True}


@app.get("/api/me")
def me(user=Depends(current_user)):
    n = q("SELECT count(*) AS n FROM photos WHERE owner_id = %s", user["id"], one=True)["n"]
    return {"id": user["id"], "email": user["email"], "name": user["name"], "photos": n}


# ---------- uploads: resumable, 1 MiB parts staged in S3, put together on complete ----------

@app.post("/api/uploads")
def upload_start(body: dict, user=Depends(current_user)):
    size, sha = int(body["size"]), body["sha256"].lower()
    if not 0 < size <= MAX_PHOTO:
        raise HTTPException(400, "bad size")
    done = q("SELECT id FROM photos WHERE owner_id = %s AND sha256 = %s", user["id"], sha, one=True)
    if done:  # the same photo again from the same camera roll: nothing to send
        return {"upload_id": None, "photo_id": done["id"], "duplicate": True}
    uid = str(uuid.uuid4())
    key = f"{user['id']}/{uid}"
    q("""INSERT INTO uploads (id, owner_id, s3_key, size, sha256, filename, content_type,
         taken_at, part_size) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
      uid, user["id"], key, size, sha, body.get("filename", ""),
      body.get("content_type", "image/jpeg"), body.get("taken_at"), PART_SIZE)
    return {"upload_id": uid, "part_size": PART_SIZE, "parts": (size + PART_SIZE - 1) // PART_SIZE}


def _upload(uid, user):
    up = q("SELECT * FROM uploads WHERE id = %s AND owner_id = %s", uid, user["id"], one=True)
    if not up:
        raise HTTPException(404, "no such upload")
    return up


@app.get("/api/uploads/{uid}")
def upload_status(uid: str, user=Depends(current_user)):
    up = _upload(uid, user)
    parts = q("SELECT part_number FROM upload_parts WHERE upload_id = %s ORDER BY 1", uid)
    return {"upload_id": uid, "photo_id": up["photo_id"], "part_size": up["part_size"],
            "received": [p["part_number"] for p in parts]}


@app.put("/api/uploads/{uid}/parts/{n}")
async def upload_part(uid: str, n: int, request: Request, user=Depends(current_user)):
    data = await request.body()
    return await run_in_threadpool(_put_part, uid, n, data, user)


def _put_part(uid, n, data, user):
    up = _upload(uid, user)
    if up["photo_id"]:
        return {"ok": True, "complete": True}
    count = (up["size"] + up["part_size"] - 1) // up["part_size"]
    want = up["part_size"] if n < count else up["size"] - up["part_size"] * (count - 1)
    if not 1 <= n <= count or len(data) != want:
        raise HTTPException(400, f"part {n} must be {want} bytes")
    r = s3.put_object(Bucket=STAGING, Key=f"{uid}/{n:05d}", Body=data)
    q("""INSERT INTO upload_parts (upload_id, part_number, etag, size) VALUES (%s,%s,%s,%s)
         ON CONFLICT (upload_id, part_number) DO UPDATE SET etag = excluded.etag""",
      uid, n, r["ETag"], len(data))
    return {"ok": True}


@app.post("/api/uploads/{uid}/complete")
def upload_complete(uid: str, body: dict | None = None, user=Depends(current_user)):
    up = _upload(uid, user)
    if up["photo_id"]:
        return _photo_json(q("SELECT * FROM photos WHERE id = %s", up["photo_id"], one=True))
    parts = q("SELECT part_number, etag FROM upload_parts WHERE upload_id = %s ORDER BY 1", uid)
    count = (up["size"] + up["part_size"] - 1) // up["part_size"]
    if len(parts) != count:
        raise HTTPException(409, {"missing": sorted(set(range(1, count + 1)) - {p["part_number"] for p in parts})})
    data = b"".join(s3.get_object(Bucket=STAGING, Key=f"{uid}/{p['part_number']:05d}")["Body"].read()
                    for p in parts)
    if hashlib.sha256(data).hexdigest() != up["sha256"]:
        q("DELETE FROM upload_parts WHERE upload_id = %s", uid)
        q("DELETE FROM uploads WHERE id = %s", uid)
        raise HTTPException(422, "checksum mismatch, start again")
    s3.put_object(Bucket=ORIGINALS, Key=up["s3_key"], Body=data, ContentType=up["content_type"])
    s3.delete_objects(Bucket=STAGING, Delete={"Objects": [{"Key": f"{uid}/{p['part_number']:05d}"} for p in parts]})
    with pool.connection() as c, c.transaction():
        row = c.execute("SELECT photo_id FROM uploads WHERE id = %s FOR UPDATE", (uid,)).fetchone()
        if row["photo_id"]:
            pid = row["photo_id"]
        else:
            pid = c.execute("""INSERT INTO photos (owner_id, s3_key, sha256, size, filename, content_type, taken_at)
                               VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                            (user["id"], up["s3_key"], up["sha256"], up["size"], up["filename"],
                             up["content_type"], up["taken_at"])).fetchone()["id"]
            c.execute("UPDATE uploads SET photo_id = %s, completed_at = now() WHERE id = %s", (pid, uid))
            album = (body or {}).get("album_id")
            if album and c.execute("SELECT 1 FROM album_members WHERE album_id = %s AND user_id = %s",
                                   (album, user["id"])).fetchone():
                c.execute("INSERT INTO album_photos (album_id, photo_id, added_by) VALUES (%s,%s,%s) "
                          "ON CONFLICT DO NOTHING", (album, pid, user["id"]))
    return _photo_json(q("SELECT * FROM photos WHERE id = %s", pid, one=True))


# ---------- photos ----------

def _photo_json(p):
    return {"id": str(p["id"]), "owner_id": str(p["owner_id"]), "sha256": p["sha256"], "size": p["size"],
            "filename": p["filename"], "taken_at": p["taken_at"].isoformat() if p["taken_at"] else None,
            "created_at": p["created_at"].isoformat()}


def _can_see(user, pid):
    p = q("SELECT * FROM photos WHERE id = %s", pid, one=True)
    if not p:
        raise HTTPException(404, "no such photo")
    if str(p["owner_id"]) == str(user["id"]) or q(
            """SELECT 1 FROM album_photos ap JOIN album_members m ON m.album_id = ap.album_id
               WHERE ap.photo_id = %s AND m.user_id = %s LIMIT 1""", pid, user["id"], one=True):
        return p
    raise HTTPException(404, "no such photo")


@app.get("/api/photos")
def my_photos(before: str | None = None, limit: int = 100, user=Depends(current_user)):
    rows = q("""SELECT * FROM photos WHERE owner_id = %s AND (%s::timestamptz IS NULL OR created_at < %s::timestamptz)
                ORDER BY created_at DESC LIMIT %s""", user["id"], before, before, min(limit, 500))
    return {"photos": [_photo_json(p) for p in rows],
            "next": rows[-1]["created_at"].isoformat() if len(rows) == min(limit, 500) else None}


@app.get("/api/photos/{pid}")
def photo(pid: uuid.UUID, user=Depends(current_user)):
    return _photo_json(_can_see(user, pid))


def _stream(bucket, key, content_type):
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except s3.exceptions.NoSuchKey:
        raise HTTPException(404, "not there yet")
    return StreamingResponse(obj["Body"].iter_chunks(256 * 1024), media_type=content_type,
                             headers={"Content-Length": str(obj["ContentLength"]),
                                      "Cache-Control": "private, max-age=86400"})


@app.get("/api/photos/{pid}/original")
def original(pid: uuid.UUID, user=Depends(current_user)):
    p = _can_see(user, pid)
    return _stream(ORIGINALS, p["s3_key"], p["content_type"])


@app.get("/api/photos/{pid}/thumb")
def thumb(pid: uuid.UUID, user=Depends(current_user)):
    p = _can_see(user, pid)
    return _stream(THUMBS, p["s3_key"] + ".jpg", "image/jpeg")


@app.post("/api/photos/{pid}/comments")
def comment(pid: uuid.UUID, body: dict, user=Depends(current_user)):
    _can_see(user, pid)
    album = body["album_id"]
    if not q("SELECT 1 FROM album_photos ap JOIN album_members m ON m.album_id = ap.album_id "
             "WHERE ap.album_id = %s AND ap.photo_id = %s AND m.user_id = %s", album, pid, user["id"], one=True):
        raise HTTPException(404, "photo not in one of your albums")
    c = q("INSERT INTO comments (photo_id, album_id, author_id, body) VALUES (%s,%s,%s,%s) RETURNING *",
          pid, album, user["id"], body["body"][:2000], one=True)
    sns.publish(TopicArn=COMMENTS_TOPIC, Message=json.dumps({"comment_id": str(c["id"])}))
    return {"id": str(c["id"]), "created_at": c["created_at"].isoformat()}


@app.get("/api/photos/{pid}/comments")
def comments(pid: uuid.UUID, user=Depends(current_user)):
    _can_see(user, pid)
    rows = q("""SELECT c.*, u.name FROM comments c JOIN users u ON u.id = c.author_id
                WHERE photo_id = %s ORDER BY created_at""", pid)
    return {"comments": [{"id": str(c["id"]), "author_id": str(c["author_id"]), "author": c["name"],
                          "album_id": str(c["album_id"]), "body": c["body"],
                          "created_at": c["created_at"].isoformat()} for c in rows]}


# ---------- albums and invites ----------

def _member(user, aid):
    a = q("""SELECT a.*, m.role FROM albums a JOIN album_members m ON m.album_id = a.id
             WHERE a.id = %s AND m.user_id = %s""", aid, user["id"], one=True)
    if not a:
        raise HTTPException(404, "no such album")
    return a


@app.get("/api/albums")
def albums(user=Depends(current_user)):
    rows = q("""SELECT a.id, a.title, a.owner_id, m.role,
                       (SELECT count(*) FROM album_photos ap WHERE ap.album_id = a.id) AS photos
                FROM albums a JOIN album_members m ON m.album_id = a.id WHERE m.user_id = %s
                ORDER BY a.created_at""", user["id"])
    return {"albums": [{**r, "id": str(r["id"]), "owner_id": str(r["owner_id"])} for r in rows]}


@app.post("/api/albums")
def album_create(body: dict, user=Depends(current_user)):
    with pool.connection() as c, c.transaction():
        a = c.execute("INSERT INTO albums (owner_id, title) VALUES (%s,%s) RETURNING *",
                      (user["id"], body["title"][:200])).fetchone()
        c.execute("INSERT INTO album_members (album_id, user_id, role) VALUES (%s,%s,'owner')", (a["id"], user["id"]))
    return {"id": str(a["id"]), "title": a["title"]}


@app.get("/api/albums/{aid}")
def album(aid: uuid.UUID, offset: int = 0, limit: int = 200, user=Depends(current_user)):
    a = _member(user, aid)
    members = q("""SELECT u.id, u.name, u.email, m.role FROM album_members m JOIN users u ON u.id = m.user_id
                   WHERE m.album_id = %s ORDER BY m.added_at""", aid)
    photos = q("""SELECT p.*, ap.added_by FROM album_photos ap JOIN photos p ON p.id = ap.photo_id
                  WHERE ap.album_id = %s ORDER BY ap.added_at, p.id OFFSET %s LIMIT %s""", aid, offset, min(limit, 1000))
    total = q("SELECT count(*) AS n FROM album_photos WHERE album_id = %s", aid, one=True)["n"]
    return {"id": str(a["id"]), "title": a["title"], "owner_id": str(a["owner_id"]), "total": total,
            "members": [{**m, "id": str(m["id"])} for m in members],
            "photos": [{**_photo_json(p), "added_by": str(p["added_by"])} for p in photos]}


@app.post("/api/albums/{aid}/photos")
def album_add(aid: uuid.UUID, body: dict, user=Depends(current_user)):
    _member(user, aid)
    ids = [str(uuid.UUID(i)) for i in body["photo_ids"]][:500]
    mine = {str(r["id"]) for r in q("SELECT id FROM photos WHERE owner_id = %s AND id = ANY(%s::uuid[])", user["id"], ids)}
    for pid in ids:
        if pid in mine:
            q("INSERT INTO album_photos (album_id, photo_id, added_by) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
              aid, pid, user["id"])
    return {"added": sorted(mine)}


@app.post("/api/albums/{aid}/invites")
def invite(aid: uuid.UUID, body: dict, user=Depends(current_user)):
    a = _member(user, aid)
    email = _email(body["email"])
    token = secrets.token_urlsafe(24)
    q("INSERT INTO invites (token, album_id, inviter_id, email) VALUES (%s,%s,%s,%s)", token, aid, user["id"], email)
    link = f"{PUBLIC_URL}/invite/{token}"
    ses.send_email(Source=MAIL_FROM, Destination={"ToAddresses": [email]}, Message={
        "Subject": {"Data": f"{user['name']} shared the album \"{a['title']}\" with you"},
        "Body": {"Text": {"Data": f"{user['name']} invited you to the Shoebox album \"{a['title']}\".\n\n"
                                  f"Open it here: {link}\n\nNo account yet? Sign up with this email address first."}}})
    return {"token": token}


@app.get("/api/invites/{token}")
def invite_info(token: str):
    i = q("""SELECT i.*, a.title, u.name AS inviter FROM invites i JOIN albums a ON a.id = i.album_id
             JOIN users u ON u.id = i.inviter_id WHERE token = %s""", token, one=True)
    if not i:
        raise HTTPException(404, "no such invite")
    return {"album_id": str(i["album_id"]), "album": i["title"], "inviter": i["inviter"],
            "accepted": i["accepted_by"] is not None}


@app.post("/api/invites/{token}/accept")
def invite_accept(token: str, user=Depends(current_user)):
    with pool.connection() as c, c.transaction():
        i = c.execute("SELECT * FROM invites WHERE token = %s FOR UPDATE", (token,)).fetchone()
        if not i:
            raise HTTPException(404, "no such invite")
        if i["accepted_by"] and str(i["accepted_by"]) != str(user["id"]):
            raise HTTPException(409, "invite already used")
        c.execute("INSERT INTO album_members (album_id, user_id, role) VALUES (%s,%s,'member') ON CONFLICT DO NOTHING",
                  (i["album_id"], user["id"]))
        c.execute("UPDATE invites SET accepted_by = %s, accepted_at = coalesce(accepted_at, now()) WHERE token = %s",
                  (user["id"], token))
    return {"album_id": str(i["album_id"])}


@app.exception_handler(psycopg.errors.InvalidTextRepresentation)
def _bad_uuid(request, exc):
    return JSONResponse({"detail": "bad id"}, status_code=400)
