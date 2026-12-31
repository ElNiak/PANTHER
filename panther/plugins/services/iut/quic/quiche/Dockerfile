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
    apt-get install --fix-missing --no-install-recommends -y jq && \
    rm -rf /var/lib/apt/lists/*

USER ${USER_N}

# quiche's BoringSSL build needs CMake 3.5 or later and a C and a C++
# compiler: the base image installs cmake and build-essential from the
# distribution, for the image's own architecture.

RUN curl https://sh.rustup.rs -sSf | sh -s -- -y
ENV PATH="/root/.cargo/bin:${PATH}"



WORKDIR /opt
# The repository quiche is cloned from. PANTHER passes SOURCE_REPOSITORY
# only when a repository is named (a service's source_repository or a
# SOURCE_REPOSITORY build argument); otherwise this default applies.
# The files PANTHER lays over the clone below (file_to_change/) replace a fork's own copies.
ARG SOURCE_REPOSITORY=https://github.com/cloudflare/quiche
RUN git clone -- "${SOURCE_REPOSITORY}" quiche

WORKDIR /opt/quiche
RUN git checkout 4bda0917dd5aa535f39214063ee85c2cad00ceb2 && \
    git submodule update --init

COPY file_to_change/rfc9000/packet_0.9.0.rs /opt/quiche/src/packet.rs

# The exact library versions this commit is built with; --locked stops the
# build when the list does not fit the commit. cargo must choose a version of
# every library the commit names, boring 2.x included, though this build does
# not compile it. crates.io has withdrawn every 2.x; cargo still takes a
# withdrawn version that a lock file names
COPY file_to_change/rfc9000/Cargo.lock /opt/quiche/Cargo.lock

# quiche-server and quiche-client, the binaries the run commands name, are
# binaries of the apps package, not examples: cargo writes them to
# /opt/quiche/target/debug/. A failed build fails the image; a failed test
# does not
RUN cargo build --locked --bin quiche-server --bin quiche-client && \
    (cargo test || true)

# Expose necessary ports
EXPOSE 4443
EXPOSE 8080

# Ensure the log directory exists
RUN mkdir -p /app/logs
RUN mkdir -p /opt/certs
RUN mkdir -p /opt/ticket
# The directory the server serves, with the object the Ivy QUIC tester and
# quiche's client request (GET /index.html)
RUN mkdir -p /var/www && \
    echo "<html><body>quiche</body></html>" > /var/www/index.html

# Set entrypoint (can be overridden)
ENTRYPOINT [ "/bin/bash", "-l", "-c" ]
