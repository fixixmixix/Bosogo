"""Compile locale/*/LC_MESSAGES/django.po into django.mo without GNU gettext.

The Docker image and Windows machines have no msgfmt, so this script writes the
.mo format directly. It supports the subset the catalog uses: entries separated
by blank lines, an optional msgctxt, single-line or multi-line msgid/msgstr, comments and the header.
Run it after editing a .po file and commit both files.

    python manage.py compile_locale
"""

import ast
import struct
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


def parse(path):
    """Read entries separated by blank lines; skip fuzzy and untranslated ones."""
    messages = {}
    for block_number, block in enumerate(path.read_text(encoding="utf-8").split("\n\n"), 1):
        entry, current, fuzzy = {}, None, False
        for raw in block.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#"):
                fuzzy = fuzzy or (line.startswith("#,") and "fuzzy" in line)
            elif line.startswith(("msgctxt ", "msgid ", "msgstr ")):
                current, _, value = line.partition(" ")
                entry[current] = ast.literal_eval(value)
            elif line.startswith('"') and current:
                entry[current] += ast.literal_eval(line)
            else:
                raise CommandError(f"{path}: entry {block_number}: unsupported line: {raw}")
        if "msgid" in entry and entry.get("msgstr") and not fuzzy:
            # gettext stores a message with a context under "context\x04message".
            key = f"{entry['msgctxt']}\x04{entry['msgid']}" if "msgctxt" in entry else entry["msgid"]
            messages[key] = entry["msgstr"]
    return messages


def write_mo(messages, path):
    keys = sorted(messages)
    ids = [key.encode("utf-8") for key in keys]
    strs = [messages[key].encode("utf-8") for key in keys]
    count = len(keys)
    start = 7 * 4
    ids_table, strs_table = start, start + count * 8
    data = strs_table + count * 8
    id_offsets, offset = [], data
    for value in ids:
        id_offsets.append((len(value), offset))
        offset += len(value) + 1
    str_offsets = []
    for value in strs:
        str_offsets.append((len(value), offset))
        offset += len(value) + 1
    output = struct.pack("Iiiiiii", 0x950412DE, 0, count, ids_table, strs_table, 0, 0)
    output += b"".join(struct.pack("ii", *item) for item in id_offsets)
    output += b"".join(struct.pack("ii", *item) for item in str_offsets)
    output += b"".join(value + b"\0" for value in ids)
    output += b"".join(value + b"\0" for value in strs)
    path.write_bytes(output)


class Command(BaseCommand):
    help = "Compile the .po catalogs in LOCALE_PATHS into .mo files without GNU gettext."

    def handle(self, *args, **options):
        sources = sorted(source for root in settings.LOCALE_PATHS for source in Path(root).glob("*/LC_MESSAGES/*.po"))
        if not sources:
            raise CommandError("No .po files found in LOCALE_PATHS.")
        for source in sources:
            messages = parse(source)
            write_mo(messages, source.with_suffix(".mo"))
            self.stdout.write(f"{source}: {len(messages) - ('' in messages)} messages")
