#!/bin/sh
# Starts the Workspace add-on with the Node.js that is on this computer. Desktop apps often do not see it by name.
here=$(cd "$(dirname "$0")" && pwd)
for n in "$(command -v node 2>/dev/null)" \
  "$HOME"/.cache/codex-runtimes/*/dependencies/node/bin/node \
  /Applications/ChatGPT.app/Contents/Resources/node /Applications/Codex.app/Contents/Resources/node \
  /Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node /Applications/Codex.app/Contents/Resources/cua_node/bin/node \
  /opt/homebrew/bin/node /usr/local/bin/node "$HOME"/.volta/bin/node "$HOME"/.local/bin/node "$HOME"/.nvm/versions/node/*/bin/node; do
  [ -n "$n" ] && [ -x "$n" ] && "$n" -e 'process.exit(+process.versions.node.split(".")[0]>=18?0:1)' 2>/dev/null && exec "$n" "$here/server/index.js"
done
echo "Workspace needs Node.js 18 or newer and did not find it. Install it from https://nodejs.org, then restart Codex." >&2
exit 1
