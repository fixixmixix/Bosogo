import asyncio
import functools
import html
import inspect
import logging
import re
from contextlib import suppress

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonCommands, Message,
)
from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.db.models import Q

from .incidents import (
    MAX_PHOTO_BYTES,
    IncidentPhotoBuffer,
    InvalidIncidentPhoto,
    active_task_for_chat,
    record_incident,
)
from .language import OWNER_LANGUAGE_CODES
from .models import Booking, CleaningTask, Cottage, Incident, Membership, Promise, Resource, TelegramNotice
from .notifications import (
    record_delivery_heartbeat,
    acknowledge_notice, claim_notice, claimed_notice, current_notices, link_chat, retry_notice,
)
from .promises import LOCAL
from .readiness import record_staff_evidence, staff_check_promises, upcoming_staff_checks
from .resource_incidents import impacted_bookings, report_staff_outage, staff_outage_resources
from .operations import cleaning_plans, cleaning_tasks_for_chat, upcoming_cleaning_tasks
from .today import today_summary
from .services import BookingRejected, finish_cleaning_in_telegram, start_cleaning_in_telegram


logger = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)
TASKS_PER_PAGE = 8
OUTAGE_RESOURCES_PER_PAGE = 10
READY_CHECKS_PER_PAGE = 8
HTML = {"parse_mode": ParseMode.HTML}


def e(value):
    """Escape text from the database before it goes into an HTML message."""
    return html.escape(str(value), quote=False)


def cabinet_link(path):
    """Absolute cabinet address for a button, or None when the public address is not configured."""
    base = settings.BOSOGO_PUBLIC_URL
    return f"{base}{path}" if base else None


def chat_language(chat_id):
    language = Membership.objects.filter(
        telegram_chat_id=chat_id, user__is_active=True,
    ).values_list("telegram_language", flat=True).first()
    return language if language in OWNER_LANGUAGE_CODES else settings.LANGUAGE_CODE


def in_chat_language(chat_of):
    """Run a handler in the language the chat chose; chat_of picks the chat id from the event."""
    def decorate(handler):
        accepted = inspect.signature(handler).parameters

        @functools.wraps(handler)
        async def wrapper(event, *args, **kwargs):
            language = await sync_to_async(chat_language)(chat_of(event))
            with translation.override(language):
                return await handler(event, *args, **{k: v for k, v in kwargs.items() if k in accepted})
        return wrapper
    return decorate


from_message = in_chat_language(lambda message: message.chat.id)
from_callback = in_chat_language(lambda callback: callback.message.chat.id)


def help_text():
    return "\n".join([
        _("<b>Bosogo</b> — уведомления и задачи по вашим домикам."),
        "",
        _("Владелец получает здесь новые заявки и сбои. Смотритель — уборки после выезда."),
        "",
        _("/today — заезды, выезды и резервы на сегодня"),
        _("/tasks — мои уборки и кнопки «Начать» и «Завершить»"),
        _("/ready — проверки готовности перед заездом"),
        _("/outage — сообщить о сбое бани или другого ресурса"),
        _("/language — язык бота: русский или кыргызский"),
        _("Фото с подписью «#номер описание» — поломка по задаче уборки."),
    ])


@router.message(CommandStart())
@from_message
async def start(message: Message, command: CommandObject):
    if not command.args:
        await message.answer(
            help_text() + "\n\n" + _("Чтобы подключиться, откройте одноразовую ссылку из кабинета Bosogo: Ещё → Telegram."),
            **HTML,
        )
        return
    try:
        organization = await sync_to_async(link_chat)(command.args.strip(), message.chat.id)
    except Membership.DoesNotExist:
        organization = None
    if organization is None:
        await message.answer(_("Ссылка недействительна или уже использована. Попросите в кабинете новую."))
        return
    language = await sync_to_async(chat_language)(message.chat.id)
    with translation.override(language):
        await message.answer(
            _("✅ Telegram подключён к <b>{organization}</b>.").format(organization=e(organization))
            + "\n\n" + help_text(),
            **HTML,
        )


@router.message(Command("help"))
@from_message
async def show_help(message: Message):
    await message.answer(help_text(), **HTML)


def language_keyboard(current):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=("✓ " if code == current else "") + name, callback_data=f"lang:{code}")
        for code, name in (("ru", "Русский"), ("ky", "Кыргызча"))
    ]])


@router.message(Command("language"))
@from_message
async def choose_language(message: Message):
    await message.answer(
        _("Выберите язык бота."), reply_markup=language_keyboard(translation.get_language()),
    )


@router.callback_query(F.data.regexp(r"^lang:(ru|ky)\Z"))
async def set_language(callback: CallbackQuery):
    language = callback.data.split(":")[1]
    changed = await Membership.objects.filter(
        telegram_chat_id=callback.message.chat.id, user__is_active=True,
    ).aupdate(telegram_language=language)
    with translation.override(language):
        if not changed:
            await callback.answer(_("Сначала подключите Telegram по ссылке из кабинета."), show_alert=True)
            return
        await callback.answer(_("Язык бота: русский.") if language == "ru" else _("Язык бота: кыргызский."))
        with suppress(TelegramAPIError):
            await callback.message.edit_text(_("Готово. Бот пишет на выбранном языке."), reply_markup=language_keyboard(language))


def cleaning_buttons(task, *, show_number=False):
    suffix = f" #{task.pk}" if show_number else ""
    buttons = [
        InlineKeyboardButton(
            text="✅ " + _("Уборка завершена") + suffix, callback_data=f"cleaning:{task.pk}",
        ),
    ]
    if task.started_at is None:
        buttons.append(InlineKeyboardButton(
            text="🧹 " + _("Начать уборку") + suffix, callback_data=f"clean-start:{task.pk}",
        ))
    return buttons


@router.message(Command("tasks"))
@from_message
async def list_tasks(message: Message, command: CommandObject):
    page = (command.args or "1").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,3}", page):
        await message.answer(_("Укажите номер страницы. Например, /tasks 2"))
        return
    number = int(page)
    offset = (number - 1) * TASKS_PER_PAGE
    now = timezone.now()
    tasks = [
        task async for task in upcoming_cleaning_tasks(
            cleaning_tasks_for_chat(message.chat.id), now,
        )[offset:offset + TASKS_PER_PAGE + 1]
    ]
    if not tasks:
        await message.answer(_("На этой странице нет открытых задач.") if offset else _("У вас нет открытых задач."))
        return
    lines = ["<b>" + _("Мои задачи") + "</b> · " + _("время по Бишкеку")]
    keyboard = []
    plans = await sync_to_async(cleaning_plans)(tasks[:TASKS_PER_PAGE], now)
    for task in tasks[:TASKS_PER_PAGE]:
        plan = plans[task.pk]
        deadline = (
            _("закончить к {time}").format(time=f"{plan.deadline_at:%d.%m %H:%M}") if plan.deadline_at
            else _("следующий заезд не подтверждён")
        )
        line = (
            f"<b>#{task.pk} {e(task.booking.cottage.name)}</b> · {e(task.status.label)}\n"
            + _("{deadline} · {minutes} мин").format(deadline=deadline, minutes=plan.estimated_minutes)
        )
        if plan.shift_start:
            line += "\n" + _("Начало по графику: {time}.").format(time=f"{plan.shift_start.astimezone(LOCAL):%d.%m %H:%M}")
        elif plan.shift_issue:
            line += f"\n{e(plan.shift_issue)}"
        lines.append(line)
        keyboard.append(cleaning_buttons(task, show_number=True))
    if len(tasks) > TASKS_PER_PAGE:
        lines.append(_("Следующая страница: /tasks {number}").format(number=number + 1))
    await message.answer("\n\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard), **HTML)


async def remove_buttons(callback, *actions):
    edit_markup = getattr(callback.message, "edit_reply_markup", None)
    if edit_markup is None:
        return
    markup = getattr(callback.message, "reply_markup", None)
    keyboard = []
    if isinstance(markup, InlineKeyboardMarkup):
        for row in markup.inline_keyboard:
            remaining = [button for button in row if button.callback_data not in actions]
            if remaining:
                keyboard.append(remaining)
    with suppress(TelegramAPIError):
        await edit_markup(
            reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard) if keyboard else None,
        )


@router.callback_query(F.data.regexp(r"^clean-start:[0-9]{1,19}\Z"))
@from_callback
async def begin_task(callback: CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    if task_id > 2**63 - 1:
        await callback.answer(_("Задача недоступна."), show_alert=True)
        return
    try:
        task = await sync_to_async(start_cleaning_in_telegram)(task_id, callback.message.chat.id)
    except CleaningTask.DoesNotExist:
        await callback.answer(_("Задача недоступна."), show_alert=True)
        return
    await callback.answer(_("Уборка уже завершена.") if task.done_at else _("Уборка начата."))
    actions = (callback.data, f"cleaning:{task_id}") if task.done_at else (callback.data,)
    await remove_buttons(callback, *actions)


@router.callback_query(F.data.regexp(r"^cleaning:[0-9]{1,19}\Z"))
@from_callback
async def complete_task(callback: CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    if task_id > 2**63 - 1:
        await callback.answer(_("Задача недоступна."), show_alert=True)
        return
    try:
        await sync_to_async(finish_cleaning_in_telegram)(task_id, callback.message.chat.id)
    except CleaningTask.DoesNotExist:
        await callback.answer(_("Задача недоступна."), show_alert=True)
        return
    await callback.answer(_("Уборка завершена."))
    await remove_buttons(callback, callback.data, f"clean-start:{task_id}")


async def download_staff_photo(bot, photos):
    size = next(
        (item for item in reversed(photos) if item.file_size is None or item.file_size <= MAX_PHOTO_BYTES),
        None,
    )
    if size is None:
        raise InvalidIncidentPhoto(_("Отправьте фото размером до 2 МБ."))
    try:
        with IncidentPhotoBuffer() as photo:
            await bot.download(size, destination=photo, timeout=15)
            return photo.getvalue()
    except (TelegramAPIError, TimeoutError) as error:
        raise InvalidIncidentPhoto(_("Не удалось загрузить фото. Попробуйте отправить его ещё раз.")) from error


@router.message(Command("ready"))
@from_message
async def staff_ready(message: Message, command: CommandObject, bot: Bot):
    if not settings.BOSOGO_PROMISE_ENGINE_ENABLED:
        await message.answer(_("Проверки готовности пока недоступны."))
        return
    arguments = (command.args or "").strip()
    page = re.fullmatch(r"page ([1-9][0-9]{0,3})", arguments)
    if not arguments or page:
        number = int(page[1]) if page else 1
        offset = (number - 1) * READY_CHECKS_PER_PAGE
        checks = [
            promise async for promise in upcoming_staff_checks(message.chat.id, timezone.now())
            .select_related("booking__cottage").order_by("due_at", "pk")[offset:offset + READY_CHECKS_PER_PAGE + 1]
        ]
        if not checks:
            await message.answer(_("На этой странице нет проверок.") if offset else _("У вас нет доступных проверок."))
            return
        lines = ["<b>" + _("Проверки готовности") + "</b> · " + _("время по Бишкеку")]
        for promise in checks[:READY_CHECKS_PER_PAGE]:
            action = f"/ready {promise.pk} {promise.version}"
            label = _("подпись к фото") if promise.verification_policy == Promise.Verification.PHOTO else _("команда")
            due = promise.due_at.astimezone(LOCAL)
            lines.append(
                f"<b>{e(promise.booking.cottage.name)}</b> · {e(_(promise.title))} · "
                + _("до {time}").format(time=f"{due:%d.%m %H:%M}")
                + f"\n{label}: <code>{action}</code>"
            )
        if len(checks) > READY_CHECKS_PER_PAGE:
            lines.append(_("Следующая страница: /ready page {number}").format(number=number + 1))
        await message.answer("\n\n".join(lines), **HTML)
        return

    match = re.fullmatch(r"([1-9][0-9]{0,18})\s+([1-9][0-9]{0,9})(?:\s+(.+))?", arguments, re.DOTALL)
    if not match or int(match[1]) > 2**63 - 1 or len(match[3] or "") > 500:
        await message.answer(_("Откройте /ready и отправьте команду из списка. Комментарий — до 500 символов."))
        return
    promise_id, version = int(match[1]), int(match[2])
    policy = await staff_check_promises(message.chat.id).filter(pk=promise_id, version=version).values_list(
        "verification_policy", flat=True,
    ).afirst()
    if policy is None:
        await message.answer(_("Проверка недоступна или изменилась. Откройте /ready заново."))
        return
    if policy == Promise.Verification.PHOTO and not message.photo:
        await message.answer(_("Отправьте фото JPEG с этой командой в подписи."))
        return
    try:
        photo = await download_staff_photo(bot, message.photo) if message.photo else None
        await sync_to_async(record_staff_evidence)(
            promise_id, message.chat.id, message.message_id, version=version, description=match[3] or "", photo=photo,
        )
    except (Booking.DoesNotExist, Cottage.DoesNotExist, Membership.DoesNotExist, Promise.DoesNotExist):
        await message.answer(_("Проверка недоступна или изменилась. Откройте /ready заново."))
    except (BookingRejected, InvalidIncidentPhoto) as error:
        await message.answer(str(error))
    else:
        await message.answer("✅ " + _("Проверка готовности записана в кабинете."))


@router.message(F.photo)
@from_message
async def report_incident(message: Message, bot: Bot):
    match = re.fullmatch(r"#([1-9][0-9]{0,18})\s+(.+)", (message.caption or "").strip(), re.DOTALL)
    if not match or len(match[2]) > 500:
        await message.answer(_("Добавьте к фото номер задачи и описание, например «#42 Сломан замок»."))
        return
    task_id = int(match[1])
    if task_id > 2**63 - 1 or not await active_task_for_chat(task_id, message.chat.id).aexists():
        await message.answer(_("Открытая задача с этим номером недоступна."))
        return
    try:
        photo = await download_staff_photo(bot, message.photo)
        await sync_to_async(record_incident)(
            task_id, message.chat.id, message.message_id, match[2], photo,
        )
    except (CleaningTask.DoesNotExist, Membership.DoesNotExist):
        await message.answer(_("Открытая задача с этим номером недоступна."))
    except InvalidIncidentPhoto as error:
        await message.answer(str(error))
    else:
        await message.answer("✅ " + _("Инцидент сохранён в карточке брони."))


@router.message(Command("outage"))
@from_message
async def staff_outage(message: Message, command: CommandObject):
    arguments = (command.args or "").strip()
    page = re.fullmatch(r"page ([1-9][0-9]{0,3})", arguments)
    if not arguments or page:
        number = int(page[1]) if page else 1
        offset = (number - 1) * OUTAGE_RESOURCES_PER_PAGE
        resources = [
            row async for row in staff_outage_resources(message.chat.id)
            .order_by("name", "pk").values_list("pk", "name")[offset:offset + OUTAGE_RESOURCES_PER_PAGE + 1]
        ]
        if not resources:
            await message.answer(_("На этой странице нет ресурсов.") if offset else _("У вас нет ресурсов для отчёта о сбое."))
            return
        lines = [_("Отправьте /outage НОМЕР описание сбоя.")]
        lines.extend(f"#{resource_id} {name}" for resource_id, name in resources[:OUTAGE_RESOURCES_PER_PAGE])
        if len(resources) > OUTAGE_RESOURCES_PER_PAGE:
            lines.append(_("Следующая страница: /outage page {number}").format(number=number + 1))
        await message.answer("\n".join(lines))
        return

    match = re.fullmatch(r"([1-9][0-9]{0,18})\s+(.+)", arguments, re.DOTALL)
    if not match or int(match[1]) > 2**63 - 1:
        await message.answer(_("Укажите номер ресурса и описание. Команда /outage покажет доступные ресурсы."))
        return
    try:
        incident = await sync_to_async(report_staff_outage)(
            int(match[1]), message.chat.id, message.message_id, match[2],
        )
    except (Cottage.DoesNotExist, Resource.DoesNotExist, Membership.DoesNotExist):
        await message.answer(_("Ресурс недоступен."))
    except BookingRejected as error:
        await message.answer(str(error))
    else:
        await message.answer(
            _("Сбой №{number} зарегистрирован. Он появится у владельца в разделе «Инциденты».").format(number=incident.pk)
        )


@router.callback_query(F.data.regexp(r"^outage:[0-9]{1,19}\Z"))
@from_callback
async def show_outage(callback: CallbackQuery):
    incident_id = int(callback.data.split(":")[1])
    if incident_id > 2**63 - 1:
        await callback.answer(_("Инцидент недоступен."), show_alert=True)
        return
    chat_id = callback.message.chat.id
    organizations = Membership.objects.filter(
        telegram_chat_id=chat_id, role=Membership.Role.OWNER, user__is_active=True,
    ).values("organization_id")
    incident = await Incident.objects.filter(
        pk=incident_id, resource__organization_id__in=organizations,
    ).select_related("resource").afirst()
    if incident is None:
        await callback.answer(_("Инцидент недоступен."), show_alert=True)
        return
    await callback.answer()
    bookings = impacted_bookings(incident).order_by("check_in", "pk")
    count = await bookings.acount()
    state = _("устранён") if incident.resolved_at else _("сбой открыт")
    lines = [f"<b>{e(incident.resource.name)}</b> · {state}", _("Затронуто броней: {count}.").format(count=count)]
    async for name, check_in, check_out in bookings.values_list("cottage__name", "check_in", "check_out")[:5]:
        lines.append(f"• {e(name)} · {check_in:%d.%m}–{check_out:%d.%m}")
    lines.append(_("Полная история в Bosogo → Ещё → Инциденты."))
    await callback.bot.send_message(chat_id, "\n".join(lines), **HTML)


def chat_bookings(chat_id):
    """Bookings this chat may see: all cottages for owners and managers, assigned cottages for cleaners."""
    members = Membership.objects.filter(telegram_chat_id=chat_id, user__is_active=True)
    managed = members.filter(role__in=(Membership.Role.OWNER, Membership.Role.MANAGER))
    return Booking.objects.filter(
        Q(cottage__organization_id__in=managed.values("organization_id"))
        | Q(cottage__cleaner__in=members.filter(role=Membership.Role.CLEANER)),
    )


def today_text(chat_id, *, morning=False):
    if not Membership.objects.filter(telegram_chat_id=chat_id, user__is_active=True).exists():
        return None
    summary = today_summary(chat_bookings(chat_id))
    if morning and summary.empty:
        return None
    heading = _("Доброе утро! Сегодня {day}") if morning else _("Сегодня, {day}")
    lines = [("☀️ " if morning else "📅 ") + "<b>" + heading.format(day=date_format(summary.day, _("j E"))) + "</b>"]
    if summary.empty:
        lines.append(_("Заездов, выездов и открытых резервов нет."))
        return "\n".join(lines)
    groups = (
        (_("Заезды"), summary.arrivals),
        (_("Выезды"), summary.departures),
        (_("Гостят"), summary.staying),
        (_("Ждут предоплату"), summary.holds),
    )
    for title, bookings in groups:
        if not bookings:
            continue
        lines.append(f"\n<b>{title}</b> · {len(bookings)}")
        lines.extend(
            f"• {e(booking.cottage.name)} · {booking.check_in:%d.%m}–{booking.check_out:%d.%m}"
            for booking in bookings[:10]
        )
        if len(bookings) > 10:
            lines.append(_("…и ещё {count}").format(count=len(bookings) - 10))
    return "\n".join(lines)


@router.message(Command("today"))
@from_message
async def show_today(message: Message):
    text = await sync_to_async(today_text)(message.chat.id)
    if text is None:
        await message.answer(_("Сначала подключите Telegram по ссылке из кабинета."))
        return
    rows = link_row(_("Открыть брони"), "/owner/")
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None, **HTML)


DIGEST_HOUR = 8


def claim_digests(now=None):
    """Chats whose morning summary is due; each membership is claimed for today exactly once."""
    now = now or timezone.now()
    local = timezone.localtime(now)
    if local.hour < DIGEST_HOUR:
        return []
    today = local.date()
    due = Membership.objects.filter(
        telegram_chat_id__isnull=False, telegram_digest=True, user__is_active=True,
        role__in=(Membership.Role.OWNER, Membership.Role.MANAGER),
    ).filter(Q(telegram_digest_sent_on__isnull=True) | Q(telegram_digest_sent_on__lt=today))
    chats = []
    for member_id, chat_id, language in due.values_list("pk", "telegram_chat_id", "telegram_language"):
        claimed = Membership.objects.filter(pk=member_id).filter(
            Q(telegram_digest_sent_on__isnull=True) | Q(telegram_digest_sent_on__lt=today),
        ).update(telegram_digest_sent_on=today)
        if claimed and all(chat_id != chat for chat, _language in chats):
            chats.append((chat_id, language))
    return chats


async def send_digests(bot):
    for chat_id, language in await sync_to_async(claim_digests)():
        with translation.override(language if language in OWNER_LANGUAGE_CODES else settings.LANGUAGE_CODE):
            text = await sync_to_async(today_text)(chat_id, morning=True)
            if text is None:
                continue
            rows = link_row(_("Открыть брони"), "/owner/")
            try:
                await bot.send_message(
                    chat_id, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None, **HTML,
                )
            except TelegramAPIError as error:
                logger.warning("Morning summary failed for a chat (%s)", type(error).__name__)


def link_row(text, path):
    url = cabinet_link(path)
    return [[InlineKeyboardButton(text=text, url=url)]] if url else []


async def send_notice(bot, notice):
    current = await current_notices(claimed_notice(notice), timezone.now()).select_related(
        "recipient", "booking__cottage", "booking__cleaning_task", "incident__resource",
    ).afirst()
    if current is None:
        return False
    language = current.recipient.telegram_language
    with translation.override(language if language in OWNER_LANGUAGE_CODES else settings.LANGUAGE_CODE):
        return await send_current_notice(bot, current)


async def send_current_notice(bot, current):
    chat_id = current.recipient.telegram_chat_id
    if current.kind == TelegramNotice.Kind.INCIDENT_OPENED:
        incident = current.incident
        count = await impacted_bookings(incident).acount()
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=_("Затронутые брони"), callback_data=f"outage:{incident.pk}"),
        ]] + link_row(_("Открыть инциденты"), "/owner/incidents/"))
        await bot.send_message(
            chat_id,
            "⚠️ <b>" + _("Сбой ресурса: {name}.").format(name=e(incident.resource.name)) + "</b>\n"
            + _("Затронуто броней: {count}.").format(count=count),
            reply_markup=keyboard, **HTML,
        )
        return True
    booking = current.booking
    dates = f"{booking.check_in:%d.%m}–{booking.check_out:%d.%m}"
    if current.kind == TelegramNotice.Kind.HOLD_CREATED:
        rows = link_row(_("Открыть заявку"), f"/owner/bookings/{booking.reference}/")
        await bot.send_message(
            chat_id,
            "🛎 <b>" + _("Новая заявка на {name}.").format(name=e(booking.cottage.name)) + "</b>\n"
            + _("Даты {dates}.").format(dates=dates) + "\n"
            + _("Проверьте заявку в кабинете Bosogo."),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None, **HTML,
        )
        return True

    task = booking.cleaning_task
    keyboard = InlineKeyboardMarkup(inline_keyboard=[cleaning_buttons(task)])
    await bot.send_message(
        chat_id,
        "🧹 <b>" + _("Гость выехал. Подготовьте {name}.").format(name=e(booking.cottage.name)) + "</b>\n"
        + _("Проверьте постель, санузел и кухню.") + "\n"
        + _("Открытые задачи доступны через /tasks.") + "\n"
        + _("Если что-то сломано, отправьте фото с подписью «#{number} описание поломки».").format(number=task.pk),
        reply_markup=keyboard, **HTML,
    )
    return True


async def deliver_notices(bot):
    loop = asyncio.get_running_loop()
    next_heartbeat = loop.time()
    while True:
        notice = await sync_to_async(claim_notice)()
        if loop.time() >= next_heartbeat:
            await sync_to_async(record_delivery_heartbeat)()
            next_heartbeat = loop.time() + 30
            await send_digests(bot)
        if not notice:
            await asyncio.sleep(2)
            continue
        try:
            sent = await send_notice(bot, notice)
        except TelegramRetryAfter as error:
            await sync_to_async(retry_notice)(
                notice, error.retry_after, error=TelegramNotice.DeliveryError.RATE_LIMIT,
            )
        except TelegramAPIError as error:
            logger.warning("Telegram delivery failed for notice %s (%s)", notice.pk,
                           type(error).__name__)
            await sync_to_async(retry_notice)(notice)
        else:
            await sync_to_async(acknowledge_notice)(notice, sent=sent)


# ---------------------------------------------------------------------------------------------
# Bot profile: the command menu, the description shown before /start and the short "about" line.
# Applied with `python manage.py telegram_profile`; the photo is set by hand in @BotFather.
# ---------------------------------------------------------------------------------------------


def profile_texts(language):
    with translation.override(language):
        return {
            "commands": [
                BotCommand(command="today", description=_("Сегодня: заезды и выезды")),
                BotCommand(command="tasks", description=_("Мои уборки")),
                BotCommand(command="ready", description=_("Проверки готовности")),
                BotCommand(command="outage", description=_("Сообщить о сбое")),
                BotCommand(command="language", description=_("Язык бота")),
                BotCommand(command="help", description=_("Что умеет бот")),
            ],
            "description": _(
                "Bosogo — бронирования для домиков и глэмпингов.\n\n"
                "Владелец получает здесь новые заявки и сбои, смотритель — уборки после выезда гостей. "
                "Подключение — по одноразовой ссылке из кабинета Bosogo."
            ),
            "short_description": _("Заявки, уборки и сбои ваших домиков — сразу в Telegram."),
        }


async def apply_profile(bot):
    """Set the menu, description and short description in Russian (default) and Kyrgyz."""
    for language, code in (("ru", None), ("ky", "ky")):
        texts = profile_texts(language)
        await bot.set_my_commands(texts["commands"], language_code=code)
        await bot.set_my_description(texts["description"], language_code=code)
        await bot.set_my_short_description(texts["short_description"], language_code=code)
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())


async def run_bot(token):
    async with Bot(token=token) as bot:
        dispatcher = Dispatcher()
        dispatcher.include_router(router)
        async with asyncio.TaskGroup() as tasks:
            deliveries = tasks.create_task(deliver_notices(bot))
            try:
                await dispatcher.start_polling(
                    bot, close_bot_session=False, handle_as_tasks=False,
                )
            finally:
                deliveries.cancel()
