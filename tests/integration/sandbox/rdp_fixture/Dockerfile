# Use the existing desktop sandbox image for its X server and Chromium.
ARG DESKTOP_IMAGE=langalpha-sandbox-desktop:local
FROM ${DESKTOP_IMAGE}
USER root
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        openssh-server xrdp xorgxrdp freerdp3-x11 python3-seccomp novnc xauth x11-utils \
    && rm -rf /var/lib/apt/lists/* && uv pip install --system asyncssh==2.24.1
ENV PYTHONPATH=/work:/work/src
WORKDIR /work
ENTRYPOINT ["python", "tests/integration/sandbox/rdp_fixture/check.py"]
