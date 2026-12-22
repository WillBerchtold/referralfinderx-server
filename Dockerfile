# The API's image, for deploy/compose.yml (the one-command setup, docs/set-up-your-clinic.md).
# The base image is pinned by digest; the packages come from requirements.lock, checked by hash.
FROM python:3.13.15-slim@sha256:7c61056e61ac89e852de05f3dc6fa51a6dd2181797bceed46aa725dd7cb2cd3b

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

WORKDIR /srv/api
COPY requirements.lock ./
RUN pip install --require-hashes --no-deps -r requirements.lock \
 && groupadd --system --gid 10001 rfx \
 && useradd --system --uid 10001 --gid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin rfx

COPY app ./app
COPY sample-data ./sample-data
COPY phi_sweep.py ./
COPY tools/fake_oidc_issuer.py ./tools/
# A copy keeps the modes it had on the server, and a checkout made under a strict umask lets only its owner read it.
RUN chmod -R a+rX app sample-data phi_sweep.py tools

USER 10001:10001
EXPOSE 8000
# One worker process, always: the rate limiter keeps its counts in memory (docs/hosting.md, One worker process).
CMD ["uvicorn", "app.main:app", "--no-proxy-headers", "--host", "0.0.0.0", "--port", "8000"]
