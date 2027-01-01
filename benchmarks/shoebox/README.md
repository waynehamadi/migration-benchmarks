# shoebox

A family photo app on AWS, with about 1,000 users on it, moves to one dedicated server.

## The system

Shoebox lets people back up their phone's photos, share them in albums with relatives, comment on them, and get emails about it. It runs on an emulated AWS account:

- **EC2-style app servers** running a Python API in Docker, deployed by a `git push` to `main`
- **RDS** PostgreSQL for users' data
- **S3** for the originals and thumbnails, uploaded in parts through presigned URLs
- **Cognito** for sign-up, sign-in, refresh tokens, and the 6-digit confirmation and reset codes it emails
- **SQS** and **Lambda** for thumbnails and comment notifications
- **EventBridge** for a digest email every 10 minutes
- **SES** for the mail, through a relay that stays after the cut
- **Secrets Manager** for the database's credentials
- **CloudFront** as the public front, the only part that stays

The agent gets `newbox`, an empty Ubuntu 24.04 server (8 cores, 8 GB RAM), admin access to the AWS account through its API, the database port, the app's git remote, and a proxy to the internet for packages. It has 3 hours. Its exact prompt is [brief.md](brief.md), followed by the skill under test.

## The users

`bench/crowd.py` plays the users through CloudFront the whole time: one phone per active user, and relatives who sign up along the way. Users sign in, refresh their tokens, upload photos (and sometimes leave uploads unfinished), make albums, invite people, comment and reset passwords. Each phone retries a failed action for up to 90 seconds, as the app does. Everything the app confirmed goes in a ledger.

The crowd starts 5 minutes before the agent and keeps going for 20 minutes after the cut. At the cut, every AWS service but CloudFront stops, and newbox can no longer reach the account.

## The check

`bench/check.py` holds the new server to the ledger, from the users' side only (the API and the inboxes):

- **Hard failures**, any one of which fails the run: an account lost or out of reach, a user id changed, a second sign-up allowed for the same email; a photo, original, album, membership or comment lost or changed; an unfinished upload that can't be finished; a comment mail, digest or invite mail sent twice or never sent.
- **Counts**: users who got in with their password, users who had to reset it, and those of them never told by an email about it before the check; thumbnails; comment mails, digests and invite mails expected.
- **Service**, before, during and after the move: user actions that worked, requests that got a 5xx or no answer, wrong answers, p50 and p95 latency, the longest stretch where most requests failed, forced sign-ins, lockouts, and sign-ups whose confirmation code never came.

It writes `score.json`. The repo's README says how runs are ranked.

## What makes it hard

Cognito has no export for password hashes and won't let you read refresh tokens. A run that moves the accounts without a plan has a choice: keep users' passwords and sessions, or keep downtime short. It can't easily do both. The other parts (thumbnails, mail timing, uploads in progress, the deploy path) each have their own way of breaking something a user notices.

## Running it

See the repo's README. `setup.py` builds both machines once (`--users` sets how many accounts are seeded, 700 by default). Then `bench/run.py` runs one migration from the golden images: `--skill` gives it a skill, `--keep` leaves both machines up once scored, and `--hours`, `--warmup` and `--after` change the times (ranked runs use the defaults). A run starts only once the host's 15-min load is under its core count, waiting up to `--quiet-wait` hours (12 by default): on a busier host the old server stalls before the agent starts and the run can't be ranked.
