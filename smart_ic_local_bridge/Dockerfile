# FILE_BUILD: bld-20261221T0800Z-7a4e9c12 | smart_ic_local_bridge/Dockerfile
FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apk add --no-cache tzdata

WORKDIR /app
COPY src/ /app/src/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

EXPOSE 8098

CMD ["/run.sh"]
# BUILD_END: bld-20261221T0800Z-7a4e9c12 | smart_ic_local_bridge/Dockerfile | Home Assistant OS local add-on container on port 8098
