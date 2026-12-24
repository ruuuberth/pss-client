from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

import aiohttp

DEFAULT_PRODUCTION_SERVER = "api.pixelstarships.com"
DATETIME_FORMAT_ISO = "%Y-%m-%dT%H:%M:%S"

_log = logging.getLogger("pss_client.transport")


class PssApiError(Exception):
    pass


class PssServerError(PssApiError):
    """Respuesta HTML de proxy/firewall/load balancer (no es una respuesta de PSS)."""
    pass


@dataclass
class PssResponse:
    root: ET.Element
    raw: str


def _serialize_params(params: dict[str, Any]) -> dict[str, str]:
    filtered: dict[str, str] = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, datetime):
            filtered[key] = value.strftime(DATETIME_FORMAT_ISO)
        elif isinstance(value, bool):
            filtered[key] = str(value).lower()
        else:
            filtered[key] = str(value)
    return filtered


class PssHttpClient:
    def __init__(self, production_server: Optional[str] = None, timeout: int = 30):
        self._production_server = production_server or DEFAULT_PRODUCTION_SERVER
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def production_server(self) -> str:
        return self._production_server

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def request(
        self,
        path: str,
        method: str = "POST",
        json_body: Optional[dict[str, Any]] = None,
        response_root_tag: Optional[str] = None,
        **params: Any,
    ) -> PssResponse:
        query = _serialize_params(params)
        url = f"https://{self._production_server}/{path}"
        session = await self._ensure_session()

        kwargs: dict[str, Any] = {"params": query}
        if json_body is not None:
            kwargs["json"] = json_body

        async with session.request(method, url, **kwargs) as resp:
            data = await resp.text()

        _log.debug("[transport] %s %s -> %d bytes: %s", method, path, len(data), data[:300])
        if not data or not data.lstrip().startswith("<"):
            _log.error("[transport] respuesta no-XML de %s: %r", path, data[:300])
            raise PssApiError(f"Respuesta no-XML de {path}: {data[:200]!r}")

        try:
            root = ET.fromstring(data)
        except ET.ParseError as exc:
            # XML que empieza bien pero está truncado (respuesta cortada a
            # mitad): sin esto el ParseError escapa a los llamadores, que solo
            # capturan PssApiError.
            _log.error("[transport] XML truncado de %s: %r", path, data[:200])
            raise PssApiError(f"XML truncado de {path}: {exc}") from exc
        if root.tag.rsplit("}", 1)[-1].lower() == "html":
            # Detección de raíz HTML sin depender del namespace XHTML: cubre
            # `<html>` sin xmlns (caso real de proxy/firewall, issue #34) y
            # también `<html xmlns="http://www.w3.org/1999/xhtml">`.
            # Suposición: la API de PSS nunca devuelve un namespace no-XHTML
            # con una etiqueta local llamada "html", por lo que no hay falsos
            # positivos reales contra los servicios del juego
            # (UserService, ShipService, DesignService…).
            _log.error("[transport] respuesta HTML de %s: %r",
                       path, data[:200])
            raise PssServerError(f"Error del servidor en {path}: {data[:200]!r}")
        err = root.attrib.get("errorMessage")
        if err:
            if root.attrib.get("errorCode") and root.find(".//User") is not None:
                _log.info("[transport] %s: respuesta estructurada (errorCode=%s)",
                          path, root.attrib.get("errorCode"))
                return PssResponse(root=root, raw=data)
            _log.warning("[transport] %s: errorMessage=%r XML=%s", path, err, data[:300])
            raise PssApiError(err)

        if response_root_tag and root.tag != response_root_tag:
            inner = root.find(f".//{response_root_tag}")
            if inner is None:
                raise PssApiError(
                    f"Tag esperado {response_root_tag!r} no encontrado; raíz={root.tag!r}"
                )
        return PssResponse(root=root, raw=data)
