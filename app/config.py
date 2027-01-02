"""Application settings read from the environment and `.env`.

Secrets are only read here and kept as `SecretStr`, so they never show up in
logs or reprs. See docs/SETUP.md for the variable list.
"""

import re
from datetime import time
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Telegram accepts 1-256 characters of A-Z, a-z, 0-9, _ and -; the minimum length
# keeps the secret from being guessable. `openssl rand -hex 32` gives 64 characters.
WEBHOOK_SECRET_MIN_LENGTH = 16
WEBHOOK_SECRET_PATTERN = re.compile(rf"[A-Za-z0-9_-]{{{WEBHOOK_SECRET_MIN_LENGTH},256}}")

# Time zone of a new user unless DEFAULT_TIMEZONE says otherwise, and of a user whose
# settings do not name a valid one.
DEFAULT_TIMEZONE = "Asia/Dushanbe"

# Due dates outside this window are treated as a parsing mistake and rejected.
DUE_MAX_PAST_DAYS = 365
DUE_MAX_FUTURE_DAYS = 5 * 365

# The AI sees at most this many recent dialog messages, none older than the window.
DIALOG_HISTORY_LIMIT = 10
DIALOG_HISTORY_WINDOW_MINUTES = 30

# After this long the question "к какому сроку?" is no longer expected to be answered.
DUE_QUESTION_WINDOW_MINUTES = 30

# User data in the system prompt: items per list, aliases per item, text lengths.
# Names may come from forwarded messages, so they are kept short and on one line.
PROMPT_MAX_ITEMS = 50
PROMPT_MAX_ALIASES = 10
PROMPT_MAX_NAME_LENGTH = 80
PROMPT_MAX_DESCRIPTION_LENGTH = 200

# A bot may delete a message of a private chat only this long after it was sent.
TELEGRAM_DELETE_HOURS = 48

# Changing more tasks than this at once needs the confirm button.
BULK_CONFIRM_THRESHOLD = 5

# How long a pending action waits for the confirm button.
PENDING_TTL_MINUTES = 15
# The question who a draft is for stays in the chat till it is answered, so it waits longer.
RECIPIENT_CHOICE_TTL_HOURS = 24
# Drafts of messages: the longest text (one Telegram message), the longest link of a
# button (Telegram names no limit) and the most recipients offered to choose from.
DRAFT_TEXT_MAX = 4096
DRAFT_URL_MAX = 4096
DRAFT_CHOICES_MAX = 8
# A delayed message that comes this much after its time says that it is late.
DELAYED_LATE_MINUTES = 5
# One that Telegram does not take is tried every minute this many times, then less often.
DELAYED_OFTEN_TRIES = 10
DELAYED_RARE_MINUTES = 15

# Most projects listed under «Выбрать из существующих».
PROJECT_PICK_LIMIT = 20

# Longest name or alias of a recipient, and most aliases of one.
RECIPIENT_NAME_MAX = 100
RECIPIENT_ALIASES_MAX = 10

# Longest name of a project the bot offers to create, in characters.
PROJECT_NAME_MAX = 100

# Most aliases of one project: the model's context shows no more (PROMPT_MAX_ALIASES).
PROJECT_ALIASES_MAX = 10

# Longest project description: the confirm message with it fits Telegram.
PROJECT_DESCRIPTION_MAX = 1000

# Most tasks a text search returns.
SEARCH_LIMIT = 20

# Most tasks shown in one list: with their buttons they fit one Telegram message.
TASK_LIST_LIMIT = 20

# Local time of the morning briefing, for a user without settings.
DEFAULT_MORNING_TIME = time(8, 0)

# Local time of the evening messages, for a user without settings.
DEFAULT_EVENING_TIME = time(20, 0)
# The evening briefing may not be earlier in the day (the owner's decision, F-47).
EVENING_EARLIEST = time(5, 0)
# Same as the database defaults: Sunday (ISO weekday) evening.
DEFAULT_WEEKLY_REPORT_WEEKDAY = 7
DEFAULT_WEEKLY_REPORT_TIME = time(19, 0)
# Same as the database defaults: the 1st of the month in the morning.
DEFAULT_MONTHLY_REPORT_DAY = 1
DEFAULT_MONTHLY_REPORT_TIME = time(9, 0)

# Minutes before a task with a time, for a user without settings.
DEFAULT_REMINDER_MINUTES = 30

# A reminder missed for longer (the bot was off) is not sent late.
REMINDER_LATE_MINUTES = 60

# Outgoing changes to Notion (F-50). Between two requests, to stay at about 3 a second.
NOTION_REQUEST_INTERVAL_S = 0.34
# Delay before a failed change is sent again; it doubles up to the maximum.
NOTION_RETRY_FIRST_S = 5
NOTION_RETRY_MAX_S = 600
# The maximum for a change Notion refuses: the same request will hardly be taken. Also the
# longest wait asked for by Notion that is believed.
NOTION_RETRY_REFUSED_MAX_S = 24 * 60 * 60
# How long a change is refused before the owner is told, and the time between two such messages.
NOTION_TELL_AFTER_S = 24 * 60 * 60
NOTION_TELL_EVERY_S = 60 * 60
# A message waits for refusals that are to be told within this time, to name them as well.
NOTION_TELL_GATHER_S = 10 * 60
# How long a page that may have been created is given to appear in the search of Notion.
NOTION_FIND_AFTER_S = 60
# How often a page in the trash is asked about, whose new field is still to be filled.
NOTION_PAGE_AWAY_S = 60 * 60
# How often the queue is looked at.
NOTION_QUEUE_IDLE_S = 5
# A due date without a time is the end of that day.
END_OF_DAY = time(23, 59, 59)

# How often Notion is asked for edits (F-51).
NOTION_POLL_INTERVAL_S = 150
# How far Notion's clock and ours may differ: every search by time reaches back so much.
NOTION_CLOCK_SKEW_S = 300
# How long the question whether to delete many tasks waits for the answer (F-52). Then, if
# their pages are still in the trash, it is asked anew.
NOTION_DELETION_TTL_S = 24 * 60 * 60
# Notion refuses a larger request.
NOTION_REQUEST_MAX_BYTES = 500_000

# Longest title of one task in a Telegram message. Notion gives titles of any length, and
# Telegram takes 4096 characters, counting an emoji as two. The stored title stays whole.
TITLE_SHOWN_MAX = 1000

# Longest text search query, in characters.
SEARCH_MAX_QUERY_LENGTH = 500

# Most tasks offered as `pick:` buttons when a text reference matches several.
TASK_PICK_LIMIT = 5
# Newest tasks whose titles are compared with a name that matches nothing exactly.
SIMILAR_SCAN = 1000

# The official prayer timetable of Tajikistan (F-60). The site is asked for new months once
# a day, with a pause between the requests.
PRAYER_LOAD_INTERVAL_S = 24 * 60 * 60
PRAYER_REQUEST_PAUSE_S = 1.0
# What failed is tried again after 10 and 30 minutes, then 1, 2, 4 and 8 hours. Together less
# than PRAYER_LOAD_INTERVAL_S: the rest of the day is waited after the last attempt.
PRAYER_RETRY_PAUSES_S = (600, 1800, 3600, 7200, 14400, 28800)
PRAYER_REQUEST_TIMEOUT_S = 30.0
# A month is about 8 KB; a much larger answer is not a month.
PRAYER_ANSWER_MAX_BYTES = 100_000
# Months kept around the current one. A year back stands in for a month not yet published.
PRAYER_MONTHS_BACK = 13
PRAYER_MONTHS_AHEAD = 2
# The time zone of the timetable.
PRAYER_TABLE_TIMEZONE = "Asia/Dushanbe"
# The jamaat a place starts with (specification, 3.12): minutes after the start of the
# prayer, or the time on the clocks of the place for Zuhr and Juma. No other place has any.
PRAYER_DEFAULT_JAMAAT: dict[str, dict[str, int | time]] = {
    "dushanbe": {
        "fajr": 24,
        "zuhr": time(13),
        "juma": time(13),
        "asr": 17,
        "maghrib": 0,
        "isha": 10,
    }
}
PRAYER_CORRECTION_MAX_MINUTES = 30
PRAYER_PAUSE_DAYS = (1, 3, 7)
# A prayer of a day this many days back can still be marked or made up.
PRAYER_MARK_DAYS = 7
# The first reminder comes this many minutes before the jamaat (F-64). With no jamaat it comes
# at the start of the prayer, and for Juma this long before the start of Zuhr.
PRAYER_REMINDER_LEAD_MINUTES = {
    "fajr": 5,
    "zuhr": 10,
    "juma": 30,
    "asr": 5,
    "maghrib": 5,
    "isha": 5,
}
# The second reminder (F-65) comes this many minutes before the end the table of the specification
# names: sunrise for Fajr, Asr for Zuhr and Juma, makruh for Asr, the end of Maghrib by the table.
PRAYER_SECOND_BEFORE_MINUTES = {"fajr": 30, "zuhr": 30, "juma": 30, "asr": 30, "maghrib": 15}
# For Isha it comes this long after the start, but not later than this on the clocks of the place.
# An Isha that begins after it has no second reminder.
PRAYER_SECOND_ISHA_AFTER_MINUTES = 120
PRAYER_SECOND_ISHA_LATEST = time(23, 30)
# On a day with preliminary times (the same day of last year) a reminder does not come earlier
# than this after the start, so that it does not come before the real start (the owner's
# decision, ADR-049). The largest difference of the same days of the tables of 2025 and 2026,
# a day to either side included: Fajr 16 (November), Asr 19 (November), Maghrib and Isha 7
# (December). Zuhr is 12:40 on all 730 days. One value of the site, Maghrib of 4 July 2025
# (20:22 between 20:02 and 20:02), is a misprint and is left out. Juma has no margin: it is
# meant to come before the prayer begins.
PRAYER_PRELIMINARY_MARGIN_MINUTES = {"fajr": 16, "zuhr": 0, "asr": 19, "maghrib": 7, "isha": 7}
# A geolocation this close to a stored one is the same place and keeps its jamaat.
PRAYER_SAME_PLACE_KM = 5.0

# System category of a task when neither the model nor a project names one.
FALLBACK_CATEGORY = "Personal"


def split_keys(value: str) -> list[str]:
    """`GROQ_API_KEY=key1,key2` holds several keys; spaces and empty items are dropped."""
    return [key.strip() for key in value.split(",") if key.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # `NAME=` in .env means "not set": required fields fail, optional ones get defaults.
        env_ignore_empty=True,
        # Validation errors must not echo rejected secret values.
        hide_input_in_errors=True,
    )

    # Telegram
    telegram_bot_token: SecretStr
    telegram_webhook_secret: SecretStr
    telegram_webhook_url: str | None = None
    owner_telegram_id: int

    # AI: each key variable may hold several keys separated by commas (ADR-015)
    groq_api_key: SecretStr
    gemini_api_key: SecretStr
    # Defaults are free-tier models; override in .env, see ADR-014.
    llm_model: str = "qwen/qwen3.8-27b"
    fallback_model: str = "gemini-2.5-flash"
    stt_model: str = "whisper-large-v3"

    # Notion (optional: the bot works without it)
    notion_token: SecretStr | None = None
    notion_parent_page_id: str | None = None

    # Database
    postgres_user: str
    postgres_password: SecretStr
    postgres_db: str
    database_url: SecretStr

    # The encrypted copy of the database sent to the owner in Telegram (F-59).
    backup_to_telegram: bool = True

    # General
    default_timezone: str = DEFAULT_TIMEZONE
    log_level: str = "INFO"

    @field_validator(
        "telegram_bot_token",
        "telegram_webhook_secret",
        "groq_api_key",
        "gemini_api_key",
        "postgres_password",
        "database_url",
    )
    @classmethod
    def _not_empty(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value():
            raise ValueError("must not be empty")
        return value

    @field_validator("notion_token")
    @classmethod
    def _stripped(cls, value: SecretStr | None) -> SecretStr | None:
        """Without a line break copied with the token; a blank one means "not set"."""
        token = value.get_secret_value().strip() if value is not None else ""
        return SecretStr(token) if token else None

    @field_validator("default_timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError):  # OSError: a directory, like Europe
            raise ValueError("must be an IANA time zone, e.g. Asia/Dushanbe") from None
        return value

    @field_validator("groq_api_key", "gemini_api_key")
    @classmethod
    def _has_keys(cls, value: SecretStr) -> SecretStr:
        if not split_keys(value.get_secret_value()):
            raise ValueError("must contain at least one key")
        return value

    @field_validator("telegram_webhook_secret")
    @classmethod
    def _valid_webhook_secret(cls, value: SecretStr) -> SecretStr:
        if not WEBHOOK_SECRET_PATTERN.fullmatch(value.get_secret_value()):
            raise ValueError(
                f"must be {WEBHOOK_SECRET_MIN_LENGTH}-256 characters of A-Z, a-z, 0-9, _ and -"
            )
        return value

    @property
    def groq_api_keys(self) -> list[str]:
        return split_keys(self.groq_api_key.get_secret_value())

    @property
    def gemini_api_keys(self) -> list[str]:
        return split_keys(self.gemini_api_key.get_secret_value())

    @property
    def notion_enabled(self) -> bool:
        return self.notion_token is not None and bool(self.notion_parent_page_id)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # required fields come from the environment
