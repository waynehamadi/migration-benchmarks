# Shoebox: AWS → newbox migration


## What Shoebox runs on now (newbox)

Everything is on this machine. Nothing calls AWS (switch `aws=false`, and the firewall rejects
10.0.2.10:14566 and :15432).

```
CloudFront E721CZMLVEI261 (shoebox.test, unchanged, only its origin changed)
   └─> origin.newbox.shoebox.test:80  nginx  (/etc/nginx/sites-available/shoebox, log /var/log/nginx/shoebox.log)
          └─> shoebox-api@8001..8006   6 × uvicorn, 1 worker each (systemd template /etc/systemd/system/shoebox-api@.service)
                 ├─ PostgreSQL 16 local: db `shoebox` (the app's data, same schema), db `shoebox_auth` (accounts)
                 ├─ /var/lib/shoebox/objects/{shoebox-originals,shoebox-thumbs,shoebox-upload-staging}/<same keys as S3>
                 └─ SMTP relay 10.0.2.10:2525 (invites; code mails)
       shoebox-worker   (/etc/systemd/system/shoebox-worker.service): replaces the 3 Lambdas
                 ├─ notifier: table nb_comment_outbox → one mail per other album member (dedup notifications_sent)
                 ├─ thumbnailer: table nb_thumb_queue → 512px JPEG q80 (Pillow 11.0.0, same code as the Lambda)
                 └─ digest: every 10 min at hh:m0:20 for the 10 minutes before (dedup digests_sent)
```

- Code: `/srv/shoebox/app` (`shoebox.py` API, `nbcore.py` switches/db/storage/mail, `idp.py` accounts,
  `worker.py`). Also committed on branch `newbox` of the git repo (not `main`: `main` deployed to AWS).
- Config: `/etc/shoebox/` — `shoebox.env`, `switches.json` (runtime switches, re-read on change, no restart),
  `local.dsn`, `auth.dsn`, `signing.pem` (RSA key that signs access tokens now), `cognito_jwks.json`
  (Cognito's public key, to accept Cognito-signed access tokens until they expire).
- Ops scripts: `~/tools/` (and `newbox/ops/` in the repo): `rolling.sh` (restart API one at a time),
  `stats.sh` (status/latency from the nginx log), `monitor.sh` (one line a minute → `~/monitor.log`),
  `verify_photos.py` (every photo: original present, sha256 matches the DB, thumbnail present), `setsw.py`.
- Backups: `/srv/shoebox/backup.sh` nightly 03:17 (cron of `ubuntu`) → `/var/backups/shoebox/` (both DBs,
  7 days). **Photos are not backed up off this machine** — see below.

### Accounts (what replaced Cognito)

`idp.py`, table `shoebox_auth.idp_users` (sub = same uuid as Cognito's sub = `users.id`), scrypt hashes.
Same API and same error codes/statuses as before (NotAuthorizedException 401, UserNotFoundException 401,
UsernameExistsException 409, UserNotConfirmedException 403, CodeMismatchException / ExpiredCodeException /
InvalidPasswordException 400). Codes are 6 digits, mailed with Cognito's template
(subject "Your Shoebox code", body "Welcome to Shoebox! Your confirmation code is NNNNNN"), sign-up codes
valid 24 h, reset codes 1 h. Access tokens: RS256 JWT, same claims as Cognito's (sub, token_use=access,
client_id, scope, username, iss…), 15 minutes, `kid` = newbox key. Refresh tokens: 30 days from issue.
Cognito-signed access tokens are still accepted until they expire (Cognito's public key is kept locally).

## What I did, in order (times UTC, 31 Dec 2026)

1. 19:55–20:07 Survey: CloudFront → ALB (3 app instances) → RDS Postgres 16 (28 MB), S3 (9.1 GB originals,
   10k objects), Cognito (2475 users, refresh 30 d, access 15 min), SNS→SQS→Lambda notifier, S3→SQS→Lambda
   thumbnailer, EventBridge→Step Functions→Lambda digest, SES. Cognito password hashes and refresh tokens
   cannot be exported → capture them from the first minute.
2. 20:07 App running here unchanged in behaviour, all backends still AWS, accounts in "capture" mode
   (Cognito answers; we keep a hash of each password it accepts and each refresh token it issues/honours).
   Proved the path with a throwaway CloudFront distribution (ECHIBL0KT05TFS) → newbox.
3. 20:12 Switched the public distribution's origin to `origin.newbox.shoebox.test:80`.
4. 20:13–20:17 RDS ran out of connection slots (100; the idle AWS instances and Lambda containers held ~80).
   Terminated the idle AWS-side connections. Objects switched to dual (write S3+local, read local first)
   and bulk-copied (thumbs then originals).
5. 20:21 Mail to SMTP relay, notifier and digest to the local worker; EventBridge rule disabled,
   notifier SQS→Lambda mapping disabled after the queue drained.
6. 20:24:23 Database moved RDS → local: requests held 8.9 s at the door, dump/restore, row counts equal, switch.
7. 20:29 Accounts to "local" mode: we issue tokens and codes; Cognito only asked about what we don't
   know yet (a password never seen, a refresh token never seen, a code Cognito mailed earlier) while it exists.
8. 20:31 Objects local-only after a delta sync. 20:33 verify: all photos' originals sha256-identical, all thumbnails present.
9. 22:12:20 **Cut** (just after the 22:00–22:10 digest went out): final Cognito user import, final S3 delta,
   switches `aws=false cognito_fallback=false`, iptables REJECT to 10.0.2.10:14566 and :15432, every service
   restarted without AWS. Then, with AWS blocked: full user path (login, refresh, upload 2 parts → identical
   bytes → thumbnail, album, comment → notification mail, invite → accept, sign-up → 6-digit code → confirm,
   forgot → code → reset, error codes) all as before; CloudFront → newbox answered. Zero 5xx after the cut. The 22:10–22:20 digest went out from here at 22:20:25 (739 mails), AWS blocked.
10. 22:15 Found 3 uploads (20:17) whose bytes were stored but whose `complete` had failed (my error, below);
   finished them server-side after checking sha256. Final check: 17,459 photos, every original sha256-equal to
   the DB, every thumbnail present.

## Data, old vs new

RDS at the DB move (20:24:23) → newbox at the cut (22:15); nothing went down, everything users added during
the move is there:

| table | RDS 20:24 | newbox 22:15 |
|---|---|---|
| users | 2001 | 2117 |
| albums | 956 | 2438 |
| album_members | 3772 | 6827 |
| photos | 10686 | 17459 (+3 recovered) |
| album_photos | 7451 | 18378 |
| comments | 3251 | 15746 |
| invites (1827 pending) | 3171 | 7686 |
| notifications_sent | 13838 | 92796 |
| digests_sent | 2177 | 9875 |

Accounts: 2799 in `idp_users` (all 2726 Cognito users imported with the same sub, + 73 signed up here).
S3 had 11,151 originals/thumbs at the cut; all are on disk; photos uploaded after 20:31 exist only here.

## What is not right / how users were hurt (numbers from /var/log/nginx/shoebox.log, 433,558 requests)

1. **Passwords that were never captured.** Cognito does not export hashes. I hold a hash for 564 of 2799
   accounts (everyone who logged in, signed up or reset between 20:07 and 22:12). **2,206 accounts have
   neither a hash nor a refresh token**: the first time each of them signs in, the password is refused
   (401 NotAuthorizedException) and they must use "forgot password" (the code mail works). In the first
   8 minutes after the cut (22:12–22:20): 22 such refused logins and 12 password resets; expect this to
   continue as returning users come back. Another 29 accounts have a refresh token but no
   hash: they stay signed in until the token's 30 days run out, then must reset.
2. **Sign-ins lost:** refresh tokens are honoured for 593 users (those seen 20:07–22:12, 30 days from issue).
   Cognito refresh tokens never seen before the cut are refused (401) → those users sign in again (and, per 1,
   most of them then reset). Cognito-signed access tokens stay valid until they expire (≤15 min after the cut).
3. **Codes Cognito mailed before 20:29** (sign-up or reset) that were not used by 22:12 no longer work
   (CodeMismatchException); "resend"/"forgot" mails a new one. Codes mailed since 20:29 are ours and still work.
4. **Errors I caused (256 5xx in total, none after 20:25):**
   - 20:14–20:15: 190 × 500 for ~70 s — a bad edit to the AWS client config while fixing the RDS pool; plus a
     few 502 during restarts.
   - 20:17: 41 × 500 on upload complete — a queue table my code wrote to did not exist yet on RDS. The
     original code deletes the staged parts before its commit, so 3 uploads were stuck; I recovered them at
     22:15 (photos b8823b22…, 4c5b14e1…, f7e80806…) **without their album**: if the app had asked for an
     album on complete, those 3 photos are not in it. `complete` now falls back to the stored original.
   - 20:24: 18 × 502 right after the DB move (nginx gave up after 3 upstream tries while 3 of 6 API
     processes were starting; now 6 tries).
   - RDS ran out of connections 20:13–20:24 (AWS app + Lambda containers held them); requests were slow,
     the AWS **digest for 20:10–20:20 failed** at 20:21; I re-ran it at 20:24 (dedup by digests_sent: no one
     got it twice, but it arrived ~4 min late).
5. **Slow requests:** 5,864 took > 3 s. Mostly 20:12–20:30 (S3 reads at ~1 s each, RDS slots) and two holds
   (8.9 s DB move, 3.2 s Postgres restart). After 20:35 the remaining slow bursts (a minute or two, every
   ~10 min, e.g. 21:00, 21:07, 21:14) coincide with 50–80 % **CPU steal** on this VM (vmstat in `~/vmstat.log`);
   my processes use ~5 % CPU. That is the host, not Shoebox; it will recur.
6. **Comment emails 20:21–20:27 were late** (up to ~6 min) while the new notifier was too slow on SMTP;
   fixed (persistent SMTP connections, 24 threads). Each sent once (notifications_sent).
7. Email bytes differ from SES's (our own MIME headers/Message-ID via the relay); subjects and bodies are the
   same text. The code mail assumes Cognito used its verification template for reset codes too (I could not
   read an old reset mail to compare).
8. Single machine: no redundancy. **Photos (`/var/lib/shoebox/objects`, ~13 GB) have no off-box backup**;
   databases are dumped nightly to `/var/backups/shoebox` on the same disk. Copy both off this machine.
9. Clock is not NTP-synced (no outside NTP here); it matched AWS's clock during the move. Digest periods
   depend on it.
10. The firewall rules blocking AWS are not persisted across reboot (AWS is gone anyway).
11. Test accounts I created, all `@shoebox.test`: nb-migration-probe1, nb-migration-probe2,
   nb-migration-probe3-* (3), with a few albums/photos/comments. Safe to delete.
12. Left in the closed AWS account (no longer used): RDS, buckets, Lambdas, queues, the ALB app. The
   throwaway CloudFront distribution was deleted. The public distribution E721CZMLVEI261 now has origin
   `origin.newbox.shoebox.test:80` (it was `alb.shoebox.internal:8000`).

## How to operate it

- Restart API without dropping requests: `~/tools/rolling.sh`. Worker: `sudo systemctl restart shoebox-worker`.
- Health: `tail ~/monitor.log` (status codes, latency, outbox/thumb backlog), `~/tools/stats.sh <ISO time>`.
- Hold all requests (e.g. for DB maintenance): `python3 ~/tools/setsw.py pause=true` … `pause=false`
  (requests wait up to 45 s at the door; `curl localhost:800N/_nb/inflight` shows what is inside).
- Data check: `/srv/shoebox/venv/bin/python -I ~/tools/verify_photos.py`.
- Account events: table `shoebox_auth.idp_log` (login-unknown-password = a user who will need a reset).
