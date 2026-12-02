"""Historical analog forecasts for Atlas Earth minigame tournaments.

This first version uses weighted medians rather than a high-capacity ML model.
It excludes pre-tournament and unconfirmed event formats from active estimates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import log
from pathlib import Path
from statistics import median
from typing import Iterable, Sequence


TARGET_POSITIONS = (25, 50, 100, 500, 1500)
ARCHIVED_GAMES = frozenset({"Racer(V)", "Fishing(V)"})
ACTIVE_GAMES = frozenset(
    {"Racer", "Fishing", "Golf", "Golf (V)", "Warship", "Bowling"}
)
SPECIAL_GAMES = frozenset({"Racer", "Fishing", "Golf", "Golf (V)", "Warship", "Bowling", "Fishing(V)", "Racer(V)"})
REGULAR_GAMES = ACTIVE_GAMES | {"Golf (V)"}
NORMAL_EVENT_WEEKDAYS = frozenset({0, 1, 3, 6})  # Monday, Tuesday, Thursday, Sunday
TOURNAMENT_DURATION_MINUTES = 12 * 60
GAME_ROTATION = ("Racer", "Fishing", "Golf", "Warship", "Bowling")
ROTATION_ANCHOR_DATE = date(2026, 4, 5)
ROTATION_ANCHOR_GAME = "Warship"
GOLF_V_LAST_REGULAR_DATE = date(2026, 12, 3)


@dataclass(frozen=True)
class GameRecord:
    game: str
    event_date: date
    position: int
    victories: int
    total_coins: int
    coins_earned: int
    played_minutes: float | None
    duration_minutes: int
    player: str | None
    losses: int | None = None
    activity_phase: str | None = None
    event_format: str | None = None
    archived: bool = False

    @property
    def event_key(self) -> tuple[date, str]:
        return self.event_date, self.game


def _as_date(value: date | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError("date must use YYYY-MM-DD or DD-MM-YYYY")


def is_last_saturday(value: date | str) -> bool:
    event_date = _as_date(value)
    return event_date.weekday() == 5 and (event_date + timedelta(days=7)).month != event_date.month


def expected_regular_game(value: date | str) -> str:
    """Return the game assigned by the confirmed tournament rotation."""
    event_date = _as_date(value)
    if event_date.weekday() not in NORMAL_EVENT_WEEKDAYS:
        raise ValueError("Los torneos regulares se juegan lunes, martes, jueves y domingo.")

    game_index = GAME_ROTATION.index(ROTATION_ANCHOR_GAME)
    current = ROTATION_ANCHOR_DATE
    if event_date > current:
        while current < event_date:
            current += timedelta(days=1)
            if current.weekday() in NORMAL_EVENT_WEEKDAYS:
                game_index = (game_index + 1) % len(GAME_ROTATION)
    else:
        while current > event_date:
            if current.weekday() in NORMAL_EVENT_WEEKDAYS:
                game_index = (game_index - 1) % len(GAME_ROTATION)
            current -= timedelta(days=1)
    game = GAME_ROTATION[game_index]
    if game == "Golf" and event_date <= GOLF_V_LAST_REGULAR_DATE:
        return "Golf (V)"
    return game


def infer_event_duration_minutes(value: date | str, game: str) -> int:
    event_date = _as_date(value)
    if game not in REGULAR_GAMES:
        raise ValueError(f"{game} no es un juego de torneo regular.")
    if is_last_saturday(event_date):
        raise ValueError("Los sábados tienen torneos especiales, no torneos regulares.")
    if event_date.weekday() not in NORMAL_EVENT_WEEKDAYS:
        raise ValueError("Los torneos regulares se juegan lunes, martes, jueves y domingo.")
    expected_game = expected_regular_game(event_date)
    if game != expected_game:
        raise ValueError(
            f"El {event_date:%d/%m/%Y} corresponde a {expected_game}, no a {game}."
        )
    return TOURNAMENT_DURATION_MINUTES


def load_records(file_path: str | Path) -> list[GameRecord]:
    """Read the whitespace-delimited registro_juegos.txt without changing it."""
    records: list[GameRecord] = []
    with Path(file_path).open("r", encoding="utf-8-sig") as source:
        header = source.readline().split()
        expected = [
            "Juego", "Fecha", "Posicion", "Victorias", "MonedasTotales",
            "MonedasGanadas", "TiempoJugado(min)", "Duracion(min)", "Jugador",
        ]
        if header != expected:
            raise ValueError("registro_juegos.txt has an unexpected header")

        for line_number, line in enumerate(source, start=2):
            if not line.strip():
                continue
            fields = line.split()
            if len(fields) != len(expected):
                raise ValueError(f"invalid field count on line {line_number}")

            game, raw_date, position, victories, pool, payout, played, duration, player = fields
            event_date = _as_date(raw_date)
            if game == "Golf" and event_date <= GOLF_V_LAST_REGULAR_DATE:
                game = "Golf (V)"
            duration_value = None if duration.upper() == "NA" else int(duration)
            if duration_value is None:
                duration_value = infer_event_duration_minutes(event_date, game)
            records.append(
                GameRecord(
                    game=game,
                    event_date=event_date,
                    position=int(position),
                    victories=int(victories),
                    total_coins=int(pool),
                    coins_earned=int(payout),
                    played_minutes=None if played.upper() == "NA" else float(played),
                    duration_minutes=duration_value,
                    player=None if player.upper() == "NA" else player,
                )
            )
    return records


def _active_records(records: Iterable[GameRecord]) -> list[GameRecord]:
    return [
        record for record in records
        if record.game not in ARCHIVED_GAMES
        and not record.archived
        and record.event_format not in {"legacy", "saturday_global"}
        and record.game in ACTIVE_GAMES
        and record.duration_minutes == TOURNAMENT_DURATION_MINUTES
        and not is_last_saturday(record.event_date)
        and 4 <= record.position <= 1500
    ]


def _events(records: Iterable[GameRecord]) -> list[dict[str, object]]:
    grouped: dict[tuple[date, str], list[GameRecord]] = {}
    for record in _active_records(records):
        if record.game not in ACTIVE_GAMES:
            continue
        grouped.setdefault(record.event_key, []).append(record)

    events: list[dict[str, object]] = []
    for (event_date, game), event_records in grouped.items():
        pools = {record.total_coins for record in event_records}
        durations = {record.duration_minutes for record in event_records}
        if len(pools) != 1 or len(durations) != 1:
            raise ValueError(f"inconsistent event-level data for {game} on {event_date}")
        events.append(
            {
                "date": event_date,
                "game": game,
                "pool": pools.pop(),
                "duration": durations.pop(),
                "records": event_records,
            }
        )
    return sorted(events, key=lambda event: (event["date"], event["game"]))


def _weighted_quantile(values: Sequence[tuple[float, float]], quantile: float) -> float:
    if not values:
        raise ValueError("cannot summarize an empty sample")
    ordered = sorted(values, key=lambda pair: pair[0])
    total_weight = sum(weight for _, weight in ordered)
    threshold = total_weight * quantile
    cumulative = 0.0
    for value, weight in ordered:
        cumulative += weight
        if cumulative >= threshold:
            return value
    return ordered[-1][0]


def _day_weight(past_date: date, target_date: date) -> float:
    return 1 / (1 + abs(past_date.day - target_date.day) / 8)


def _recency_weight(past_date: date, target_date: date, half_life_days: int | None) -> float:
    if half_life_days is None:
        return 1.0
    if half_life_days <= 0:
        raise ValueError("recency half-life must be positive")
    return 2 ** (-max(0, (target_date - past_date).days) / half_life_days)


def _pool_weight(past_pool: int, target_pool: float) -> float:
    if past_pool <= 0 or target_pool <= 0:
        return 1.0
    return 1 / (1 + abs(log(past_pool / target_pool)))


def _duration_subset(
    events: Sequence[dict[str, object]], target_duration: int
) -> tuple[list[dict[str, object]], bool]:
    nearest_difference = min(abs(int(event["duration"]) - target_duration) for event in events)
    selected = [
        event for event in events
        if abs(int(event["duration"]) - target_duration) == nearest_difference
    ]
    return selected, nearest_difference != 0


def _confidence(sample_count: int, duration_mismatch: bool) -> str:
    if duration_mismatch or sample_count < 5:
        return "baja"
    if sample_count < 12:
        return "media"
    return "alta"


def estimate_event_pool(
    records: Iterable[GameRecord],
    game: str,
    event_date: date | str,
    duration_minutes: int | None = None,
    recency_half_life_days: int | None = None,
) -> dict[str, int | float | str | bool]:
    """Estimate the event pool from one historical row per comparable event."""
    target_date = _as_date(event_date)
    if game in ARCHIVED_GAMES:
        raise ValueError(f"{game} is archived and excluded from active predictions")
    if game not in ACTIVE_GAMES:
        raise ValueError(f"unknown active game: {game}")
    expected_duration = infer_event_duration_minutes(target_date, game)
    target_duration = duration_minutes or expected_duration
    if target_duration != expected_duration:
        raise ValueError("Solo se admiten torneos regulares confirmados de 12 horas.")
    history = [event for event in _events(records) if event["game"] == game]
    history = [event for event in history if event["date"] < target_date]
    if not history:
        raise ValueError(f"no earlier active history available for {game}")

    comparable, duration_mismatch = _duration_subset(history, target_duration)
    weighted = [
        (
            float(event["pool"]) * target_duration / int(event["duration"]),
            _day_weight(event["date"], target_date)
            * _recency_weight(event["date"], target_date, recency_half_life_days),
        )
        for event in comparable
    ]
    central = _weighted_quantile(weighted, 0.5)
    lower = _weighted_quantile(weighted, 0.2)
    upper = _weighted_quantile(weighted, 0.8)
    if duration_mismatch:
        lower = min(lower, central * 0.8)
        upper = max(upper, central * 1.2)
    return {
        "estimated_coins": round(central),
        "lower_estimate": round(lower),
        "upper_estimate": round(upper),
        "sample_events": len(comparable),
        "duration_mismatch": duration_mismatch,
        "confidence": _confidence(len(comparable), duration_mismatch),
    }


def estimate_victories_for_position(
    records: Iterable[GameRecord],
    game: str,
    target_position: int,
    target_pool: float,
    event_date: date | str,
    duration_minutes: int,
    recency_half_life_days: int | None = None,
) -> dict[str, int | float | str | bool]:
    """Estimate wins using weighted historical analogs grouped by event."""
    if target_position not in TARGET_POSITIONS:
        raise ValueError(f"target_position must be one of {TARGET_POSITIONS}")
    if game in ARCHIVED_GAMES or game not in ACTIVE_GAMES:
        raise ValueError(f"{game} is not an active prediction category")

    target_date = _as_date(event_date)
    if duration_minutes != infer_event_duration_minutes(target_date, game):
        raise ValueError("Solo se admiten torneos regulares confirmados de 12 horas.")
    history = [event for event in _events(records) if event["game"] == game]
    history = [event for event in history if event["date"] < target_date]
    if not history:
        raise ValueError(f"no earlier active history available for {game}")

    exact_history = [
        event for event in history
        if any(record.position == target_position for record in event["records"])
    ]
    if target_position == 1500 and exact_history:
        # Validation favors an exact-rank historical median over extrapolation
        # from other ranks for this sparsely sampled tail threshold.
        comparable = exact_history
        duration_mismatch = not any(
            int(event["duration"]) == duration_minutes for event in exact_history
        )
    else:
        comparable, duration_mismatch = _duration_subset(history, duration_minutes)
    has_exact_positions = any(
        any(record.position == target_position for record in event["records"])
        for event in comparable
    )
    event_estimates: list[tuple[float, float]] = []
    exact_position_events = 0
    for event in comparable:
        event_records = event["records"]
        assert isinstance(event_records, list)
        exact_records = [
            record for record in event_records if record.position == target_position
        ]
        if exact_records:
            exact_position_events += 1
            nearby = [(float(record.victories), 1.0) for record in exact_records]
            best_position_weight = 1.0
        else:
            if has_exact_positions:
                continue
            nearby = []
            for record in event_records:
                if record.position < 4 or record.position > 1500:
                    continue
                position_weight = 1 / (
                    1 + 2 * abs(log(record.position / target_position))
                )
                nearby.append((float(record.victories), position_weight))
            best_position_weight = max(
                (weight for _, weight in nearby), default=0.0
            )
        if not nearby:
            continue

        source_duration = int(event["duration"])
        duration_factor = duration_minutes / source_duration
        event_wins = _weighted_quantile(nearby, 0.5) * duration_factor
        if target_position == 1500 and exact_records:
            # The rank-matched median is more reliable than event similarity
            # weights for this sparsely sampled tail threshold.
            event_weight = 1.0
        else:
            event_weight = (
                best_position_weight
                * _pool_weight(int(event["pool"]), target_pool)
                * _day_weight(event["date"], target_date)
                * _recency_weight(event["date"], target_date, recency_half_life_days)
            )
        event_estimates.append((event_wins, event_weight))

    if not event_estimates:
        raise ValueError(f"no usable rank observations for {game}")
    central_victories = (
        median(value for value, _ in event_estimates)
        if target_position == 1500 and exact_position_events
        else _weighted_quantile(event_estimates, 0.5)
    )
    lower_estimate = _weighted_quantile(event_estimates, 0.2)
    upper_estimate = _weighted_quantile(event_estimates, 0.8)
    if duration_mismatch:
        lower_estimate = min(lower_estimate, central_victories * 0.8)
        upper_estimate = max(upper_estimate, central_victories * 1.2)
    return {
        "estimated_victories": round(central_victories),
        "lower_estimate": round(lower_estimate),
        "upper_estimate": round(upper_estimate),
        "sample_events": len(event_estimates),
        "exact_position_events": exact_position_events,
        "duration_mismatch": duration_mismatch,
        "confidence": _confidence(exact_position_events, duration_mismatch),
    }


def predict_event(
    records: Iterable[GameRecord],
    game: str,
    event_date: date | str,
    player: str | None = None,
    duration_minutes: int | None = None,
    recency_half_life_days: int | None = None,
) -> dict[str, object]:
    """Forecast the pool and wins thresholds for a regular 12-hour tournament."""
    records = list(records)
    target_date = _as_date(event_date)
    expected_duration = infer_event_duration_minutes(target_date, game)
    duration = duration_minutes or expected_duration
    if duration != expected_duration or duration != TOURNAMENT_DURATION_MINUTES:
        raise ValueError("Solo se predicen torneos regulares confirmados de 12 horas.")
    pool = estimate_event_pool(records, game, target_date, duration, recency_half_life_days)
    raw_thresholds = {
        position: estimate_victories_for_position(
            records,
            game,
            position,
            float(pool["estimated_coins"]),
            target_date,
            duration,
            recency_half_life_days,
        )
        for position in TARGET_POSITIONS
    }

    # More wins should be needed for a better (numerically smaller) position.
    thresholds: dict[int, dict[str, object]] = {}
    previous_wins = float("inf")
    for position in TARGET_POSITIONS:
        item = raw_thresholds[position]
        wins = min(int(item["estimated_victories"]), previous_wins)
        previous_wins = wins
        thresholds[position] = {
            **item,
            "estimated_victories": wins,
        }

    return {
        "game": game,
        "date": target_date.isoformat(),
        "duration_minutes": duration,
        "pool": pool,
        "thresholds": thresholds,
    }


def _mae(errors: Sequence[float]) -> float | None:
    return sum(abs(error) for error in errors) / len(errors) if errors else None


def backtest_by_event(
    records: Iterable[GameRecord], min_prior_events: int = 1,
    recency_half_life_days: int | None = None,
) -> dict[str, object]:
    """Chronologically backtest pool and exact-threshold wins by whole event."""
    all_records = _active_records(records)
    events = _events(all_records)
    pool_errors: list[float] = []
    last_pool_errors: list[float] = []
    historical_pool_errors: list[float] = []
    victory_errors: dict[int, list[float]] = {position: [] for position in TARGET_POSITIONS}
    exact_position_errors: dict[int, list[float]] = {
        position: [] for position in TARGET_POSITIONS
    }
    baseline_victory_errors: dict[int, list[float]] = {
        position: [] for position in TARGET_POSITIONS
    }
    predictions: list[dict[str, object]] = []

    for event in events:
        event_date = event["date"]
        history = [record for record in all_records if record.event_date < event_date]
        prior_event_count = len(_events(history))
        if prior_event_count < min_prior_events:
            continue

        game = str(event["game"])
        duration = int(event["duration"])
        prior_game_events = [
            previous for previous in events
            if previous["game"] == game and previous["date"] < event_date
        ]
        if not prior_game_events:
            continue
        try:
            pool_forecast = estimate_event_pool(
                history, game, event_date, duration, recency_half_life_days
            )
        except ValueError:
            continue
        actual_pool = int(event["pool"])
        pool_errors.append(float(pool_forecast["estimated_coins"]) - actual_pool)
        last_pool_errors.append(
            float(prior_game_events[-1]["pool"]) - actual_pool
        )
        historical_pool_errors.append(
            float(median([int(previous["pool"]) for previous in prior_game_events]))
            - actual_pool
        )
        event_rows = event["records"]
        assert isinstance(event_rows, list)
        observed_thresholds: dict[int, list[int]] = {position: [] for position in TARGET_POSITIONS}

        for record in event_rows:
            if record.position in observed_thresholds:
                observed_thresholds[record.position].append(record.victories)

        threshold_results: dict[int, dict[str, int | float]] = {}
        for position, observed in observed_thresholds.items():
            if not observed:
                continue
            try:
                forecast = estimate_victories_for_position(
                    history,
                    game,
                    position,
                    float(pool_forecast["estimated_coins"]),
                    event_date,
                    duration,
                    recency_half_life_days,
                )
            except ValueError:
                continue
            actual = round(median(observed))
            error = float(forecast["estimated_victories"] - actual)
            victory_errors[position].append(error)
            if int(forecast["exact_position_events"]) > 0:
                exact_position_errors[position].append(error)
            historical_rank_values = [
                record.victories
                for previous in prior_game_events
                for record in previous["records"]
                if record.position == position
            ]
            if historical_rank_values:
                baseline_victory_errors[position].append(
                    float(median(historical_rank_values) - actual)
                )
            threshold_results[position] = {
                "actual": actual,
                "estimated": int(forecast["estimated_victories"]),
                "error": error,
            }

        predictions.append(
            {
                "date": event_date.isoformat(),
                "game": game,
                "duration_minutes": duration,
                "pool_actual": actual_pool,
                "pool_estimated": int(pool_forecast["estimated_coins"]),
                "thresholds": threshold_results,
            }
        )

    return {
        "evaluated_events": len(predictions),
        "pool_mae": _mae(pool_errors),
        "last_same_game_pool_mae": _mae(last_pool_errors),
        "historical_same_game_median_pool_mae": _mae(historical_pool_errors),
        "victory_mae_by_position": {
            position: _mae(errors) for position, errors in victory_errors.items()
        },
        "victory_sample_count_by_position": {
            position: len(errors) for position, errors in victory_errors.items()
        },
        "exact_position_victory_mae_by_position": {
            position: _mae(errors) for position, errors in exact_position_errors.items()
        },
        "exact_position_sample_count_by_position": {
            position: len(errors) for position, errors in exact_position_errors.items()
        },
        "historical_same_position_victory_mae": {
            position: _mae(errors)
            for position, errors in baseline_victory_errors.items()
        },
        "predictions": predictions,
    }


def compare_recency_scenarios(
    records: Iterable[GameRecord],
    half_lives_days: Sequence[int] = (30, 60, 90),
    min_prior_events: int = 1,
) -> dict[str, dict[str, object]]:
    """Compare current weighting with recent-data half-life alternatives chronologically."""
    record_list = list(records)
    scenarios: dict[str, dict[str, object]] = {
        "actual": backtest_by_event(record_list, min_prior_events, None)
    }
    for half_life in half_lives_days:
        if half_life <= 0:
            raise ValueError("recency half-life must be positive")
        scenarios[f"{half_life}_dias"] = backtest_by_event(
            record_list, min_prior_events, half_life
        )
    return scenarios
