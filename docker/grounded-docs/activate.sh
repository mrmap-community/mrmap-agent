#!/bin/bash
set -eu
dir=$(cd "$(dirname "$0")" && pwd)
exec python3 -E -s "$dir/lifecycle.py" "$@"
