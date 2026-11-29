# Local binaries

The `local-bin` package stows user-owned helpers under `~/.local/bin/`.

All command entry points in `local-bin/.local/bin/` are executable scripts.

- `difft` wraps difftastic with inline display.
- `browser` opens URLs for commands such as `gh auth login` and can also be called directly. When `~/.opener.sock` is present, it sends HTTP or HTTPS URLs to the forwarded opener service using `socat`; otherwise it uses the available WSL or desktop opener. The `local-bin` bootstrap unit installs `socat`.
- `mwt` manages sparse worktrees from a backend repository's `wt.yaml`; it requires `git` and `yq`.
- `show-keybindings` opens the package keybinding guides in Neovim.
- `skillx` safely reconciles globally installed agent skills with `~/.agents/.skill-lock.json`. It requires Python 3.12 or newer and `npx`; it has no third-party Python runtime dependencies and does not require `jq`.

## skillx

Use `npx skills` for discovery and individual additions, updates, or removals. Use `skillx` to verify and sync the skills declared in a lockfile.

| Command | Purpose |
| --- | --- |
| `skillx check` | Check that declared skills are available from their sources; does not check installed versions or mutate files. |
| `skillx sync` | Validate all declared skills, install or update them, and record managed ownership automatically. |
| `skillx sync --prune` | Sync declared skills and remove managed skills absent from the lockfile. |

The default lockfile is `~/.agents/.skill-lock.json`; override it with `--lockfile` or `LOCKFILE`. Ownership is tracked automatically in `~/.agents/.skillx-managed.json` so `--prune` only removes managed installations and leaves manual or ad-hoc skills untouched.

To retire a managed skill, remove its lockfile entry, preview with `skillx sync --prune --dry-run`, then run `skillx sync --prune`. Direct upstream removal may leave a stale ownership record that `skillx sync --prune` cleans up.

Source checks (and the pre-flight inventory lookup during `--prune`) run concurrently in a bounded thread pool (`max_workers=4`), while live `npx skills` writes run sequentially to avoid lockfile races. Uncertain remote failures and ambiguous ownership block the run before changing any files. Live sync and prune mutations snapshot affected skills and `~/.agents/.skill-lock.json` and attempt rollback if a mutation or ledger update fails.

Place options after the subcommand, for example `skillx sync --prune --dry-run`. Use `--dry-run` to preview changes, `-v` for diagnostics on stderr, and `-vv` for tracebacks. See `skillx <command> --help` for options. Exit codes are `0` for success (including `--dry-run`), `1` for drift or blocked operations, and `2` for usage, configuration, or runtime failures.

See the [command definitions](../local-bin/skillx-cli/src/skillx/main.py) and [ownership rules](../local-bin/skillx-cli/src/skillx/reconcile.py) in the source.

Run its tests from the repository root with `PYTHONPATH=local-bin/skillx-cli/src python3 -m unittest discover -s local-bin/skillx-cli/tests`.
