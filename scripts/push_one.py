#!/usr/bin/env python3
"""Push ONE file to kilomene/AgentExchange main via the contents API (create or update), hash-verified."""
import sys, json, base64, time, hashlib, urllib.request, urllib.error
sys.path.insert(0, "/opt/hatch/skills/skill-creator/bin")
from dynamic_credentials import add_surrogate_to_request, read_json_response

HOSTS = ["api.github.com"]
O, REPO = "kilomene", "AgentExchange"

def api(method, path, data=None, retries=5):
    url = f"https://api.github.com{path}"
    body = json.dumps(data).encode() if data is not None else None
    for a in range(retries):
        req = urllib.request.Request(url, data=body, method=method,
                                     headers={"Accept": "application/vnd.github+json"})
        if body: req.add_header("Content-Type", "application/json")
        add_surrogate_to_request(req, "custom.github", allowed_hosts=HOSTS)
        try:
            resp = urllib.request.urlopen(req)
            return resp.status, read_json_response(resp)
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503) and a < retries - 1:
                time.sleep(2 ** a); continue
            return e.code, e.read().decode()[:400]
    return -1, "x"

local, remote, msg = sys.argv[1], sys.argv[2], sys.argv[3]
raw = open(local, "rb").read()
local_sha = hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()
s, cur = api("GET", f"/repos/{O}/{REPO}/contents/{remote}?ref=main")
payload = {"message": msg, "content": base64.b64encode(raw).decode(), "branch": "main"}
if s == 200:
    if cur["sha"] == local_sha:
        print("ALREADY MATCH", remote); sys.exit(0)
    payload["sha"] = cur["sha"]
elif s != 404:
    print("GET failed", s, cur); sys.exit(1)
s, res = api("PUT", f"/repos/{O}/{REPO}/contents/{remote}", payload)
assert s in (200, 201), (s, res)
s, chk = api("GET", f"/repos/{O}/{REPO}/contents/{remote}?ref=main")
print("PUSHED", remote, "commit", res["commit"]["sha"][:10], "MATCH" if chk["sha"] == local_sha else "MISMATCH")
