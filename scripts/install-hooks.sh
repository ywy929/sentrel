#!/bin/sh
# Install the pre-push hook that runs the leak check. Safe to re-run; refuses to replace a hook
# it did not write unless --force is given (the old hook is kept as pre-push.bak).
set -eu

MARKER="# sentrel leak-check hook"
force=0
case "$#:${1:-}" in
    0:) ;;
    1:--force) force=1 ;;
    *) echo "usage: install-hooks.sh [--force]" >&2; exit 2 ;;
esac

cd "$(git rev-parse --show-toplevel)"
hook=$(git rev-parse --git-path hooks/pre-push)
mkdir -p "$(dirname "$hook")"

if [ -e "$hook" ] && ! grep -q "$MARKER" "$hook"; then
    if [ "$force" -ne 1 ]; then
        echo "install-hooks: $hook exists and is not ours; re-run with --force to replace it" >&2
        exit 1
    fi
    cp "$hook" "$hook.bak"
    echo "install-hooks: kept the old hook as $hook.bak"
fi

cat >"$hook" <<HOOK
#!/bin/sh
$MARKER
set -eu
cd "\$(git rev-parse --show-toplevel)"
if [ ! -f scripts/leak_check.py ]; then
    echo "leak check: scripts/leak_check.py is not in this tree; skipping" >&2
    exit 0
fi
zero=0000000000000000000000000000000000000000
# Each pushed ref is scanned by its own range: the files of the commit being pushed and every
# line each new commit adds, whatever is checked out.
while read -r local_ref local_sha remote_ref remote_sha; do
    [ "\$local_sha" = "\$zero" ] && continue
    python3 scripts/leak_check.py --range "\$remote_sha..\$local_sha"
done
if [ -d ui/dist ]; then
    echo "leak check: also scanning ui/dist as last built; if it is stale, rebuild it (npm --prefix ui run build) or remove it" >&2
    python3 scripts/leak_check.py --bundle ui/dist
fi
HOOK
chmod +x "$hook"
echo "install-hooks: installed $hook"
