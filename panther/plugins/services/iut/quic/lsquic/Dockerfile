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

# Perl stuff is for the picotls test code
RUN echo install Test::TCP | perl -MCPAN -
RUN echo install Scope::Guard | perl -MCPAN -

# Install jq for JSON parsing
RUN apt-get update && \
    apt-get install --fix-missing -y jq && \
    rm -rf /var/lib/apt/lists/*

# libevent's headers (event2/event.h): without them lsquic's CMake turns its
# bin/ programs off, http_server and http_client among them. The base image
# empties apt's lists, so they are fetched again first. Go: without it
# BoringSSL's CMake stops with "Could not find Go", and BoringSSL's go.mod asks
# for Go 1.19 or later, which Ubuntu 20.04's golang-go package (Go 1.13) is
# not. So an official release from go.dev, pinned, for the image's own
# architecture as dpkg reports it (Go names its 32-bit ARM archive armv6l), is
# checked against the sha256 go.dev publishes for it, unpacked to
# /usr/local/go, and its bin goes on the PATH. Any other architecture stops
# the build.
RUN apt-get update && \
    apt-get install --fix-missing --no-install-recommends -y libevent-dev && \
    rm -rf /var/lib/apt/lists/* && \
    DEB_ARCH="$(dpkg --print-architecture)" && \
    case "$DEB_ARCH" in \
        amd64) GO_ARCH=amd64 GO_SHA256=e330e5d977bf4f3bdc157bc46cf41afa5b13d66c914e12fd6b694ccda65fcf92 ;; \
        arm64) GO_ARCH=arm64 GO_SHA256=428e0b9ecab5762b7c2be000ad1be6f432dccfcd99bb8b8aeeb757d987bfda9d ;; \
        armhf) GO_ARCH=armv6l GO_SHA256=15af2bcf7c916895f3e4bc16fb94d4ddfbe9ec6ba2b3e096679f4837dd6a72ae ;; \
        *) echo "Unsupported image architecture: $DEB_ARCH" && exit 1 ;; \
    esac && \
    curl -fL -o /tmp/go.tar.gz "https://go.dev/dl/go1.21.10.linux-${GO_ARCH}.tar.gz" && \
    echo "${GO_SHA256}  /tmp/go.tar.gz" | sha256sum -c - && \
    rm -rf /usr/local/go && \
    tar -C /usr/local -xzf /tmp/go.tar.gz && \
    rm /tmp/go.tar.gz
ENV PATH="/usr/local/go/bin:${PATH}"

USER ${USER_N}

WORKDIR /opt

# Build boringssl dependency
RUN git clone https://boringssl.googlesource.com/boringssl && \
    cd boringssl && \
    git checkout 9fc1c33e9c21439ce5f87855a6591a9324e569fd && \
    git submodule init && \
    git submodule update && \
    cmake . && make

ENV BORINGSSL=/opt/boringssl/

# The repository lsquic is cloned from. PANTHER passes SOURCE_REPOSITORY
# only when a repository is named (a service's source_repository or a
# SOURCE_REPOSITORY build argument); otherwise this default applies.
ARG SOURCE_REPOSITORY=https://github.com/litespeedtech/lsquic.git
RUN git clone -- "${SOURCE_REPOSITORY}" lsquic && \
    cd lsquic && \
    git checkout v4.0.9 && \
    git submodule update --init

# gdb's compile flags (-g, -O<level>), passed only when gdb wraps this IUT;
# empty, lsquic's cmake gets no extra argument and builds as before. As
# CMake's Debug flags they come after the project's own, so their -O wins.
# Declared after BoringSSL's step, which keeps its layer: BoringSSL never
# takes them.
ARG DEBUG_CFLAGS=""

# A failed build fails the image; a failed test does not
RUN cd /opt/lsquic && \
    cmake -DBORINGSSL_DIR=/opt/boringssl/ . ${DEBUG_CFLAGS:+-DCMAKE_BUILD_TYPE=Debug "-DCMAKE_C_FLAGS_DEBUG=${DEBUG_CFLAGS}" "-DCMAKE_CXX_FLAGS_DEBUG=${DEBUG_CFLAGS}"} && \
    make && \
    (make test || true)

# Expose necessary ports
EXPOSE 4443
EXPOSE 8080

# Ensure the log directory exists
RUN mkdir -p /app/logs
RUN mkdir -p /opt/certs
RUN mkdir -p /opt/ticket
# The directory the server serves: lsquic's http_server exits when its -r
# folder is missing. The page is the object the Ivy QUIC tester requests
# (GET /index.html)
RUN mkdir -p /var/www && \
    echo "<html><body>lsquic</body></html>" > /var/www/index.html

# Set entrypoint (can be overridden)
ENTRYPOINT [ "/bin/bash", "-l", "-c" ]
