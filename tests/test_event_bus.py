"""EventBus: порядок, изоляция сбоев подписчиков, отписка во время рассылки
(план 3, шаг 9.0)."""

import logging
from dataclasses import dataclass

from events import EventBus


@dataclass(frozen=True)
class Ping:
    n: int = 0


@dataclass(frozen=True)
class Pong:
    pass


@dataclass(frozen=True)
class LoudPing(Ping):
    pass


def test_handlers_run_in_subscription_order_for_their_type_only():
    bus, calls = EventBus(), []
    bus.on(Ping, lambda e: calls.append(("a", e.n)))
    bus.on(Pong, lambda e: calls.append(("pong",)))
    bus.on(Ping, lambda e: calls.append(("b", e.n)))
    bus.emit(Ping(1))
    assert calls == [("a", 1), ("b", 1)]
    calls.clear()
    bus.emit(LoudPing(2))           # подтип — свой тип, подписчики Ping его не видят
    assert calls == []


def test_failing_handler_does_not_stop_the_others(caplog):
    bus, calls = EventBus(), []

    def broken(_e):
        raise RuntimeError("boom")

    bus.on(Ping, broken)
    bus.on(Ping, lambda e: calls.append(e.n))
    with caplog.at_level(logging.ERROR):
        bus.emit(Ping(7))
    assert calls == [7]
    assert "Event handler failed for Ping" in caplog.text


def test_unsubscribe_during_dispatch_uses_a_snapshot():
    """Рассылка идёт по снимку подписчиков: отписка и подписка внутри
    обработчика не ломают обход и действуют со следующего события."""
    bus, calls = EventBus(), []
    unsubs = {}

    def first(e):
        calls.append(("first", e.n))
        unsubs["first"]()                       # отписывает себя
        unsubs["second"]()                      # и следующего
        bus.on(Ping, lambda ev: calls.append(("late", ev.n)))

    unsubs["first"] = bus.on(Ping, first)
    unsubs["second"] = bus.on(Ping, lambda e: calls.append(("second", e.n)))
    bus.emit(Ping(1))
    assert calls == [("first", 1), ("second", 1)]
    calls.clear()
    bus.emit(Ping(2))
    assert calls == [("late", 2)]


def test_unsubscribe_is_idempotent(caplog):
    """Повторная отписка (dispose дважды) — ничего не делает и не пишет
    ошибку в журнал; одинаковый обработчик, подписанный дважды, снимается
    по одному."""
    bus, calls = EventBus(), []

    def handler(e):
        calls.append(e.n)

    first = bus.on(Ping, handler)
    bus.on(Ping, handler)
    with caplog.at_level(logging.ERROR):
        first()
        first()
    bus.emit(Ping(3))
    assert calls == [3]
    assert "Unsubscribe failed" not in caplog.text
