FROM python:3.13-alpine

ENV PYTHONUNBUFFERED=1 \
    CONFIG_PATH=/data/config.json \
    STATE_PATH=/data/state.json \
    TZ=Europe/Copenhagen

# Alpine ships no timezone database; without it TZ is ignored and logs show UTC.
RUN apk add --no-cache tzdata

WORKDIR /app
COPY tnc/ /app/tnc/

# Config and state live in the mounted /data folder, never in the image.
VOLUME /data
EXPOSE 8787
CMD ["python", "-m", "tnc.watcher"]
