#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ "${1:-}" == "--sidecar" ]]; then
  # 暂存和替换仅限独立面板插件，私有技能继续由原有流程管理。
  PLUGINS_DIR="${2:-${HOME}/.gemini/config/plugins}"
  PANEL_DIR="${PLUGINS_DIR}/decodex-panel"
  mkdir -p "${PLUGINS_DIR}"
  if [[ -L "${PANEL_DIR}" || ( -e "${PANEL_DIR}" && ! -f "${PANEL_DIR}/.installed-by-decodex" ) ]]; then
    echo "Existing plugin at ${PANEL_DIR} was not installed by this script." >&2
    exit 1
  fi
  STAGING="$(mktemp -d "${PLUGINS_DIR}/.decodex-panel.XXXXXXXX")"
  cleanup_panel_install() {
    if [[ -d "${STAGING}/backup" && ! -e "${PANEL_DIR}" ]]; then
      mv "${STAGING}/backup" "${PANEL_DIR}"
    fi
    rm -rf "${STAGING}"
  }
  trap cleanup_panel_install EXIT
  cp -R "${REPO_DIR}/plugins/decodex-panel" "${STAGING}/panel"
  mkdir -p "${STAGING}/panel/bin"
  cp "${REPO_DIR}/bin/decodex" "${STAGING}/panel/bin/decodex"
  touch "${STAGING}/panel/.installed-by-decodex"
  if [[ -d "${PANEL_DIR}" ]]; then
    mv "${PANEL_DIR}" "${STAGING}/backup"
  fi
  mv "${STAGING}/panel" "${PANEL_DIR}"
  echo "Installed DeCodex Sidecar at ${PANEL_DIR}"
  echo "Enable DeCodex in Antigravity Customizations > Installed, then open it from the side pane's + menu."
  exit 0
fi

TARGET_DIR="${HOME}/.local/bin"
TARGET_BIN="${TARGET_DIR}/decodex"

mkdir -p "${TARGET_DIR}"
ln -sf "${REPO_DIR}/bin/decodex" "${TARGET_BIN}"
chmod +x "${REPO_DIR}/bin/decodex"

echo "Installed decodex -> ${TARGET_BIN}"

case ":${PATH}:" in
  *":${TARGET_DIR}:"*) ;;
  *)
    echo "Note: ${TARGET_DIR} is not currently in your PATH."
    echo "Add this to your shell profile (~/.zshrc or ~/.bashrc):"
    echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
    ;;
esac

echo ""
echo "Next steps:"
echo "  1. Verify daemon & schema:  decodex doctor --fix"
echo "  2. List existing projects:  decodex projects"
echo "  3. Optional Agent Skill:    install ${REPO_DIR}/skills/decodex into your agent's skills directory"
