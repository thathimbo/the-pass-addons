#!/bin/sh
# The Pass inbox: stdin = one JSON note. POSTs it to the n8n inbox (inside Home Assistant only).
# Called by notify.pass_inbox (packages/pass_inbox.yaml). If n8n doesn't take it, the note is
# appended to /config/pass_inbox_unsent.jsonl so nothing is lost, and the exit code is 1.
URL="http://a0d7b954-n8n:5678/webhook/inbox"
T=$(mktemp) || exit 1
cat > "$T"
code=$(curl -s -m 60 -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' --data-binary @"$T" "$URL")
if [ "$code" != "200" ]; then
  { cat "$T"; echo; } >> /config/pass_inbox_unsent.jsonl
  rm -f "$T"
  echo "pass inbox: n8n answered $code; note saved to /config/pass_inbox_unsent.jsonl" >&2
  exit 1
fi
rm -f "$T"
