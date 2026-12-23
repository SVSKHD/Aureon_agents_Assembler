# Aureon plugin sandbox image (docs/platform/phase3-notes/sandbox.md).
#
#   docker build -f sandbox/Dockerfile -t aureon-sandbox:dev .
#
# One container per plugin execution, started ONLY by the sandbox launcher
# (app/sandbox/launcher.py), which applies the runtime hardening: read-only root, no
# network, no capabilities, no-new-privileges, the custom seccomp profile
# (sandbox/seccomp.json), uid 65532, pids/memory/CPU limits and a noexec tmpfs at /tmp.
#
# The image itself: the CPython 3.12 standard library (precompiled, no pip/ensurepip/idle,
# no third-party packages), no compilers, no curl/git, setuid/setgid bits stripped, and the
# stdlib-only supervisor as the fixed entrypoint (PID 1). Base pinned by digest. The result is
# flattened onto `scratch` so no environment variable of the base image is inherited: the
# container environment is exactly PATH, LANG and HOME (+ Docker's HOSTNAME).
FROM python:3.12-slim@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30 AS build

RUN set -eux; \
    lib=/usr/local/lib/python3.12; \
    rm -rf "$lib"/site-packages/pip "$lib"/site-packages/pip-* "$lib"/ensurepip \
           "$lib"/idlelib "$lib"/tkinter "$lib"/turtledemo "$lib"/turtle.py "$lib"/lib2to3 \
           "$lib"/pydoc_data /usr/local/bin/pip* /usr/local/bin/idle* /usr/local/bin/pydoc* \
           /usr/local/bin/2to3* /usr/local/bin/python*-config; \
    python -m compileall -q -j 0 "$lib" >/dev/null; \
    find / -xdev -type f -perm /6000 -exec chmod a-s {} +; \
    groupadd --system --gid 65532 sandbox; \
    useradd --system --uid 65532 --gid 65532 --no-create-home --home-dir /tmp \
            --shell /usr/sbin/nologin sandbox; \
    mkdir -p /opt/aureon

COPY --chmod=0444 app/sandbox/supervisor.py /opt/aureon/supervisor.py
RUN python -m compileall -q /opt/aureon && chmod -R a-w /opt/aureon

FROM scratch
COPY --from=build / /
ENV PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 HOME=/tmp

LABEL org.opencontainers.image.title="aureon-sandbox" \
      org.opencontainers.image.description="Aureon plugin sandbox (stdlib-only supervisor)"
USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["python", "-I", "-S", "-B", "/opt/aureon/supervisor.py"]
