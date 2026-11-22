#!/usr/bin/env bash
# Check the live tunnel ingress from outside: run it from any machine after the public deploy
# starts (docs/deploy.md, step 5).
#
#   scripts/verify_public.sh https://sentrel.<domain> https://mqtt.<domain>
#
# Both the edge and the API answer unpublished paths with 404, so a status alone cannot tell a
# correct ingress from a broken one held up by the API's backstop. Cloudflare's own 404 (the
# catch-all) has no x-request-id and no JSON body; everything the API answers carries
# x-request-id. So an unpublished path must get the edge's 404, and a published one must reach
# the API. The MQTT host must accept a WebSocket upgrade on /mqtt (a 101 from the broker, sent
# over HTTP/1.1 because an upgrade cannot ride HTTP/2) and must never be answered by the API or
# the broker's dashboard. It reads no secret and changes nothing. Exits 1 if any check fails.
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "usage: $0 <https://ui-host> <https://mqtt-host>" >&2
  exit 2
fi
for arg in "$1" "$2"; do
  case $arg in
    http://* | https://*) ;;
    *)
      echo "usage: $0 <https://ui-host> <https://mqtt-host> (not a URL: $arg)" >&2
      exit 2
      ;;
  esac
done
ui=${1%/}
mqtt=${2%/}
failed=0
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# fetch METHOD URL [curl options...]: sets $status, and leaves headers and body in $work.
fetch() {
  local method=$1 url=$2
  shift 2
  : >"$work/body" >"$work/headers" # a failed request must not leave the last answer behind
  status=$(curl -s -X "$method" -o "$work/body" -D "$work/headers" -w '%{http_code}' \
    --max-time 15 "$@" -- "$url") || status=000
}

from_api() { grep -qi '^x-request-id:' "$work/headers"; }

pass() { echo "ok    $1"; }
fail() {
  echo "FAIL  $1"
  failed=1
}

# Published: reaches the API.
fetch GET "$ui/healthz"
if [ "$status" = 200 ] && from_api; then pass "/healthz reaches the API"; else
  fail "/healthz: status $status, from the API: $(from_api && echo yes || echo no)"
fi
# The control for the checks below: what the API's own 404 looks like.
fetch GET "$ui/api/v1/no-such-route"
if [ "$status" = 404 ] && from_api; then pass "/api/v1/no-such-route is the API's own 404"; else
  fail "/api/v1/no-such-route: status $status, from the API: $(from_api && echo yes || echo no)"
fi

# Unpublished: Cloudflare's 404, never the API.
edge_404() {
  local method=$1 path=$2
  fetch "$method" "$ui$path"
  if [ "$status" = 404 ] && ! from_api && ! grep -q '"not_found"' "$work/body"; then
    pass "$method $path gets the edge's 404"
  elif [ "$status" = 404 ]; then
    fail "$method $path reached the API (its 404, not the edge's): the ingress publishes it"
  else
    fail "$method $path: status $status, want the edge's 404"
  fi
}
for path in /internal/broker/authenticate /internal/scheduler/maintenance /blobs/x / \
  /apple /mcpx /mcp/x /healthzz; do
  edge_404 GET "$path"
done
edge_404 POST /internal/broker/authenticate

# A dot-segment walk into /internal: a 404 either way, never served.
fetch GET "$ui/app/../internal/broker/authenticate" --path-as-is
if [ "$status" = 404 ]; then pass "/app/../internal/... is refused"; else
  fail "/app/../internal/...: status $status, want 404"
fi

# The MQTT host: it must accept a WebSocket upgrade on the listener path (a positive signal: an
# unreachable host, an unrouted one with Cloudflare's 404, the API or the dashboard all fail).
# curl waits on an upgraded connection, so its exit code and %{http_code} are not used: the
# answer is read from the saved headers.
: >"$work/body" >"$work/headers"
curl -s --http1.1 -o "$work/body" -D "$work/headers" --max-time 5 \
  -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
  -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -H 'Sec-WebSocket-Protocol: mqtt' \
  -- "$mqtt/mqtt" || true
if from_api; then
  fail "mqtt host /mqtt was answered by the API (x-request-id): the hostname is misrouted"
elif grep -q '^HTTP/[0-9.]* 101' "$work/headers" && grep -qi '^sec-websocket-accept:' "$work/headers"; then
  pass "mqtt host /mqtt accepts the WebSocket upgrade"
else
  fail "mqtt host /mqtt did not accept a WebSocket upgrade (unreachable, unrouted or not the broker)"
fi

# And no EMQX dashboard or API behind it.
for path in / /api/v5/status; do
  fetch GET "$mqtt$path"
  if from_api; then
    fail "mqtt host $path was answered by the API (x-request-id): the hostname is misrouted"
  elif [ "$status" = 000 ]; then
    fail "mqtt host $path is unreachable"
  elif [ "$status" != 200 ] && ! grep -qi 'dashboard' "$work/body"; then
    pass "mqtt host $path is no dashboard (status $status)"
  else
    fail "mqtt host $path answered like the EMQX dashboard (status $status)"
  fi
done

if [ "$failed" -ne 0 ]; then
  echo "Some checks failed: compare the tunnel's routes with deploy/cloudflared/ingress.yml."
  exit 1
fi
echo "All checks passed."
