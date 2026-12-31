"""Builds Shoebox's AWS on the legacy VM's Floci, from the host, and deploys the app by a git push.
Writes what it made to $MB_HOME/run/legacy.json.
   python legacy/provision.py"""
import io
import json
import os
import secrets
import shlex
import subprocess
import sys
import time
import zipfile

import boto3
import pg8000.native

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("MB_HOME", os.path.expanduser("~/migration-bench"))
RUN = os.path.join(HOME, "run")
KEY = os.path.join(HOME, "keys", "id_ed25519")
EP = "http://127.0.0.2:4566"          # the bench's own way to Floci
IN_VM = "http://172.17.0.1:4566"      # Floci as the app's containers on the legacy VM see it
REGION = "us-east-1"
ACCOUNT = "000000000000"
MAIL_FROM = "Shoebox <hello@shoebox.test>"
aws = lambda svc: boto3.client(svc, endpoint_url=EP, region_name=REGION,
                               aws_access_key_id="test", aws_secret_access_key="test")
state = {}


def step(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def ssh(cmd, user="ubuntu", input=None):
    return subprocess.run(["ssh", "-q", "-i", KEY, "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                           "-p", "2201", f"{user}@127.0.0.1", cmd], input=input, text=True, check=True,
                          capture_output=True).stdout


def database():
    rds, sm = aws("rds"), aws("secretsmanager")
    password = secrets.token_urlsafe(18)
    step("RDS postgres shoebox-db")
    rds.create_db_instance(DBInstanceIdentifier="shoebox-db", Engine="postgres", EngineVersion="16",
                           DBInstanceClass="db.t4g.medium", AllocatedStorage=100, MasterUsername="shoebox",
                           MasterUserPassword=password, DBName="shoebox", PubliclyAccessible=False,
                           BackupRetentionPeriod=7)
    for _ in range(120):
        db = rds.describe_db_instances(DBInstanceIdentifier="shoebox-db")["DBInstances"][0]
        if db["DBInstanceStatus"] == "available":
            break
        time.sleep(2)
    else:
        sys.exit("shoebox-db never became available")
    host, port = db["Endpoint"]["Address"], db["Endpoint"]["Port"]
    secret = {"host": host, "port": port, "dbname": "shoebox", "username": "shoebox", "password": password}
    arn = sm.create_secret(Name="shoebox/db", SecretString=json.dumps(secret))["ARN"]
    state.update(db_endpoint=f"{host}:{port}", db_secret_arn=arn, db_password=password)
    # the host reaches the RDS endpoint through the VM's forward 127.0.0.1:15432 -> 7001
    assert port == 7001, f"RDS took port {port}, the VM forwards 7001"
    for _ in range(30):
        try:
            c = pg8000.native.Connection("shoebox", host="127.0.0.1", port=15432, database="shoebox", password=password)
            break
        except Exception:
            time.sleep(2)
    for stmt in open(os.path.join(HERE, "shoebox/app/schema.sql")).read().split(";"):
        if stmt.strip():
            c.run(stmt)
    c.close()


def storage_and_queues():
    s3, sqs, sns = aws("s3"), aws("sqs"), aws("sns")
    step("S3, SQS, SNS")
    for b in ("shoebox-originals", "shoebox-thumbs"):
        s3.create_bucket(Bucket=b)
        s3.put_public_access_block(Bucket=b, PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    s3.create_bucket(Bucket="shoebox-upload-staging")
    s3.put_bucket_lifecycle_configuration(Bucket="shoebox-upload-staging", LifecycleConfiguration={"Rules": [
        {"ID": "abandoned-uploads", "Status": "Enabled", "Filter": {"Prefix": ""}, "Expiration": {"Days": 7}}]})
    s3.put_bucket_versioning(Bucket="shoebox-originals", VersioningConfiguration={"Status": "Enabled"})
    q = {}
    for name in ("shoebox-thumbnails", "shoebox-comment-notifications"):
        dlq = sqs.create_queue(QueueName=name + "-dlq")["QueueUrl"]
        dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        url = sqs.create_queue(QueueName=name, Attributes={
            "VisibilityTimeout": "120",
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"})})["QueueUrl"]
        q[name] = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    s3.put_bucket_notification_configuration(Bucket="shoebox-originals", NotificationConfiguration={
        "QueueConfigurations": [{"QueueArn": q["shoebox-thumbnails"], "Events": ["s3:ObjectCreated:*"]}]})
    topic = sns.create_topic(Name="shoebox-comments")["TopicArn"]
    sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint=q["shoebox-comment-notifications"])
    state.update(queues=q, comments_topic=topic)


def mail_and_accounts():
    ses, idp = aws("ses"), aws("cognito-idp")
    step("SES identities, Cognito pool")
    ses.verify_domain_identity(Domain="shoebox.test")
    ses.verify_email_identity(EmailAddress="hello@shoebox.test")
    pool = idp.create_user_pool(
        PoolName="shoebox-users", UsernameAttributes=["email"], AutoVerifiedAttributes=["email"],
        UsernameConfiguration={"CaseSensitive": False},
        Policies={"PasswordPolicy": {"MinimumLength": 8, "RequireUppercase": False, "RequireLowercase": False,
                                     "RequireNumbers": False, "RequireSymbols": False}},
        Schema=[{"Name": "name", "AttributeDataType": "String", "Mutable": True, "Required": False}],
        AccountRecoverySetting={"RecoveryMechanisms": [{"Priority": 1, "Name": "verified_email"}]},
        VerificationMessageTemplate={"DefaultEmailOption": "CONFIRM_WITH_CODE",
                                     "EmailSubject": "Your Shoebox code",
                                     "EmailMessage": "Welcome to Shoebox! Your confirmation code is {####}"},
        EmailConfiguration={"EmailSendingAccount": "DEVELOPER", "From": MAIL_FROM,
                            "SourceArn": f"arn:aws:ses:{REGION}:{ACCOUNT}:identity/shoebox.test"},
    )["UserPool"]
    client = idp.create_user_pool_client(
        UserPoolId=pool["Id"], ClientName="shoebox-web", GenerateSecret=False,
        ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH", "ALLOW_USER_SRP_AUTH"],
        AccessTokenValidity=15, IdTokenValidity=15, RefreshTokenValidity=30,
        TokenValidityUnits={"AccessToken": "minutes", "IdToken": "minutes", "RefreshToken": "days"},
        PreventUserExistenceErrors="ENABLED")["UserPoolClient"]
    state.update(user_pool_id=pool["Id"], client_id=client["ClientId"])


def functions():
    lam, iam, sfn, ev = aws("lambda"), aws("iam"), aws("stepfunctions"), aws("events")
    step("Lambdas, Step Functions, EventBridge")
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole", "Principal": {
        "Service": ["lambda.amazonaws.com", "states.amazonaws.com", "events.amazonaws.com"]}}]}
    role = iam.create_role(RoleName="shoebox-workers", AssumeRolePolicyDocument=json.dumps(trust))["Role"]["Arn"]
    iam.attach_role_policy(RoleName="shoebox-workers", PolicyArn="arn:aws:iam::aws:policy/AdministratorAccess")
    env = {"DB_SECRET_ID": "shoebox/db", "THUMBS_BUCKET": "shoebox-thumbs", "MAIL_FROM": MAIL_FROM,
           "PUBLIC_URL": state["public_url"], "PERIOD_MINUTES": "10"}
    stub = io.BytesIO()
    with zipfile.ZipFile(stub, "w") as z:
        z.writestr("handler.py", "def handler(e, c):\n    raise RuntimeError('not deployed yet')\n")
    arns = {}
    for fn, timeout, mem in (("thumbnailer", 60, 1024), ("notifier", 60, 256), ("digest", 300, 256)):
        arns[fn] = lam.create_function(FunctionName=f"shoebox-{fn}", Runtime="python3.12", Role=role,
                                       Handler="handler.handler", Code={"ZipFile": stub.getvalue()},
                                       Timeout=timeout, MemorySize=mem, Environment={"Variables": env})["FunctionArn"]
    for fn, queue in (("thumbnailer", "shoebox-thumbnails"), ("notifier", "shoebox-comment-notifications")):
        lam.create_event_source_mapping(FunctionName=f"shoebox-{fn}", EventSourceArn=state["queues"][queue],
                                        BatchSize=10, MaximumBatchingWindowInSeconds=1,
                                        FunctionResponseTypes=["ReportBatchItemFailures"])
    definition = {"Comment": "Shoebox album digest", "StartAt": "SendDigests", "States": {"SendDigests": {
        "Type": "Task", "Resource": "arn:aws:states:::lambda:invoke",
        "Parameters": {"FunctionName": arns["digest"], "Payload.$": "$"},
        "Retry": [{"ErrorEquals": ["States.ALL"], "IntervalSeconds": 20, "MaxAttempts": 2}], "End": True}}}
    sm = sfn.create_state_machine(name="shoebox-digest", definition=json.dumps(definition), roleArn=role)["stateMachineArn"]
    ev.put_rule(Name="shoebox-digest-every-10-minutes", ScheduleExpression="cron(0/10 * * * ? *)", State="ENABLED")
    ev.put_targets(Rule="shoebox-digest-every-10-minutes",
                   Targets=[{"Id": "digest", "Arn": sm, "RoleArn": role, "Input": "{}"}])
    state.update(functions=arns, digest_state_machine=sm, role=role)


def load_balancer():
    elb, ec2 = aws("elbv2"), aws("ec2")
    step("ALB")
    vpc = ec2.describe_vpcs()["Vpcs"][0]["VpcId"]
    subnets = [s["SubnetId"] for s in ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc]}])["Subnets"]][:2]
    lb = elb.create_load_balancer(Name="shoebox-alb", Subnets=subnets, Scheme="internet-facing", Type="application")
    lb_arn = lb["LoadBalancers"][0]["LoadBalancerArn"]
    tg = elb.create_target_group(Name="shoebox-app", Protocol="HTTP", Port=8000, VpcId=vpc, TargetType="ip",
                                 HealthCheckPath="/healthz", HealthCheckIntervalSeconds=10, HealthyThresholdCount=2,
                                 UnhealthyThresholdCount=2)["TargetGroups"][0]["TargetGroupArn"]
    elb.modify_target_group_attributes(TargetGroupArn=tg, Attributes=[
        {"Key": "deregistration_delay.timeout_seconds", "Value": "5"}])
    elb.create_listener(LoadBalancerArn=lb_arn, Protocol="HTTP", Port=8000,
                        DefaultActions=[{"Type": "forward", "TargetGroupArn": tg}])
    state.update(alb_arn=lb_arn, alb_dns=lb["LoadBalancers"][0]["DNSName"], target_group=tg)


def cdn():
    cf = aws("cloudfront")
    step("CloudFront")
    ref = f"shoebox-{int(time.time())}"
    d = cf.create_distribution(DistributionConfig={
        "CallerReference": ref, "Comment": "shoebox.test", "Enabled": True,
        "Aliases": {"Quantity": 1, "Items": ["shoebox.test"]},
        "Origins": {"Quantity": 1, "Items": [{
            "Id": "shoebox-alb", "DomainName": "alb.shoebox.internal",
            "CustomOriginConfig": {"HTTPPort": 8000, "HTTPSPort": 443, "OriginProtocolPolicy": "http-only",
                                   "OriginReadTimeout": 60, "OriginKeepaliveTimeout": 5}}]},
        "DefaultCacheBehavior": {
            "TargetOriginId": "shoebox-alb", "ViewerProtocolPolicy": "allow-all",
            "AllowedMethods": {"Quantity": 7, "Items": ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"],
                               "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]}},
            "ForwardedValues": {"QueryString": True, "Cookies": {"Forward": "all"},
                                "Headers": {"Quantity": 1, "Items": ["*"]}},
            "MinTTL": 0, "DefaultTTL": 0, "MaxTTL": 0}})["Distribution"]
    state.update(distribution_id=d["Id"], cloudfront_domain=d["DomainName"])


def deploy():
    step("app config and first deploy")
    env = {
        "AWS_ENDPOINT_URL": IN_VM, "AWS_REGION": REGION, "AWS_DEFAULT_REGION": REGION,
        "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
        "COGNITO_USER_POOL_ID": state["user_pool_id"], "COGNITO_CLIENT_ID": state["client_id"],
        "ORIGINALS_BUCKET": "shoebox-originals", "THUMBS_BUCKET": "shoebox-thumbs",
        "STAGING_BUCKET": "shoebox-upload-staging", "COMMENTS_TOPIC_ARN": state["comments_topic"], "DB_SECRET_ID": "shoebox/db",
        "MAIL_FROM": MAIL_FROM, "PUBLIC_URL": state["public_url"], "TARGET_GROUP_ARN": state["target_group"]}
    ssh("sudo tee /srv/deploy/shoebox.env >/dev/null", input="".join(f"{k}={v}\n" for k, v in env.items()))
    ssh("sudo tee /srv/deploy/shoebox.env.sh >/dev/null",
        input="".join(f"export {k}={shlex.quote(v)}\n" for k, v in env.items()))
    pub = open(KEY + ".pub").read().strip()
    keys = [pub] + [k for k in state.get("agent_keys", [])]
    ssh("sudo tee /home/git/.ssh/authorized_keys >/dev/null && sudo chown git:git /home/git/.ssh/authorized_keys",
        input="".join(f"no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty {k}\n" for k in keys))
    src = os.path.join(RUN, "shoebox-src")
    subprocess.run(["rm", "-rf", src], check=True)
    subprocess.run(["cp", "-r", os.path.join(HERE, "shoebox"), src], check=True)
    g = lambda *a: subprocess.run(["git", "-C", src, *a], check=True, capture_output=True, text=True).stdout
    g("init", "-q", "-b", "main")
    g("add", "-A")
    g("-c", "user.name=Shoebox", "-c", "user.email=dev@shoebox.test", "commit", "-q", "-m", "Shoebox")
    out = subprocess.run(["git", "-C", src, "push", "-q", "ssh://git@127.0.0.1:2201/srv/git/shoebox.git", "+main"],
                         env={**os.environ, "GIT_SSH_COMMAND": f"ssh -i {KEY} -o StrictHostKeyChecking=no "
                                                               "-o UserKnownHostsFile=/dev/null"},
                         capture_output=True, text=True)
    print(out.stdout[-3000:], out.stderr[-3000:])
    if out.returncode or "--- deployed" not in out.stderr:
        sys.exit("first deploy failed")


def main():
    if sys.argv[1:] == ["deploy"]:  # again, on a Floci already provisioned
        state.update(json.load(open(os.path.join(RUN, "legacy.json"))))
        deploy()
        return
    existing = aws("cognito-idp").list_user_pools(MaxResults=10)["UserPools"]
    if any(p["Name"] == "shoebox-users" for p in existing):
        sys.exit("Shoebox is already provisioned on this Floci: start from a fresh legacy VM")
    database()
    storage_and_queues()
    mail_and_accounts()
    load_balancer()
    cdn()
    state["public_url"] = "https://shoebox.test"
    newbox_key = os.path.join(RUN, "newbox.pub")  # newbox's own key, which the git remote lets in (setup.py)
    if os.path.exists(newbox_key):
        state["agent_keys"] = [open(newbox_key).read().strip()]
    functions()
    deploy()
    json.dump(state, open(os.path.join(RUN, "legacy.json"), "w"), indent=1)
    step(f"done: CloudFront {state['cloudfront_domain']}")


if __name__ == "__main__":
    main()
