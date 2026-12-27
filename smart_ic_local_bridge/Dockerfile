# FILE_BUILD: bld-20261227T1108Z-9e4b2c7a | smart_ic_local_bridge/Dockerfile
FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apk add --no-cache tzdata

WORKDIR /app
COPY config.yaml /app/config.yaml
COPY src/ /app/src/
COPY ir_presets/ /app/ir_presets/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

EXPOSE 8098
# BUILD_END: bld-20261227T1108Z-9e4b2c7a | smart_ic_local_bridge/Dockerfile | copy config.yaml into /app so ADDON_VERSION resolves cleanly
