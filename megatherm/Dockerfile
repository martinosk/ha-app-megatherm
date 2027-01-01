# Python 3.14.11 on Debian 13
FROM python:3.14.11-slim-trixie@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0

RUN apt-get update \
    && apt-get install -y --no-install-recommends librtlsdr0=2.0.2-2+b1 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --only-binary :all: numpy==2.6.0

ARG BUILD_VERSION=unknown
ENV APP_VERSION=${BUILD_VERSION} \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY decoder.py listen.py /app/

CMD ["python3", "/app/listen.py", "run"]
