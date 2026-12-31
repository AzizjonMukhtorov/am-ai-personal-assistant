"""The month of Ramadan in the Umm al-Qura calendar of Saudi Arabia.

Python has no such calendar, so the first and last days are written out. They come from
the `islamic-umalqura` calendar of ICU; the ends of 1447 and 1448, 1455 and the start of 1465
agree with the AlAdhan API (`calendarMethod=HJCoSA`).
"""

from datetime import date

RAMADAN: tuple[tuple[date, date], ...] = tuple(
    (date.fromisoformat(first), date.fromisoformat(last))
    for first, last in (
        ("2026-02-18", "2026-03-19"),
        ("2027-02-08", "2027-03-08"),
        ("2028-01-28", "2028-02-25"),
        ("2029-01-16", "2029-02-13"),
        ("2030-01-05", "2030-02-03"),
        ("2030-12-26", "2031-01-23"),
        ("2031-12-16", "2032-01-13"),
        ("2032-12-04", "2033-01-02"),
        ("2033-11-23", "2033-12-22"),
        ("2034-11-12", "2034-12-11"),
        ("2035-11-01", "2035-11-30"),
        ("2036-10-21", "2036-11-18"),
        ("2037-10-10", "2037-11-08"),
        ("2038-09-30", "2038-10-28"),
        ("2039-09-19", "2039-10-18"),
        ("2040-09-08", "2040-10-06"),
        ("2041-08-28", "2041-09-26"),
        ("2042-08-17", "2042-09-15"),
        ("2043-08-06", "2043-09-04"),
        ("2044-07-26", "2044-08-23"),
        ("2045-07-16", "2045-08-13"),
        ("2046-07-05", "2046-08-03"),
        ("2047-06-25", "2047-07-23"),
        ("2048-06-13", "2048-07-12"),
        ("2049-06-02", "2049-07-01"),
        ("2050-05-22", "2050-06-20"),
    )
)


def is_ramadan(day: date) -> bool:
    """False after the last year written out."""
    return any(first <= day <= last for first, last in RAMADAN)
