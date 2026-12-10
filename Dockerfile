FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv

COPY pyproject.toml ./
COPY app ./app
RUN pip install .

# Golden fixtures back the mock provider.
COPY contract/fixtures ./contract/fixtures

RUN useradd --system --uid 10001 dpai
USER dpai

EXPOSE 8000
# JWKS is mounted at runtime (DPAI_AUTH_JWKS_PATH); secrets come from the environment.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header", "--no-access-log"]
