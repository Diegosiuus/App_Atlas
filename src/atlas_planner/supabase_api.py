"""Minimal Supabase Auth and profile REST client for the Flet app."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv is unavailable in the Pyodide browser runtime.
    def load_dotenv(*args, **kwargs) -> bool:
        return False


PROFILE_COLUMNS = (
    "user_id,username,common_parcels,rare_parcels,epic_parcels,legendary_parcels,"
    "badge_count,normal_boost_hours_per_day,srb_boost_hours_per_month,"
    "ranking_opt_in,ranking_show_username"
)
class SupabaseError(RuntimeError):
    """A user-safe error returned by Supabase or the network layer."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class SupabaseConfig:
    url: str
    publishable_key: str
    email_redirect_url: str | None = None

    @classmethod
    def from_environment(cls) -> SupabaseConfig | None:
        project_root = Path(__file__).resolve().parents[2]

        # Desarrollo local: intentar cargar .env
        load_dotenv(project_root / ".env")

        url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
        key = os.getenv("SUPABASE_PUBLISHABLE_KEY", "").strip()
        redirect_url = os.getenv("SUPABASE_EMAIL_REDIRECT_URL", "").strip()

        # Producción/PWA: si no hay .env, usar configuración pública
        if not url or not key:
            try:
                from .config_public import (
                    SUPABASE_URL,
                    SUPABASE_PUBLISHABLE_KEY,
                )

                url = SUPABASE_URL.strip().rstrip("/")
                key = SUPABASE_PUBLISHABLE_KEY.strip()
            except ImportError:
                return None

        if not url or not key or "your-project" in url or "replace_me" in key:
            return None

        return cls(
            url=url,
            publishable_key=key,
            email_redirect_url=redirect_url or None,
        )

    def _request(
        self,
        path: str,
        method: str = "GET",
        payload: dict | None = None,
        access_token: str | None = None,
        prefer: str | None = None,
    ) -> object:
        headers = {
            "apikey": self.publishable_key,
            "Authorization": f"Bearer {access_token or self.publishable_key}",
            "Accept": "application/json",
        }

        if prefer:
            headers["Prefer"] = prefer

        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload)

        url = f"{self.url}{path}"

        # Flet Web/Pyodide: use the browser's fetch API.
        if sys.platform == "emscripten":
            try:
                import asyncio
                from js import fetch
                from pyodide.ffi import to_js

                # Añadir la clave pública a la URL como alternativa
                # a la cabecera apikey en el navegador.
                web_url = url
                separator = "&" if "?" in web_url else "?"
                web_url = (
                    f"{web_url}{separator}"
                    f"apikey={quote(self.publishable_key, safe='')}"
                )

                async def browser_request():
                    # Preparar las opciones de fetch como un objeto JS.
                    options = {
                        "method": method,
                        "headers": {
                            key: value
                            for key, value in headers.items()
                        },
                    }

                    if body is not None:
                        options["body"] = body

                    response = await fetch(
                        web_url,
                        to_js(options),
                    )

                    raw_text = await response.text()

                    return response.status, raw_text

                status, raw_text = asyncio.run(browser_request())

                # Gestionar errores HTTP devueltos por Supabase.
                if status >= 400:
                    try:
                        detail = json.loads(raw_text) if raw_text else {}
                    except (ValueError, TypeError):
                        detail = {}

                    message = (
                        detail.get("msg")
                        or detail.get("message")
                        or detail.get("error_description")
                    )

                    if status == 401:
                        raise SupabaseError(
                            f"Supabase respondió HTTP 401: "
                            f"{message or raw_text or 'Sin detalles'}",
                            status_code=status,
                        )

                    if status == 429:
                        raise SupabaseError(
                            "Demasiados intentos. Espera un momento "
                            "y vuelve a probar.",
                            status_code=status,
                        )

                    raise SupabaseError(
                        f"Supabase respondió HTTP {status}: "
                        f"{raw_text or 'Respuesta sin cuerpo'}",
                        status_code=status,
                    )

                # Si la respuesta no contiene datos, devolver None.
                if not raw_text:
                    return None

                # Interpretar la respuesta JSON.
                try:
                    return json.loads(raw_text)
                except (ValueError, TypeError) as exc:
                    raise SupabaseError(
                        "Supabase devolvió una respuesta inesperada."
                    ) from exc

            except SupabaseError:
                raise

            except Exception as exc:
                raise SupabaseError(
                    f"Error de conexión con Supabase: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc

        # Python normal (Windows/Desktop).
        request = Request(
            url,
            data=body.encode("utf-8") if body is not None else None,
            headers=headers,
            method=method,
        )

        try:
            with urlopen(request, timeout=15) as response:
                raw = response.read()
        except HTTPError as exc:
            try:
                detail = json.loads(exc.read().decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                detail = {}

            message = (
                detail.get("msg")
                or detail.get("message")
                or detail.get("error_description")
            )

            if exc.code == 401:
                raise SupabaseError(
                    "La sesión ha caducado. Inicia sesión de nuevo.",
                    status_code=exc.code,
                ) from exc

            if exc.code == 429:
                raise SupabaseError(
                    "Demasiados intentos. Espera un momento y vuelve a probar.",
                    status_code=exc.code,
                ) from exc

            raise SupabaseError(
                str(message or "Supabase rechazó la operación."),
                status_code=exc.code,
            ) from exc

        except (TimeoutError, URLError) as exc:
            raise SupabaseError(
                f"Error de conexión con Supabase: "
                f"{type(exc).__name__}: {exc}"
            ) from exc

        if not raw:
            return None

        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise SupabaseError(
                "Supabase devolvió una respuesta inesperada."
            ) from exc
    def sign_up(self, email: str, password: str, username: str) -> dict:
        path = "/auth/v1/signup"
        if self.email_redirect_url:
            path += "?" + urlencode({"redirect_to": self.email_redirect_url})
        return self._request(
            path,
            method="POST",
            payload={"email": email, "password": password, "data": {"username": username}},
        )

    def sign_in(self, email: str, password: str) -> dict:
        return self._request(
            "/auth/v1/token?grant_type=password",
            method="POST",
            payload={"email": email, "password": password},
        )

    def refresh_session(self, refresh_token: str) -> dict:
        return self._request(
            "/auth/v1/token?grant_type=refresh_token",
            method="POST",
            payload={"refresh_token": refresh_token},
        )

    def get_profile(self, user_id: str, access_token: str) -> dict | None:
        query = quote(user_id, safe="")
        result = self._request(
            f"/rest/v1/profiles?select={PROFILE_COLUMNS}&user_id=eq.{query}",
            access_token=access_token,
        )
        return result[0] if result else None

    def save_profile(self, profile: dict, access_token: str) -> dict:
        result = self._request(
            "/rest/v1/profiles",
            method="POST",
            payload=profile,
            access_token=access_token,
            prefer="resolution=merge-duplicates,return=representation",
        )
        if not isinstance(result, list) or not result or not isinstance(result[0], dict):
            raise SupabaseError("Supabase no confirmó el guardado del perfil.")
        return result[0]

    def get_game_sessions_page(
        self, limit: int, offset: int, access_token: str
    ) -> list[dict]:
        result = self._request(
            "/rest/v1/rpc/get_my_game_history",
            method="POST",
            payload={"p_limit": limit, "p_offset": offset},
            access_token=access_token,
        )
        if not isinstance(result, list):
            raise SupabaseError("Supabase devolvió una página de historial inesperada.")
        return result

    def get_my_coin_summary(self, access_token: str) -> list[dict]:
        result = self._request(
            "/rest/v1/rpc/get_my_coin_summary",
            method="POST",
            payload={},
            access_token=access_token,
        )
        if not isinstance(result, list):
            raise SupabaseError("Supabase devolvió un resumen de AB inesperado.")
        return result

    def set_ranking_consent(
        self, enabled: bool, show_username: bool, access_token: str
    ) -> None:
        self._request(
            "/rest/v1/rpc/set_my_ranking_preferences",
            method="POST",
            payload={
                "p_enabled": enabled,
                "p_show_username": enabled and show_username,
            },
            access_token=access_token,
        )

    def get_public_leaderboard(self, metric: str, access_token: str) -> list[dict]:
        if metric not in {"parcels", "monthly_ab"}:
            raise ValueError("Métrica de ranking no válida.")
        result = self._request(
            "/rest/v1/rpc/get_public_leaderboard",
            method="POST",
            payload={"p_metric": metric},
            access_token=access_token,
        )
        if not isinstance(result, list):
            raise SupabaseError("Supabase devolvió un ranking inesperado.")
        return result

    def get_event_schedule(
        self, game: str, event_date: str, access_token: str
    ) -> dict | None:
        query = urlencode({
            "select": "id,game,event_date,duration_minutes,event_format,event_start_at,event_start_local,total_coins,archived",
            "game": f"eq.{game}",
            "event_date": f"eq.{event_date}",
            "event_format": "in.(regular_tournament,saturday_global)",
            "archived": "eq.false",
            "limit": "1",
        })
        rows = self._request(
            f"/rest/v1/minigame_events?{query}", access_token=access_token
        )
        return rows[0] if isinstance(rows, list) and rows else None

    def game_session_exists(
        self, user_id: str, game: str, event_date: str, access_token: str
    ) -> bool:
        query = urlencode({
            "select": "id",
            "user_id": f"eq.{user_id}",
            "game": f"eq.{game}",
            "event_date": f"eq.{event_date}",
            "limit": "1",
        })
        result = self._request(
            f"/rest/v1/player_game_sessions?{query}", access_token=access_token
        )
        return isinstance(result, list) and bool(result)

    def save_game_session(self, game_session: dict, access_token: str) -> None:
        self._request(
            "/rest/v1/player_game_sessions?on_conflict=user_id,game,event_date",
            method="POST",
            payload=game_session,
            access_token=access_token,
            prefer="resolution=merge-duplicates,return=minimal",
        )

    def get_training_records(self, access_token: str) -> list[dict]:
        select = "select=position,victories,coins_earned,losses,activity_phase,event:minigame_events(game,event_date,duration_minutes,total_coins,archived,event_format)"
        rows: list[dict] = []
        offset = 0
        while True:
            page = self._request(
                f"/rest/v1/minigame_observations?{select}&order=id.asc&limit=1000&offset={offset}",
                access_token=access_token,
            )
            if not isinstance(page, list):
                raise SupabaseError("Supabase devolvió un histórico de entrenamiento inesperado.")
            rows.extend(page)
            if len(page) < 1000:
                return rows
            offset += len(page)

    def is_admin(self, access_token: str) -> bool:
        result = self._request(
            "/rest/v1/rpc/is_app_admin", method="POST", payload={}, access_token=access_token
        )
        return bool(result)

    def get_pending_results(self, access_token: str) -> list[dict]:
        return self._request(
            "/rest/v1/rpc/admin_pending_game_results", method="POST", payload={}, access_token=access_token
        )

    def submit_support_ticket(self, ticket: dict, access_token: str) -> int:
        result = self._request(
            "/rest/v1/rpc/submit_support_ticket",
            method="POST",
            payload={
                "p_category": ticket["category"],
                "p_subject": ticket["subject"],
                "p_message": ticket["message"],
                "p_contact_email": ticket.get("contact_email"),
            },
            access_token=access_token,
        )
        if not isinstance(result, int):
            raise SupabaseError("Supabase no confirmó el envío del reporte.")
        return result

    def notify_support_ticket(self, ticket_id: int, access_token: str) -> bool:
        result = self._request(
            "/functions/v1/notify-support-ticket",
            method="POST",
            payload={"ticket_id": ticket_id},
            access_token=access_token,
        )
        return isinstance(result, dict) and bool(result.get("email_sent"))

    def get_support_tickets(self, access_token: str) -> list[dict]:
        result = self._request(
            "/rest/v1/rpc/admin_list_support_tickets",
            method="POST",
            payload={},
            access_token=access_token,
        )
        if not isinstance(result, list):
            raise SupabaseError("Supabase devolvió una lista de reportes inesperada.")
        return result

    def update_support_ticket(self, ticket_id: int, status: str, access_token: str) -> None:
        self._request(
            "/rest/v1/rpc/admin_update_support_ticket",
            method="POST",
            payload={"p_ticket_id": ticket_id, "p_status": status},
            access_token=access_token,
        )

    def review_result(self, session_id: int, approve: bool, total_coins: int | None, duration_minutes: int | None, note: str, access_token: str) -> None:
        self._request(
            "/rest/v1/rpc/admin_review_game_result", method="POST",
            payload={"p_session_id": session_id, "p_approve": approve, "p_total_coins": total_coins,
                     "p_duration_minutes": duration_minutes, "p_note": note},
            access_token=access_token,
        )

    def save_admin_event_data(self, event: dict, access_token: str) -> None:
        self._request(
            "/rest/v1/rpc/admin_upsert_event_v2", method="POST",
            payload={
                "p_game": event["game"],
                "p_event_date": event["event_date"],
                "p_event_format": event["event_format"],
                "p_duration_minutes": event["duration_minutes"],
                "p_event_start_local": event.get("event_start_local"),
                "p_total_coins": event.get("total_coins"),
                "p_tiers": event.get("tiers"),
            },
            access_token=access_token,
        )

    def get_admin_event_data(
        self, game: str, event_date: str, event_format: str, access_token: str
    ) -> dict | None:
        query = urlencode({
            "select": "id,game,event_date,total_coins,duration_minutes,event_format,event_start_at,event_start_local,archived",
            "game": f"eq.{game}",
            "event_date": f"eq.{event_date}",
            "event_format": f"eq.{event_format}",
            "archived": "eq.false",
            "limit": "1",
        })
        rows = self._request(
            f"/rest/v1/minigame_events?{query}", access_token=access_token
        )
        if not isinstance(rows, list) or not rows:
            return None
        event = rows[0]
        tiers = self._request(
            "/rest/v1/minigame_event_tier_awards?"
            + urlencode({
                "select": "position_min,position_max,coins_awarded",
                "event_id": f"eq.{event['id']}",
                "order": "position_min.asc",
            }),
            access_token=access_token,
        )
        event["tiers"] = tiers if isinstance(tiers, list) else []
        return event

    def add_admin_observation(
        self, game: str, event_date: str, observation: dict, access_token: str
    ) -> None:
        self._request(
            "/rest/v1/rpc/admin_add_observation", method="POST",
            payload={
                "p_game": game,
                "p_event_date": event_date,
                "p_position": observation["position"],
                "p_victories": observation["victories"],
            },
            access_token=access_token,
        )

    def import_observations(self, rows: list[dict], access_token: str) -> int:
        imported = self._request(
            "/rest/v1/rpc/admin_import_model_rows", method="POST",
            payload={"p_rows": rows}, access_token=access_token,
        )
        if not isinstance(imported, int):
            raise SupabaseError("Supabase devolvió un recuento de importación inesperado.")
        return imported
