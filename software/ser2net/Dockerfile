# Pin base image and primary package. Security dependencies remain Debian-managed.
FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
RUN apt-get update \
    && apt-get install --no-install-recommends -y ser2net=4.3.11-1 \
    && rm -rf /var/lib/apt/lists/*
ENTRYPOINT ["/usr/sbin/ser2net", "-n", "-c", "/etc/ser2net.yaml", "-P", "/tmp/ser2net.pid"]
