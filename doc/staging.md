# Local Telegram staging bot

The test bot has its own Telegram identity and runtime:

- checkout: `~/pet_projects/ccbot-staging`
- state: `~/.ccbot-staging`
- tmux session: `ccbot-staging`
- launchd label: `com.ccbot.staging`
- Telegram token: a separate BotFather bot
- process home / directory-browser root: `~/.ccbot-staging/workspaces`

Both bots use the same local Codex installation and `~/.codex` profile,
including login, settings, subscription limits and the native sessions directory.
Start new test conversations in the staging workspace. Never resume a production
conversation as a test. Keep bot state, Telegram credentials and tmux separate.

## Bootstrap

```bash
cd ~/pet_projects/ccbot-staging
./scripts/ccbot-staging.sh install
```

Put the staging bot token in `~/.ccbot-staging/.env`, then:

```bash
chmod 600 ~/.ccbot-staging/.env
./scripts/ccbot-staging.sh doctor
./scripts/ccbot-staging.sh start
./scripts/ccbot-staging.sh status
```

For an existing installation, stop staging and remove the old `CODEX_HOME`
and `CCBOT_CODEX_SESSIONS_PATH` overrides from `~/.ccbot-staging/.env`.
Run `./scripts/ccbot-staging.sh configure`, then `doctor` and `start`. The
launcher refreshes the profile paths for new windows on the staging tmux
socket. No second login or credential copy is required.

## Operations

```bash
./scripts/ccbot-staging.sh restart
./scripts/ccbot-staging.sh logs
./scripts/ccbot-staging.sh stop
```

Production `com.ccbot`, `~/.ccbot`, the `ccbot` tmux session, and the primary
checkout are outside this script's targets.

The legacy archive importer requires a separate Codex session store. Do not
use it or resume previously imported snapshots with the shared profile.
