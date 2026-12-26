"""Named Telegram choices backed by the complete native OpenCode catalogue."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
import secrets
import re
from collections import Counter
from collections.abc import Callable
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .i18n import t
from .opencode_catalogue import ModelChoice, load_catalogue
from .opencode_runtime import (
    COMPOSER_PREFIX,
    composer_identity,
    interactive_panel,
    is_ready,
)
from .session_models import Session
from .terminal_runtime import PaneCaptureError, capture_session_pane, send_session_key
from .tmux_manager import tmux_manager

PREFIX = "oc:pick:"
CANCEL = "oc:cancel:"
PAGE = "oc:page:"
UI_NAME = "OpenCodePicker"
PAGE_SIZE = 40
logger = logging.getLogger(__name__)


@dataclass
class Picker:
    user_id: int
    session_id: str
    window_id: str
    models: tuple[ModelChoice, ...]
    identity: tuple[str, str] | None
    phase: str = "model"
    model: ModelChoice | None = None
    visible_variants: tuple[str, ...] = ()
    token: str = field(default_factory=lambda: secrets.token_hex(6))
    page: int = 0
    busy: bool = False
    created: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def labels(self) -> tuple[str, ...]:
        if self.phase == "variant":
            if self.model:
                return ("Default", *self.model.variants)
            return self.visible_variants
        return tuple(m.label for m in self.models)

    @property
    def prompt(self) -> str:
        title = (
            "Select model"
            if self.phase == "model"
            else f"Select reasoning effort · {self.model.name}"
            if self.model
            else "Select reasoning effort"
        )
        active = " / ".join(self.identity) if self.identity else "—"
        start = self.page * PAGE_SIZE
        pages = (len(self.labels) + PAGE_SIZE - 1) // PAGE_SIZE
        return (
            f"{title}\nCurrent model: {active}\n{len(self.labels)} options · {self.page + 1}/{pages}\n"
            + "\n".join(
                f"{i + 1}. {label[:70]}"
                for i, label in enumerate(self.labels[start : start + PAGE_SIZE], start)
            )
        )


_pickers: dict[tuple[int, str], Picker] = {}
_prepare_locks: dict[tuple[int, str], asyncio.Lock] = {}


def discard(user_id: int, window_id: str) -> None:
    picker = _pickers.get((user_id, window_id))
    if picker and not picker.busy:
        _pickers.pop((user_id, window_id), None)


def switching(sess: Session | None) -> bool:
    return bool(
        sess and any(p.session_id == sess.id and p.busy for p in _pickers.values())
    )


async def prepare_picker(
    user_id: int, sess: Session, content: str, name: str
) -> tuple[str, str]:
    if sess.backend != "opencode" or not (
        name == "OpenCodeVariant"
        or (name == "Settings" and "Select model" in content and "ctrl+a" in content)
    ):
        return content, name
    key = (user_id, sess.window_id)
    async with _prepare_locks.setdefault(key, asyncio.Lock()):
        picker = _pickers.get(key)
        phase = "variant" if name == "OpenCodeVariant" else "model"
        if (
            picker
            and picker.session_id == sess.id
            and time.monotonic() - picker.created < 900
        ):
            if picker.busy or picker.phase == phase:
                return picker.prompt, UI_NAME
        try:
            if (
                picker
                and picker.session_id == sess.id
                and time.monotonic() - picker.created < 900
            ):
                models = picker.models
                pane = await capture_session_pane(sess)
            else:
                started = time.monotonic()
                models, pane = await asyncio.gather(
                    load_catalogue(sess), capture_session_pane(sess)
                )
                loaded = time.monotonic()
                if phase == "model":
                    models = await _available_in_dialog(sess, models, pane)
                logger.info(
                    "picker_ready session=%s phase=%s catalogue_and_pane_ms=%d dialog_ms=%d choices=%d",
                    sess.id,
                    phase,
                    (loaded - started) * 1000,
                    (time.monotonic() - loaded) * 1000,
                    len(models),
                )
            identity = model_identity(pane, models)
            model = next(
                (m for m in models if identity and m.name == identity[0]), None
            )
            visible_variants = ()
            if phase == "variant" and model is None:
                # An OpenCode variant overlay can hide the current model's
                # composer. Offer only modes confirmed in the native dialog.
                known = {
                    "Default",
                    *(variant for item in models for variant in item.variants),
                }
                rows = [line for line in content.splitlines() if line.strip()]
                visible_variants = tuple(
                    dict.fromkeys(
                        label
                        for line in rows[2:]
                        if (label := _choice_from_row(line)) in known
                    )
                )
                if not visible_variants:
                    raise ValueError("No OpenCode variants visible")
            picker = Picker(
                user_id,
                sess.id,
                sess.window_id,
                models,
                identity,
                phase=phase,
                model=model,
                visible_variants=visible_variants,
            )
            _pickers[key] = picker
            return picker.prompt, UI_NAME
        except (OSError, ValueError, TimeoutError, PaneCaptureError):
            _pickers.pop(key, None)
            return (
                "Не удалось прочитать модели OpenCode. Закройте селектор и повторите /model.",
                UI_NAME,
            )


def keyboard(
    user_id: int, window_id: str, prompt: str, name: str
) -> InlineKeyboardMarkup | None:
    if name != UI_NAME:
        return None
    picker = _pickers.get((user_id, window_id))
    if picker is None or picker.prompt != prompt:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t(user_id, "btn.cancel"), callback_data=f"aq:esc:{window_id}"
                    )
                ]
            ]
        )
    rows = []
    start = picker.page * PAGE_SIZE
    for i, label in enumerate(picker.labels[start : start + PAGE_SIZE], start):
        selected = False
        if picker.identity:
            selected = (
                picker.identity[1] == ("default" if label == "Default" else label)
                if picker.phase == "variant"
                else picker.models[i].name == picker.identity[0]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    (("✓ " if selected else "") + label)[:64],
                    callback_data=f"{PREFIX}{picker.token}:{i}",
                )
            ]
        )
    pages = (len(picker.labels) + PAGE_SIZE - 1) // PAGE_SIZE
    if pages > 1:
        rows.append(
            [
                InlineKeyboardButton(
                    f"Страница {i + 1}", callback_data=f"{PAGE}{picker.token}:{i}"
                )
                for i in range(pages)
                if i != picker.page
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                t(user_id, "btn.cancel"), callback_data=f"{CANCEL}{picker.token}"
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def resolve(user_id: int, token: str) -> Picker | None:
    return next(
        (
            p
            for p in _pickers.values()
            if p.user_id == user_id
            and p.token == token
            and time.monotonic() - p.created < 900
        ),
        None,
    )


async def _key(sess: Session, key: str) -> None:
    if not await send_session_key(sess, key):
        raise ValueError("OpenCode did not receive the selection")


async def _text(sess: Session, value: str) -> None:
    if sess.node_id != "local" or not await tmux_manager.send_keys(
        sess.window_id, value, enter=False, literal=True
    ):
        raise ValueError("OpenCode did not receive the picker filter")


async def _wait(sess: Session, predicate: Callable[[str], bool]) -> str:
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        pane = await capture_session_pane(sess)
        if predicate(pane):
            return pane
        await asyncio.sleep(0.05)
    raise ValueError("OpenCode did not confirm the selection; reopen /model")


def _variant_open(pane: str) -> bool:
    panel = interactive_panel(pane)
    return panel is not None and panel[0] == "OpenCodeVariant"


def _choice_from_row(row: str) -> str:
    return (
        row.strip()
        .lstrip("●◉›> ")
        .split("  ", 1)[0]
        .removesuffix(" (Favorite)")
        .strip()
    )


def _filtered_choices(
    content: str, labels: tuple[str, ...], expected: str, headings: set[str]
) -> list[str]:
    # The first nonempty row after the title is the search input, not an option.
    rows = [row for row in content.splitlines() if row.strip()]
    if len(rows) < 2 or rows[1].strip() != expected:
        return []
    choices = []
    for row in rows[2:]:
        title = _choice_from_row(row)
        if title in labels:
            choices.append(title)
        elif title.casefold() not in headings:
            # An unknown row might be selectable. Don't count past it.
            break
    return choices if choices.count(expected) == 1 else []


async def _available_in_dialog(
    sess: Session, models: tuple[ModelChoice, ...], pane: str
) -> tuple[ModelChoice, ...]:
    """The running TUI can predate the CLI config. Verify off-screen choices
    in the native search box without selecting anything or pressing Enter.
    """

    def rows(screen: str) -> list[str]:
        dialog = interactive_panel(screen)
        if not dialog or dialog[0] != "Settings":
            raise ValueError("Model dialog closed")
        return [r.strip() for r in dialog[1].splitlines() if r.strip()]

    counts = Counter(m.name for m in models)

    def visible(lines: list[str], model: ModelChoice) -> bool:
        return any(
            (counts[model.name] == 1 and _choice_from_row(r) == model.name)
            or " ".join(r.lstrip("●◉›> ").split()).casefold()
            == f"{model.name} {model.provider}".casefold()
            for r in lines[2:-1]
        )

    initial = rows(pane)
    if len(initial) < 2:
        raise ValueError("No model search box")
    if initial[1] != "Search":
        await _key(sess, "End")
        await _key(sess, "C-u")
        initial = rows(
            await _wait(sess, lambda screen: rows(screen)[1:2] == ["Search"])
        )
    found = {m for m in models if visible(initial, m)}
    searched: set[str] = set()
    for model in models:
        if model in found or model.name in searched:
            continue
        current = rows(await capture_session_pane(sess))
        if len(current) < 2 or current[1] != "Search":
            break
        await _text(sess, model.name)
        searched.add(model.name)
        try:
            for _ in range(8):
                await asyncio.sleep(0.035)
                filtered = rows(await capture_session_pane(sess))
                if (
                    len(filtered) > 1
                    and filtered[1] == model.name
                    and any(
                        visible(filtered, m) for m in models if m.name == model.name
                    )
                ):
                    # The native search for a base model often also proves
                    # its Fast sibling. Reuse only exact rows in this dialog.
                    found.update(
                        m for m in models if m not in found and visible(filtered, m)
                    )
                    break
        finally:
            current = rows(await capture_session_pane(sess))
            if len(current) > 1 and current[1] == model.name:
                await _key(sess, "C-u")
                await _wait(sess, lambda screen: rows(screen)[1:2] == ["Search"])
    if not found:
        raise ValueError("No confirmed models")
    return tuple(m for m in models if m in found)


def model_identity(
    pane: str, models: tuple[ModelChoice, ...]
) -> tuple[str, str] | None:
    # Match known model names longest first, so a base model never absorbs Fast/Flex.
    for line in reversed(pane.splitlines()[-16:]):
        match = re.match(COMPOSER_PREFIX + r"(.+)$", line)
        if not match:
            continue
        for model in sorted(models, key=lambda m: -len(m.name)):
            if match[1].startswith(model.name + " "):
                tail = match[1][len(model.name) :].strip()
                mode = next(
                    (
                        v
                        for v in model.variants
                        if tail.endswith(" · " + v) or tail.startswith(v + " ")
                    ),
                    "default",
                )
                return model.name, mode
    return composer_identity(pane)


async def choose(picker: Picker, sess: Session, index: int, token: str) -> str:
    async with picker.lock:
        if (
            picker.token != token
            or resolve(picker.user_id, token) is not picker
            or not 0 <= index < len(picker.labels)
        ):
            raise ValueError("Этот селектор устарел. Откройте /model заново.")
        pane = await capture_session_pane(sess)
        panel = interactive_panel(pane)
        expected_panel = "Settings" if picker.phase == "model" else "OpenCodeVariant"
        if panel is None or panel[0] != expected_panel:
            raise ValueError("Этот селектор уже закрыт. Откройте /model заново.")
        picker.busy = True
        try:
            label = (
                picker.models[index].name
                if picker.phase == "model"
                else picker.labels[index]
            )
            if (
                picker.phase == "model"
                and sum(m.name == label for m in picker.models) != 1
            ):
                raise ValueError(
                    "Название модели неоднозначно между провайдерами; выбор не отправлен."
                )
            await _key(sess, "End")
            await _key(sess, "C-u")
            await _text(sess, label)
            labels = (
                tuple(m.name for m in picker.models)
                if picker.phase == "model"
                else picker.labels
            )
            headings = (
                {"recent", "favorites", *(m.provider.casefold() for m in picker.models)}
                if picker.phase == "model"
                else set()
            )

            def choices_in(p: str) -> list[str]:
                panel = interactive_panel(p)
                if panel is not None and panel[0] == expected_panel:
                    return _filtered_choices(panel[1], labels, label, headings)
                return []

            pane = await _wait(sess, lambda p: bool(choices_in(p)))
            choices = choices_in(pane)
            offset = choices.index(label)
            await _key(sess, "Home")
            for _ in range(offset):
                await _key(sess, "Down")
            visible = choices_in(await capture_session_pane(sess))
            # Down can scroll off leading rows. Accept only a forward scroll
            # with the same overlapping order, not a new order or dialog.
            dropped = offset - visible.index(label) if visible else -1
            overlap = min(len(choices) - dropped, len(visible))
            if (
                dropped < 0
                or visible[:overlap] != choices[dropped : dropped + overlap]
                or set(choices[:dropped]).intersection(visible)
            ):
                raise ValueError("OpenCode choices changed; reopen /model")
            await _key(sess, "Enter")
            if picker.phase == "model":
                model = picker.models[index]

                def selected(p: str) -> bool:
                    identity = model_identity(p, picker.models)
                    return identity is not None and identity[0] == model.name

                def selected_ready(p: str) -> bool:
                    return is_ready(p) and selected(p)

                pane = await _wait(
                    sess, lambda p: _variant_open(p) or selected_ready(p)
                )
                if _variant_open(pane) and not selected(pane):
                    # The automatic dialog can cover the composer completely.
                    # Reveal the actual model before accepting the selection;
                    # switching() keeps queued prompts out during this gap.
                    await _key(sess, "Escape")
                    pane = await _wait(sess, selected_ready)
                confirmed_identity = model_identity(pane, picker.models)

                if model.variants:
                    if not _variant_open(pane):
                        await _text(sess, "/variants")
                        await _key(sess, "Enter")
                        pane = await _wait(sess, _variant_open)
                    picker.model = model
                    picker.phase = "variant"
                    picker.identity = (
                        model_identity(pane, picker.models)
                        if selected(pane)
                        else confirmed_identity
                    )
                    picker.token = secrets.token_hex(6)
                    picker.page = 0
                else:
                    _pickers.pop((picker.user_id, picker.window_id), None)
            else:
                expected_effort = "default" if label == "Default" else label
                pane = await _wait(
                    sess,
                    lambda p: (
                        is_ready(p)
                        and bool(
                            (identity := model_identity(p, picker.models))
                            and identity[1] == expected_effort
                            and (
                                picker.model is None or identity[0] == picker.model.name
                            )
                        )
                    ),
                )
                _pickers.pop((picker.user_id, picker.window_id), None)
            return pane
        finally:
            picker.busy = False
