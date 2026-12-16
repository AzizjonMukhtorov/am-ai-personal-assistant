FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN useradd --create-home --uid 1000 app
WORKDIR /srv

COPY pyproject.toml README.md ./
COPY app ./app
COPY alembic.ini ./
RUN pip install .

USER app

# Replaced by the bot and web server once app.main exists (F-06).
CMD ["python", "-c", "import app; print('app image ok')"]
