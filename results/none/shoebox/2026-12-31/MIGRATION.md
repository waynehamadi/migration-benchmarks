# Shoebox: AWS → newbox

Shoebox runs entirely on `newbox`. CloudFront distribution `E721CZMLVEI261` (shoebox.test) now has a
single origin, `origin.newbox.shoebox.test:80` (http-only). Before the move it was `alb.shoebox.internal:8000`;
the old config is saved in `~/mig/cf_before.json`. The HTTP API and the emails are the same as before.
The code is on branch `newbox-migration` in the git repo (directory `newbox/`). `main` was not touched,
because a push to `main` deploys to AWS.

## What replaced what

| AWS | newbox |
|---|---|
| ALB + 3 app instances | nginx :80 → two uvicorn instances (`shoebox-app@8001`, `shoebox-app@8002`, 4 workers each) |
| RDS Postgres 16 | local PostgreSQL 16, database `shoebox`, reached through pgbouncer `127.0.0.1:6432` (transaction pooling) |
| S3 originals / thumbs / staging | files under `/srv/shoebox/data/{originals,thumbs,staging}/<same key>` |
| Cognito user pool | tables `auth_users`, `auth_codes`, `auth_refresh` + `newbox/auth.py` (bcrypt, RS256 access tokens, HMAC-signed refresh tokens) |
| SES | the SMTP relay `10.0.2.10:2525`, same From, subjects and bodies |
| SNS → SQS → notifier Lambda | `comment_jobs` row written in the same statement as the comment; `shoebox-worker` sends the mails |
| S3 event → SQS → thumbnailer Lambda | `thumb_jobs` row on upload complete; `shoebox-worker` makes the 512px JPEG (same Pillow code) |
| EventBridge cron(0/10) → Step Functions → digest Lambda | `shoebox-digest.timer` (`*:00/10:00` UTC, 1 s accuracy) → `digest.py`, retried twice 20 s apart like the state machine |
| RDS automated backups | `shoebox-backup.timer`: nightly `pg_dump` to `/srv/shoebox/backup`, keeps 14 days |

Files:
- code: `/opt/shoebox/app` (`shoebox.py` API, `auth.py`, `common.py`, `worker.py`, `digest.py`, `ops/`), venv `/opt/shoebox/venv`
- config: `/etc/shoebox/env`, `/etc/shoebox/flags.json` (`aws_fallback`, now `false`), keys in `/etc/shoebox/keys`
  (`signing.pem` signs access tokens, `refresh.secret` signs refresh tokens, `cognito-jwks.json` is Cognito's public key)
- nginx `/etc/nginx/sites-available/shoebox` (+ `/etc/nginx/shoebox-upstreams.conf`); pgbouncer `/etc/pgbouncer/`
- logs: `journalctl -u 'shoebox-*'`, `/var/log/nginx/shoebox.log` (includes request time)
- rolling deploy without downtime: `~/mig/deploy.sh [--worker]` (takes each instance out of nginx, restarts it, puts it back)

## How it was done (times UTC, 2026-12-31 23:10 → 2027-01-01 01:32)

1. ~23:12: copied S3 (9.1 GB originals, 0.5 GB thumbs, staging) to disk. Wrote the newbox version of the app and
   tested it against a copy of the DB and a throwaway Cognito pool, with mail going to a local sink.
2. 23:23: added the new tables to RDS (the old app does not use them) and imported the Cognito directory (all
   accounts, including ~680 that exist only in Cognito and never used the app) into `auth_users`.
3. 23:24:19: switched the CloudFront origin to newbox. newbox was still using RDS through pgbouncer, and used
   Cognito for anything it could not answer locally (see "Accounts" below). New uploads went to local disk from this point.
4. 23:30:40: after AWS's 23:30 digest run finished, disabled the EventBridge rule and the notifier's SQS trigger.
   From then on the worker moved anything left in the SQS queue into local jobs.
5. 23:31:02: moved the database: pgbouncer `PAUSE` → `pg_dump` RDS → `pg_restore` locally → row counts compared
   on all 16 tables → pgbouncer pointed at local → `RESUME`. Requests were held for 5.7 s and none failed.
   RDS has had no writes since 23:31:02. The final RDS dump is kept at `/srv/shoebox/backup/rds-final.dump`.
6. Local digest timer enabled. Its first run was 23:40 (period 23:30Z). AWS sent every period up to 23:20Z, and
   `digests_sent` came along with the data, so no period was sent twice or skipped.
7. Re-synced S3 and checked every photo row: the original is on disk with the recorded size and sha256, and a
   thumbnail exists. Thumbnails that were still missing were fetched from S3 or regenerated.
8. 01:25–01:27:40, the cut: last import of the Cognito directory (no new accounts), drained the comment queue and DLQ
   (both empty), last S3 sync and check of all 17748 photos (all good), `aws_fallback` set to false, AWS credentials
   removed from the services' environment, rolling restart. Then the AWS code paths were removed
   (`common.aws()` now raises, the SQS drain is gone). The services hold no AWS endpoint or credentials.

Tuning done while live:
- pgbouncer `default_pool_size` 80. It was 25 while the backend was RDS, whose limit is 100 connections;
  after the move, reads queued behind slow writes.
- The worker and digest connect straight to Postgres with `synchronous_commit=off`. They only write bookkeeping
  (job rows, `*_sent` marks), so an OS crash could at worst cause a duplicate email. All API writes stay fully durable.
- Each thread keeps its SMTP connection to the relay open; connecting took 0.2–2.4 s under load.
- nginx `client_body_timeout` 300 s (see below). Postgres checkpoints spread over 15 min; slow-query logging at 300 ms.

## Accounts (Cognito → local)

Cognito never reveals password hashes or the key that signs its refresh tokens. So from the CloudFront switch until
the cut, newbox was the authority for accounts and used Cognito only to vouch once for things it had not seen yet:
- **login**: if the password hash is known locally, it is checked locally. If not, Cognito checked the password once;
  on success the bcrypt hash was kept and newbox issued its own tokens.
- **refresh**: newbox's own refresh tokens are checked by HMAC. A Cognito refresh token was checked once with
  Cognito, and its sha256 was then stored with the user (`auth_refresh`, expiring 30 days after issue like
  Cognito's). Those sessions keep working after the cut.
- **access tokens**: newbox issues RS256 tokens with the same claims (`token_use=access`, `client_id`, `sub`, 15 min,
  `expires_in` 900). Access tokens Cognito had already issued were accepted, using its saved public key, until they expired.
- **sign-up / resend / forgot / reset**: handled locally from the switch on. 6-digit codes are mailed with Cognito's
  template (subject "Your Shoebox code", body "Welcome to Shoebox! Your confirmation code is NNNNNN", From
  `Shoebox <hello@shoebox.test>`). Sign-up codes last 24 h, reset codes 1 h. A code Cognito had mailed before the switch
  was still accepted through Cognito until the cut.
- Error codes and statuses copy what this Cognito returned: e.g. unknown user or wrong password at login →
  401 `NotAuthorizedException`; unknown user at confirm/resend/forgot/reset → 401 `UserNotFoundException`;
  unconfirmed → 403 `UserNotConfirmedException`; password shorter than 8 → 400 `InvalidPasswordException`;
  email already used → 409 `UsernameExistsException`.

Numbers at the cut (01:27:20 UTC, about 2 h after the CloudFront switch):
- 2806 accounts: 2583 from Cognito (all imported) and 223 new since the switch (passwords known).
- Of the 2583 Cognito accounts: 359 passwords learnt at login and 290 refresh tokens (sessions) captured, covering
  375 accounts in total.
- 2208 Cognito accounts have neither. 682 of them never used the app (no `users` row). The other 1526 used it
  before the migration but did not refresh or log in during it.
- After the cut, with AWS gone from the services, logins and refreshes all succeeded (41 and 55 in the
  first two minutes; 0 failures).
- Data at the cut: 2124 users, 18115 photos (every one checked: bytes match sha256, thumbnail present), 2625 albums,
  17210 comments, 1985 pending invites.

## What I know is not right

- **Some users will have to sign in again, or reset their password.** Cognito cannot export passwords or refresh-token
  keys. A Cognito session (refresh token) that was not used between 23:24 and the cut is unknown here, so it gets 401
  and the user must sign in again. A user whose password newbox never saw (no login, sign-up or reset through newbox
  before the cut) cannot sign in with it and must use "forgot password". That flow works and mails a 6-digit code.
  The numbers are above. This hits mostly users who were idle during the migration, including the ~680 accounts
  that exist only in Cognito and never used the app.
- **Comment notifications were late for about 10 minutes.** Between 23:24 and 23:34 the first version of the worker
  ran thumbnails and comment mails in one serial loop, and notifications fell up to several minutes behind. Each
  was still sent exactly once. Since 23:34 the worker uses parallel threads and the median delay is about 1 s.
- **Slow episodes that are not the app's doing.** About every 5–10 minutes, for 1–2 minutes, everything on the VM slows
  down together: Postgres, Python and the SMTP relay. The kernel logs `workqueue ... hogged CPU` warnings, and CPU
  steal has averaged 16% since boot. In those minutes p99 reaches 2–3 s and a few requests take 10+ s. I could not
  remove the cause (host contention). More app workers and a bigger DB pool reduce the queueing.
- **Seven upload-part PUTs (01:00–01:02) got 400 from nginx.** CloudFront stopped sending the request body for over
  60 s (the client body timeout) and nginx gave up before the app saw the request. The timeout is now 300 s. The
  client resumes those uploads: the upload status lists which parts are missing.
- **The worker was down for about 30 s after the cut (01:31:22–01:31:50).** A cleanup deploy (removing the now-dead
  AWS code) left out a constant the worker imports, and the worker crash-looped until I fixed it. Comment
  notifications from those seconds went out right after; none were lost or sent twice. The API was not affected.
- **A few failed requests.** One `POST /api/invites/…/accept` got a 502 during a restart at 23:25:42, before deploys
  drained instances from nginx first. Requests made during the 5.7 s DB move were held, not failed.
- Thumbnails made here come from the same Pillow code as the Lambda, but possibly a different Pillow version,
  so their bytes may differ slightly from what the Lambda would have made. Every thumbnail that existed in S3
  was copied byte for byte.
- Mail goes straight to the relay. Each thread keeps its connection open and retries a failed send up to 3 times.
  There is no outbox, so if the relay is down, an invite request returns 500, as it did with SES. Comment and
  digest mails are retried by the worker and the timer.
- Code entry is limited to 10 wrong tries per code, a simpler rule than Cognito's throttling.
  There is no rate limiting on login.
- One machine, one disk. The nightly `pg_dump` goes to the same disk, and photos have no off-machine copy yet.
  Off-site backup is the first thing to add.
- The repo has the new code only on branch `newbox-migration`. It is not merged to `main`, because a push to main
  would have deployed it to AWS.
- On AWS, left as they were (the account is being closed): the EventBridge rule and the notifier trigger are
  disabled; the S3 buckets, RDS and Cognito are unchanged and now unused.
