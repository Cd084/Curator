FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data PORT=8585 TZ=UTC
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libchromaprint-tools tzdata \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY curator ./curator
ARG CURATOR_COMMIT=""
ARG CURATOR_BUILT=""
ENV CURATOR_COMMIT=$CURATOR_COMMIT CURATOR_BUILT=$CURATOR_BUILT
RUN mkdir -p /data && chmod 777 /data
VOLUME /data
EXPOSE 8585
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz')"
CMD ["python", "-m", "curator", "serve"]
