#!/usr/bin/env python3
"""Render a pinned Compose asset after the image index is independently verified."""
from __future__ import annotations

import argparse
import re
from pathlib import Path

IMAGE = re.compile(r'docker\.io/[a-z0-9]+(?:[._-][a-z0-9]+)*/[a-z0-9]+(?:[._-][a-z0-9]+)*:(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?@sha256:[0-9a-f]{64}\Z')
COMMON_BLOCK = re.compile(
    r'^x-common:[^\n]*\n.*?(?=^[^\s#]|\Z)', re.MULTILINE | re.DOTALL
)
BUILD_BLOCK = re.compile(r'^  build:[^\n]*\n(?:\n* {4,}[^\n]*\n)*', re.MULTILINE)


def render(template: Path, output: Path, image: str) -> None:
    if not IMAGE.fullmatch(image):
        raise ValueError('Expected docker.io/namespace/repository:semver@sha256:<index digest>')
    source = template.read_text(encoding='utf-8')
    marker = 'image: spot2yoto:local'
    if source.count(marker) != 1:
        raise ValueError('Expected exactly one shared local image reference')
    result = source.replace(marker, f'image: {image}')
    result = COMMON_BLOCK.sub(lambda section: BUILD_BLOCK.sub('', section[0]), result)
    if 'spot2yoto:local' in result:
        raise ValueError('Local image remains in release artifact')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(result, encoding='utf-8')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--template', type=Path, default=Path('docker-compose.yml'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    render(args.template, args.output, args.image)


if __name__ == '__main__':
    main()
