# ST2110 Studio media server: NMOS node + registry, file players / test sources sending
# ST 2110-20/-22 video and ST 2110-30 audio, web UI on :8870/ui. Run with host networking.
FROM debian:trixie-slim

LABEL org.opencontainers.image.title="ST2110 Studio media server" \
      org.opencontainers.image.description="ST 2110 video/audio media server with NMOS and PTP" \
      org.opencontainers.image.source="https://github.com/dwarfbox/st2110-studio" \
      org.opencontainers.image.licenses="MIT"

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-gi python3-zeroconf gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
        gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
        gstreamer1.0-libav \
        linuxptp ethtool iproute2 tini ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY st2110studio /app/st2110studio
COPY docker/entrypoint.sh /app/entrypoint.sh
COPY LICENSE THIRD_PARTY_NOTICES.md /app/

ENV XDG_CONFIG_HOME=/config \
    XDG_RUNTIME_DIR=/run/st2110 \
    ST2110_MEDIA_DIR=/media \
    PYTHONUNBUFFERED=1 \
    GST_REGISTRY_FORK=no

VOLUME ["/config"]
EXPOSE 8870
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8870/x-nmos/node/v1.3/self',timeout=4)"
ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
