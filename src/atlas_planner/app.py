"""Mobile-first PWA prototype for Atlas Earth estimates."""

from __future__ import annotations

import asyncio
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import flet as ft

from .atlas_income import (
    AVERAGE_DAYS_PER_MONTH,
    RARITIES,
    calculate_income,
    optimize_purchase_plan,
    recommend_savings_targets,
    simulate_purchase,
)
from .auth_session import clear_refresh_token, load_refresh_token, store_refresh_token
from .minigame_model import (
    ACTIVE_GAMES,
    GameRecord,
    GOLF_V_LAST_REGULAR_DATE,
    TARGET_POSITIONS,
    NORMAL_EVENT_WEEKDAYS,
    expected_regular_game,
    compare_recency_scenarios,
    infer_event_duration_minutes,
    load_records,
    predict_event,
)
from .supabase_api import SupabaseConfig, SupabaseError


INK = "#1F2A2E"
MUTED = "#667579"
CANVAS = "#F2F6F5"
SURFACE = "#FFFFFF"
TEAL = "#087F72"
AMBER = "#C77B14"
RED = "#A83B3B"
BORDER = "#DCE5E2"
APP_NAME = "Atlas Earth Calc"
REGULAR_GAMES_BEFORE_GOLF_SWITCH = ("Bowling", "Fishing", "Golf (V)", "Racer", "Warship")
REGULAR_GAMES_AFTER_GOLF_SWITCH = ("Bowling", "Fishing", "Golf", "Racer", "Warship")
SATURDAY_GLOBAL_GAMES = ("Bowling", "Fishing(V)", "Golf (V)", "Racer(V)", "Warship")
GAME_DISPLAY_NAMES = {
    "Golf (V)": "Golf Vintage",
    "Fishing(V)": "Fishing Vintage",
    "Racer(V)": "Racer Vintage",
}


def _game_option(game: str) -> ft.DropdownOption:
    return ft.DropdownOption(key=game, text=GAME_DISPLAY_NAMES.get(game, game))


def _games_for_event_format(event_format: str, event_date: date) -> tuple[str, ...]:
    if event_format == "saturday_global":
        return SATURDAY_GLOBAL_GAMES
    if event_format == "regular_tournament":
        if event_date <= GOLF_V_LAST_REGULAR_DATE:
            return REGULAR_GAMES_BEFORE_GOLF_SWITCH
        return REGULAR_GAMES_AFTER_GOLF_SWITCH
    return ()


def _prediction_games_for_date(event_date: date) -> tuple[str, ...]:
    return tuple(
        game
        for game in _games_for_event_format("regular_tournament", event_date)
        if game in ACTIVE_GAMES
    )


def _has_earlier_prediction_data(
    records: list[GameRecord], game: str, event_date: date
) -> bool:
    return any(
        record.game == game
        and record.event_date < event_date
        and not record.archived
        and record.event_format not in {"legacy", "saturday_global"}
        and record.duration_minutes == 720
        and 4 <= record.position <= 1500
        for record in records
    )


def _prediction_date_warning(
    records: list[GameRecord], game: str, event_date: date
) -> str:
    try:
        expected_game = expected_regular_game(event_date)
    except ValueError as exc:
        return str(exc)
    if game != expected_game:
        return f"Esta fecha corresponde a {expected_game}, no a {game}."
    if game == "Golf" and not _has_earlier_prediction_data(records, game, event_date):
        return (
            "Aún no hay un evento anterior del Golf nuevo con resultados. "
            "Tras cargar el primer evento, podrás predecir los siguientes."
        )
    return ""


def _set_event_game_options(
    field: ft.Dropdown,
    event_format: str,
    event_date: date,
    preferred_game: str | None = None,
) -> None:
    games = _games_for_event_format(event_format, event_date)
    field.options = [_game_option(game) for game in games]
    if field.value not in games:
        field.value = preferred_game if preferred_game in games else (games[0] if games else None)
PRIZE_TIERS = ((4, 25), (26, 50), (51, 100), (101, 500), (501, 1500))


def _parse_number(value: str, label: str, integer: bool = False) -> int | float:
    normalized = value.strip().replace(",", ".")
    if not normalized:
        return 0 if integer else 0.0
    try:
        number = float(normalized)
    except ValueError as exc:
        raise ValueError(f"{label}: introduce un número válido.") from exc
    if number < 0:
        raise ValueError(f"{label}: no puede ser negativo.")
    if integer and not number.is_integer():
        raise ValueError(f"{label}: debe ser un número entero.")
    return int(number) if integer else number


def _money(value: float | int) -> str:
    return f"${value:,.2f}"


def _picker_selected_date(event_value: object, control_value: object) -> date | None:
    # Flet/Pyodide can serialize local midnight as a UTC timestamp. Convert
    # UTC timestamps to Europe/Madrid without ZoneInfo/tzdata, which is not
    # bundled in the static Pyodide app. A control datetime with another
    # offset already carries its calendar-local date.
    # event.data contains the original picker selection; control.value can
    # already have been normalized to the previous UTC day by the web client.
    for value in (event_value, control_value):
        if isinstance(value, datetime):
            return _picker_datetime_to_madrid_date(value)
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            if "T" in value:
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    continue
                return _picker_datetime_to_madrid_date(parsed)
            try:
                return date.fromisoformat(value[:10])
            except ValueError:
                continue
    return None


def _picker_datetime_to_madrid_date(value: datetime) -> date:
    """Return a DatePicker timestamp's calendar day in mainland Spain."""
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        return value.date()

    utc_value = value.astimezone(timezone.utc)
    year = utc_value.year
    march_last_day = date(year, 3, 31)
    october_last_day = date(year, 10, 31)
    dst_start_day = march_last_day - timedelta(days=(march_last_day.weekday() + 1) % 7)
    dst_end_day = october_last_day - timedelta(days=(october_last_day.weekday() + 1) % 7)
    dst_start = datetime.combine(dst_start_day, datetime.min.time(), timezone.utc).replace(hour=1)
    dst_end = datetime.combine(dst_end_day, datetime.min.time(), timezone.utc).replace(hour=1)
    offset_hours = 2 if dst_start <= utc_value < dst_end else 1
    return (utc_value + timedelta(hours=offset_hours)).date()


def _build_admin_event_payload(
    game: str,
    event_date: date,
    total_coins: str,
    top_award_values: dict[int, str],
    tier_values: dict[tuple[int, int], str],
) -> dict:
    expected_duration = infer_event_duration_minutes(event_date, game)
    if event_date > date.today():
        raise ValueError("La fecha del evento no puede ser futura.")
    pool = _parse_number(total_coins, "Bolsa total", integer=True)
    if pool <= 0:
        raise ValueError("La bolsa total debe ser mayor que cero.")
    tiers = []
    for position in (1, 2, 3):
        raw_value = (top_award_values.get(position) or "").strip()
        if not raw_value:
            raise ValueError(f"Completa las monedas del puesto {position}.")
        amount = _parse_number(raw_value, f"Monedas del puesto {position}", integer=True)
        tiers.append({"position_min": position, "position_max": position, "coins_awarded": amount})
    for minimum, maximum in PRIZE_TIERS:
        raw_value = (tier_values.get((minimum, maximum)) or "").strip()
        if not raw_value:
            raise ValueError(f"Completa las monedas del tramo {minimum}–{maximum}.")
        amount = _parse_number(raw_value, f"Monedas del tramo {minimum}–{maximum}", integer=True)
        tiers.append({"position_min": minimum, "position_max": maximum, "coins_awarded": amount})
    return {
        "game": game,
        "event_date": event_date.isoformat(),
        "duration_minutes": expected_duration,
        "total_coins": pool,
        "tiers": tiers,
    }


def _build_admin_observation_payload(position: str, victories: str) -> dict:
    if not victories.strip():
        raise ValueError("Indica cuántas victorias tuvo el jugador.")
    rank = _parse_number(position, "Puesto", integer=True)
    wins = _parse_number(victories, "Victorias", integer=True)
    if rank not in TARGET_POSITIONS:
        raise ValueError("Las observaciones anónimas solo admiten los puestos 25, 50, 100, 500 y 1500.")
    return {
        "position": rank,
        "victories": wins,
    }


def _build_player_position_payload(position: str) -> dict:
    if not position.strip():
        raise ValueError("Indica un puesto final igual o superior a 1.")
    rank = _parse_number(position, "Puesto final", integer=True)
    if rank < 1:
        raise ValueError("El puesto final debe ser igual o superior a 1.")
    return {"final_position": rank, "coins_earned": 0 if rank > 1500 else None}


def _build_admin_event_payload_v2(
    game: str,
    event_date: date,
    event_format: str,
    total_coins: str,
    top_awards: dict[int, str],
    tier_values: dict[tuple[int, int], str],
    event_start_local: str,
) -> dict:
    if event_format == "regular_tournament":
        payload = _build_admin_event_payload(
            game, event_date, total_coins, top_awards, tier_values
        )
        payload["event_format"] = "regular_tournament"
        payload["event_start_local"] = None
        return payload
    if event_format != "saturday_global" or event_date.weekday() != 5:
        raise ValueError("El torneo mundial debe estar asociado a un sábado.")
    if game not in SATURDAY_GLOBAL_GAMES:
        raise ValueError("El torneo mundial solo admite Bowling, Fishing (V), Golf (V), Racer (V) y Warship.")
    start_text = event_start_local.strip()
    try:
        start = datetime.strptime(start_text, "%Y-%m-%d %H:%M")
    except ValueError as exc:
        raise ValueError("Introduce la hora local de inicio como AAAA-MM-DD HH:MM.") from exc
    if (start + timedelta(hours=2)).date() != event_date:
        raise ValueError("El torneo de 2 h debe terminar en la fecha local del sábado elegido.")
    tier_texts = [*(top_awards.get(p, "") for p in (1, 2, 3)), *(tier_values.get(b, "") for b in PRIZE_TIERS)]
    pool_text = total_coins.strip()
    if not pool_text and not any(value.strip() for value in tier_texts):
        return {
            "game": game,
            "event_date": event_date.isoformat(),
            "event_format": "saturday_global",
            "duration_minutes": 120,
            "event_start_local": start_text,
            "total_coins": None,
            "tiers": None,
        }
    if not pool_text or not all(value.strip() for value in tier_texts):
        raise ValueError("Deja bolsa y premios vacíos para registrar el torneo, o completa los ocho premios.")
    pool = _parse_number(pool_text, "Bolsa total", integer=True)
    if pool <= 0:
        raise ValueError("La bolsa total debe ser mayor que cero.")
    tiers = []
    for position in (1, 2, 3):
        amount = _parse_number(top_awards[position], f"Premio del puesto {position}", integer=True)
        tiers.append({"position_min": position, "position_max": position, "coins_awarded": amount})
    for bracket in PRIZE_TIERS:
        amount = _parse_number(tier_values[bracket], f"Premio del tramo {bracket[0]}–{bracket[1]}", integer=True)
        tiers.append({"position_min": bracket[0], "position_max": bracket[1], "coins_awarded": amount})
    return {
        "game": game,
        "event_date": event_date.isoformat(),
        "event_format": "saturday_global",
        "duration_minutes": 120,
        "event_start_local": start_text,
        "total_coins": int(pool),
        "tiers": tiers,
    }


def _approved_game_sessions(records: list[dict]) -> list[dict]:
    return [record for record in records if record.get("review_status") == "approved"]


def _build_support_ticket_payload(
    category: str, subject: str, message: str, contact_email: str = ""
) -> dict:
    subject = subject.strip()
    message = message.strip()
    contact_email = contact_email.strip().lower()
    if category not in {"bug", "idea", "other"}:
        raise ValueError("Elige un tipo de reporte válido.")
    if not 3 <= len(subject) <= 120:
        raise ValueError("El asunto debe tener entre 3 y 120 caracteres.")
    if not 10 <= len(message) <= 4000:
        raise ValueError("El mensaje debe tener entre 10 y 4000 caracteres.")
    if contact_email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", contact_email):
        raise ValueError("El correo para responderte no parece válido.")
    return {
        "category": category,
        "subject": subject,
        "message": message,
        "contact_email": contact_email or None,
    }


def _load_local_records(file_path: str | Path) -> list[GameRecord]:
    if sys.platform == "emscripten":
        return []
    return load_records(file_path)


def _local_registry_path() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "private" / "registro_juegos.txt"


def _build_profile_payload(
    user_id: str,
    username: str,
    counts: dict[str, int],
    badge_count: int,
    normal_hours: float,
    srb_hours: float,
) -> dict:
    username = username.strip()
    if not re.fullmatch(r"[a-zA-Z0-9._-]{3,24}", username):
        raise ValueError("El nombre de usuario debe tener entre 3 y 24 caracteres válidos.")
    if normal_hours > 24:
        raise ValueError("Boost normal: el máximo es 24 horas al día.")
    if srb_hours > 64:
        raise ValueError("SRB activo: el máximo es 64 horas al mes.")
    return {
        "user_id": user_id,
        "username": username,
        "common_parcels": counts["common"],
        "rare_parcels": counts["rare"],
        "epic_parcels": counts["epic"],
        "legendary_parcels": counts["legendary"],
        "badge_count": badge_count,
        "normal_boost_hours_per_day": normal_hours,
        "srb_boost_hours_per_month": srb_hours,
    }


def _next_event_date(today: date | None = None) -> date:
    start = today or date.today()
    for offset in range(15):
        candidate = start + timedelta(days=offset)
        if candidate.weekday() in NORMAL_EVENT_WEEKDAYS:
            try:
                expected_regular_game(candidate)
                return candidate
            except ValueError:
                continue
    raise RuntimeError("No event date found in the next two weeks")


def _previous_event_date(today: date | None = None) -> date:
    start = today or date.today()
    for offset in range(15):
        candidate = start - timedelta(days=offset)
        try:
            expected_regular_game(candidate)
            return candidate
        except ValueError:
            continue
    raise RuntimeError("No recent event date found")


def _admin_import_rows(raw_text: str) -> list[dict]:
    rows: list[dict] = []
    seen_positions: set[tuple[str, date, int]] = set()
    for line_number, line in enumerate(raw_text.splitlines(), start=1):
        fields = line.split()
        if not fields or fields[0].startswith("#") or fields[0].lower() == "juego":
            continue
        if len(fields) < 7:
            raise ValueError(f"Línea {line_number}: se esperaban al menos 7 columnas.")
        game, raw_date, raw_position, raw_wins, raw_pool, raw_earned = fields[:6]
        raw_duration = fields[6]
        raw_losses = None
        raw_phase = None
        legacy_layout = False
        if len(fields) >= 9:
            try:
                old_duration = int(fields[7])
                legacy_layout = float(fields[6]) != 720 and old_duration in {60, 120, 180}
            except ValueError:
                pass
        if legacy_layout:
            raw_duration = fields[7]
        else:
            raw_losses = fields[7] if len(fields) >= 8 else None
            raw_phase = fields[8] if len(fields) >= 9 else None
        try:
            try:
                event_date = date.fromisoformat(raw_date)
            except ValueError:
                try:
                    event_date = datetime.strptime(raw_date, "%d-%m-%Y").date()
                except ValueError:
                    event_date = datetime.strptime(raw_date, "%d/%m/%Y").date()
            position = int(raw_position)
            victories = int(raw_wins)
            total_coins = int(raw_pool)
            coins_earned = None if raw_earned.upper() == "NA" else int(raw_earned)
            duration = int(raw_duration) if raw_duration.upper() != "NA" else None
            losses = None if raw_losses is None or raw_losses.upper() == "NA" else int(raw_losses)
            phase = None if raw_phase is None or raw_phase.upper() == "NA" else raw_phase.lower()
        except ValueError as exc:
            raise ValueError(f"Línea {line_number}: fecha o valores numéricos inválidos.") from exc

        if event_date > date.today():
            raise ValueError(f"Línea {line_number}: no se admiten eventos futuros.")
        if position not in TARGET_POSITIONS or victories < 0 or total_coins <= 0:
            raise ValueError(f"Línea {line_number}: puesto, victorias o bolsa inválidos.")
        position_key = (game, event_date, position)
        if position_key in seen_positions:
            raise ValueError(f"Línea {line_number}: posición repetida en el mismo evento.")
        seen_positions.add(position_key)
        if coins_earned is not None and coins_earned < 0:
            raise ValueError(f"Línea {line_number}: monedas ganadas no puede ser negativo.")
        if losses is not None and not 0 <= losses <= 10:
            raise ValueError(f"Línea {line_number}: derrotas fuera del rango 0–10.")
        if phase is not None and phase not in {"inicio", "medio", "final"}:
            raise ValueError(f"Línea {line_number}: franja debe ser inicio, medio o final.")
        try:
            expected_duration = infer_event_duration_minutes(event_date, game)
        except ValueError as exc:
            raise ValueError(f"Línea {line_number}: {exc}") from exc
        if duration is None:
            duration = expected_duration
        if duration != expected_duration:
            raise ValueError(f"Línea {line_number}: los torneos regulares deben durar 12 h.")
        rows.append(
            {
                "game": game,
                "event_date": event_date.isoformat(),
                "position": position,
                "victories": victories,
                "total_coins": total_coins,
                "coins_earned": coins_earned,
                "duration_minutes": duration,
                "losses": losses,
                "activity_phase": phase,
            }
        )
    if not rows:
        raise ValueError("No se encontraron observaciones para importar.")
    return rows


def _training_records(rows: list[dict]) -> list[GameRecord]:
    records: list[GameRecord] = []
    for row in rows:
        event = row.get("event")
        if isinstance(event, list):
            event = event[0] if event else None
        if not isinstance(event, dict) or not event.get("game") or not event.get("event_date"):
            continue
        records.append(
            GameRecord(
                game=str(event["game"]),
                event_date=date.fromisoformat(str(event["event_date"])),
                position=int(row["position"]),
                victories=int(row["victories"]),
                total_coins=int(event["total_coins"]),
                coins_earned=int(row.get("coins_earned") or 0),
                played_minutes=None,
                duration_minutes=int(event["duration_minutes"]),
                player=None,
                losses=None if row.get("losses") is None else int(row["losses"]),
                activity_phase=row.get("activity_phase"),
                event_format=event.get("event_format"),
                archived=bool(event.get("archived", False)),
            )
        )
    return records


def _section_heading(title: str, subtitle: str | None = None) -> ft.Control:
    controls: list[ft.Control] = [
        ft.Text(title, size=21, weight=ft.FontWeight.BOLD, color=INK),
    ]
    if subtitle:
        controls.append(ft.Text(subtitle, size=13, color=MUTED))
    return ft.Column(controls=controls, spacing=4)


def _panel(content: ft.Control) -> ft.Control:
    return ft.Container(
        content=content,
        bgcolor=SURFACE,
        border=ft.Border.all(1, BORDER),
        border_radius=8,
        padding=16,
    )


def _number_field(label: str, value: str = "0") -> ft.TextField:
    return ft.TextField(
        label=label,
        value=value,
        keyboard_type=ft.KeyboardType.NUMBER,
        expand=True,
        dense=True,
    )


def main(page: ft.Page) -> None:
    page.title = APP_NAME
    page.theme_mode = ft.ThemeMode.LIGHT
    page.theme = ft.Theme(color_scheme_seed=TEAL, use_material3=True)
    page.bgcolor = CANVAS
    page.padding = 0
    page.locale_configuration = ft.LocaleConfiguration(
        supported_locales=[ft.Locale("es", "ES")],
        current_locale=ft.Locale("es", "ES"),
    )
    supabase = SupabaseConfig.from_environment()
    session_preferences = ft.SharedPreferences()
    session_restore_pending = supabase is not None
    session: dict[str, str] = {}
    saved_game_sessions: list[dict] = []
    history_page_index = 0
    history_has_more = False
    data_path = _local_registry_path()
    try:
        records = _load_local_records(data_path)
        data_error = None
    except (OSError, ValueError) as exc:
        records = []
        data_error = str(exc)
    local_records = records.copy()

    rarity_fields = {
        rarity: _number_field(
            {"common": "Comunes", "rare": "Raras", "epic": "Épicas", "legendary": "Legendarias"}[rarity]
        )
        for rarity in RARITIES
    }
    badge_field = _number_field("Insignias")
    normal_hours_field = _number_field("Boost normal (h/día)", "22")
    srb_hours_field = _number_field("SRB activo (h/mes)")
    purchase_field = _number_field("Parcelas adicionales")
    budget_field = _number_field("AB disponibles para invertir ahora", "")
    income_feedback = ft.Column(spacing=10)

    prediction_event_date = _next_event_date()
    game_field = ft.Dropdown(
        label="Minijuego",
        value=expected_regular_game(prediction_event_date),
        options=[
            _game_option(game)
            for game in _prediction_games_for_date(prediction_event_date)
        ],
        expand=True,
    )
    date_field = ft.Button(
        prediction_event_date.strftime("%d/%m/%Y"), icon=ft.Icons.CALENDAR_MONTH
    )
    target_field = ft.Dropdown(
        label="Puesto objetivo",
        value="25",
        options=[ft.DropdownOption(key=str(position), text=str(position)) for position in TARGET_POSITIONS],
        expand=True,
    )
    game_feedback = ft.Column(spacing=10)
    result_event_date = _previous_event_date()
    result_game_field = ft.Dropdown(
        label="Minijuego",
        value=expected_regular_game(result_event_date),
        options=[
            _game_option(game)
            for game in _games_for_event_format("regular_tournament", result_event_date)
        ],
        expand=True,
    )
    result_format_field = ft.Dropdown(
        label="Formato",
        value="regular_tournament",
        options=[
            ft.DropdownOption(key="regular_tournament", text="Torneo regular · 12 h"),
            ft.DropdownOption(key="saturday_global", text="Torneo mundial · 2 h"),
        ],
        expand=True,
    )
    result_date_field = ft.Button(
        result_event_date.strftime("%d/%m/%Y"), icon=ft.Icons.CALENDAR_MONTH
    )
    result_wins_field = _number_field("Victorias")
    result_position_field = _number_field("Puesto final", "")
    result_losses_field = _number_field("Derrotas (0–10)", "")
    result_played_minutes_field = _number_field("Tiempo jugado (min, máximo 120)", "")
    result_played_minutes_field.visible = False
    result_ab_spent_field = ft.Dropdown(
        label="AB gastados",
        value="0",
        options=[
            ft.DropdownOption(key="0", text="0 AB"),
            ft.DropdownOption(key="10", text="10 AB"),
            ft.DropdownOption(key="35", text="10 AB + 25 AB (35 en total)"),
            ft.DropdownOption(key="85", text="10 AB + 25 AB + 50 AB (85 en total)"),
        ],
        expand=True,
    )
    result_regular_details_row = ft.Row(
        controls=[result_losses_field, result_ab_spent_field], spacing=10
    )
    result_phase_field = ft.Dropdown(
        label="Franja principal (opcional)",
        value=None,
        options=[
            ft.DropdownOption(key="inicio", text="Inicio (0–4 h)"),
            ft.DropdownOption(key="medio", text="Tramo medio (4–8 h)"),
            ft.DropdownOption(key="final", text="Tramo final (8–12 h)"),
        ],
        expand=True,
    )
    result_feedback = ft.Text("Inicia sesión para guardar resultados.", size=13, color=MUTED)
    profile_feedback = ft.Text(size=13, color=MUTED)
    support_category_field = ft.Dropdown(
        label="Tipo de mensaje",
        value="bug",
        options=[
            ft.DropdownOption(key="bug", text="Problema"),
            ft.DropdownOption(key="idea", text="Sugerencia"),
            ft.DropdownOption(key="other", text="Otro"),
        ],
        expand=True,
    )
    support_subject_field = ft.TextField(label="Asunto", max_length=120)
    support_message_field = ft.TextField(
        label="Mensaje", multiline=True, min_lines=4, max_lines=8, max_length=4000
    )
    support_contact_email_field = ft.TextField(
        label="Correo para responderte (opcional)",
        keyboard_type=ft.KeyboardType.EMAIL,
    )
    support_feedback = ft.Text(size=13, color=MUTED)
    support_admin_feedback = ft.Text(size=12, color=MUTED)
    support_tickets_view = ft.Column(spacing=10)
    send_support_ticket_button = ft.Button(
        "Enviar reporte", icon=ft.Icons.SEND, disabled=True
    )
    initial_prediction_warning = _prediction_date_warning(
        records, game_field.value or "", prediction_event_date
    )
    prediction_date_feedback = ft.Text(
        initial_prediction_warning,
        size=12,
        color=(
            AMBER
            if initial_prediction_warning.startswith("Aún no hay un evento anterior")
            else RED if initial_prediction_warning else MUTED
        ),
    )
    result_date_feedback = ft.Text(size=12, color=RED)
    result_history = ft.Column(spacing=6)
    history_page_label = ft.Text("Página 1", size=12, color=MUTED)
    history_previous_button = ft.Button("Anterior", disabled=True)
    history_next_button = ft.Button("Siguiente", disabled=True)
    username_field = ft.TextField(label="Nombre de usuario")
    email_field = ft.TextField(label="Correo electrónico", keyboard_type=ft.KeyboardType.EMAIL)
    password_field = ft.TextField(label="Contraseña", password=True, can_reveal_password=True)
    account_feedback = ft.Text(
        "Configura Supabase en el archivo .env para habilitar tu cuenta."
        if supabase is None
        else "Inicia sesión o crea una cuenta para sincronizar tu perfil.",
        size=13,
        color=AMBER if supabase is None else MUTED,
    )
    auth_feedback = ft.Text(
        "Configura Supabase en el archivo .env para habilitar el acceso."
        if supabase is None
        else "Comprobando sesión guardada…" if session_restore_pending else "",
        size=13,
        color=AMBER if supabase is None else MUTED,
    )
    sign_in_button = ft.Button(
        "Iniciar sesión", icon=ft.Icons.LOGIN,
        disabled=supabase is None or session_restore_pending,
    )
    sign_up_button = ft.Button(
        "Crear cuenta", icon=ft.Icons.PERSON_ADD,
        disabled=supabase is None or session_restore_pending,
    )
    save_profile_button = ft.Button("Guardar perfil", icon=ft.Icons.SAVE, disabled=True)
    sign_out_button = ft.Button("Cerrar sesión", icon=ft.Icons.LOGOUT, disabled=True)
    account_identity = ft.Text(size=13, color=MUTED)
    ranking_consent = ft.Checkbox(
        label="Quiero participar en el ranking y compartir parcelas y AB netos del mes.",
        value=False,
    )
    ranking_show_username = ft.Checkbox(
        label="Mostrar mi nickname en el ranking (si no, apareceré como Anónimo).",
        value=False,
        disabled=True,
    )
    ranking_consent_feedback = ft.Text(size=12, color=MUTED)
    save_ranking_consent_button = ft.Button(
        "Guardar preferencia del ranking", icon=ft.Icons.SAVE, disabled=True
    )
    coin_summary_view = ft.Column(spacing=6)
    coin_summary_feedback = ft.Text(size=12, color=MUTED)
    ranking_feedback = ft.Text("Inicia sesión para ver el ranking.", size=13, color=MUTED)
    ranking_rows_view = ft.Column(spacing=8)
    ranking_metric = "parcels"
    ranking_poll_future = None
    ranking_metric_label = ft.Text("Top de parcelas", size=15, weight=ft.FontWeight.BOLD, color=INK)
    auth_view: ft.Container
    auth_root: ft.SafeArea
    app_root: ft.SafeArea
    admin_nav_button: ft.Button
    admin_feedback = ft.Text(size=12, color=MUTED)
    model_eval_feedback = ft.Column(spacing=6)
    pending_results_view = ft.Column(spacing=10)
    known_pending_results: dict[int, tuple] | None = None
    admin_poll_future = None
    admin_event_date = _previous_event_date()
    admin_format_field = ft.Dropdown(
        label="Formato del evento",
        value="regular_tournament",
        options=[
            ft.DropdownOption(key="regular_tournament", text="Regular · 12 h"),
            ft.DropdownOption(key="saturday_global", text="Mundial del sábado · 2 h"),
        ],
        expand=True,
    )
    admin_game_field = ft.Dropdown(
        label="Minijuego", value=expected_regular_game(admin_event_date),
        options=[
            _game_option(game)
            for game in _games_for_event_format("regular_tournament", admin_event_date)
        ],
        expand=True,
    )
    admin_event_start_field = ft.TextField(
        label="Inicio local (AAAA-MM-DD HH:MM; Europe/Madrid)",
        hint_text="Ej.: 2026-12-04 23:30",
        expand=True,
        visible=False,
    )
    admin_event_exists: bool | None = False
    admin_event_date_button = ft.Button(
        admin_event_date.strftime("%d/%m/%Y"), icon=ft.Icons.CALENDAR_MONTH
    )
    admin_total_coins_field = _number_field("Bolsa total acumulada del evento", "")
    admin_top_award_fields = {
        position: _number_field(f"Premio individual · puesto {position}", "")
        for position in (1, 2, 3)
    }
    admin_tier_fields = {
        bracket: _number_field(f"Premio individual · puestos {bracket[0]}–{bracket[1]}", "")
        for bracket in PRIZE_TIERS
    }
    admin_observation_position = _number_field("Puesto límite (25, 50, 100, 500 o 1500)", "")
    admin_observation_wins = _number_field("Victorias", "")

    prediction_date_picker = ft.DatePicker(
        value=prediction_event_date,
        first_date=date(2020, 1, 1),
        last_date=date.today() + timedelta(days=365 * 5),
        locale=ft.Locale("es", "ES"),
        help_text="Elige la fecha del evento",
        cancel_text="Cancelar",
        confirm_text="Aceptar",
    )
    result_date_picker = ft.DatePicker(
        value=result_event_date,
        first_date=date(2020, 1, 1),
        last_date=date.today(),
        locale=ft.Locale("es", "ES"),
        help_text="Elige la fecha de la partida",
        cancel_text="Cancelar",
        confirm_text="Aceptar",
    )
    admin_event_date_picker = ft.DatePicker(
        value=admin_event_date,
        first_date=date(2020, 1, 1),
        last_date=date.today() + timedelta(days=365),
        locale=ft.Locale("es", "ES"),
        help_text="Elige la fecha del evento",
        cancel_text="Cancelar",
        confirm_text="Aceptar",
    )

    def update_selected_date(e: ft.Event[ft.DatePicker], *, for_result: bool) -> None:
        nonlocal prediction_event_date, result_event_date
        selected = _picker_selected_date(e.data, e.control.value)
        if selected is None:
            return
        selected_game_field = result_game_field if for_result else game_field
        game = selected_game_field.value or "Racer"
        feedback = result_date_feedback if for_result else prediction_date_feedback
        try:
            if for_result and selected > date.today():
                raise ValueError("La fecha de la partida no puede estar en el futuro.")
            if for_result and result_format_field.value == "saturday_global":
                if selected.weekday() != 5:
                    raise ValueError("Los torneos mundiales se agrupan por el sábado en hora española.")
                expected_game = game
            else:
                expected_game = expected_regular_game(selected)
        except ValueError as exc:
            feedback.value = str(exc)
            page.update()
            return
        if for_result:
            _set_event_game_options(
                result_game_field,
                result_format_field.value or "regular_tournament",
                selected,
                expected_game if result_format_field.value == "regular_tournament" else None,
            )
        else:
            _set_event_game_options(
                game_field, "regular_tournament", selected, expected_game
            )
        game = selected_game_field.value or "Racer"
        if for_result and result_format_field.value == "saturday_global":
            expected_game = game
        if not for_result:
            feedback.value = _prediction_date_warning(records, game, selected)
            feedback.color = (
                AMBER
                if feedback.value.startswith("Aún no hay un evento anterior")
                else RED if feedback.value else MUTED
            )
        else:
            feedback.value = (
                "" if game == expected_game
                else f"Esta fecha corresponde a {expected_game}, no a {game}."
            )
            feedback.color = RED if game != expected_game else MUTED
        if for_result:
            result_event_date = selected
            result_date_field.content = selected.strftime("%d/%m/%Y")
        else:
            prediction_event_date = selected
            date_field.content = selected.strftime("%d/%m/%Y")
        page.update()

    def validate_selected_game(e: ft.Event[ft.Dropdown], *, for_result: bool) -> None:
        game = (result_game_field if for_result else game_field).value or "Racer"
        event_date = result_event_date if for_result else prediction_event_date
        feedback = result_date_feedback if for_result else prediction_date_feedback
        try:
            if for_result and result_format_field.value == "saturday_global":
                if event_date.weekday() != 5:
                    raise ValueError("El torneo mundial debe estar asociado a un sábado.")
                if game not in SATURDAY_GLOBAL_GAMES:
                    raise ValueError("Elige un juego válido para el torneo especial.")
                feedback.value = "El horario debe estar registrado por Admin para poder guardar el resultado."
                feedback.color = AMBER
                page.update()
                return
            if not for_result:
                warning = _prediction_date_warning(records, game, event_date)
                feedback.value = warning
                feedback.color = (
                    AMBER
                    if warning.startswith("Aún no hay un evento anterior")
                    else RED if warning else MUTED
                )
                page.update()
                return
            infer_event_duration_minutes(event_date, game)
            feedback.value = ""
            feedback.color = MUTED
        except ValueError as exc:
            feedback.value = str(exc)
            feedback.color = RED
        page.update()

    prediction_date_picker.on_change = lambda e: update_selected_date(e, for_result=False)
    result_date_picker.on_change = lambda e: update_selected_date(e, for_result=True)
    game_field.on_change = lambda e: validate_selected_game(e, for_result=False)
    result_game_field.on_change = lambda e: validate_selected_game(e, for_result=True)

    def result_format_changed(e: ft.Event[ft.Dropdown]) -> None:
        regular = result_format_field.value == "regular_tournament"
        result_phase_field.visible = regular
        result_regular_details_row.visible = regular
        result_played_minutes_field.visible = not regular
        if regular:
            result_played_minutes_field.value = ""
        else:
            result_losses_field.value = ""
            result_ab_spent_field.value = "0"
            result_phase_field.value = None
        preferred_game = None
        if regular:
            try:
                preferred_game = expected_regular_game(result_event_date)
            except ValueError:
                pass
        _set_event_game_options(
            result_game_field,
            result_format_field.value or "regular_tournament",
            result_event_date,
            preferred_game,
        )
        validate_selected_game(e, for_result=True)

    result_format_field.on_change = result_format_changed

    async def update_admin_event_date(e: ft.Event[ft.DatePicker]) -> None:
        nonlocal admin_event_date
        selected = _picker_selected_date(e.data, e.control.value)
        if selected is None:
            return
        try:
            if admin_format_field.value == "saturday_global":
                if selected.weekday() != 5:
                    raise ValueError("Selecciona el sábado de competición.")
            else:
                expected_regular_game(selected)
        except ValueError as exc:
            admin_feedback.value = str(exc)
            admin_feedback.color = RED
        else:
            admin_event_date = selected
            admin_event_date_button.content = selected.strftime("%d/%m/%Y")
            if admin_format_field.value == "regular_tournament":
                expected_game = expected_regular_game(selected)
                _set_event_game_options(
                    admin_game_field,
                    admin_format_field.value,
                    selected,
                    expected_game,
                )
                admin_game_field.value = expected_game
            else:
                _set_event_game_options(
                    admin_game_field, admin_format_field.value or "", selected
                )
            await load_admin_event_data()
        page.update()

    admin_event_date_picker.on_change = update_admin_event_date

    async def admin_game_changed(e: ft.Event[ft.Dropdown]) -> None:
        game = admin_game_field.value or "Racer"
        try:
            if admin_format_field.value == "saturday_global":
                if admin_event_date.weekday() != 5 or game not in SATURDAY_GLOBAL_GAMES:
                    raise ValueError("El torneo mundial requiere un juego y fecha de sábado válidos.")
            else:
                if game not in _games_for_event_format("regular_tournament", admin_event_date):
                    raise ValueError("Ese minijuego no está disponible en torneos regulares para esta fecha.")
                expected_game = expected_regular_game(admin_event_date)
        except ValueError as exc:
            admin_feedback.value = str(exc)
            admin_feedback.color = RED
        else:
            if admin_format_field.value == "regular_tournament" and game != expected_game:
                admin_feedback.value = f"Esta fecha corresponde a {expected_game}, no a {game}."
                admin_feedback.color = RED
            else:
                await load_admin_event_data()
                admin_feedback.value = "Minijuego correcto para esta fecha."
                admin_feedback.color = MUTED
        page.update()

    admin_game_field.on_change = admin_game_changed

    async def admin_format_changed(e: ft.Event[ft.Dropdown]) -> None:
        admin_event_start_field.visible = admin_format_field.value == "saturday_global"
        if admin_format_field.value == "saturday_global":
            _set_event_game_options(
                admin_game_field, "saturday_global", admin_event_date, "Bowling"
            )
            if admin_event_date.weekday() != 5:
                admin_feedback.value = "Elige la fecha de sábado del torneo mundial."
                admin_feedback.color = AMBER
            else:
                admin_feedback.value = "Registra el horario y, si aún no se conocen, deja bolsa y premios vacíos."
                admin_feedback.color = MUTED
        else:
            try:
                expected_game = expected_regular_game(admin_event_date)
                _set_event_game_options(
                    admin_game_field, "regular_tournament", admin_event_date, expected_game
                )
                admin_game_field.value = expected_game
                admin_feedback.value = ""
                admin_feedback.color = MUTED
            except ValueError as exc:
                admin_feedback.value = str(exc)
                admin_feedback.color = RED
        await load_admin_event_data()
        page.update()

    admin_format_field.on_change = admin_format_changed

    def open_prediction_calendar(e: ft.Event[ft.Button]) -> None:
        prediction_date_picker.value = prediction_event_date
        page.show_dialog(prediction_date_picker)

    def open_result_calendar(e: ft.Event[ft.Button]) -> None:
        result_date_picker.value = result_event_date
        page.show_dialog(result_date_picker)

    date_field.on_click = open_prediction_calendar
    result_date_field.on_click = open_result_calendar

    def open_admin_event_calendar(e: ft.Event[ft.Button]) -> None:
        admin_event_date_picker.value = admin_event_date
        page.show_dialog(admin_event_date_picker)

    admin_event_date_button.on_click = open_admin_event_calendar

    def profile_payload(user_id: str) -> dict:
        counts = {
            rarity: _parse_number(field.value or "0", field.label or rarity, integer=True)
            for rarity, field in rarity_fields.items()
        }
        badges = _parse_number(badge_field.value or "0", "Insignias", integer=True)
        normal_hours = _parse_number(normal_hours_field.value or "0", "Boost normal")
        srb_hours = _parse_number(srb_hours_field.value or "0", "SRB activo")
        return _build_profile_payload(
            user_id,
            session.get("username", ""),
            counts,
            badges,
            normal_hours,
            srb_hours,
        )

    def fill_profile(profile: dict | None) -> None:
        profile = profile or {
            "common_parcels": 0,
            "rare_parcels": 0,
            "epic_parcels": 0,
            "legendary_parcels": 0,
            "badge_count": 0,
            "normal_boost_hours_per_day": 22,
            "srb_boost_hours_per_month": 0,
        }
        rarity_fields["common"].value = str(profile["common_parcels"])
        rarity_fields["rare"].value = str(profile["rare_parcels"])
        rarity_fields["epic"].value = str(profile["epic_parcels"])
        rarity_fields["legendary"].value = str(profile["legendary_parcels"])
        badge_field.value = str(profile["badge_count"])
        normal_hours_field.value = str(profile["normal_boost_hours_per_day"])
        srb_hours_field.value = str(profile["srb_boost_hours_per_month"])
        ranking_consent.value = bool(profile.get("ranking_opt_in", False))
        ranking_show_username.value = (
            ranking_consent.value and bool(profile.get("ranking_show_username", False))
        )
        ranking_show_username.disabled = not ranking_consent.value

    async def refresh_training_records() -> bool:
        try:
            rows = await asyncio.to_thread(
                supabase.get_training_records, session["access_token"]
            )
            combined = [*local_records, *_training_records(rows)]
            unique_records: list[GameRecord] = []
            seen: set[tuple] = set()
            for record in combined:
                key = (
                    record.game, record.event_date, record.position, record.victories,
                    record.total_coins, record.duration_minutes,
                )
                if key not in seen:
                    unique_records.append(record)
                    seen.add(key)
            records[:] = unique_records
            return True
        except SupabaseError as exc:
            records[:] = local_records
            return False

    async def establish_session(response: dict, email_hint: str = "") -> None:
        nonlocal history_page_index, history_has_more
        access_token = response.get("access_token")
        refresh_token = response.get("refresh_token")
        user = response.get("user") or {}
        user_id = user.get("id")
        if not access_token or not user_id:
            raise SupabaseError("Supabase no devolvió una sesión válida.")

        email = str(user.get("email") or email_hint).strip().lower()
        session.update(
            access_token=access_token,
            user_id=user_id,
            email=email,
        )
        persistence_warning = False
        if refresh_token:
            session["refresh_token"] = refresh_token
            try:
                await store_refresh_token(session_preferences, refresh_token)
            except Exception:
                persistence_warning = True

        try:
            session["is_admin"] = str(
                await asyncio.to_thread(supabase.is_admin, access_token)
            ).lower()
        except SupabaseError as exc:
            session["is_admin"] = "false"
            admin_feedback.value = f"No se pudo comprobar el rol de administrador: {exc}"
        admin_nav_button.visible = session["is_admin"] == "true"
        await refresh_training_records()
        prediction_warning = _prediction_date_warning(
            records, game_field.value or "", prediction_event_date
        )
        prediction_date_feedback.value = prediction_warning
        prediction_date_feedback.color = (
            AMBER
            if prediction_warning.startswith("Aún no hay un evento anterior")
            else RED if prediction_warning else MUTED
        )

        profile = await asyncio.to_thread(supabase.get_profile, user_id, access_token)
        metadata = user.get("user_metadata") or {}
        username = (
            str(metadata.get("username") or "").strip()
            or str((profile or {}).get("username") or "").strip()
            or f"usuario_{str(user_id).replace('-', '')[:8]}"
        )
        session["username"] = username
        fill_profile(profile)
        if profile is None:
            saved_profile = await asyncio.to_thread(
                supabase.save_profile, profile_payload(user_id), access_token
            )
            fill_profile(saved_profile)

        try:
            history_page_index = 0
            loaded_history = await asyncio.to_thread(
                supabase.get_game_sessions_page, 11, 0, access_token
            )
            history_has_more = len(loaded_history) > 10
            saved_game_sessions[:] = loaded_history[:10]
            render_game_history()
            result_feedback.value = "Tus partidas aprobadas se muestran de diez en diez."
        except SupabaseError as exc:
            saved_game_sessions.clear()
            render_game_history()
            result_feedback.value = (
                f"No se pudo cargar el historial: {exc}. "
                "Comprueba que ejecutaste la migración 0002_player_game_results.sql."
            )

        auth_feedback.value = "Acceso correcto."
        account_feedback.value = (
            "Sesión iniciada; no se pudo recordar al recargar."
            if persistence_warning or not refresh_token
            else "Perfil y resultados sincronizados."
        )
        account_identity.value = f"{username} · {email}"
        save_profile_button.disabled = False
        sign_out_button.disabled = False
        save_game_result_button.disabled = False
        send_support_ticket_button.disabled = False
        save_ranking_consent_button.disabled = False
        page.clean()
        page.add(app_root)
        await refresh_coin_summary()
        if session["is_admin"] == "true":
            await load_admin_event_data()
            await reload_pending_results(notify_new=True)
            await reload_support_tickets()
            start_admin_notifications()

    async def authenticate(create_account: bool) -> None:
        if supabase is None:
            return
        email = (email_field.value or "").strip().lower()
        password = password_field.value or ""
        username = (username_field.value or "").strip()
        if create_account and not username:
            auth_feedback.value = "Elige un nombre de usuario."
            page.update()
            return
        if not email or not password:
            auth_feedback.value = "Introduce tu correo y contraseña."
            page.update()
            return
        auth_feedback.value = "Conectando…"
        page.update()
        try:
            if create_account:
                response = await asyncio.to_thread(supabase.sign_up, email, password, username)
            else:
                response = await asyncio.to_thread(supabase.sign_in, email, password)
            if not response.get("access_token"):
                auth_feedback.value = "Cuenta creada. Revisa tu correo y confirma la dirección antes de iniciar sesión."
                page.update()
                return
            await establish_session(response, email)
        except (SupabaseError, ValueError) as exc:
            session.clear()
            auth_feedback.value = str(exc)
        page.update()

    async def restore_session() -> None:
        nonlocal session_restore_pending
        try:
            refresh_token = await load_refresh_token(session_preferences)
            if not refresh_token or supabase is None:
                return
            response = await asyncio.to_thread(supabase.refresh_session, refresh_token)
            if not response.get("access_token"):
                await clear_refresh_token(session_preferences)
                return
            await establish_session(response)
        except SupabaseError as exc:
            session.clear()
            if exc.status_code == 400:
                await clear_refresh_token(session_preferences)
                auth_feedback.value = "La sesión guardada ha caducado. Inicia sesión de nuevo."
            else:
                auth_feedback.value = "No se pudo comprobar la sesión guardada. Intenta iniciar sesión."
        except Exception:
            session.clear()
            auth_feedback.value = "No se pudo recuperar la sesión guardada. Inicia sesión de nuevo."
        finally:
            session_restore_pending = False
            for button in auth_entry_buttons:
                button.disabled = supabase is None
            sign_in_button.disabled = supabase is None
            sign_up_button.disabled = supabase is None
            if not session and auth_feedback.value == "Comprobando sesión guardada…":
                auth_feedback.value = ""
            page.update()

    async def save_profile(e: ft.Event[ft.Button]) -> None:
        if supabase is None or not session:
            return
        try:
            profile = profile_payload(session["user_id"])
            account_feedback.value = "Guardando perfil…"
            page.update()
            saved_profile = await asyncio.to_thread(
                supabase.save_profile, profile, session["access_token"]
            )
            fill_profile(saved_profile)
            profile_feedback.value = "Perfil guardado correctamente."
            profile_feedback.color = TEAL
            account_feedback.value = "Perfil guardado correctamente."
        except (SupabaseError, ValueError) as exc:
            profile_feedback.value = str(exc)
            profile_feedback.color = RED
        page.update()

    async def send_support_ticket(e: ft.Event[ft.Button]) -> None:
        if supabase is None or not session:
            support_feedback.value = "Inicia sesión para enviar un reporte."
            support_feedback.color = RED
            page.update()
            return
        try:
            ticket = _build_support_ticket_payload(
                support_category_field.value or "",
                support_subject_field.value or "",
                support_message_field.value or "",
                support_contact_email_field.value or "",
            )
            send_support_ticket_button.disabled = True
            support_feedback.value = "Enviando…"
            support_feedback.color = MUTED
            page.update()
            await asyncio.to_thread(
                supabase.submit_support_ticket, ticket, session["access_token"]
            )
            support_subject_field.value = ""
            support_message_field.value = ""
            support_contact_email_field.value = ""
            support_feedback.value = "Reporte guardado correctamente."
            support_feedback.color = TEAL
        except (SupabaseError, ValueError) as exc:
            support_feedback.value = str(exc)
            support_feedback.color = RED
        finally:
            send_support_ticket_button.disabled = not bool(session)
            page.update()

    async def sign_out(e: ft.Event[ft.Button]) -> None:
        nonlocal known_pending_results
        try:
            await clear_refresh_token(session_preferences)
        except Exception:
            account_feedback.value = "No se pudo borrar la sesión guardada. Inténtalo de nuevo."
            page.update()
            return
        session.clear()
        known_pending_results = None
        saved_game_sessions.clear()
        render_game_history()
        support_subject_field.value = ""
        support_message_field.value = ""
        support_contact_email_field.value = ""
        support_feedback.value = ""
        email_field.disabled = False
        password_field.disabled = False
        save_profile_button.disabled = True
        sign_out_button.disabled = True
        save_game_result_button.disabled = True
        send_support_ticket_button.disabled = True
        save_ranking_consent_button.disabled = True
        result_feedback.value = "Inicia sesión para guardar resultados."
        account_feedback.value = "Sesión cerrada en este dispositivo."
        email_field.value = ""
        password_field.value = ""
        admin_nav_button.visible = False
        admin_view.visible = False
        auth_landing.visible = True
        auth_form.controls.clear()
        auth_feedback.value = "Sesión cerrada."
        page.clean()
        page.add(auth_root)
        page.update()

    async def sign_in(e: ft.Event[ft.Button]) -> None:
        await authenticate(False)

    async def sign_up(e: ft.Event[ft.Button]) -> None:
        await authenticate(True)

    sign_in_button.on_click = sign_in
    sign_up_button.on_click = sign_up
    send_support_ticket_button.on_click = send_support_ticket
    save_profile_button.on_click = save_profile
    sign_out_button.on_click = sign_out

    def render_game_history() -> None:
        result_history.controls.clear()
        if not session:
            result_history.controls.append(
                ft.Text("Inicia sesión para consultar tus partidas guardadas.", size=12, color=MUTED)
            )
            return
        # The history RPC already filters to this authenticated user's approved sessions.
        visible_sessions = saved_game_sessions
        if not visible_sessions:
            result_history.controls.append(
                ft.Text("Aún no hay partidas aprobadas para mostrar.", size=12, color=MUTED)
            )
            return
        for record in visible_sessions:
            position = (
                f" · puesto {record['final_position']}"
                if record.get("final_position") is not None
                else ""
            )
            net_ab = record.get("net_ab")
            net_note = (
                " · premio pendiente de cargar"
                if record.get("prize_pending")
                else f" · {net_ab} AB netos" if net_ab is not None else " · AB netos no disponibles"
            )
            local_start = record.get("event_start_local")
            time_note = f" · {str(local_start)[11:16]}" if local_start else ""
            played_minutes = record.get("played_minutes")
            duration_note = (
                f" · {played_minutes} min"
                if record.get("event_format") == "saturday_global" and played_minutes is not None
                else ""
            )
            result_history.controls.append(
                ft.Row(
                    controls=[
                        ft.Text(
                            f"{record['event_date']}{time_note} · {record['game']}",
                            color=INK,
                            expand=True,
                        ),
                        ft.Text(
                            f"{record['victories']} victorias{position}{duration_note}{net_note}",
                            color=MUTED,
                            size=12,
                        ),
                    ],
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                )
            )
        history_page_label.value = f"Página {history_page_index + 1}"
        history_previous_button.disabled = history_page_index == 0
        history_next_button.disabled = not history_has_more

    async def refresh_game_history() -> None:
        nonlocal history_has_more
        if not session or supabase is None:
            render_game_history()
            return
        try:
            loaded = await asyncio.to_thread(
                supabase.get_game_sessions_page,
                11,
                history_page_index * 10,
                session["access_token"],
            )
            history_has_more = len(loaded) > 10
            saved_game_sessions[:] = loaded[:10]
        except SupabaseError as exc:
            result_feedback.value = f"No se pudo actualizar el historial: {exc}"
            result_feedback.color = RED
        render_game_history()
        page.update()

    async def change_history_page(delta: int) -> None:
        nonlocal history_page_index
        new_index = history_page_index + delta
        if new_index < 0 or (delta > 0 and not history_has_more):
            return
        history_page_index = new_index
        await refresh_game_history()

    history_previous_button.on_click = lambda e: page.run_task(change_history_page, -1)
    history_next_button.on_click = lambda e: page.run_task(change_history_page, 1)

    async def save_game_result(e: ft.Event[ft.Button]) -> None:
        nonlocal history_page_index
        if supabase is None or not session:
            result_feedback.value = "Inicia sesión antes de guardar una partida."
            page.update()
            return
        try:
            game = result_game_field.value or "Racer"
            event_date = result_event_date
            if event_date > date.today():
                raise ValueError("La fecha no puede estar en el futuro.")
            event_id = None
            if result_format_field.value == "regular_tournament":
                infer_event_duration_minutes(event_date, game)
            else:
                if event_date.weekday() != 5:
                    raise ValueError("Los torneos mundiales se agrupan por sábado.")
                if game not in SATURDAY_GLOBAL_GAMES:
                    raise ValueError("Ese minijuego no está disponible en torneos mundiales.")
                scheduled = await asyncio.to_thread(
                    supabase.get_event_schedule,
                    game,
                    event_date.isoformat(),
                    session["access_token"],
                )
                if not scheduled or scheduled.get("event_format") != "saturday_global":
                    raise ValueError("Ese torneo mundial aún no está registrado por Admin.")
                event_id = int(scheduled["id"])
            if not (result_wins_field.value or "").strip():
                raise ValueError("Indica cuántas victorias conseguiste.")
            victories = _parse_number(result_wins_field.value or "", "Victorias", integer=True)
            if result_format_field.value == "saturday_global":
                raw_minutes = (result_played_minutes_field.value or "").strip()
                if not raw_minutes:
                    raise ValueError("Indica los minutos jugados en el torneo mundial.")
                played_minutes = _parse_number(raw_minutes, "Minutos jugados", integer=True)
                if not 1 <= played_minutes <= 120:
                    raise ValueError("El tiempo jugado debe estar entre 1 y 120 minutos.")
                losses = None
                ab_spent = 0
                activity_phase = None
            else:
                played_minutes = None
                raw_losses = (result_losses_field.value or "").strip()
                losses = _parse_number(raw_losses, "Derrotas", integer=True) if raw_losses else None
                if losses is not None and not 0 <= losses <= 10:
                    raise ValueError("Las derrotas deben estar entre 0 y 10.")
                ab_spent = int(result_ab_spent_field.value or "0")
                if ab_spent and losses is None:
                    raise ValueError("Indica las derrotas para registrar AB gastados.")
                expected_ab_spent = (
                    0 if losses is None or losses <= 7
                    else {8: 10, 9: 35, 10: 85}[int(losses)]
                )
                if ab_spent != expected_ab_spent:
                    raise ValueError(
                        "AB gastados no coincide con las derrotas: 0–7 = 0 AB, "
                        "8 = 10 AB, 9 = 35 AB y 10 = 85 AB."
                    )
                activity_phase = result_phase_field.value or None
            position_payload = _build_player_position_payload(result_position_field.value or "")
            position = position_payload["final_position"]
            record = {
                "user_id": session["user_id"],
                "game": game,
                "event_date": event_date.isoformat(),
                "victories": victories,
                **position_payload,
                "losses": losses,
                "played_minutes": played_minutes,
                "activity_phase": activity_phase,
                "ab_spent": ab_spent,
                "event_id": event_id,
            }
            existed = await asyncio.to_thread(
                supabase.game_session_exists,
                session["user_id"],
                game,
                event_date.isoformat(),
                session["access_token"],
            )
            result_feedback.value = "Guardando resultado…"
            page.update()
            await asyncio.to_thread(
                supabase.save_game_session, record, session["access_token"]
            )
            result_wins_field.value = ""
            result_position_field.value = ""
            result_losses_field.value = ""
            result_played_minutes_field.value = ""
            result_ab_spent_field.value = "0"
            result_phase_field.value = None
            result_feedback.value = (
                "Resultado actualizado y enviado para revisión."
                if existed
                else "Resultado enviado para revisión. Aparecerá en Mis partidas cuando se apruebe."
            )
            result_feedback.color = TEAL
            try:
                history_page_index = 0
                await refresh_game_history()
                render_game_history()
            except SupabaseError as exc:
                result_feedback.value += f" No se pudo actualizar el historial: {exc}"
        except (SupabaseError, ValueError) as exc:
            result_feedback.value = str(exc)
            result_feedback.color = RED
        page.update()

    save_game_result_button = ft.Button(
        "Guardar resultado",
        icon=ft.Icons.SAVE,
        disabled=True,
        on_click=save_game_result,
    )

    def income_result(e: ft.Event[ft.Button]) -> None:
        income_feedback.controls.clear()
        try:
            parcel_counts = {
                rarity: _parse_number(field.value or "0", field.label or rarity, integer=True)
                for rarity, field in rarity_fields.items()
            }
            badges = _parse_number(badge_field.value or "0", "Insignias", integer=True)
            normal_hours = _parse_number(normal_hours_field.value or "0", "Boost normal")
            srb_hours = _parse_number(srb_hours_field.value or "0", "SRB activo")
            additions = _parse_number(purchase_field.value or "0", "Parcelas adicionales", integer=True)
            budget_supplied = bool((budget_field.value or "").strip())
            budget = _parse_number(budget_field.value or "0", "AB disponibles", integer=True)
            if budget > 100_000:
                raise ValueError("El presupuesto máximo para esta estimación es 100.000 AB.")

            income = calculate_income(
                parcel_counts,
                int(badges),
                AVERAGE_DAYS_PER_MONTH,
                float(normal_hours),
                float(srb_hours),
            )
            daily_income = calculate_income(
                parcel_counts,
                int(badges),
                1,
                float(normal_hours),
                float(srb_hours),
            )
            normal_day_income = calculate_income(
                parcel_counts,
                int(badges),
                1,
                float(normal_hours),
                0,
            )
            income_feedback.controls.append(
                _panel(
                    ft.Column(
                        controls=[
                            ft.Text("Ingreso bruto mensual estimado", size=13, color=MUTED),
                            ft.Text(_money(income["gross_usd"]), size=30, weight=ft.FontWeight.BOLD, color=TEAL),
                            ft.Text(f"Promedio diario bruto (SRB prorrateado): {_money(daily_income['gross_usd'])}", size=14, color=INK),
                            ft.Text(f"Día normal bruto, sin SRB: {_money(normal_day_income['gross_usd'])}", size=14, color=INK),
                            ft.Text(
                                "El día normal usa solo tu boost habitual; las horas sin boost cuentan como x1.",
                                size=12,
                                color=MUTED,
                            ),
                            ft.Text(
                                f"{income['parcel_count']} parcelas · boost normal x{income['normal_boost_multiplier']} · insignias +{income['badge_bonus_percent']}%",
                                size=13,
                                color=INK,
                            ),
                        ],
                        spacing=5,
                    )
                )
            )
            income_feedback.controls.append(
                ft.Column(
                    controls=[
                        _section_heading("Desglose del ingreso bruto"),
                        _metric_row("Boost normal", _money(income["normal_boost_usd"])),
                        _metric_row("SRB x50", _money(income["srb_usd"])),
                        _metric_row("Horas sin boost · x1", _money(income["unboosted_usd"])),
                        ft.Text(
                            f"NOTA: {income['srb_active_hours']:.1f} h de SRB activas al mes; las no activas dentro de la ventana SRB se cuentan a x1.",
                            size=12,
                            color=MUTED,
                        ),
                    ],
                    spacing=8,
                )
            )

            if additions > 0:
                purchase = simulate_purchase(
                    parcel_counts,
                    int(additions),
                    int(badges),
                    AVERAGE_DAYS_PER_MONTH,
                    float(normal_hours),
                    float(srb_hours),
                )
                daily_purchase = simulate_purchase(
                    parcel_counts,
                    int(additions),
                    int(badges),
                    1,
                    float(normal_hours),
                    float(srb_hours),
                )
                normal_day_purchase = simulate_purchase(
                    parcel_counts,
                    int(additions),
                    int(badges),
                    1,
                    float(normal_hours),
                    0,
                )
                income_feedback.controls.append(
                    _panel(
                        ft.Column(
                            controls=[
                                _section_heading(f"Con {int(additions)} parcelas más"),
                                _metric_row("Nuevo ingreso mensual bruto", _money(purchase["after_purchase"]["gross_usd"])),
                                _metric_row("Variación", f"+{_money(purchase['delta_usd'])} ({purchase['delta_percent']:.1f}%)"),
                                _metric_row("Nuevo promedio diario bruto", _money(daily_purchase["after_purchase"]["gross_usd"])),
                                _metric_row("Nuevo día normal bruto, sin SRB", _money(normal_day_purchase["after_purchase"]["gross_usd"])),
                                _metric_row("Variación bruta en día normal", f"+{_money(normal_day_purchase['delta_usd'])}"),
                                ft.Text("Parcelas nuevas estimadas con rareza promedio.", size=12, color=MUTED),
                            ],
                            spacing=8,
                        )
                    )
                )

            if budget_supplied:
                plan = optimize_purchase_plan(
                    parcel_counts,
                    int(badges),
                    int(budget),
                    AVERAGE_DAYS_PER_MONTH,
                    float(normal_hours),
                    float(srb_hours),
                )
                daily_plan = optimize_purchase_plan(
                    parcel_counts,
                    int(badges),
                    int(budget),
                    1,
                    float(normal_hours),
                    float(srb_hours),
                )
                normal_day_plan = optimize_purchase_plan(
                    parcel_counts,
                    int(badges),
                    int(budget),
                    1,
                    float(normal_hours),
                    0,
                )
                targets = recommend_savings_targets(
                    parcel_counts,
                    int(badges),
                    int(budget),
                    AVERAGE_DAYS_PER_MONTH,
                    float(normal_hours),
                    float(srb_hours),
                )
                purchases = []
                if plan["additional_parcels"]:
                    purchases.append(f"{plan['additional_parcels']} parcelas")
                if plan["additional_badges"]:
                    purchases.append(f"{plan['additional_badges']} insignias")
                purchase_label = " + ".join(purchases) if purchases else "guardar los AB"
                after = plan["after"]
                before = plan["before"]
                strategy_controls = [
                    _section_heading("Estrategia de inversión"),
                    ft.Text(f"Con tus {int(budget):,} AB disponibles ahora", weight=ft.FontWeight.BOLD, color=INK),
                    ft.Text(f"Mejor opción estimada: {purchase_label}.", color=INK),
                    _metric_row("AB invertidos", f"{plan['cost_ab']} AB"),
                    _metric_row("AB restantes", f"{plan['remaining_ab']} AB"),
                    _metric_row("Ingreso bruto mensual actual", _money(before["gross_usd"])),
                    _metric_row("Ingreso bruto mensual estimado", _money(after["gross_usd"])),
                    _metric_row("Variación bruta mensual", f"+{_money(plan['delta_usd'])} ({plan['delta_percent']:.1f}%)"),
                    _metric_row("Promedio diario bruto", _money(daily_plan["after"]["gross_usd"])),
                    _metric_row("Día normal bruto estimado", _money(normal_day_plan["after"]["gross_usd"])),
                    _metric_row("Variación en día normal", f"+{_money(normal_day_plan['delta_usd'])}"),
                    ft.Divider(),
                    ft.Text("Mejor objetivo de ahorro", weight=ft.FontWeight.BOLD, color=INK),
                ]
                recommended = targets.get("recommended")
                if recommended:
                    goal_actions = []
                    if recommended["additional_parcels"]:
                        goal_actions.append(f"{recommended['additional_parcels']} parcelas")
                    if recommended["additional_badges"]:
                        goal_actions.append(f"{recommended['additional_badges']} insignias")
                    strategy_controls.extend(
                        [
                            ft.Text(f"{recommended['name']}: " + " + ".join(goal_actions), color=INK),
                            _metric_row("Coste del objetivo", f"{recommended['cost_ab']:,} AB"),
                            _metric_row("AB que faltan para alcanzarlo", f"{recommended['ab_to_save']:,} AB"),
                            _metric_row("Mejora mensual bruta estimada", f"+{_money(recommended['monthly_income_delta'])}"),
                            _metric_row("Mejora mensual por cada 1.000 AB", _money(recommended["income_delta_per_1000_ab"])),
                            ft.Text(str(recommended["explanation"]), size=12, color=MUTED),
                        ]
                    )
                    alternatives = targets.get("alternatives") or []
                    if alternatives:
                        strategy_controls.append(ft.Text("Otras opciones comparadas", size=12, weight=ft.FontWeight.BOLD, color=INK))
                        for alternative in alternatives:
                            strategy_controls.append(
                                ft.Text(
                                    f"- {alternative['name']}: {alternative['cost_ab']:,} AB, "
                                    f"faltan {alternative['ab_to_save']:,} AB, "
                                    f"+{_money(alternative['monthly_income_delta'])}/mes "
                                    f"({_money(alternative['income_delta_per_1000_ab'])} por 1.000 AB).",
                                    size=12,
                                    color=MUTED,
                                )
                            )
                elif targets.get("no_more_badge_tiers") and targets.get("no_future_parcel_boost_drop"):
                    strategy_controls.append(
                        ft.Text(
                            "Ya tienes el boost x2 y el bonus máximo de insignias. "
                            "Las parcelas siguen aumentando el ingreso; no quedan más hitos de boost o insignias.",
                            color=INK,
                        )
                    )
                strategy_controls.append(
                    ft.Text(
                        "Los objetivos se ordenan por mejora mensual estimada por AB. "
                        "Las parcelas nuevas usan rareza promedio; no se estima el tiempo de ahorro.",
                        size=12,
                        color=MUTED,
                    )
                )
                income_feedback.controls.append(
                    _panel(ft.Column(controls=strategy_controls, spacing=8))
                )
        except ValueError as exc:
            income_feedback.controls.append(ft.Text(str(exc), color=RED))
        page.update()

    def game_result(e: ft.Event[ft.Button]) -> None:
        game_feedback.controls.clear()
        if data_error and not records:
            game_feedback.controls.append(ft.Text(f"No se pudo leer el registro: {data_error}", color=RED))
            page.update()
            return
        try:
            prediction = predict_event(
                records,
                game_field.value or "Racer",
                prediction_event_date,
            )
            pool = prediction["pool"]
            selected_position = int(target_field.value or "25")
            selected = prediction["thresholds"][selected_position]
            duration_hours = prediction["duration_minutes"] / 60

            game_feedback.controls.append(
                _panel(
                    ft.Column(
                        controls=[
                            ft.Text(f"Bolsa estimada · {_money(pool['estimated_coins'])} monedas", size=19, weight=ft.FontWeight.BOLD, color=INK),
                            ft.Text(
                                f"Rango histórico: {pool['lower_estimate']:,}–{pool['upper_estimate']:,} · {pool['sample_events']} eventos comparables",
                                size=13,
                                color=MUTED,
                            ),
                            ft.Text(
                                f"Evento de {duration_hours:g} h · confianza {pool['confidence']}",
                                size=12,
                                color=AMBER if pool["confidence"] == "baja" else TEAL,
                            ),
                        ],
                        spacing=6,
                    )
                )
            )
            game_feedback.controls.append(
                _panel(
                    ft.Column(
                        controls=[
                            ft.Text(f"Objetivo: puesto {selected_position}", size=13, color=MUTED),
                            ft.Text(f"{selected['estimated_victories']} victorias estimadas", size=27, weight=ft.FontWeight.BOLD, color=TEAL),
                            ft.Text(
                                f"Rango orientativo: {selected['lower_estimate']}–{selected['upper_estimate']} · "
                                f"basado en {selected['sample_events']} eventos comparables",
                                size=13,
                                color=INK,
                            ),
                        ],
                        spacing=7,
                    )
                )
            )
            game_feedback.controls.append(
                ft.Column(
                    controls=[
                        _section_heading("Todos los objetivos"),
                        *[
                            _metric_row(
                                f"Puesto {position}",
                                f"{prediction['thresholds'][position]['estimated_victories']} victorias",
                            )
                            for position in TARGET_POSITIONS
                        ],
                    ],
                    spacing=8,
                )
            )
            if pool["confidence"] == "baja":
                game_feedback.controls.append(
                    ft.Text(
                        "Estimación orientativa: hay pocos torneos regulares comparables de 12 h.",
                        size=12,
                        color=AMBER,
                    )
                )
        except (ValueError, KeyError) as exc:
            message = str(exc)
            if game_field.value == "Golf" and (
                "no earlier active history" in message
                or "no usable rank observations" in message
            ):
                message = (
                    "Aún no hay suficientes datos del Golf nuevo para esta predicción. "
                    "Se necesita un evento anterior cargado con observaciones de victorias."
                )
            game_feedback.controls.append(ft.Text(message, color=AMBER if game_field.value == "Golf" else RED))
        page.update()

    income_view = ft.Column(
        controls=[
            _section_heading("Ingresos", "Media mensual bruta en USD"),
            ft.Text("Parcelas por rareza", size=14, weight=ft.FontWeight.BOLD, color=INK),
            ft.Row(controls=[rarity_fields["common"], rarity_fields["rare"]], spacing=10),
            ft.Row(controls=[rarity_fields["epic"], rarity_fields["legendary"]], spacing=10),
            ft.Row(controls=[badge_field, normal_hours_field], spacing=10),
            ft.Text(
                "Introduce las horas x50 que realmente prevés activar (0–64 h/mes). Las horas no impulsadas se calculan a x1.",
                size=12,
                color=MUTED,
            ),
            srb_hours_field,
            ft.Text(
                "Compara tu ingreso mensual actual con el estimado al añadir esa cantidad de parcelas, usando rareza promedio.",
                size=12,
                color=MUTED,
            ),
            purchase_field,
            ft.Text(
                "Indica tu saldo actual: verás la mejor opción que puedes comprar y el próximo objetivo de ahorro entre parcelas, insignias y combinaciones. No se guarda.",
                size=12,
                color=MUTED,
            ),
            budget_field,
            ft.Button("Calcular ingresos", icon=ft.Icons.CALCULATE, on_click=income_result),
            save_profile_button,
            profile_feedback,
            income_feedback,
        ],
        spacing=12,
        scroll=ft.ScrollMode.AUTO,
        expand=True,
    )

    minigame_view = ft.Column(
        controls=[
            _section_heading("Minijuegos", "Victorias orientativas para alcanzar el puesto"),
            ft.Row(controls=[game_field, target_field], spacing=10),
            ft.Row(controls=[ft.Text("Fecha del evento", expand=True), date_field]),
            prediction_date_feedback,
            ft.Button("Calcular predicción", icon=ft.Icons.INSIGHTS, on_click=game_result),
            game_feedback,
        ],
        spacing=12,
        scroll=ft.ScrollMode.AUTO,
        expand=True,
    )

    support_panel = ft.Column(
        controls=[
            support_category_field,
            support_subject_field,
            support_message_field,
            support_contact_email_field,
            send_support_ticket_button,
            support_feedback,
        ],
        spacing=10,
        visible=False,
    )
    coins_panel = ft.Column(
        controls=[coin_summary_feedback, coin_summary_view],
        spacing=8,
        visible=False,
    )

    async def refresh_coin_summary() -> None:
        if not session or supabase is None:
            return
        try:
            rows = await asyncio.to_thread(
                supabase.get_my_coin_summary, session["access_token"]
            )
            def summary_order(item: dict) -> tuple[int, int]:
                label = str(item.get("period_label") or "")
                if label.startswith("Acumulado"):
                    return (0, 0)
                if "curso" in label.casefold():
                    return (1, 0)
                period = item.get("period_start")
                return (2, -date.fromisoformat(str(period)).toordinal()) if period else (3, 0)

            rows = sorted(rows, key=summary_order)
            coin_summary_view.controls.clear()
            for item in rows:
                label = str(item.get("period_label") or "")
                if "curso" in label.casefold():
                    label = "Acumulado del año en curso"
                if item.get("period_start"):
                    month = date.fromisoformat(str(item["period_start"]))
                    month_name = (
                        "enero", "febrero", "marzo", "abril", "mayo", "junio",
                        "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
                    )[month.month - 1]
                    label = f"{month_name.capitalize()} {month.year}"
                value = item.get("net_ab") or 0
                coin_summary_view.controls.append(
                    _panel(
                        ft.Row(
                            controls=[
                                ft.Text(label, color=INK, expand=True),
                                ft.Text(f"{value:+,} AB" if value else "0 AB", color=TEAL, weight=ft.FontWeight.BOLD),
                            ],
                            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        )
                    )
                )
                if int(item.get("pending_results") or 0):
                    coin_summary_view.controls.append(
                        ft.Text(
                            f"{item['pending_results']} resultado(s) aprobado(s) aún sin premio cargado.",
                            size=12,
                            color=AMBER,
                        )
                    )
            coin_summary_feedback.value = "AB netos de partidas aprobadas."
            coin_summary_feedback.color = MUTED
        except SupabaseError as exc:
            coin_summary_feedback.value = f"No se pudieron cargar tus AB: {exc}"
            coin_summary_feedback.color = RED
        page.update()

    async def save_ranking_consent(e: ft.Event[ft.Button]) -> None:
        if not session or supabase is None:
            return
        try:
            await asyncio.to_thread(
                supabase.set_ranking_consent,
                bool(ranking_consent.value),
                bool(ranking_show_username.value),
                session["access_token"],
            )
            if not ranking_consent.value:
                message = "Tu participación en el ranking está desactivada."
            elif ranking_show_username.value:
                message = "Participas en el ranking con tu nickname."
            else:
                message = "Participas en el ranking como Anónimo."
            ranking_consent_feedback.value = message
            ranking_consent_feedback.color = TEAL
            await load_ranking()
        except SupabaseError as exc:
            ranking_consent_feedback.value = str(exc)
            ranking_consent_feedback.color = RED
        page.update()

    save_ranking_consent_button.on_click = save_ranking_consent

    def ranking_consent_changed(e: ft.Event[ft.Checkbox]) -> None:
        ranking_show_username.disabled = not bool(ranking_consent.value)
        if ranking_show_username.disabled:
            ranking_show_username.value = False
        page.update()

    ranking_consent.on_change = ranking_consent_changed

    async def load_ranking() -> None:
        if not session or supabase is None:
            return
        try:
            rows = await asyncio.to_thread(
                supabase.get_public_leaderboard,
                ranking_metric,
                session["access_token"],
            )
            ranking_rows_view.controls.clear()
            ranking_metric_label.value = (
                "Top de parcelas" if ranking_metric == "parcels" else "AB netos del mes"
            )
            if not rows:
                ranking_rows_view.controls.append(
                    ft.Text("Aún no hay participantes que hayan dado su consentimiento.", color=MUTED)
                )
            podium = rows[:3]
            podium_colors = ("#F6D365", "#DCE5E2", "#E6B17E")
            for place, entry in enumerate(podium, start=1):
                metric_value = (
                    f"{entry['parcel_count']:,} parcelas"
                    if ranking_metric == "parcels"
                    else f"{entry['net_ab']:+,} AB" if entry['net_ab'] else "0 AB"
                )
                note = " · parcial: faltan premios" if ranking_metric == "monthly_ab" and entry.get("incomplete") else ""
                ranking_rows_view.controls.append(
                    _panel(
                        ft.Row(
                            controls=[
                                ft.Text(f"{place}º", size=22, weight=ft.FontWeight.BOLD, color=INK),
                                ft.Text(str(entry["username"]), expand=True, weight=ft.FontWeight.BOLD, color=INK),
                                ft.Text(metric_value + note, color=INK, size=13),
                            ],
                            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        )
                    )
                )
                ranking_rows_view.controls[-1].bgcolor = podium_colors[place - 1]
            ranking_rest_view.controls.clear()
            for place, entry in enumerate(rows[3:], start=4):
                metric_value = (
                    f"{entry['parcel_count']:,} parcelas"
                    if ranking_metric == "parcels"
                    else f"{entry['net_ab']:+,} AB" if entry['net_ab'] else "0 AB"
                )
                if ranking_metric == "monthly_ab" and entry.get("incomplete"):
                    metric_value += " · parcial"
                ranking_rest_view.controls.append(
                    _panel(ft.Row(
                        controls=[ft.Text(f"{place}.", width=38), ft.Text(str(entry["username"]), expand=True), ft.Text(metric_value)],
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    ))
                )
            ranking_rest_button.visible = bool(rows[3:])
            ranking_feedback.value = "Actualizado ahora. Los AB reflejan el mes natural en España."
            ranking_feedback.color = MUTED
        except SupabaseError as exc:
            ranking_feedback.value = f"No se pudo cargar el ranking: {exc}"
            ranking_feedback.color = RED
        page.update()

    def start_ranking_refresh() -> None:
        nonlocal ranking_poll_future
        if ranking_poll_future is None or ranking_poll_future.done():
            ranking_poll_future = page.run_task(ranking_poll_loop)

    async def ranking_poll_loop() -> None:
        nonlocal ranking_poll_future
        try:
            while session and ranking_view.visible:
                await asyncio.sleep(60)
                if session and ranking_view.visible:
                    await load_ranking()
        finally:
            ranking_poll_future = None

    def choose_ranking_metric(metric: str) -> Callable[[ft.Event[ft.Button]], None]:
        def handler(e: ft.Event[ft.Button]) -> None:
            nonlocal ranking_metric
            ranking_metric = metric
            page.run_task(load_ranking)
        return handler

    def toggle_account_panel(panel: ft.Column, other: ft.Column, loader=None) -> Callable[[ft.Event[ft.Button]], None]:
        def handler(e: ft.Event[ft.Button]) -> None:
            panel.visible = not panel.visible
            if panel.visible:
                other.visible = False
            if panel.visible and loader:
                page.run_task(loader)
            page.update()
        return handler

    coin_menu_button = ft.Button(
        "Monedas ganadas", icon=ft.Icons.PAID,
        on_click=toggle_account_panel(coins_panel, support_panel, refresh_coin_summary),
        expand=True,
    )
    support_menu_button = ft.Button(
        "Soporte y sugerencias", icon=ft.Icons.SUPPORT_AGENT,
        on_click=toggle_account_panel(support_panel, coins_panel),
        expand=True,
    )
    ranking_rest_view = ft.Column(spacing=6, visible=False)
    ranking_rest_button = ft.Button("Mostrar el resto de la clasificación", visible=False)
    ranking_rest_button.on_click = lambda e: (
        setattr(ranking_rest_view, "visible", not ranking_rest_view.visible), page.update()
    )

    ranking_view = ft.Column(
        controls=[
            _section_heading("Ranking", "Participación voluntaria; muestra nickname, parcelas totales o AB netos del mes."),
            ft.Row(
                controls=[
                    ft.Button("Parcelas", on_click=choose_ranking_metric("parcels"), expand=True),
                    ft.Button("AB netos", on_click=choose_ranking_metric("monthly_ab"), expand=True),
                    ft.Button("Actualizar", icon=ft.Icons.REFRESH, on_click=lambda e: page.run_task(load_ranking)),
                ],
                spacing=8,
            ),
            ranking_metric_label,
            ranking_feedback,
            ranking_rows_view,
            ranking_rest_button,
            ranking_rest_view,
        ],
        spacing=10,
        scroll=ft.ScrollMode.AUTO,
        expand=True,
    )

    account_view = ft.Column(
        controls=[
            _section_heading("Mi cuenta", "Tu perfil personal"),
            account_identity,
            account_feedback,
            sign_out_button,
            ft.Text(
                "Tu perfil y tus partidas son privados; las observaciones aprobadas se comparten sin identificar al jugador.",
                size=12,
                color=MUTED,
            ),
            ft.Row([coin_menu_button, support_menu_button], spacing=8),
            coins_panel,
            support_panel,
            _section_heading("Participación en el ranking"),
            ft.Text(
                "La participación está desactivada por defecto. Si la activas, tus parcelas y AB netos del mes aparecerán como Anónimo, salvo que marques mostrar tu nickname. Puedes retirarte cuando quieras.",
                size=12,
                color=MUTED,
            ),
            ranking_consent,
            ranking_show_username,
            save_ranking_consent_button,
            ranking_consent_feedback,
        ],
        spacing=12,
        scroll=ft.ScrollMode.AUTO,
        expand=True,
    )

    render_game_history()
    results_view = ft.Column(
        controls=[
            _section_heading("Resultados", "Guarda y consulta tus partidas"),
            result_feedback,
            result_format_field,
            ft.Row(
                controls=[
                    result_game_field,
                    ft.Column(controls=[ft.Text("Fecha", size=12, color=MUTED), result_date_field], spacing=2),
                ],
                spacing=10,
                vertical_alignment=ft.CrossAxisAlignment.END,
            ),
            result_date_feedback,
            ft.Row(controls=[result_wins_field, result_position_field], spacing=10),
            result_regular_details_row,
            result_played_minutes_field,
            result_phase_field,
            save_game_result_button,
            _section_heading("Mis partidas"),
            result_history,
            ft.Row(
                controls=[history_previous_button, history_page_label, history_next_button],
                alignment=ft.MainAxisAlignment.CENTER,
            ),
        ],
        spacing=12,
        scroll=ft.ScrollMode.AUTO,
        expand=True,
    )

    async def reload_pending_results(
        *, notify_new: bool = False, render_view: bool = True
    ) -> None:
        nonlocal known_pending_results
        if not session or session.get("is_admin") != "true":
            return
        try:
            pending = await asyncio.to_thread(
                supabase.get_pending_results, session["access_token"]
            )
            current = {
                int(item["id"]): tuple(
                    item.get(key)
                    for key in ("game", "event_date", "victories", "final_position", "losses", "activity_phase")
                )
                for item in pending
            }
            first_check = known_pending_results is None
            new_count = (
                len(current)
                if known_pending_results is None
                else sum(
                    1 for result_id, signature in current.items()
                    if known_pending_results.get(result_id) != signature
                )
            )
            known_pending_results = current
            current_ids = set(current)
            admin_nav_button.content = f"Admin ({len(current_ids)})" if current_ids else "Admin"
            if render_view:
                pending_results_view.controls.clear()
                if not pending:
                    pending_results_view.controls.append(
                        ft.Text("No hay resultados pendientes de revisión.", size=13, color=MUTED)
                    )
                grouped: dict[tuple[str, str], list[dict]] = {}
                for item in pending:
                    grouped.setdefault((str(item["event_date"]), str(item["game"])), []).append(item)
                for (event_date, game), items in grouped.items():
                    parsed_date = date.fromisoformat(event_date)
                    pending_results_view.controls.append(
                        _section_heading(f"{game} · {parsed_date:%d/%m/%Y}")
                    )
                    pending_results_view.controls.extend(make_pending_result(item) for item in items)
            admin_feedback.value = f"{len(pending)} resultados pendientes."
            admin_feedback.color = MUTED
            if notify_new and new_count:
                message = f"Tienes {new_count} resultados pendientes de revisar." if first_check else (
                    f"Han llegado {new_count} resultados nuevos para revisar."
                )
                page.show_dialog(
                    ft.SnackBar(ft.Text(message), duration=ft.Duration(seconds=6))
                )
        except SupabaseError as exc:
            admin_feedback.value = f"No se pudo consultar la cola de revisión: {exc}"
            admin_feedback.color = RED
        page.update()

    async def admin_notification_loop() -> None:
        nonlocal admin_poll_future
        try:
            while session.get("is_admin") == "true":
                await asyncio.sleep(45)
                if session.get("is_admin") == "true":
                    await reload_pending_results(notify_new=True, render_view=False)
        finally:
            admin_poll_future = None

    async def reload_support_tickets() -> None:
        if not session or session.get("is_admin") != "true":
            return
        try:
            tickets = await asyncio.to_thread(
                supabase.get_support_tickets, session["access_token"]
            )
            support_tickets_view.controls.clear()
            if not tickets:
                support_tickets_view.controls.append(
                    ft.Text("Todavía no hay reportes.", size=13, color=MUTED)
                )
            for ticket in tickets:
                status_field = ft.Dropdown(
                    label="Estado",
                    value=ticket["status"],
                    options=[
                        ft.DropdownOption(key="new", text="Nuevo"),
                        ft.DropdownOption(key="reviewing", text="En revisión"),
                        ft.DropdownOption(key="resolved", text="Resuelto"),
                    ],
                    width=160,
                )

                async def save_ticket_status(
                    e: ft.Event[ft.Button],
                    *, ticket_id: int = int(ticket["id"]),
                    field: ft.Dropdown = status_field,
                ) -> None:
                    try:
                        await asyncio.to_thread(
                            supabase.update_support_ticket,
                            ticket_id,
                            field.value or "new",
                            session["access_token"],
                        )
                        support_admin_feedback.value = "Estado del reporte actualizado."
                        support_admin_feedback.color = TEAL
                        await reload_support_tickets()
                    except SupabaseError as exc:
                        support_admin_feedback.value = str(exc)
                        support_admin_feedback.color = RED
                        page.update()

                created_at = str(ticket.get("created_at", ""))[:16].replace("T", " ")
                category_label = {
                    "bug": "Problema",
                    "idea": "Sugerencia",
                    "other": "Otro",
                }.get(ticket.get("category"), "Reporte")
                contact = ticket.get("contact_email") or "Sin correo de respuesta"
                support_tickets_view.controls.append(
                    _panel(
                        ft.Column(
                            controls=[
                                ft.Text(
                                    f"{category_label} · {ticket.get('subject', '')}",
                                    weight=ft.FontWeight.BOLD,
                                    color=INK,
                                ),
                                ft.Text(
                                    f"{ticket.get('username') or 'Usuario'} · {created_at} · {contact}",
                                    size=12,
                                    color=MUTED,
                                ),
                                ft.Text(str(ticket.get("message", "")), selectable=True, color=INK),
                                ft.Row(
                                    controls=[
                                        status_field,
                                        ft.Button(
                                            "Guardar",
                                            icon=ft.Icons.SAVE,
                                            on_click=save_ticket_status,
                                        ),
                                    ],
                                    spacing=8,
                                ),
                            ],
                            spacing=8,
                        )
                    )
                )
            support_admin_feedback.value = f"{len(tickets)} reportes cargados."
            support_admin_feedback.color = MUTED
        except SupabaseError as exc:
            support_admin_feedback.value = f"No se pudieron consultar los reportes: {exc}"
            support_admin_feedback.color = RED
        page.update()

    def start_admin_notifications() -> None:
        nonlocal admin_poll_future
        if admin_poll_future is None or admin_poll_future.done():
            admin_poll_future = page.run_task(admin_notification_loop)

    async def load_admin_event_data() -> None:
        nonlocal admin_event_exists
        if not session or session.get("is_admin") != "true":
            return
        admin_event_exists = False
        for field in (
            admin_total_coins_field,
            *admin_top_award_fields.values(),
            *admin_tier_fields.values(),
        ):
            field.value = ""
        admin_event_start_field.value = ""
        try:
            event = await asyncio.to_thread(
                supabase.get_admin_event_data,
                admin_game_field.value or "Racer",
                admin_event_date.isoformat(),
                admin_format_field.value or "regular_tournament",
                session["access_token"],
            )
            if event and not event.get("archived"):
                admin_event_exists = True
                admin_game_field.value = event["game"]
                admin_total_coins_field.value = str(event["total_coins"] or "")
                admin_event_start_field.value = str(event.get("event_start_local") or "").replace("T", " ")[:16]
                loaded_top_positions: set[int] = set()
                for tier in event.get("tiers", []):
                    bracket = (int(tier["position_min"]), int(tier["position_max"]))
                    if bracket[0] == bracket[1] and bracket[0] in admin_top_award_fields:
                        admin_top_award_fields[bracket[0]].value = str(tier["coins_awarded"])
                        loaded_top_positions.add(bracket[0])
                    elif bracket in admin_tier_fields:
                        admin_tier_fields[bracket].value = str(tier["coins_awarded"])
                if event.get("event_format") == "saturday_global" and not event.get("total_coins"):
                    admin_feedback.value = "Horario existente cargado; añade la bolsa y los ocho premios cuando estén disponibles."
                else:
                    missing_top_positions = set(admin_top_award_fields) - loaded_top_positions
                    admin_feedback.value = (
                        "Evento existente cargado; completa los premios que faltan del top 1–3."
                        if missing_top_positions
                        else "Datos existentes del evento cargados."
                    )
            else:
                if admin_format_field.value == "regular_tournament":
                    admin_game_field.value = expected_regular_game(admin_event_date)
                admin_feedback.value = (
                    "Evento mundial nuevo. Registra el inicio local; puedes dejar bolsa y premios vacíos."
                    if admin_format_field.value == "saturday_global"
                    else "Evento regular nuevo."
                )
            admin_feedback.color = MUTED
        except (SupabaseError, KeyError, TypeError, ValueError) as exc:
            admin_event_exists = None
            admin_feedback.value = f"No se pudieron cargar los datos del evento: {exc}"
            admin_feedback.color = RED
        page.update()

    async def save_admin_event(e: ft.Event[ft.Button]) -> None:
        nonlocal admin_event_exists
        if not session or session.get("is_admin") != "true":
            return
        try:
            event_previously_exists = admin_event_exists
            payload = _build_admin_event_payload_v2(
                admin_game_field.value or "Racer",
                admin_event_date,
                admin_format_field.value or "regular_tournament",
                admin_total_coins_field.value or "",
                {position: field.value or "" for position, field in admin_top_award_fields.items()},
                {bracket: field.value or "" for bracket, field in admin_tier_fields.items()},
                admin_event_start_field.value or "",
            )
            await asyncio.to_thread(
                supabase.save_admin_event_data, payload, session["access_token"]
            )
            admin_event_exists = True
            if event_previously_exists is None:
                admin_feedback.value = "Evento guardado o actualizado correctamente."
            else:
                admin_feedback.value = "Evento actualizado correctamente." if event_previously_exists else "Evento guardado correctamente."
            admin_feedback.color = TEAL
            await reload_pending_results()
        except (SupabaseError, ValueError) as exc:
            admin_feedback.value = str(exc)
            admin_feedback.color = RED
        page.update()

    async def add_admin_observation(e: ft.Event[ft.Button]) -> None:
        if not session or session.get("is_admin") != "true":
            return
        try:
            game = admin_game_field.value or "Racer"
            infer_event_duration_minutes(admin_event_date, game)
            observation = _build_admin_observation_payload(
                admin_observation_position.value or "",
                admin_observation_wins.value or "",
            )
            await asyncio.to_thread(
                supabase.add_admin_observation,
                game,
                admin_event_date.isoformat(),
                observation,
                session["access_token"],
            )
            for field in (admin_observation_position, admin_observation_wins):
                field.value = ""
            await refresh_training_records()
            admin_feedback.value = "Observación guardada correctamente."
            admin_feedback.color = TEAL
        except (SupabaseError, ValueError) as exc:
            admin_feedback.value = str(exc)
            admin_feedback.color = RED
        page.update()

    async def refresh_admin(e: ft.Event[ft.Button]) -> None:
        await reload_pending_results()

    async def evaluate_model_weights(e: ft.Event[ft.Button]) -> None:
        model_eval_feedback.controls.clear()
        if not session or session.get("is_admin") != "true":
            return
        loaded = await refresh_training_records()
        if not loaded:
            model_eval_feedback.controls.append(
                ft.Text("No se pudieron cargar las observaciones de Supabase.", color=RED)
            )
            page.update()
            return
        try:
            scenarios = compare_recency_scenarios(records)
            for name, result in scenarios.items():
                label = "Ponderación actual" if name == "actual" else f"Peso reciente · vida media {name.replace('_dias', '')} días"
                lines = [
                    _section_heading(label),
                    _metric_row("Eventos evaluados", str(result["evaluated_events"])),
                    _metric_row("Error medio bolsa (MAE)", "N/D" if result["pool_mae"] is None else f"{result['pool_mae']:,.0f}"),
                    _metric_row(
                        "Referencia · último evento del mismo juego (MAE)",
                        "N/D" if result["last_same_game_pool_mae"] is None else f"{result['last_same_game_pool_mae']:,.0f}",
                    ),
                    _metric_row(
                        "Referencia · mediana histórica del juego (MAE)",
                        "N/D" if result["historical_same_game_median_pool_mae"] is None else f"{result['historical_same_game_median_pool_mae']:,.0f}",
                    ),
                ]
                for position in TARGET_POSITIONS:
                    mae = result["victory_mae_by_position"][position]
                    samples = result["victory_sample_count_by_position"][position]
                    baseline_mae = result["historical_same_position_victory_mae"][position]
                    detail = "N/D" if mae is None else f"{mae:.1f} victorias"
                    if baseline_mae is not None:
                        detail += f" · referencia {baseline_mae:.1f}"
                    lines.append(
                        _metric_row(
                            f"Error victorias · puesto {position} (n={samples})",
                            detail,
                        )
                    )
                model_eval_feedback.controls.append(_panel(ft.Column(lines, spacing=5)))
            model_eval_feedback.controls.append(
                ft.Text(
                    "Backtest cronológico por evento; no cambia el modelo activo. Con pocas fechas, compara como señal inicial y no como prueba definitiva.",
                    size=12,
                    color=AMBER,
                )
            )
        except (ValueError, KeyError) as exc:
            model_eval_feedback.controls.append(ft.Text(f"No se pudo evaluar el modelo: {exc}", color=RED))
        page.update()

    def review_action(item: dict, approve: bool, note_field: ft.TextField) -> Callable[[ft.Event[ft.Button]], object]:
        async def handler(e: ft.Event[ft.Button]) -> None:
            if not session or session.get("is_admin") != "true":
                return
            try:
                total_coins = int(item["total_coins"]) if approve and item.get("total_coins") is not None else None
                duration = 720 if approve else None
                await asyncio.to_thread(
                    supabase.review_result,
                    int(item["id"]), approve, total_coins, duration,
                    (note_field.value or "").strip(), session["access_token"],
                )
                admin_feedback.value = "Resultado aprobado." if approve else "Resultado rechazado."
                admin_feedback.color = TEAL
                if approve:
                    await refresh_training_records()
                await reload_pending_results()
                await refresh_game_history()
            except (SupabaseError, ValueError, KeyError) as exc:
                admin_feedback.value = str(exc)
                admin_feedback.color = RED
                page.update()

        return handler

    def make_pending_result(item: dict) -> ft.Control:
        note_field = ft.TextField(label="Nota de revisión (opcional)", multiline=True, min_lines=1, max_lines=3)
        identity = item.get("username") or "Usuario"
        position = item.get("final_position")
        rank_label = f"Puesto {position}" if position is not None else "Sin puesto indicado"
        if item.get("event_format") == "saturday_global":
            approval_detail = "Se guardará para el historial y el cálculo de AB; este formato aún no se predice."
        elif position is not None and (int(position) < 4 or int(position) > 1500):
            approval_detail = "Se guardará en el historial personal; no se usa en predicciones."
        elif item.get("event_ready"):
            approval_detail = "Se incorporará a las predicciones al aprobarlo."
        else:
            approval_detail = "Se puede aprobar ahora; se incorporará al modelo cuando estén cargados los datos del evento."
        return _panel(
            ft.Column(
                controls=[
                    ft.Text(identity, weight=ft.FontWeight.BOLD, color=INK),
                    ft.Text(f"{rank_label} · {item['victories']} victorias · "
                            f"{item.get('losses') if item.get('losses') is not None else 'derrotas N/D'} derrotas", size=13, color=MUTED),
                    ft.Text(
                        approval_detail,
                        size=12,
                        color=TEAL if item.get("event_ready") else AMBER,
                    ),
                    note_field,
                    ft.Row(
                        controls=[
                            ft.Button(
                                "Aprobar",
                                icon=ft.Icons.CHECK,
                                disabled=(position is None or int(position) < 1),
                                on_click=review_action(item, True, note_field),
                            ),
                            ft.Button(
                                "Rechazar",
                                icon=ft.Icons.CLOSE,
                                style=ft.ButtonStyle(bgcolor="#FCE8E8", color=RED),
                                on_click=review_action(item, False, note_field),
                            ),
                        ],
                        spacing=8,
                    ),
                ],
                spacing=8,
            )
        )

    admin_view = ft.Column(
        controls=[
            _section_heading("Administración"),
            admin_feedback,
            _section_heading("Datos del evento", "Cada premio por puesto o tramo corresponde a cada jugador; la bolsa total es el acumulado del evento."),
            admin_format_field,
            ft.Row(controls=[admin_game_field, ft.Column(controls=[ft.Text("Fecha del evento", size=12, color=MUTED), admin_event_date_button], spacing=2)], spacing=10, vertical_alignment=ft.CrossAxisAlignment.END),
            admin_event_start_field,
            admin_total_coins_field,
            _section_heading("Premios individuales · Top 1–3"),
            *[admin_top_award_fields[position] for position in (1, 2, 3)],
            _section_heading("Premios agregados por tramo"),
            *[admin_tier_fields[bracket] for bracket in PRIZE_TIERS],
            ft.Button("Guardar evento", icon=ft.Icons.SAVE, on_click=save_admin_event),
            _section_heading("Añadir observación anónima"),
            ft.Row(controls=[admin_observation_position, admin_observation_wins], spacing=10),
            ft.Button("Añadir observación", icon=ft.Icons.ADD, on_click=add_admin_observation),
            _section_heading("Revisión del modelo"),
            ft.Text(
                "Compara el método actual con pesos temporales alternativos usando solo eventos anteriores a cada predicción.",
                size=12,
                color=MUTED,
            ),
            ft.Button("Evaluar ponderación reciente", icon=ft.Icons.INSIGHTS, on_click=evaluate_model_weights),
            model_eval_feedback,
            ft.Row(
                controls=[
                    _section_heading("Resultados de usuarios"),
                    ft.Button("Actualizar", icon=ft.Icons.REFRESH, on_click=refresh_admin),
                ],
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            ),
            pending_results_view,
            ft.Row(
                controls=[
                    _section_heading("Reportes y sugerencias"),
                    ft.Button(
                        "Actualizar",
                        icon=ft.Icons.REFRESH,
                        on_click=lambda e: page.run_task(reload_support_tickets),
                    ),
                ],
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            ),
            support_admin_feedback,
            support_tickets_view,
        ],
        spacing=12,
        scroll=ft.ScrollMode.AUTO,
        expand=True,
    )

    nav_buttons: list[ft.Button] = []
    app_views = [income_view, minigame_view, account_view, results_view, ranking_view, admin_view]

    def select_view(index: int) -> Callable[[ft.Event[ft.Button]], None]:
        def handler(e: ft.Event[ft.Button]) -> None:
            for view_index, view in enumerate(app_views):
                view.visible = view_index == index
            for button_index, button in enumerate(nav_buttons):
                button.style = ft.ButtonStyle(
                    bgcolor=TEAL if button_index == index else "transparent",
                    color="white" if button_index == index else INK,
                )
            page.update()
            if index == 3 and session:
                page.run_task(refresh_game_history)
            if index == 2 and session and coins_panel.visible:
                page.run_task(refresh_coin_summary)
            if index == 4 and session:
                page.run_task(load_ranking)
                start_ranking_refresh()
            if index == 5 and session.get("is_admin") == "true":
                page.run_task(reload_pending_results)
                page.run_task(reload_support_tickets)

        return handler

    nav_buttons.extend(
        [
            ft.Button(
                "Ingresos",
                icon=ft.Icons.MONETIZATION_ON,
                style=ft.ButtonStyle(bgcolor=TEAL, color="white"),
                on_click=select_view(0),
                expand=True,
            ),
            ft.Button(
                "Minijuegos",
                icon=ft.Icons.SPORTS_ESPORTS,
                style=ft.ButtonStyle(bgcolor="transparent", color=INK),
                on_click=select_view(1),
                expand=True,
            ),
            ft.Button(
                "Mi cuenta",
                icon=ft.Icons.ACCOUNT_CIRCLE,
                style=ft.ButtonStyle(bgcolor="transparent", color=INK),
                on_click=select_view(2),
                expand=True,
            ),
            ft.Button(
                "Resultados",
                icon=ft.Icons.HISTORY,
                style=ft.ButtonStyle(bgcolor="transparent", color=INK),
                on_click=select_view(3),
                expand=True,
            ),
            ft.Button(
                "Ranking",
                icon=ft.Icons.LEADERBOARD,
                style=ft.ButtonStyle(bgcolor="transparent", color=INK),
                on_click=select_view(4),
                expand=True,
            ),
            ft.Button(
                "Admin",
                icon=ft.Icons.ADMIN_PANEL_SETTINGS,
                style=ft.ButtonStyle(bgcolor="transparent", color=INK),
                on_click=select_view(5),
                expand=True,
                visible=False,
            ),
        ]
    )
    admin_nav_button = nav_buttons[5]
    minigame_view.visible = False
    account_view.visible = False
    results_view.visible = False
    ranking_view.visible = False
    admin_view.visible = False

    login_landing_button = ft.Button(
        "Iniciar sesión", icon=ft.Icons.LOGIN,
        on_click=lambda e: show_auth_form("login"), expand=True,
        disabled=supabase is None or session_restore_pending,
    )
    register_landing_button = ft.Button(
        "Crear cuenta", icon=ft.Icons.PERSON_ADD,
        on_click=lambda e: show_auth_form("register"), expand=True,
        disabled=supabase is None or session_restore_pending,
    )
    auth_entry_buttons = [login_landing_button, register_landing_button]
    auth_landing = ft.Column(
        controls=[
            _section_heading(f"Bienvenido a {APP_NAME}", "Inicia sesión o crea tu cuenta para continuar"),
            ft.Row(
                controls=[
                    login_landing_button,
                    register_landing_button,
                ],
                spacing=10,
            ),
        ],
        spacing=18,
    )
    auth_form = ft.Column(spacing=12)

    def show_auth_form(mode: str | None) -> None:
        auth_landing.visible = mode is None
        auth_form.controls = []
        if mode:
            auth_form.controls.extend([_section_heading("Crear cuenta" if mode == "register" else "Iniciar sesión")])
            if mode == "register":
                auth_form.controls.append(username_field)
            auth_form.controls.extend([email_field, password_field])
            auth_form.controls.append(sign_up_button if mode == "register" else sign_in_button)
            auth_form.controls.append(ft.TextButton("Volver", on_click=lambda e: show_auth_form(None)))
        sign_in_button.disabled = supabase is None or session_restore_pending
        sign_up_button.disabled = supabase is None or session_restore_pending
        auth_feedback.value = (
            "Configura Supabase en el archivo .env para habilitar el acceso."
            if supabase is None
            else "Comprobando sesión guardada…" if session_restore_pending else ""
        )
        page.update()

    auth_panel = ft.Container(
        content=ft.Column(
            controls=[auth_landing, auth_form, auth_feedback],
            spacing=18,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        ),
        width=min(420, max(0, (page.width or 452) - 32)),
    )
    auth_layout = ft.Column(
        controls=[
            ft.Text(APP_NAME.upper(), size=13, weight=ft.FontWeight.BOLD, color=TEAL),
            auth_panel,
        ],
        spacing=18,
        alignment=ft.MainAxisAlignment.CENTER,
        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
        expand=True,
        scroll=ft.ScrollMode.AUTO,
    )
    auth_block = ft.Container(
        width=min(420, max(0, (page.width or 452) - 32)),
        height=max(0, (page.height or 700) - 32),
        content=auth_layout,
    )
    auth_view = ft.Container(
        expand=True,
        alignment=ft.Alignment.CENTER,
        content=auth_block,
    )

    def resize_auth_view(e: ft.ControlEvent) -> None:
        available_width = min(420, max(0, (page.width or 452) - 32))
        auth_block.width = available_width
        auth_panel.width = available_width
        available_height = max(0, (page.height or 700) - 32)
        auth_block.height = available_height
        auth_layout.alignment = (
            ft.MainAxisAlignment.CENTER if available_height >= 520 else ft.MainAxisAlignment.START
        )
        page.update()

    page.on_resize = resize_auth_view

    app_shell = ft.Container(
        expand=True,
        content=ft.Column(
            controls=[
                    ft.Container(
                        padding=ft.Padding.symmetric(horizontal=18, vertical=12),
                        bgcolor=SURFACE,
                        border=ft.Border.only(bottom=ft.BorderSide(1, BORDER)),
                        content=ft.Row(
                            controls=[
                                ft.Column(
                                    controls=[
                                        ft.Text(APP_NAME.upper(), size=12, weight=ft.FontWeight.BOLD, color=TEAL),
                                        ft.Text("Tu estrategia, en números", size=12, color=MUTED),
                                    ],
                                    spacing=1,
                                ),
                                ft.Container(expand=True)
                            ],
                            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        ),
                    ),
                    ft.Container(
                        padding=ft.Padding.symmetric(horizontal=16, vertical=8),
                        content=ft.Column(
                            controls=[
                                ft.Row(controls=nav_buttons[:2], spacing=8),
                                ft.Row(controls=nav_buttons[2:4], spacing=8),
                                ft.Row(controls=nav_buttons[4:6], spacing=8),
                                ft.Row(controls=nav_buttons[6:], spacing=8),
                            ],
                            spacing=4,
                        ),
                    ),
                    ft.Container(
                        content=ft.Column(controls=app_views, expand=True),
                        padding=ft.Padding.symmetric(horizontal=16, vertical=4),
                        expand=True,
                    ),
            ],
            spacing=0,
            expand=True,
        ),
    )
    auth_root = ft.SafeArea(expand=True, content=auth_view)
    app_root = ft.SafeArea(expand=True, content=app_shell)
    page.add(
        auth_root
    )
    if supabase is not None:
        page.run_task(restore_session)


def _metric_row(label: str, value: str) -> ft.Control:
    return ft.Row(
        controls=[
            ft.Text(label, color=MUTED, expand=True),
            ft.Text(value, color=INK, weight=ft.FontWeight.W_500),
        ],
        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
    )


if __name__ == "__main__":
    ft.run(main)
