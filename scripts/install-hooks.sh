#!/bin/sh
# Install the pre-push hook that runs the leak check. Safe to re-run; refuses to replace
# a hook it did not write unless --force is given.
set -eu

MARKER="# sentrel leak-check hook"
force=0
[ "${1:-}" = "--force" ] && force=1

hook=$(git rev-parse --git-path hooks/pre-push)
mkdir -p "$(dirname "$hook")"

if [ -e "$hook" ] && ! grep -q "$MARKER" "$hook" && [ "$force" -ne 1 ]; then
    echo "install-hooks: $hook exists and is not ours; re-run with --force to replace it" >&2
    exit 1
fi

cat >"$hook" <<HOOK
#!/bin/sh
$MARKER
set -eu
cd "\$(git rev-parse --show-toplevel)"
zero=0000000000000000000000000000000000000000
while read -r local_ref local_sha remote_ref remote_sha; do
    [ "\$local_sha" = "\$zero" ] && continue
    python3 scripts/leak_check.py --range "\$remote_sha..\$local_sha"
done
if [ -d ui/dist ]; then
    python3 scripts/leak_check.py --bundle ui/dist
fi
HOOK
chmod +x "$hook"
echo "install-hooks: installed $hook"
