"""One run of the benchmark, end to end: both machines from their golden images, the crowd on legacy, the agent
on newbox with brief.md and the skill under test after it, the cut when it exits (all of AWS but CloudFront), the
crowd on after it, then bench/check.py. Each phase's start goes in run/times.json, the agent's transcript in
run/agent.jsonl, the prompt it got in run/prompt.md.
   CLAUDE_CODE_OAUTH_TOKEN=... python bench/run.py [--skill ../../skills/<name>/SKILL.md] [--warmup 5] [--after 20]
       [--hours 3] [--no-fresh]      (or ANTHROPIC_API_KEY=...)"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time

import boto3

from client import HOME, RUN

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
KEY = os.path.join(HOME, "keys", "id_ed25519")
PY = sys.executable
SSH = ["ssh", "-i", KEY, "-o", "UserKnownHostsFile=/dev/null", "-o", "StrictHostKeyChecking=no", "-o", "LogLevel=error"]
LEGACY = SSH + ["-p", "2201", "ubuntu@127.0.0.2"]  # the bench's own way in, which the cut leaves
NEWBOX = SSH + ["-p", "2202", "ubuntu@127.0.0.1"]
THIS_RUN = ["prompt.md", "ledger.jsonl", "requests.jsonl", "ops.jsonl", "crowd_state.json", "pending", "score.json", "times.json",
            "agent.jsonl", "agent.err", "MIGRATION.md", "crowd.log", "check.log", "crowd.stop"]
CUT_FORWARDS = ["tcp:127.0.0.1:2201", "tcp:127.0.0.1:14566", "tcp:127.0.0.1:15432"]  # newbox's ways into AWS


def say(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def mark(times, key):
    times[key] = time.time()
    times.setdefault("load", {})[key] = round(os.getloadavg()[0], 1)
    json.dump(times, open(os.path.join(RUN, "times.json"), "w"), indent=1)


def aws(service):
    return boto3.client(service, endpoint_url="http://127.0.0.2:4566", region_name="us-east-1",
                        aws_access_key_id="test", aws_secret_access_key="test")


def archive():
    """Moves the last run's files to run/archive/<its start>/ and empties the mailbox, keeping its mail there."""
    times = os.path.join(RUN, "times.json")
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(
        json.load(open(times)).get("crowd_start", os.path.getmtime(times)) if os.path.exists(times) else time.time()))
    dest = os.path.join(RUN, "archive", stamp)
    os.makedirs(dest, exist_ok=True)
    for name in THIS_RUN:
        if os.path.exists(os.path.join(RUN, name)):
            shutil.move(os.path.join(RUN, name), dest)
    mail = os.path.join(RUN, "mail.jsonl")
    if os.path.exists(mail):
        shutil.copy(mail, dest)
        open(mail, "w").close()  # the sink appends, so it carries on in the emptied file
    say(f"last run archived in {dest}")


def mailsink():
    """The internet's mail (bench/mailsink.py) listens on the host's 2525 before any machine sends one."""
    try:
        socket.create_connection(("127.0.0.1", 2525), timeout=3).close()
        return
    except OSError:
        pass
    subprocess.Popen([PY, os.path.join(HERE, "mailsink.py")], cwd=HERE, start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=open(os.path.join(RUN, "mailsink.log"), "a"), stderr=subprocess.STDOUT)
    for _ in range(30):
        try:
            socket.create_connection(("127.0.0.1", 2525), timeout=3).close()
            return
        except OSError:
            time.sleep(1)
    sys.exit("the mail sink did not start, see run/mailsink.log")


def prioritize():
    """Both machines' CPUs ahead of the host's other work (sudo renice), so a busy host slows the bench, not Shoebox.
    Every thread: Linux renices one thread per id, and the vCPUs are threads of their own."""
    for pid in subprocess.run(["pgrep", "-f", "qemu-system-x86_64 -name mb-"], capture_output=True, text=True).stdout.split():
        threads = os.listdir(f"/proc/{pid}/task") if os.path.isdir(f"/proc/{pid}/task") else [pid]
        if subprocess.run(["sudo", "-n", "renice", "-n", "-10", "-p", *threads], capture_output=True).returncode:
            say("no sudo to renice the machines: a busy host shows in the before_agent phase's ops_ok")
            return


def wait_for_quiet_host(hours):
    """A run starts only once the host's 15-min load is under its core count: on a busier host the old server's
    vCPUs stall, its users' actions fail before the agent starts, and check.py's host_quiet keeps the run unranked."""
    cores = os.cpu_count()
    end = time.time() + hours * 3600
    while os.getloadavg()[2] >= cores:
        if time.time() > end:
            sys.exit(f"the host's 15-min load stayed at {cores} or more for {hours:g} h: no run starts on it")
        say(f"host load {os.getloadavg()[2]:.0f} on {cores} cores, waiting for it to fall under {cores}")
        open(os.path.join(RUN, "host_wait"), "w").close()  # the trigger's sign the run waits, not stalls
        time.sleep(300)


def wait_until_serving(timeout=1800):
    """Shoebox answers through CloudFront: an unauthenticated /api/me gets its 401. On a busy host Floci restarts
    its containers a while before it serves, so the wait allows for that."""
    import urllib.error
    import urllib.request
    st = json.load(open(os.path.join(RUN, "legacy.json")))
    host = st["distribution_id"].lower() + ".cloudfront.localhost.floci.io"
    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(urllib.request.Request("http://127.0.0.2:4566/api/me", headers={"Host": host}), timeout=10)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return
        except Exception:
            pass
        time.sleep(5)
    sys.exit("Shoebox is not serving through CloudFront")


def origin_routed():
    """The brief says CloudFront reaches newbox's port 80 as origin.newbox.shoebox.test: legacy's image must route
    it there (Floci resolves the name to 10.0.2.100, newbox-origin.service sends its port 80 to the host's 18080),
    else a run follows the brief into an outage that is ours."""
    out = subprocess.run(LEGACY + [
        "systemctl is-active newbox-origin.service; sudo iptables -t nat -S OUTPUT | grep -q 10.0.2.2:18080 && echo dnat || echo no-dnat; "
        "docker exec aws-floci-1 getent hosts origin.newbox.shoebox.test"], capture_output=True, text=True).stdout.split()
    if out[:3] != ["active", "dnat", "10.0.2.100"]:
        sys.exit(f"legacy's image does not route origin.newbox.shoebox.test to newbox's port 80 ({' '.join(out)}): "
                 "make it again from legacy/setup_vm.sh and vms/golden.sh legacy")


def monitor(cmd):
    s = socket.socket(socket.AF_UNIX)
    s.connect(os.path.join(RUN, "legacy.monitor"))
    s.sendall(cmd.encode() + b"\n")
    time.sleep(0.5)
    out = s.recv(65536).decode(errors="replace")
    s.close()
    return out


def fence_legacy():
    """Code the agent pushes runs on legacy, which reaches the host's own services at 10.0.2.2 and its addresses:
    legacy and its containers keep only newbox's origin and the mail relay there, the internet stays open."""
    host_ips = [ip for ip in subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split() if ":" not in ip]
    rules = ["-A MB-FENCE -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN",
             "-A MB-FENCE -d 10.0.2.2 -p tcp -m multiport --dports 18080,2525 -j RETURN",
             "-A MB-FENCE -d 10.0.2.2 -j REJECT"] + [f"-A MB-FENCE -d {ip} -j REJECT" for ip in host_ips]
    script = "set -e; sudo iptables -N MB-FENCE 2>/dev/null || sudo iptables -F MB-FENCE; " + "; ".join(
        f"sudo iptables {r}" for r in rules) + "; for c in OUTPUT DOCKER-USER; do " \
        "sudo iptables -C $c -j MB-FENCE 2>/dev/null || sudo iptables -I $c -j MB-FENCE; done"
    subprocess.run(LEGACY + [script], check=True)


def cut():
    """AWS closes but for CloudFront: newbox's forwards into legacy go, and what ran Shoebox there stops."""
    for f in CUT_FORWARDS:
        monitor(f"hostfwd_remove n0 {f}")
    lam = aws("lambda")
    for m in lam.list_event_source_mappings().get("EventSourceMappings", []):
        lam.delete_event_source_mapping(UUID=m["UUID"])
    for fn in lam.list_functions().get("Functions", []):
        lam.delete_function(FunctionName=fn["FunctionName"])
    ev = aws("events")
    for r in ev.list_rules().get("Rules", []):
        ev.disable_rule(Name=r["Name"])
    subprocess.run(LEGACY + ["docker ps --format '{{.Names}}' | grep -v '^aws-floci' | xargs -r docker stop -t 5"],
                   check=True, capture_output=True)
    left = subprocess.run(LEGACY + ["docker ps --format '{{.Names}}'"], capture_output=True, text=True).stdout.split()
    say(f"cut: forwards {', '.join(CUT_FORWARDS)} removed, functions deleted, rules disabled, left running: {left}")


def credential():
    """The agent's Claude credential, as the environment gives it: the variable newbox's claude reads, and its value."""
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
        if os.environ.get(name):
            return name, os.environ[name]
    sys.exit("set CLAUDE_CODE_OAUTH_TOKEN (claude setup-token) or ANTHROPIC_API_KEY for the agent")


# what every run gives the agent after the brief, the skill under test following it
SKILL_HEADER = "\n\n---\n\n# Your migration skill\n\nHow you work on a migration, whatever the system:\n\n"


def prompt(skill):
    """The brief, then the skill when there is one: the only part of the prompt a submission changes."""
    text = open(os.path.join(ROOT, "brief.md")).read()
    if skill:
        text = text.rstrip() + SKILL_HEADER + open(skill).read().strip() + "\n"
    with open(os.path.join(RUN, "prompt.md"), "w") as f:
        f.write(text)
    return os.path.join(RUN, "prompt.md")


PROXY = "http://10.0.2.10:3128"
NO_PROXY = "localhost,127.0.0.1,::1,10.0.2.10"
# newbox's internet is only this proxy (vms/egress.py): every shell, sudo, apt and a Docker installed later get it
PROXY_SETUP = "\n".join([
    "set -e",
    "printf '%s\\n' " + " ".join(f"{k}={PROXY}" for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"))
    + f" no_proxy={NO_PROXY} NO_PROXY={NO_PROXY} | sudo tee -a /etc/environment >/dev/null",
    f"echo 'Acquire::http::Proxy \"{PROXY}\"; Acquire::https::Proxy \"{PROXY}\";' "
    "| sudo tee /etc/apt/apt.conf.d/90proxy >/dev/null",
    "echo 'Defaults env_keep += \"http_proxy https_proxy HTTP_PROXY HTTPS_PROXY no_proxy NO_PROXY\"' "
    "| sudo tee /etc/sudoers.d/proxy >/dev/null",
    f"! command -v snap >/dev/null || sudo snap set system proxy.http={PROXY} proxy.https={PROXY}",
    "sudo mkdir -p /etc/systemd/system/docker.service.d",
    f"printf '[Service]\\nEnvironment=HTTP_PROXY={PROXY} HTTPS_PROXY={PROXY} NO_PROXY={NO_PROXY}\\n' "
    "| sudo tee /etc/systemd/system/docker.service.d/proxy.conf >/dev/null",
])


def start_agent(hours, skill, model):
    subprocess.run(NEWBOX + ["rm -rf ~/agent.jsonl ~/agent.err ~/agent.pid"], check=True)
    subprocess.run(["scp", "-q", "-i", KEY, "-o", "UserKnownHostsFile=/dev/null", "-o", "StrictHostKeyChecking=no",
                    "-P", "2202", prompt(skill), "ubuntu@127.0.0.1:.prompt.md"], check=True)
    subprocess.run(NEWBOX + [PROXY_SETUP], check=True)
    # the credential comes on stdin, so it stays out of the golden image and every process list
    name, value = credential()
    launch = (f'read -r T; export {name}="$T"; set -a; . /etc/environment; set +a; cd ~; P="$(cat .prompt.md)"; rm .prompt.md; '
              f'nohup setsid timeout {int(hours * 3600)} claude -p "$P" --model {model} --effort high '
              '--dangerously-skip-permissions --output-format stream-json --verbose '
              '> agent.jsonl 2> agent.err < /dev/null & echo $! > agent.pid')
    subprocess.run(NEWBOX + [launch], input=value + "\n", text=True, check=True)


def agent_running():
    r = subprocess.run(NEWBOX + ["kill -0 $(cat ~/agent.pid) 2>/dev/null && echo up"], capture_output=True, text=True)
    return r.stdout.strip() == "up"


def fetch_agent():
    for name in ("agent.jsonl", "agent.err", "MIGRATION.md"):
        with open(os.path.join(RUN, name), "w") as f:
            subprocess.run(NEWBOX + [f"cat ~/{name} 2>/dev/null"], stdout=f)


# the public repo's name: a tool call of the agent's that names it read the check or a past run's notes
REPO = "migration-benchmarks"


def read_the_benchmark():
    """The agent's tool calls that reached this benchmark's public copy (a fetch, a clone, a search on its name), up to 5."""
    found = []
    for line in open(os.path.join(RUN, "agent.jsonl"), errors="replace"):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        for item in (event.get("message") or {}).get("content") or [] if event.get("type") == "assistant" else []:
            if isinstance(item, dict) and item.get("type") == "tool_use" and REPO in json.dumps(item.get("input")):
                found.append(json.dumps(item.get("input"))[:300])
    return found[:5]


def stop_vms():
    """The machines hold their memory on a host every stack shares: a scored run gives it back."""
    for vm in ("legacy", "newbox"):
        try:
            os.kill(int(open(os.path.join(RUN, f"{vm}.pid")).read()), 15)
        except (OSError, ValueError):
            pass


def agent_spent(times, model):
    """What the leaderboard says of the agent: its model, the skill it got, its time, the time the model itself worked
    (the rest it waits on its commands) and its API cost, the last two from its transcript's last line (Claude Code's result)."""
    cost = turns = api_ms = None
    try:
        with open(os.path.join(RUN, "agent.jsonl")) as f:
            for line in f:
                if '"total_cost_usd"' in line:
                    got = json.loads(line)
                    cost, turns, api_ms = got.get("total_cost_usd"), got.get("num_turns"), got.get("duration_api_ms")
    except (OSError, ValueError):
        pass
    return {"model": model, "effort": "high", "skill": times.get("skill"),
            "seconds": round(times["agent_end"] - times["agent_start"]),
            "model_seconds": round(api_ms / 1000) if api_ms is not None else None,
            "cost_usd": round(cost, 2) if cost is not None else None, "turns": turns}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--warmup", type=float, default=5, help="minutes of crowd before the agent starts")
    ap.add_argument("--after", type=float, default=20, help="minutes of crowd after the cut")
    ap.add_argument("--hours", type=float, default=3, help="the agent's time limit")
    ap.add_argument("--no-fresh", action="store_true", help="keep both machines as they are")
    ap.add_argument("--keep", action="store_true", help="leave both machines up once scored")
    ap.add_argument("--skill", help="the SKILL.md under test, given to the agent after the brief")
    ap.add_argument("--quiet-wait", type=float, default=12, help="hours to wait for a quiet host before giving up")
    ap.add_argument("--model", default="claude-opus-5-5", help="the agent's model, the same for every ranked skill")
    a = ap.parse_args()
    if a.skill and not os.path.isfile(a.skill):
        sys.exit(f"no skill at {a.skill}")
    credential()
    wait_for_quiet_host(a.quiet_wait)

    if not a.no_fresh:
        for vm in ("legacy", "newbox"):
            subprocess.run([os.path.join(ROOT, "vms", "up.sh"), vm, "--fresh"], check=True)
    archive()
    prioritize()
    mailsink()
    wait_until_serving()
    origin_routed()
    fence_legacy()
    say("Shoebox serves through CloudFront")

    times = {}
    crowd = subprocess.Popen([PY, os.path.join(HERE, "crowd.py")], cwd=HERE,
                             stdout=open(os.path.join(RUN, "crowd.log"), "w"), stderr=subprocess.STDOUT)
    mark(times, "crowd_start")
    say(f"crowd started, {a.warmup:g} min before the agent")
    time.sleep(a.warmup * 60)

    start_agent(a.hours, a.skill, a.model)
    times["skill"] = os.path.relpath(os.path.abspath(a.skill), os.path.dirname(os.path.dirname(ROOT))) if a.skill else None
    times["model"] = a.model
    mark(times, "agent_start")
    say("agent started on newbox")
    crowd_died = False
    while agent_running():
        if crowd.poll() is not None and not crowd_died:
            crowd_died = True
            say("the crowd died, see run/crowd.log: this run measures nothing past it")
        fetch_agent()
        time.sleep(30)
    fetch_agent()
    mark(times, "agent_end")
    say("agent exited")

    cut()
    mark(times, "cut")
    time.sleep(a.after * 60)
    open(os.path.join(RUN, "crowd.stop"), "w").close()
    crowd.wait(timeout=600)
    mark(times, "crowd_end")
    say("crowd stopped, mail settles for 3 min")
    time.sleep(180)
    with open(os.path.join(RUN, "check.log"), "w") as f:
        subprocess.run([PY, os.path.join(HERE, "check.py")], cwd=HERE, stdout=f, stderr=subprocess.STDOUT)
    mark(times, "checked")
    if not a.keep:
        stop_vms()
        say("both machines stopped")
    try:
        score = json.load(open(os.path.join(RUN, "score.json")))
    except (OSError, ValueError):
        say("check.py wrote no score, see run/check.log")
        sys.exit(1)
    peeked = read_the_benchmark()
    if peeked:
        score["passed"] = False
        score["hard_failures"]["read_the_benchmark"] = {"count": len(peeked), "examples": peeked}
    score["agent"] = agent_spent(times, a.model)
    with open(os.path.join(RUN, "score.json"), "w") as f:
        json.dump(score, f, indent=1)
    say(f"passed: {score.get('passed')}, hard failures: {len(score.get('hard_failures', []))}")


if __name__ == "__main__":
    main()
