#!/usr/bin/env bash
# Command line cdl2arcs with the Python that install.sh set up.
#   ./run_cli.sh cell.cdl [-c cfg.json] [-t TOP] [-o OUTDIR] [-j CORES]
exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/run_gui.sh" --cli "$@"
