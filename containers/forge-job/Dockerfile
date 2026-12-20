FROM quay.io/centos/centos:stream9

LABEL org.opencontainers.image.source=https://github.com/benthomasson/reasonsforge

ARG FORGE_USER=forge

# System packages
RUN dnf install -y --allowerasing \
        python3 python3-pip \
        git \
        bzip2 zstd gzip tar \
        curl which procps-ng \
    && dnf clean all

RUN curl -fsSL https://cli.github.com/packages/rpm/gh-cli.repo \
    > /etc/yum.repos.d/gh-cli.repo \
    && dnf install -y gh \
    && dnf clean all

# Create forge user
RUN useradd -m -s /bin/bash ${FORGE_USER}

# Install uv + reasonsforge as forge user
USER ${FORGE_USER}
WORKDIR /home/${FORGE_USER}

RUN curl -LsSf https://astral.sh/uv/install.sh | sh

RUN export PATH=$HOME/.local/bin:$PATH \
    && uv python install 3.14 \
    && uv tool install --python 3.14 "reasonsforge[openai,forge] @ git+https://github.com/benthomasson/reasonsforge" \
    && uv tool install --python 3.14 git+https://github.com/benthomasson/ftl-reasons

RUN mkdir -p /home/${FORGE_USER}/workspace

USER root

# Git identity — use --system so it applies regardless of which UID runs
RUN git config --system user.email 'forge@reasonsforge.com' \
    && git config --system user.name 'Reasonsforge' \
    && git config --system init.defaultBranch main

RUN chmod 755 /home/${FORGE_USER}

COPY entrypoint.sh /entrypoint.sh
COPY generate_stories.py /home/${FORGE_USER}/generate_stories.py
RUN chmod +x /entrypoint.sh

USER ${FORGE_USER}
WORKDIR /home/${FORGE_USER}/workspace

ENTRYPOINT ["/entrypoint.sh"]
