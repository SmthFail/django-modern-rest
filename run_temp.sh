#!/bin/bash

set -e

case $1 in
  "rsgi")
    echo "Starting rsgi mode..."
    uv run granian --interface rsgi --host 127.0.0.1 --port 8098 demo_rsgi:rsgi_app
  ;;
  "asgi")
    echo "Starting asgi mode..."
    uv run granian --interface asginl --host 127.0.0.1 --port 8098 demo_rsgi:asgi_app
  ;;
  *)
    echo "Can't recognise mode"
esac
