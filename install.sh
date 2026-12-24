#!/usr/bin/env bash
# Boardline installer for Linux distributions.
#
#   ./install.sh                 install from this checkout
#   curl -fsSL <raw-url>/install.sh | BOARDLINE_REPO_URL=<repo-url> bash
#
# Supported package managers: apt (Debian/Ubuntu/Mint/Pop),
# dnf/yum (Fedora/RHEL), pacman (Arch/Manjaro), zypper (openSUSE),
# apk (Alpine), nixos (/etc/NIXOS). Unknown distros are handled on a
# best-effort basis with whichever package manager is found.
set -Eeuo pipefail

INSTALL_DIR="${BOARDLINE_DIR:-$HOME/.local/share/boardline}"
NO_DEPS=0
NO_DESKTOP=0
TOTAL_STEPS=6
STEP=0

# ---------------------------------------------------------------- styling
if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  R=$'\e[0m'; B=$'\e[1m'; D=$'\e[2m'
  CY=$'\e[38;5;51m'; BL=$'\e[38;5;45m'; PU=$'\e[38;5;141m'
  GR=$'\e[38;5;42m'; YE=$'\e[38;5;214m'; RE=$'\e[38;5;196m'; GREY=$'\e[38;5;245m'
else
  R=""; B=""; D=""; CY=""; BL=""; PU=""; GR=""; YE=""; RE=""; GREY=""
fi

banner() {
  mapfile -t lines <<'ART'
   ____     ___       _      ____    ____    _       ___     _   _   _____
  | __ )   / _ \     / \    |  _ \  |  _ \  | |     |_ _|   | \ | | | ____|
  |  _ \  | | | |   / _ \   | |_) | | | | | | |      | |    |  \| | |  _|
  | |_) | | |_| |  / ___ \  |  _ <  | |_| | | |___   | |    | |\  | | |___
  |____/   \___/  /_/   \_\ |_| \_\ |____/  |_____| |___|   |_| \_| |_____|
ART
  local colours=($'\e[38;5;51m' $'\e[38;5;45m' $'\e[38;5;39m' $'\e[38;5;33m' $'\e[38;5;141m')
  printf '\n'
  if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
    for i in "${!lines[@]}"; do
      printf '%s%s%s\n' "${colours[$i]:-}" "${lines[$i]}" "$R"
    done
  else
    printf '%s\n' "${lines[@]}"
  fi
  printf '  %sdesktop chess assistant for Android%s\n' "$GREY" "$R"
  printf '  %s%s%s\n\n' "$D" "───────────────────────────────────────────────────────────────────────" "$R"
}

step() {
  STEP=$((STEP + 1))
  printf '\n%s▸%s %s[%d/%d]%s %s%s%s\n' "$PU" "$R" "$D" "$STEP" "$TOTAL_STEPS" "$R" "$B" "$1" "$R"
}
ok()   { printf '  %s✓%s %s\n' "$GR" "$R" "$1"; }
info() { printf '  %s·%s %s\n' "$GREY" "$R" "$1"; }
warn() { printf '  %s!%s %s\n' "$YE" "$R" "$1"; }
die()  { printf '\n  %s✗ %s%s\n\n' "$RE" "$1" "$R" >&2; exit 1; }

cleanup() {
  [[ -n "${TMP_SRC:-}" && -d "${TMP_SRC:-}" ]] && rm -rf "$TMP_SRC"
  [[ -n "${TMP_DL:-}" ]] && rm -f "$TMP_DL"
}
trap cleanup EXIT

usage() {
  cat <<'EOF'
Usage: install.sh [options]

Options:
  --dir PATH      install directory (default: ~/.local/share/boardline)
  --no-deps       skip system package installation
  --no-desktop    skip the ~/.local/bin launcher and .desktop entry
  -h, --help      show this help

Environment:
  BOARDLINE_DIR       same as --dir
  BOARDLINE_REPO_URL  repository URL (or local directory) used when the
                      script is piped (curl | bash) instead of run from a
                      checkout
  BOARDLINE_SRC       local source checkout to install from
  ANDROID_SERIAL      USB device serial for adb (optional)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) INSTALL_DIR="${2:?--dir needs a path}"; shift 2 ;;
    --no-deps) NO_DEPS=1; shift ;;
    --no-desktop) NO_DESKTOP=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown option: $1 (try --help)" ;;
  esac
done

[[ "$INSTALL_DIR" == /* ]] || INSTALL_DIR="$PWD/$INSTALL_DIR"

# ------------------------------------------------------------ distro/deps
PKG=""
DISTRO="unknown"
CORE=()
GUI=()
SCRCPY_URL="https://github.com/Genymobile/scrcpy/releases/download/v5.1/scrcpy-server-v5.1"
SCRCPY_SHA256="7adb82c9634e015df3b34d7eef44a2a0fde4cd2a5d302a886e438e47f15c1739"

detect_distro() {
  if [[ -e /etc/NIXOS ]]; then
    PKG=nix; DISTRO="NixOS"; return
  fi
  if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    DISTRO="${PRETTY_NAME:-${NAME:-${ID:-unknown}}}"
  fi
  case "${ID:-}:${ID_LIKE:-}" in
    *debian*|*ubuntu*) PKG=apt ;;
    *fedora*|*rhel*|*centos*|*rocky*|*almalinux*) PKG=dnf ;;
  esac
  if [[ -z "$PKG" ]]; then
    if command -v apt-get >/dev/null 2>&1; then PKG=apt
    elif command -v dnf >/dev/null 2>&1; then PKG=dnf
    elif command -v yum >/dev/null 2>&1; then PKG=yum
    elif command -v pacman >/dev/null 2>&1; then PKG=pacman
    elif command -v zypper >/dev/null 2>&1; then PKG=zypper
    elif command -v apk >/dev/null 2>&1; then PKG=apk
    fi
  fi
  command -v yum >/dev/null 2>&1 && [[ "$PKG" == dnf ]] && ! command -v dnf >/dev/null 2>&1 && PKG=yum
}

configure_packages() {
  local need_engine="$1"
  case "$PKG" in
    apt)
      CORE=(python3 python3-venv python3-pip adb tmux curl ca-certificates fontconfig fonts-dejavu-core)
      GUI=(libxcb-cursor0 libxkbcommon-x11-0 libegl1 libgl1 libdbus-1-3 libfontconfig1
           libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0
           libxcb-shape0 libxcb-xkb1 libxcb-xinerama0)
      STOCKFISH_PKG=stockfish ;;
    dnf|yum)
      CORE=(python3 python3-pip android-tools tmux curl fontconfig dejavu-sans-fonts)
      GUI=(xcb-util-cursor libxkbcommon-x11 mesa-libEGL mesa-libGL dbus-libs libxcb
           xcb-util-image xcb-util-keysyms xcb-util-renderutil xcb-util-wm)
      STOCKFISH_PKG=stockfish ;;
    pacman)
      CORE=(python python-pip android-tools tmux curl fontconfig ttf-dejavu)
      GUI=(xcb-util-cursor libxkbcommon-x11 libxkbcommon libegl libglvnd dbus libxcb
           xcb-util-image xcb-util-keysyms xcb-util-renderutil xcb-util-wm)
      STOCKFISH_PKG=stockfish ;;
    zypper)
      CORE=(python3 python3-pip python3-venv android-tools tmux curl fontconfig dejavu-fonts)
      GUI=(libxkbcommon-x11-0 libxcb-cursor0 Mesa-libEGL1 libglvnd libdbus-1-3 libxcb1
           xcb-util-image xcb-util-keysyms xcb-util-renderutil xcb-util-wm)
      STOCKFISH_PKG=stockfish ;;
    apk)
      CORE=(python3 py3-pip py3-virtualenv android-tools tmux curl fontconfig font-dejavu)
      GUI=(libxcb xcb-util-cursor xcb-util-image xcb-util-keysyms xcb-util-renderutil
           xcb-util-wm libxkbcommon-x11 mesa-egl dbus-libs py3-pyqt6)
      STOCKFISH_PKG=stockfish ;;
    *) return 1 ;;
  esac
  [[ "$need_engine" == 1 ]] && CORE+=("$STOCKFISH_PKG")
  return 0
}

run_pkg() {
  case "$PKG" in
    apt) $SUDO env DEBIAN_FRONTEND=noninteractive apt-get "$@" </dev/null ;;
    dnf|yum) $SUDO "$PKG" "$@" </dev/null ;;
    pacman) $SUDO pacman "$@" </dev/null ;;
    zypper) $SUDO zypper --non-interactive "$@" </dev/null ;;
    apk) $SUDO apk "$@" </dev/null ;;
  esac
}

install_dependencies() {
  if [[ $NO_DEPS -eq 1 ]]; then
    info "Skipping system packages (--no-deps)"
    return
  fi
  if [[ "$PKG" == nix ]]; then
    local missing=()
    for cmd in adb tmux curl; do
      command -v "$cmd" >/dev/null 2>&1 || missing+=("$cmd")
    done
    if [[ ${#missing[@]} -gt 0 ]]; then
      warn "NixOS: missing ${missing[*]}. Enable them in your configuration or run: nix-shell -p android-tools tmux curl"
    else
      ok "NixOS: adb, tmux, curl present (python runtime comes from runtime.nix)"
    fi
    return
  fi
  [[ -n "$PKG" ]] || die "No supported package manager found (apt, dnf, yum, pacman, zypper, apk, nix)."
  if [[ $EUID -ne 0 ]]; then
    command -v sudo >/dev/null 2>&1 || die "sudo is required to install system packages (or pass --no-deps)."
    SUDO="sudo"
  else
    SUDO=""
  fi
  case "$PKG" in
    apt) run_pkg update -qq; run_pkg install -y -qq "${CORE[@]}" ;;
    dnf|yum) run_pkg install -y -q "${CORE[@]}" ;;
    pacman) run_pkg -Sy --noconfirm --needed "${CORE[@]}" ;;
    zypper) run_pkg install "${CORE[@]}" ;;
    apk) run_pkg add --no-cache "${CORE[@]}" ;;
  esac || die "Package installation failed. Install the packages manually or rerun with --no-deps."
  ok "Core packages installed (${CORE[*]})"
  if [[ ${#GUI[@]} -gt 0 ]]; then
    case "$PKG" in
      apt) run_pkg install -y -qq "${GUI[@]}" >/dev/null 2>&1 || \
           { run_pkg update -qq >/dev/null 2>&1; run_pkg install -y -qq "${GUI[@]}" >/dev/null 2>&1; } || \
           warn "Some Qt/xcb libraries were unavailable; the viewer may need manual packages: ${GUI[*]}" ;;
      dnf|yum) run_pkg install -y -q "${GUI[@]}" >/dev/null 2>&1 || \
           warn "Some Qt/xcb libraries were unavailable; the viewer may need manual packages: ${GUI[*]}" ;;
      pacman) run_pkg -Sy --noconfirm --needed "${GUI[@]}" >/dev/null 2>&1 || \
           warn "Some Qt/xcb libraries were unavailable; the viewer may need manual packages: ${GUI[*]}" ;;
      zypper) run_pkg install "${GUI[@]}" >/dev/null 2>&1 || \
           warn "Some Qt/xcb libraries were unavailable; the viewer may need manual packages: ${GUI[*]}" ;;
      apk) run_pkg add --no-cache "${GUI[@]}" >/dev/null 2>&1 || \
           warn "Some Qt/xcb libraries were unavailable; the viewer may need manual packages: ${GUI[*]}" ;;
    esac
    ok "GUI libraries checked"
  fi
}

resolve_source() {
  local self="${BASH_SOURCE[0]:-}"
  if [[ -n "$self" && -f "$self" ]]; then
    local here; here="$(cd "$(dirname "$self")" && pwd)"
    if [[ -f "$here/bin/boardline-cli" && -f "$here/board.py" ]]; then
      SRC="$here"; SOURCE_KIND="checkout"; return
    fi
  fi
  if [[ -n "${BOARDLINE_SRC:-}" ]]; then
    [[ -f "$BOARDLINE_SRC/board.py" ]] || die "BOARDLINE_SRC does not contain board.py: $BOARDLINE_SRC"
    SRC="$BOARDLINE_SRC"; SOURCE_KIND="dir"; return
  fi
  local url="${BOARDLINE_REPO_URL:-}"
  [[ -n "$url" ]] || die "Not run from a checkout. Set BOARDLINE_REPO_URL to the repository URL (or a local path), e.g. BOARDLINE_REPO_URL=https://github.com/<owner>/boardline bash"
  TMP_SRC="$(mktemp -d)"
  if [[ -d "$url" ]]; then
    cp -a "$url/." "$TMP_SRC/"
    SRC="$TMP_SRC"; SOURCE_KIND="dir"
  elif command -v git >/dev/null 2>&1 && [[ "$url" != *.tar.gz && "$url" != *.tgz ]]; then
    git clone --depth 1 -q "$url" "$TMP_SRC/repo" || die "git clone failed: $url"
    SRC="$TMP_SRC/repo"; SOURCE_KIND="git"
  else
    mkdir -p "$TMP_SRC/repo"
    curl -fsSL --retry 3 "$url" | tar -xz -C "$TMP_SRC/repo" --strip-components=1 || die "download failed: $url"
    SRC="$TMP_SRC/repo"; SOURCE_KIND="tarball"
  fi
}

install_source() {
  if [[ "$SOURCE_KIND" == checkout && "$(cd "$SRC" && pwd)" == "$(cd "$INSTALL_DIR" 2>/dev/null && pwd || echo "$INSTALL_DIR")" ]]; then
    ok "Installing in place at $INSTALL_DIR"
  else
    mkdir -p "$INSTALL_DIR"
    if command -v rsync >/dev/null 2>&1; then
      rsync -a --delete \
        --exclude '.git' --exclude '.venv' --exclude '.runtime' \
        --exclude '__pycache__' --exclude '*.pyc' \
        "$SRC/" "$INSTALL_DIR/"
    else
      cp -a "$SRC/." "$INSTALL_DIR/"
      rm -rf "$INSTALL_DIR/.git" "$INSTALL_DIR/.venv" "$INSTALL_DIR/.runtime"
      find "$INSTALL_DIR" -name '__pycache__' -type d -prune -exec rm -rf {} +
    fi
    ok "Source installed to $INSTALL_DIR"
  fi
  chmod +x "$INSTALL_DIR/bin/boardline-cli" "$INSTALL_DIR/run" "$INSTALL_DIR/install.sh" 2>/dev/null || true
}

setup_runtime() {
  cd "$INSTALL_DIR"
  if [[ -e /etc/NIXOS ]]; then
    command -v nix-build >/dev/null 2>&1 || die "nix-build not found (install Nix or pass --no-deps? NixOS needs nix-build)."
    info "Building Nix runtime (stockfish, PyQt6, scrcpy server)"
    nix-build runtime.nix -o .runtime >/dev/null 2>&1 || \
      nix-build runtime.nix -o .runtime >&2 || die "nix-build runtime.nix failed"
    ok "Nix runtime ready at .runtime"
    return
  fi
  local srv=".runtime/share/scrcpy/scrcpy-server"
  if [[ -f "$srv" ]] && printf '%s  %s\n' "$SCRCPY_SHA256" "$srv" | sha256sum -c --status - 2>/dev/null; then
    ok "scrcpy 5.1 server already present"
    return
  fi
  command -v curl >/dev/null 2>&1 || die "curl is required to download the scrcpy server."
  mkdir -p .runtime/share/scrcpy
  TMP_DL="$(mktemp)"
  info "Downloading scrcpy 5.1 server"
  curl -fL --retry 3 --retry-delay 1 -sS -o "$TMP_DL" "$SCRCPY_URL" || die "Could not download $SCRCPY_URL"
  printf '%s  %s\n' "$SCRCPY_SHA256" "$TMP_DL" | sha256sum -c --status - || die "scrcpy server checksum mismatch"
  mv "$TMP_DL" "$srv"
  TMP_DL=""
  ok "scrcpy 5.1 server verified ($SCRCPY_SHA256)"
}

setup_python() {
  cd "$INSTALL_DIR"
  local py; py="$(command -v python3 || true)"
  [[ -n "$py" ]] || die "python3 not found."
  local use_uv=0
  command -v uv >/dev/null 2>&1 && use_uv=1
  if [[ ! -x .venv/bin/python ]]; then
    if [[ $use_uv -eq 1 ]]; then
      uv venv --python "$py" >/dev/null 2>&1 || die "uv venv failed"
    elif [[ "$PKG" == apk ]]; then
      "$py" -m venv --system-site-packages .venv || die "python3 -m venv failed (install python3-venv/virtualenv)."
    else
      "$py" -m venv .venv || die "python3 -m venv failed (install python3-venv)."
    fi
  fi
  local skip_pyqt=0
  [[ -e /etc/NIXOS ]] && skip_pyqt=1
  if [[ "$PKG" == apk ]] && "$py" -c 'import PyQt6' >/dev/null 2>&1; then skip_pyqt=1; fi
  if [[ $use_uv -eq 1 ]]; then
    uv pip install --python .venv/bin/python -q -r requirements.txt || die "Python dependencies failed to install."
    if [[ $skip_pyqt -eq 0 ]]; then
      uv pip install --python .venv/bin/python -q PyQt6 || die "PyQt6 failed to install."
    fi
  else
    .venv/bin/python -m pip install -q --upgrade pip || die "pip bootstrap failed."
    .venv/bin/python -m pip install -q -r requirements.txt || die "Python dependencies failed to install."
    if [[ $skip_pyqt -eq 0 ]]; then
      .venv/bin/python -m pip install -q PyQt6 || die "PyQt6 failed to install."
    fi
  fi
  touch .venv/.ready
  ok "Python environment ready (.venv, requirements + PyQt6)"
}

install_launcher() {
  if [[ $NO_DESKTOP -eq 1 ]]; then
    info "Skipping launcher and desktop entry (--no-desktop)"
    return
  fi
  local bindir="$HOME/.local/bin"
  local apps="$HOME/.local/share/applications"
  local icons="$HOME/.local/share/icons/hicolor"
  mkdir -p "$bindir" "$apps"
  ln -sfn "$INSTALL_DIR/bin/boardline-cli" "$bindir/boardline"
  local size
  for size in 64 128 256 512; do
    mkdir -p "$icons/${size}x${size}/apps"
    cp -f "$INSTALL_DIR/assets/boardline-$size.png" "$icons/${size}x${size}/apps/boardline.png"
  done
  cat > "$apps/boardline.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Boardline
GenericName=Chess practice client
Comment=Play and coach Chess.com bot games from the desktop via scrcpy
Exec=$INSTALL_DIR/bin/boardline-cli --side auto --time 3
Path=$INSTALL_DIR
Icon=boardline
Terminal=false
Categories=Game;BoardGame;
Keywords=chess;stockfish;boardline;
StartupWMClass=boardline-cli
EOF
  command -v kbuildsycoca6 >/dev/null 2>&1 && kbuildsycoca6 >/dev/null 2>&1 || true
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$apps" >/dev/null 2>&1 || true
  ok "Launcher: $bindir/boardline"
  ok "Desktop entry: $apps/boardline.desktop"
  case ":$PATH:" in
    *":$bindir:"*) ;;
    *) warn "$bindir is not in PATH; run the tool by full path or add it to PATH." ;;
  esac
}

summary() {
  local rule="──────────────────────────────────────────────────────────"
  printf '\n%s╭%s╮%s\n' "$GR" "$rule" "$R"
  printf '%s│%s  %s%sBoardline is installed%s%*s%s│%s\n' "$GR" "$R" "$B" "$CY" "$R" $((58 - 24)) "" "$GR" "$R"
  printf '%s╰%s╯%s\n' "$GR" "$rule" "$R"
  printf '\n'
  printf '  %sLocation%s   %s\n' "$GREY" "$R" "$INSTALL_DIR"
  if [[ $NO_DESKTOP -eq 0 ]]; then
    printf '  %sLauncher%s   %s\n' "$GREY" "$R" "$HOME/.local/bin/boardline"
  fi
  printf '\n'
  printf '  %sTry without a phone%s\n' "$B" "$R"
  printf '    %s\n' "$INSTALL_DIR/bin/boardline-cli --demo"
  printf '  %sRun the test suite%s\n' "$B" "$R"
  printf '    %s/run --test\n' "$INSTALL_DIR"
  printf '  %sPlay on a USB phone%s\n' "$B" "$R"
  printf '    enable USB debugging, open a 2D board, then run %sboardline%s\n' "$CY" "$R"
  printf '    %s(set ANDROID_SERIAL when more than one device is attached)%s\n' "$GREY" "$R"
  printf '\n'
  printf '  %sUninstall:%s rm -rf %s and the launcher/desktop files in %s\n' "$GREY" "$R" "$INSTALL_DIR" "$HOME/.local/share"
  printf '\n'
}

main() {
  banner
  detect_distro
  local need_engine=1
  if [[ -x "$INSTALL_DIR/engines/stockfish19" ]]; then need_engine=0; fi
  local self="${BASH_SOURCE[0]:-}"
  if [[ -n "$self" && -f "$self" ]]; then
    local here; here="$(cd "$(dirname "$self")" && pwd)"
    [[ -x "$here/engines/stockfish19" ]] && need_engine=0
  fi

  step "Detecting system"
  info "Distribution: $DISTRO · package manager: ${PKG:-none}"
  if [[ -n "$PKG" && "$PKG" != nix ]]; then
    configure_packages "$need_engine" || PKG=""
  fi
  if [[ "$need_engine" -eq 1 ]]; then
    info "No bundled Stockfish binary; the distribution stockfish package will be used."
  fi

  step "Installing system packages"
  install_dependencies

  step "Installing Boardline source"
  resolve_source
  install_source

  step "Setting up runtime"
  setup_runtime

  step "Setting up Python environment"
  setup_python

  step "Installing launcher"
  install_launcher

  summary
}

main
