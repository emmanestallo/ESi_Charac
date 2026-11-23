#!/usr/bin/env bash
# cdl2arcs setup: a private Python with PyQt5. Nothing else on the machine is
# changed (no root, no edits to .bashrc / .cshrc). Run it once per user:
#
#   bash install.sh              install in ~/.cdl2arcs            (about 2 GB)
#   bash install.sh --dir DIR    install in DIR, e.g. a scratch disk when the home quota is small
#   bash install.sh --shared     install inside this tool folder: everyone who can read
#                                the folder can then run the tool without installing
#
# Other options:
#   --installer FILE   use a Miniforge installer you already downloaded (no GitHub access)
#   --force            reinstall even if a working install is found
#   --dry-run          only show what would be done
#
# Afterwards start the tool with ./run_gui.sh or ./run_cli.sh.
# To remove everything again, delete the install folder (rm -rf ~/.cdl2arcs).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="${CDL2ARCS_HOME:-$HOME/.cdl2arcs}"
installer=""; force=0; dry=0
NEED_KB=2500000                              # free space needed during the install

say() { printf '%s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --shared)    root="$here/.cdl2arcs" ;;
    --dir)       [ $# -ge 2 ] || die "--dir needs a folder"; root="$2"; shift ;;
    --installer) [ $# -ge 2 ] || die "--installer needs a file"; installer="$2"; shift ;;
    --force)     force=1 ;;
    --dry-run)   dry=1 ;;
    -h|--help)   sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)           die "unknown option '$1' (see: bash install.sh --help)" ;;
  esac
  shift
done
case "$root" in /*) ;; *) root="$PWD/$root" ;; esac

# EDA setups often export library and Python paths that break conda and Qt:
# every step runs without them.
clean() { env -u LD_LIBRARY_PATH -u QT_PLUGIN_PATH -u QT_QPA_PLATFORM_PLUGIN_PATH \
              -u PYTHONPATH -u PYTHONHOME "$@"; }
run()   { say "+ $*"; [ "$dry" = 1 ] || "$@"; }

py="$root/env/bin/python"
check() {
  QT_QPA_PLATFORM=offscreen clean "$py" -c '
import sys
from PyQt5 import QtCore, QtWidgets
QtWidgets.QApplication([])
print("Python %s, PyQt %s, Qt %s" % (sys.version.split()[0], QtCore.PYQT_VERSION_STR, QtCore.QT_VERSION_STR))'
}

say "cdl2arcs setup -> $root"
if [ "$force" = 0 ] && [ -x "$py" ] && ver="$(check 2>/dev/null)"; then
  say "Already installed and working ($ver)."
  say "Start the tool with:  $here/run_gui.sh"
  exit 0
fi

# ---- free space ---------------------------------------------------------------
parent="$root"
while [ ! -d "$parent" ]; do parent="$(dirname "$parent")"; done
free_kb="$(df -Pk "$parent" | awk 'NR==2 {print $4}')"
if [ "${free_kb:-0}" -lt "$NEED_KB" ] && [ "$force" = 0 ]; then
  die "only $((free_kb / 1024)) MB free in $parent, about $((NEED_KB / 1024)) MB needed.
       Pick another place:  bash install.sh --dir /some/folder/with/space"
fi
run mkdir -p "$root"

# ---- conda (Miniforge), private to this install ------------------------------------
conda="$root/miniforge3/bin/conda"
if [ ! -x "$conda" ]; then
  if [ -z "$installer" ]; then
    os="$(uname -s)"; arch="$(uname -m)"
    case "$os-$arch" in
      Linux-x86_64|Linux-aarch64|Darwin-arm64|Darwin-x86_64) ;;
      *) die "no Miniforge installer for $os $arch" ;;
    esac
    url="https://github.com/conda-forge/miniforge/releases/latest/download/Miniforge3-$os-$arch.sh"
    installer="$root/miniforge_installer.sh"
    say "Downloading Miniforge (about 100 MB) ..."
    if command -v curl >/dev/null 2>&1; then
      run curl -fL --retry 3 -o "$installer" "$url" || dl_failed=1
    elif command -v wget >/dev/null 2>&1; then
      run wget -O "$installer" "$url" || dl_failed=1
    else
      die "neither curl nor wget found"
    fi
    if [ "${dl_failed:-0}" = 1 ]; then
      rm -f "$installer"
      die "download failed: $url
       Behind a proxy:   export https_proxy=http://your.proxy:port   and run again.
       No GitHub access: download that file on another machine, copy it here, then
                         bash install.sh --installer /path/to/Miniforge3-$os-$arch.sh"
    fi
    downloaded=1
  fi
  [ "$dry" = 1 ] || [ -f "$installer" ] || die "installer not found: $installer"
  say "Installing Miniforge ..."
  run clean bash "$installer" -b -u -p "$root/miniforge3"
  if [ "${downloaded:-0}" = 1 ]; then run rm -f "$installer"; fi
fi

# ---- Python + PyQt5 ----------------------------------------------------------------
if [ -d "$root/env/conda-meta" ]; then        # a previous, broken or forced env
  run rm -rf "$root/env"
fi
say "Installing Python and PyQt5 (downloads about 400 MB, takes a few minutes) ..."
if ! run clean "$conda" create -y -q -p "$root/env" --override-channels -c conda-forge "python=3.11" "pyqt=5"; then
  die "package install failed. It needs access to conda.anaconda.org.
       Behind a proxy:  export https_proxy=http://your.proxy:port   and run again."
fi
run clean "$conda" clean -a -y -q || true      # drop the download cache (frees ~500 MB)

if [ "$dry" = 1 ]; then
  say "Dry run: nothing was installed."
  exit 0
fi
ver="$(check)" || die "PyQt5 does not start with the new install (see the message above)."
# installed somewhere else with --dir: leave a link in the home folder so the
# launchers find it without any setting
if [ "$root" != "$HOME/.cdl2arcs" ] && [ "$root" != "$here/.cdl2arcs" ]; then
  if [ ! -e "$HOME/.cdl2arcs" ] || [ -L "$HOME/.cdl2arcs" ]; then
    ln -sfn "$root" "$HOME/.cdl2arcs"
  else
    say "Note: $HOME/.cdl2arcs already exists. To use this install, set:  export CDL2ARCS_HOME=$root"
  fi
fi
say ""
say "Done: $ver"
say "Start the GUI with:      $here/run_gui.sh"
say "Command line version:    $here/run_cli.sh cell.cdl -o out"
