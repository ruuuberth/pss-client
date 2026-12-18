from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import NAMESPACE_URL, uuid4, uuid5

from .transport import PssApiError, PssHttpClient

_log = logging.getLogger("pss_client.auth")


class RefreshTokenRejected(PssApiError):
    # El servidor rechazó el canje del refreshToken (invalid or expired).
    # Se distingue de los errores de transporte porque la respuesta SÍ
    # llegó y es autoritativa: aquí el token está muerto de verdad.
    pass


CHECKSUM_KEY: str = os.environ.get("PSS_CHECKSUM_KEY", "5343")
SAVY_CHECKSUM: str = os.environ.get("PSS_SAVY_CHECKSUM", "Savvy!s0d@")


DEVICE_TYPE_ANDROID = "DeviceTypeAndroid"
DEVICE_TYPE_STEAM = "DeviceTypeSteam"
DEVICE_TYPE_GENERIC = "DeviceTypeGeneric"


EMPTY_GUID = "00000000-0000-0000-0000-000000000000"


@dataclass
class UserLogin:
    access_token: str
    user_id: int
    previous_last_login_date: Optional[str] = None
    raw: dict[str, str] = None  # type: ignore[assignment]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_pss_timestamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def create_checksum(
    device_key: str,
    client_datetime: datetime,
    device_type: str,
    checksum_key: str = CHECKSUM_KEY,
    savy_checksum: str = SAVY_CHECKSUM,
) -> str:
    if not checksum_key or not savy_checksum:
        raise ValueError("checksum_key y savy_checksum son obligatorios")
    timestamp = _to_pss_timestamp(client_datetime)
    payload = f"{device_key}{timestamp}{device_type}{checksum_key}{savy_checksum}"
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


TOKENS_FILE = os.path.expanduser("~/.pss-client/tokens.json")


def _load_tokens() -> dict[str, dict]:
    try:
        with open(TOKENS_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_tokens(tokens: dict[str, dict]) -> None:
    directory = os.path.dirname(TOKENS_FILE)
    if directory:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)
    fd = os.open(TOKENS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(tokens, f, indent=2)
    os.chmod(TOKENS_FILE, 0o600)


async def _save_token(email: str, device_key: str, refresh_token: str,
                      user_id: int, access_token: str = "",
                      session_token: Optional[str] = None) -> None:
    email = email.strip().lower()
    # Sin lock a propósito: el load-mutar-write entero es SÍNCRONO (ningún
    # await dentro), y el event loop de un solo hilo no interrumpe código
    # sincrónico, así que dos renovaciones concurrentes no pueden intercalarse
    # aquí. Un asyncio.Lock solo serializaría en puntos de await, así que no
    # protegería nada; ver test_guardado_de_tokens_serializado_bajo_concurrencia.
    # shortcut: esto depende de que todo el archivo se lea y escriba sin
    # suspensión. Si la persistencia pasa a calcular checksums, a hacer E/S
    # async o a escribir en varios trozos, hay que volver a la exclusión real
    # (lock de fichero con fcntl.flock, que además cubre varios procesos).
    tokens = _load_tokens()
    previous = tokens.get(email) or {}
    entry = {
        "device_key": device_key,
        "refresh_token": refresh_token,
        "user_id": user_id,
        "saved_at": _to_pss_timestamp(_utc_now()),
    }
    if access_token:
        entry["access_token"] = access_token
    if session_token:
        entry["session_token"] = session_token
    elif (previous.get("session_token")
          and int(previous.get("user_id") or 0) == user_id):
        entry["session_token"] = previous["session_token"]
    tokens[email] = entry
    _write_tokens(tokens)
    _log.info("[tokens] refreshToken persistido para %s", email)


async def _session_token_for(email: str, user_id: int) -> str:
    email = email.strip().lower()
    tokens = _load_tokens()
    entry = tokens.get(email) or {}
    token = entry.get("session_token") or ""
    if token and int(entry.get("user_id") or 0) == user_id:
        return token
    token = f"sess_{user_id}_{secrets.token_urlsafe(32)}"
    entry["user_id"] = user_id
    entry["session_token"] = token
    tokens[email] = entry
    _write_tokens(tokens)
    return token


async def _invalidate_session(email: str) -> None:
    email = email.strip().lower()
    tokens = _load_tokens()
    entry = tokens.get(email)
    if not entry:
        return
    entry.pop("session_token", None)
    entry.pop("access_token", None)
    _write_tokens(tokens)


async def _limpiar_credenciales(user_id: int) -> None:
    # Borra session_token/access_token/refresh_token de la cuenta. La decisión
    # de si esta cuenta sigue siendo la de la sesión que falló la toma el
    # llamador (_mismo_access_token y _mismo_access_token_en_disco), que es
    # quien tiene la sesión y el token con los que comparar.
    # shortcut: borra por user_id, no por session_token. Sirve porque el
    # gateway solo tiene UNA sesión por cuenta (_session_token_for devuelve un
    # token estable por email+user_id). Si algún día se admite multi-sesión por
    # cuenta (dos dispositivos), esto borraría la sesión buena: habría que
    # limpiar por session_token.
    email = _email_for_user(user_id) or ""
    if not email:
        return
    tokens = _load_tokens()
    entry = tokens.get(email) or {}
    changed = False
    for key in ("session_token", "access_token", "refresh_token"):
        if entry.pop(key, None) is not None:
            changed = True
    if changed:
        _write_tokens(tokens)


def _email_for_user(user_id: int) -> Optional[str]:
    for email, entry in _load_tokens().items():
        if int(entry.get("user_id") or 0) == user_id:
            return email
    return None


def _web_device_info() -> dict[str, Any]:
    return {
        "OsVersion": "AD12",
        "OSBuild": "0",
        "DeviceName": "AD123",
        "Locale": "en",
        "ClientBuild": "17180",
        "ClientVersion": "0.999.43",
    }


class PssAuth:
    def __init__(
        self,
        production_server: Optional[str] = None,
        device_type: str = DEVICE_TYPE_ANDROID,
        language_key: str = "en",
    ):
        self._http = PssHttpClient(production_server)
        self.device_type = device_type
        self.language_key = language_key

    @property
    def production_server(self) -> str:
        return self._http.production_server

    async def close(self) -> None:
        await self._http.close()

    async def __aenter__(self) -> "PssAuth":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def email_password_login(
        self,
        email: str,
        password: str,
        device_key: Optional[str] = None,
    ) -> UserLogin:
        if not device_key:
            device_key = str(uuid5(NAMESPACE_URL, f"pss-client:{email}"))
        _log.info("[email-password-flow] inicio email=%r device_key=%r", email, device_key)

        saved = _load_tokens().get(email.strip().lower())
        if saved and saved.get("refresh_token"):
            try:
                _log.info("[email-password-flow] paso0 probando refreshToken persistido…")
                step0 = await self._device_login_raw(
                    saved.get("device_key") or device_key,
                    refresh_token=saved["refresh_token"])
                at0 = step0.attrib.get("accessToken") or ""
                uid0 = int(step0.attrib.get("UserId", "0") or 0)
                if at0 and uid0:
                    _log.info("[email-password-flow] paso0 LOGIN DIRECTO UserId=%s (refresh persistido)", uid0)
                    await _save_token(email, saved.get("device_key") or device_key,
                                saved["refresh_token"], uid0, access_token=at0)
                    return UserLogin(
                        access_token=at0,
                        user_id=uid0,
                        previous_last_login_date=step0.attrib.get("PreviousLastLoginDate"),
                        raw=dict(step0.attrib),
                    )
            except Exception as exc:
                _log.info("[email-password-flow] paso0 refresh no válido (%r) — flujo completo", exc)

        step1 = None
        for attempt in range(2):
            try:
                step1 = await self._device_login_raw(device_key)
                break
            except PssApiError as exc:
                msg = str(exc)
                if "linked_account" in msg and attempt == 0:
                    _log.warning("[email-password-flow] paso1 deviceKey ya vinculado — rotando")
                    device_key = str(uuid5(NAMESPACE_URL, f"pss-client:{email}#{attempt + 1}"))
                    continue
                raise
        if step1 is None:
            raise PssApiError("DeviceLogin17 (paso 1) falló tras rotar deviceKey")
        at1 = step1.attrib.get("accessToken") or ""
        _log.info("[email-password-flow] paso1 DeviceLogin17 OK user_id=%s token=%s...",
                  step1.attrib.get("UserId"), at1[:8])
        if not at1:
            raise PssApiError(f"DeviceLogin17 (paso 1) sin accessToken: {step1.attrib}")

        cdt = _to_pss_timestamp(_utc_now())
        cs2_payload = f"{device_key}{email}{cdt}{at1}{CHECKSUM_KEY}{SAVY_CHECKSUM}"
        cs2 = hashlib.md5(cs2_payload.encode("utf-8")).hexdigest()
        _log.info("[email-password-flow] paso2 Authorize4 ts=%s checksum=%s...", cdt, cs2[:8])

        resp = await self._http.request(
            "UserService/UserEmailPasswordAuthorize4",
            method="POST",
            response_root_tag="UserEmailPasswordAuthorize",
            clientDateTime=cdt,
            checksum=cs2,
            deviceKey=device_key,
            email=email,
            password=password,
            accessToken=at1,
            languageKey="en",
            isWeb="True",
        )
        node = resp.root
        if node.tag != "UserEmailPasswordAuthorize":
            node = node.find(".//UserEmailPasswordAuthorize")
        if node is None:
            _log.error("[email-password-flow] paso2 sin nodo Authorize; XML=%s", resp.raw[:500])
            raise PssApiError("Respuesta sin <UserEmailPasswordAuthorize>")
        _log.info("[email-password-flow] paso2 attrs=%s", dict(node.attrib))

        refresh = node.attrib.get("refreshToken") or ""
        user_id = int(node.attrib.get("UserId", node.attrib.get("userId", "0")) or 0)

        if user_id and (refresh or node.attrib.get("accessToken")):
            _log.info("[email-password-flow] paso2 LOGIN OK UserId=%s (refresh=%s)",
                      user_id, bool(refresh))
            if refresh:
                await _save_token(email, device_key, refresh, user_id)
        else:
            err = node.attrib.get("errorMessage") or "Authorize falló"
            _log.warning("[email-password-flow] paso2 FALLO errorMessage=%r errorCode=%r",
                         node.attrib.get("errorMessage"), node.attrib.get("errorCode"))
            if "Email or password is incorrect" in err:
                raise PssApiError("Email o contraseña incorrectos.")
            raise PssApiError(err)

        if refresh:
            try:
                step3 = await self._device_login_raw(device_key, refresh_token=refresh)
                at3 = step3.attrib.get("accessToken") or ""
                uid3 = int(step3.attrib.get("UserId", "0") or 0)
                _log.info("[email-password-flow] paso3 DeviceLogin17(refresh) UserId=%s token=%s...",
                          uid3, at3[:8])
                if at3 and uid3 == user_id:
                    await _save_token(email, device_key, refresh, user_id, access_token=at3)
                    return UserLogin(
                        access_token=at3,
                        user_id=uid3,
                        previous_last_login_date=step3.attrib.get("PreviousLastLoginDate"),
                        raw=dict(step3.attrib),
                    )
                _log.warning("[email-password-flow] paso3 user mismatch: %s != %s", uid3, user_id)
            except Exception as exc:
                _log.warning("[email-password-flow] paso3 excepción: %r", exc)

        fallback_token = node.attrib.get("accessToken") or refresh
        if refresh:
            await _save_token(email, device_key, refresh, user_id, access_token=fallback_token)
        return UserLogin(
            access_token=fallback_token,
            user_id=user_id,
            previous_last_login_date=node.attrib.get("PreviousLastLoginDate"),
            raw=dict(node.attrib),
        )

    async def refresh_access_token(self, device_key: str, refresh_token: str) -> Optional[UserLogin]:
        node = await self._device_login_raw(device_key, refresh_token=refresh_token)
        at = node.attrib.get("accessToken") or ""
        uid = int(node.attrib.get("UserId", "0") or 0)
        if not at or not uid:
            return None
        return UserLogin(
            access_token=at,
            user_id=uid,
            previous_last_login_date=node.attrib.get("PreviousLastLoginDate"),
            raw=dict(node.attrib),
        )

    async def _device_login_raw(self, device_key: str, refresh_token: str = "") -> ET.Element:
        cdt = _to_pss_timestamp(_utc_now())
        checksum = create_checksum(device_key, _utc_now(), self.device_type)
        body = {
            "AccessToken": EMPTY_GUID,
            "AdvertisingKey": "",
            "Checksum": checksum,
            "ClientDateTime": cdt,
            "DeviceKey": device_key,
            "DeviceType": self.device_type,
            "IsJailBroken": "false",
            "LanguageKey": self.language_key,
            "RefreshToken": refresh_token,
            "Signal": "false",
            "UserDeviceInfo": _web_device_info(),
        }
        resp = await self._http.request(
            "UserService/DeviceLogin17",
            method="POST",
            json_body=body,
            response_root_tag="UserService",
            AccessToken=body["AccessToken"],
            AdvertisingKey=body["AdvertisingKey"],
            Checksum=checksum,
            ClientDateTime=cdt,
            DeviceKey=device_key,
            DeviceType=self.device_type,
            IsJailBroken="false",
            LanguageKey=self.language_key,
            RefreshToken=refresh_token,
            Signal="false",
        )
        node = resp.root if resp.root.tag == "UserLogin" else resp.root.find(".//UserLogin")
        if node is None:
            raise PssApiError(f"DeviceLogin17 sin <UserLogin>: {resp.root.attrib}")
        if not node.attrib.get("accessToken"):
            payload = json.dumps({
                "reason": "linked_account",
                "error_code": node.attrib.get("errorCode"),
                "message": node.attrib.get("errorMessage"),
            })
            # Un refreshToken rechazado (invalid or expired) NO es un fallo de
            # transporte: es una respuesta autoritativa de que el token murió.
            msg = (node.attrib.get("errorMessage") or "").lower()
            # shortcut: se clasifica por la redacción en inglés del servidor
            # ("refresh token" + "invalid"/"expired"), verificada contra la API
            # real. Si el servidor cambiara de idioma o de texto, esto deja de
            # detectarse y el fallo se trataría como transitorio: la sesión se
            # conserva y se reintenta en el siguiente heartbeat, en vez de abrir
            # el circuito. Modo de fallo conservador (no borra credenciales),
            # pero el refreshToken muerto seguiría en disco. Para endurecerlo
            # haría falta una señal no lingüística: errorCode 401 sin accessToken
            # en un DeviceLogin17 con RefreshToken.
            if "refresh token" in msg and ("invalid" in msg or "expired" in msg):
                raise RefreshTokenRejected(payload)
            raise PssApiError(payload)
        user_child = node.find(".//User")
        if user_child is not None:
            for k, v in user_child.attrib.items():
                node.attrib.setdefault(k, v)
        return node

