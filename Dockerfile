# Build context is dist/linux-x64 only (see docs/DISTRIBUTION.md).
ARG BASE=ubuntu:24.04
FROM ${BASE} AS runtime
ENV LANG=C.UTF-8 HOME=/home/scan SCAN_CONFIG_DIR=/state
RUN sed -i 's/^Components:.*/Components: main/' /etc/apt/sources.list.d/ubuntu.sources && \
    apt-get update && apt-get install -y --no-install-recommends ca-certificates openssh-client tar zlib1g && \
    rm -rf /var/lib/apt/lists/* && \
    useradd --create-home --uid 10001 scan && mkdir -p /work /state && chown scan:scan /work /state
WORKDIR /work
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/scan"]
CMD ["--help"]

FROM runtime
COPY --chmod=0755 scan /usr/local/bin/scan
COPY notices/ /usr/share/doc/scan/
RUN scan --help >/dev/null
