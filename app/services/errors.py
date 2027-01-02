"""Typed service errors. User-facing texts are written by the bot, not here."""


class ServiceError(Exception):
    """Base class for errors a service raises on purpose."""


class NotFound(ServiceError):
    """The entity does not exist or belongs to another user."""


class NoMatch(NotFound):
    """A task named in words (`task_ref.query`) matches none of the user's tasks."""


class InvalidInput(ServiceError):
    """Arguments failed validation (unknown IDs, fields, dates out of range)."""


class TaskClosed(InvalidInput):
    """A reminder is asked for a task that is done or cancelled: it would never come."""


class NightEveningTime(InvalidInput):
    """The evening briefing is put between midnight and `EVENING_EARLIEST`."""


class JamaatOutOfBounds(InvalidInput):
    """A jamaat is put before its prayer begins or after its time is over."""


class MaghribBeforeSunset(InvalidInput):
    """A correction would put Maghrib before sunset."""


class NoPrayerTimes(InvalidInput):
    """The day has no prayer times at the place, so a jamaat cannot be checked."""


class PrayerNotStarted(InvalidInput):
    """A prayer is marked before its time has begun."""


class JumaNotFriday(InvalidInput):
    """Juma is marked on another day than a Friday."""


class TooOldToMark(InvalidInput):
    """The day is too far back for its prayers to be marked or unmarked."""


class PrayersDisabled(InvalidInput):
    """A prayer is marked while the prayers are switched off in the settings."""


class ProjectArchived(InvalidInput):
    """A project with this name exists in the archive."""


class ProjectExists(InvalidInput):
    """An active project already uses this name or alias."""


class UnknownProject(InvalidInput):
    """A search names a project that matches none of the user's active ones."""


class BadUsername(InvalidInput):
    """Not a Telegram @username or t.me address."""


class RecipientExists(InvalidInput):
    """A name, alias or @username already belongs to another recipient."""


class DraftTooLong(InvalidInput):
    """The text of a draft does not fit one Telegram message."""


class UnknownRecipient(InvalidInput):
    """No recipient has the name a message is drafted for."""


class NotVerbatim(InvalidInput):
    """The text the owner asked to keep word for word cannot be told apart in the message."""


class ForwardedOnly(ServiceError):
    """A forwarded text may only create tasks; any other call it proposes is refused."""


class NotSupported(ServiceError):
    """The call is valid but its feature is not built yet."""


class PendingExpired(ServiceError):
    """The confirmation window of a pending action has passed."""


class NotionNotConfigured(ServiceError):
    """NOTION_TOKEN or NOTION_PARENT_PAGE_ID is not set: the bot works without Notion."""


class ConfirmationRequired(ServiceError):
    """The action must be confirmed with a button before it runs."""
