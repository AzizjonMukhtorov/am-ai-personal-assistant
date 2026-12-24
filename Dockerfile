FROM python:3.12-slim

# The long timeout is for slow connections: pip gives up after 15 seconds of silence by default.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DEFAULT_TIMEOUT=120

RUN useradd --create-home --uid 1000 app
WORKDIR /srv

# Dependencies are a layer of their own, so a change in the code does not download them again.
# The cache mount keeps finished downloads outside the image, even if the build fails.
COPY pyproject.toml README.md ./
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import tomllib; print(*tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies'], sep='\n')" > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt

COPY app ./app
COPY alembic.ini ./
RUN --mount=type=cache,target=/root/.cache/pip pip install --no-deps .

USER app

CMD ["python", "-m", "app.main"]
