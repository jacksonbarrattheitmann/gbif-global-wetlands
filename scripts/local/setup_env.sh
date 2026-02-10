#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${ROOT_DIR:-$HOME/gbif_global_wetlands}"
REPO_DIR="${REPO_DIR:-${ROOT_DIR}/gbif-global-wetlands}"
VENV_DIR="${VENV_DIR:-${REPO_DIR}/.venv}"
INSTALL_HOST_PYTHON_DEPS="${INSTALL_HOST_PYTHON_DEPS:-false}"

echo "[1/5] Installing OS packages"
sudo apt-get update
sudo apt-get install -y \
  git \
  curl \
  ca-certificates \
  awscli \
  tmux \
  htop \
  jq \
  python3 \
  python3-venv \
  python3-pip \
  gdal-bin \
  libgdal-dev \
  docker.io

if ! groups "$USER" | grep -q '\bdocker\b'; then
  echo "[2/5] Adding ${USER} to docker group"
  sudo usermod -aG docker "$USER"
  echo "Re-login required for docker group changes to take effect."
else
  echo "[2/5] Docker group already configured"
fi

if [ ! -d "${ROOT_DIR}" ]; then
  echo "[3/5] Creating root directory: ${ROOT_DIR}"
  sudo mkdir -p "${ROOT_DIR}"
  sudo chown "${USER}:${USER}" "${ROOT_DIR}"
else
  echo "[3/5] Root directory already exists: ${ROOT_DIR}"
  if [ ! -w "${ROOT_DIR}" ]; then
    echo "Root directory is not writable by ${USER}; fixing ownership."
    sudo chown "${USER}:${USER}" "${ROOT_DIR}"
  fi
fi

if [ ! -d "${REPO_DIR}" ]; then
  if [ -z "${REPO_URL:-}" ]; then
    echo "REPO_URL not set and ${REPO_DIR} does not exist."
    echo "Set REPO_URL and re-run, e.g."
    echo "  REPO_URL=git@github.com:<org>/gbif-global-wetlands.git scripts/local/setup_env.sh"
    exit 1
  fi

  echo "[4/5] Cloning repository"
  git clone "${REPO_URL}" "${REPO_DIR}"
else
  echo "[4/5] Repository already exists: ${REPO_DIR}"
fi

if [ "${INSTALL_HOST_PYTHON_DEPS}" = "true" ]; then
  echo "[5/5] Creating Python venv and installing dependencies"
  python3 -m venv "${VENV_DIR}"
  # shellcheck disable=SC1090
  source "${VENV_DIR}/bin/activate"
  pip install --upgrade pip
  pip install -r "${REPO_DIR}/requirements.txt"
else
  echo "[5/5] Skipping host Python dependency install (Docker workflow)."
  echo "Set INSTALL_HOST_PYTHON_DEPS=true to install requirements into ${VENV_DIR}."
fi

echo "Environment setup complete."
