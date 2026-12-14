#!/bin/bash
set -eu
exec bash "$(dirname "$0")/activate.sh" import "${1:?expected run ID}"
