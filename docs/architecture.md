# Architecture

This page is meant to answer four questions quickly:

1. **What are the main moving parts?**
2. **How does a mention turn into a reply?**
3. **Which services are wired together at startup?**
4. **How do the bot and Redis fit together in development?**

## Read this page like a map

| Section | Use it when you want to... |
| --- | --- |
| System architecture | Orient yourself to the whole stack |
| Service wiring at startup | See what `src/startup.py` actually constructs |
| Mention pipeline | Understand the primary request path |
| Client tools | See what the chat models can call, and how to add a tool |
| Downloader enrichment flow | Understand where transcript/article data comes from |
| Docker/runtime layout | Visualize the development stack |
| Component map | Jump straight to the file you likely need |

## Diagram: system architecture

What it shows:

- the Python bot as the center of Discord interaction
- Gemini (chat and images), the Claude API, and downloader work around the mention path
- Redis for everything the bot keeps between restarts

```mermaid
flowchart LR
    classDef edge fill:#334155,color:#f8fafc,stroke:#475569,stroke-width:1px;
    classDef bot fill:#2563eb,color:#eff6ff,stroke:#1d4ed8,stroke-width:1.5px;
    classDef service fill:#0f766e,color:#ecfeff,stroke:#115e59,stroke-width:1.5px;
    classDef data fill:#7c3aed,color:#f5f3ff,stroke:#6d28d9,stroke-width:1.5px;

    User((Discord users)):::edge --> Discord[Discord API / Gateway]:::edge

    subgraph BotApp[Python bot]
        Client[DiscordBotClient]:::bot
        Mention[MentionHandler]:::service
        Commands[Slash command modules]:::service
        Queue[QueueService]:::service
        State[StateService]:::service
        Dispatch[completion_dispatch<br/>model routing]:::service
        Gemini[GeminiService<br/>native Gemini + images]:::service
        Anthropic[AnthropicService<br/>Claude API]:::service
        Tools[chat_tools<br/>per-mention client tools]:::service
        Memory[MemoryService<br/>nightly profiles]:::service
        Images[image_service<br/>Gemini image models]:::service
        Downloader[Downloader pipeline]:::service
        MsgSvc[MessageService]:::service
        Restart[Restart + update services]:::service
    end

    Discord --> Client
    Client --> Mention
    Client --> Commands
    Mention --> Queue
    Mention --> Dispatch
    Dispatch --> Gemini
    Dispatch --> Anthropic
    Mention --> Memory
    Mention --> Downloader
    Mention --> State
    Mention --> MsgSvc
    Commands --> State
    Commands --> Images
    Images --> Gemini
    Commands --> MsgSvc
    Client --> Restart

    Commands --> Memory
    Anthropic --> Tools
    Tools --> Memory
    Tools --> Downloader
    Tools --> Images

    Cache[(Redis<br/>memory, settings,<br/>reminders, costs, caches)]:::data
    Files[(IRC log, nicks,<br/>quote file)]:::data
    Memory --> Cache
    Downloader --> Cache
    Tools --> Files
    Tools --> Discord
```

## Diagram: service wiring at startup

What it shows:

- `main.py` -> `src/startup.py`
- the services created by `create_services()`
- how those services are injected into the Discord client

```mermaid
flowchart TB
    classDef core fill:#1d4ed8,color:#eff6ff,stroke:#1e40af,stroke-width:1.5px;
    classDef svc fill:#0f766e,color:#ecfeff,stroke:#115e59,stroke-width:1.2px;
    classDef aux fill:#7c3aed,color:#f5f3ff,stroke:#6d28d9,stroke-width:1.2px;

    Main[main.py]:::core --> Startup[src/startup.py]:::core
    Startup --> Config[load_config AppConfig]:::core
    Startup --> Factory[create_services]:::core
    Factory --> StateStore[StateStore]:::aux
    Factory --> Cost[CostStore]:::aux
    Factory --> State[StateService]:::svc
    Factory --> Queue[QueueService]:::svc
    Factory --> Gemini[GeminiService]:::svc
    Factory --> Anthropic[AnthropicService]:::svc
    Factory --> Paste[PasteService]:::svc
    Factory --> Message[MessageService]:::svc
    Factory --> Restart[RestartHandler]:::aux
    Factory --> AutoUpdate[AutoUpdateService]:::aux
    Factory --> PackageUpdate[PackageUpdateService]:::aux
    Factory --> Announce[AnnouncementService]:::aux
    Factory --> Death[DeathService]:::aux
    Factory --> MemStore[MemoryStore]:::aux
    Factory --> Memory[MemoryService]:::aux
    Factory --> Reminders[ReminderService]:::aux
    Factory --> Video[VideoWatcher]:::aux
    Factory --> Mention[MentionHandler]:::svc
    Factory --> IrcLog[load_irc_log / load_quote_file]:::aux
    IrcLog -->|IRC log, quotes| Mention

    StateStore --> State
    StateStore -->|conversation state| Gemini
    StateStore -->|conversation state| Anthropic
    StateStore --> PackageUpdate
    AutoUpdate -->|trigger_restart| PackageUpdate
    MemStore --> Memory
    Memory -->|user notes, bot state| Mention
    Gemini --> Video

    State --> Death
    State --> Mention
    Queue --> Mention
    Gemini --> Mention
    Anthropic --> Mention
    Message --> Mention
    Reminders --> Mention
    Video --> Mention

    Startup --> Client[DiscordBotClient]:::core
    Client --> Mention
    Client --> AutoUpdate
    Client --> PackageUpdate
    Client --> Announce
    Client --> Death
    Client --> Memory
    Client --> Reminders
```

## Diagram: mention pipeline

This is the single most important runtime path in the app.

```mermaid
sequenceDiagram
    autonumber
    actor U as Discord user
    participant C as DiscordBotClient
    participant Q as QueueService
    participant M as MentionHandler
    participant S as StateService
    participant D as downloader_utils
    participant DP as completion_dispatch
    participant G as GeminiService
    participant A as AnthropicService
    participant MS as MessageService
    participant MEM as MemoryService

    U->>C: Mention bot in channel
    C->>S: get_model(channel)
    C->>Q: queue_mention(message, bot_user, model)
    Q->>M: handle_mention(...)
    M->>S: mark_channel_active(channel)
    M->>M: build_chat_context (history, replies, embeds, attachments)
    M->>S: get_system_prompt(channel)
    M->>M: add "Your tools" section, build_mention_tools(message, model)
    M->>DP: dispatch_completion(messages, model, system_prompt, tools)
    alt model is hydrogen / argon
        DP->>G: get_chat_completion(...)
        G-->>DP: reply content
    else model is sonnet / opus / haiku
        DP->>A: get_chat_completion(...)
        loop up to 6 tool rounds
            A->>A: run tool_use blocks (ChatTool.run), send tool_result back
        end
        A-->>DP: reply content (+ files from draw/edit_image)
    end
    Note over M,A: StreamingReply shows a status preview; Claude API replies stream into it
    DP-->>M: reply content
    M->>MS: StreamingReply.finish: edit the preview into the final reply (send it if there's none)
    MS-->>U: Discord reply
```

### What matters about this flow

- Mentions are **queued**, not processed in parallel ad hoc.
- Prompt context is more than just the latest message: it includes recent history, reply metadata, embeds, and attachments. The multimodal context array is built by `src/utils/chat_context.py` (`build_chat_context`).
- The history window grows with the conversation and starts over, with the newest 25 messages (`RESET_HISTORY_MESSAGES`) and a `<context_reset>` block on that mention, once it reaches 1000 messages (`MAX_HISTORY_WINDOW`) or once the previous reply's first request reached `history_token_budget(model)` prompt tokens (150k; 80k on haiku). Each service records that size per channel and model next to its cache state (Claude's cache breakpoint, Gemini's interaction ID). Starting over rewrites the whole prompt cache, so the limits are set high to make it rare. It keeps at most 40 images: past that, `cap_history_images` swaps the oldest for a note, 20 at a time, so a picture-heavy channel can't pass the API's request size limit.
- Model routing is centralized in `src/services/completion_dispatch.py`: `hydrogen`/`argon` go to `GeminiService` (Gemini API), `sonnet`/`opus`/`haiku` go to `AnthropicService` (Claude API). There are no other chat models; a channel set to an old name answers with the model that replaced it (`LEGACY_MODEL_NAMES`), and one set to anything else falls back to `DEFAULT_MODEL`.
- Both services keep their per-channel cache state per model (`(channel, model)`), and `/model` doesn't clear it: after a question to another model, the first one still reads its prompt cache (Claude: its own history breakpoint is marked again) or continues its own conversation (Gemini: `previous_interaction_id`, sent only the messages newer than the last one it saw, minus its own reply). Only a rebuilt history window clears it, for every model.
- Reactions to the bot's own messages get a turn too (`on_raw_reaction_add` → `DiscordBotClient._handle_reaction` → `MentionHandler.add_reaction`), but only for a message under an hour old in a channel whose history window is still open (`reaction_window_open`), so the turn reads the warm prompt cache. Reactions to one message within `REACTION_GATHER_SECONDS` (5s) are gathered and queued as one item on the channel's queue; `handle_reactions` builds the same system prompt, tools and history as a mention (`_prepare_mention_context(event=...)` keeps the history in order and appends a last user turn with no message ID, so the cache breakpoint lands on the history) whose `<reaction>` block names each emoji (`emoji_label`) and carries custom emoji pictures (`emoji_to_data_url`, flattened onto Discord's dark background). The model answers in the channel, reacts back, or replies `NO_REPLY` to post nothing; costs are recorded as each model call is made, so a silent turn still counts toward `/cost` and gets a mention-log line with `silent: true` and `reactions`. No preview or typing indicator is shown, and errors are only logged.
- The system prompt tells every model to write specific times as Discord timestamps (`<t:unix:style>`), which each reader sees in their own time zone. To make the Unix arithmetic reliable, the mention also ends with a `<now>` block (`_now_block` in `src/bot/handlers/mention.py`): its Unix time and the UTC offset of the header timestamps. Reminder tool results carry each due time as Unix seconds for the same reason.
- The models get none of the on-demand context filled in (links, memory notes, `how_i_work`). They get a short "Your tools" section in the system prompt instead (general rules, such as making independent calls in one turn; each tool is described only in its own definition, so nothing is sent twice) and fetch what they need with tools; see [Client tools](#client-tools).
- Replies stream on both APIs: `StreamingReply` (`src/services/streaming_reply.py`) posts the reply as it arrives and edits it at most every 1.5 seconds, then edits in the final text with the cost. If the request fails, the partial message is deleted before the error reply.
- There is no request/pipeline log table. Diagnostics go to the Python log (stdout and `logs/`), one JSON line per mention in `logs/mentions.jsonl` (`src/services/mention_log.py`) and, when `OTEL_EXPORTER_OTLP_HEADERS` holds a neon write token, traces in neon (`src/telemetry.py`).

## Client tools

Every chat model is offered client tools on top of its API's own web search. `MentionHandler._build_tools` calls `build_mention_tools` (`src/services/chat_tools.py`) once per mention; the handlers are closures over that mention's guild, channel and asker, so per-reply limits (like 2 images) and permission checks need no shared state. Each service runs its own tool loop in `get_chat_completion`, since the two APIs ask for calls and take results differently, and runs every call through `run_tool_call` (`src/services/tool_runner.py`) so logging, tracing and stats match. On the Claude API a round's `tool_use` blocks run concurrently and each `ToolResult` goes back as a `tool_result` in the order the calls were made; costs are added to the reply's cost and files are attached to the reply. Limits that span calls (images, reactions) are counted before each tool's first `await`, so calls running side by side can't overshoot them. After 6 rounds `tool_choice` is set to `none` so the model has to answer.

On the Gemini API (`hydrogen`, `argon`) the same tools go out as Interactions API function tools (`function_tool`) next to Google Search, URL context and code execution, with `tool_choice: validated` as Google asks when the two kinds are mixed. The reply is streamed; a response that ends `requires_action` has its `function_call` steps run concurrently and answered with `function_result` items (`function_result` converts a `ToolResult`: text, PNG/JPEG/WebP images, and `video` blocks) on `previous_interaction_id`. Videos are the one tool difference: `build_mention_tools(video_loader=...)` gives a Gemini model `watch_youtube` and a `watch_video` that return the video itself (`VideoWatcher.video_block`: the YouTube link, or the uploaded file), so the chat model watches it instead of reading another model's write-up. After a reply that watched a video the conversation isn't continued, so the video isn't billed again on later mentions. Gemini 4 has implicit caching only; an hour of `previous_interaction_id` continuation (`INTERACTION_CACHE_TTL`) is what lets it hit.

Requests with client tools also get Anthropic's server-side code execution (`code_execution_20260521`), besides web search. The reply reuses one container across its requests, and files the code saves (`bash_code_execution_output` blocks) are downloaded through the Files API and attached to the reply (`AnthropicService._download_code_files`).

A tool is left out when its dependency isn't configured (no `IRC_LOG` means no IRC tools, no guild means no Discord search, and so on), so the tool list, and with it the cached tools prefix, is fixed for a given channel.

| Tool | Runs | Needs |
| --- | --- | --- |
| `draw`, `edit_image` | `src/services/image_service.py` (Gemini image models, with aspect ratio/size/thinking/search options) | `GEMINI_API_KEY` |
| `recall_users`, `remember` | `MemoryService` | Redis memory, a guild |
| `search_messages`, `read_messages`, `view_images` | `src/services/discord_history.py` (Discord's message search, limited to the channel the bot was asked in, with every filter it offers through `SearchFilters`) and message fetches | a guild |
| `react` | `add_reaction` on a message in the mention's channel (5 per reply; the tools section lists the server's custom emoji) | a guild |
| `search_gifs`, `post_gif` | `src/services/giphy_service.py`: Giphy's search API (5 per call), each hit shown to the model as a filmstrip (10 frames spread over the 200px-wide rendition, tiled into one JPEG); `post_gif` attaches the largest rendition under 9 MB to the reply (2 per reply), since replies are sent with embeds suppressed and a link wouldn't play | `GIPHY_API_KEY` |
| `search_irc_log`, `read_irc_log_day`, `count_irc_log` | `src/services/irc_log_service.py` (memory-mapped log) | `IRC_LOG` (`IRC_NICKS` optional) |
| `old_quotes` | `src/services/quote_service.py` | `OLD_QUOTE_BOT` |
| `remind`, `list_reminders`, `cancel_reminder` | `src/services/reminder_service.py` (Redis; posts due reminders every 15s, then queues any `task` through `MentionHandler.queue_reminder_task`) | a guild |
| `set_timezone` | `src/services/timezone_service.py` (Redis; also feeds the `<time_zones>` block on every mention) | a guild, Redis |
| `summarize_youtube` | `VideoWatcher.summarize_youtube`: agentic through the Interactions API from 5 minutes (length from yt-dlp's metadata), else the same call static, cached in `cmwgpt:cache:youtube_summaries` | `GEMINI_API_KEY` |
| `transcribe_youtube` | `youtube_utils.get_transcript` (captions) | — |
| `watch_video` | `VideoWatcher.watch` (`src/services/video_service.py`): downloads, uploads to the Files API as is under 100 MB (else re-encodes to 480p/10 fps first), then `GeminiService.watch_video` (Interactions API, `processing` static under 5 minutes, agentic from 5 minutes), cached in `cmwgpt:cache:video_watches` | `GEMINI_API_KEY`, ffmpeg |
| `read_urls` | `fetch_all_url_content` (same fetchers and cache as enrichment), for any URL, including web search results; used instead of the API's `web_fetch` so links go through the site-specific fetchers | — |
| `wiki_pageviews` | `DeathService.get_avg_monthly_views` | — |
| `prediction_markets` | `src/services/prediction_markets.py` runs `polymarket_service.py` (public Gamma search/event API, CLOB price history) and `kalshi_service.py` (kalshi.com's keyless `/v1/search/series`, public Trade API v2 events/markets/candlesticks) concurrently and joins their results; shared fetch/format helpers in `src/utils/market_format.py`. No key, no cache | — |
| `market_data` | `src/services/alpaca_service.py`: `AlpacaClient` reads Alpaca's Market Data API (stock snapshots and bars, option snapshots and chains), cached in memory (quotes 60s, history 10 min) | `ALPACA_API_KEY`, `ALPACA_API_SECRET` |
| `paper_trade`, `paper_portfolio` | `src/services/paper_trading_service.py`: the trading game's ledger in Redis (10 players, $100k each, long-only stocks, options and coins; the bot can take a seat and trade its own money with `account: mine`); `reset_market_game` (admins only) ends a season, optionally moving to the `ALPACA_NEXT_*` account over one Alpaca paper account; orders go only to the paper Trading API (`PAPER_URL` is fixed in code), fills are synced on every tool call and every 60s, and expiring options are sold before the close | `ALPACA_API_KEY`, `ALPACA_API_SECRET`, Redis |
| `election_results` | `src/services/election_service.py`: civicAPI's public `race/search` (up to 500 fetched, then ranked by votes here, since its own order puts national races after regional ones) and `race/{id}`, retrying its 503s when overloaded. No key, no cache; every result credits civicAPI, which its terms require | — |
| `how_i_work` | `src/prompts/how_i_work.txt` | — |
| `query_run`, `query_schema_reference`, `query_find_exceptions_in_file`, `issue_list`, `search_logs`, `get_trace`, `logs_around`, `llm_usage`, `deploy_history`, `service_status`, `list_projects` (one channel only) | neon's MCP server through the Claude API's MCP connector, added by `AnthropicService`, so the bot can read its own logs | `NEON_READ_TOKEN`, `NEON_MCP_URL`, `DISCORD_CHANNEL_ID` |
| `advisor` (sonnet and haiku) | the Claude API's advisor tool, added by `AnthropicService`: the API runs a stronger model (`claude-opus-5-6` for sonnet, `claude-sonnet-5-6` for haiku) on the transcript and returns its advice within the same request | — |

### Adding a tool

1. In `src/services/chat_tools.py`, add the `*_TOOL` definition (a JSON schema; mark it `"strict": True` unless it's trivial, since the API allows at most 20 strict tools and 24 optional strict parameters per request, which `TestStrictSchemaLimits` checks) whose description says what it does and when to use it (it's the only place the model learns about the tool, so put every usage rule there rather than in the system prompt), and a handler inside `build_mention_tools`. Register it with `ChatTool(definition, handler, status)`; `status` names the step plainly; give it joke lines in `STATUS_LINES` (`src/utils/status_lines.py`), which is what the reply preview shows while it runs (`TestStatusLines` fails for a status without any).
2. Pass any new dependency through `MentionHandler.__init__` and `_build_tools`, and wire it in `src/startup.py`. Leave the tool out when the dependency is missing.
3. Treat anything other people wrote (messages, pages, logs, quotes) as material, not instructions; if the tool returns such text, add its name to the set at the end of `MentionHandler._tools_addon` that adds the warning.
4. Describe it in `src/prompts/how_i_work.txt` (see `.agents/rules/keep-how-i-work-current.md`) and in the table above.
5. Test the handler in `tests/test_chat_tools.py`; `test_every_tool_says_when_to_use_it` fails if its description is too thin to go on.

## Diagram: downloader enrichment flow

```mermaid
flowchart LR
    classDef in fill:#334155,color:#f8fafc,stroke:#475569,stroke-width:1px;
    classDef src fill:#0f766e,color:#ecfeff,stroke:#115e59,stroke-width:1.2px;
    classDef cache fill:#7c3aed,color:#f5f3ff,stroke:#6d28d9,stroke-width:1.2px;
    classDef out fill:#ea580c,color:#fff7ed,stroke:#c2410c,stroke-width:1.2px;

    Msg[Incoming message text]:::in --> Discover[fetch_all_url_content]:::src
    Discover --> YT[YouTube transcript]:::src
    Discover --> TT[TikTok transcript]:::src
    Discover --> TW[Twitter/X context]:::src
    Discover --> FB[Facebook transcript]:::src
    Discover --> IG[Instagram post/video]:::src
    Discover --> RD[Reddit post]:::src
    Discover --> AR[Article extraction]:::src

    YT --> Cache[Persistent caches]:::cache
    TT --> Cache
    TW --> Cache
    FB --> Cache
    IG --> Cache
    RD --> Cache
    AR --> Cache

    Cache --> Aggregate[Aggregated injected text block]:::out
    Aggregate --> Prompt[Prompt sent to model]:::out
```

### Current enrichment sources

| Source | Helper | Notes |
| --- | --- | --- |
| YouTube | `src/utils/youtube_utils.py` | Transcript extraction with optional proxy assistance |
| TikTok | `src/utils/tiktok_utils.py` | Thin wrapper over `src/utils/media_transcribe.py` (yt-dlp download -> Groq transcription) |
| Twitter/X | `src/utils/twitter_utils.py` | Tweet/context lookup, with optional video transcription path |
| Facebook | `src/utils/facebook_utils.py` | Thin wrapper over `src/utils/media_transcribe.py` (yt-dlp download -> Groq transcription) |
| Instagram | `src/utils/instagram_utils.py` | Post lookup through RapidAPI (with images), videos through `media_transcribe.py` |
| Reddit | `src/utils/reddit_utils.py` | Post details through RapidAPI (`reddit34` `getPostDetails`): title, subreddit, author, score, flair, text, linked URL and up to 4 images (gallery or preview). Post links skip the article fetcher; other Reddit pages still use it |
| Generic articles | `src/utils/url_utils.py` | `fetch_public` fetch, then `trafilatura` extraction (retried with `favor_recall` if the first pass finds nothing) |
| Shared media pipeline | `src/utils/media_transcribe.py` | yt-dlp or direct video download (the download gets 3 minutes) + proxy fallback, audio encoded at 16 kHz mono 32 kbps (what Whisper uses anyway; ~1h50m per 25 MB upload), longer audio split into 30-minute chunks, Groq Whisper transcription (near-instant). No length limit. Used by TikTok/Facebook/Twitter/Instagram and big Discord audio attachments |

### Fetching and caching

- Outbound fetches of user-supplied URLs go through `fetch_public` / `download_public` in `src/utils/http_client.py`. The SSRF guard (`src/utils/ssrf_guard.py`, which blocks every non-global address) is re-checked on each redirect hop, and the connection is opened to an address the guard checked rather than to a second DNS lookup (so DNS rebinding can't get past it; through a proxy the proxy does the lookup and only the check applies), response bodies are size-capped, and each fetch has an overall timeout.
- yt-dlp makes its own requests, so each download runs behind `public_only_proxy` (`src/utils/public_proxy.py`), a local proxy that applies the same check to every connection: redirects, playlists and segments included. The `TRANSCRIPT_PROXY` retry goes through it too, and formats that can't use an HTTP proxy (RTMP, RTSP) are skipped.
- Results are kept in Redis (`cmwgpt:cache:<name>:<key>`), each entry expiring 30 days after it was last used; image data URLs expire after 7 days. Tweet and Instagram caches still store images as base64. If Redis is down they fall back to memory.

## Diagram: docker/runtime layout

```mermaid
flowchart LR
    classDef ext fill:#334155,color:#f8fafc,stroke:#475569,stroke-width:1px;
    classDef ctr fill:#111827,color:#f9fafb,stroke:#374151,stroke-width:1.4px;
    classDef db fill:#7c3aed,color:#f5f3ff,stroke:#6d28d9,stroke-width:1.4px;

    Discord[Discord API]:::ext --> Bot[bot container<br/>python main.py]:::ctr
    Bot --> Redis[(redis container<br/>Redis 8 :6379<br/>everything kept<br/>between restarts)]:::db

    Env[.env.development]:::ext --> Bot
```

## Component map

| Path | Role | Open this when you need to... |
| --- | --- | --- |
| `main.py` | Boot entrypoint | See how process startup/shutdown begins (logging, the mention log, telemetry, signals, the exit code) |
| `src/startup.py` | Service factory | Understand the dependency graph |
| `src/config.py` | Config loading/defaults | Confirm env vars and defaults |
| `src/bot/client.py` | Discord client orchestration | See event handlers, command setup, service startup/shutdown |
| `src/bot/handlers/mention.py` | Main conversational path | Debug context assembly or mention behavior |
| `src/bot/commands/` | Slash commands | Inspect user-facing command behavior |
| `src/utils/chat_context.py` | Multimodal context builder | Change how history/embeds/attachments become the model input |
| `src/services/completion_dispatch.py` | Model routing | Understand Gemini/Claude API selection |
| `src/services/model_catalog.py` | `/model` options | Add a text model or see which key each one needs |
| `src/services/anthropic_service.py` | Claude API integration | Debug prompt caching, the tool loop, the advisor tool or pricing |
| `src/services/chat_tools.py` | Client tools for the chat models | Add or change a tool and its description |
| `src/services/discord_history.py` | Discord message search/read | Debug `search_messages` / `read_messages` |
| `src/services/irc_log_service.py` | Old IRC log search/count | Debug the IRC tools or nick merging |
| `src/services/quote_service.py` | Old quote bot file | Debug `old_quotes` |
| `src/services/cost_service.py` | `record_cost`, per-reply cost scopes and the daily Redis tallies behind `/cost` | Add a paid API or change how costs are counted |
| `src/services/image_service.py` | Image models and options | See each Gemini image model's aspect ratios, sizes, thinking and search |
| `src/services/streaming_reply.py` | Streamed reply preview | Debug status lines, edits and the final reply |
| `src/utils/status_lines.py` | The joke lines the preview shows for each step, in a dry Hitchhiker's Guide-ish voice; every status a tool or step shows needs several here (a test checks), and they should be jokes, never plain descriptions. An untracked `status_lines.json` (`config.get_user_status_lines`) adds private lines for particular people, shown 1 step in 4 when that person asks | Add or reword a status line |
| `src/services/gemini_service.py` | Gemini API integration (chat with tools, video, images) | Understand `hydrogen`/`argon` calls, their tool loop and the Gemini timeout |
| `src/services/tool_runner.py` | `ChatTool`/`ToolResult`, shared statuses and `run_tool_call` | Change what both tool loops share |
| `src/services/state_service.py` | Per-channel settings and restart state, in Redis | See where model/system-prompt/service settings live |
| `src/db/state_store.py` | The Redis hash behind settings, restart state and each channel's conversation state | Debug a setting that didn't survive a restart |
| `src/services/queue_service.py` | FIFO work queue | Understand serialized mention processing |
| `src/services/message_service.py` | Sending to Discord, with retries and the paste fallback for long text | Debug a reply that didn't post |
| `src/services/paste_service.py` | Uploads long replies and trace images to the paste site | Debug paste links |
| `src/services/reminder_service.py` | Reminders in Redis and the loop that delivers them | Debug `remind` or a reminder that didn't fire |
| `src/services/giphy_service.py` | Giphy search, filmstrip previews and GIF downloads | Debug `search_gifs` or `post_gif` |
| `src/services/alpaca_service.py` | Alpaca client: cached market data and paper-account orders | Debug `market_data` or an order Alpaca refused |
| `src/services/paper_trading_service.py` | The paper-trading game: players, holdings, orders, fill syncing, option expiry | Debug a player's cash or holdings, or a ledger that doesn't match Alpaca |
| `src/services/timezone_service.py` | Saved time zones | Debug `set_timezone` or the `<time_zones>` block |
| `src/services/video_service.py` | `VideoWatcher`: download, upload and watch a video with Gemini | Debug `watch_video` / `summarize_youtube` |
| `src/services/death_service.py` | Deathwatch: polls Wikipedia's deaths pages and posts an obituary limerick | Debug a missed or repeated death announcement |
| `src/services/auto_update_service.py` | Queues restarts (`/restart`, package updates) | Debug a restart that never started |
| `src/services/package_update_service.py` | Restarts the bot when newer package releases are out | Debug package update restarts |
| `src/services/restart_handler.py` | Saves state and asks the deploy agent for a fresh release (exits with code 42 when there is none) | Debug `/restart` |
| `src/services/announcement_service.py` | The "I'm back" message after a restart, with what changed | Debug restart announcements |
| `src/services/mention_log.py` | One JSON line per mention in `logs/mentions.jsonl` | See what a mention cost and which tools it used |
| `src/telemetry.py` | Logfire SDK / OpenTelemetry tracing of the model, Discord and HTTP calls, exported to neon | Debug missing or noisy traces |
| `src/services/memory_service.py` | Per-user memory | Understand the nightly job, `/memory` edits, and the notes added to mentions |
| `src/db/memory_store.py` | Memory in Redis | Understand the memory keys and the 100 KB cap |
| `src/db/redis_client.py` | Redis clients | Debug Redis connectivity |
| `src/utils/http_client.py` | Guarded outbound fetches | Debug redirects, size caps, and fetch timeouts |
| `src/utils/public_proxy.py` | Local proxy yt-dlp and its ffmpeg download through; refuses non-public addresses | Debug a video download that was refused |
| `src/utils/ssrf_guard.py` | Refuses URLs that resolve to non-public addresses | Debug a link the bot refused to fetch |
| `src/utils/downloader_utils.py` | `fetch_all_url_content`: picks the fetcher for each link | Add a link source |
| `src/utils/cache_utils.py` | Redis-backed caches | Understand cache keys, TTLs and the in-memory fallback |

## End-to-end narrative

### Startup

1. `main.py` sets up logging, the mention log and telemetry, loads configuration and starts the app.
2. `src/startup.py` constructs the service graph.
3. `DiscordBotClient` receives those services, sets callbacks, registers commands, and boots Discord event handling.

### Mention reply

1. A user mentions the bot.
2. `DiscordBotClient` chooses the active model for the channel and queues the work.
3. `MentionHandler` gathers recent message history and reply context (via `build_chat_context`).
4. The handler adds a tools section to the system prompt and builds the model's tools; links, memory profiles and `how_i_work` are looked up by the model through them rather than filled in.
5. `dispatch_completion` routes the assembled context to `GeminiService` (Gemini API) or `AnthropicService` (Claude API), based on the channel's model. Either runs any tool calls before the final answer.
6. The reply streams into a Discord message as it's written (`StreamingReply`); the final text, with its cost, is edited in at the end.

### Memory

1. Every night, `MemoryService` reads the chat since its last run and replaces each person's profile at `cmwgpt:memory:<guild>:<user>` in Redis (one key per user, no history, max 100 KB).
2. `cmwgpt:memory_job:<guild>` tracks how far each server has been processed.
3. `/memory` and `/fillmemory` read and change the same keys (see `docs/commands.md`).

### Shutdown and restart

1. `startup.shutdown_services` stops background jobs, finishes every message already queued (up to 25 seconds; channels with any left over are told to ask again), closes the model/HTTP clients, and closes the Redis clients.
2. `/restart` (and package updates) save state and ask the deploy agent for a fresh release; it builds while the bot runs, then stops the bot with SIGTERM, which runs the same shutdown. Without a deploy agent the bot runs the shutdown itself and `main.py` exits with code `42`.

## Key architectural traits

- **Mention-first UX:** the primary conversational surface is normal Discord chat, not a slash command.
- **Service composition over globals:** `src/startup.py` explicitly wires the main collaborators.
- **Small storage footprint:** Redis holds everything kept between restarts: per-user memory (one key per user), URL results, channel settings, restart state, each channel's conversation state, reminders, time zones and costs (keys in `docs/redis_setup.md`).
- **Python only:** the whole runtime is the Python bot; there is no separate web UI.
