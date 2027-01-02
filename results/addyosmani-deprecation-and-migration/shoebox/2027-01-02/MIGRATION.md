# Shoebox: AWS → newbox migration

_Status: done. CloudFront sends all users to newbox (since 08:01:38 UTC). Cut from AWS at 09:38:32 UTC on 2027-01-02. Since then nothing here calls AWS._

## What Shoebox was on AWS

| Piece | AWS | Notes found on the way |
|---|---|---|
| API | 3× FastAPI (`app/shoebox.py`) behind an ALB, CloudFront `E721CZMLVEI261` in front | |
| Data | RDS Postgres 16 `shoebox-db`, credentials in Secrets Manager `shoebox/db` | ~14 MB. The old app alone held ~93 of 97 usable connections, so nothing could share RDS during a transition |
| Photos | S3 `shoebox-originals` (versioned, 1 version per key), `shoebox-thumbs`, `shoebox-upload-staging` (7-day expiry) | ~10 GB, 1 object per photo, all matching the DB's sha256 |
| Accounts | Cognito pool `us-east-1_19db5d6e4`, client `70bc5292908c410283aa116aee`: email usernames, 8-char minimum password, 15-min access tokens, 30-day refresh tokens, "Your Shoebox code" 6-digit email codes | Cognito exports neither password hashes nor refresh tokens |
| Thumbnails | S3 event → SQS → Lambda `shoebox-thumbnailer` (Pillow 11.0.0, 512 px, JPEG q80) | |
| Comment mail | SNS `shoebox-comments` → SQS → Lambda `shoebox-notifier` → SES | dedup table `notifications_sent` |
| Digests | EventBridge `cron(0/10 …)` → Step Functions → Lambda `shoebox-digest` → SES | dedup table `digests_sent` |

## How Shoebox runs now (all on newbox)

```
CloudFront E721CZMLVEI261 ──► origin.newbox.shoebox.test:80
   nginx (/etc/nginx/sites-available/shoebox)
     ├─ /            → shoebox-api@8000 … @8005 (six single-process uvicorn units, systemd-supervised)
     └─ /_files/     internal: photo bytes sent by nginx after the app checks access (X-Accel-Redirect)
   shoebox-worker    comment notifications, digests every 10 min, thumbnail safety net, mail retries
   PostgreSQL 16     local, database `shoebox` (same schema + a few added tables)
   /srv/shoebox/data originals/<user>/<upload>, thumbs/<key>.jpg, staging/<upload>/<part>
   mail              SMTP relay 10.0.2.10:2525, From "Shoebox <hello@shoebox.test>"
   shoebox-backup.timer  hourly pg_dump to /srv/shoebox/backups (72 kept)
```

- Code: `/srv/shoebox/app` (copied from `~/shoebox/newbox`, branch `newbox` pushed to the repo; **not** `main`,
  which still deploys to the dead AWS setup). `ops/` holds nginx/systemd files and the one-off migration scripts.
- Config: `/etc/shoebox/shoebox.env` (DB DSN, SMTP, Cognito ids kept only as token claim values),
  `/etc/shoebox/mode.json` (`db`, `aws`, `hold`, re-read live), `/etc/shoebox/jwt_private.pem` (token signing key),
  `/etc/shoebox/cognito_jwks.json` (Cognito's public keys, so old access tokens stayed valid until they expired).
- Restart without dropping requests: `/srv/shoebox/bin/rolling-restart` (takes each API instance out of nginx first).
  Worker: `sudo systemctl restart shoebox-worker`.
- Run tools with the service environment: `/srv/shoebox/bin/sbenv <cmd>`.

### What replaced what
- **Cognito → `auth.py`**: same endpoints, same error codes (e.g. 409 `UsernameExistsException`,
  401 `NotAuthorizedException`, 403 `UserNotConfirmedException`, 400 `CodeMismatchException`, 401 `UserNotFoundException`),
  same code email (subject "Your Shoebox code", body "Welcome to Shoebox! Your confirmation code is NNNNNN", 6 digits,
  24 h for sign-up, 1 h for reset), RS256 access tokens with the same claims and 900 s lifetime, opaque 30-day
  refresh tokens. Passwords: scrypt in `auth_accounts.pw_hash`.
  While both systems ran, a login or refresh we could not check locally was checked by Cognito once, then the
  password hash / refresh-token hash was kept (`auth_accounts`, `auth_refresh`). Codes Cognito had mailed before the
  switch kept working through the same fallback.
- **S3 → local disk**, same keys. **SES → SMTP relay**, same From, subjects and bodies (8-bit text/plain).
- **SNS/SQS/notifier Lambda → `comment_outbox`** written in the same transaction as the comment; the worker sends
  one mail per other album member, and the `notifications_sent` row and the mail now commit together.
- **EventBridge/Step Functions/digest Lambda → worker**: runs 5 s after each 10-minute boundary for the period that
  just ended, same query/body, `digests_sent` still dedups, `digest_runs` records runs (missed periods caught up).
- **Thumbnailer Lambda → same code and Pillow 11.0.0** run right after an upload completes, plus a sweeper.

## What I did, in order (times UTC, 2027-01-02)
1. 07:22–07:40 Inventory of the AWS account and the repo. Bulk-copied S3 to disk (20 087 objects, 9.7 GB).
2. Built the replacement (`newbox/`), tested every route against a scratch copy of the DB with a local mail sink.
3. 07:55 Found RDS at its connection limit because of the old app, so I dropped the plan of sharing RDS during a
   transition. Instead I switched CloudFront and moved the database in one held step.
4. 08:01 AWS's 07:50 digest finished; disabled the EventBridge rule.
5. 08:01:37–08:02:12 Switch (`ops/switch.py`): newbox held requests → CloudFront default behaviour → newbox origin →
   waited for RDS to go quiet → `pg_dump` RDS → restore locally → released. Requests waited up to 35 s instead of failing.
6. After the switch: reconciled RDS vs local table by table (`ops/reconcile.py`: nothing lost, only the notifier
   Lambda's late `notifications_sent` rows, which were copied over), synced the S3 objects written since the bulk copy
   (869), re-imported Cognito accounts, verified every photo (original bytes = DB sha256, thumbnail present).
7. 08:10 First local digest (period 08:00Z) on time.
8. 08:02–09:38 Capture window. While Cognito was still up, every login or refresh we couldn't check locally went
   to Cognito once and was then kept here.
9. 09:18 Notices: 2314 emails, one each, subject "Shoebox has moved: please set a new password", to every
   account whose password we never saw. There are three variants, all telling the person to use "Forgot password?":
   2211 plain, 85 to people still signed in ("keep using it, do this the next time you sign in"), and 18 to sign-ups
   Cognito never saw confirmed ("setting a password also finishes your sign-up").
10. 09:32–09:38 Cut (`ops/cut.py`): last Cognito import, last S3 sync (1 staged part), SQS/DLQ checked (empty),
   no one left without a notice, then `mode.aws=false`. After that: CloudFront left with only the newbox origin,
   AWS credentials and the RDS DSN removed from `/etc/shoebox/shoebox.env`, services restarted. `aws_client()` now
   refuses to run at all. Only outbound traffic left: the SMTP relay.
11. 09:44 Replaced uvicorn's multi-worker supervisor with six single-process units (see incidents).

## Incidents during the migration (what went wrong)
- **07:41: real digest mail from a test run.** My scratch test worker inherited the real SMTP relay from the
  service env file and sent digests to real users from a DB copy: 164 for period 07:10Z (AWS had never sent that
  period), 64 for 07:20Z and 5 for 07:30Z to members AWS had not mailed for those periods (they joined albums
  after AWS's run). Nobody got a second copy of a period. All 233 are recorded in `digests_sent`, so none can go
  out again. The same run also sent 2 sign-up code mails to made-up `@example.test` test addresses.
- **08:02:12–08:02:45: clock skew.** Cognito's clock runs slightly ahead of newbox. PyJWT rejected Cognito
  tokens as "not yet valid (iat)", which gave some 401s on API calls and 500/502s on login/refresh for about 35 s.
  Fixed by not checking `iat`/`nbf` (10 s leeway). Some users may have had to sign in again at that moment.
- **08:06–08:14: slow requests.** The VM was CPU-starved (high steal) and Python was streaming every photo.
  p95 reached several seconds. Fixed by having nginx send photo files (X-Accel-Redirect); p95 is now under 0.15 s.
- A few 502s during rolling restarts before the restart script took instances out of nginx.
- **09:30:29–09:34: 28 502s.** The host was at 60–85 % CPU steal. uvicorn's multi-worker supervisor
  pings its workers with a hard-coded 5 s timeout, so it killed workers that were healthy but starved, dropping their
  in-flight requests, then killed the replacements while they were still booting. Fixed at 09:44: six single-process
  uvicorn units (no supervisor; systemd restarts them if they really die).
- **Mail slowness around 09:30.** The relay was slow (2 s to connect) right after my 2314-notice burst, under host
  steal. The 09:20Z digest took 7 minutes to go out (09:30→09:37) and comment mails lagged up to ~1.5 min. Nothing
  was lost or duplicated. Digests and comment mails are now sent over 4 parallel connections.

## Numbers at the end
- Accounts 2796 (2725 from Cognito, 71 signed up on newbox). Data on newbox: 2114 user rows, 16 347 photos
  (every original's bytes match its sha256 and every photo has a thumbnail, checked 09:41), 2226 albums, 6181
  memberships, 13 963 comments, 1663 pending invites.
- Passwords known here: 517 (436 checked by Cognito at a login during the window, 71 new sign-ups, 10 resets).
  Sessions (refresh tokens) known here: 567 people.
- Requests since the switch (to 09:44): ~328 k. 324.8 k were 200. The 401s are almost all "token expired" (normal
  client behaviour), plus login 401s for people who now have to reset. 162 502s (134 at 08:02, 28 at 09:30–09:34) and 5 500s (08:02) came from the
  incidents above.

## What I know is not right / still to do
1. **People whose password we never saw must reset it:** 2279 accounts. 2229 of them have no session here either.
   About 50 are still signed in and only need to reset the next time they sign in. Each got the notice email before the cut.
   Cognito cannot export password hashes, so this cannot be avoided, only shrunk by a longer capture window.
2. **Refresh tokens Cognito issued that never came through newbox before 09:38 no longer work.** Those people
   have to sign in again, which needs a reset if we don't have their password. The notice covers the reset, but
   it does not specifically say "you will be signed out".
3. **Codes Cognito mailed before 08:01** (sign-up confirmation, password reset) stopped working at the cut. A new
   code from the app works. For the 18 sign-ups Cognito never saw confirmed, a password reset also confirms the
   account. Their original Cognito password is unknown, so they must set one.
4. Differences from Cognito that the app should not notice: access tokens are signed with our own key
   (`kid` `shoebox-newbox-1`; Cognito's public keys are still accepted for tokens issued before the move, until they
   expire). Refresh tokens are shorter opaque strings. No `LimitExceededException` throttling on codes or logins yet.
   `iat`/`nbf` are not checked, and `exp` has 10 s of leeway.
5. Photo responses now come from nginx. They also carry `Last-Modified`, and `/_files/` 404s are nginx's HTML,
   not FastAPI's JSON. Body bytes, Content-Type, Content-Length and Cache-Control are unchanged.
6. Emails now go straight to the relay instead of through SES: same From/To/Subject/body, different Message-ID
   and MIME framing (8-bit text/plain, RFC 2047 subjects).
7. The 07:41 test-run digests described above (233 emails, none a duplicate for a user and period).
8. **Single machine:** one disk holds the photos and the DB, and hourly `pg_dump`s sit on that same disk. There is
   no off-box copy of the photos or the backups yet. That is the next job.
9. The old AWS pieces (ALB, Lambdas, queues, RDS, buckets, Cognito) were left as they were for the account closure.
   The EventBridge digest rule was disabled at 08:01. The repo's `main` still describes the AWS deployment. The
   newbox code is on branch `newbox` (it has an `ops/` folder with the migration scripts).
10. The app keeps a dormant AWS code path (`mode.aws`) and `boto3`. With `aws=false` it is hard-blocked; it can be
    removed in a later cleanup.

## Day-2 operations
- Status: `systemctl status 'shoebox-*' nginx postgresql`; logs: `journalctl -u shoebox-api@8000` (…8005),
  `journalctl -u shoebox-worker`, `/var/log/nginx/shoebox.access.log`.
- Deploy code: copy into `/srv/shoebox/app`, then `/srv/shoebox/bin/rolling-restart` and
  `sudo systemctl restart shoebox-worker` (it stops gracefully; a digest cut short is redone, deduplicated).
- DB: `psql -h 127.0.0.1 -U shoebox shoebox` (password in `~/.pgpass`). Restore a backup:
  `pg_restore -h 127.0.0.1 -U shoebox -d shoebox --clean /srv/shoebox/backups/<file>`.
- Pending mail that failed to send: table `mail_outbox` (retried by the worker). Comment mails: `comment_outbox`.
