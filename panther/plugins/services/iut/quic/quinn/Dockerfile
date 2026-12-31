ARG BASE_IMAGE=panther_base_service:latest
FROM ${BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive
# Define build arguments for version-specific configurations
ARG VERSION=master
# JSON-formatted list of dependencies
ARG DEPENDENCIES="[]"
# Define USER_N with default value
ARG USER_N=root
ENV VERSION=${VERSION}
ENV DEPENDENCIES=${DEPENDENCIES}



# Install jq for JSON parsing
RUN apt-get update && \
    apt-get install --fix-missing -y jq && \
    rm -rf /var/lib/apt/lists/*

USER ${USER_N}

# quinn's build fetches no CMake of its own: the base image installs cmake
# and build-essential from the distribution, for the image's own
# architecture.

RUN curl https://sh.rustup.rs -sSf | sh -s -- -y
ENV PATH="/root/.cargo/bin:${PATH}"



# The repository quinn is cloned from. PANTHER passes SOURCE_REPOSITORY
# only when a repository is named (a service's source_repository or a
# SOURCE_REPOSITORY build argument); otherwise this default applies.
# The files PANTHER lays over the clone below (file_to_change/) replace a fork's own copies.
ARG SOURCE_REPOSITORY=https://github.com/quinn-rs/quinn.git
RUN cd /opt && \
    git clone -- "${SOURCE_REPOSITORY}" quinn && \
    cd /opt/quinn && \
    git checkout bb02a12a8435a7732a1d762783eeacbb7e50418e && \
    git submodule update --init --recursive

# ADD file_to_change/packet_0.9.0.rs /opt/quiche/src/packet.rs

# The pinned example client verifies the server certificate and has no
# option to skip the check; this copy of it adds --insecure, which the
# version config's client block passes.
COPY file_to_change/bb02a12a/client.rs /opt/quinn/quinn/examples/client.rs

# The exact library versions this commit is built with; --locked stops the
# build when the list does not fit the commit. rustls is held back at 0.23.12,
# a version that uses the same rustls-webpki (0.102) as
# rustls-platform-verifier 0.3.4: the verifier compiles only when rustls turns
# on that library's std feature
COPY file_to_change/bb02a12a/Cargo.lock /opt/quinn/Cargo.lock

# server and client, the examples the run commands name, are written to
# /opt/quinn/target/debug/examples/. A failed build fails the image; a failed
# test does not
RUN cd /opt/quinn && \
    cargo build --locked --examples && \
    (cargo test || true)

# Expose necessary ports
EXPOSE 4443
EXPOSE 8080

# Ensure the log directory exists
RUN mkdir -p /app/logs
RUN mkdir -p /opt/certs
RUN mkdir -p /opt/ticket
# The directory the server serves, with the object quinn's client requests
# (GET /index.html)
RUN mkdir -p /var/www && \
    echo "<html><body>quinn</body></html>" > /var/www/index.html

# Set entrypoint (can be overridden)
ENTRYPOINT [ "/bin/bash", "-l", "-c" ]
