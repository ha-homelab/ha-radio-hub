# Pin base image and primary package. Security dependencies remain Debian-managed.
FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c
RUN apt-get update \
    && apt-get install --no-install-recommends -y ser2net=4.3.11-1 \
    && rm -rf /var/lib/apt/lists/*
ENTRYPOINT ["/usr/sbin/ser2net", "-n", "-c", "/etc/ser2net.yaml", "-P", "/tmp/ser2net.pid"]
