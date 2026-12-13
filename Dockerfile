FROM ghcr.io/astral-sh/uv@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv
FROM denoland/deno:bin@sha256:74bca2de49326b26819757c96ba4f88a1dc38e4e63e02793a34891a5f5e704b9 AS deno
FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS base
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"

FROM base AS tools
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy

FROM tools AS builder
ARG SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0.dev0
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --group build --no-install-project
COPY src/ src/
RUN uv build --wheel --no-build-isolation && uv sync --locked --no-dev --no-install-project && uv pip install --no-deps dist/*.whl
# Shahid is outside this application's supported search path. Its upstream
# extractor embeds public account keys that trigger secret scanning. Scrub both
# fields in the installed copy, and fail closed if upstream changes its shape.
RUN python <<'PYTHON'
import ast
from pathlib import Path
import yt_dlp
path = Path(yt_dlp.__file__).parent / "extractor" / "shahid.py"
source = path.read_text(encoding="utf-8")
tree = ast.parse(source)
matches = []
for node in ast.walk(tree):
    if isinstance(node, ast.Dict):
        fields = {key.value: value for key, value in zip(node.keys, node.values) if isinstance(key, ast.Constant) and isinstance(key.value, str)}
        if {"access_key", "secret_key"}.issubset(fields):
            matches.append(fields)
assert len(matches) == 1, "Unexpected Shahid credential layout"
lines = source.splitlines(keepends=True)
for name, expected_length in (("access_key", 20), ("secret_key", 40)):
    value = matches[0][name]
    assert isinstance(value, ast.Constant) and isinstance(value.value, str) and len(value.value) == expected_length
    assert value.lineno == value.end_lineno
    line = lines[value.lineno - 1]
    lines[value.lineno - 1] = line[:value.col_offset] + "''" + line[value.end_col_offset:]
path.write_text("".join(lines), encoding="utf-8")
PYTHON
RUN yt-dlp --ignore-config --no-plugin-dirs --list-extractors >/dev/null

FROM base AS media
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 spot && useradd --no-log-init -u 10001 -g spot -d /tmp spot \
    && install -d -o spot -g spot -m 0700 /data /credentials /web-private /cache
COPY --from=deno /deno /usr/local/bin/deno
ENV DENO_DIR=/cache/deno DENO_NO_UPDATE_CHECK=1 XDG_CACHE_HOME=/cache

FROM media AS test
ARG SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0.dev0
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=builder /app /app
RUN uv sync --locked --no-install-project --inexact && uv pip install --no-deps dist/*.whl
COPY tests/ tests/
USER spot
CMD ["pytest", "-p", "no:cacheprovider", "-q"]

FROM media AS runtime
# The runtime has no package installation step. Remove the base image's unused
# system pip and bundled wheels, including vendored dependencies.
RUN rm -rf /usr/local/lib/python3.13/site-packages/pip /usr/local/lib/python3.13/site-packages/pip-*.dist-info \
    /usr/local/lib/python3.13/ensurepip /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.13
COPY --from=builder /app/.venv /app/.venv
COPY LICENSE ./
# Static upstream license notices. A full third-party inventory remains a release gate.
COPY third_party_notices/ /usr/share/doc/spot2yoto-notices/
USER spot
CMD ["gunicorn", "--bind=0.0.0.0:8080", "--threads=4", "--umask=63", "spot2yoto.web:create_app()"]
