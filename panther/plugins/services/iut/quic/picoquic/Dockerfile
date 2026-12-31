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


# Install additional dependencies for picoquic testing
RUN apt-get update && \
    apt-get install --fix-missing -y libtest-tcp-perl && \
    rm -rf /var/lib/apt/lists/*

USER ${USER_N}

# gdb's compile flags (-g, -O<level>), passed only when gdb wraps this IUT;
# empty, the cmake calls below get no extra argument and build as before. As
# CMake's Debug flags they come after the project's own, so their -O wins.
ARG DEBUG_CFLAGS=""

# Function to parse and build dependencies
# TODO make more modular
RUN cd /opt && \
    echo "Starting dependency installation..." && \
    echo $DEPENDENCIES | jq -c '.[]' | while read -r dep; do \
    DEP_NAME=$(echo $dep | jq -r '.name'); \
    DEP_URL=$(echo $dep | jq -r '.url'); \
    DEP_COMMIT=$(echo $dep | jq -r '.commit'); \
    if [ -n "$DEP_NAME" ] && [ -n "$DEP_URL" ] && [ -n "$DEP_COMMIT" ]; then \
    echo "Cloning dependency '$DEP_NAME' from '$DEP_URL' at commit '$DEP_COMMIT'" && \
    git clone "$DEP_URL" "$DEP_NAME" && \
    cd "$DEP_NAME" && \
    git checkout "$DEP_COMMIT" && \
    git submodule update --init --recursive && \
    OPENSSL_INCLUDE_DIR="/usr/include/openssl" cmake . ${DEBUG_CFLAGS:+-DCMAKE_BUILD_TYPE=Debug "-DCMAKE_C_FLAGS_DEBUG=${DEBUG_CFLAGS}" "-DCMAKE_CXX_FLAGS_DEBUG=${DEBUG_CFLAGS}"} && \
    make && \
    make check && \
    echo "Successfully built dependency '$DEP_NAME'"; \
    else \
    echo "Invalid dependency configuration: $dep"; \
    exit 1; \
    fi; \
    done


# The repository picoquic is cloned from. PANTHER passes SOURCE_REPOSITORY
# only when a repository is named (a service's source_repository or a
# SOURCE_REPOSITORY build argument); otherwise this default applies.
# The files PANTHER lays over the clone below (file_to_change/) replace a fork's own copies.
ARG SOURCE_REPOSITORY=https://github.com/private-octopus/picoquic.git
RUN cd /opt && \
    git clone -- "${SOURCE_REPOSITORY}" picoquic && \
    cd /opt/picoquic && \
    git checkout ${VERSION}


ADD file_to_change/rfc9000/picoquic_internal.h /opt/picoquic/picoquic/picoquic_internal.h

# A failed build fails the image; a failed test does not
RUN cd /opt/picoquic && \
    cmake . ${DEBUG_CFLAGS:+-DCMAKE_BUILD_TYPE=Debug "-DCMAKE_C_FLAGS_DEBUG=${DEBUG_CFLAGS}" "-DCMAKE_CXX_FLAGS_DEBUG=${DEBUG_CFLAGS}"} && \
    make && \
    (./picoquic_ct || true) && \
    # Verify binary was built \
    test -f /opt/picoquic/picoquicdemo && \
    echo "picoquicdemo binary verified"

# Expose necessary ports
EXPOSE 4443
EXPOSE 8080

# Ensure the log directory exists
RUN mkdir -p /app/logs
RUN mkdir -p /opt/certs
RUN mkdir -p /opt/ticket

# Set entrypoint (can be overridden)
ENTRYPOINT [ "/bin/bash", "-l", "-c" ]
