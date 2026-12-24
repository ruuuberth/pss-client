import asyncio
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

import pss_client.api as api_module
from pss_client.auth import UserLogin
from pss_client.designs import _character_stats


class FakeHttp:
    async def close(self):
        pass


class FakeShipService:
    def __init__(self, ship):
        self._ship = ship

    async def get_ship_by_user_id(self, access_token, user_id):
        return self._ship


def _ship_with_character(character, rooms=None):
    return SimpleNamespace(
        ship_id=1,
        ship_name="Test",
        ship_level=10,
        ship_design_id=20,
        ship_status="Online",
        hp=0,
        shield=0,
        power_score=100,
        star_system_id=1,
        next_star_system_id=2,
        center_x=0,
        center_y=0,
        skin_item_design_id=0,
        skin_opacity_value=0,
        sticker_string="",
        tags="",
        immunity_date=None,
        status_start_date=None,
        update_date=None,
        characters=[character],
        rooms=rooms or [],
        items=[],
    )


def _ship_with_characters(characters, rooms=None):
    ship = _ship_with_character(characters[0], rooms)
    ship.characters = characters
    return ship


def _character(hp_improvement=0):
    return SimpleNamespace(
        character_id=100,
        character_design_id=10,
        name="Ninja",
        level=33,
        hp=0,
        max_hp=0,
        hp_improvement=hp_improvement,
        shield=0,
        race_id=1,
        weapon_design_id=0,
        ability_design_id=0,
        room_id=1,
    )


def _get_ship_info(monkeypatch, ship, catalog):
    monkeypatch.setitem(
        api_module.active_sessions,
        "test",
        UserLogin(access_token="token", user_id=42, raw={}),
    )
    monkeypatch.setattr(api_module, "PssHttpClient", FakeHttp)
    monkeypatch.setattr(
        api_module, "PssShipService", lambda http: FakeShipService(ship)
    )

    async def fake_catalog(http, access_token):
        return catalog

    monkeypatch.setattr(api_module, "get_design_catalog", fake_catalog)
    return asyncio.run(
        api_module.get_ship_info(api_module.SessionRequest(session_token="test"))
    )


def test_base_max_hp_conserva_el_base_antes_del_bonus(monkeypatch):
    catalog = {
        "character_stats": {
            10: {
                "hp": 6.0,
                "final_hp": 6.4,
                "max_level": 40,
                "progression": "Linear",
            }
        },
        "room_designs": {},
        "room_types": {},
        "room_stats": {},
    }

    result = _get_ship_info(monkeypatch, _ship_with_character(_character(20)), catalog)

    enriched = result["characters"][0]
    assert enriched["max_hp"] == 7
    assert enriched["base_max_hp"] == 6.3
    assert enriched["hp_gym_bonus"] == 20


def test_max_shield_suma_capacity_de_las_salas_shield(monkeypatch):
    rooms = [
        SimpleNamespace(
            room_id=room_id,
            room_design_id=room_id,
            room_status="Activate",
            assigned_power=0,
            system_power=0,
            current_capacity=0,
            characters=[],
        )
        for room_id in (2, 1)
    ]
    catalog = {
        "character_stats": {},
        "room_designs": {1: "Capacitor", 2: "Overcharger"},
        "room_types": {1: "Shield", 2: "Shield"},
        "room_stats": {
            1: {"type": "Shield", "capacity": "2"},
            2: {"type": "Shield", "capacity": "3"},
        },
    }

    result = _get_ship_info(
        monkeypatch, _ship_with_character(_character(), rooms), catalog
    )

    assert result["shield_info"]["max_shield"] == 500
    assert result["ship"]["max_shield"] == 500
    assert [room["room_id"] for room in result["shield_info"]["rooms"]] == [1, 2]


def test_max_hp_sin_gym_no_trunca_el_base(monkeypatch):
    catalog = {
        "character_stats": {
            10: {
                "hp": 6.0,
                "final_hp": 6.4,
                "max_level": 40,
                "progression": "Linear",
            }
        },
        "room_designs": {},
        "room_types": {},
        "room_stats": {},
    }

    result = _get_ship_info(
        monkeypatch, _ship_with_character(_character(0)), catalog
    )

    enriched = result["characters"][0]
    assert enriched["max_hp"] == 6.3
    assert enriched["base_max_hp"] is None
    assert enriched["hp_gym_bonus"] is None


@pytest.mark.parametrize("bad_value", ["N/A", "1e999", "inf", "nan", ""])
def test_capacity_no_valida_no_invalida_el_join_del_catalogo(
    monkeypatch, bad_value
):
    rooms = [
        SimpleNamespace(
            room_id=room_id,
            room_design_id=room_id,
            room_status="Activate",
            assigned_power=0,
            system_power=0,
            current_capacity=0,
            characters=[],
        )
        for room_id in (1, 2)
    ]
    catalog = {
        "character_stats": {
            10: {
                "hp": 6.0,
                "final_hp": 6.4,
                "max_level": 40,
                "progression": "Linear",
            }
        },
        "room_designs": {1: "Capacitor", 2: "Overcharger"},
        "room_types": {1: "Shield", 2: "Shield"},
        "room_stats": {
            1: {"type": "Shield", "capacity": bad_value},
            2: {"type": "Shield", "capacity": "3"},
        },
    }

    result = _get_ship_info(
        monkeypatch, _ship_with_character(_character(20), rooms), catalog
    )

    assert result["shield_info"]["max_shield"] == 300
    assert result["rooms"][0]["name"] == "Capacitor"
    assert result["rooms"][0]["room_type"] == "Shield"
    enriched = result["characters"][0]
    assert enriched["max_hp"] == 7
    assert enriched["base_max_hp"] == 6.3
    assert enriched["hp_gym_bonus"] == 20


def test_catalogo_xml_invalido_no_tumba_el_join(monkeypatch):
    valid = _character(20)
    broken = _character()
    broken.character_id = 200
    broken.character_design_id = 11
    rooms = [
        SimpleNamespace(
            room_id=1,
            room_design_id=1,
            room_status="Activate",
            assigned_power=0,
            system_power=0,
            current_capacity=0,
            characters=[],
        )
    ]
    catalog = {
        "character_stats": _character_stats(ET.fromstring("""
            <StaticDesigns>
              <CharacterDesign CharacterDesignId="10" Hp="6" FinalHp="6.4"
                               MaxCharacterLevel="40" ProgressionType="Linear" />
              <CharacterDesign CharacterDesignId="11" Hp="N/A" FinalHp=""
                               MaxCharacterLevel="N/A" />
            </StaticDesigns>""")),
        "room_designs": {1: "Capacitor"},
        "room_types": {1: "Shield"},
        "room_stats": {1: {"type": "Shield", "capacity": "3"}},
    }

    result = _get_ship_info(
        monkeypatch, _ship_with_characters([valid, broken], rooms), catalog
    )

    assert result["characters"][0]["max_hp"] == 7
    assert result["characters"][0]["base_max_hp"] == 6.3
    assert result["characters"][1]["max_hp"] == 0
    assert result["characters"][1]["base_max_hp"] is None
    assert result["shield_info"]["max_shield"] == 300
    assert result["rooms"][0]["name"] == "Capacitor"


def test_capacity_as_int_degrada_los_valores_no_utiles():
    assert api_module._capacity_as_int("1e999") == 0
    assert api_module._capacity_as_int("inf") == 0
    assert api_module._capacity_as_int("nan") == 0
    assert api_module._capacity_as_int("N/A") == 0
    assert api_module._capacity_as_int("") == 0
    assert api_module._capacity_as_int(None) == 0
    assert api_module._capacity_as_int("3") == 3
    assert api_module._capacity_as_int("2.5") == 2




def test_rooms_info_sobrevive_a_un_join_de_salas_roto(monkeypatch):
    rooms = [
        SimpleNamespace(
            room_id=1,
            room_design_id=1,
            room_status="Activate",
            assigned_power=0,
            system_power=0,
            current_capacity=0,
            characters=[],
        )
    ]
    catalog = {
        "character_stats": {},
        "room_designs": {1: "Capacitor"},
        "room_types": {1: "Shield"},
        "room_stats": {1: None},
    }

    result = _get_ship_info(
        monkeypatch, _ship_with_character(_character(), rooms), catalog
    )

    assert result["shield_info"]["max_shield"] == 0
    assert result["rooms"][0]["name"] == "Capacitor"


class _CerrandoFakeHttp:
    """Transporte falso que cuenta cuántas veces se cierra cada instancia."""
    instancias: list["_CerrandoFakeHttp"] = []

    def __init__(self):
        self.cerrado = 0
        _CerrandoFakeHttp.instancias.append(self)

    async def close(self):
        self.cerrado += 1


def _get_ship_info_con_http_registrado(
    monkeypatch, ship, catalog=None, falla_fetch=False, falla_catalogo=False
):
    """Ejecuta get_ship_info con un transporte que registra cada close()."""
    _CerrandoFakeHttp.instancias.clear()

    async def _fetch(access_token, user_id):
        if falla_fetch:
            raise api_module.PssApiError("servidor no responde")
        return ship

    async def _catalog(_http, access_token):
        if falla_catalogo:
            raise api_module.PssApiError("catálogo roto")
        return catalog or {}

    monkeypatch.setitem(
        api_module.active_sessions,
        "test",
        UserLogin(access_token="token", user_id=42, raw={}),
    )
    monkeypatch.setattr(api_module, "PssHttpClient", _CerrandoFakeHttp)
    monkeypatch.setattr(
        api_module,
        "PssShipService",
        lambda _h: SimpleNamespace(get_ship_by_user_id=_fetch),
    )
    monkeypatch.setattr(api_module, "get_design_catalog", _catalog)
    try:
        try:
            resultado = asyncio.run(
                api_module.get_ship_info(
                    api_module.SessionRequest(session_token="test")
                )
            )
        except Exception:
            resultado = None
    finally:
        api_module.active_sessions.pop("test", None)
    return resultado, _CerrandoFakeHttp.instancias


def test_get_ship_info_cierra_http_incluso_si_fetch_falla(monkeypatch):
    """Regresión #29: un error al obtener la nave no deja el cliente abierto."""
    ship = _ship_with_character(_character())
    _, instancias = _get_ship_info_con_http_registrado(
        monkeypatch, ship, falla_fetch=True
    )
    assert instancias[0].cerrado == 1, (
        "http debe cerrarse cuando get_ship_by_user_id falla")


def test_get_ship_info_cierra_dhttp_incluso_si_catalogo_falla(monkeypatch):
    """Regresión #29: un error al leer el catálogo no deja el cliente abierto."""
    ship = _ship_with_character(_character())
    _, instancias = _get_ship_info_con_http_registrado(
        monkeypatch, ship, falla_catalogo=True
    )
    assert instancias[0].cerrado == 1, (
        "http debe cerrarse cuando la obtención de la nave tuvo éxito")
    assert instancias[1].cerrado == 1, (
        "dhttp debe cerrarse cuando el catálogo falla")
    # La respuesta sigue siendo válida y degradada, no una excepción.
