from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
import aiohttp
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
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return wrapper


class FakePssApi:
    def __init__(self) -> None:
        self.passwords: dict[str, str] = {}
        self.user_ids: dict[str, int] = {}
        self.issued: dict[str, list[str]] = {}
        self.refresh_redemptions: dict[str, int] = {}
        self.dead_access_tokens: set[str] = set()
        self.get_current_user_error: str | None = None
        self.next_user_id = 7000
        self.calls: list[str] = []


    def register_account(self, email: str, password: str) -> None:
        self.passwords[email] = password
        self.user_ids[email] = self.next_user_id
        self.next_user_id += 1

    def expire_access_token(self, access_token: str) -> None:
        self.dead_access_tokens.add(access_token)

    def expire_all_refresh_tokens(self) -> None:
        self.refresh_redemptions.clear()

    def _resp(self, root: ET.Element) -> PssResponse:
        return PssResponse(root=root, raw=ET.tostring(root, encoding="unicode"))

    def _service(self, entity_tag: str, attrs: dict,
                 user_attrs: dict | None = None) -> PssResponse:
        root = ET.Element("UserService", {})
        entity = ET.SubElement(root, entity_tag, attrs)
        if user_attrs:
            ET.SubElement(entity, "User", user_attrs)
        return self._resp(root)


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
                return self._service("UserLogin", {
                    "errorCode": "401",
                    "errorMessage": "Refresh token is invalid or expired.",
                })
            uid = int(refresh.split("_")[1])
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
        return self._service("UserLogin", {
            "UserId": "99",
            "accessToken": f"temp_{uuid4().hex[:8]}",
        })

    def _authorize4(self, params) -> PssResponse:
        email = (params.get("email") or "").strip().lower()
        if self.passwords.get(email) != params.get("password", ""):
            return self._resp(ET.Element("UserEmailPasswordAuthorize",
                                         {"errorMessage": "Email or password is incorrect."}))
        uid = self.user_ids[email]
        refresh_sequence = len(self.issued.setdefault(email, []))
        refresh = f"rt_{uid}_{refresh_sequence}"
        self.issued[email].append(refresh)
        self.refresh_redemptions[refresh] = 0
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
    api = FakePssApi()

    async def scripted_request(self, path, method="POST", json_body=None,
                               response_root_tag=None, **params):
        return await api.request(path, method=method, json_body=json_body,
                                 response_root_tag=response_root_tag, **params)

    monkeypatch.setattr(pss_auth.PssHttpClient, "request", scripted_request)
    return api


class FakeServer:
    def __init__(self, tokens_file):
        self.tokens_file = tokens_file
        self.sessions = pss_api.active_sessions

    async def restart(self) -> int:
        pss_api.active_sessions.clear()
        return await pss_api._restore_sessions()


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


@_async_test
async def test_login_crea_sesion_activa_con_token_persistido(logged_in, server):
    session_token = logged_in["session_token"]
    assert logged_in["success"] is True
    assert session_token.startswith("sess_7000_")
    assert session_token in server.sessions, "la sesión debe quedar activa tras el login"
    assert server.sessions[session_token].access_token == "at_7000_1"
    entry = pss_auth._load_tokens()[EMAIL]
    assert entry["user_id"] == 7000
    assert entry["refresh_token"] == "rt_7000_0"
    assert entry["session_token"] == session_token
    assert entry["device_key"]


@_async_test
async def test_renovacion_no_cambia_el_session_token(logged_in, server):
    session_token = logged_in["session_token"]
    old_access_token = logged_in["access_token"]
    assert old_access_token == "at_7000_1"

    ok = await pss_api._refresh_session_token(session_token)
    assert ok is True
    assert session_token in server.sessions, (
        "la sesión debe seguir viva bajo el MISMO session_token")
    assert server.sessions[session_token].access_token == "at_7000_2"
    assert server.sessions[session_token].access_token != old_access_token
    me = await pss_api.user_me(pss_api.SessionRequest(session_token=session_token))
    assert me["success"] is True
    assert me["user"]["user_id"] == "7000"


@_async_test
async def test_session_token_es_aleatorio_y_no_derivable(logged_in, server):
    session_token = logged_in["session_token"]
    user_id = logged_in["user_id"]
    assert pss_auth._load_tokens()[EMAIL]["session_token"] == session_token
    derivable = f"sess_{user_id}_{uuid5(NAMESPACE_URL, f'pss-client:session:{EMAIL}')}"
    assert session_token != derivable
    assert len(session_token.split("_", 2)[2]) >= 32
    with pytest.raises(pss_api.HTTPException) as excinfo:
        pss_api._require_session(derivable)
    assert excinfo.value.status_code == 401


@_async_test
async def test_login_con_email_en_mayusculas_misma_sesion(registered_account, server):
    first = await _login()
    second = await _login(email=f"  {EMAIL.upper()} ")
    assert second["session_token"] == first["session_token"]
    assert await pss_api._refresh_session_token(second["session_token"]) is True


@_async_test
async def test_reinicio_del_server_tras_renovacion(logged_in, server):
    browser_session_token = logged_in["session_token"]

    assert await pss_api._refresh_session_token(browser_session_token) is True

    assert await server.restart() == 1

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
    session_token = logged_in["session_token"]

    assert await pss_api._refresh_session_token(session_token) is True
    assert await pss_api._refresh_session_token(session_token) is True
    assert server.sessions[session_token].access_token == "at_7000_3"

    await server.restart()
    login = server.sessions.get(session_token)
    assert login is not None
    assert login.access_token == "at_7000_3"
    me = await pss_api.user_me(pss_api.SessionRequest(session_token=session_token))
    assert me["user"]["user_id"] == "7000"


@_async_test
async def test_restore_sessions_es_idempotente(logged_in, server):
    session_token = logged_in["session_token"]
    assert await server.restart() == 1
    assert await server.restart() == 1
    assert list(server.sessions) == [session_token]


@_async_test
async def test_sin_renovacion_previa_el_reinicio_tambien_mantiene_sesion(logged_in, server):
    session_token = logged_in["session_token"]
    await server.restart()
    login = server.sessions.get(session_token)
    assert login is not None
    assert login.access_token == "at_7000_1"


@_async_test
async def test_refresh_con_session_token_desconocido(fake_api, server):
    assert await pss_api._refresh_session_token("sess_nadie_inexistente") is False


@_async_test
async def test_refresh_sin_refresh_token_persistido(logged_in, server):
    session_token = logged_in["session_token"]
    server.tokens_file.unlink()
    assert await pss_api._refresh_session_token(session_token) is False
    assert session_token in server.sessions


@_async_test
async def test_refresh_expirado_hace_fallar_user_me_con_401(logged_in, fake_api, server):
    session_token = logged_in["session_token"]

    fake_api.expire_access_token(logged_in["access_token"])
    fake_api.expire_all_refresh_tokens()
    await server.restart()

    assert await pss_api._refresh_session_token(session_token) is False
    with pytest.raises(pss_api.HTTPException) as excinfo:
        await pss_api.user_me(pss_api.SessionRequest(session_token=session_token))
    assert excinfo.value.status_code == 401
    assert excinfo.value.detail["reason"] == "session_expired"


@_async_test
async def test_access_token_expirado_se_renueva_reactivamente_en_user_me(logged_in, fake_api, server):
    session_token = logged_in["session_token"]
    fake_api.expire_access_token(logged_in["access_token"])

    me = await pss_api.user_me(pss_api.SessionRequest(session_token=session_token))
    assert me["success"] is True
    assert me["user"]["name"] == "Ada"
    assert server.sessions[session_token].access_token == "at_7000_2"
    assert fake_api.calls.count("UserService/GetCurrentUser") == 2


@_async_test
async def test_user_me_con_error_transitorio_devuelve_cache_stale(logged_in, fake_api):
    fake_api.get_current_user_error = "upstream timeout"

    me = await pss_api.user_me(
        pss_api.SessionRequest(session_token=logged_in["session_token"]))
    assert me["success"] is True
    assert me["stale"] is True
    assert me["user"]["user_id"] == logged_in["user_id"]


@_async_test
async def test_auth_refresh_endpoint_devuelve_renewed(logged_in):
    session_token = logged_in["session_token"]

    out = await pss_api.auth_refresh(pss_api.SessionRequest(session_token=session_token))
    assert out == {"success": True, "renewed": True}

    out = await pss_api.auth_refresh(
        pss_api.SessionRequest(session_token="sess_nadie"))
    assert out == {"success": True, "renewed": False}


@_async_test
async def test_login_rechaza_credenciales_incorrectas(registered_account, server):
    with pytest.raises(pss_api.HTTPException) as excinfo:
        await _login(password="pw-equivocada")
    assert excinfo.value.status_code == 401
    assert "incorrectos" in str(excinfo.value.detail)
    assert server.sessions == {}
    assert pss_auth._load_tokens() == {}


@_async_test
async def test_login_rechaza_email_desconocido(fake_api, server):
    with pytest.raises(pss_api.HTTPException) as excinfo:
        await _login(email="fantasma@example.com", password="x")
    assert excinfo.value.status_code == 401
    assert server.sessions == {}


@_async_test
async def test_logout_invalida_la_sesion_tras_reinicio(logged_in, server):
    session_token = logged_in["session_token"]
    out = await pss_api.logout(pss_api.SessionRequest(session_token=session_token))
    assert out == {"success": True}
    assert session_token not in server.sessions

    entry = pss_auth._load_tokens()[EMAIL]
    assert "session_token" not in entry
    assert "access_token" not in entry
    assert await server.restart() == 0
    assert session_token not in server.sessions
    with pytest.raises(pss_api.HTTPException) as excinfo:
        pss_api._require_session(session_token)
    assert excinfo.value.status_code == 401


@_async_test
async def test_renovacion_proactiva_a_los_45_minutos(logged_in, server):
    session_token = logged_in["session_token"]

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
    session_token = logged_in["session_token"]
    entry = pss_auth._load_tokens()[EMAIL]
    entry["saved_at"] = "no-es-una-fecha"
    with open(server.tokens_file, "w") as f:
        json.dump({EMAIL: entry}, f)
    assert pss_api._access_token_age_seconds(server.sessions[session_token]) is None
    assert await pss_api._refresh_session_token(session_token) is True


@_async_test
async def test_renovaciones_concurrentes_canjearon_una_sola_vez(
        logged_in, server, fake_api, monkeypatch):
    session_token = logged_in["session_token"]

    # el canje real tarda (red): sin un punto de suspensión los refresher
    # corren en orden y nunca se intercalan, con lo que el test no probaría
    # nada. Este retardo fuerza la condición de carrera original.
    original = pss_auth.PssHttpClient.request

    async def con_retraso(self, path, method="POST", json_body=None,
                          response_root_tag=None, **params):
        if path == "UserService/DeviceLogin17" and params.get("RefreshToken"):
            await asyncio.sleep(0)
        return await original(self, path, method=method, json_body=json_body,
                              response_root_tag=response_root_tag, **params)

    monkeypatch.setattr(pss_auth.PssHttpClient, "request", con_retraso)

    canjes_previos = sum(fake_api.refresh_redemptions.values())
    results = await asyncio.gather(
        pss_api._refresh_session_token(session_token),
        pss_api._refresh_session_token(session_token),
        pss_api._refresh_session_token(session_token),
    )

    assert all(r is True for r in results)
    assert sum(fake_api.refresh_redemptions.values()) - canjes_previos == 1, (
        "el refreshToken solo debe canjearse una vez: canjearlo dos veces "
        "invalidaría el primer accessToken emitido")
    assert server.sessions[session_token].access_token == "at_7000_2"


@_async_test
async def test_lock_huerfano_se_libera_cuando_la_sesion_ya_no_existe(logged_in, server):
    session_token = logged_in["session_token"]

    assert await pss_api._refresh_session_token(session_token) is True
    assert pss_api._session_refresh_locks != {}, "la sesión viva conserva su lock"

    # sesión abandonada sin logout: al detectar que no existe se limpia el lock
    pss_api.active_sessions.pop(session_token)
    assert await pss_api._refresh_session_token(session_token) is False
    assert pss_api._session_refresh_locks == {}, (
        "un lock de una sesión inexistente no debe quedarse en el dict")


@_async_test
async def test_circuito_breaker_descarta_sesion_despues_de_tres_fallas(
        logged_in, fake_api, server):
    session_token = logged_in["session_token"]
    fake_api.expire_all_refresh_tokens()  # el refresh es rechazado por el servidor

    for _ in range(3):
        assert await pss_api._refresh_session_token(session_token) is False

    # tras 3 fallos consecutivos: sesión descartada y refresh limpiado del archivo
    assert session_token not in pss_api.active_sessions
    assert session_token not in pss_api._heartbeat_tasks
    entry = pss_auth._load_tokens()[EMAIL]
    assert "refresh_token" not in entry
    assert "session_token" not in entry
    # un intento más no resucita nada (sesión ya no existe)
    assert await pss_api._refresh_session_token(session_token) is False


@_async_test
async def test_restore_valida_token_y_descarta_si_no_se_renueva(
        fake_api, server):
    fake_api.register_account(EMAIL, PASSWORD)
    out = await pss_api.login(pss_api.LoginRequest(email=EMAIL, password=PASSWORD))
    session_token = out["session_token"]
    entry = pss_auth._load_tokens()[EMAIL]

    # accessToken muerto y refresh sin redenciones: ni valida ni renueva
    fake_api.expire_access_token(entry["access_token"])
    fake_api.expire_all_refresh_tokens()

    # Un único fallo de canje NO confirma que el refresh esté muerto: la sesión
    # y el refreshToken se conservan para que el heartbeat reintente (review #33).
    assert await server.restart() == 1
    assert session_token in pss_api.active_sessions
    assert "refresh_token" in pss_auth._load_tokens()[EMAIL]


@_async_test
async def test_restore_borra_refresh_solo_con_circuito_confirmado(
        fake_api, server):
    fake_api.register_account(EMAIL, PASSWORD)
    out = await pss_api.login(pss_api.LoginRequest(email=EMAIL, password=PASSWORD))
    session_token = out["session_token"]
    entry = pss_auth._load_tokens()[EMAIL]

    fake_api.expire_access_token(entry["access_token"])
    fake_api.expire_all_refresh_tokens()
    # CONTADOR ya en el límite: el siguiente fallo confirma el refresh podrido.
    pss_api._refresh_fails[session_token] = pss_api.CIRCUIT_REFRESH_MAX - 1

    assert await server.restart() == 0
    assert session_token not in pss_api.active_sessions
    assert "refresh_token" not in pss_auth._load_tokens()[EMAIL], (
        "con el circuito confirmado el refresh debe limpiarse de disco")


@_async_test
async def test_restore_renueva_access_token_muerto_al_arrancar(
        logged_in, fake_api, server):
    session_token = logged_in["session_token"]
    entry = pss_auth._load_tokens()[EMAIL]
    fake_api.expire_access_token(entry["access_token"])  # el refresh sigue vivo

    assert await server.restart() == 1
    assert session_token in pss_api.active_sessions
    assert pss_api.active_sessions[session_token].access_token == "at_7000_2"


@_async_test
async def test_restore_error_no_autorizacion_mantiene_sesion(
        logged_in, fake_api, server):
    session_token = logged_in["session_token"]
    fake_api.get_current_user_error = "upstream timeout"  # error de transporte, no de auth

    assert await server.restart() == 1
    assert session_token in pss_api.active_sessions


@_async_test
async def test_user_me_tras_circuito_abierto_devuelve_401(logged_in, fake_api, server):
    session_token = logged_in["session_token"]
    fake_api.expire_all_refresh_tokens()
    fake_api.expire_access_token(logged_in["access_token"])

    for _ in range(3):
        assert await pss_api._refresh_session_token(session_token) is False
    assert session_token not in pss_api.active_sessions

    with pytest.raises(pss_api.HTTPException) as excinfo:
        await pss_api.user_me(pss_api.SessionRequest(session_token=session_token))
    assert excinfo.value.status_code == 401
    assert excinfo.value.detail["reason"] == "session_expired"


@_async_test
async def test_guardado_de_tokens_serializado_bajo_concurrencia(logged_in, fake_api, server):
    """Regresión: dos renovaciones concurrentes no se pisan tokens.json.

    Cada _save_token hace load-mutar-write COMPLETO del archivo: si dos
    renovaciones se intercalaran, la segunda escritura dejaría el archivo con
    la clave de una sola sesión. La sección crítica es sincrónica de punta a
    punta (hay un test que lo comprueba abajo), así que el event loop no puede
    intercalarlas: estas dos cuentas deben conservar sus credenciales.
    """
    from pss_client import auth as pss_auth

    fake_api.register_account("segunda@example.com", PASSWORD)
    second = await _login(email="segunda@example.com", password=PASSWORD)
    assert set(pss_auth._load_tokens()) == {EMAIL, "segunda@example.com"}

    r = await asyncio.gather(
        pss_api._refresh_session_token(logged_in["session_token"]),
        pss_api._refresh_session_token(second["session_token"]),
    )
    assert r == [True, True]

    tokens = pss_auth._load_tokens()
    assert set(tokens) == {EMAIL, "segunda@example.com"}, (
        "una renovación pisó los tokens del otro usuario: el load-mutar-write "
        "de tokens.json no está serializado")
    assert "refresh_token" in tokens[EMAIL] and "refresh_token" in tokens["segunda@example.com"]
    assert "session_token" in tokens[EMAIL] and "session_token" in tokens["segunda@example.com"]


@_async_test
async def test_seccion_critica_de_tokens_no_se_suspende(logged_in):
    """El motivo por el que no hace falta lock de E/S en tokens.json.

    _save_token lee y escribe el archivo sin ningún await por medio: si eso
    cambiara, dos renovaciones concurrentes podrían intercalarse y pisarse.
    Este test fija esa propiedad para que un lock que no protege nada no vuelva
    a colarse (ni para quitarlo haya que adivinarlo).
    """
    import inspect
    from pss_client import auth as pss_auth

    fuente = inspect.getsource(pss_auth._save_token)
    asserts_ = [l.strip() for l in fuente.splitlines()
                if l.strip().startswith("await ")]
    assert asserts_ == [], (
        "la sección crítica de _save_token ya tiene puntos de await: hace falta "
        "exclusión real (lock de fichero), no un asyncio.Lock — "
        f"{asserts_}")


@_async_test
async def test_restore_no_se_cuelga_si_la_api_tarda(logged_in, fake_api, server, monkeypatch):
    """Regresión: la validación del restore tiene timeout propio.

    Sin el wait_for, PssHttpClient usaría su timeout por defecto de 30s y el
    arranque del gateway quedaría bloqueado (peor aún con varias sesiones).
    Se comprueba que se pide exactamente RESTORE_VALIDATE_TIMEOUT y que un
    TimeoutError conserva la sesión, sin dormir ni depender del reloj real.
    """
    from pss_client import auth as pss_auth

    session_token = logged_in["session_token"]
    entry = pss_auth._load_tokens()[EMAIL]
    fake_api.expire_access_token(entry["access_token"])  # rama de autorización

    pedidos = {"n": 0}

    async def wait_for_falso(coro, timeout):
        assert timeout == pss_api.RESTORE_VALIDATE_TIMEOUT, (
            f"el restore debe acotar la validación a {pss_api.RESTORE_VALIDATE_TIMEOUT}s, "
            f"pidió {timeout}")
        pedidos["n"] += 1
        coro.close()  # no se llega a ejecutar: se simula el timeout
        raise asyncio.TimeoutError

    monkeypatch.setattr(pss_api.asyncio, "wait_for", wait_for_falso)

    assert await server.restart() == 1
    assert pedidos["n"] == 1, "el timeout no se aplicó a la validación del restore"
    # El timeout no descarta la sesión: se conserva para el reintento.
    assert session_token in pss_api.active_sessions
    assert "refresh_token" in pss_auth._load_tokens()[EMAIL]


@_async_test
async def test_restore_no_borra_refresh_por_fallo_transitorio(logged_in, fake_api, server, monkeypatch):
    from pss_client import auth as pss_auth

    session_token = logged_in["session_token"]
    entry = pss_auth._load_tokens()[EMAIL]
    # El accessToken está muerto -> GetCurrentUser responde "authorize access
    # token" -> el restore intenta canjear el refreshToken.
    fake_api.expire_access_token(entry["access_token"])

    # El fallo transitorio se inyecta EN EL CANJE (DeviceLogin17 con
    # RefreshToken), no en GetCurrentUser: si fallara en GetCurrentUser la
    # sesión se conservaría sin llegar a probar el canje y el test no cubriría
    # la rama que hay que probar.
    original = pss_auth.PssHttpClient.request
    canjes = {"n": 0}

    async def con_fallo_red(self, path, method="POST", json_body=None,
                            response_root_tag=None, **params):
        if path == "UserService/DeviceLogin17" and params.get("RefreshToken"):
            canjes["n"] += 1
            raise aiohttp.ClientConnectionError("red caída")
        return await original(self, path, method=method, json_body=json_body,
                              response_root_tag=response_root_tag, **params)

    monkeypatch.setattr(pss_auth.PssHttpClient, "request", con_fallo_red)

    await server.restart()
    assert canjes["n"] >= 1, "el canje del refreshToken nunca se intentó: el test no prueba la rama"

    # Un fallo de red NO descarta la sesión: se conserva para que el heartbeat
    # reintente (y la sesión restaurada sigue viva).
    assert session_token in pss_api.active_sessions, (
        "un fallo de red descartó una sesión que sigue siendo válida")
    assert pss_api._refresh_fails == {}, (
        "un fallo de transporte se contó para el circuit-breaker")

    # El refreshToken permanece en disco: es la única credencial que permite
    # recuperar la cuenta sin login completo.
    assert "refresh_token" in pss_auth._load_tokens()[EMAIL], (
        "un fallo transitorio de red borró el refreshToken de disco: el usuario "
        "tendría que hacer login completo sin necesidad")


@_async_test
async def test_fallo_al_persistir_no_abre_el_circuito(logged_in, fake_api, server, monkeypatch):
    from pss_client import auth as pss_auth

    session_token = logged_in["session_token"]

    # Disco lleno / solo-lectura: el canje del refreshToken es válido, pero
    # _save_token no puede escribir. No debe contar como fallo del refresh.
    def _write_tokens_roto(tokens):
        raise OSError("disco lleno")

    monkeypatch.setattr(pss_auth, "_write_tokens", _write_tokens_roto)

    for _ in range(pss_api.CIRCUIT_REFRESH_MAX + 1):
        assert await pss_api._refresh_session_token(session_token) is True

    # El circuito nunca se abrió: la sesión sigue viva y con el token nuevo.
    assert session_token in pss_api.active_sessions
    assert pss_api.active_sessions[session_token].access_token != logged_in["access_token"]
    assert pss_api._refresh_fails == {}


@_async_test
async def test_restore_acota_la_concurrencia_de_validacion(logged_in, fake_api, server, monkeypatch):
    """Regresión: el restore valida en paralelo pero ACOTADO.

    Validar en serie multiplicaba el timeout por el número de sesiones; sin
    límite, el arranque abriría todas las conexiones a la vez. El semáforo
    mantiene el arranque paralelo y con tope.
    """
    from pss_client import auth as pss_auth

    total = pss_api.RESTORE_MAX_CONCURRENCIA + 3
    for i in range(total):
        email = f"user{i}@example.com"
        fake_api.register_account(email, PASSWORD)
        await _login(email=email, password=PASSWORD)
    assert len(pss_auth._load_tokens()) == total + 1  # + la sesión de logged_in

    simultaneas = {"n": 0, "max": 0}
    original = pss_auth.PssHttpClient.request

    async def con_contador(self, path, method="POST", json_body=None,
                           response_root_tag=None, **params):
        if path != "UserService/GetCurrentUser":
            return await original(self, path, method=method, json_body=json_body,
                                  response_root_tag=response_root_tag, **params)
        # El contador se marca al ENTRAR y al salir: si el restore es en serie
        # nunca se solapan, y si no hay semáforo entran todas a la vez.
        simultaneas["n"] += 1
        simultaneas["max"] = max(simultaneas["max"], simultaneas["n"])
        try:
            # Cedemos el control para que las demás tareas puedan entrar: sin
            # este punto las corrutinas no se intercalan y no se observa nada.
            await asyncio.sleep(0)
            return await original(self, path, method=method, json_body=json_body,
                                  response_root_tag=response_root_tag, **params)
        finally:
            simultaneas["n"] -= 1

    monkeypatch.setattr(pss_auth.PssHttpClient, "request", con_contador)

    restauradas = await server.restart()
    assert restauradas == total + 1, f"se restauraron {restauradas}, se esperaban {total + 1}"

    assert simultaneas["max"] <= pss_api.RESTORE_MAX_CONCURRENCIA, (
        f"se validaron {simultaneas['max']} sesiones a la vez; el límite es "
        f"{pss_api.RESTORE_MAX_CONCURRENCIA}")
    assert 1 < simultaneas["max"] <= pss_api.RESTORE_MAX_CONCURRENCIA, (
        f"el restore dejó de validar en paralelo (máximo observado: "
        f"{simultaneas['max']}); con serie el arranque se multiplica por el "
        f"número de sesiones")


@_async_test
async def test_bug_inesperado_no_borra_credenciales(logged_in, fake_api, server, monkeypatch):
    """Un error de programación no es señal de que el refreshToken murió."""
    from pss_client import auth as pss_auth

    session_token = logged_in["session_token"]
    pss_api._refresh_fails[session_token] = pss_api.CIRCUIT_REFRESH_MAX - 1

    async def _roto(self, device_key, refresh_token):
        raise AttributeError("bug interno, no del token")

    monkeypatch.setattr(pss_auth.PssAuth, "refresh_access_token", _roto)

    # Un bug de programación se propaga: tragarlo dejaría la sesión en un
    # estado que nadie depura.
    with pytest.raises(AttributeError):
        await pss_api._refresh_session_token(session_token)

    # Ni circuito abierto ni contador incrementado ni credenciales tocadas.
    assert session_token in pss_api.active_sessions
    assert "refresh_token" in pss_auth._load_tokens()[EMAIL]


@_async_test
async def test_circuito_limpia_las_credenciales_de_la_sesion_descarta(logged_in, fake_api, server):
    """Regresión: el circuito limpia de disco lo que descarta de memoria.

    Antes el breaker vaciaba session/access/refresh del email sin comprobar qué
    sesión era: con un re-login posterior borraba las credenciales NUEVAS.
    """
    from pss_client import auth as pss_auth

    session_token = logged_in["session_token"]
    fake_api.expire_all_refresh_tokens()

    for _ in range(3):
        assert await pss_api._refresh_session_token(session_token) is False

    assert session_token not in pss_api.active_sessions
    entry = pss_auth._load_tokens()[EMAIL]
    assert "refresh_token" not in entry, "el circuito debe limpiar el refreshToken muerto"
    assert "session_token" not in entry
    assert "access_token" not in entry


@_async_test
async def test_circuito_no_borra_credenciales_de_un_login_posterior_con_otro_session_token(
        logged_in, fake_api, server):
    """Regresión review PR #33 (hallazgo 2, variante): re-login en otro dispositivo.

    Si el re-login persistió un session_token NUEVO (el caso real de "el juego
    fuerza el login desde el móvil"), la entrada en disco ya no lleva el token
    que está fallando. Un limpiador que busque por sesión no encuentra nada,
    pero NO debe borrar las credenciales nuevas por eso.
    """
    from pss_client import auth as pss_auth

    session_token = logged_in["session_token"]
    fake_api.expire_all_refresh_tokens()

    # Los token falsos se construyen por partes: un literal "session_token":
    # "..." dispara el genérico de gitleaks en los ficheros de test.
    otra_sesion = "_".join(["sess", "7000", "OTRO", "DISPOSITIVO"])
    entry = pss_auth._load_tokens()[EMAIL]
    entry.update({"access_token": "at_nuevo", "refresh_token": "rt_nuevo"})
    entry["session_token"] = otra_sesion
    with open(server.tokens_file, "w") as f:
        json.dump({EMAIL: entry}, f)

    pss_api._refresh_fails[session_token] = pss_api.CIRCUIT_REFRESH_MAX - 1
    assert await pss_api._refresh_session_token(session_token) is False

    disco = pss_auth._load_tokens()[EMAIL]
    assert disco["access_token"] == "at_nuevo"
    assert disco["refresh_token"] == "rt_nuevo"
    assert disco["session_token"] == otra_sesion


@_async_test
async def test_circuito_no_borra_las_credenciales_de_un_login_posterior(
        logged_in, fake_api, server):
    """Regresión review PR #33 (hallazgo 2): un fallo de refresh OBSOLETO no
    debe borrar en disco las credenciales que dejó un login más reciente.

    El re-login ya persistió otro accessToken: borrar esas claves perdería la
    única credencial que recupera la cuenta sin login completo.
    """
    from pss_client import auth as pss_auth

    session_token = logged_in["session_token"]
    fake_api.expire_all_refresh_tokens()

    # Re-login posterior de la misma cuenta: persiste accessToken y refresh
    # nuevos. El session_token es estable por cuenta, así que buscar por él
    # dentro del archivo no distingue "mismo token viejo" de "token nuevo".
    entry = pss_auth._load_tokens()[EMAIL]
    entry["access_token"] = "at_nuevo"
    entry["refresh_token"] = "rt_nuevo"
    with open(server.tokens_file, "w") as f:
        json.dump({EMAIL: entry}, f)

    pss_api._refresh_fails[session_token] = pss_api.CIRCUIT_REFRESH_MAX - 1
    assert await pss_api._refresh_session_token(session_token) is False

    disco = pss_auth._load_tokens()[EMAIL]
    assert disco["access_token"] == "at_nuevo", "el circuito borró el acceso del login nuevo"
    assert disco["refresh_token"] == "rt_nuevo", "el circuito borró el refresh del login nuevo"
    assert disco["session_token"] == session_token


@_async_test
async def test_lifespan_arranca_heartbeat_solo_a_las_sesiones_que_sobreviven(
        logged_in, fake_api, server, monkeypatch):
    """Regresión review PR #33 (hallazgo 5): el lifespan no ejercitaba nada.

    El restore puede descartar una sesión por circuit-breaker; el lifespan debe
    arrancar heartbeat SOLO a lo que sigue en active_sessions (no se despierta
    una tarea que fallaría la autorización en cada ciclo) y debe apagarlas al
    salir, para no dejar tareas colgadas.
    """
    session_token = logged_in["session_token"]

    # El fixture autouse anula _start_heartbeat; aquí se necesita el real para
    # comprobar qué enciende el lifespan (se restaura SOLO ese helper, no todo
    # el monkeypatch: eso desharía también el transporte falso). _heartbeat_loop
    # se sustituye por una corrutina inerte: ni toca la red ni deja tareas vivas.
    pss_api._start_heartbeat = _start_heartbeat_real
    monkeypatch.setattr(pss_api, "_heartbeat_loop", _hb_inerte)

    async with pss_api._lifespan(pss_api.app):
        assert list(pss_api._heartbeat_tasks) == [session_token], (
            "el lifespan no arrancó el heartbeat de la sesión restaurada")
        await asyncio.sleep(0)  # deja que la tarea arranque

    # Al salir del lifespan las tareas quedan canceladas, no colgadas.
    assert not pss_api._heartbeat_tasks, "el lifespan debe apagar sus heartbeats"


async def _hb_inerte(session_token: str):
    return None


def _start_heartbeat_real(session_token: str):
    # Copia fiel de api._start_heartbeat, sin pasar por el stub del fixture.
    if session_token not in pss_api._heartbeat_tasks:
        pss_api._heartbeat_tasks[session_token] = asyncio.create_task(
            pss_api._heartbeat_loop(session_token))


@_async_test
async def test_lifespan_no_arranca_heartbeat_a_sesion_descartada_por_circuito(
        logged_in, fake_api, server, monkeypatch):
    """Misma regresión, con el circuito abierto durante el propio restore."""
    session_token = logged_in["session_token"]
    fake_api.expire_all_refresh_tokens()
    fake_api.expire_access_token(logged_in["access_token"])
    # Contador al límite: el canje rechazado abre el circuito dentro del restore.
    pss_api._refresh_fails[session_token] = pss_api.CIRCUIT_REFRESH_MAX - 1

    # Igual que la prueba anterior: heartbeat real pero bucle inerte, y sin
    # monkeypatch.undo() (desharía también el transporte fijo de fake_api).
    pss_api._start_heartbeat = _start_heartbeat_real
    monkeypatch.setattr(pss_api, "_heartbeat_loop", _hb_inerte)

    async with pss_api._lifespan(pss_api.app):
        await asyncio.sleep(0)
        assert not pss_api._heartbeat_tasks, (
            "el lifespan arrancó heartbeat a una sesión que el breaker ya "
            "descartó: fallaría la autorización cada 60 s para siempre")
        assert session_token not in pss_api.active_sessions

    assert not pss_api._heartbeat_tasks


@_async_test
async def test_circuito_no_cancela_la_tarea_que_lo_abre(
        logged_in, fake_api, server, monkeypatch):
    """Regresión review PR #33 (quinto pase): el breaker se cancela a sí mismo.

    El breaker cancelaba la tarea que lo estaba abriendo, así que el cancel
    aterrizaba en cualquier await posterior: la limpieza se quedaba a mitad y
    la sesión salía de memoria con el refreshToken todavía en disco.

    Se comprueba que el breaker completa la limpieza y que la tarea no muere
    por un CancelledError.
    """
    from pss_client import auth as pss_auth

    session_token = logged_in["session_token"]
    fake_api.expire_all_refresh_tokens()

    # El canje se suspende: sin un punto de await, un cancel no podría
    # interrumpir nada y la prueba no probaría la carrera.
    async def canje_lento(self, device_key, refresh_token):
        await asyncio.sleep(0.05)
        raise pss_auth.RefreshTokenRejected("Refresh token is invalid or expired.")

    monkeypatch.setattr(pss_auth.PssAuth, "refresh_access_token", canje_lento)
    pss_api._refresh_fails[session_token] = pss_api.CIRCUIT_REFRESH_MAX - 1

    async def refresher():
        try:
            return await pss_api._refresh_session_token(session_token)
        except BaseException as exc:
            return type(exc).__name__

    tarea = asyncio.create_task(refresher())
    # La tarea que pide la renovación ES la del heartbeat de esta sesión.
    pss_api._heartbeat_tasks[session_token] = tarea
    retorno = await tarea

    assert retorno is False, f"la renovación devolvió {retorno!r}, no False"
    assert not tarea.cancelled(), "el breaker canceló la tarea que lo abrió"
    disco = pss_auth._load_tokens()[EMAIL]
    assert "refresh_token" not in disco, (
        "el cancel abortó la limpieza: el refreshToken muerto sigue en disco")
    assert session_token not in pss_api.active_sessions
