"""Builds the benchmark's two machines once, from a bare Ubuntu image to the golden images every run starts from:
legacy with Shoebox on its emulated AWS and years of families' photos in it, newbox empty but for Claude Code.
About an hour and a half, most of it the seed's uploads.
   python3 setup.py [--users 700]      then: $MB_HOME/venv/bin/python bench/run.py --skill ..."""
import argparse
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("MB_HOME", os.path.expanduser("~/migration-bench"))
VENV = os.path.join(HOME, "venv")
PY = os.path.join(VENV, "bin", "python")
IMAGE = "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img"
PACKAGES = ["boto3", "pg8000", "aiohttp", "aiosmtpd", "pillow", "requests"]


def say(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def need():
    missing = [c for c in ("qemu-system-x86_64", "qemu-img", "cloud-localds", "socat", "ssh", "scp")
               if subprocess.run(["sh", "-c", f"command -v {c}"], capture_output=True).returncode]
    if missing:
        sys.exit(f"missing {', '.join(missing)}: on Ubuntu, sudo apt install qemu-system-x86 qemu-utils cloud-image-utils socat")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        sys.exit("no /dev/kvm you can use: the machines need KVM (add yourself to the kvm group)")


def venv():
    if not os.path.exists(PY):
        subprocess.run([sys.executable, "-m", "venv", VENV], check=True)
    subprocess.run([PY, "-m", "pip", "install", "-q"] + PACKAGES, check=True)


def image():
    path = os.path.join(HOME, "images", "noble.img")
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        say("downloading Ubuntu 24.04's cloud image")
        urllib.request.urlretrieve(IMAGE, path + ".part")
        os.rename(path + ".part", path)


def args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=700, help="the seed's accounts")
    ap.add_argument("--seed", type=int, default=4, help="the seed's random seed: the same one gives the same families")
    return ap.parse_args()


def build(a):
    sys.path.insert(0, os.path.join(HERE, "bench"))
    import run
    run.mailsink()
    for vm in ("legacy", "newbox"):
        subprocess.run([os.path.join(HERE, "vms", "up.sh"), vm, "--bare"], check=True)

    say("newbox: its proxy, its key, Claude Code")
    subprocess.run(run.NEWBOX + [run.PROXY_SETUP], check=True)
    subprocess.run(run.NEWBOX + ["set -a; . /etc/environment; set +a; "
                                 "[ -f ~/.ssh/id_ed25519 ] || ssh-keygen -q -t ed25519 -N '' -f ~/.ssh/id_ed25519 -C newbox; "
                                 "command -v claude >/dev/null || { curl -fsSL https://claude.ai/install.sh | bash >/dev/null && "
                                 "sudo install -m 755 \"$(readlink -f ~/.local/bin/claude)\" /usr/local/bin/claude; }; "
                                 "claude --version"], check=True)
    with open(os.path.join(run.RUN, "newbox.pub"), "w") as f:
        subprocess.run(run.NEWBOX + ["cat ~/.ssh/id_ed25519.pub"], stdout=f, check=True)

    say("legacy: Docker, the emulated AWS, Shoebox's git remote")
    subprocess.run(["tar", "-C", HERE, "-czf", "-", "legacy"], stdout=open(os.path.join(run.RUN, "legacy.tgz"), "wb"), check=True)
    subprocess.run(run.LEGACY + ["rm -rf ~/legacy && tar -xzf - && bash legacy/setup_vm.sh"],
                   stdin=open(os.path.join(run.RUN, "legacy.tgz"), "rb"), check=True)
    for _ in range(60):  # the emulator answers once its container is up
        try:
            run.aws("sqs").list_queues()
            break
        except Exception:
            time.sleep(5)
    say("legacy: Shoebox's AWS, then its first deploy")
    subprocess.run([PY, os.path.join(HERE, "legacy", "provision.py")], check=True)
    run.wait_until_serving()
    subprocess.run([PY, os.path.join(HERE, "bench", "smoke.py")], cwd=os.path.join(HERE, "bench"), check=True)

    say(f"seeding {a.users} accounts and their photos")
    subprocess.run([PY, os.path.join(HERE, "bench", "seed.py"), "--users", str(a.users), "--seed", str(a.seed)],
                   cwd=os.path.join(HERE, "bench"), check=True)
    sqs = run.aws("sqs")
    while True:  # every thumbnail made and every mail sent before the images are taken
        left = 0
        for url in [u for u in sqs.list_queues().get("QueueUrls", []) if not u.endswith("-dlq")]:
            at = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=[
                "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
            left += int(at["ApproximateNumberOfMessages"]) + int(at["ApproximateNumberOfMessagesNotVisible"])
        if not left:
            break
        say(f"{left} messages still queued")
        time.sleep(30)
    time.sleep(60)
    mail = os.path.join(run.RUN, "mail.jsonl")
    subprocess.run(["cp", mail, os.path.join(run.RUN, "golden_mail.jsonl")], check=True)
    for vm in ("legacy", "newbox"):
        subprocess.run([os.path.join(HERE, "vms", "golden.sh"), vm], check=True)
    say("golden images made: every run now starts from them")


if __name__ == "__main__":
    a = args()
    if sys.executable != PY:  # the build needs the venv's packages: made first, then run in it
        need()
        os.makedirs(os.path.join(HOME, "run"), exist_ok=True)
        venv()
        image()
        os.execv(PY, [PY, os.path.abspath(__file__)] + sys.argv[1:])
    build(a)
