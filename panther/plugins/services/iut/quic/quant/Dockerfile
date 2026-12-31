# quant's server and client run in ntap/quant's latest image itself, pinned by
# digest (a linux/amd64 Alpine image). Its binaries are linked against musl and
# against the shared OpenSSL and http-parser libraries that image installs, so
# they cannot start on PANTHER's Ubuntu base: this image adds, on top of quant's,
# the tools PANTHER's entrypoint, compose service and packet capture run. The
# framework's BASE_IMAGE build argument is not used.
FROM ntap/quant@sha256:f685d872d0937dbc17c152a48829eb9f2bd7c8fad6620d8883d3de654fbde3e3

# Define build arguments for version-specific configurations
ARG VERSION=master
# JSON-formatted list of dependencies
ARG DEPENDENCIES="[]"
# Define USER_N with default value
ARG USER_N=root
ENV VERSION=${VERSION}
ENV DEPENDENCIES=${DEPENDENCIES}

# PANTHER's tools, by Alpine package: bash runs the entrypoint; coreutils gives
# GNU timeout and date; netcat-openbsd gives nc, which no entrypoint command runs;
# musl-utils gives ldd (the entrypoint's check of the binary) and getent;
# iproute2 gives ip; jq; tshark runs the packet capture. The image's busybox
# gives the other commands (awk, sed, grep, setsid, hostname, ping, nslookup).
RUN apk add --no-cache bash coreutils iproute2 jq musl-utils netcat-openbsd tshark

# The binaries at the paths the run commands name; the server's root directory
# (-d: quant's server exits when it is missing) with the object the Ivy QUIC
# tester requests (GET /index.html); the log, certificate and ticket
# directories; and the ~/.bashrc the entrypoint sources before each command.
RUN mkdir -p /opt/quant/bin /app/logs /opt/certs /opt/ticket /var/www \
    && ln -sf /bin/server /opt/quant/bin/server \
    && ln -sf /bin/client /opt/quant/bin/client \
    && echo "<html><body>quant</body></html>" > /var/www/index.html \
    && touch /root/.bashrc

# Expose necessary ports
EXPOSE 4443
EXPOSE 8080

USER ${USER_N}

# Set entrypoint (can be overridden)
ENTRYPOINT [ "/bin/bash", "-l", "-c" ]
