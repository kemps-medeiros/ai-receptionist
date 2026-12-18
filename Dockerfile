# The app on the CPU. The models are not in the image: on the first start, `receptionist setup`
# downloads them to the `models` volume, with their SHA256 checked, and creates the database in `data`.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv

ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY business ./business
COPY static ./static
COPY policy.yaml ./
RUN uv sync --frozen --no-dev \
    && useradd --create-home --uid 1000 app \
    && mkdir models data \
    && chown app models data

USER app
EXPOSE 8000
CMD ["sh", "-c", "receptionist setup && exec receptionist serve --host 0.0.0.0"]
