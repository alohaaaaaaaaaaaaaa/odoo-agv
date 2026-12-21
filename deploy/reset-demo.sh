#!/bin/sh
# Only reset a verified demonstration database. Never use this to upgrade a site.
set -eu
cd "$(dirname "$0")"
exec ./install.sh --demo --reset-demo
