#!/usr/bin/env bash
# Probe a running dmr demo. Usage: ./probe.sh [port]
set -uo pipefail

port="${1:-8098}"
base="http://127.0.0.1:${port}"
fail=0

run() {
  local name="$1" expected="$2"; shift 2
  local out code body
  out=$(mktemp)
  code=$(curl -sS --max-time 10 -o "$out" -w '%{http_code}' "$@" || echo 000)
  body=$(head -c 300 "$out" | tr -d '\n' | cut -c1-300)
  rm -f "$out"
  if [ "$code" = "$expected" ]; then
    printf '%-24s %s  OK\n' "$name" "$code"
  else
    printf '%-24s %s  MISMATCH (expected %s)\n' "$name" "$code" "$expected"
    fail=1
  fi
  printf '    %s\n' "$body"
}

echo "== probing ${base} =="

run "POST valid" 201 \
  -X POST "$base/api/user/" \
  -H 'Content-Type: application/json' \
  --data '{"email":"a@b.co"}'

run "GET post-only" 405 "$base/api/user/"

run "POST broken json" 400 \
  -X POST "$base/api/user/" \
  -H 'Content-Type: application/json' \
  --data '{"email":'

run "POST wrong type" 400 \
  -X POST "$base/api/user/" \
  -H 'Content-Type: application/json' \
  --data '{"email":123}'

run "POST empty object" 400 \
  -X POST "$base/api/user/" \
  -H 'Content-Type: application/json' \
  --data '{}'

run "POST no content-type" 400 \
  -X POST "$base/api/user/" \
  --data '{"email":"a@b.co"}'

run "unknown path" 404 "$base/api/nope/"

run "PUT post-only" 405 \
  -X PUT "$base/api/user/" \
  -H 'Content-Type: application/json' \
  --data '{"email":"a@b.co"}'

run "HEAD post-only" 405 -I "$base/api/user/"

run "POST with cookie" 201 \
  -X POST "$base/api/user/" \
  -H 'Content-Type: application/json' \
  -H 'Cookie: sessionid=abc; other=1' \
  --data '{"email":"a@b.co"}'

run "POST duplicate header" 201 \
  -X POST "$base/api/user/" \
  -H 'Content-Type: application/json' \
  -H 'X-Dup: a' \
  -H 'X-Dup: b' \
  --data '{"email":"a@b.co"}'

run "POST underscore header" 201 \
  -X POST "$base/api/user/" \
  -H 'Content-Type: application/json' \
  -H 'X_Bad: 1' \
  --data '{"email":"a@b.co"}'

echo
if [ "$fail" -eq 0 ]; then echo "all statuses matched"; else echo "MISMATCHES ABOVE"; fi
exit "$fail"
