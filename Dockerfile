FROM docker.m.daocloud.io/library/debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    WINEDEBUG=-all \
    WINEPREFIX=/root/.wine \
    TZ=Asia/Shanghai

RUN sed -i 's|deb.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources 2>/dev/null || true \
    && sed -i 's|security.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources 2>/dev/null || true \
    && apt-get update \
    && apt-get install -y --no-install-recommends wine64 ca-certificates tzdata \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY gen-token.cjs refresh.sh http_server.py hardware_report.py /app/
COPY multi/refresh-multi.sh /app/multi/refresh-multi.sh
RUN chmod +x /app/refresh.sh /app/http_server.py /app/hardware_report.py /app/multi/refresh-multi.sh

ENTRYPOINT ["/app/refresh.sh"]
