#!/usr/bin/env bash
set -euo pipefail
BASE=$1
TAG=$2
CTX=$3
mkdir -p "$CTX"
cat > "$CTX/Dockerfile" <<DOCKER
FROM $BASE
ENV NVM_NODEJS_ORG_MIRROR=https://nodejs.org/dist
SHELL ["/bin/bash", "-c"]
RUN set -eo pipefail; apt-get update && apt-get install -y --no-install-recommends ripgrep && rm -rf /var/lib/apt/lists/* ; \\
    curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.2/install.sh | bash && export NVM_DIR="\$HOME/.nvm" && \\
    . "\$NVM_DIR/nvm.sh" && nvm install 22 && nvm alias default 22 && npm -v && npm install -g @openai/codex@0.171.0 && \\
    for bin in node codex; do ln -sf "\$(which \$bin)" "/usr/local/bin/\$bin"; done && codex --version
DOCKER
docker build -t "$TAG" "$CTX"
