"""Deploy helper run inside the app image: ALB target (de)registration and Lambda code updates."""
import hashlib
import io
import os
import sys
import time
import zipfile

import boto3

elb = boto3.client("elbv2", endpoint_url="http://127.0.0.1:4566")
lam = boto3.client("lambda", endpoint_url="http://127.0.0.1:4566")
TG = os.environ["TARGET_GROUP_ARN"]
HOST = "172.17.0.1"  # the docker bridge, where Floci's ALB reaches the instances' published ports

cmd = sys.argv[1]
if cmd in ("register", "deregister"):
    target = [{"Id": HOST, "Port": int(sys.argv[2])}]
    if cmd == "register":
        elb.register_targets(TargetGroupArn=TG, Targets=target)
    else:
        elb.deregister_targets(TargetGroupArn=TG, Targets=target)
        time.sleep(int(os.environ.get("DRAIN_SECONDS", "5")))
elif cmd == "lambda":
    fn, src = sys.argv[2], sys.argv[3]
    buf, h = io.BytesIO(), hashlib.sha256()
    files = [(os.path.join(root, f), os.path.relpath(os.path.join(root, f), d))
             for d in (os.path.join(src, fn), f"/d/vendor/{fn}") for root, _, fs in sorted(os.walk(d)) for f in sorted(fs)]
    if fn != "thumbnailer":
        files.append((os.path.join(src, "common_db.py"), "common_db.py"))
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path, arc in files:
            z.write(path, arc)
            h.update(arc.encode() + b"\0" + open(path, "rb").read())
    name = f"shoebox-{fn}"
    code = h.hexdigest()
    tags = lam.list_tags(Resource=lam.get_function(FunctionName=name)["Configuration"]["FunctionArn"])["Tags"]
    if tags.get("handler-sha256") != code:
        arn = lam.update_function_code(FunctionName=name, ZipFile=buf.getvalue())["FunctionArn"]
        lam.tag_resource(Resource=arn, Tags={"handler-sha256": code})
        print(f"lambda {name} updated")
