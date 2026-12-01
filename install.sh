#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_IDE=1

for arg in "$@"; do
  case "$arg" in
    --no-ide) INSTALL_IDE=0 ;;
    -h|--help)
      echo "Usage: ./install.sh [--no-ide]"
      echo "  --no-ide   Install only the agy-hub-sync CLI symlink, skip IDE extension installation."
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

# Pick BIN_DIR: respect env override; else prefer ~/.local/bin unless ~/bin is in PATH and ~/.local/bin is not.
if [[ -z "${BIN_DIR:-}" ]]; then
  if [[ ":${PATH}:" != *":${HOME}/.local/bin:"* && ":${PATH}:" == *":${HOME}/bin:"* ]]; then
    BIN_DIR="${HOME}/bin"
  else
    BIN_DIR="${HOME}/.local/bin"
  fi
fi

mkdir -p "${BIN_DIR}"
chmod +x "${REPO_DIR}/agy_hub_sync.py"
ln -sf "${REPO_DIR}/agy_hub_sync.py" "${BIN_DIR}/agy-hub-sync"
echo "Installed CLI: ${BIN_DIR}/agy-hub-sync -> ${REPO_DIR}/agy_hub_sync.py"

if [[ ":${PATH}:" != *":${BIN_DIR}:"* ]]; then
  echo "Note: ${BIN_DIR} is not currently in PATH. Add it or set agyHubSync.cliPath in IDE settings."
fi

if [[ "${INSTALL_IDE}" -eq 0 ]]; then
  exit 0
fi

VSIX_PATH="$(python3 "${REPO_DIR}/vscode-extension/build_vsix.py" | awk '/^Built /{print $2}')"
if [[ -z "${VSIX_PATH}" || ! -f "${VSIX_PATH}" ]]; then
  echo "Failed to build .vsix package." >&2
  exit 1
fi

IDE_BIN=""
if [[ -d "${HOME}/.antigravity-ide-server/bin" ]]; then
  IDE_BIN="$(ls -1dt "${HOME}"/.antigravity-ide-server/bin/*/bin/antigravity-ide-server 2>/dev/null | head -n 1 || true)"
fi

if [[ -z "${IDE_BIN}" ]]; then
  echo "No ~/.antigravity-ide-server installation found. Built VSIX at: ${VSIX_PATH}"
  echo "You can install it manually via VS Code / Antigravity IDE 'Install from VSIX...'."
  exit 0
fi

echo "Installing extension into: ${IDE_BIN}"
# Note: antigravity-ide-server CLI may exit non-zero after installation due to missing analytics registration.
"${IDE_BIN}" --install-extension "${VSIX_PATH}" || true

if "${IDE_BIN}" --list-extensions --show-versions | grep -q "welet-chao.agy-hub-sync"; then
  echo "Verified extension installed:"
  "${IDE_BIN}" --list-extensions --show-versions | grep "welet-chao.agy-hub-sync"
else
  echo "Extension installation verification failed." >&2
  exit 1
fi
