import json
import os

import boto3
import pg8000.native

_conn = None


def db():
    global _conn
    if _conn is None:
        s = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["DB_SECRET_ID"])["SecretString"])
        _conn = pg8000.native.Connection(s["username"], host=s["host"], port=int(s["port"]),
                                         database=s["dbname"], password=s["password"])
    return _conn


def rows(sql, **params):
    c = db()
    r = c.run(sql, **params)
    cols = [col["name"] for col in c.columns or []]
    return [dict(zip(cols, x)) for x in r or []]
