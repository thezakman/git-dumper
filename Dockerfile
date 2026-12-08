# git-dumper itself, containerized so changes can be tested without a
# local Python/deps setup.
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE git_dumper.py ./
RUN pip install --no-cache-dir .

ENTRYPOINT ["git-dumper"]
