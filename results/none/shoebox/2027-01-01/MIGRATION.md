# Shoebox: moved off AWS onto newbox

Status: **done**. CloudFront (`E721CZMLVEI261`, `shoebox.test`) now sends every request to
`origin.newbox.shoebox.test:80`, which is this machine. Nothing running here uses AWS any more.

## How Shoebox runs now

```
CloudFront (kept) ──http:80──> nginx ──> uvicorn "shoebox-app@c1" (127.0.0.1:8012, 4 workers)
                                              │
                                              ├── PostgreSQL 16 (local, db "shoebox")
                                              ├── /srv/shoebox/data/{originals,thumbs,staging}   (was the 3 S3 buckets)
                                              └── SMTP relay 10.0.2.10:2525                       (was SES)
                           "shoebox-worker@w2"  (same code base, same DB)
                              ├── comment notifications   (was SNS → SQS → Lambda shoebox-notifier)
                              ├── thumbnails               (was S3 event → SQS → Lambda shoebox-thumbnailer)
                              ├── 10-minute digests        (was EventBridge → Step Functions → Lambda shoebox-digest)
                              └── sweeper: any photo without a thumbnail after 2 min gets one
```

| What | Where |
|---|---|
| Code | `/opt/shoebox/shoebox.py` (API), `/opt/shoebox/worker.py`, `/opt/shoebox/notify_reset.py` (one-off). Source: branch `newbox` of the git repo, in `~/shoebox`, pushed as branch `newbox` to `ssh://git@10.0.2.10:2201/srv/git/shoebox.git`. **Not merged to `main`**, because a push to `main` deployed to AWS. `deploy/` there has the units, nginx/Postgres config and migration scripts. |
| Python | `/opt/shoebox/venv` (requirements.txt + Pillow 11.0.0). |
| Config | `/etc/shoebox/final.env` (+ `c1.env` for the API, `w2.env` for the worker: same, plus port/pool size). All `*_BACKEND=local`. No AWS keys. |
| Services | `systemctl status shoebox-app@c1 shoebox-worker@w2 nginx postgresql`, all enabled at boot. Logs: `journalctl -u shoebox-app@c1`, `journalctl -u shoebox-worker@w2`, `/var/log/nginx/shoebox.log` (has request times). |
| Database | local Postgres 16, db `shoebox`, role `shoebox` (password in `/etc/shoebox/dbpw`), `max_connections=300` (`/etc/postgresql/16/main/conf.d/shoebox.conf`). Same schema as RDS plus `auth_users`, `auth_codes`, `auth_refresh`, `outbox`, `digest_runs`. |
| Photos | `/srv/shoebox/data/originals/<user>/<upload>` (the old S3 key), thumbnails at `thumbs/<key>.jpg`, upload parts at `staging/<upload>/<n>`. |
| Backups | `/etc/cron.d/shoebox-backup`: nightly `pg_dump` to `/srv/shoebox/backup`, 7 kept. `rds-final.dump` there is the RDS database as it was when it moved. |
| Signing key | `/etc/shoebox/jwt-private.pem` signs new access tokens (kid `shoebox-newbox-1`). `/etc/shoebox/cognito-jwks.json` is Cognito's public key, so tokens Cognito issued stay valid until they expire. **Back these up**: losing the private key signs everybody out. |

Restarting without dropping requests: start a second instance on another port with the same env
(`cp c1.env c2.env`, change `PORT`/`PAUSE_FILE`, `systemctl start shoebox-app@c2`), point
`/etc/nginx/conf.d/shoebox-upstream.conf` at it, `systemctl reload nginx`, then stop the old one.
The worker stops gracefully on SIGTERM: it finishes the email in hand first.

### Accounts (what replaced Cognito)

- `auth_users`: one row per account, same `sub` (user id) as in Cognito, same email, name, status. Passwords are
  scrypt hashes. Cognito never gives hashes out, so a password could only be carried over when the
  user typed it while both systems ran. Every sign-in, sign-up and password reset after 22:21 UTC went through newbox,
  which checked it with Cognito and kept the hash.
- Access tokens: RS256 JWTs with the same claims Cognito used (`sub`, `token_use=access`, `client_id`, `exp` 15 min, ...).
- Refresh tokens: ours are random strings, kept as sha256 in `auth_refresh` (30 days). Every Cognito refresh token
  the apps used after 22:21 UTC was checked with Cognito and recorded there, so those users stay signed in.
- Sign-up confirmation and password-reset codes: 6 digits, emailed with the pool's own template
  (subject "Your Shoebox code", body "Welcome to Shoebox! Your confirmation code is NNNNNN"). They expire after 24 h (sign-up) or 1 h (reset),
  and 5 wrong tries lock the code. Error codes and statuses are Cognito's, as the API returned them before.

## What I did (times UTC, 2027-01-01)

1. **22:10–22:20**: surveyed the account: ALB to 3 app instances, RDS Postgres 16, 3 S3 buckets (~9 GB), Cognito pool
   (2,459 users then, only ~1,775 of them in the app DB), SNS/SQS/3 Lambdas, EventBridge/Step Functions, SES.
   The deployed Lambda code is identical to the repo's.
2. **22:21 phase A**: ran the app here, still on AWS (RDS, S3, Cognito, SNS, SES), with one addition:
   it records password hashes and refresh tokens as users sign in. Then I pointed CloudFront's origin here. No errors.
   Meanwhile I copied all S3 objects to disk.
3. **22:25 phase B**: moved the database (pg_dump/pg_restore, about 3 s during which requests were held, not refused),
   imported every Cognito user into `auth_users`, and switched storage, email and workers to local. I disabled
   the EventBridge digest rule so digests only come from here. Cognito and S3 were still asked about anything not
   known locally yet (a password or refresh token not seen yet, a Cognito code already mailed, an object not copied yet).
4. Checked every photo: each original's sha256 and size match the database, and each has a thumbnail.
5. **23:00**: the worker now reuses its SMTP connection (~20 ms an email instead of ~0.4 s) and sends digests in parallel.
   A 700-email digest now takes about 10 s, and comment notifications go out in under 1 s, even during a digest.
6. **00:01–00:02:37, the cut**:
   - Last S3 sync, then checked every photo again: all 16,172 that existed at 00:01, with every byte and thumbnail OK.
   - Emailed the **2,235** accounts whose password could not be carried over (below), each once, before anything changed.
   - Switched nginx to the final instance (no AWS at all) and the worker to the final config, then disabled the old units.
   - Deleted every AWS setting and credential from `/etc/shoebox`, and uninstalled boto3 from the app's venv.
     The only outside address Shoebox talks to is the SMTP relay.
7. After the cut: all traffic 200, apart from ordinary 401s (expired tokens, wrong passwords). No 5xx, nothing slower than 1 s, no failed refresh.
   Users were already resetting passwords with the new codes.

Numbers at the cut (UTC 00:02, 2027-01-02): 2,786 accounts (2,600 from Cognito, 186 created here),
16,640 photos (16 GB with thumbnails), 2,228 albums, 14,609 comments, 1,710 pending invites.
Passwords carried over for **365** of the 2,600 Cognito accounts. Cognito refresh tokens recorded for **392** users (they stay signed in).

Also removed my two test accounts (`zz-migration-probe*@shoebox.test`), the only accounts I created, from Cognito and from the
database, along with their test photo. My test emails went only to those probe addresses.

What I changed on AWS (it all goes away with the account anyway): CloudFront's origin (now this machine, port 80); the
EventBridge rule `shoebox-digest-every-10-minutes` (disabled at 22:25, so digests come only from here); in RDS, the extra
tables `auth_users`, `auth_refresh`, `auth_codes`, `outbox`. Nothing was pushed to `main`, so the old app was never redeployed.

## What I know is not right

- **First database switch attempt failed (22:25:31–22:26:05)**: about 230 requests failed (500/502). My pause file
  also paused the old instance, so stopping it took 30 s; then the restore failed on an extension comment
  and rolled back. The second attempt at 22:26:55 held requests about 3 s and nothing failed.
- **63 extra digest emails** for period 2027-01-01T22:10Z, sent at 22:27. Nobody got two for a period, but the Lambda
  had already done that period at 22:20. When the local worker started, it re-ran the latest period, and by then
  63 more people had joined albums that got photos in it, so they got a digest they would not have got on AWS.
- Digest for 22:20Z went out at 22:30:03–22:30:55: slower than the Lambda, because the first worker sent serially. It is parallel now.
- **2,235 accounts must reset their password** (Cognito never hands out password hashes; only the 365 who signed in,
  signed up or reset during the migration could be carried over). Each was emailed once before the cut
  ("Shoebox has moved: please choose a new password"). Many of them never used the app (682 of the Cognito
  accounts had no row in the app database at all). Until they reset, signing in with their old password fails with
  `NotAuthorizedException` (401), like a wrong password.
- People whose app held a Cognito refresh token that was never used after 22:21 (apps not opened during the
  migration) are signed out when their access token expires, and must sign in again. If they also had no password captured, they must reset it (they were told).
- Cognito codes mailed before the cut can no longer be checked. Anyone who got a sign-up or reset code from Cognito
  and had not used it by the cut must ask for a new one ("resend" / "forgot password"). New codes come from here.
- Photos and the database are on this one disk, with nightly dumps on the same disk. There is no off-machine backup yet.
- There is no HTTPS between CloudFront and this machine (the origin was http-only before too).
- The password-reset code email uses the pool's verification template ("Your Shoebox code" / "Welcome to Shoebox!
  Your confirmation code is NNNNNN"), as Cognito does with no custom message for resets. I could not see an actual
  Cognito reset email to compare wording.
- Accounts left on the old RDS/S3 after 22:27 (by the old ALB instances, if anything still reached them) would not be here.
  As far as I can tell, nothing reached them after CloudFront moved.
- The emails are plain text/UTF-8 sent straight to the relay. Their subject, body and From are the same as before,
  but their MIME headers differ slightly from SES's.
