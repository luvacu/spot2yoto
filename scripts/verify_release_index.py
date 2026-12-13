"""Verify every supported image manifest has its own BuildKit attestation."""
import json
import re
import sys

with open(sys.argv[1], encoding="utf-8") as stream:
    index = json.load(stream)
entries = index.get("manifests", [])
required = {("linux", "amd64"), ("linux", "arm64")}
images = {}
for item in entries:
    platform = item.get("platform", {})
    key = (platform.get("os"), platform.get("architecture"))
    if key in required:
        digest = item.get("digest", "")
        if key in images or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise SystemExit("Candidate has invalid or duplicate platform manifests")
        images[key] = digest
if set(images) != required:
    raise SystemExit("Candidate is missing a required platform")
attested = {
    item.get("annotations", {}).get("vnd.docker.reference.digest")
    for item in entries
    if item.get("annotations", {}).get("vnd.docker.reference.type") == "attestation-manifest"
}
if not set(images.values()).issubset(attested):
    raise SystemExit("Candidate is missing a platform-specific attestation")
