import asyncio
import logging
import re
from contextlib import suppress

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone

from .incidents import (
    MAX_PHOTO_BYTES,
    IncidentPhotoBuffer,
    InvalidIncidentPhoto,
    active_task_for_chat,
    record_incident,
)
from .models import Booking, CleaningTask, Cottage, Incident, Membership, Promise, Resource, TelegramNotice
from .notifications import (
    record_delivery_heartbeat,
    acknowledge_notice, claim_notice, claimed_notice, current_notices, link_chat, retry_notice,
)
from .promises import LOCAL
from .readiness import record_staff_evidence, staff_check_promises, upcoming_staff_checks
from .resource_incidents import impacted_bookings, report_staff_outage, staff_outage_resources
from .operations import cleaning_plans, cleaning_tasks_for_chat, upcoming_cleaning_tasks
from .services import BookingRejected, finish_cleaning_in_telegram, start_cleaning_in_telegram


logger = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)
TASKS_PER_PAGE = 8
OUTAGE_RESOURCES_PER_PAGE = 10
READY_CHECKS_PER_PAGE = 8


@router.message(CommandStart())
async def start(message: Message, command: CommandObject):
    if not command.args:
        await message.answer("Откройте одноразовую ссылку из кабинета BosoGo.")
        return
    try:
        organization = await sync_to_async(link_chat)(command.args.strip(), message.chat.id)
    except Membership.DoesNotExist:
        organization = None
    if organization is None:
        await message.answer("Ссылка недействительна или уже использована.")
    else:
        await message.answer(f"Telegram подключён к {organization}.")


def cleaning_buttons(task, *, show_number=False):
    suffix = f" #{task.pk}" if show_number else ""
    buttons = [
        InlineKeyboardButton(
            text=f"Уборка завершена{suffix}", callback_data=f"cleaning:{task.pk}",
        ),
    ]
    if task.started_at is None:
        buttons.append(InlineKeyboardButton(
            text=f"Начать уборку{suffix}", callback_data=f"clean-start:{task.pk}",
        ))
    return buttons


@router.message(Command("tasks"))
async def list_tasks(message: Message, command: CommandObject):
    page = (command.args or "1").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,3}", page):
        await message.answer("Укажите номер страницы. Например, /tasks 2")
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
        await message.answer("На этой странице нет открытых задач." if offset else "У вас нет открытых задач.")
        return
    lines = ["Мои задачи · время по Бишкеку"]
    keyboard = []
    plans = await sync_to_async(cleaning_plans)(tasks[:TASKS_PER_PAGE], now)
    for task in tasks[:TASKS_PER_PAGE]:
        plan = plans[task.pk]
        deadline = (
            f"закончить к {plan.deadline_at:%d.%m %H:%M}" if plan.deadline_at else "следующий заезд не подтверждён"
        )
        line = (
            f"#{task.pk} {task.booking.cottage.name} · {task.status.label}\n{deadline} · {plan.estimated_minutes} мин"
        )
        if plan.shift_start:
            line += f"\nНачало по графику: {plan.shift_start.astimezone(LOCAL):%d.%m %H:%M}."
        elif plan.shift_issue:
            line += f"\n{plan.shift_issue}"
        lines.append(line)
        keyboard.append(cleaning_buttons(task, show_number=True))
    if len(tasks) > TASKS_PER_PAGE:
        lines.append(f"Следующая страница: /tasks {number + 1}")
    await message.answer("\n\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard))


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
async def begin_task(callback: CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    if task_id > 2**63 - 1:
        await callback.answer("Задача недоступна.", show_alert=True)
        return
    try:
        task = await sync_to_async(start_cleaning_in_telegram)(task_id, callback.message.chat.id)
    except CleaningTask.DoesNotExist:
        await callback.answer("Задача недоступна.", show_alert=True)
        return
    await callback.answer("Уборка уже завершена." if task.done_at else "Уборка начата.")
    actions = (callback.data, f"cleaning:{task_id}") if task.done_at else (callback.data,)
    await remove_buttons(callback, *actions)


@router.callback_query(F.data.regexp(r"^cleaning:[0-9]{1,19}\Z"))
async def complete_task(callback: CallbackQuery):
    task_id = int(callback.data.split(":")[1])
    if task_id > 2**63 - 1:
        await callback.answer("Задача недоступна.", show_alert=True)
        return
    try:
        await sync_to_async(finish_cleaning_in_telegram)(task_id, callback.message.chat.id)
    except CleaningTask.DoesNotExist:
        await callback.answer("Задача недоступна.", show_alert=True)
        return
    await callback.answer("Уборка завершена.")
    await remove_buttons(callback, callback.data, f"clean-start:{task_id}")


async def download_staff_photo(bot, photos):
    size = next(
        (item for item in reversed(photos) if item.file_size is None or item.file_size <= MAX_PHOTO_BYTES),
        None,
    )
    if size is None:
        raise InvalidIncidentPhoto("Отправьте фото размером до 2 МБ.")
    try:
        with IncidentPhotoBuffer() as photo:
            await bot.download(size, destination=photo, timeout=15)
            return photo.getvalue()
    except (TelegramAPIError, TimeoutError) as error:
        raise InvalidIncidentPhoto("Не удалось загрузить фото. Попробуйте отправить его ещё раз.") from error


@router.message(Command("ready"))
async def staff_ready(message: Message, command: CommandObject, bot: Bot):
    if not settings.BOSOGO_PROMISE_ENGINE_ENABLED:
        await message.answer("Проверки готовности пока недоступны.")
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
            await message.answer("На этой странице нет проверок." if offset else "У вас нет доступных проверок.")
            return
        lines = ["Проверки готовности · время по Бишкеку"]
        for promise in checks[:READY_CHECKS_PER_PAGE]:
            action = f"/ready {promise.pk} {promise.version}"
            label = "подпись к фото" if promise.verification_policy == Promise.Verification.PHOTO else "команда"
            due = promise.due_at.astimezone(LOCAL)
            lines.append(f"{promise.booking.cottage.name} · {promise.title} · до {due:%d.%m %H:%M}\n{label}: {action}")
        if len(checks) > READY_CHECKS_PER_PAGE:
            lines.append(f"Следующая страница: /ready page {number + 1}")
        await message.answer("\n\n".join(lines))
        return

    match = re.fullmatch(r"([1-9][0-9]{0,18})\s+([1-9][0-9]{0,9})(?:\s+(.+))?", arguments, re.DOTALL)
    if not match or int(match[1]) > 2**63 - 1 or len(match[3] or "") > 500:
        await message.answer("Откройте /ready и отправьте команду из списка. Комментарий — до 500 символов.")
        return
    promise_id, version = int(match[1]), int(match[2])
    policy = await staff_check_promises(message.chat.id).filter(pk=promise_id, version=version).values_list(
        "verification_policy", flat=True,
    ).afirst()
    if policy is None:
        await message.answer("Проверка недоступна или изменилась. Откройте /ready заново.")
        return
    if policy == Promise.Verification.PHOTO and not message.photo:
        await message.answer("Отправьте фото JPEG с этой командой в подписи.")
        return
    try:
        photo = await download_staff_photo(bot, message.photo) if message.photo else None
        await sync_to_async(record_staff_evidence)(
            promise_id, message.chat.id, message.message_id, version=version, description=match[3] or "", photo=photo,
        )
    except (Booking.DoesNotExist, Cottage.DoesNotExist, Membership.DoesNotExist, Promise.DoesNotExist):
        await message.answer("Проверка недоступна или изменилась. Откройте /ready заново.")
    except (BookingRejected, InvalidIncidentPhoto) as error:
        await message.answer(str(error))
    else:
        await message.answer("Проверка готовности записана в кабинете.")


@router.message(F.photo)
async def report_incident(message: Message, bot: Bot):
    match = re.fullmatch(r"#([1-9][0-9]{0,18})\s+(.+)", (message.caption or "").strip(), re.DOTALL)
    if not match or len(match[2]) > 500:
        await message.answer("Добавьте к фото номер задачи и описание, например «#42 Сломан замок».")
        return
    task_id = int(match[1])
    if task_id > 2**63 - 1 or not await active_task_for_chat(task_id, message.chat.id).aexists():
        await message.answer("Открытая задача с этим номером недоступна.")
        return
    try:
        photo = await download_staff_photo(bot, message.photo)
        await sync_to_async(record_incident)(
            task_id, message.chat.id, message.message_id, match[2], photo,
        )
    except (CleaningTask.DoesNotExist, Membership.DoesNotExist):
        await message.answer("Открытая задача с этим номером недоступна.")
    except InvalidIncidentPhoto as error:
        await message.answer(str(error))
    else:
        await message.answer("Инцидент сохранён в карточке брони.")


@router.message(Command("outage"))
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
            await message.answer("На этой странице нет ресурсов." if offset else "У вас нет ресурсов для отчёта о сбое.")
            return
        lines = ["Отправьте /outage НОМЕР описание сбоя."]
        lines.extend(f"#{resource_id} {name}" for resource_id, name in resources[:OUTAGE_RESOURCES_PER_PAGE])
        if len(resources) > OUTAGE_RESOURCES_PER_PAGE:
            lines.append(f"Следующая страница: /outage page {number + 1}")
        await message.answer("\n".join(lines))
        return

    match = re.fullmatch(r"([1-9][0-9]{0,18})\s+(.+)", arguments, re.DOTALL)
    if not match or int(match[1]) > 2**63 - 1:
        await message.answer("Укажите номер ресурса и описание. Команда /outage покажет доступные ресурсы.")
        return
    try:
        incident = await sync_to_async(report_staff_outage)(
            int(match[1]), message.chat.id, message.message_id, match[2],
        )
    except (Cottage.DoesNotExist, Resource.DoesNotExist, Membership.DoesNotExist):
        await message.answer("Ресурс недоступен.")
    except BookingRejected as error:
        await message.answer(str(error))
    else:
        await message.answer(f"Сбой №{incident.pk} зарегистрирован. Он появится у владельца в разделе «Инциденты».")


@router.callback_query(F.data.regexp(r"^outage:[0-9]{1,19}\Z"))
async def show_outage(callback: CallbackQuery):
    incident_id = int(callback.data.split(":")[1])
    if incident_id > 2**63 - 1:
        await callback.answer("Инцидент недоступен.", show_alert=True)
        return
    chat_id = callback.message.chat.id
    organizations = Membership.objects.filter(
        telegram_chat_id=chat_id, role=Membership.Role.OWNER, user__is_active=True,
    ).values("organization_id")
    incident = await Incident.objects.filter(
        pk=incident_id, resource__organization_id__in=organizations,
    ).select_related("resource").afirst()
    if incident is None:
        await callback.answer("Инцидент недоступен.", show_alert=True)
        return
    await callback.answer()
    bookings = impacted_bookings(incident).order_by("check_in", "pk")
    count = await bookings.acount()
    lines = [f"{incident.resource.name} · {'устранён' if incident.resolved_at else 'сбой открыт'}",
             f"Затронуто броней: {count}."]
    async for name, check_in, check_out in bookings.values_list("cottage__name", "check_in", "check_out")[:5]:
        lines.append(f"• {name} · {check_in:%d.%m}–{check_out:%d.%m}")
    lines.append("Полная история в BosoGo → Брони → Инциденты.")
    await callback.bot.send_message(chat_id, "\n".join(lines))


async def send_notice(bot, notice):
    current = await current_notices(claimed_notice(notice), timezone.now()).select_related(
        "recipient", "booking__cottage", "booking__cleaning_task", "incident__resource",
    ).afirst()
    if current is None:
        return False
    if current.kind == TelegramNotice.Kind.INCIDENT_OPENED:
        incident = current.incident
        count = await impacted_bookings(incident).acount()
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Затронутые брони", callback_data=f"outage:{incident.pk}"),
        ]])
        await bot.send_message(
            current.recipient.telegram_chat_id,
            f"Сбой ресурса: {incident.resource.name}.\nЗатронуто броней: {count}.",
            reply_markup=keyboard,
        )
        return True
    booking = current.booking
    if current.kind == TelegramNotice.Kind.HOLD_CREATED:
        await bot.send_message(
            current.recipient.telegram_chat_id,
            f"Новая заявка на {booking.cottage.name}."
            f"\nДаты {booking.check_in:%d.%m}–{booking.check_out:%d.%m}."
            "\nПроверьте заявку в кабинете BosoGo.",
        )
        return True

    task = booking.cleaning_task
    keyboard = InlineKeyboardMarkup(inline_keyboard=[cleaning_buttons(task)])
    await bot.send_message(
        current.recipient.telegram_chat_id,
        f"Гость выехал. Подготовьте {booking.cottage.name}."
        "\nПроверьте постель, санузел и кухню."
        "\nОткрытые задачи доступны через /tasks."
        f"\nЕсли что-то сломано, отправьте фото с подписью «#{task.pk} описание поломки».",
        reply_markup=keyboard,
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
