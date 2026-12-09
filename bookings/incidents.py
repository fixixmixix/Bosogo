from io import BytesIO
from uuid import NAMESPACE_URL, uuid5

from django.db import transaction
from django.db.models import F
from PIL import Image, ImageOps

from .models import CleaningIncident, CleaningTask, Membership


MAX_PHOTO_BYTES = 2 * 1024 * 1024
MAX_PHOTO_PIXELS = 4_194_304
PHOTO_LINK_SALT = "bookings.cleaning-incident-photo"
PHOTO_LINK_SECONDS = 300


class InvalidIncidentPhoto(ValueError):
    pass


class IncidentPhotoBuffer(BytesIO):
    def write(self, data):
        if self.tell() + len(data) > MAX_PHOTO_BYTES:
            raise InvalidIncidentPhoto("Фото должно быть не больше 2 МБ.")
        return super().write(data)


def normalize_photo(data):
    if not 0 < len(data) <= MAX_PHOTO_BYTES:
        raise InvalidIncidentPhoto("Фото должно быть не больше 2 МБ.")
    try:
        with Image.open(BytesIO(data), formats=["JPEG"]) as photo:
            if photo.width * photo.height > MAX_PHOTO_PIXELS:
                raise InvalidIncidentPhoto("Отправьте фото меньшего разрешения.")
            output = IncidentPhotoBuffer()
            clean = ImageOps.exif_transpose(photo).convert("RGB")
            clean.info.clear()
            clean.save(output, format="JPEG", quality=85)
            return output.getvalue()
    except (OSError, Image.DecompressionBombError) as error:
        raise InvalidIncidentPhoto("Отправьте корректное фото JPEG.") from error


def active_task_for_chat(task_id, chat_id):
    return CleaningTask.objects.filter(
        pk=task_id, done_at__isnull=True, cleaner__telegram_chat_id=chat_id,
        cleaner__role=Membership.Role.CLEANER, cleaner__user__is_active=True,
        cleaner__organization_id=F("booking__cottage__organization_id"),
    )


def record_incident(task_id, chat_id, message_id, comment, data):
    comment = comment.strip()
    if not 1 <= len(comment) <= 500:
        raise InvalidIncidentPhoto("Добавьте описание поломки до 500 символов.")
    photo = normalize_photo(data)
    key = uuid5(NAMESPACE_URL, f"bosogo:cleaning-incident:{chat_id}:{message_id}")
    with transaction.atomic():
        task = active_task_for_chat(task_id, chat_id).select_for_update(of=("self",)).get()
        Membership.objects.select_for_update(of=("self",)).get(
            pk=task.cleaner_id, telegram_chat_id=chat_id, role=Membership.Role.CLEANER,
            user__is_active=True,
        )
        incident, _ = CleaningIncident.objects.get_or_create(
            submission_key=key,
            defaults={"task": task, "cleaner_id": task.cleaner_id, "comment": comment, "photo": photo},
        )
    return incident
