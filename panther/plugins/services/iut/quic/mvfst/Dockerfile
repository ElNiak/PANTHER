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

# The system packages mvfst's build_helper.sh installs on Linux. The script
# runs apt-get without -y, which cannot answer in a build, so they are
# installed here and the script runs with -s.
RUN apt-get update && \
    apt-get install -y g++ cmake m4 libboost-all-dev libevent-dev \
    libdouble-conversion-dev libgoogle-glog-dev libgflags-dev libiberty-dev \
    liblz4-dev liblzma-dev libsnappy-dev make zlib1g-dev binutils-dev \
    libjemalloc-dev libssl-dev pkg-config libsodium-dev && \
    rm -rf /var/lib/apt/lists/*

# x86_64 only: CMake 3.12.4 ships no arm64 installer, so an arm64 build needs
# --platform linux/amd64 (emulation). build_helper.sh at a34dc237 clones zstd
# unpinned.
# CMake 3.12.4 for mvfst's build (fetched with curl: the base image's minimal
# stage installs curl, not wget; -f fails on an HTTP error)
RUN curl -fL -o cmake-3.12.4-Linux-x86_64.sh https://github.com/Kitware/CMake/releases/download/v3.12.4/cmake-3.12.4-Linux-x86_64.sh
RUN chmod +x cmake-3.12.4-Linux-x86_64.sh
RUN mkdir /opt/cmake
RUN bash cmake-3.12.4-Linux-x86_64.sh --skip-license --prefix=/opt/cmake
RUN ln -s /opt/cmake/bin/cmake /usr/local/bin/cmake
RUN cmake --version

WORKDIR /opt
# The repository mvfst is cloned from. PANTHER passes SOURCE_REPOSITORY
# only when a service names its repository; otherwise this default applies.
# The files PANTHER lays over the clone below (file_to_change/) replace a fork's own copies.
ARG SOURCE_REPOSITORY=https://github.com/facebookincubator/mvfst.git
# "--" ends git's options: a value starting with "-" is read as the URL.
RUN git clone -- "${SOURCE_REPOSITORY}" mvfst

WORKDIR /opt/mvfst
# VERSION is the version config's commit. A configuration without
# protocol.version loads as rfc9000, and one whose version has no mvfst config
# is refused.
RUN git checkout ${VERSION} && \
    git submodule update --init --recursive

# PANTHER's patched echo sample and transport headers replace mvfst's own
# before anything is compiled, so the build below compiles them.
COPY file_to_change/rfc9000/echo/ /opt/mvfst/quic/samples/echo/
COPY file_to_change/rfc9000/QuicClientTransport.h /opt/mvfst/quic/client/QuicClientTransport.h
COPY file_to_change/rfc9000/QuicConstants.h /opt/mvfst/quic/QuicConstants.h

# build_helper.sh builds mvfst's dependencies into _build/deps and mvfst into
# _build/build. It runs with -eu, as its first line asks, so a failed step
# fails the image.
RUN bash -eu build_helper.sh -s

# The echo sample PANTHER runs: _build/build/quic/samples/echo
RUN cd _build/build/quic/samples && make

# Expose necessary ports
EXPOSE 4443
EXPOSE 8080

# Ensure the log directory exists
RUN mkdir -p /app/logs
RUN mkdir -p /opt/certs
RUN mkdir -p /opt/ticket
# The echo client saves its PSK ticket to $PROOTPATH/tickets/ (PROOTPATH=/opt).
RUN mkdir -p /opt/tickets

# Every step above runs as root. USER_N defaults to root and PANTHER passes
# none; no other user is created, and /app/logs belongs to root, so a non-root
# USER_N could not write the entrypoint's logs.
USER ${USER_N}

# Set entrypoint (can be overridden)
ENTRYPOINT [ "/bin/bash", "-l", "-c" ]
