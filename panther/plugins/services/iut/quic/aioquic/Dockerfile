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

USER ${USER_N}

# The repository aioquic is cloned from. PANTHER passes SOURCE_REPOSITORY
# only when a repository is named (a service's source_repository or a
# SOURCE_REPOSITORY build argument); otherwise this default applies.
ARG SOURCE_REPOSITORY=https://github.com/aiortc/aioquic.git
# VERSION is the version config's commit, a release tag. requirements/examples.txt
# names the packages the example programs import (wsproto; starlette and jinja2
# for the server's demo app).
RUN cd /opt && \
    git clone -- "${SOURCE_REPOSITORY}" aioquic && \
    cd /opt/aioquic && \
    git checkout ${VERSION} && \
    pip install -e . -r requirements/examples.txt

# The run command's interpreter: a link to the executable of the Python pip
# installed aioquic for. /usr/local/bin/python3 is a pyenv shim, a bash script,
# which the entrypoint's ldd check refuses.
RUN ln -s /root/.pyenv/versions/3.10.12/bin/python3.10 /usr/local/bin/aioquic-python

# Expose necessary ports
EXPOSE 4443
EXPOSE 8080

# Ensure the log directory exists
RUN mkdir -p /app/logs
RUN mkdir -p /opt/certs
RUN mkdir -p /opt/ticket

# Set entrypoint (can be overridden)
ENTRYPOINT [ "/bin/bash", "-l", "-c" ]
