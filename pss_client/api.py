import logging
import math
import sys

from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import Optional
import asyncio
import aiohttp
import os
from datetime import datetime, timezone

from pss_client.auth import PssAuth, UserLogin, RefreshTokenRejected, _limpiar_credenciales
from pss_client.transport import PssApiError, PssHttpClient
from pss_client.ship import PssShipService
from pss_client.game import PssGameService, create_action_checksum
from pss_client.designs import get_design_catalog, stat_for_level, max_hp_for

LOG_FILE = os.path.join(os.path.dirname(__file__), "..", "pss-client.log")
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("pss_client.api")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Solo se revive lo que sigue en active_sessions: si el breaker descartó
    # una sesión durante el restore, ya no está aquí y no se le arranca
    # heartbeat (que fallaría la autorización en cada ciclo).
    n = await _restore_sessions()
    for token in list(active_sessions):
        _start_heartbeat(token)
    if n:
        logger.info("[startup] heartbeat reactivado para %d sesión(es)", n)
    try:
        yield
    finally:
        # Apagar los heartbeats que este lifespan encendió: si no, las tareas
        # quedan pendientes al cerrar el servidor (y en los tests que ejercitan
        # el lifespan quedan colgadas).
        tareas = list(_heartbeat_tasks.items())
        if tareas:
            for _, task in tareas:
                task.cancel()
            await asyncio.gather(*(t for _, t in tareas), return_exceptions=True)
            _heartbeat_tasks.clear()
        # No se tocan active_sessions ni los tokens persistidos: el proceso se
        # está apagando, pero las sesiones se restauran al arrancar.
        # shortcut: no se espera un _refresh_session_token en vuelo (no se
        # registran sus tareas), así que durante el apagado puede quedar una
        # mutando active_sessions/tokens.json sin nadie esperándola. El modo de
        # fallo es benigno (una escritura más o menos sobre un archivo que el
        # siguiente arranque restaura igual), pero si algún día el shutdown
        # importa de verdad, hay que rastrear también las tareas de refresh.


app = FastAPI(title="PSS API Gateway", version="0.2.0", lifespan=_lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

frontend_dir = os.path.join(os.path.dirname(__file__), "..", "frontend")
app.mount("/static", StaticFiles(directory=frontend_dir), name="static")

@app.get("/")
async def root():
    index_path = os.path.join(frontend_dir, "index.html")
    return FileResponse(index_path)

@app.get("/health")
async def health():
    return {"status": "ok", "service": "pss-api-gateway"}

active_sessions: dict[str, UserLogin] = {}
_heartbeat_tasks: dict[str, asyncio.Task] = {}
_session_refresh_locks: dict[str, asyncio.Lock] = {}
_refresh_fails: dict[str, int] = {}
CIRCUIT_REFRESH_MAX = 3


def _immunity_info(immunity_date: Optional[str]) -> dict:
    from datetime import datetime, timezone
    if not immunity_date:
        return {"active": False, "until": None, "raw": None}
    active = False
    try:
        dt = datetime.strptime(immunity_date[:19], "%Y-%m-%dT%H:%M:%S")
        active = dt.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)
    except ValueError:
        pass
    return {"active": active, "until": immunity_date, "raw": immunity_date}


RESTORE_VALIDATE_TIMEOUT = 5
RESTORE_MAX_CONCURRENCIA = 5


async def _validar_sesion_restaurada(access_token: str, session_token: str, uid: int) -> bool:
    # Valida barato el token restaurado con GetCurrentUser antes de revivir la sesión.
    # errorMessage de autorización -> el accessToken está muerto: intentar renovar;
    # fallo de red/timeout -> se conserva la sesión y el heartbeat la renueva
    # reactivamente al primer ciclo (nunca se pierde una sesión por la red).
    # CancelledError se propaga: cancelar es distinto de fallar.
    http = PssHttpClient()
    try:
        try:
            await asyncio.wait_for(
                http.request(
                    "UserService/GetCurrentUser",
                    method="GET",
                    response_root_tag="GetCurrentUser",
                    accessToken=access_token,
                ),
                timeout=RESTORE_VALIDATE_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.warning("[startup] validación de user %s agotó %ds — sesión conservada",
                           uid, RESTORE_VALIDATE_TIMEOUT)
            return True
        except (PssApiError, aiohttp.ClientError) as exc:
            if isinstance(exc, PssApiError) and "authorize access token" in str(exc).lower():
                return await _refresh_session_token(session_token)
            # error no-de-autorización o de transporte: conserva la sesión
            logger.warning("[startup] validación de user %s no concluyente (%r) — sesión conservada",
                           uid, exc)
            return True
        return True
    finally:
        await http.close()


async def _restore_sessions() -> int:
    from pss_client.auth import _load_tokens
    pendientes = []
    for email, t in _load_tokens().items():
        at = t.get("access_token") or ""
        uid = int(t.get("user_id") or 0)
        session_token = t.get("session_token") or ""
        if not (at and uid and session_token):
            continue
        # Se registra para que _refresh_session_token (que lee la sesión dentro
        # del lock) pueda renovar si el accessToken restaurado ya murió.
        active_sessions[session_token] = UserLogin(
            access_token=at, user_id=uid,
            previous_last_login_date=None, raw={})
        pendientes.append((session_token, at, uid))
    if not pendientes:
        return 0
    # En paralelo, pero acotado: validar en serie multiplicaría el timeout por
    # el número de sesiones, y sin límite se abrirían todas las conexiones a la
    # vez en el arranque. El semáforo mantiene el arranque acotado en peor caso.
    semaforo = asyncio.Semaphore(RESTORE_MAX_CONCURRENCIA)

    async def _validar_con_semaforo(at, session_token, uid):
        async with semaforo:
            return await _validar_sesion_restaurada(at, session_token, uid)

    resultados = await asyncio.gather(*(
        _validar_con_semaforo(at, session_token, uid)
        for session_token, at, uid in pendientes
    ))
    restored = 0
    for (session_token, _at, uid), ok in zip(pendientes, resultados):
        if ok:
            restored += 1
            logger.info("[startup] sesión restaurada y validada user=%s (%s…)", uid, session_token[:24])
        elif session_token in active_sessions:
            # Fallo transitorio (red, XML truncado, timeout): el token puede
            # seguir vivo, así que la sesión se queda para que el heartbeat
            # la renueva reactivamente. No se toca el refreshToken en disco.
            restored += 1
            logger.warning("[startup] sesión no validada user=%s — se conserva para "
                           "reintento (fallo transitorio)", uid)
        else:
            # El breaker ya la descartó de memoria Y ya limpió sus credenciales
            # en disco (con la guarda de no pisar un login más reciente):
            # borrarlas otra vez aquí pisaría justo esas credenciales nuevas.
            logger.warning("[startup] sesión descartada al arrancar user=%s (token no renovable)", uid)
    if restored:
        logger.info("[startup] %d sesión(es) restaurada(s) al arrancar", restored)
    return restored


def _refresh_lock(session_token: str) -> asyncio.Lock:
    lock = _session_refresh_locks.get(session_token)
    if lock is None:
        lock = asyncio.Lock()
        _session_refresh_locks[session_token] = lock
    return lock


async def _abrir_circuito_refresh(session_token: str, user_id: int,
                                 access_token: str = "") -> None:
    # Circuit-breaker: tras N fallos consecutivos de renovación, se considera
    # el refresh podrido. Se elimina la sesión en activo y su refresh del
    # archivo de tokens para romper el loop infinito de warnings; solo el
    # login de email+password recupera la cuenta.
    if access_token and not _mismo_access_token(session_token, access_token):
        # Un login de la misma cuenta reemplazó la sesión mientras el canje
        # viejo fallaba: ese fallo no debe borrar la sesión nueva.
        logger.info("[refresh] circuito pospuesto para user %s: la sesión fue "
                    "reemplazada por un login más reciente", user_id)
        return
    if access_token and not await _mismo_access_token_en_disco(
            session_token, access_token, user_id):
        # Mismo caso, pero el login nuevo ya persistió su accessToken: la
        # credencial de disco es la nueva y no debe borrarla este fallo viejo.
        logger.info("[refresh] circuito pospuesto para user %s: el accessToken "
                    "en disco ya es de un login más reciente", user_id)
        return
    active_sessions.pop(session_token, None)
    task = _heartbeat_tasks.pop(session_token, None)
    if task is not None and task is not asyncio.current_task():
        # Nunca se cancela la tarea que abrió el circuito: su cancelación
        # llegaría en cualquier await posterior y abortaría la limpieza.
        task.cancel()
    _session_refresh_locks.pop(session_token, None)
    _refresh_fails.pop(session_token, None)
    await _limpiar_credenciales(user_id)
    logger.warning("[refresh] CIRCUIT-OPEN user %s: sesión descartada y refresh limpiado "
                   "tras %d fallos consecutivos", user_id, CIRCUIT_REFRESH_MAX)


async def _refresh_session_token(session_token: str) -> bool:
    # Snapshot tomado ANTES de lock: sirve solo para detectar que otro
    # refresher ya renovó este token mientras esperábamos. La sesión se lee
    # SIEMPRE dentro del lock, que es la lectura autoritativa.
    antes = active_sessions.get(session_token)
    token_al_entrar = antes.access_token if antes else ""
    from pss_client.auth import PssAuth, _email_for_user, _load_tokens, _save_token
    async with _refresh_lock(session_token):
        login = active_sessions.get(session_token)
        if not login:
            _session_refresh_locks.pop(session_token, None)
            return False
        if login.access_token != token_al_entrar:
            return True
        email = _email_for_user(login.user_id)
        if not email:
            logger.warning("[refresh] sin refreshToken persistido para user %s", login.user_id)
            return False
        entry = _load_tokens().get(email) or {}
        refresh = entry.get("refresh_token") or ""
        if not refresh:
            return False
        auth = PssAuth()
        try:
            new_login = await auth.refresh_access_token(
                entry.get("device_key") or "", refresh)
            if new_login and new_login.user_id == login.user_id:
                login.access_token = new_login.access_token
                _refresh_fails.pop(session_token, None)
                try:
                    await _save_token(email, entry.get("device_key") or "", refresh,
                                      new_login.user_id,
                                      access_token=new_login.access_token)
                except OSError as exc:
                    # El canje fue válido: perder la persistencia no debe contar
                    # como fallo del refreshToken ni abrir el circuito.
                    logger.error("[refresh] canje OK para user %s pero no se pudo "
                                 "persistir (%r) — se reintenta en el siguiente ciclo",
                                 login.user_id, exc)
                    return True
                logger.info("[refresh] accessToken renovado para user %s (saved_at=%s)",
                            login.user_id, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"))
                return True
            logger.warning("[refresh] el refreshToken no devolvió token para user %s", login.user_id)
            return await _fallo_refresh(session_token, login.user_id, token_al_entrar)
        except RefreshTokenRejected as exc:
            # El servidor rechazó el canje: el refreshToken está muerto de
            # verdad. Esto SÍ cuenta para el circuito.
            logger.warning("[refresh] refreshToken rechazado para user %s: %r",
                           login.user_id, exc)
            return await _fallo_refresh(session_token, login.user_id, token_al_entrar)
        except (PssApiError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            # Fallo del TRANSPORTE, no del token: una respuesta no-XML, XML
            # truncado, un timeout o la red caída no confirman que el
            # refreshToken esté muerto. No se cuenta para el circuito, para no
            # borrar credenciales que siguen sirviendo cuando el servidor
            # vuelve.
            logger.warning("[refresh] fallo transitorio renovando token de user %s: %r",
                           login.user_id, exc)
            # No es un fallo del token: la sesión se conserva para que el
            # heartbeat reintente cuando el servidor vuelva.
            return False
        except Exception as exc:
            # Bug inesperado (AttributeError, KeyError...): NO es señal de que
            # el refreshToken esté muerto. Se registra y se re-lanza sin tocar
            # las credenciales: tragárilo ocultaría el bug y dejaría la sesión
            # en un estado que nadie depura.
            logger.exception("[refresh] error inesperado con user %s; credenciales intactas",
                             login.user_id)
            raise
        finally:
            await auth.close()


async def _fallo_refresh(session_token: str, user_id: int, access_token: str = "") -> bool:
    # Cuenta un fallo CONFIRMADO del refreshToken y abre el circuito al
    # llegar al límite. Los fallos de transporte no pasan por aquí.
    _refresh_fails[session_token] = _refresh_fails.get(session_token, 0) + 1
    if _refresh_fails[session_token] >= CIRCUIT_REFRESH_MAX:
        await _abrir_circuito_refresh(session_token, user_id, access_token)
    return False


def _mismo_access_token(session_token: str, access_token: str) -> bool:
    # ¿La sesión sigue siendo la misma con la que empezó el refresher? Si un
    # login de la misma cuenta reemplazó la sesión, el fallo del canje viejo
    # no debe borrar la nueva.
    login = active_sessions.get(session_token)
    return login is not None and login.access_token == access_token


async def _mismo_access_token_en_disco(session_token: str, access_token: str,
                                        user_id: int) -> bool:
    # Misma comprobación contra tokens.json, pero mirando la CUENTA y no la
    # sesión: un re-login (aunque sea desde otro dispositivo) reescribe el
    # accessToken persistido de ese user_id, y cambiar el session_token no
    # borra esa escritura. Si el accessToken de disco ya no es el que falló,
    # la credencial de disco es más nueva que el fallo y debe conservarse.
    from pss_client.auth import _load_tokens
    for entry in _load_tokens().values():
        if int(entry.get("user_id") or 0) == user_id:
            return entry.get("access_token") == access_token
    # Sin entrada para esta cuenta no hay nada que preservar: se limpia.
    return True


PROACTIVE_REFRESH_AFTER = 45 * 60


def _access_token_age_seconds(login: UserLogin) -> Optional[float]:
    from pss_client.auth import _email_for_user, _load_tokens
    email = _email_for_user(login.user_id)
    if not email:
        return None
    entry = _load_tokens().get(email) or {}
    saved_at = entry.get("saved_at") or ""
    try:
        emitted = datetime.strptime(saved_at[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - emitted).total_seconds()


async def _heartbeat_loop(session_token: str, interval: int = 60):
    login = active_sessions.get(session_token)
    if not login:
        return
    logger.info("[heartbeat] iniciado para user %s (cada %ss)", login.user_id, interval)
    try:
        while True:
            await asyncio.sleep(interval)
            login = active_sessions.get(session_token)
            if not login:
                break
            age = _access_token_age_seconds(login)
            if age is not None and age >= PROACTIVE_REFRESH_AFTER:
                if await _refresh_session_token(session_token):
                    logger.info(
                        "[heartbeat] token renovado proactivamente para user %s "
                        "(age %.0f min)", login.user_id, age / 60)
                    continue
                logger.warning(
                    "[heartbeat] renovación proactiva falló para user %s "
                    "(age %.0f min) — la reactiva actuará al fallar",
                    login.user_id, age / 60)
            http = PssHttpClient()
            try:
                game = PssGameService(http)
                await game.send_heartbeat(login.access_token)
            except Exception as exc:
                logger.warning("[heartbeat] fallo para user %s: %r — renovando token",
                               login.user_id, exc)
                if await _refresh_session_token(session_token):
                    try:
                        game = PssGameService(http)
                        await game.send_heartbeat(login.access_token)
                        logger.info("[heartbeat] OK tras renovar el token")
                    except Exception as exc2:
                        logger.warning("[heartbeat] sigue fallando: %r", exc2)
            finally:
                await http.close()
    finally:
        _heartbeat_tasks.pop(session_token, None)
        _session_refresh_locks.pop(session_token, None)
        logger.info("[heartbeat] detenido para session %s…", session_token[:20])


def _start_heartbeat(session_token: str):
    if session_token not in _heartbeat_tasks:
        _heartbeat_tasks[session_token] = asyncio.create_task(
            _heartbeat_loop(session_token))


class LoginRequest(BaseModel):
    email: str
    password: str


class SessionRequest(BaseModel):
    session_token: str


@app.post("/auth/login")
async def login(req: LoginRequest):
    logger.info("[login] intento login email=%s", req.email)
    async with PssAuth() as auth:
        try:
            login = await auth.email_password_login(
                email=req.email,
                password=req.password,
            )
            from pss_client.auth import _session_token_for
            session_token = await _session_token_for(req.email, login.user_id)
            active_sessions[session_token] = login
            _start_heartbeat(session_token)
            logger.info("[login] LOGIN OK user_id=%s session=%s (heartbeat ON)",
                        login.user_id, session_token)
            user_info = _extract_user_info(login)
            return {
                "success": True,
                "session_token": session_token,
                "user_id": login.user_id,
                "access_token": login.access_token,
                "user": user_info,
            }
        except PssApiError as e:
            msg = str(e)
            logger.warning("[login] FALLO email=%s error=%r", req.email, msg)
            if "Email or password is incorrect" in msg or "Email o contraseña incorrectos" in msg:
                msg = "Email o contraseña incorrectos. Verifica tus credenciales de Pixel Starships."
            elif "An error occurred" in msg:
                msg = ("El servidor rechazó el login. Verifica email y contraseña. "
                       "(Si tu cuenta es solo-Steam, este método no aplica).")
            raise HTTPException(status_code=401, detail=msg)


def _extract_user_info(login: UserLogin) -> dict:
    raw = getattr(login, "raw", None) or {}
    info = {
        "user_id": login.user_id,
        "name": raw.get("Name"),
        "email": raw.get("Email"),
        "user_type": raw.get("UserType"),
        "credits": raw.get("Credits"),
        "trophy": raw.get("Trophy"),
    }
    return {k: v for k, v in info.items() if v is not None}


def _session_expired_error() -> HTTPException:
    return HTTPException(status_code=401, detail={
        "reason": "session_expired",
        "message": "Sesión expirada, inicia sesión de nuevo",
    })


def _require_session(session_token: str) -> UserLogin:
    login = active_sessions.get(session_token)
    if not login:
        raise _session_expired_error()
    return login


@app.post("/auth/logout")
async def logout(req: SessionRequest):
    login = active_sessions.pop(req.session_token, None)
    task = _heartbeat_tasks.pop(req.session_token, None)
    if task is not None:
        task.cancel()
    _session_refresh_locks.pop(req.session_token, None)
    if login is not None:
        from pss_client.auth import _email_for_user, _invalidate_session
        email = _email_for_user(login.user_id)
        if email:
            await _invalidate_session(email)
        logger.info("[logout] sesión cerrada %s", req.session_token[:20])
    return {"success": True}


@app.post("/auth/refresh")
async def auth_refresh(req: SessionRequest):
    renewed = await _refresh_session_token(req.session_token)
    return {"success": True, "renewed": renewed}


@app.post("/user/me")
async def user_me(req: SessionRequest):
    login = _require_session(req.session_token)
    http = PssHttpClient()
    try:
        try:
            resp = await http.request(
                "UserService/GetCurrentUser",
                method="GET",
                response_root_tag="GetCurrentUser",
                accessToken=login.access_token,
            )
        except PssApiError as exc:
            if "authorize access token" not in str(exc).lower():
                raise
            if not await _refresh_session_token(req.session_token):
                raise _session_expired_error()
            resp = await http.request(
                "UserService/GetCurrentUser",
                method="GET",
                response_root_tag="GetCurrentUser",
                accessToken=login.access_token,
            )
        node = resp.root if resp.root.tag == "GetCurrentUser" else resp.root.find(".//GetCurrentUser")
        if node is None:
            return {"success": True, "user": _extract_user_info(login)}
        user_node = node.find(".//User")
        user_attrs = dict(user_node.attrib) if user_node is not None else dict(node.attrib)
        return {
            "success": True,
            "user": {
                "user_id": user_attrs.get("Id") or user_attrs.get("UserId") or login.user_id,
                "name": user_attrs.get("Name"),
                "email": user_attrs.get("Email"),
                "user_type": user_attrs.get("UserType"),
                "credits": user_attrs.get("Credits"),
                "trophy": user_attrs.get("Trophy"),
                "gender": user_attrs.get("GenderType"),
                "race": user_attrs.get("RaceType"),
                "last_login": user_attrs.get("LastLoginDate"),
            },
        }
    except PssApiError as e:
        logger.warning("[user/me] error transitorio: %r", str(e))
        return {"success": True, "stale": True, "user": _extract_user_info(login)}
    finally:
        await http.close()


def _capacity_as_int(value) -> int:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        logger.warning("[ship/info] capacity no convertible a número: %r", value)
        return 0
    if not math.isfinite(number):
        logger.warning("[ship/info] capacity no finita: %r", value)
        return 0
    return int(number)


@app.post("/ship/info")
async def get_ship_info(req: SessionRequest):
    login = _require_session(req.session_token)
    try:
        http = PssHttpClient()
        ship_service = PssShipService(http)
        try:
            ship = await ship_service.get_ship_by_user_id(
                access_token=login.access_token,
                user_id=login.user_id,
            )
        except PssApiError as exc:
            if "authorize access token" not in str(exc).lower():
                raise
            if not await _refresh_session_token(req.session_token):
                raise
            ship = await ship_service.get_ship_by_user_id(
                access_token=login.access_token,
                user_id=login.user_id,
            )
        await http.close()

        shield_rooms = []
        max_shield = 0
        rooms_info = {}
        char_max_hp: dict[int, float] = {}
        char_base_max_hp: dict[int, float] = {}
        try:
            dhttp = PssHttpClient()
            catalog = await get_design_catalog(dhttp, login.access_token)
            room_names = catalog.get("room_designs", {})
            room_types = catalog.get("room_types", {})
            room_stats = catalog.get("room_stats", {})
            char_stats = catalog.get("character_stats", {})
            for c in ship.characters:
                cs = char_stats.get(c.character_design_id)
                if not cs:
                    continue
                base = stat_for_level(
                    level=c.level,
                    basic=cs["hp"],
                    final=cs["final_hp"],
                    max_level=cs["max_level"],
                    progression=cs.get("progression", "Linear"),
                )
                char_base_max_hp[c.character_id] = round(base, 1)
                char_max_hp[c.character_id] = max_hp_for(base, c.hp_improvement)
            try:
                for r in ship.rooms:
                    if room_types.get(r.room_design_id) == "Shield":
                        stats = room_stats.get(r.room_design_id, {}) or {}
                        shield_rooms.append({
                            "room_id": r.room_id,
                            "room_design_id": r.room_design_id,
                            "name": room_names.get(r.room_design_id,
                                                   f"RoomDesign {r.room_design_id}"),
                            "status": r.room_status,
                            "max_system_power": stats.get("max_system_power", ""),
                            "capacity": stats.get("capacity", ""),
                        })
                shield_rooms = sorted(shield_rooms, key=lambda x: x["room_id"])
                capacity_sum = sum(
                    _capacity_as_int(r["capacity"]) for r in shield_rooms
                )
                max_shield = capacity_sum * 100
                rooms_info = {}
                for r in ship.rooms:
                    stats = room_stats.get(r.room_design_id, {}) or {}
                    rooms_info[r.room_id] = {
                        "name": room_names.get(r.room_design_id,
                                               f"RoomDesign {r.room_design_id}"),
                        "type": stats.get("type", room_types.get(r.room_design_id, "")),
                        "level": stats.get("level", ""),
                        "category": stats.get("category", ""),
                    }
            except Exception as exc:
                logger.warning("[ship/info] join de salas falló: %r", exc)
                shield_rooms, max_shield = [], 0
            await dhttp.close()
        except Exception as exc:
            logger.warning("[ship/info] catálogo de diseños no disponible: %r", exc)
        return {
            "success": True,
            "shield_info": {
                "max_shield": max_shield,
                "rooms": shield_rooms,
                "note": ("El escudo restante solo existe EN BATALLA: "
                         "el panel de escudo vive en BattleSceneUIManager (HUD de "
                         "combate) y lo generan las salas de escudo. Fuera de "
                         "combate la API reporta Shield=0 (verificado tambien en "
                         "InspectShipViaShipId). El equivalente fuera de batalla es "
                         "la INMUNIDAD PvP (ImmunityDate): el 'escudo de "
                         "proteccion' del juego."),
            },
            "immunity": _immunity_info(ship.immunity_date),
            "ship": {
                "ship_id": ship.ship_id,
                "ship_name": ship.ship_name,
                "ship_level": ship.ship_level,
                "ship_design_id": ship.ship_design_id,
                "ship_status": ship.ship_status,
                "hp": ship.hp,
                "max_shield": max_shield,
                "shield": ship.shield,
                "power_score": ship.power_score,
                "star_system_id": ship.star_system_id,
                "next_star_system_id": ship.next_star_system_id,
                "center_x": ship.center_x,
                "center_y": ship.center_y,
                "skin_item_design_id": ship.skin_item_design_id,
                "skin_opacity_value": ship.skin_opacity_value,
                "sticker_string": ship.sticker_string,
                "tags": ship.tags,
                "immunity_date": ship.immunity_date,
                "status_start_date": ship.status_start_date,
                "update_date": ship.update_date,
                "characters_count": len(ship.characters),
                "rooms_count": len(ship.rooms),
                "items_count": len(ship.items),
            },
            "characters": [
                {
                    "character_id": c.character_id,
                    "character_design_id": c.character_design_id,
                    "name": c.name,
                    "level": c.level,
                    "hp": c.hp,
                    "max_hp": char_max_hp.get(c.character_id, c.max_hp) or c.max_hp,
                    "base_max_hp": char_base_max_hp.get(c.character_id) if c.hp_improvement else None,
                    "hp_gym_bonus": c.hp_improvement or None,
                    "shield": c.shield,
                    "race_id": c.race_id,
                    "weapon_design_id": c.weapon_design_id,
                    "ability_design_id": c.ability_design_id,
                    "room_id": c.room_id,
                }
                for c in ship.characters
            ],
            "rooms": [
                {
                    "room_id": r.room_id,
                    "room_design_id": r.room_design_id,
                    "room_status": r.room_status,
                    "assigned_power": r.assigned_power,
                    "system_power": r.system_power,
                    "current_capacity": r.current_capacity,
                    "character_ids": r.characters,
                    "name": (rooms_info.get(r.room_id, {}) or {}).get("name", ""),
                    "room_type": (rooms_info.get(r.room_id, {}) or {}).get("type", ""),
                    "level": (rooms_info.get(r.room_id, {}) or {}).get("level", ""),
                    "category": (rooms_info.get(r.room_id, {}) or {}).get("category", ""),
                }
                for r in ship.rooms
            ],
            "items": [
                {
                    "item_id": i.item_id,
                    "item_design_id": i.item_design_id,
                    "amount": i.amount,
                    "room_id": i.room_id,
                }
                for i in ship.items
            ],
        }
    except PssApiError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        logger.exception("[ship/info] error interno")
        raise HTTPException(status_code=500, detail=f"Error interno: {e}")


@app.post("/game/tasks")
async def game_tasks(req: SessionRequest):
    login = _require_session(req.session_token)
    http = PssHttpClient()
    try:
        game = PssGameService(http)
        tasks = await game.list_tasks(login.access_token)
        return {"success": True, "tasks": [
            {"task_id": t.task_id, "task_design_id": t.task_design_id,
             "progress_value": t.progress_value, "collected": t.collected}
            for t in tasks
        ]}
    except PssApiError as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        await http.close()


@app.post("/game/researches")
async def game_researches(req: SessionRequest):
    login = _require_session(req.session_token)
    http = PssHttpClient()
    try:
        game = PssGameService(http)
        researches = await game.list_researches(login.access_token)
        return {"success": True, "researches": [
            {"research_id": r.research_id, "design_id": r.research_design_id}
            for r in researches
        ]}
    except PssApiError as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        await http.close()


@app.post("/game/star-systems")
async def game_star_systems(req: SessionRequest):
    login = _require_session(req.session_token)
    http = PssHttpClient()
    try:
        game = PssGameService(http)
        systems = await game.list_star_systems(login.access_token)
        return {"success": True, "star_systems": [
            {"star_system_id": s.star_system_id} for s in systems
        ]}
    except PssApiError as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        await http.close()


class CollectResourcesRequest(BaseModel):
    session_token: str
    room_id: int
    amount: int


@app.post("/game/collect-resources")
async def game_collect_resources(req: CollectResourcesRequest):
    login = _require_session(req.session_token)
    http = PssHttpClient()
    try:
        game = PssGameService(http)
        result = await game.collect_room_resources(
            access_token=login.access_token,
            room_id=req.room_id,
            amount=req.amount,
        )
        return result
    except PssApiError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        await http.close()


@app.post("/game/collect-daily-reward")
async def game_collect_daily_reward(req: SessionRequest):
    login = _require_session(req.session_token)
    http = PssHttpClient()
    try:
        game = PssGameService(http)
        result = await game.collect_daily_reward(login.access_token)
        return result
    except PssApiError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        await http.close()


@app.post("/game/heartbeat")
async def game_heartbeat(req: SessionRequest):
    login = _require_session(req.session_token)
    http = PssHttpClient()
    try:
        game = PssGameService(http)
        result = await game.send_heartbeat(login.access_token)
        return result
    except PssApiError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        await http.close()


@app.post("/game/designs")
async def game_designs(req: SessionRequest):
    login = _require_session(req.session_token)
    http = PssHttpClient()
    try:
        catalog = await get_design_catalog(http, login.access_token)
        return {"success": True, "designs": {
            coll: {str(k): v for k, v in mapping.items()}
            for coll, mapping in catalog.items()
        }}
    except PssApiError as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        await http.close()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
