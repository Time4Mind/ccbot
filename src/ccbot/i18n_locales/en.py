"""English source translation table for the Telegram UI."""

from __future__ import annotations

EN: dict[str, str] = {
    "session.exit.notice": "⚠️ Session “{name}” stopped unexpectedly.\nReason: {reason}\nNew requests will not be sent to this session. Open /archive to restore it or create a new session.",
    "session.exit.routing_timeout": "Codex timed out while discovering workspace routing during startup.",
    "session.exit.account_read": "The agent could not read the account during startup.",
    "session.exit.auth": "The agent exited after an authentication error.",
    "session.exit.crash": "The agent terminated with a fatal process error.",
    "session.exit.window_missing": "The session terminal disappeared outside the bot.",
    "session.exit.agent_exited": "The agent process exited and the terminal returned to its shell. The exact cause is unavailable.",
    "usage.daily.title": "🪙 Token usage",
    "usage.daily.date": "Date (MSK)",
    "usage.daily.tokens": "Tokens",
    "usage.daily.today": "today",
    "usage.native.tokens": "Recorded {backend} sessions: {total} tokens (input {incoming}, output {outgoing}).",
    "usage.native.unknown_quota": "Account quotas and reset times are not reported for this connection.",
    "auth.zcode.configure": "Configure model access in the ZCode terminal before starting a session.",
    "auth.zcode.checking": "Checking ZCode connection…",
    "auth.zcode.ready": "✅ ZCode connection verified.",
    "auth.zcode.failed": "❌ ZCode could not complete the connection check. Check model access and provider availability.",
    "auth.zcode.rejected": "🔐 ZCode rejected the configured credentials. Check model access in the ZCode terminal, then use /login to verify the connection.",
    # Voice delivery
    "voice.not_delivered": (
        "🎙 Voice didn't reach the session — it has an open prompt "
        "(permission/question), so the transcribed text can't go in. "
        "Answer the prompt and resend the voice message."
    ),
    "voice.download_failed": (
        "🎙 Voice didn't reach the session: Telegram couldn't provide the "
        "audio file after {attempts} attempts. Please resend the voice message."
    ),
    "voice.transcription_failed": (
        "🎙 The voice message couldn't be recognized and didn't reach the "
        "session. Please send it again."
    ),
    "voice.transcribing": "🎙 Voice message is being transcribed…",
    "voice.downloading": "🎙 Voice message is downloading…",
    "voice.queued_dropped": "Messages sent after it didn't reach the session either.",
    # Footer buttons
    "btn.stop": "⏹ Stop",
    "btn.kill": "✕ Close",
    "btn.menu": "≡ Menu",
    "btn.options": "⋯ Options",
    "btn.term": "🖥 Term",
    "btn.back": "← Back",
    "btn.cancel": "× Cancel",
    "btn.login": "🔐 Log in",
    # Claude re-authentication (/login)
    "auth.codex.expired": "🔐 Sign in to Codex again to continue.",
    "auth.expired": (
        "🔐 *Claude authorization expired*\n\n"
        "Every session on this host will keep failing until the login is "
        "renewed. The bot itself is fine — it can walk you through it.\n\n"
        "Send /login (or tap below): I hand you a link, you approve it in the "
        "browser and send the code back here."
    ),
    "auth.login.starting": "🔐 Starting the login exchange…",
    "auth.login.url": (
        "🔐 *Step 1/2* — open this and approve:\n\n"
        "{url}\n\n"
        "*Step 2/2* — the page shows a code. Send it here as a normal "
        "message. The link is valid for 15 minutes."
    ),
    "auth.login.no_url": (
        "❌ Could not get a login URL from the CLI. Try /login again; if it "
        "keeps failing, run `claude auth login` on the host."
    ),
    "auth.login.ok": (
        "✅ *Logged in.* Authorization renewed until {deadline}.\n\n"
        "Sessions that were failing will work on the next message."
    ),
    "auth.login.failed": "❌ The code was not accepted: {detail}\n\nSend /login to retry.",
    "auth.login.cancelled": "Login cancelled.",
    "auth.codex.device": (
        "🔐 *Codex sign-in*\n\n"
        "1. Open {url}\n"
        "2. Enter this code: `{code}`\n\n"
        "The bot will detect approval automatically; don't send the code here. "
        "The code is valid for about 15 minutes."
    ),
    "auth.codex.no_device_code": (
        "❌ Codex did not provide a device code. Check that a current Codex CLI "
        "is installed and run /login to retry."
    ),
    "auth.codex.ok": (
        "✅ *Codex is authorized.* You can create and resume sessions now."
    ),
    "auth.codex.failed": "❌ Codex sign-in failed: {detail}\n\nSend /login to retry.",
    "auth.codex.waiting": (
        "🔐 Codex is still waiting for browser approval. Use the link and code above."
    ),
    "auth.codex.required": (
        "🔐 Authorize Codex using the link above, then retry creating the session."
    ),
    "auth.codex.check_failed": (
        "❌ Could not check Codex authorization. Verify `codex --version` and "
        "`CODEX_COMMAND`, then send /login."
    ),
    "auth.codex.storage_mismatch": (
        "⚠ Codex found `auth.json`, but its effective credential storage does "
        'not read it. Set `cli_auth_credentials_store = "file"`; the bot '
        "will not replace the existing authorization."
    ),
    "btn.no": "× No",
    "btn.yes_kill": "⚠ Yes, close",
    "btn.yes_delete": "⚠ Yes, delete",
    "btn.yes_clear": "⚠ Yes, clear",
    "btn.refresh": "🔄 Refresh",
    "btn.save": "Saved",
    "btn.cancelled": "Cancelled",
    # Archive buttons
    "btn.restore": "⤴ Restore",
    "btn.restore_with_name": "⤴ Restore {name}",
    "btn.inspect": "🔍 Inspect",
    "btn.open_session": "📜 {name}",
    "btn.delete": "🗑 Delete",
    # More menu
    "mm.sessions": "📋 Sessions",
    "mm.status": "📊 Status",
    "mm.history": "📜 History",
    "mm.shot": "🧑‍💻 Shot",
    "mm.new": "🆕 New",
    "mm.archive": "🗄 Archive",
    "mm.settings": "⚙ Settings",
    "mm.nodes": "🖧 Nodes",
    "mm.transfer": "⇄ Transfer",
    # Menu screen body
    "menu.title": "*Menu*",
    "menu.empty": "*Menu*\n\nNo active session — pick one from the switcher or tap 🆕 New.",
    "menu.active": "*Menu* · active: *{name}*",
    "startup.prompt_not_sent": "❌ Not sent to the session: {prompt}",
    # Settings — top
    "settings.title": "*Settings*",
    "settings.table.section": "Section",
    "settings.table.contents": "Settings",
    "settings.table.setting": "Setting",
    "settings.table.current": "Current value",
    "settings.table.button": "Button",
    "settings.table.show": "Show",
    "settings.table.hint": "_Tap a section to open it._",
    "settings.body": (
        "*Settings*\n\n"
        "Agent: `{agent}`\n"
        "Language: `{language}`\n"
        "Live lag: `{live_lag}s`\n"
        "Voice: `{voice}`\n\n"
        "_Tap a group to change._"
    ),
    # Settings — group labels (in the main grid)
    "settings.group.agent": "Agent",
    "settings.group.default_session": "Reserve session",
    "settings.group.default_directory": "Reserve directory",
    "settings.cat.sessions": "Sessions and backends",
    "settings.cat.sessions.body": "*Sessions and backends*",
    "settings.default_session.body": (
        "*Reserve session*\n\nKeeps one empty session prewarmed in the selected "
        "directory. Its first request immediately starts a replacement."
    ),
    "settings.default_directory.body": "*Reserve session directory*",
    "settings.default_directory.choose": "📁 Choose directory",
    "settings.default_directory.invalid": "⚠ Directory unavailable - reserve not running.",
    "toast.default_directory_required": "Choose the reserve directory first.",
    "toast.last_backend": "The last enabled backend cannot be disabled.",
    "settings.group.language": "Language",
    "settings.group.live_lag": "Live lag",
    "settings.group.voice": "Voice",
    # Settings — group sub-screen descriptions
    "settings.lag.body": (
        "*Live preview lag*\n\n"
        "Coalescing window for live-card edits.\n"
        "Every selected value grows by `1.5/2.5/5x` after "
        "`15/35/65 min` of inactivity."
    ),
    "settings.voice.body": (
        "*Voice transcription*\n\n"
        "Backend used for voice messages.\n"
        "• `auto` — Parakeet (same local model as Bria)\n"
        "• `parakeet` — force Parakeet via NeMo-Speech.cpp\n"
        "• `whisper` — force whisper.cpp\n"
        "• `apple` — force Apple Speech (macOS only)\n"
        "• `off` — drop voice messages"
    ),
    "settings.agent.body": (
        "*Agent*\n\n"
        "✅ enables a backend. The second row selects the default backend for "
        "the reserve. With both enabled, New asks for a backend first."
    ),
    "settings.lang.body": "*Language*\n\nUI language. Switches everything\nbut Claude's own output.",
    # Sessions list — only ``list.empty`` is still used (Menu → Sessions
    # empty-state when there's no active session). ``list.active`` /
    # ``list.lost`` are legacy.
    "list.empty": "No live sessions. Use 🆕 New to create one.",
    # Confirm dialogs
    "conf.kill": (
        "Kill *{name}*?\nTmux window dies, claude session id stored.\n"
        "Restore via the archive list."
    ),
    "conf.delete": (
        "Delete *{name}* from archive?\nState record gone. JSONL kept on disk."
    ),
    "conf.clear": (
        "Clear *{name}*?\nSends Esc then /clear. Session context wiped — "
        "cannot be undone (unlike Kill → Restore)."
    ),
    "conf.killed": "💀 Killed `{name}`",
    "conf.deleted": "🗑 Archive entry deleted.",
    # Directory browser
    "dir.title": "*Select Working Directory*",
    "backend.choose": "*Choose backend*",
    "dir.current": "Current: `{path}`",
    "dir.empty": "_(No subdirectories)_",
    "dir.hint": "Tap a folder to enter, or select current directory",
    "dir.btn.up": "..",
    "dir.btn.select": "Select",
    "dir.btn.create": "Create folder",
    "dir.create.prompt": "{path}\n\nEnter one new folder name without slashes.",
    "dir.create.created": "Folder created.",
    "dir.create.exists": "Folder already exists - opening it.",
    "dir.create.failed": "Could not create folder.",
    # Session picker
    "picker.title": "*Resume Session?*",
    "picker.summary": "page {page}/{pages} — {total} session(s) in this directory.",
    "picker.btn.start_fresh": "🆕 Start fresh",
    "picker.btn.back_to_dirs": "← Back to dirs",
    # Inline toasts
    "toast.no_session": "No active session",
    "toast.stale_card": "This button has expired. Use Stop on the current card.",
    "toast.stale_page": "This button has expired. Use the current card to change pages.",
    "toast.window_gone": "Window gone",
    "toast.esc_sent": "⎋ Esc sent",
    "toast.cleared": "🧹 Context cleared",
    "toast.killed": "Killed",
    "toast.deleted": "Deleted",
    "toast.saved": "Saved",
    "toast.agent_live": (
        "Archive or kill all live sessions before switching the global agent."
    ),
    "toast.restored": "Restored",
    "toast.restoring": "Restoring…",
    "toast.already_gone": "Already gone",
    "toast.nothing_to_kill": "Nothing to kill",
    "toast.term_opened": "🖥 Terminal opened",
    "toast.invalid_page": "Invalid page",
    "toast.session_not_found": "Session not found",
    "toast.restore_failed": "Restore failed: {msg}",
    "toast.screenshot_failed": "Screenshot unavailable: {msg}",
    # Archive screen
    "archive.title": "Archived sessions",
    "archive.empty": "No archived sessions in this window.",
    "archive.page_line": "page {page}/{pages} — {total} total",
    "archive.age.s": "{n}s",
    "archive.age.m": "{n}m",
    "archive.age.h": "{n}h",
    "archive.age.d": "{n}d",
    "archive.column.session": "Session",
    "archive.column.description": "Description",
    "archive.link.yql": "YQL link",
    "archive.link.tracker": "Tracker link",
    "archive.link.github": "GitHub link",
    "archive.link.arcanum": "Arcanum link",
    "archive.link.wiki": "Wiki link",
    "archive.link.generic": "link: {host}",
    # /usage compact display
    "usage.title": "*Claude Code*",
    "usage.title.codex": "*OpenAI Codex*",
    "usage.status_age": "Status · {age}m",
    "usage.column.cli": "CLI",
    "usage.column.5h": "5 hours",
    "usage.column.week": "Week",
    "usage.column.today": "Today",
    "usage.column.reset": "Reset",
    "usage.unavailable": "Live usage unavailable.",
    "usage.auth_required": (
        "Codex authorization is required to load Usage. Complete the sign-in "
        "sent above, then refresh this screen."
    ),
    "usage.5h": "5h",
    "usage.week": "week",
    "usage.week_sonnet": "week (Sonnet)",
    "usage.not_reported": "not reported by Codex",
    "usage.today": "Today",
    "usage.today_left": "another",
    "usage.today_overspent": "over by",
    "usage.used": "Used",
    "usage.reset": "Reset",
    "usage.extra": "Extra",
    "usage.on": "on",
    "usage.off": "off",
    "usage.fetching": "Fetching usage…",
    # Settings group: weekly reset day
    "settings.group.weekly_reset_day": "Weekly reset",
    "settings.weeklyday.body": (
        "*Weekly reset day*\n\n"
        "Day of week the Anthropic weekly window resets.\n"
        "Used to compute the %/day burn rate on the weekly rows."
    ),
    "day.mon": "Mon",
    "day.tue": "Tue",
    "day.wed": "Wed",
    "day.thu": "Thu",
    "day.fri": "Fri",
    "day.sat": "Sat",
    "day.sun": "Sun",
    # Settings group: auto-approve interactive prompts
    "settings.group.auto_approve": "Auto-approve",
    "settings.approve.body": (
        "*Auto-approve*\n\n"
        "Bot's response to Claude Code's interactive Yes/No prompts\n"
        "that --dangerously-skip-permissions doesn't already bypass\n"
        "(e.g. WebFetch per-domain trust):\n"
        "• `off` — surface in chat, you tap manually\n"
        "• `on` — auto-Yes on every prompt"
    ),
    "approve.off": "off",
    "approve.on": "on",
    "settings.group.session_idle_hours": "Auto-archive after",
    "settings.idle_archive.body": (
        "*Session auto-archive*\n\n"
        "Archive a live session after this many hours without activity. "
        "Archived sessions remain available through Menu → Archive and can be restored."
    ),
    "settings.value.hours": "{value}h",
    # Settings group: how many recent end_turn boundaries to seed into a
    # fresh live card from the JSONL transcript.
    "settings.group.card_history": "Card history",
    "settings.cardhist.body": (
        "*Card history*\n\n"
        "How many recent end-of-turn boundaries to load into the live "
        "card on first access (after a bot restart, switcher tap, or "
        "Menu → Sessions).\n\n"
        "Higher = more scrollback in the card, more memory per session."
    ),
    "settings.group.card_page_lines": "Page size",
    "settings.pagesize.body": (
        "*Page size*\n\n"
        "Max lines on one card page. Older events drop to previous "
        "pages (◀); a long final answer is chunked across multiple "
        "pages with smart paragraph / sentence boundaries — no breaks "
        "mid-word. ±5 lines tolerance.\n\n"
        "Smaller = compact phone view. Larger = more context per page "
        "but heavier message edits."
    ),
    "settings.group.spoiler_command_lines": "Command lines",
    "settings.spoiler_command_lines.body": (
        "*Command lines*\n\nMaximum visible command lines in a tool spoiler. "
        "Every line is limited to 100 characters."
    ),
    "settings.group.spoiler_result_lines": "Result lines",
    "settings.spoiler_result_lines.body": (
        "*Result lines*\n\nMaximum visible result lines in a tool spoiler. "
        "Every line is limited to 100 characters."
    ),
    "screens.on": "on",
    "screens.off": "off",
    # Bg notifications (Task #42) — three independent toggles.
    "settings.group.bg_notify_finished": "Bg: task complete",
    "settings.group.bg_notify_error": "Bg: errors",
    "settings.group.bg_notify_needs_action": "Bg: needs action",
    "settings.group.bg_notify_node_status": "Nodes: connection",
    "settings.bg_notify.node_status.body": (
        "*Node status*\n\nNotify when the selected node or a node with an active "
        "session is unavailable for over a minute, and once when it recovers. "
        "Short network interruptions stay quiet."
    ),
    "settings.bg_notify.finished.body": (
        "*Bg session: task complete*\n\n"
        "When a background session reaches end-of-turn, push a quiet "
        "notification ✅ [<name>] task complete so you can switch in."
    ),
    "settings.bg_notify.error.body": (
        "*Bg session: errors*\n\n"
        "Push ❗ [<name>] error once when a background session enters "
        "a blocking error state."
    ),
    "settings.bg_notify.needs_action.body": (
        "*Bg session: needs action*\n\n"
        "Push ❗ [<name>] needs your attention when a background session "
        "waits for input or manual confirmation."
    ),
    "settings.group.haiku_naming": "AI session names",
    "settings.group.archive_ai_description": "AI-description",
    "settings.archive_ai_description.body": (
        "*AI-description*\n\nOn creates one short archive description from the "
        "first two user requests with the cheap model. Off shows those two "
        "requests directly, each prefixed with ·."
    ),
    "settings.haiku.body": (
        "*AI session names*\n\n"
        "When *on*, every new session is renamed after the first user "
        "message ≥20 chars via a one-shot lightweight-model call (Haiku "
        "for Claude, `CODEX_NAMING_MODEL` for Codex) — yields a 1-3 "
        "word kebab-case summary of the session's intent "
        "(``token-budget-alerts``, ``archive-pagination-fix``). "
        "Manually-renamed sessions (``/rename``, ``/new "
        "<name>``) are never overwritten.\n\n"
        "When *off*, sessions keep the directory-basename name forever "
        "(``workdir``, ``workdir-2``, ``ccbot``). Zero token cost."
    ),
    # Settings categories (top-level Settings is now a category selector).
    "settings.cat.card": "🃏 Card / view",
    "settings.cat.notifications": "🔔 Notifications",
    "settings.cat.voice": "🎙 Voice",
    "settings.cat.terminal": "🖥 Local terminal",
    "settings.cat.options": "⋯ Option buttons",
    "settings.cat.preprocessing": "💻 Preprocessing",
    "settings.cat.behavior": "⚙ Behavior & language",
    "settings.cat.card.body": (
        "*Card / view*\n\nLayout, density and refresh of the live session card."
    ),
    "settings.cat.notifications.body": (
        "*Notifications*\n\n"
        "Bg-session pushes (finished / errors / needs-action) and "
        "the weekly-reset day for quota alerts."
    ),
    "settings.cat.voice.body": (
        "*Voice*\n\nSpeech-to-text backend for incoming voice messages."
    ),
    "settings.cat.terminal.body": (
        "*Local terminal*\n\n"
        "Native Terminal / iTerm window attached to each new session."
    ),
    "settings.cat.options.body": "*Option buttons*\n\nChoose which actions appear under Options.",
    "settings.group.option_button_transfer": "Session transfer",
    "settings.option_button_transfer.body": (
        "*Session transfer*\n\nShow the context-transfer button for another node. "
        "It appears only with multiple nodes and while the session is idle."
    ),
    "nodes.title": "*Nodes*",
    "nodes.empty": "No registered nodes.",
    "nodes.table.node": "Node",
    "nodes.table.state": "State",
    "nodes.table.backends": "Backends",
    "nodes.state.pending": "connecting",
    "nodes.state.online": "online",
    "nodes.state.offline": "offline",
    "nodes.state.ready": "ready",
    "nodes.state.disabled": "disabled",
    "nodes.event_stream.unavailable": "event stream unavailable",
    "nodes.backend.ready": "ready",
    "nodes.backend.unavailable": "not ready",
    "nodes.disable": "Disconnect",
    "nodes.enable": "Reconnect",
    "nodes.disable.done": "Node disconnected. Sessions and history were preserved.",
    "nodes.enable.done": "Node is available again.",
    "nodes.delete.confirm": (
        "*Remove node from ccbot?*\n\nNode: *{node}*\n\n"
        "Sessions, transcripts, and archives are preserved."
    ),
    "nodes.delete.done": "Node removed from the ccbot registry.",
    "nodes.delete.not_found": "Node not found or already removed.",
    "nodes.delete.revoke_failed": "Could not revoke node access. Removal was cancelled.",
    "transfer.choose_node": "*Session transfer*\n\nSession: *{session}*\n\nChoose the target node.",
    "transfer.choose_backend": "*Choose a backend*\n\nTarget node: *{node}*",
    "transfer.confirm": (
        "*Confirm transfer*\n\nSession: *{session}*\n"
        "Target node: *{node}*\nBackend: *{backend}*\n\n"
        "Only the session context will be transferred."
    ),
    "transfer.btn.start": "✅ Transfer",
    "transfer.started": "⏳ Transfer started. New requests will be queued until the target session is ready.",
    "transfer.ready": "✅ Target session is ready.",
    "transfer.cancelled": "Transfer cancelled.",
    "transfer.unavailable": "Transfer is currently unavailable.",
    "transfer.target_unavailable": "The target node is unavailable.",
    "transfer.backend_unavailable": "This backend is unavailable on the target node.",
    "transfer.failed": "❌ Session transfer failed: {error}",
    "transfer.unsent": "❌ Request #{number} was not delivered during transfer.",
    "transfer.pending_lost": "Unsent requests: {count}.",
    "transfer.context_limit": (
        "⚠ The target session was created, but the full context did not fit.\n"
        "Reason: {error}\n\nFull context: `{path}`"
    ),
    "settings.cat.preprocessing.body": (
        "*Preprocessing*\n\nConservative request cleanup by one shared Luna before delivery to the pinned session."
    ),
    "settings.group.preprocessing_mode": "Mode",
    "settings.group.preprocessing_instruction": "Instruction",
    "settings.preprocessing_mode.body": (
        "*Preprocessing mode*\n\nOff, voice only, or every text and voice request."
    ),
    "settings.preprocessing_instruction.body": (
        "*Preprocessing instruction*\n\nAn empty value selects the built-in conservative instruction."
    ),
    "preprocessing.mode.off": "Off",
    "preprocessing.mode.voice": "Voice only",
    "preprocessing.mode.all": "All requests",
    "preprocessing.instruction.builtin": "Built-in",
    "preprocessing.instruction.custom": "Custom",
    "preprocessing.instruction.edit": "Edit",
    "preprocessing.instruction.reset": "Restore built-in",
    "preprocessing.instruction.send": "Send the new instruction as one text message.",
    "preprocessing.instruction.invalid": "The instruction must be non-empty and at most 16 KiB.",
    "settings.group.option_button_screenshot": "🧑‍💻 Shot",
    "settings.group.option_button_terminal": "🖥 Terminal",
    "settings.group.option_button_answer_pagination": "📄 Answers",
    "settings.option_button_answer_pagination.body": "*Answers button*\n\nShow the pagination mode switch under Options.",
    "pagination.answers.on": "📄 Answers: on",
    "pagination.answers.off": "📄 Answers: off",
    "settings.option_button_screenshot.body": "*Shot button*\n\nShow Shot under Options.",
    "settings.option_button_terminal.body": "*Terminal button*\n\nShow Terminal under Options when available.",
    "settings.group.screenshot_capture_kib": "Screenshot capture size",
    "settings.screenshot_capture.body": "*Screenshot capture size*\n\nMaximum newest terminal-text suffix used for the image.",
    "settings.group.screenshot_profile": "Screenshot quality",
    "settings.screenshot_profile.body": "*Screenshot quality*\n\nImage scale and color profile.",
    "screenshot.profile.full8": "100%, optimized",
    "screenshot.profile.compact8": "75%, optimized",
    "screenshot.profile.fullcolor": "100%, full palette",
    "settings.cat.behavior.body": (
        "*Behavior & language*\n\n"
        "Global agent; auto-approve prompts; Haiku session names; UI language."
    ),
    # Settings group: pop a native Terminal/iTerm window per new session
    "settings.group.local_terminal": "Local terminal",
    "settings.local.body": (
        "*Local terminal*\n\n"
        "Optional native desktop terminal attached to a session's "
        "tmux window — useful for driving Claude by hand in parallel "
        "with the Telegram UI.\n\n"
        "*off* — never spawn, never offer.\n"
        "*manual* — no auto-spawn; *🖥 Term* appears in the row under "
        "*⋯ Options* whenever the active session has no "
        "terminal attached.\n"
        "*auto* — spawn one on every new session AND show the same "
        "*🖥 Term* button whenever no terminal is attached.\n\n"
        "macOS: Terminal.app or iTerm2 (auto-detected).\n"
        "Linux: pick an emulator below. Tap *Configure via Claude* if "
        "the auto-detected list is wrong for your setup."
    ),
    "settings.local.claude_help": "🪄 Configure via Claude",
    # /help inline mini-doc
    "help.home.body": (
        "*Help*\n\n"
        "ccbot bridges this DM to N parallel Claude Code sessions running "
        "in tmux. Tap a section below for a quick tour."
    ),
    "help.btn.overview": "Overview",
    "help.btn.sessions": "Sessions",
    "help.btn.menu": "Menu",
    "help.btn.commands": "Commands",
    "help.btn.voice": "Voice & files",
    "help.btn.alerts": "Alerts",
    "help.btn.terminal": "Local terminal",
    "help.btn.tips": "Tips",
    "help.body.overview": (
        "*Overview*\n\n"
        "One private DM, many parallel Claude Code sessions. Send any "
        "text — it goes to your *active* session. Each session lives in "
        "its own tmux window with its own claude process; switching the "
        "active session never pauses the others.\n\n"
        "The inline keyboard under the most recent bot message hosts "
        "the session switcher and the ≡ Menu surface."
    ),
    "help.body.sessions": (
        "*Sessions*\n\n"
        "• *Create.* Send any text from an empty DM, or tap ≡ Menu → 🆕 "
        "New, then pick a project directory.\n"
        "• *Switch.* Tap a session button in the inline switcher under "
        "the latest bot message.\n"
        "• *Reply-quote.* Reply to a non-active session's bot message — "
        "your text is routed there for that one message only.\n"
        "• *Close.* The Close button below the card archives the session.\n"
        "• *Idle TTL.* Sessions auto-archive after the selected 6/12/24h without activity.\n"
        "• *Restore.* ≡ Menu → 🗄 Archive → select a session → *⤴ Restore*."
    ),
    "help.body.menu": (
        "*≡ Menu*\n\n"
        "Open via /menu or the ≡ Menu inline button. Items:\n"
        "• 📋 *Sessions* — jump to the active session's live card\n"
        "• 📊 *Status* — Claude Code 5h / weekly / sonnet quotas\n"
        "• 🧑‍💻 *Shot* — terminal snapshot of the active session\n"
        "• 🆕 *New* — create a session from a directory browser\n"
        "• 🗄 *Archive* — restore / inspect / delete archived sessions\n"
        "• ⚙ *Settings* — grouped by Card / Notifications / Voice / "
        "Terminal / Behavior."
    ),
    "help.body.commands": (
        "*Slash commands*\n\n"
        "Bot-side:\n"
        "• `/menu` — open the inline menu\n"
        "• `/help` — this help\n"
        "• `/health` — uptime, queues, latency, counters\n\n"
        "Claude Code passthrough — any other `/cmd` is forwarded:\n"
        "• `/model` `/clear` `/cost` …\n\n"
        "Type a leading `!` to capture local shell output and forward."
    ),
    "help.body.voice": (
        "*Voice & files*\n\n"
        "• *Voice.* Send a voice message — transcribed locally "
        "(whisper.cpp / Apple Speech) and routed to the active session "
        "as if you typed it.\n"
        "• *Photo / document.* Lands in `<workdir>/.ccbot-inbox/` and "
        "Claude is told via the relative path (with your caption prefix "
        "if you attached one). Files auto-clean after 24h; the Telegram "
        "`file_id` is retained for 30d for `/restore-file`."
    ),
    "help.body.alerts": (
        "*Alerts*\n\n"
        "*Quota alerts.* 5h / weekly / weekly-Sonnet quotas are sampled "
        "from the live `/usage` modal every 10 min. Bot pushes when % "
        "crosses 50, 75, or 90.\n\n"
        "*Bg session pushes.* Settings → Notifications has three "
        "toggles (all default on):\n"
        "• ✅ task complete\n"
        "• ❗ error\n"
        "• ❗ needs your attention (interactive prompt)\n"
        "Active session never pushes — it edits its live card instead.\n\n"
        "*Context fill.* The Codex card shows the model, effort, and fill "
        "as ``─── 6-sol high: N% ───``. When the model is unknown, the "
        "label is ``context``. "
        "For Codex it uses exact token usage and model-window values from "
        "the rollout. For Claude it is a JSONL estimate (latest assistant "
        "input + cache reads vs the published model window)."
    ),
    "help.body.terminal": (
        "*Local terminal*\n\n"
        "Settings → Local terminal: when *on*, every new session pops "
        "a native window already attached to its tmux window — drive "
        "the session by hand from the desktop in parallel.\n\n"
        "macOS: Terminal.app / iTerm2 (auto, prefers iTerm tabs).\n"
        "Linux: pick an emulator from the auto-detected list, or use "
        "*Configure via Claude* for unusual setups.\n\n"
        "Direct attach also works any time: `tmux attach -t ccbot`."
    ),
    "help.body.tips": (
        "*Tips*\n\n"
        "• *Auto-approve.* Settings → Auto-approve auto-Yes's "
        "interactive prompts that --dangerously-skip-permissions "
        "doesn't already bypass (e.g. WebFetch domain trust).\n"
        "• *Card edit lag.* Settings → Live lag controls how often the "
        "live session card is re-edited (lower = snappier, higher = "
        "less rate-limit pressure).\n"
        "• *Languages.* Settings → Language: en / ru / zh.\n"
        "• *Outbound proxy.* Set `TG_PROXY_URL` if the host can't reach "
        "api.telegram.org directly.\n"
        "• *Single instance.* Bot holds an exclusive flock on "
        "`$CCBOT_DIR/ccbot.lock`; a second `uv run ccbot` refuses with "
        "an error in stderr instead of fighting for Telegram updates.\n"
        "• *Hook self-heal.* `SessionStart` + `UserPromptSubmit` hooks "
        "both update `session_map.json` — a missed SessionStart is "
        "fixed on the next prompt automatically."
    ),
}

__all__ = ["EN"]
