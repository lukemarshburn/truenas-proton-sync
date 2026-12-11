# syntax=docker/dockerfile:1
FROM python:3.13-slim-bookworm

# Proton Drive CLI release (official, SDK-based). CI resolves the newest
# version and checksum from https://proton.me/download/drive/cli/index.html.
ARG PD_VERSION=0.9.0
ARG PD_SHA512=3533025ba69ae112b64e3e01fbcc1ad0688136a4043f6cf6a72886967d85fdcd9ec235479c2e113171614be5225bfba93427509a05ca5aa6071d924fa7e91ca8
ARG PD_PLATFORM=linux-x64

LABEL org.opencontainers.image.title="ProtonSync" \
      org.opencontainers.image.description="TrueNAS -> Proton Drive backup with a web UI" \
      org.opencontainers.image.source="https://github.com/lukemarshburn/truenas-proton-sync"

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg pass tini tzdata \
 && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL -o /usr/local/bin/proton-drive \
      "https://proton.me/download/drive/cli/${PD_VERSION}/${PD_PLATFORM}/proton-drive" \
 && echo "${PD_SHA512}  /usr/local/bin/proton-drive" | sha512sum -c - \
 && chmod 755 /usr/local/bin/proton-drive

WORKDIR /opt/protonsync
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY tests ./tests
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh

ENV CONFIG_DIR=/config \
    HOME=/config \
    SOURCE_ROOTS=/mnt \
    RESTORE_ROOT=/restore \
    PORT=8080 \
    PYTHONUNBUFFERED=1

VOLUME ["/config"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8080\")}/api/health',timeout=4)" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
CMD ["sh", "-c", "exec python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --no-access-log"]
