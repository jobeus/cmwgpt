# CMWGPT

Mention-first Discord bot with URL-aware prompt enrichment, image generation/editing, and Redis-backed per-user memory.

## Start here

| If you want to... | Read this |
| --- | --- |
| Understand the whole system quickly | `docs/architecture.md` |
| See the current command surface | `docs/commands.md` |
| Configure env vars correctly | `docs/configuration.md` |
| Run the project locally or in Docker | `docs/development.md` |
| Understand the docs set at a glance | `docs/README.md` |

## What lives in this repo

| Area | Purpose |
| --- | --- |
| `src/` | Python Discord bot, services, startup wiring, downloader utilities, memory storage |
| `tests/` | Python unit/integration-style coverage for the bot and utilities |
| `docs/` | Architecture, commands, configuration, development, deployment, and troubleshooting docs |

## What the bot actually does

| Capability | Current behavior |
| --- | --- |
| Chat | Users mention the bot in Discord; there is no current `/chat` command |
| Context building | Recent channel history, reply context, embeds, and attachments are folded into the prompt |
| URL enrichment | The bot can inject transcripts/context from YouTube, TikTok, Twitter/X, Facebook, Instagram, Reddit, and generic articles |
| Tools | The model calls tools itself: draw/edit images, memory, Discord and old IRC log search, viewing posted images, reactions, Giphy GIFs, the old quote bot, reading any URL, watching videos and summarizing YouTube, reminders and time zones, prediction markets, stock and option prices and a paper-trading game on an Alpaca paper account, election results, web search, code execution, Wikipedia pageviews, and a stronger-model advisor (Opus for Sonnet, Sonnet for Haiku) (`docs/architecture.md#claude-api-tools`) |
| Images | `/draw` and `/edit` use Gemini's image models (banana-3, banana-2.1, banana-pro, banana-2-lite) with aspect ratio, size, thinking, search grounding and up to 8 reference images |
| Memory | A nightly job learns short per-user profiles (stored in Redis) and adds them to mentions; `/memory` shows and edits them |
| Observability | Python logging goes to stdout and `logs/`; every answered mention also gets one JSON line in `logs/mentions.jsonl` (its whole text, model, cost, tokens, tools, web searches, time, errors). With a neon write token in `OTEL_EXPORTER_OTLP_HEADERS`, calls are also traced to neon (jobe's self-hosted OTLP backend) through the Logfire SDK; deployd sets the endpoint and service version, and `NEON_READ_TOKEN` + `NEON_MCP_URL` give the bot a tool to read its own traces. There is no request log table or log viewer |

## Choose a workflow

### 1. Local bot development

Use this if you mainly want to work on the Python bot.

```bash
cp env.example .env
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -r test_requirements.txt
.venv/bin/python main.py
```

### 2. Full-stack development with Docker

Use this if you want bot + Redis together.

```bash
cp .env.development.example .env.development
docker compose --env-file .env.development up --build
```

Redis isn't exposed on the host, and the bot listens on no port.

## Current user-facing commands

| Group | Commands |
| --- | --- |
| General | `/help`, `/model`, `/lobotomize`, `/restart`, `/wikicount`, `/cost` |
| Prompting | `/systemprompt set`, `/systemprompt view`, `/systemprompt reset` |
| Images | `/draw`, `/edit`, `/imagemodel` |
| Memory | `/memory show`, `/memory correct`, `/memory clear`, `/fillmemory` |
| Deathwatch | `/death set`, `/death view`, `/death reset`, `/limerick`, `/forcedeath` |

Chat itself remains mention-based.

## Environment essentials

### Bot essentials

| Variable | Required | Why |
| --- | --- | --- |
| `DISCORD_BOT_TOKEN` | Yes | Connects the bot to Discord |
| `GEMINI_API_KEY` | For `hydrogen`/`argon` and image commands | Powers the Gemini chat models, video watching and image generation |
| `ANTHROPIC_API_KEY` | Yes (the default model and the memory job use it) | Powers Claude API completions and their tools |

### Downloader/provider essentials

| Variable | Required when | Why |
| --- | --- | --- |
| `RAPIDAPI_KEY` | Using Twitter/X, Instagram or Reddit enrichment | Fetches tweets, Instagram posts and Reddit posts |
| `GROQ_API_KEY` | Using TikTok/Facebook/Twitter-video transcription | Runs audio transcription |
| `TRANSCRIPT_PROXY` | Optional | Helps when direct transcript/media fetches fail |

### Storage

| Variable | Default | Why |
| --- | --- | --- |
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | Redis for per-user memory and content caches |

Redis holds per-user memory and the content caches; see `docs/redis_setup.md`.

For the full reference, see `docs/configuration.md`.

## Architecture in one paragraph

`main.py` boots `src/startup.py`, which wires services like `StateService`, `QueueService`, `GeminiService`, `AnthropicService`, `DeathService`, `MemoryService`, and `MentionHandler` into `DiscordBotClient`. Mention replies are assembled by `src/bot/handlers/mention.py` (context built via `src/utils/chat_context.py`), enriched through `src/utils/downloader_utils.py`, then routed by `src/services/completion_dispatch.py` to native Gemini or the Claude API for text output. The Claude API models skip that enrichment and call the tools in `src/services/chat_tools.py` instead. Outbound URL fetches go through `src/utils/http_client.py`, which re-checks the SSRF guard on every redirect and caps body size and total time. Redis holds the per-user memory that `MemoryService` learns nightly and adds to mentions, plus the URL content caches.

For diagrams and a deeper walkthrough, see `docs/architecture.md`.

## Testing

| What you want | Command |
| --- | --- |
| Default Python suite | `make test` |
| Verbose Python suite | `make test-verbose` |
| Coverage run | `make test-coverage` |
| Direct pytest | `.venv/bin/python -m pytest` |

More detail: `tests/README.md`.

## Important operational notes

- Prefer `make run-direct` for local bot development.
- `make run` builds (`scripts/release-build.sh`: requirements into `.venv/`) and runs `start.sh`, which loads `.env` and runs the bot.
- On grizzly the bot is deployed by deployd, the server's deploy agent (jobeus/jobepanel, `servers/grizzly/deployd`): pushes to `main` that pass CI are built into a new release under `/srv/apps/cmwgpt` and the bot is restarted onto it; a release that doesn't stay up is switched back. It runs inside tmux under systemd (`tmux-app@cmwgpt`; console `tmux -L cmwgpt a`, logs `journalctl -t cmwgpt -f`). Settings and the files the bot keeps (`.env`, `system_prompt.txt`, `owner_notes.json`, `status_lines.json`, `logs/`, the IRC log) live in `/srv/apps/cmwgpt/shared`. See `docs/auto-update.md`.
- `/restart` saves state and asks deployd for a fresh release of the latest code and packages; the bot keeps running while it builds, then gets the normal shutdown (stop jobs, drain the queue, close clients, close Redis) and comes back on the new release. Without a deploy agent (a local run) it shuts down and exits with code `42`.

## Documentation map

The docs are meant to be read as a small system, not as isolated files:

- `docs/README.md` - docs index
- `docs/architecture.md` - diagrams + component map + request flow
- `docs/commands.md` - current command surface
- `docs/configuration.md` - env vars and defaults
- `docs/development.md` - local and Docker workflows
- `docs/deployment.md` - runtime/deployment notes
- `docs/redis_setup.md` - Redis setup for memory and caches
- `docs/troubleshooting.md` - common failure modes

## License

MIT. See [LICENSE](LICENSE).
