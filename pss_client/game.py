from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from .transport import PssApiError, PssHttpClient

_log = logging.getLogger("pss_client.game")

from .auth import CHECKSUM_KEY, SAVY_CHECKSUM


def create_action_checksum(
    client_datetime: Optional[datetime] = None,
    checksum_key: str = CHECKSUM_KEY,
    savy_checksum: str = SAVY_CHECKSUM,
) -> str:
    dt = client_datetime or datetime.now(timezone.utc)
    timestamp = dt.strftime("%Y-%m-%dT%H:%M:%S")
    payload = f"{timestamp}{checksum_key}{savy_checksum}"
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


def _now_ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


@dataclass
class Task:
    task_id: int
    task_design_id: int
    progress_value: float
    collected: bool
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_xml(cls, node) -> "Task":
        return cls(
            task_id=int(node.attrib.get("TaskId", 0)),
            task_design_id=int(node.attrib.get("TaskDesignId", 0)),
            progress_value=float(node.attrib.get("ProgressValue", 0) or 0),
            collected=node.attrib.get("Collected", "false").lower() == "true",
            raw=dict(node.attrib),
        )


@dataclass
class Research:
    research_id: int
    user_id: int
    research_design_id: int
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_xml(cls, node) -> "Research":
        return cls(
            research_id=int(node.attrib.get("ResearchId", 0)),
            user_id=int(node.attrib.get("UserId", 0)),
            research_design_id=int(node.attrib.get("ResearchDesignId", 0)),
            raw=dict(node.attrib),
        )


@dataclass
class StarSystem:
    star_system_id: int
    user_id: int
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_xml(cls, node) -> "StarSystem":
        return cls(
            star_system_id=int(node.attrib.get("StarSystemId", 0)),
            user_id=int(node.attrib.get("UserId", 0)),
            raw=dict(node.attrib),
        )


class PssGameService:
    def __init__(self, http_client: PssHttpClient):
        self._http = http_client


    async def list_tasks(self, access_token: str) -> list[Task]:
        resp = await self._http.request(
            "TaskService/ListTasksOfAUser",
            method="GET",
            response_root_tag="TaskService",
            accessToken=access_token,
        )
        return [Task.from_xml(n) for n in resp.root.findall(".//Task")]

    async def list_researches(self, access_token: str) -> list[Research]:
        resp = await self._http.request(
            "ResearchService/ListAllResearches",
            method="GET",
            response_root_tag="ResearchService",
            accessToken=access_token,
        )
        return [Research.from_xml(n) for n in resp.root.findall(".//Research")]

    async def list_star_systems(self, access_token: str) -> list[StarSystem]:
        resp = await self._http.request(
            "GalaxyService/ListUserStarSystems",
            method="GET",
            response_root_tag="GalaxyService",
            accessToken=access_token,
        )
        return [StarSystem.from_xml(n) for n in resp.root.findall(".//StarSystem")]

    async def list_characters(self, access_token: str) -> list[dict]:
        resp = await self._http.request(
            "CharacterService/ListAllCharactersOfUser",
            method="GET",
            response_root_tag="CharacterService",
            accessToken=access_token,
        )
        return [dict(n.attrib) for n in resp.root.findall(".//Character")]

    async def list_rooms(self, access_token: str) -> list[dict]:
        resp = await self._http.request(
            "RoomService/ListRoomsViaAccessToken",
            method="GET",
            response_root_tag="RoomService",
            accessToken=access_token,
        )
        return [dict(n.attrib) for n in resp.root.findall(".//Room")]


    async def collect_room_resources(
        self,
        access_token: str,
        room_id: int,
        amount: int,
        collect_date: Optional[str] = None,
    ) -> dict:
        cdt = collect_date or _now_ts()
        checksum = create_action_checksum()
        resp = await self._http.request(
            "RoomService/CollectResources3",
            method="GET",
            response_root_tag="RoomService",
            roomId=room_id,
            amount=amount,
            collectDate=cdt,
            checksum=checksum,
            accessToken=access_token,
        )
        _log.info("[collect-resources] roomId=%s amount=%s OK", room_id, amount)
        return {"success": True, "raw": resp.raw[:500]}

    async def send_heartbeat(self, access_token: str) -> dict:
        if not isinstance(access_token, str) or len(access_token) < 4:
            raise ValueError("access_token demasiado corto para calcular el checksum del heartbeat")
        now = datetime.now(timezone.utc)
        cdt = now.strftime("%Y-%m-%dT%H:%M:%S")
        cs_password = ord(access_token[0]) + ord(access_token[1]) + ord(access_token[3])
        cs_time = now.second * now.minute
        checksum = cs_password + cs_time

        resp = await self._http.request(
            "UserService/HeartBeat4",
            method="POST",
            response_root_tag="HeartBeat",
            clientDateTime=cdt,
            checksum=checksum,
            accessToken=access_token,
        )
        node = resp.root
        err = node.attrib.get("errorMessage")
        if err:
            _log.warning("[heartbeat] respuesta: %r (errorCode=%s)",
                         err, node.attrib.get("errorCode"))
            return {"success": False, "message": err}
        _log.info("[heartbeat] OK — cuenta Online")
        return {"success": True, "raw": resp.raw[:300]}

    async def collect_daily_reward(self, access_token: str) -> dict:
        cdt = _now_ts()
        checksum = create_action_checksum()
        resp = await self._http.request(
            "UserService/CollectDailyReward2",
            method="GET",
            response_root_tag="UserService",
            clientDateTime=cdt,
            checksum=checksum,
            accessToken=access_token,
        )
        _log.info("[collect-daily-reward] OK")
        return {"success": True, "raw": resp.raw[:500]}
