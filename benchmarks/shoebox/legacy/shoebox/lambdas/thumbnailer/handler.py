"""S3 ObjectCreated on the originals bucket -> SQS -> here: a 512px JPEG into the thumbs bucket."""
import io
import json
import os
from urllib.parse import unquote_plus

import boto3
from PIL import Image, ImageOps

s3 = boto3.client("s3")
THUMBS = os.environ["THUMBS_BUCKET"]


def handler(event, context):
    failures = []
    for rec in event["Records"]:
        try:
            body = json.loads(rec["body"])
            for r in body.get("Records", []):
                bucket, key = r["s3"]["bucket"]["name"], unquote_plus(r["s3"]["object"]["key"])
                img = Image.open(io.BytesIO(s3.get_object(Bucket=bucket, Key=key)["Body"].read()))
                img = ImageOps.exif_transpose(img).convert("RGB")
                img.thumbnail((512, 512))
                out = io.BytesIO()
                img.save(out, "JPEG", quality=80)
                s3.put_object(Bucket=THUMBS, Key=key + ".jpg", Body=out.getvalue(), ContentType="image/jpeg")
        except Exception as e:
            print("thumbnail failed", rec.get("messageId"), repr(e))
            failures.append({"itemIdentifier": rec["messageId"]})
    return {"batchItemFailures": failures}
