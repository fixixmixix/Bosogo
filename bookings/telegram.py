import asyncio
import logging
import re
from contextlib import suppress

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from asgiref.sync import sync_to_async
from django.utils import timezone

from .incidents import (
    MAX_PHOTO_BYTES,
    IncidentPhotoBuffer,
    InvalidIncidentPhoto,
    active_task_for_chat,
    record_incident,
)
from .models import CleaningTask, Membership, TelegramNotice
from .notifications import (
    acknowledge_notice, claim_notice, claimed_notice, current_notices, link_chat, retry_notice,
)
from .services import finish_cleaning_in_telegram


logger = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)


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
    with suppress(TelegramAPIError):
        await callback.message.edit_reply_markup(reply_markup=None)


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
    size = next(
        (item for item in reversed(message.photo)
         if item.file_size is None or item.file_size <= MAX_PHOTO_BYTES),
        None,
    )
    if size is None:
        await message.answer("Отправьте фото размером до 2 МБ.")
        return
    try:
        with IncidentPhotoBuffer() as photo:
            await bot.download(size, destination=photo, timeout=15)
            await sync_to_async(record_incident)(
                task_id, message.chat.id, message.message_id, match[2], photo.getvalue(),
            )
    except (CleaningTask.DoesNotExist, Membership.DoesNotExist):
        await message.answer("Открытая задача с этим номером недоступна.")
    except InvalidIncidentPhoto as error:
        await message.answer(str(error))
    except TelegramAPIError:
        await message.answer("Не удалось загрузить фото. Попробуйте отправить его ещё раз.")
    else:
        await message.answer("Инцидент сохранён в карточке брони.")


async def send_notice(bot, notice):
    current = await current_notices(claimed_notice(notice), timezone.now()).select_related(
        "recipient", "booking__cottage", "booking__cleaning_task",
    ).afirst()
    if current is None:
        return False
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
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Уборка завершена", callback_data=f"cleaning:{task.pk}"),
    ]])
    await bot.send_message(
        current.recipient.telegram_chat_id,
        f"Гость выехал. Подготовьте {booking.cottage.name}."
        "\nПроверьте постель, санузел и кухню."
        f"\nЕсли что-то сломано, отправьте фото с подписью «#{task.pk} описание поломки».",
        reply_markup=keyboard,
    )
    return True


async def deliver_notices(bot):
    while True:
        notice = await sync_to_async(claim_notice)()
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
