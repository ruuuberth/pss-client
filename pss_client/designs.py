from __future__ import annotations

import base64
import gzip
import logging
import math
import xml.etree.ElementTree as ET

from .transport import PssHttpClient

_log = logging.getLogger("pss_client.designs")

_STATIC_PARAM_MAP = {
    "ListAchievementDesignVersion": "AchievementDesignVersion",
    "ListActionTypeVersion": "ActionTypeVersion",
    "ListAllChallengeDesignVersion": "ChallengeDesignVersion",
    "ListAllCharacterDesignActionVersion": "CharacterDesignActionVersion",
    "ListAllCharacterDesignVersion": "CharacterDesignVersion",
    "ListAllCollectionDesignVersion": "CollectionDesignVersion",
    "ListAllDivisionDesignVersion": "DivisionDesignVersion",
    "ListAllDrawDesignVersion": "DrawDesignVersion",
    "ListAllMissionDesignVersion": "MissionDesignVersion",
    "ListAllNewsDesignVersion": "NewsDesignVersion",
    "ListAllResearchDesignVersion": "ResearchDesignVersion",
    "ListAllRewardDesignVersion": "RewardDesignVersion",
    "ListAllShipDesignVersion": "ShipDesignVersion",
    "ListAllSituationDesignVersion": "SituationDesignVersion",
    "ListAllTrainingDesignVersion": "TrainingDesignVersion",
    "ListAnimationVersion": "AnimationVersion",
    "ListAssetVersion": "AssetVersion",
    "ListBackgroundVersion": "BackgroundVersion",
    "ListConditionTypeVersion": "ConditionTypeVersion",
    "ListCraftDesignVersion": "CraftDesignVersion",
    "ListFileVersion": "FileVersion",
    "ListItemDesignActionVersion": "ItemDesignActionVersion",
    "ListLeagueVersion": "LeagueVersion",
    "ListMarkerGeneratorDesignVersion": "MarkerGeneratorDesignVersion",
    "ListMissileDesignVersion": "MissileDesignVersion",
    "ListRoomDesignPurchaseVersion": "RoomDesignPurchaseVersion",
    "ListRoomDesignSpriteVersion": "RoomDesignSpriteVersion",
    "ListRoomDesignVersion": "RoomDesignVersion",
    "ListSeasonDesignVersion": "SeasonDesignVersion",
    "ListSkinSetVersion": "SkinSetVersion",
    "ListSkinVersion": "SkinVersion",
    "ListSpriteVersion": "SpriteVersion",
    "ListStarSystemLinkVersion": "StarSystemLinkVersion",
    "ListStarSystemVersion": "StarSystemVersion",
}

_DESIGN_CACHE: dict[str, dict[int, str]] = {}


async def _get_designs_raw(http: PssHttpClient, path: str, params: dict) -> ET.Element:
    import aiohttp
    from urllib.parse import urlencode
    url = f"https://{http.production_server}/{path}?{urlencode(params)}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            data = (await resp.read()).decode("utf-8", errors="replace")
    if data.lstrip().startswith("<"):
        raise RuntimeError(f"{path}: {data[:150]}")
    return ET.fromstring(gzip.decompress(base64.b64decode(data)))


def _collect(root: ET.Element, tag: str, id_attr: str,
             name_attrs: tuple[str, ...]) -> dict[int, str]:
    out: dict[int, str] = {}
    for node in root.findall(f".//{tag}"):
        did = node.attrib.get(id_attr)
        if not did:
            continue
        name = None
        for na in name_attrs:
            name = node.attrib.get(na)
            if name:
                break
        try:
            out[int(did)] = name or f"{tag} #{did}"
        except ValueError:
            continue
    return out


def _as_finite_float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_level(value) -> int | None:
    number = _as_finite_float(value)
    if number is None or number < 1:
        return None
    return int(number)


def _character_stats(root: ET.Element) -> dict[int, dict]:
    stats: dict[int, dict] = {}
    for cd in root.findall(".//CharacterDesign"):
        raw_id = cd.attrib.get("CharacterDesignId", "")
        try:
            design_id = int(raw_id)
        except ValueError:
            _log.warning(
                "[designs] CharacterDesign con id no entero %r; se omite", raw_id)
            continue
        hp = _as_finite_float(cd.attrib.get("Hp"))
        final_hp = _as_finite_float(cd.attrib.get("FinalHp"))
        max_level = _as_level(cd.attrib.get("MaxCharacterLevel"))
        if hp is None or final_hp is None or max_level is None:
            _log.warning(
                "[designs] CharacterDesign %s con Hp/FinalHp/MaxCharacterLevel "
                "no utilizables; se omiten sus stats", design_id)
            continue
        stats[design_id] = {
            "name": cd.attrib.get("CharacterDesignName", ""),
            "hp": hp,
            "final_hp": final_hp,
            "max_level": max_level,
            "progression": cd.attrib.get("ProgressionType", "Linear"),
        }
    return stats


async def get_design_catalog(http: PssHttpClient, access_token: str) -> dict[str, dict[int, str]]:
    if _DESIGN_CACHE:
        return _DESIGN_CACHE

    _log.info("[designs] descargando catálogo…")

    resp = await http.request(
        "SettingService/GetLatestVersion4",
        method="GET",
        response_root_tag="SettingService",
        deviceType="DeviceTypeAndroid",
        languageKey="en",
    )
    setting = resp.root.find(".//Setting")
    if setting is None:
        raise RuntimeError("GetLatestVersion4 sin <Setting>")

    static_params = {"LanguageKey": "en"}
    for param, key in _STATIC_PARAM_MAP.items():
        if key in setting.attrib:
            static_params[param] = setting.attrib[key]
    static_root = await _get_designs_raw(
        http, "DesignService/ListAllStaticDesigns", static_params)

    _DESIGN_CACHE.update({
        "room_designs": _collect(static_root, "RoomDesign", "RoomDesignId",
                                  ("RoomName",)),
        "character_stats": _character_stats(static_root),
        "room_types": _collect(static_root, "RoomDesign", "RoomDesignId",
                               ("RoomType",)),
        "room_stats": {
            int(rd.attrib.get("RoomDesignId", 0)): {
                "type": rd.attrib.get("RoomType", ""),
                "max_system_power": rd.attrib.get("MaxSystemPower", ""),
                "capacity": rd.attrib.get("Capacity", ""),
                "level": rd.attrib.get("Level", ""),
                "category": rd.attrib.get("CategoryType", ""),
            }
            for rd in static_root.findall(".//RoomDesign")
        },
        "character_designs": _collect(static_root, "CharacterDesign",
                                       "CharacterDesignId",
                                       ("CharacterDesignName",)),
        "ship_designs": _collect(static_root, "ShipDesign", "ShipDesignId",
                                  ("ShipDesignName",)),
        "research_designs": _collect(static_root, "ResearchDesign",
                                      "ResearchDesignId",
                                      ("ResearchDescription", "Description")),
    })

    dyn_params = {
        "LanguageKey": "en",
        "ListAllPromotionDesignVersion": setting.attrib.get("PromotionDesignVersion", "0"),
        "ListAllTaskDesignVersion": setting.attrib.get("TaskDesignVersion", "0"),
        "ListItemDesignVersion": setting.attrib.get("ItemDesignVersion", "0"),
    }
    dyn_root = await _get_designs_raw(
        http, "DesignService/ListAllDynamicDesigns", dyn_params)

    _DESIGN_CACHE.update({
        "task_designs": _collect(dyn_root, "TaskDesign", "TaskDesignId",
                                  ("Name", "Description")),
        "item_designs": _collect(dyn_root, "ItemDesign", "ItemDesignId",
                                  ("ItemDesignName",)),
    })

    _log.info("[designs] catálogo cargado: %s",
              {k: len(v) for k, v in _DESIGN_CACHE.items()})
    return _DESIGN_CACHE


def stat_for_level(level: int, basic: float, final: float,
                   max_level: int, progression: str = "Linear") -> float:
    if max_level <= 1:
        return float(basic)
    x = (level - 1) / (max_level - 1)
    if progression == "EaseIn":
        pct = x * x
    elif progression == "EaseOut":
        pct = 1 - (1 - x) * (1 - x)
    else:
        pct = x
    return pct * float(final) + (1 - pct) * float(basic)


def max_hp_for(base: float, gym_bonus: int) -> float:
    if not gym_bonus:
        return round(base, 1)
    return round(base) * (100 + gym_bonus) // 100
