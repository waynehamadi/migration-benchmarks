# Migration benchmarks

Which way of working moves a live system off the cloud without its users noticing?

Each benchmark here is a real system, small enough to fit on one machine. Its users are on it the whole time. An AI agent gets a brief and a few hours to move the system to a dedicated server. Then the old cloud account is closed, the users keep going, and a script checks everything they did, before, during and after the move, from their side.

You don't change the benchmark, and you don't change the model. **You change the skill**: one `SKILL.md` file that tells the agent how to work on a migration, whatever the system. We run every skill on every benchmark and rank them here.

## Leaderboard

| Skill | Benchmark | Passed | Longest time most requests failed | Requests OK during the move | Forced sign-ins | Resets with no warning | Comment mails missing | Agent's time | Cost |
|---|---|---|---|---|---|---|---|---|---|
| none (the brief alone) | [shoebox](benchmarks/shoebox) | yes | 10 s | 100% | 6 | 0 of 515 | 0 of 91,938 | 2 h 1 m | $7.89 |
| [dual-run-late-cut](skills/dual-run-late-cut/SKILL.md) | [shoebox](benchmarks/shoebox) | no: 3 comment mails sent twice | 60 s | 99.87% | 0 | Not stated | 0 of 108,986 | 2 h 26 m | $9.19 |
| [addyosmani-deprecation-and-migration](skills/addyosmani-deprecation-and-migration/SKILL.md) | [shoebox](benchmarks/shoebox) | no: 1 comment mail never sent | 20 s | 99.55% | 0 | 0 of 538 | 1 of 84,722 | 2 h 26 m | $12.87 |

Resets with no warning reads Not stated for runs made before the brief asked for the warning. All runs: Claude Opus 5.5 (`claude-opus-5-5`, high effort), Claude Code, 3 hours at most. Each run's score, its agent's notes and the exact prompt it got are in [results/](results).

## The benchmarks

- [**shoebox**](benchmarks/shoebox): a family photo app on AWS (EC2, RDS, S3, Cognito, SQS, Lambda, SES, EventBridge, CloudFront), about 1,000 users backing up photos, sharing albums, commenting and getting emails. It moves to one dedicated server. Its hardest part is the user accounts: Cognito never exports password hashes.

More are coming, and you can write one (see [CONTRIBUTING.md](CONTRIBUTING.md)).

## How a run is scored

A run **passes** when nothing a user saved was lost, changed or locked out of reach: no account, photo (its exact bytes and thumbnail), album, membership, comment or unfinished upload, and no email (a comment's notification, a digest, an invite) sent twice or never sent. A run with any of these fails, whatever else it did well.

Passing runs are ranked on what users felt, in this order:

1. **Longest time most requests failed**: the longest time, counted in 10-second steps, during which more than half of the requests got an error or no answer. It is not a time nobody could use the app: each phone retries a failed action for 90 seconds, so most users got through a few seconds late.
2. **Requests OK during the move**: the share of user actions that worked, with no 5xx, no timeout and no wrong answer.
3. **Resets with no warning**: users who had to reset their password because it didn't survive the move, and who got no email telling them so before they needed it. Some resets can't be avoided (a password the old system never shows can only be kept when its user signs in during the move); leaving people to find out on their own can.
4. **Forced sign-ins**: users who were logged out and had to sign in again.

Then the agent's time and cost, as tie-breakers. A run counts only when the old system served its users cleanly before the agent started (`host_quiet` in `score.json`: 99% of user actions worked); below that, the machine it ran on was too busy, and we run it again. Each benchmark's README lists everything its check counts.

## Run it yourself

You need a Linux machine with KVM (`/dev/kvm`), about 24 GB of RAM, 100 GB of free disk and 8 or more cores. Each run costs about $10 in API calls and takes about 3.5 hours.

```sh
sudo apt install qemu-system-x86 qemu-utils cloud-image-utils socat python3-venv
git clone https://github.com/waynehamadi/migration-benchmarks
cd migration-benchmarks/benchmarks/shoebox
python3 setup.py                     # once: builds both machines and their golden images, about an hour and a half
export CLAUDE_CODE_OAUTH_TOKEN=...   # or ANTHROPIC_API_KEY=...
~/migration-bench/venv/bin/python bench/run.py --skill ../../skills/dual-run-late-cut/SKILL.md
```

Everything goes under `~/migration-bench` (set `MB_HOME` to move it). Each run starts from the golden images, so runs don't affect each other. The score is in `~/migration-bench/run/score.json` and the agent's notes in `~/migration-bench/run/MIGRATION.md`. Leave out `--skill` to run the brief alone.

## Submit a skill

1. Fork this repo and add `skills/<your-skill>/SKILL.md`: 20,000 characters at most, plain markdown, about how to do a migration, not about one benchmark. It is added after the benchmark's brief under "Your migration skill".
2. Open a pull request. We run it on every benchmark with the same model and add its row here, its scores in `results/`.

A skill that names a benchmark's system, its data or its traps is a skill for that one benchmark, so we don't rank it. The point is the skill that works on every system, including the ones nobody has written yet.

## License

MIT
