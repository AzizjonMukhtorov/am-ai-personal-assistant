"""Send the encrypted copy of the database to the owner in Telegram (F-59).

python -m app.backup_send assistant-YYYY-MM-DD.dump.gpg [SIZE] < the file

scripts/backup.sh runs it inside the container of the bot, so the token stays there. It is
a second process next to the working bot: it imports neither the bot nor the database and
calls `sendDocument` over plain HTTP, since aiogram alone would take some 150 MB more of
the memory of the server. The last line it prints is what gets into the log of the backup;
the token is never in it.

SIZE is the length of the file in bytes: a transfer into the container that broke off halfway
is noticed by it. An older backup.sh does not give it.
"""

import asyncio
import re
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError

from app.config import Settings, get_settings

API_URL = "https://api.telegram.org"
# The largest file a bot may send: 50 MB.
SIZE_LIMIT = 50_000_000
# A passing error is tried again after these pauses.
PAUSES_S = (3.0, 10.0)
# A longer wait asked by Telegram is not made: the next backup sends a newer copy.
RETRY_AFTER_MAX_S = 30.0
REQUEST_TIMEOUT_S = 90.0
# All the tries together; backup.sh waits a little longer (BACKUP_SEND_SECONDS).
DEADLINE_S = 150.0

_NAME = re.compile(r"assistant-(\d{4})-(\d\d)-(\d\d)\.dump\.gpg")


class NotSent(Exception):
    """The reason, in one line, for the log."""


class _TryAgain(NotSent):
    def __init__(self, reason: str, pause: float | None = None) -> None:
        super().__init__(reason)
        self.pause = pause


def day_of(name: str) -> date:
    found = _NAME.fullmatch(name)
    if not found:
        raise NotSent("the name is not that of a copy of backup.sh")
    try:
        return date(*map(int, found.groups()))
    except ValueError:
        raise NotSent("the name of the copy has no real date") from None


def check(data: bytes, size: str | None = None) -> None:
    """Refuse everything that is not a whole file encrypted by `gpg --symmetric`."""
    if not data:
        raise NotSent("the file is empty")
    if len(data) > SIZE_LIMIT:
        raise NotSent("the file is larger than 50 MB, the most a bot may send")
    if size is not None and size != str(len(data)):
        raise NotSent(f"only a part of the file came: {len(data)} bytes of {size}")
    # OpenPGP: the session key made from the passphrase (packet 3), right after it the
    # encrypted data (packet 18, or 20 of newer versions). A dump starts with PGDMP.
    encrypted = (
        len(data) > 2
        and data[0] in (0x8C, 0xC3)
        and data[2 + data[1] : 3 + data[1]] in (b"\xd2", b"\xd4")
    )
    if not encrypted:
        raise NotSent("this is not an encrypted file of gpg; it stays on the server")


def caption(day: date, made: datetime) -> str:
    """`day` is the date in the name, by the clock of the server; `made` is local time."""
    server_day = f"Дата в имени файла — по часам сервера: {day:%d.%m.%Y}.\n"
    return (
        f"Копия базы бота, сделана {made:%d.%m.%Y} в {made:%H:%M} ({made.tzinfo}).\n"
        f"{'' if made.date() == day else server_day}"
        "Без пароля копий из вашего менеджера паролей её не открыть.\n"
        "Как восстановить: docs/SETUP.md, «Копия из Telegram»."
    )


async def _post(
    http: httpx.AsyncClient, token: str, chat: int, name: str, data: bytes, text: str
) -> None:
    try:
        response = await http.post(
            f"{API_URL}/bot{token}/sendDocument",
            data={
                "chat_id": str(chat),
                "caption": text,
                "disable_notification": "true",
            },
            files={"document": (name, data, "application/octet-stream")},
        )
    except httpx.HTTPError as error:
        # Only the kind of the error: its text may hold the address with the token.
        raise _TryAgain(f"no connection to Telegram ({type(error).__name__})") from None
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        answer = {}
    if response.is_success and answer.get("ok"):
        return
    description = str(answer.get("description", "no description")).replace(token, "***")
    reason = f"Telegram refused: {response.status_code} {' '.join(description.split())}"
    if response.status_code >= 500:
        raise _TryAgain(reason)
    if response.status_code == 429:
        parameters = answer.get("parameters")
        wait = parameters.get("retry_after") if isinstance(parameters, dict) else None
        if isinstance(wait, int) and wait <= RETRY_AFTER_MAX_S:
            raise _TryAgain(reason, wait)
    raise NotSent(reason)


async def send(settings: Settings, name: str, data: bytes) -> None:
    token = settings.telegram_bot_token.get_secret_value()
    chat = settings.owner_telegram_id
    # backup.sh sends the copy right after it has made it.
    text = caption(day_of(name), datetime.now(UTC).astimezone(ZoneInfo(settings.default_timezone)))
    last = "Telegram did not answer in time"
    try:
        async with asyncio.timeout(DEADLINE_S):
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S, trust_env=False) as http:
                for pause in (*PAUSES_S, None):
                    try:
                        return await _post(http, token, chat, name, data, text)
                    except _TryAgain as error:
                        if pause is None:
                            raise
                        last = str(error)
                        await asyncio.sleep(pause if error.pause is None else error.pause)
    except TimeoutError:
        raise NotSent(f"Telegram did not answer in time; before that: {last}") from None


def _read() -> bytes:
    """The file from the standard input, at most one byte over the limit."""
    data = sys.stdin.buffer.read(SIZE_LIMIT + 1)
    # The rest is read too, so that the other end of the pipe does not fail.
    while sys.stdin.buffer.read(1 << 20):
        pass
    return data


def main(argv: Sequence[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else list(argv)
    try:
        if len(arguments) not in (1, 2):
            raise NotSent("usage: python -m app.backup_send NAME [SIZE] < FILE")
        data = _read()
        settings = get_settings()
        if not settings.backup_to_telegram:
            print("sending to Telegram is switched off (BACKUP_TO_TELEGRAM)")
            return 0
        name = arguments[0]
        day_of(name)
        check(data, *arguments[1:])
        asyncio.run(send(settings, name, data))
    except NotSent as error:
        print(error, file=sys.stderr)
        return 1
    except ValidationError as error:
        fields = ", ".join(str(item["loc"][0]) for item in error.errors() if item["loc"])
        print(f"the settings of the bot are not valid: {fields}", file=sys.stderr)
        return 1
    except Exception as error:  # noqa: BLE001 - a traceback could show the address with the token
        print(f"unexpected error: {type(error).__name__}", file=sys.stderr)
        return 1
    print(f"sent to Telegram: {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
