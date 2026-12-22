# OpenCode config

Shareable OpenCode configuration: global agent rules (`AGENTS.md`), subagent
definitions (`agents/`), slash commands (`commands/`), and the orchestration skill
(`skills/orchestrate/`).

Secrets and machine-local settings (`cli.json`, `service.json`) are intentionally
excluded.

## Install

```sh
git clone https://github.com/<you>/opencode-config ~/.config/opencode-config
cd ~/.config/opencode-config
./install.sh
```

`install.sh` symlinks `AGENTS.md`, `opencode.jsonc`, `agents/`, `commands/`, and
`skills/` into `~/.config/opencode` (override the destination with
`OPENCODE_CONFIG_DIR`). Existing real files are renamed to `*.bak`.

## Sync changes

Edit files under `~/.config/opencode` (they are symlinks into this repo), then:

```sh
cd ~/.config/opencode-config
git add -A && git commit -m "..." && git push
```

## Layout

- `AGENTS.md` - global rules loaded by OpenCode.
- `agents/` - subagent prompts (orchestrator, worker, reviewer, critic, utility, explore).
- `commands/` - slash commands.
- `skills/orchestrate/` - orchestration skill: deterministic pipeline (`pipeline.py`), ordered quest runner (`program.py`), supervisor/watchdog for stalled sessions and scripts, systemd user unit (`systemd/`), role specs, one-shot integration (`integrate.py`) and tests.
- `DECISIONS.md` - accepted architecture decisions.
- `opencode.jsonc` - non-secret OpenCode settings.

## Checks

```sh
cd skills/orchestrate
python3 -m unittest discover -s scripts/tests -q
python3 scripts/validate-models.py --strict
```
