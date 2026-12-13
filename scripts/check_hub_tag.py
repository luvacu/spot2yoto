"""Fail closed unless Docker Hub confirms that a version tag is absent."""
import json
import os
import sys
import urllib.error
import urllib.request

username = os.environ['HUB_USERNAME']
token = os.environ['HUB_TOKEN']
repository = os.environ['HUB_REPOSITORY']
version = os.environ['HUB_VERSION']
body = json.dumps({'username': username, 'password': token}).encode()
request = urllib.request.Request('https://hub.docker.com/v2/users/login/', data=body, headers={'Content-Type': 'application/json'})
try:
    with urllib.request.urlopen(request, timeout=15) as response:
        bearer = json.load(response)['token']
except (OSError, KeyError, ValueError):
    raise SystemExit('Could not authenticate to verify tag absence') from None
request = urllib.request.Request(f'https://hub.docker.com/v2/repositories/{repository}/tags/{version}', headers={'Authorization': f'Bearer {bearer}'})
try:
    with urllib.request.urlopen(request, timeout=15):
        raise SystemExit('Version already exists; refusing to overwrite')
except urllib.error.HTTPError as error:
    if error.code == 404:
        sys.exit(0)
    raise SystemExit('Could not verify tag absence') from None
except OSError:
    raise SystemExit('Could not verify tag absence') from None
