"""Tests de regresión: login y sesión tras una renovación de token.

Cubre el issue #5 y el fix (d9aebeb / PR #10 f4ce0fd): el session_token que
el navegador guarda ya no deriva del access_token (rota cada ~1h) ni del
email+user_id (sería forjable). Ahora es un token aleatorio persistido en
tokens.json, estable entre renovaciones, reinicios y re-logins.

Secuencias verificadas:
  (1) login → sesión activa con token aleatorio persistido
  (2) renovación del accessToken (proactiva, reactiva y /auth/refresh)
  (3) uso de la sesión renovada + reinicio del server (tokens.json persiste)
  (4) logout invalida el token también tras un reinicio

La API real de PSS se sustituye por FakePssApi en la frontera HTTP
(PssHttpClient.request): mismos XML/atributos/errores, cero red → suite
determinista en CI. Los tests son síncronos y usan asyncio.run, como el
resto de la suite.
"""

from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from functools import wraps
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest

from pss_client import api as pss_api
from pss_client import auth as pss_auth
from pss_client.transport import PssApiError, PssResponse

EMAIL = "ada@example.com"
PASSWORD = "pw-ada"


def _async_test(fn):
    """Ejecuta un test async con asyncio.run (patrón de la suite, sin plugins)."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return wrapper


# ---------------------------------------------------------------------------
# Doble de la API de PSS en la frontera HTTP
# ---------------------------------------------------------------------------

class FakePssApi:
    """Sustituto de la API real a nivel de PssHttpClient.request.

    Modela lo que la suite necesita del protocolo real:
    - UserEmailPasswordAuthorize4 con credenciales correctas → UserLogin con
      refreshToken + UserId (SIN accessToken directo), como la API real.
    - DeviceLogin17 sin RefreshToken → cuenta web temporal (paso 1 del flujo).
    - DeviceLogin17 con RefreshToken válido → accessToken NUEVO (rota en cada
      canje, como los ~1h reales).
    - DeviceLogin17 con RefreshToken desconocido → errorCode 401 sin
      accessToken (expirado/revocado).
    - GetCurrentUser → 401 "Failed to authorize access token." si el token
      está marcado como muerto (expiry simulada de ~1h).
    """

    def __init__(self) -> None:
        self.passwords: dict[str, str] = {}
        self.user_ids: dict[str, int] = {}
        # email -> refresh_tokens emitidos por login completo (log)
        self.issued: dict[str, list[str]] = {}
        # refresh_token → número de canjes servidos. Como en la API real:
        # el refreshToken NO rota (tokens.json lo reutiliza en cada
        # renovación), pero CADA canje emite un accessToken NUEVO (~1h).
        self.refresh_redemptions: dict[str, int] = {}
        self.dead_access_tokens: set[str] = set()
        self.get_current_user_error: str | None = None
        self.next_user_id = 7000
        self.calls: list[str] = []

    # -- helpers de modelado ---------------------------------------------------

    def register_account(self, email: str, password: str) -> None:
        self.passwords[email] = password
        self.user_ids[email] = self.next_user_id
        self.next_user_id += 1

    def expire_access_token(self, access_token: str) -> None:
        """Marca un accessToken como caducado (como a la hora real de vida)."""
        self.dead_access_tokens.add(access_token)

    def expire_all_refresh_tokens(self) -> None:
        """El server ya no acepta ningún refreshToken (revocación global)."""
        self.refresh_redemptions.clear()

    def _resp(self, root: ET.Element) -> PssResponse:
        return PssResponse(root=root, raw=ET.tostring(root, encoding="unicode"))

    def _service(self, entity_tag: str, attrs: dict,
                 user_attrs: dict | None = None) -> PssResponse:
        """Respuesta con la forma real de la API: raíz <NombreServicio> y la
        entidad como hija (p.ej. <UserService><UserLogin .../></UserService>).
        user_attrs añade el hijo <User> con el perfil (Name, Email, ...),
        como en las respuestas reales de login."""
        root = ET.Element("UserService", {})
        entity = ET.SubElement(root, entity_tag, attrs)
        if user_attrs:
            ET.SubElement(entity, "User", user_attrs)
        return self._resp(root)

    # -- frontera HTTP ----------------------------------------------------------

    async def request(self, path, method="POST", json_body=None,
                      response_root_tag=None, **params):
        self.calls.append(path)
        if path == "UserService/DeviceLogin17":
            return self._device_login(params)
        if path == "UserService/UserEmailPasswordAuthorize4":
            return self._authorize4(params)
        if path == "UserService/GetCurrentUser":
            return self._get_current_user(params)
        raise AssertionError(f"endpoint inesperado en el test: {path}")

    def _device_login(self, params) -> PssResponse:
        refresh = params.get("RefreshToken") or ""
        if refresh:
            redemptions = self.refresh_redemptions.get(refresh)
            if redemptions is None:
                # refreshToken expirado/desconocido: errorCode y SIN accessToken
                return self._service("UserLogin", {
                    "errorCode": "401",
                    "errorMessage": "Refresh token is invalid or expired.",
                })
            uid = int(refresh.split("_")[1])
            # Como en la API real: el refreshToken NO rota (se puede reusar),
            # pero CADA canje emite un accessToken distinto (~1h de vida).
            self.refresh_redemptions[refresh] = redemptions + 1
            return self._service("UserLogin", {
                "UserId": str(uid),
                "accessToken": f"at_{uid}_{redemptions + 1}",
                "refreshToken": refresh,
            }, user_attrs={
                "Id": str(uid),
                "Name": "Ada",
                "Email": EMAIL,
            })
        # Paso 1: DeviceLogin17 con deviceKey nuevo → cuenta web temporal.
        return self._service("UserLogin", {
            "UserId": "99",
            "accessToken": f"temp_{uuid4().hex[:8]}",
        })

    def _authorize4(self, params) -> PssResponse:
        email = (params.get("email") or "").strip().lower()
        if self.passwords.get(email) != params.get("password", ""):
            # Error plano: la raíz trae errorMessage (transport.py lo eleva)
            return self._resp(ET.Element("UserEmailPasswordAuthorize",
                                         {"errorMessage": "Email or password is incorrect."}))
        # Login correcto: emitir refresh NUEVO para este login; su primer
        # canje devolverá at_{uid}_0 y los siguientes irán rotando.
        uid = self.user_ids[email]
        refresh_sequence = len(self.issued.setdefault(email, []))
        refresh = f"rt_{uid}_{refresh_sequence}"
        self.issued[email].append(refresh)
        self.refresh_redemptions[refresh] = 0
        # Como la API real: Authorize4 trae refreshToken + UserId (sin
        # accessToken) + el hijo <User> con el perfil de la cuenta.
        return self._service("UserEmailPasswordAuthorize", {
            "UserId": str(uid),
            "refreshToken": refresh,
            "PreviousLastLoginDate": "2026-10-01T00:00:00",
        }, user_attrs={
            "Id": str(uid),
            "Name": email.split("@")[0].title(),
            "Email": email,
            "Credits": "1234", "Trophy": "567",
        })

    def _get_current_user(self, params) -> PssResponse:
        if self.get_current_user_error:
            raise PssApiError(self.get_current_user_error)
        access = params.get("accessToken", "")
        if access in self.dead_access_tokens:
            raise PssApiError("Failed to authorize access token.")
        root = ET.Element("GetCurrentUser", {})
        ET.SubElement(root, "User", {
            "Id": "7000", "Name": "Ada", "Email": EMAIL,
            "Credits": "1234", "Trophy": "567",
        })
        return self._resp(root)


@pytest.fixture
def fake_api(monkeypatch) -> FakePssApi:
    """Parchea PssHttpClient.request para que hable con la API falsa."""
    api = FakePssApi()

    async def scripted_request(self, path, method="POST", json_body=None,
                               response_root_tag=None, **params):
        return await api.request(path, method=method, json_body=json_body,
                                 response_root_tag=response_root_tag, **params)

    monkeypatch.setattr(pss_auth.PssHttpClient, "request", scripted_request)
    return api


class FakeServer:
    """Estado del server: sesiones en memoria + tokens.json aislado en tmp."""

    def __init__(self, tokens_file):
        self.tokens_file = tokens_file
        self.sessions = pss_api.active_sessions

    def restart(self) -> int:
        """Reinicio del proceso: la memoria se pierde, tokens.json persiste."""
        pss_api.active_sessions.clear()
        return pss_api._restore_sessions()


@pytest.fixture
def server(tmp_path) -> FakeServer:
    return FakeServer(tmp_path / "tokens.json")


async def _login(email: str = EMAIL, password: str = PASSWORD) -> dict:
    return await pss_api.login(pss_api.LoginRequest(email=email, password=password))


@pytest.fixture
def registered_account(fake_api) -> FakePssApi:
    fake_api.register_account(EMAIL, PASSWORD)
    return fake_api


@pytest.fixture
def logged_in(registered_account) -> dict:
    return asyncio.run(_login())


# ---------------------------------------------------------------------------
# (1) Sesión activa con token aleatorio persistido
# ---------------------------------------------------------------------------

@_async_test
async def test_login_crea_sesion_activa_con_token_persistido(logged_in, server):
    """El login deja una sesión viva bajo el session_token aleatorio."""
    session_token = logged_in["session_token"]
    assert logged_in["success"] is True
    assert session_token.startswith("sess_7000_")
    assert session_token in server.sessions, "la sesión debe quedar activa tras el login"
    # El access con el que se usará la sesión: el login cierra canjeando el
    # refresh (paso 3) → primera generación post-login (no la temp del paso 1).
    assert server.sessions[session_token].access_token == "at_7000_1"
    # Credenciales persistidas para poder renovar tras un reinicio.
    entry = pss_auth._load_tokens()[EMAIL]
    assert entry["user_id"] == 7000
    assert entry["refresh_token"] == "rt_7000_0"
    assert entry["session_token"] == session_token
    assert entry["device_key"]


# ---------------------------------------------------------------------------
# (2) Renovación del token → (3) uso de la sesión renovada
# ---------------------------------------------------------------------------

@_async_test
async def test_renovacion_no_cambia_el_session_token(logged_in, server):
    """Núcleo del issue #5: renovar el accessToken NO cambia el session_token."""
    session_token = logged_in["session_token"]
    old_access_token = logged_in["access_token"]
    assert old_access_token == "at_7000_1"

    ok = await pss_api._refresh_session_token(session_token)
    assert ok is True
    # El session_token (lo que el navegador guardó) sigue siendo la llave…
    assert session_token in server.sessions, (
        "la sesión debe seguir viva bajo el MISMO session_token")
    # …pero el accessToken interno SÍ rotó (para eso existe la renovación).
    assert server.sessions[session_token].access_token == "at_7000_2"
    assert server.sessions[session_token].access_token != old_access_token
    # La sesión renovada se usa sin re-login:
    me = await pss_api.user_me(pss_api.SessionRequest(session_token=session_token))
    assert me["success"] is True
    assert me["user"]["user_id"] == "7000"


@_async_test
async def test_session_token_es_aleatorio_y_no_derivable(logged_in, server):
    """El token se persiste, no deriva del email y no se puede forjar."""
    session_token = logged_in["session_token"]
    user_id = logged_in["user_id"]
    assert pss_auth._load_tokens()[EMAIL]["session_token"] == session_token
    # El formato viejo (uuid5 del email) ya no produce un token válido:
    derivable = f"sess_{user_id}_{uuid5(NAMESPACE_URL, f'pss-client:session:{EMAIL}')}"
    assert session_token != derivable
    assert len(session_token.split("_", 2)[2]) >= 32
    with pytest.raises(pss_api.HTTPException) as excinfo:
        pss_api._require_session(derivable)
    assert excinfo.value.status_code == 401


@_async_test
async def test_login_con_email_en_mayusculas_misma_sesion(registered_account, server):
    """Login con mayúsculas/espacios → mismo session_token que en minúsculas."""
    first = await _login()
    second = await _login(email=f"  {EMAIL.upper()} ")
    assert second["session_token"] == first["session_token"]
    # Y la sesión con mayúsculas es renovable (lookup normalizado del refresh):
    assert await pss_api._refresh_session_token(second["session_token"]) is True


# ---------------------------------------------------------------------------
# Secuencia EXACTA del issue #5: renovación + reinicio del server
# ---------------------------------------------------------------------------

@_async_test
async def test_reinicio_del_server_tras_renovacion(logged_in, server):
    """login → renovación → reinicio → el session_token del navegador sigue vivo."""
    browser_session_token = logged_in["session_token"]

    # Renovación (la proactiva del heartbeat a los 45 min, p.ej.)
    assert await pss_api._refresh_session_token(browser_session_token) is True

    # El server se reinicia: la memoria se pierde, tokens.json persiste.
    assert server.restart() == 1

    # El navegador reintenta con el MISMO session_token → sesión viva y con
    # el accessToken YA RENOVADO restaurado desde tokens.json.
    login = server.sessions.get(browser_session_token)
    assert login is not None, (
        "REGRESIÓN issue #5: el session_token del navegador quedó huérfano "
        "tras renovar + reiniciar (401 obligando a re-login)"
    )
    assert login.access_token == "at_7000_2"
    me = await pss_api.user_me(pss_api.SessionRequest(session_token=browser_session_token))
    assert me["success"] is True


@_async_test
async def test_dos_renovaciones_y_reinicio(logged_in, server):
    """Varias renovaciones seguidas + reinicio: el session_token no cambia."""
    session_token = logged_in["session_token"]

    assert await pss_api._refresh_session_token(session_token) is True
    assert await pss_api._refresh_session_token(session_token) is True
    assert server.sessions[session_token].access_token == "at_7000_3"

    server.restart()
    login = server.sessions.get(session_token)
    assert login is not None
    assert login.access_token == "at_7000_3"
    me = await pss_api.user_me(pss_api.SessionRequest(session_token=session_token))
    assert me["user"]["user_id"] == "7000"


@_async_test
async def test_restore_sessions_es_idempotente(logged_in, server):
    """Restaurar dos veces no duplica sesiones ni cambia el session_token."""
    session_token = logged_in["session_token"]
    assert server.restart() == 1
    assert server.restart() == 1
    assert list(server.sessions) == [session_token]


@_async_test
async def test_sin_renovacion_previa_el_reinicio_tambien_mantiene_sesion(logged_in, server):
    """Reinicio SIN renovación previa: sesión restaurada con el token guardado."""
    session_token = logged_in["session_token"]
    server.restart()
    login = server.sessions.get(session_token)
    assert login is not None
    # tokens.json guarda el access del paso 3 (primera generación post-login)
    assert login.access_token == "at_7000_1"


# ---------------------------------------------------------------------------
# Casos límite: token expirado / inválido post-renovación
# ---------------------------------------------------------------------------

@_async_test
async def test_refresh_con_session_token_desconocido(fake_api, server):
    """session_token que no existe → False; el caller debe re-loguear."""
    assert await pss_api._refresh_session_token("sess_nadie_inexistente") is False


@_async_test
async def test_refresh_sin_refresh_token_persistido(logged_in, server):
    """Sesión viva pero tokens.json perdido → renovación False; sesión en
    memoria NO se borra por fallar la renovación."""
    session_token = logged_in["session_token"]
    server.tokens_file.unlink()  # p.ej. contenedor efímero sin volumen
    assert await pss_api._refresh_session_token(session_token) is False
    assert session_token in server.sessions


@_async_test
async def test_refresh_expirado_hace_fallar_user_me_con_401(logged_in, fake_api, server):
    """refreshToken revocado/expirado → /user/me responde 401 session_expired.

    No debe devolver `success: true` con datos cacheados: el cliente creería
    que la sesión sigue autenticada. El test usa el session_token real, no un
    token desconocido.
    """
    session_token = logged_in["session_token"]

    # El accessToken viejo caducó y el refreshToken ya no sirve:
    fake_api.expire_access_token(logged_in["access_token"])
    fake_api.expire_all_refresh_tokens()
    # Sesión restaurada tras reinicio (con el access caducado):
    server.restart()

    assert await pss_api._refresh_session_token(session_token) is False
    with pytest.raises(pss_api.HTTPException) as excinfo:
        await pss_api.user_me(pss_api.SessionRequest(session_token=session_token))
    assert excinfo.value.status_code == 401
    assert excinfo.value.detail["reason"] == "session_expired"


@_async_test
async def test_access_token_expirado_se_renueva_reactivamente_en_user_me(logged_in, fake_api, server):
    """/user/me con accessToken caducado (~1h) → renueva con el refresh y reintenta."""
    session_token = logged_in["session_token"]
    fake_api.expire_access_token(logged_in["access_token"])

    me = await pss_api.user_me(pss_api.SessionRequest(session_token=session_token))
    assert me["success"] is True
    assert me["user"]["name"] == "Ada"
    # La renovación reactiva dejó la sesión con el token nuevo:
    assert server.sessions[session_token].access_token == "at_7000_2"
    assert fake_api.calls.count("UserService/GetCurrentUser") == 2  # fallo + reintento


@_async_test
async def test_user_me_con_error_transitorio_devuelve_cache_stale(logged_in, fake_api):
    """Fallo transitorio (no revocación) → perfil cacheado marcado stale."""
    fake_api.get_current_user_error = "upstream timeout"

    me = await pss_api.user_me(
        pss_api.SessionRequest(session_token=logged_in["session_token"]))
    assert me["success"] is True
    assert me["stale"] is True
    assert me["user"]["user_id"] == logged_in["user_id"]


@_async_test
async def test_auth_refresh_endpoint_devuelve_renewed(logged_in):
    """/auth/refresh: renewed=True con refresh válido, False si no hay sesión."""
    session_token = logged_in["session_token"]

    out = await pss_api.auth_refresh(pss_api.SessionRequest(session_token=session_token))
    assert out == {"success": True, "renewed": True}

    out = await pss_api.auth_refresh(
        pss_api.SessionRequest(session_token="sess_nadie"))
    assert out == {"success": True, "renewed": False}


@_async_test
async def test_login_rechaza_credenciales_incorrectas(registered_account, server):
    """Contraseña errónea → 401; sin sesión y sin tokens persistidos."""
    with pytest.raises(pss_api.HTTPException) as excinfo:
        await _login(password="pw-equivocada")
    assert excinfo.value.status_code == 401
    assert "incorrectos" in str(excinfo.value.detail)
    assert server.sessions == {}
    assert pss_auth._load_tokens() == {}


@_async_test
async def test_login_rechaza_email_desconocido(fake_api, server):
    """Email no registrado → 401 (la API falsa lo trata como credencial mala)."""
    with pytest.raises(pss_api.HTTPException) as excinfo:
        await _login(email="fantasma@example.com", password="x")
    assert excinfo.value.status_code == 401
    assert server.sessions == {}


@_async_test
async def test_logout_invalida_la_sesion_tras_reinicio(logged_in, server):
    """Tras /auth/logout el token no autentica, ni siquiera tras un reinicio."""
    session_token = logged_in["session_token"]
    out = await pss_api.logout(pss_api.SessionRequest(session_token=session_token))
    assert out == {"success": True}
    assert session_token not in server.sessions

    # El token capturado no queda en tokens.json: un reinicio no lo revive.
    entry = pss_auth._load_tokens()[EMAIL]
    assert "session_token" not in entry
    assert "access_token" not in entry
    assert server.restart() == 0
    assert session_token not in server.sessions
    with pytest.raises(pss_api.HTTPException) as excinfo:
        pss_api._require_session(session_token)
    assert excinfo.value.status_code == 401


# ---------------------------------------------------------------------------
# Renovación proactiva por edad del accessToken (issue #3 sobre secuencia #5)
# ---------------------------------------------------------------------------

@_async_test
async def test_renovacion_proactiva_a_los_45_minutos(logged_in, server):
    """saved_at con edad ≥ 45 min → _access_token_age_seconds dispara la
    renovación ANTES de que el heartbeat vea un token muerto."""
    session_token = logged_in["session_token"]

    # El token fue emitido hace 46 min: reescribir saved_at como lo haría el
    # tiempo real (saved_at = momento de emisión del access persistido).
    issued_at = datetime.now(timezone.utc) - timedelta(minutes=46)
    entry = pss_auth._load_tokens()[EMAIL]
    entry["saved_at"] = issued_at.strftime("%Y-%m-%dT%H:%M:%S")
    with open(server.tokens_file, "w") as f:
        json.dump({EMAIL: entry}, f)

    age = pss_api._access_token_age_seconds(server.sessions[session_token])
    assert age is not None and age >= pss_api.PROACTIVE_REFRESH_AFTER

    assert await pss_api._refresh_session_token(session_token) is True
    assert server.sessions[session_token].access_token == "at_7000_2"


@_async_test
async def test_saved_at_corrupto_no_renueva_proactivamente(logged_in, server):
    """saved_at ilegible → edad None → la vía proactiva no dispara (queda la
    reactiva: fallar → renovar → reintentar)."""
    session_token = logged_in["session_token"]
    entry = pss_auth._load_tokens()[EMAIL]
    entry["saved_at"] = "no-es-una-fecha"
    with open(server.tokens_file, "w") as f:
        json.dump({EMAIL: entry}, f)
    assert pss_api._access_token_age_seconds(server.sessions[session_token]) is None
    # La renovación directa sigue funcionando (el refresh no dependió de ello):
    assert await pss_api._refresh_session_token(session_token) is True
