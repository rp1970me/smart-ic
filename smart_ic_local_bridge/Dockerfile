# FILE_BUILD: bld-20261221T0845Z-c8f2e109 | smart_ic_local_bridge/Dockerfile
FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apk add --no-cache tzdata

WORKDIR /app
COPY src/ /app/src/
COPY ir_presets/ /app/ir_presets/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

EXPOSE 8098

CMD ["/run.sh"]
# BUILD_END: bld-20261221T0845Z-c8f2e109 | smart_ic_local_bridge/Dockerfile | copy ir_presets directory into container image
