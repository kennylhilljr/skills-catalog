# skills-catalog MCP server

A FastMCP server that serves the catalog's skills at one tagged release to interactive agents (DESIGN 4.4, SPEC MCP-1). It reads a git tag, never the working tree.

## Run

From the repository root, with [uv](https://docs.astral.sh/uv/):

```sh
uv run --directory server --frozen python -m skills_catalog_mcp --repo ..
```

`--directory server` makes `server/` the working directory, so `--repo ..` names the repository root. Options:

| Option | Default | Meaning |
| --- | --- | --- |
| `--repo PATH` | the parent of `server/` | the catalog git repository |
| `--ref TAG` | the highest `v<digit>...` tag in version order, the same one `tools/install-local` picks; a pre-release such as `v1.0-rc1` ranks below `v1.0`, and git config and tag dates play no part (`tag_sort_key` in `snapshot.py`) | the tag to serve; a branch or a commit sha is refused |
| `--exclude-file PATH` | `~/.config/skills-catalog/exclude.txt` | the local exclusion list (DESIGN 5.1) |
| `--transport stdio` | `stdio` | the transport |
| `--tag-trust reviewed\|any` | `reviewed` for HTTP, `any` for stdio | `reviewed` serves only an annotated tag whose commit is an ancestor of `--main-ref` |
| `--main-ref REF` | `origin/main` | the branch a reviewed tag must be on |

The server exits with status 2 and `error: no catalog tag` when the repository has no tag named `v<digit>...`, and `error: ref is not a tag` when `--ref` names anything but a tag.

### Reviewed tags

The manifest check proves a tag is consistent with its own `catalog.json`, not that anyone reviewed it: a local tag on an unmerged commit passes it. Every commit on `main` passed the `gate` check, so with `--tag-trust reviewed` the server serves a tag only when it is an annotated tag (not a lightweight one) and its commit is an ancestor of `--main-ref` (`git merge-base --is-ancestor`). Otherwise it exits with status 2 and the fixed message `error: tag is not reviewed: it must be an annotated tag on the main branch`, or `error: main ref not found` when the ref does not exist. The check is on by default for `--transport http`, since that serves agents other than the local user; for stdio pass `--tag-trust reviewed` to turn it on. Run `git fetch origin` first so `origin/main` is current. Release tags are cut on `main` with `git tag -a`.

## Client config (stdio)

Claude Code, in `.mcp.json` or with `claude mcp add`:

```json
{
  "mcpServers": {
    "skills-catalog": {
      "command": "uv",
      "args": ["run", "--directory", "<catalog>/server", "--frozen", "python", "-m", "skills_catalog_mcp", "--repo", ".."]
    }
  }
}
```

OpenClaw, under `mcp.servers` in its config (or the same object with `openclaw mcp set skills-catalog '<json>'`):

```json
{
  "mcp": {
    "servers": {
      "skills-catalog": {
        "command": "uv",
        "args": ["run", "--directory", "<catalog>/server", "--frozen", "python", "-m", "skills_catalog_mcp", "--repo", ".."]
      }
    }
  }
}
```

Replace `<catalog>` with the path of your clone.

## HTTP for OpenClaw

With `--transport http` the server speaks streamable HTTP at `http://127.0.0.1:8765/mcp` (SPEC MCP-5). `--host` (default `127.0.0.1`) and `--port` (default `8765`) change the address. Only loopback is accepted: an IPv4 address in `127.0.0.0/8`, `::1`, or the exact name `localhost` (bound as `127.0.0.1`, with no DNS lookup). Every other address or hostname, including `0.0.0.0`, `::` and LAN addresses, is refused: the server prints `error: refusing to bind to a non-loopback address` and exits with status 2 before it reads the tag or opens a socket. The checked address is passed to FastMCP explicitly, so `FASTMCP_HOST` in the environment cannot widen the bind.

```sh
uv run --directory server --frozen python -m skills_catalog_mcp --repo .. --transport http
```

## What is served

At start the server extracts `skills/` and `catalog.json` of the tag with `git archive` into a private temp folder (mode 0700), and removes it on exit. It then serves:

- every skill in the tag's `catalog.json` `skills` array as `skill://<name>/SKILL.md`, and each of its other files as `skill://<name>/<path>`, with the bytes of the tag;
- a `skill://<name>/_manifest` resource per skill, and the Skills extension (`skills/list`), both from FastMCP's `SkillsDirectoryProvider`.

It refuses to start when a folder under `skills/` is not in the manifest, a file's sha256 differs from the manifest, or a served skill folder holds a symlink.

## What is not served

- Held skills: `.held/` (the `sdd-*` mirrors and `zz-canary`) and the manifest's `held` array (SPEC MCP-6, INV-8).
- Anything outside `skills/`: `inventory/`, `freshness/`, `docs/`, `tools/`, the root `README.md` and `catalog.json` itself.
- Skills on the local exclusion list (SPEC CAT-20, INV-7). They are dropped before the provider sees the folder. Reading one gets the same fixed `Resource not found` error as reading a name that does not exist (the server never echoes a requested URI in that error), and the server logs only `skipped N skill(s) from the local exclusion list`, and only when N is not zero. The server keeps FastMCP's logger at INFO or above, because FastMCP logs every requested URI at DEBUG.
- Commits after the tag, and the working tree.

## FastMCP version

The server pins `fastmcp==4.2.10` exactly in `pyproject.toml` and `uv.lock`. It is a stable release, not a pre-release, so `skill_status` returns `fastmcp_prerelease: false` and `notice: null` (SPEC MCP-8).

Upgrade rule (DESIGN 4.4): the pin is always one exact version, never a range. It moves only in its own PR, which changes `pyproject.toml` and `uv.lock` together and re-runs MCP-1 to MCP-7. The upstream watch opens an `upstream-change` issue when a newer FastMCP release appears; a pre-release is taken only if it fixes something the server needs. While the pin is a pre-release, this section carries a sentence stating that the pin is a FastMCP pre-release, and `skill_status` sets `fastmcp_prerelease` and returns the notice `FastMCP <version> is a pre-release; the skills API may change`; the PR that moves back to a stable release removes both.

The skills API used here is `fastmcp.skills.provider.SkillsDirectoryProvider` on the server and `Client.list_skill_resources()` and `Client.read_skill()` in the tests. The tests run with `-W error::DeprecationWarning`, so a deprecated name fails them.

## Tests

```sh
uv run --directory server --frozen python -B -W error::DeprecationWarning -m unittest discover -s tests -t .
```

`tests/fixtures.py` builds throwaway catalog repositories with a tag (`make_catalog_repo`). The tests never touch the network, the home folder or the real exclusion list.
