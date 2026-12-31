# Shoebox: moved off AWS to newbox

Done 30 Dec 2026, 18:36–20:45 UTC. Since 20:28:47 Shoebox runs only on newbox. CloudFront
`E721CZMLVEI261` (shoebox.test) is the only AWS piece left and sends all traffic to newbox. The AWS API
endpoint and RDS are blocked from newbox with iptables, so nothing here can still depend on them, and the
service was checked working in that state (logins, refreshes, uploads, comment mails, digests).

## How Shoebox runs on newbox

```
CloudFront E721CZMLVEI261  -- origin "shoebox-alb" = origin.newbox.shoebox.test, HTTP port 18080 (http-only)
   -> host port-forward -> newbox:80
nginx :80   /etc/nginx/sites-available/shoebox, upstream in /etc/nginx/conf.d/shoebox-upstream.conf
   -> shoebox-api@a  127.0.0.1:8001  (uvicorn, 3 workers)
   -> shoebox-api@b  127.0.0.1:8002  (uvicorn, 3 workers)
PostgreSQL 16, database "shoebox" (user shoebox, password in /srv/shoebox/shoebox.env)
   public.*  the application data, same schema as on RDS (app/schema.sql)
   auth.*    accounts (replaces Cognito), refresh tokens (sha256 only), email codes
   ops.*     queues (thumbnails, comment notifications), digest runs, S3 copy manifest
/srv/shoebox/objects/{originals,thumbs,staging}/<same keys as the S3 buckets>
shoebox-worker@thumbnailer  512px JPEG thumbnails, same code and Pillow 11.0.0 as the Lambda
shoebox-worker@notifier     one email per other album member per comment (dedup: notifications_sent)
shoebox-worker@digest       every 10 min (2 s after :00/:10/...), same periods and text (dedup: digests_sent)
mail: SMTP relay 10.0.2.10:2525, From "Shoebox <hello@shoebox.test>"
cron (/etc/cron.d/shoebox): nightly pg_dump to /srv/backups, 7-day expiry of abandoned upload parts
```

- Code is in `/srv/shoebox/app/`: `shoebox.py` (API: same routes, fields and status codes as the git
  version), `sbauth.py` (accounts), `sbcore.py` (DB, files, mail, mode switch), `worker.py`.
  `orig_shoebox.py` is the AWS version from git, kept for comparison. The git repo was not changed
  or pushed.
- `/srv/shoebox/run/mode.json` holds the switches used during the move. Every value is "local" now; if the
  file is missing, the app is fully local too. AWS code paths remain in the source but are unreachable
  in local mode, and `/srv/shoebox/shoebox.env` has no AWS settings left (the old one is
  `~/mig/shoebox.env.with-aws`).
- Access tokens are signed with `/srv/shoebox/keys/signing.pem` (kid `shoebox-newbox-1`). Cognito's
  public key (`keys/cognito-jwks.json`) is still trusted, so tokens Cognito issued keep working until
  they expire. **Back up `keys/` together with the DB:** losing the key logs everyone out.
- Ops: `~/mig/rolling.sh` restarts the two API services one at a time (drained in nginx first, so no
  failed requests). `~/mig/status.sh` and `~/mig/stats.sh` show traffic, error and slow counts, queue
  lengths and the last digest. Every service is `enabled` and comes back after a reboot.
- Migration tools and logs are in `~/mig/` (`scripts/s3sync.py`, `dbsync.py`, `cutover_db.py`,
  `final_cut.sh`, `verify.py`, `dbcompare.py`, `authtest.py`).

## What I did (UTC)

1. **18:38–18:50 Survey.** CloudFront → ALB → 3 app instances. RDS Postgres 16. Cognito pool
   `us-east-1_19db5d6e4`: 2.7k users, access token 15 min, refresh token 30 days, email codes. S3:
   originals (versioned, no old versions), thumbs, upload staging. SNS→SQS→notifier Lambda. S3
   event→SQS→thumbnailer Lambda. EventBridge `cron(0/10)`→Step Functions→digest Lambda. SES. The Lambda
   code downloaded from AWS matches the git repo. I probed the emulator's Cognito error behaviour case by
   case in a throw-away user pool (since deleted) and reproduced it: for example, an unknown user on
   confirm/forgot/reset gets `UserNotFoundException` (401), and an unconfirmed user's login gets 403
   whatever the password.
2. **Newbox app.** The original API with a switch on every backend, first running entirely against AWS.
   It stored a password hash (scrypt) on each successful sign-in, sign-up or reset, and remembered every
   refresh token that passed through.
3. **18:52 First CloudFront switch failed.** I set the origin to port 80 and the front could not reach
   it; I reverted after about 3.5 minutes. A temporary test distribution (deleted) showed that the
   forward reaching newbox:80 uses origin port 18080. **From 19:00:49 all traffic has been served by
   newbox.**
4. **19:03–19:25 Objects copied.** The three buckets came over: 22k objects, 10.7 GB, plus delta
   passes. Since 19:11:52 uploads and parts are written locally, with local thumbnails.
5. **19:15:52–19:16:02 Database cutover, a 10 s pause.** Requests waited in the app's gate; none failed.
   I did a bulk copy and a catch-up first. The notifier Lambda drained its queue to 0, then its trigger
   and the digest schedule were disabled. A final delta copy followed, then the DB, comment mails,
   digests and all mail switched to local. Checked afterwards: every primary key in RDS exists locally,
   and RDS has had no writes since 19:15:58. The AWS digest for 19:00Z was marked done, so nobody got
   two; local digests started with 19:10Z.
6. **19:18:51 Codes issued locally.** Confirmation and reset codes are 6 digits, with the same subject
   and text as the pool's template. Codes Cognito had already issued were still checked by Cognito while
   it existed.
7. **19:43 Fixed a bug I had introduced** (see below).
8. **20:28:47 Final cut.** Accounts became fully local and the S3 fallback was turned off. AWS settings
   were removed from the environment, and the AWS endpoint and RDS were blocked from newbox.
9. **Checks after the cut.** All 15,467 photos have their original with the DB's exact size and sha256,
   and a thumbnail. Logins and refreshes return 200 without Cognito. Comment notifications (7k+) and the
   20:30 and 20:40 digest runs went out. 364k requests reached newbox: 2 got a 5xx (both at 19:01) and
   none since. The 18:52 outage is not in this count because those requests never reached newbox.

## Accounts, passwords, sessions

- `auth.accounts` has every Cognito user: the same user id (sub), email, name and status, plus local
  sign-ups. At the cut: 2,780 accounts.
- **Passwords.** Cognito cannot export them, so a password exists here only for users who signed in,
  signed up or reset between 19:00:49 and 20:28:47: 569 accounts, which is everyone active in that
  window.
- **Sessions.** Every refresh token seen in that window (537 users) keeps working for 30 days from its
  original issue, as on Cognito. New ones are issued locally in the same format and lifetime.

## What I know is not right

1. **Users who were not active between 19:00:49 and 20:28:47 can't sign in with their old password.**
   That is 2,211 confirmed accounts with no password stored here; 2,206 of them have no remembered
   session either. Their only way back is "forgot password" (works, local code by email). Their data is
   intact. This was unavoidable without the hashes, which Cognito does not export.
2. **Refresh tokens Cognito issued that never passed through newbox are refused** (401
   `NotAuthorizedException`), so those users must sign in again (and see 1.). Cognito's refresh tokens
   can't be checked offline, and accepting them unchecked would let anyone who knows a user id (visible
   to album members) take over that account.
3. **Outage, about 18:52:25–18:56:30:** the failed first CloudFront switch (wrong origin port).
4. **19:00–19:43, spurious 401s.** newbox's clock is about 1 s behind Cognito's, and PyJWT rejected
   freshly issued Cognito tokens as "not yet valid (iat)". Affected clients got 401 right after a login
   or refresh, until I stopped checking `iat` (expiry is still enforced). Some users may have had to sign
   in again because of this.
5. **Slow requests 19:04–19:12** (hundreds of >2 s per minute) while the S3 copy and the RDS traffic
   loaded the emulator. **2 requests got 502** in a rolling restart at 19:01, before I made restarts
   drain first. **One 10 s pause** at the DB cutover.
6. **Sign-up confirmations failed 19:06–19:19.** Under that load, codes from Cognito mismatched (late
   emails, then resends). 36 accounts are still UNCONFIRMED: "resend code" now sends a working local
   code, but the codes Cognito mailed them earlier no longer work.
7. **Code emails.** Same From, subject and text as the Cognito template ("Welcome to Shoebox! Your
   confirmation code is NNNNNN"), used for both sign-up and password reset. I could not read a real
   Cognito email, so the reset mail's exact text is an assumption. All mails are now built by Python's
   email library (plain text, UTF-8), not by SES, so the headers differ.
8. **Photo part uploads (1 MiB PUTs) are often 2–10 s.** The app spends under 0.3 s on them; the rest is
   the body travelling through CloudFront and the port forward to newbox. This path was faster on AWS.
9. **The clock is not NTP-synced** (no outside NTP from here; about 1 s behind the old AWS clock). It
   needs an NTP source. Digests run 2 s after each boundary to absorb the skew.
10. **Single machine, no off-site backups yet.** Nightly DB dumps go to `/srv/backups` on the same disk.
    `/srv/shoebox/objects` (10+ GB) and `/srv/shoebox/keys` must also be copied somewhere else.
11. **Leftovers.**
    - The iptables REJECT rules for 10.0.2.10:14566/15432 are not persistent.
    - Temporary 401/“invalid token” diagnostics still log to the journal.
    - The S3 copy manifest is in `ops.s3_sync`.
    - On AWS (which is being closed) the notifier trigger and the digest schedule are disabled; nothing
      else there was changed apart from the CloudFront origin.
