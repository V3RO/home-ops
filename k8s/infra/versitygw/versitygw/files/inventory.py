"""Publish only inventory metrics; never persist or log admin responses."""

import datetime
import hashlib
import hmac
import json
import os
import re
import ssl
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen


class LocalOnly(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


gateway = build_opener(ProxyHandler({}), LocalOnly())


def mac(key, text):
    return hmac.digest(key, text.encode(), "sha256")


def fetch(host, method, path, params=None):
    # VersityGW uses PATCH even for the two read-only admin list operations.
    region = os.environ["REGION"]
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    scope = f"{stamp[:8]}/{region}/s3/aws4_request"
    query = urlencode(sorted((params or {}).items()), quote_via=quote)
    digest = hashlib.sha256(b"").hexdigest()
    headers = {"host": host, "x-amz-content-sha256": digest, "x-amz-date": stamp}
    names = ";".join(headers)
    canonical = "\n".join([method, path, query, "".join(f"{k}:{v}\n" for k, v in headers.items()), names, digest])
    key = ("AWS4" + os.environ["ROOT_SECRET_ACCESS_KEY"]).encode()
    for part in scope.split("/"):
        key = mac(key, part)
    signature = mac(key, f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}")
    headers["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={os.environ['ROOT_ACCESS_KEY_ID']}/{scope},"
                                f" SignedHeaders={names}, Signature={signature.hex()}")
    url = f"http://{host}{path}" + ("?" + query if params else "")
    with gateway.open(Request(url, headers=headers, method=method), timeout=20) as response:
        return ET.parse(response).getroot()


def stale_uploads(host, bucket, now):
    params = {"uploads": ""}
    count = 0
    for _ in range(100):
        page = fetch(host, "GET", "/" + bucket, params)
        if page.tag.split("}")[-1] != "ListMultipartUploadsResult":
            raise ValueError("invalid multipart response")
        for upload in page.findall("{*}Upload"):
            started = datetime.datetime.fromisoformat(upload.findtext("{*}Initiated"))
            count += now - started.timestamp() > 7 * 86400
        if page.findtext("{*}IsTruncated") == "false":
            return count
        params.update({"key-marker": page.findtext("{*}NextKeyMarker"),
                       "upload-id-marker": page.findtext("{*}NextUploadIdMarker")})
        if not all((params["key-marker"], params["upload-id-marker"])):
            break
    raise ValueError("incomplete multipart inventory")


def compare(kind, expected, actual, ignored):
    yield f'versitygw_inventory_expected{{kind="{kind}"}} {len(expected)}'
    yield f'versitygw_inventory_actual{{kind="{kind}"}} {len(actual)}'
    for state, entries in [("missing", expected - actual), ("unmanaged", actual - expected - ignored)]:
        yield f'versitygw_inventory_count{{kind="{kind}",state="{state}"}} {len(entries)}'
        for name in sorted(entries):
            if not re.fullmatch(r"[A-Za-z0-9_.@+=,-]{1,128}", name):
                raise ValueError("unsupported metric label")
            yield f'versitygw_inventory_difference{{kind="{kind}",state="{state}",name="{name}"}} 1'


def collect(service, expected, ignored):
    now = time.time()
    accounts = fetch(service + ":7071", "PATCH", "/list-users")
    buckets = fetch(service + ":7071", "PATCH", "/list-buckets")
    if accounts.tag != "ListUserAccountsResult" or buckets.tag != "ListBucketsResult":
        raise ValueError("invalid admin response")
    users = {u.findtext("Access") for u in accounts.findall("Accounts")
             if u.findtext("IsSession") != "true"} - {os.environ["ROOT_ACCESS_KEY_ID"]}
    names = {b.findtext("Name") for b in buckets.findall("Buckets")}
    yield from compare("account", expected["account"], users, ignored["account"])
    yield from compare("bucket", expected["bucket"], names, ignored["bucket"])
    for name in sorted(names):
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", name):
            raise ValueError("invalid bucket name")
        try:
            count = stale_uploads(service + ":7070", name, now)
        except Exception as exc:
            print("Multipart inventory failed:", name, type(exc).__name__, flush=True)
            yield f'versitygw_multipart_success{{bucket="{name}"}} 0'
        else:
            yield f'versitygw_multipart_success{{bucket="{name}"}} 1'
            yield f'versitygw_stale_multipart_uploads{{bucket="{name}"}} {count}'
    yield f"versitygw_inventory_timestamp_seconds {int(now)}"


def publish(metrics):
    sa = Path("/var/run/secrets/kubernetes.io/serviceaccount")
    namespace = (sa / "namespace").read_text().strip()
    url = f"https://kubernetes.default.svc/api/v1/namespaces/{namespace}/configmaps/storage-inventory"
    headers = {"Authorization": "Bearer " + (sa / "token").read_text().strip(),
               "Content-Type": "application/merge-patch+json"}
    data = json.dumps({"data": {"inventory.prom": metrics}}).encode()
    with urlopen(Request(url, data, headers, method="PATCH"),
                 context=ssl.create_default_context(cafile=str(sa / "ca.crt")), timeout=10):
        pass


if __name__ == "__main__":
    config = json.loads(os.environ["INVENTORY"])
    expected = {k: set(v) for k, v in config["expected"].items()}
    ignored = {k: set(v) for k, v in config["ignored"].items()}
    try:
        metrics = "\n".join(collect("versitygw", expected, ignored)) + "\n"
    except Exception as exc:
        raise SystemExit(f"Inventory failed: {type(exc).__name__}") from None
    publish(metrics)
