"""Session lifecycle slash commands: /new, /kill, /stop, /menu, /archive."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ...handlers.archive import (
    DEFAULT_LOOKBACK_SECONDS,
    archive_or_delete_session,
    build_archive_page,
)
from ...handlers.callback_data import (
    CB_CONF_KILL_NO,
    CB_CONF_KILL_YES,
)
from ...handlers.cleanup import teardown_session_runtime
from ...handlers.directory_browser import (
    clear_browse_state,
    leave_instruction_editor,
    remember_picker,
)
from ...session_models import reserve_owner
from ...handlers.menu import build_footer_keyboard
from ...handlers.message_sender import safe_reply
from ...i18n import t
from ...session import Session, session_manager
from ...tmux_manager import tmux_manager
from ...startup_queue import (
    begin_startup_queue,
    bind_startup_queue,
    StartupFlow,
    fail_startup_queue,
    report_failed_startup_entries,
)
from .._common import (
    active_window,
    is_user_allowed,
    resolve_ident,
)

logger = logging.getLogger(__name__)


# --- /new ---


async def new_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/new [name] [path]` — create a new session.

    With no args, opens the directory browser.
    With one arg, treats it as the session name and browses for path.
    With two args, creates the session immediately at the given path.
    """
    user = update.effective_user
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return
    # Open capture before authentication, filesystem and Telegram awaits.
    # Non-blocking voice handlers can otherwise race into the old session.
    clear_browse_state(context.user_data)
    startup_flow = begin_startup_queue(user.id)
    try:
        await _start_new(update, context, startup_flow)
    except Exception:
        if startup_flow.window_id is None and startup_flow.session_id is None:
            await report_failed_startup_entries(
                fail_startup_queue(user.id, flow=startup_flow)
            )
        raise


async def _start_new(
    update: Update, context: ContextTypes.DEFAULT_TYPE, startup_flow: StartupFlow
) -> None:
    user = update.effective_user
    assert user is not None and update.message is not None
    reply_message = update.message

    async def fail() -> None:
        await report_failed_startup_entries(
            fail_startup_queue(user.id, flow=startup_flow)
        )

    args = (update.message.text or "").split(maxsplit=2)
    name_arg = args[1] if len(args) > 1 else ""
    path_arg = args[2] if len(args) > 2 else ""
    node_id = session_manager.get_selected_node_id(user.id)
    enabled_backends = session_manager.get_effective_backends(user.id, node_id)

    if path_arg:
        if node_id != "local":
            await fail()
            await safe_reply(
                update.message,
                "❌ A path cannot be resolved on a remote node from this command. "
                "Use /new and choose the directory on that node.",
            )
            return
        if not enabled_backends:
            await fail()
            await safe_reply(update.message, "❌ No available backend on local node")
            return
        preferred_backend = session_manager.get_default_backend(user.id)
        backend = (
            preferred_backend
            if preferred_backend in enabled_backends
            else enabled_backends[0]
        )
        target_path = str(Path(path_arg).expanduser().resolve())
        if backend == "codex":
            from .auth import ensure_codex_authenticated

            if not await ensure_codex_authenticated(
                context.bot, user.id, backend=backend
            ):
                await fail()
                await safe_reply(
                    update.message,
                    t(user.id, "auth.codex.required"),
                )
                return
        await safe_reply(update.message, f"⏳ Creating session at {target_path}…")
        created_session: Session | None = None
        startup_window_published = asyncio.Event()

        async def _rollback_failed_startup(
            failed_window_id: str, startup_error: BaseException
        ) -> None:
            await startup_window_published.wait()
            if created_session is None:
                return
            if session_manager.get_session(created_session.id) is not created_session:
                return
            if created_session.window_id not in (failed_window_id, ""):
                return
            queued = fail_startup_queue(
                user.id,
                flow=startup_flow,
                window_id=failed_window_id,
            )
            session_manager.cancel_window_startup(failed_window_id)
            provider_session_id = created_session.claude_session_id
            if provider_session_id:
                await session_manager.remove_provider_session_bindings(
                    provider_session_id
                )
            else:
                session_manager.window_states.pop(failed_window_id, None)
                session_manager.window_display_names.pop(failed_window_id, None)
            session_manager.delete_session(created_session.id)
            await report_failed_startup_entries(queued)
            await safe_reply(
                reply_message,
                f"❌ Codex session did not start: {startup_error}",
            )

        if backend == "codex":
            create_result = await tmux_manager.create_window(
                target_path,
                backend=backend,
                on_startup_failure=_rollback_failed_startup,
            )
        else:
            create_result = await tmux_manager.create_window(
                target_path,
                backend=backend,
            )
        success, message, created_wname, created_wid = create_result
        if not success:
            startup_window_published.set()
            await fail()
            await safe_reply(update.message, f"❌ {message}")
            return
        session_manager.mark_window_starting(
            created_wid,
            backend=backend,
            resume=False,
            bot=context.bot,
            user_id=user.id,
        )
        sess = session_manager.create_session(
            name=name_arg or created_wname or "",
            window_id=created_wid,
            workdir=target_path,
            backend=backend,
        )
        created_session = sess
        ws = session_manager.get_window_state(created_wid)
        if ws.session_id:
            session_manager.set_session_claude_id(sess.id, ws.session_id)
        session_manager.set_active_session(user.id, sess.id)
        bind_startup_queue(user.id, created_wid, flow=startup_flow)
        startup_window_published.set()
        await safe_reply(
            update.message,
            f"✅ Session `{sess.name}` ({sess.id}) created at {target_path}",
        )
        return

    # No path → directory browser.
    if name_arg and context.user_data is not None:
        context.user_data["_pending_session_name"] = name_arg
    only_backend = next(iter(enabled_backends), None)
    if only_backend is None:
        await fail()
        await safe_reply(update.message, f"❌ Node {node_id} has no available backend")
        return
    if len(enabled_backends) > 1:
        from ..callbacks.dir_browser import build_backend_picker

        if context.user_data is not None:
            context.user_data["menu_origin"] = "main"
            context.user_data["_new_session_node_id"] = node_id
        sent = await safe_reply(
            update.message,
            t(user.id, "backend.choose"),
            reply_markup=build_backend_picker(user.id, node_id=node_id),
        )
        remember_picker(context.user_data, sent)
        return
    if context.user_data is not None:
        context.user_data["_new_session_backend"] = only_backend
        context.user_data["_new_session_node_id"] = node_id
    from ..callbacks.dir_browser import initialize_directory_browser

    msg_text, keyboard, _subdirs = await initialize_directory_browser(
        context, user.id, node_id=node_id
    )
    if context.user_data is not None:
        context.user_data["menu_origin"] = "main"
    sent = await safe_reply(update.message, msg_text, reply_markup=keyboard)
    remember_picker(context.user_data, sent)


# --- /kill ---


async def archive_session(user_id: int, bot: Bot, sess: Session) -> None:
    """Kill the tmux window if alive and archive the session."""
    was_default_reserve = reserve_owner(sess) == user_id
    await teardown_session_runtime(user_id, sess, bot)
    await archive_or_delete_session(sess, completed=False, archived_manually=True)
    if was_default_reserve:
        from ...default_session import ensure_default_session

        asyncio.create_task(ensure_default_session(bot, user_id))


async def kill_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/kill [<name-or-id>]` — stop and archive after confirmation.

    Without an argument, applies to the user's active session.
    """
    user = update.effective_user
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    args = (update.message.text or "").split(maxsplit=1)
    if len(args) >= 2:
        sess = resolve_ident(args[1].strip())
    else:
        sess = session_manager.get_active_session(user.id)
    if sess is None or sess.state not in ("active", "idle", "lost"):
        await safe_reply(update.message, "❌ Session not found or already archived.")
        return
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t(user.id, "btn.yes_kill"),
                    callback_data=f"{CB_CONF_KILL_YES}{sess.id}"[:64],
                ),
                InlineKeyboardButton(
                    t(user.id, "btn.no"), callback_data=CB_CONF_KILL_NO
                ),
            ]
        ]
    )
    await safe_reply(
        update.message, t(user.id, "conf.kill", name=sess.name), reply_markup=kb
    )


# --- /stop ---


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/stop` — send Escape to the active session's tmux window."""
    user = update.effective_user
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    wid = active_window(user.id)
    if not wid:
        await safe_reply(update.message, "❌ No active session.")
        return
    from ...opencode_tls_retry import tls_retries

    sess = session_manager.find_session_by_window(wid)
    tls_retries.cancel(sess)
    if sess is not None and sess.node_id != "local":
        from ...transfer_runtime import get_node_runtime

        runtime = get_node_runtime(sess.node_id)
        routing_id = sess.worker_session_id or sess.claude_session_id
        if runtime is None or not routing_id:
            await safe_reply(update.message, "❌ Remote session is unavailable.")
            return
        try:
            result = await runtime.send_key(sess.node_id, routing_id, "Escape")
        except Exception:
            logger.exception("Remote stop failed for session %s", sess.id)
            result = {"ok": False}
        await safe_reply(
            update.message,
            "⎋ Sent Escape" if result.get("ok") else "❌ Failed to send Escape",
        )
        return
    w = await tmux_manager.find_window_by_id(wid)
    if not w:
        display = session_manager.get_display_name(wid)
        await safe_reply(update.message, f"❌ Window '{display}' no longer exists.")
        return
    await tmux_manager.send_keys(w.window_id, "\x1b", enter=False)
    await safe_reply(update.message, "⎋ Sent Escape")


# --- /menu ---


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/menu` — global entry point: opens the Menu screen as a fresh message."""
    user = update.effective_user
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return
    from ..callbacks.more_menu import begin_menu_refresh, render_menu_text

    logger.info("menu_requested message_id=%s", update.message.message_id)
    leave_instruction_editor(context.user_data)
    text = render_menu_text(user.id, refreshing=True)
    keyboard = build_footer_keyboard(user.id, screen="more")
    sent = await safe_reply(update.message, text, reply_markup=keyboard)
    if sent:
        logger.info(
            "menu_sent request_message_id=%s menu_message_id=%s",
            update.message.message_id,
            sent.message_id,
        )
    if sent and keyboard is not None:
        session_manager.set_last_switcher_msg(user.id, sent.message_id)
        begin_menu_refresh(sent, user.id)


# --- /archive ---


async def archive_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/archive` — paginated list of archived sessions.

    The archive is one unified 20-day list.
    """
    user = update.effective_user
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    text, keyboard = await build_archive_page(
        page=0,
        lookback_seconds=DEFAULT_LOOKBACK_SECONDS,
        show_all=False,
        user_id=user.id,
    )
    await safe_reply(update.message, text, reply_markup=keyboard)
