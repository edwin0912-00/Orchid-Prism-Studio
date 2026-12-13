# Orchid + Prism

Orchid defines a versioned presentation and action contract for agent-hosted interfaces. Prism applies it to persistent project conversations, native agent-session tracking, bounded tasks, review, and delivery workflows.

[Prism for BB](https://github.com/edwin0912-00/prism-bb) · [Local setup](#run-locally) · [Tests](#checks)

## See it

![Prism monitor with a synthetic 200-lane sample](assets/runtime.png)

*Sample monitor view. The 200 lanes and counts are synthetic; this image is not a live account or workspace.*

![Orchid and Prism contract map with synthetic validation cases](assets/contract-map.png)

*Contract overview generated from the product modules; validation examples use synthetic data.*

![Orchid and Prism contract CLI example](assets/contract-cli-demo.gif)

## Use cases

- Keep project conversation, agent ownership, work streams, review decisions, and delivery context together.
- Inspect source-linked native session activity and distinguish accepted, completed, stale, and unknown outcomes.
- Embed Prism's structured screens and typed actions in compatible MCP Apps hosts.
- Integrate Codex, Claude Code, or Antigravity through the included runtime adapters when those runtimes are installed and explicitly configured.

## Run locally

Requirements: Python 3.11 or newer. The core service and tests use the Python standard library. The MCP host bridge additionally needs the Python `mcp` SDK in the interpreter used by the host.

From this directory, start the foreground local service in one terminal:

```sh
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/orchid-prism"
python3 service.py --state-dir "$STATE_DIR" --prism
```

This creates private state under the selected folder and serves a local Unix socket. With no operator policy, agent dispatch stays disabled. Stop the foreground service with Ctrl-C.

Configure a compatible MCP host to launch the second command from this checkout, using the same state folder:

```sh
PRISM_SERVICE_STATE_DIR="$STATE_DIR" python3 orchid_mcp.py --product prism
```

MCP clients generally expect a command and argument array rather than a shell command; use the absolute path to this checkout's `orchid_mcp.py` and set `PRISM_SERVICE_STATE_DIR` in the host's environment. Then call `prism_catalog` to select a project and `prism_open` to open its local conversation UI. The UI is served only to the local machine by the service.

For the portable foreground CLI, run `python3 prism_cli.py --help`. The macOS packaging tools can stage a user LaunchAgent and URL handler for review; they do not activate a service themselves. Read their `--help` output before using them.

## Checks

Run the offline unit and integration suite from this directory:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -q
```

The suite uses synthetic fixtures and local temporary directories. Browser-driven checks requiring Playwright and checks against real native providers are not part of this package's default offline suite.

A clean-home run discovered 965 tests with six skips and no failures. The optional external GPT CLI tests require a separately installed helper. The run emitted SQLite resource warnings.

## Credits and scope

Credits: Orchid + Prism project contributors. The UI examples in `assets/` come from the Orchid-Prism studio project and depict synthetic contract or monitor data. Product code, native adapters, migrations, tests, and packaging sources are included in this standalone package.

This is local-first software. It does not include credentials, user conversations, production workspaces, provider snapshots, or a ready-to-use dispatch policy. Native provider execution, account access, remote GitHub operations, and host-side embedded UI rendering depend on external runtimes, user configuration, and host support. Offline tests do not establish acceptance against a live agent host.

## Authorship and rights

Original project code by [Edwin Novak](https://github.com/edwin0912-00). Publication grants no additional license to reuse, modify or redistribute this work. Existing licenses, contributor rights and third-party notices remain in effect.
