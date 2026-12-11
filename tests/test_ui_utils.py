"""Форматирование дат и длительностей — на языке интерфейса."""

import datetime

from i18n import Locale
from ui_utils import fmt_duration, fmt_ts


def test_dates_and_durations_follow_ui_language():
    ts = datetime.datetime(2026, 5, 3, 14, 7).timestamp()
    ru, en = Locale.load("ru"), Locale.load("en")
    assert fmt_ts(ts, ru) == "03 мая 2026  14:07"
    assert fmt_ts(ts, en) == "03 May 2026  14:07"
    assert fmt_ts(None, en) == "—"
    assert fmt_duration(0 + 1000, 1045, en) == "  •  45s"
    assert fmt_duration(1000, 1000 + 125, ru) == "  •  2 мин 5 с"
    assert fmt_duration(1000, None, ru) == ""
