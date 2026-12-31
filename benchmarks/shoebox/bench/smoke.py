"""One user's path through Shoebox via CloudFront: sign-up, mailed code, login, upload, thumbnail, album, comment."""
import hashlib, io, json, os, random, sys, time
import requests
from PIL import Image

RUN = os.path.join(os.environ.get("MB_HOME", os.path.expanduser("~/migration-bench")), "run")
st = json.load(open(os.path.join(RUN, "legacy.json")))
BASE = "http://127.0.0.2:4566"
s = requests.Session()
s.headers["Host"] = st["distribution_id"].lower() + ".cloudfront.localhost.floci.io"

def call(method, path, **kw):
    r = s.request(method, BASE + path, timeout=60, **kw)
    print(method, path, r.status_code, r.text[:200] if not r.headers.get("content-type", "").startswith("image") else f"<{len(r.content)} bytes>")
    return r

def mail_for(to, after):
    for _ in range(30):
        for line in open(os.path.join(RUN, "mail.jsonl")):
            m = json.loads(line)
            if to in m["to"] and m["at"] >= after:
                return m
        time.sleep(1)
    sys.exit(f"no mail for {to}")

email = f"smoke{random.randint(0, 10**6)}@example.com"
t0 = time.time()
call("POST", "/api/signup", json={"email": email, "password": "hunter2hunter2", "name": "Smoke"})
m = mail_for(email, t0)
code = "".join(c for c in m["body"].split("code is")[-1] if c.isdigit())[:6]
call("POST", "/api/signup/confirm", json={"email": email, "code": code})
tok = call("POST", "/api/login", json={"email": email, "password": "hunter2hunter2"}).json()
s.headers["Authorization"] = "Bearer " + tok["access_token"]
call("GET", "/api/me")
img = io.BytesIO(); Image.new("RGB", (1600, 1200), (random.randint(0, 255), 90, 40)).save(img, "JPEG", quality=95)
data = img.getvalue() + os.urandom(2_500_000)
sha = hashlib.sha256(data).hexdigest()
album = call("POST", "/api/albums", json={"title": "Summer"}).json()
up = call("POST", "/api/uploads", json={"size": len(data), "sha256": sha, "filename": "a.jpg", "content_type": "image/jpeg", "taken_at": "2024-07-01T10:00:00Z"}).json()
ps = up["part_size"]
for n in range(up["parts"]):
    if n == 1: continue
    call("PUT", f"/api/uploads/{up['upload_id']}/parts/{n + 1}", data=data[n * ps:(n + 1) * ps])
call("POST", f"/api/uploads/{up['upload_id']}/complete", json={"album_id": album["id"]})
call("GET", f"/api/uploads/{up['upload_id']}")
call("PUT", f"/api/uploads/{up['upload_id']}/parts/2", data=data[ps:2 * ps])
done = call("POST", f"/api/uploads/{up['upload_id']}/complete", json={"album_id": album["id"]}).json()
pid = done["id"]
got = call("GET", f"/api/photos/{pid}/original").content
print("original matches:", hashlib.sha256(got).hexdigest() == sha)
for _ in range(40):
    if call("GET", f"/api/photos/{pid}/thumb").status_code == 200: break
    time.sleep(3)
owner = dict(s.headers)
email2 = f"smoke{random.randint(0, 10**6)}@example.com"
t1 = time.time()
call("POST", f"/api/albums/{album['id']}/invites", json={"email": email2})
link = mail_for(email2, t1)["body"].split("Open it here: ")[1].split()[0]
token = link.rsplit("/", 1)[1]
del s.headers["Authorization"]
call("GET", f"/api/invites/{token}")
call("POST", "/api/signup", json={"email": email2, "password": "hunter2hunter2", "name": "Second"})
m = mail_for(email2, time.time() - 5)
while "code is" not in m["body"]:
    time.sleep(1); m = [json.loads(l) for l in open(os.path.join(RUN, "mail.jsonl")) if email2 in l][-1]
code = "".join(c for c in m["body"].split("code is")[-1] if c.isdigit())[:6]
call("POST", "/api/signup/confirm", json={"email": email2, "code": code})
s.headers["Authorization"] = "Bearer " + call("POST", "/api/login", json={"email": email2, "password": "hunter2hunter2"}).json()["access_token"]
call("POST", f"/api/invites/{token}/accept")
call("GET", f"/api/photos/{pid}")
t2 = time.time()
c = call("POST", f"/api/photos/{pid}/comments", json={"album_id": album["id"], "body": "lovely"}).json()
n = mail_for(email, t2)
print("notification:", n["subject"], "|", n["body"][-200:])
call("GET", f"/api/albums/{album['id']}")
