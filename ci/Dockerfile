# Type checks every plugin and the build script, as a Docker build so the CI
# runner needs nothing but Docker:  docker build -f ci/Dockerfile .
FROM python:3.12-slim
RUN pip install --no-cache-dir "mypy==2.4.1"
WORKDIR /src
COPY scripts ./scripts
COPY source ./source
COPY tests ./tests
RUN set -e; for p in source/*/; do echo "mypy --strict $p"; (cd "$p" && mypy --strict .); done; mypy --strict scripts; MYPYPATH=source/bitrate_shrink:source:scripts mypy --strict tests
