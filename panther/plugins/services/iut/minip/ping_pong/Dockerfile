ARG BASE_IMAGE=panther_base_service:latest
FROM ${BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive


WORKDIR /opt/

ARG VERSION=random
ENV VERSION=${VERSION}

ADD src//${VERSION}/miniP.h /opt/ping-pong/miniP.h
ADD src/${VERSION}/delay.h /opt/ping-pong/delay.h
ADD src/${VERSION}/miniP_client.c /opt/ping-pong/miniP_client.c
ADD src/${VERSION}/miniP_server.c /opt/ping-pong/miniP_server.c

# gdb's compile flags (-g, -O<level>), passed only when gdb wraps this IUT;
# empty, gcc builds as before.
ARG DEBUG_CFLAGS=""
RUN cd ping-pong/; \
    gcc ${DEBUG_CFLAGS} miniP_client.c -o miniP_client && gcc ${DEBUG_CFLAGS} miniP_server.c -o miniP_server

ENTRYPOINT [ "/bin/bash", "-l", "-c" ]
