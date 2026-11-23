#!/usr/bin/env bash
# Start cdl2arcs with the Python that install.sh set up.
#   ./run_gui.sh [netlist] [-t TOP] [-o OUTDIR] [-j CORES]      the GUI
#   ./run_cli.sh  netlist  [options]                            the command line tool
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

mode=gui
if [ "${1:-}" = "--cli" ]; then mode=cli; shift; fi

# the install: $CDL2ARCS_HOME, a shared one inside this folder, or the user's own
py=""
for d in "${CDL2ARCS_HOME:-}" "$here/.cdl2arcs" "$HOME/.cdl2arcs"; do
  if [ -n "$d" ] && [ -x "$d/env/bin/python" ]; then py="$d/env/bin/python"; break; fi
done
if [ -z "$py" ]; then
  echo "cdl2arcs is not set up for you yet. Run this once (about 2 GB, a few minutes):" >&2
  echo "    bash $here/install.sh" >&2
  exit 1
fi

# the multicore copy when it is there (same tool, plus -j)
dir="$here"
[ -f "$here/multicore/cdl2arcs_gui.py" ] && dir="$here/multicore"
if [ "$mode" = gui ]; then script="$dir/cdl2arcs_gui.py"; else script="$dir/cdl2arcs.py"; fi

if [ "$mode" = gui ] && [ "$(uname -s)" = Linux ] && [ -z "${DISPLAY:-}" ] && \
   [ -z "${WAYLAND_DISPLAY:-}" ] && [ -z "${QT_QPA_PLATFORM:-}" ]; then
  echo "No display: the GUI needs a graphical session. Use VNC / NoMachine, or log in" >&2
  echo "with 'ssh -X'. The command line version works without one: $here/run_cli.sh" >&2
  exit 1
fi

# EDA setups export library and Python paths that break Qt ("could not load the
# Qt platform plugin xcb"): run without them.
unset LD_LIBRARY_PATH QT_PLUGIN_PATH QT_QPA_PLATFORM_PLUGIN_PATH PYTHONPATH PYTHONHOME
exec "$py" "$script" "$@"
