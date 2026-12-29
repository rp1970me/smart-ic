# FILE_BUILD: bld-20261229T0845Z-3c7f1a9d | smart_ic_local_bridge/Dockerfile
FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apk add --no-cache tzdata \
    && pip install --no-cache-dir cryptography

WORKDIR /app
COPY config.yaml /app/config.yaml
COPY src/ /app/src/
COPY ir_presets/ /app/ir_presets/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

EXPOSE 8098

CMD ["/run.sh"]
# BUILD_END: bld-20261229T0845Z-3c7f1a9d | smart_ic_local_bridge/Dockerfile | install cryptography via pip for python3.12-alpine
