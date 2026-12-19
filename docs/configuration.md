# Configuration reference

This page focuses on the env vars that matter in the **current** runtime: the Python bot and the Redis instance that holds everything it keeps between restarts.

## Which env file should you edit?

| Workflow | Recommended file |
| --- | --- |
| Local bot-only development | `.env` (usually copied from `env.example`) |
| Docker dev stack | `.env.development` (copied from `.env.development.example`) |

The bot reads the file named by `CMWGPT_ENV_FILE` if that's set, else `.env.production` if it exists, else `.env`.

## Bot/runtime variables

These are loaded by `src/config.py`, except where a row names another file.

| Variable | Default | Required | Notes |
| --- | --- | --- | --- |
| `DISCORD_BOT_TOKEN` | `test-token-for-ci` | Yes in real use | Discord authentication |
| `GEMINI_API_KEY` | empty | For `hydrogen`/`argon` and image commands | Gemini API (`GeminiService`) chat, video and image requests |
| `ANTHROPIC_API_KEY` | empty | Yes in real use (default model) | Claude API (`AnthropicService`) requests |
| `GEMINI_TIMEOUT_SECONDS` | `120` | No | Client-side request timeout for Gemini calls (read in `src/services/gemini_service.py`) |
| `DEFAULT_MODEL` | `sonnet` | No | Fallback text model (one of the `/model` choices) |
| `MEMORY_MODEL` | `sonnet` | No | Model the nightly user-memory job uses; the job is off when this model's API key is missing |
| `DEFAULT_IMAGE_MODEL` | `gemini-nano-banana-3` | No | Image model for `/draw`, `/edit` and the draw tools when a channel hasn't set one with `/imagemodel` |
| `REPLY_TO_MENTIONS` | `true` | No | Enable mention replies |
| `INCLUDE_NUM_CHATLINES` | `10` | No | Recent-history lines included in context |
| `DISCORD_GUILD_ID` | empty | No | Guild-scoped sync/behavior |
| `DEATH_CHANNEL_ID` | empty | No | Target channel for deathwatch posts |
| `IRC_LOG` | empty | No | Path to the channel's old irssi IRC log; enables the chat models' `search_irc_log`/`read_irc_log_day`/`count_irc_log` tools |
| `IRC_NICKS` | empty | No | irssistats-style nicks file (`canonical regex` per line, first match wins, `<NULL>` drops a nick) that merges aliases in the IRC log tools' nick filters and counts |
| `OLD_QUOTE_BOT` | empty | No | Path to the old IRC quote bot's quotes (one per line); enables the chat models' `old_quotes` tool |
| `GIPHY_API_KEY` | empty | No | A Giphy API key; enables the chat models' `search_gifs` and `post_gif` tools |
| `ALPACA_API_KEY`, `ALPACA_API_SECRET` | empty | No | Keys of an Alpaca **paper** trading account; enable the chat models' `market_data` tool and the paper-trading game (`paper_trade`, `paper_portfolio`). Orders only ever go to Alpaca's paper endpoint |
| `ALPACA_NEXT_API_KEY`, `ALPACA_NEXT_API_SECRET` | empty | No | Keys of another paper account for the game's next season. An admin's `reset_market_game` (or `/resetmarketgame`) with `new_account` checks them, wipes the game and moves the client to them; Redis (`cmwgpt:paper:account`) keeps it there across restarts. Afterwards they can become `ALPACA_API_KEY`/`ALPACA_API_SECRET` |
| `ALLOWED_BOT_IDS` | empty | No | Discord user IDs of other bots, comma- or space-separated, whose mentions are answered like a person's (so they can play the paper-trading game with their own seat). Every other bot is ignored. Their mentions carry a `<bot_player>` note telling the model they are bots here only for the game: trade, show portfolios and prices, answer briefly, no chat. Each allowed bot gets at most 20 answered mentions an hour (`BOT_MENTIONS_PER_HOUR` in `src/bot/client.py`), so two bots can't answer each other forever |
| `PACKAGE_UPDATE_CHECK_HOURS` | `6` | No | How often the bot asks pip whether newer packages are out and restarts to install them; `0` turns it off |
| `QUIET_UPDATES` | `false` | No | Suppresses restart/update announcements |
| `TRANSCRIPT_PROXY` | empty | No | Optional helper for transcript/media/article retrieval |

## Downloader/provider variables

| Variable | Required when | Notes |
| --- | --- | --- |
| `RAPIDAPI_KEY` | Using Twitter/X, Instagram or Reddit enrichment | Required for tweet, Instagram post and Reddit post fetches |
| `GROQ_API_KEY` | Using TikTok/Facebook/Twitter-video transcription | Used for audio transcription |

## Redis

| Variable | Default | Notes |
| --- | --- | --- |
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | Per-user memory and content caches; use `redis://redis:6379/0` in the Docker dev stack. See `docs/redis_setup.md` |

## Tracing (neon)

The bot traces through the Logfire SDK (the OpenTelemetry instrumentation layer), which exports over OTLP to jobe's [neon](https://github.com/jobeus/neon): OTLP into ClickHouse on grizzly, with the UI in panel.jobe.wtf. Nothing goes to Logfire's cloud.

| Variable | Default | Notes |
| --- | --- | --- |
| `OTEL_EXPORTER_OTLP_HEADERS` | empty | `Authorization=nnw_…`: a neon write token for project `cmwgpt`. Set it and the bot sends traces, INFO+ logs and system metrics; leave it empty and nothing is sent |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | set by deployd | Where OTLP goes. On grizzly deployd sets `http://127.0.0.1:4318`, with `OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES` (`service.version` = the release's commit); set it yourself only when running elsewhere |
| `GEMINI_TRACING_STRICT` | `false` | Gemini SDK calls are traced even when the tracing plugin hasn't declared support for the installed `google-genai` (the bot always runs the newest). Set to `true` to trace only declared versions, if a new SDK ever breaks the plugin's hooks |
| `NEON_READ_TOKEN` | empty | A neon read token scoped to the bot's own traces and journal lines (`--project cmwgpt --project journal/cmwgpt`), for the logs tool below |
| `NEON_MCP_URL` | empty | neon's MCP server (`https://neon-edge.jobe.wtf/mcp`). The logs tool needs both this and `NEON_READ_TOKEN`; without them it's off |
| `DISCORD_CHANNEL_ID` | empty | The one channel where mentions get the logs tool below; unset, it's off everywhere |
| `LOGFIRE_ENVIRONMENT` | `development` for `.env.development`, else `production` | The `deployment.environment` on the spans |
| `OTEL_METRICS_EXPORTER` | `otlp` | `none` keeps the system metrics out of neon |
| `LOGFIRE_TOKEN` | empty | Only if Logfire's cloud is ever wanted again: with a Logfire write token the SDK sends there too. Unset on grizzly |

Each mention is one trace: the context building, every Claude/Gemini call (prompt, reply, tool calls, tokens), every tool call, HTTP fetches and Redis commands, with the mention's cost and usage stats on the root span. Slash commands, the nightly memory job, death announcements and delivered reminders get their own traces. Images in prompts and tool results show up as a `[image/png, 412 KB: https://paste.jobe.wtf/abc.png]` note instead of base64: PNGs and JPEGs are uploaded to paste.jobe.wtf (once each; the links are kept in Redis) so the trace links to them. Gemini chat calls don't record their images at all. The 15-second reminder and death-page polls only keep a trace when the poll does something. The code is in `src/telemetry.py`.

The direct Claude models can also read these traces when answering a mention in `DISCORD_CHANNEL_ID`, so you can ask the bot there why it failed or was slow. Only that channel gets it (a thread under it has its own id and doesn't), because the traces hold every channel's conversations. Each mention request includes neon's MCP server through the Claude API's MCP connector: Anthropic connects to it with the read token from the request, and nothing is stored on the Claude side. The server URL carries the mention's `traceparent`, so neon's tool-call spans land in the mention's trace. Only read-only tools are allowed (`query_run`, `query_schema_reference`, `query_find_exceptions_in_file`, `issue_list`, `list_projects`, `search_logs`, `get_trace`, `logs_around`, `llm_usage`, `deploy_history`, `service_status`), and the token limits them to the bot's own traces and journal lines. If neon rejects the token or is down, the request is retried without the logs. Anyone who can post in that channel can ask it about any traced conversation.

## Recommended minimal setups

### Minimal bot-only local setup

Fill at least:

- `DISCORD_BOT_TOKEN`
- `ANTHROPIC_API_KEY`

Add these as needed:

- `GEMINI_API_KEY` for the `hydrogen`/`argon` text models and image commands
- `GROQ_API_KEY` for transcription-heavy sources
- `RAPIDAPI_KEY` for Twitter/X, Instagram and Reddit enrichment
- `REDIS_URL` for per-user memory and persistent caches (the bot runs without Redis, but `/memory` and the nightly job will not work and caches only last until restart)

### Full Docker dev stack

Use `.env.development.example` as the baseline. It already includes:

- bot variables
- the Redis container URL

## Reality checks and gotchas

- `make run` and restart-wrapper workflows can behave differently from `make run-direct`; see `docs/development.md`.
- If `/memory` fails or mentions never include profiles, check `redis-cli ping` and `REDIS_URL` (see `docs/redis_setup.md`).
