# Flow Agent for Flow Takes

This branch of the existing Flow Agent fork supplies the local server and Chrome extension for [Flow Takes](https://github.com/Veer376/flow-takes). The agent sends generation commands to the local API using your Google Flow account and credits. This independent integration is intended for use where you have permission.

## Install with Flow Takes

Use the [skill installer](https://github.com/Veer376/flow-takes#installation). It pins a specific commit on this branch for each release. Use the path reported by your installer if different.

```sh
SKILL="$HOME/.agents/skills/flow-takes"
python3 "$SKILL/scripts/takes.py" setup
```

1. In Chrome, open `chrome://extensions`, enable Developer mode and load the unpacked extension folder printed by setup.
2. Sign in to Google Flow in one profile, open the intended project and copy its project UUID from the URL. For music, sign in to Flow Music in that profile too.
3. Run `python3 "$SKILL/scripts/takes.py" serve --project-id PROJECT_UUID` with your project ID and keep it running. In another terminal use `python3 "$SKILL/scripts/takes.py" status`.

The managed service uses one loopback listener on port 8001. Generation, uploads, the credit balance, history and downloads require the local server key. Keep the server and all logs private. The automatic setup uses a local key file and never asks for Google credentials in chat. The extension can operate in signed-in Flow and Flow Music tabs. Review [its permissions](flow-extension/manifest.json) before loading it.

## API operations

| Service | Route |
| --- | --- |
| Readiness | `GET /health` |
| Balance and history | `GET /v1/credits`, `GET /v1/history` |
| Upload | `POST /v1/upload` |
| Nano Banana images | `POST /v1/images/generations` |
| Image Extract and SVG | `POST /v1/images/layers`, `POST /v1/images/svg` |
| Video and status | `POST /v1/videos/generations`, `GET /v1/videos/generations/{job_id}` |
| Flow Music | `POST /v1/audio/generations` |

The [API guide](https://github.com/Veer376/flow-takes/blob/main/skills/flow-takes/references/local.md) covers models, reference images, frames, credit approval and recovery. Access and charges depend on the signed-in account. A disconnected or refused request is not a reason to try another account. Check existing work before attempting a new generation.

## Developing the runtime

Use Python 3.10 or later and uv. From the repository root run the isolated test suite and the extension tests.

```sh
(cd flow-agent && uv sync --locked --no-install-project --extra test && uv run --no-sync python -m pytest -q)
node --test flow-extension/tests/*.test.cjs
```

Use the managed launcher to provision a private pairing file in the unpacked extension. The connector and the service verify each other on one local WebSocket before exchanging any session state or accepting work. The connector reports whether your session is ready. The pairing key stays on disk and is independent of the HTTP client key. Do not share the installed extension directory. To further restrict the connection, set `FLOW_EXTENSION_ID` to the ID Chrome displays for the unpacked extension. Stop the service before switching projects.

## MCP setup

Flow Takes uses the local HTTP API directly. The inherited stdio entry point is available to users with the separately installed `flow` command. Start the server first and supply the matching local key to the process through the environment. The managed skill installer does not install a global CLI or configure MCP.

```json
{
  "mcpServers": {
    "flow": {
      "command": "flow",
      "args": ["mcp"]
    }
  }
}
```

## Origin

This branch continues the existing `kodelyx/flow-agent` fork. Repository history preserves upstream authorship. The separate Flow Takes skill license does not relicense this runtime. Use Google Flow and generated media according to Google's applicable terms.
