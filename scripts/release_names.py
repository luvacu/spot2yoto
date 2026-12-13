"""Validate the approved tag and Docker Hub repository for a manual release."""
import os
import re

repository = os.environ['REPOSITORY']
tag = os.environ['TAG']
if not re.fullmatch(r'[a-z0-9]+(?:[._-][a-z0-9]+)*/[a-z0-9]+(?:[._-][a-z0-9]+)*', repository):
    raise SystemExit('Invalid Docker Hub repository')
if not re.fullmatch(r'v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?', tag):
    raise SystemExit('A semantic version tag is required')
print(f'image=docker.io/{repository}')
print(f'version={tag[1:]}')
