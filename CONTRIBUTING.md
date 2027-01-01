# Contributing

There are two ways to help: write a better skill, or write a harder benchmark.

## A skill

A skill is one file, `skills/<name>/SKILL.md`, that the agent reads after the brief. It says how to work on a migration, whatever the system: what to look at first, what order to move things in, how to switch without users noticing, when to stop.

- 20,000 characters at most.
- It must work on every benchmark, so it can't name one benchmark's system, files or traps.
- One pull request per skill. Say in it what you changed and why you think it helps.

We run each skill with the same model, effort and time limit on every benchmark and add its row to the leaderboard. You can run it yourself first (see the README), and adding your `score.json` to the pull request helps us review it faster.

## A benchmark

We want weird ones. Strange stacks, odd old systems, state you can't export, users who do unexpected things, rules that make a careful move hard. The more different they are, the better we learn which skill works everywhere.

There is one rule: **it has to fit on one machine.** Linux with KVM, 24 GB of RAM, 100 GB of disk and 8 cores must be enough for the old system, the new server, the users and the check together. Use an emulator for anything you can't run locally, as [shoebox](benchmarks/shoebox) does with AWS.

A benchmark is a folder `benchmarks/<name>/` with:

- `brief.md`: what the agent is told. It describes the system, the users, the access the agent has, the time limit and what counts, as you would brief an engineer. It doesn't give away the traps.
- `setup.py`: builds everything once, from nothing, on a fresh machine, and saves it so each run can start from the same state.
- A run script that starts the users, gives the agent the brief plus the skill under test, closes the old system when the agent exits, keeps the users going for a while, then checks everything from the users' side and writes `score.json`.
- `README.md`: what the system is, what the check counts, and what makes it hard.

A run fails on anything a user was owed and didn't get: data lost or changed, an account out of reach, an email sent twice or never sent. The other counts only rank the runs that pass, and each is named for what it counts, in words a user would use.

Users must be scripted, and so must the check: the same run gets the same score. The agent's machine reaches the old system only through what a real customer would have (an API, a database port, git). It never reaches the emulator's internals.

Open an issue first if you'd like to talk it through, then a pull request.
