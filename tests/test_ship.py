import xml.etree.ElementTree as ET

from pss_client.designs import max_hp_for
from pss_client.ship import Character


def _char_xml(**attrs: str) -> ET.Element:
    node = ET.Element("Character")
    for key, value in attrs.items():
        node.set(key, value)
    return node


def test_character_parses_improvement_fields():
    node = _char_xml(
        CharacterId="76237890",
        CharacterDesignId="241",
        CharacterName="Ruuuberth75",
        Level="40",
        HpImprovement="22",
        AttackImprovement="3",
        PilotImprovement="4",
        RepairImprovement="5",
        ScienceImprovement="107",
        EngineImprovement="6",
        WeaponImprovement="7",
        StaminaImprovement="15",
        AbilityImprovement="8",
        BoostLevel="2",
        Fatigue="24",
    )
    c = Character.from_xml(node)
    assert c.hp_improvement == 22
    assert c.attack_improvement == 3
    assert c.pilot_improvement == 4
    assert c.repair_improvement == 5
    assert c.science_improvement == 107
    assert c.engine_improvement == 6
    assert c.weapon_improvement == 7
    assert c.stamina_improvement == 15
    assert c.ability_improvement == 8
    assert c.boost_level == 2
    assert c.fatigue == 24


def test_character_improvement_fields_default_to_zero():
    node = _char_xml(CharacterId="1", CharacterDesignId="2", Level="5")
    c = Character.from_xml(node)
    assert c.hp_improvement == 0
    assert c.science_improvement == 0
    assert c.boost_level == 0
    assert c.fatigue == 0


def test_max_hp_bonus_scale_matches_getmaxhpforlevel():
    assert max_hp_for(6.6, 20) == 8
    assert max_hp_for(6.3, 22) == 7
    assert max_hp_for(6.3, 4) == 6
    assert max_hp_for(25.0, 4) == 26


def test_max_hp_sin_gym_conserva_el_base_con_un_decimal():
    assert max_hp_for(6.3282, 0) == 6.3
    assert max_hp_for(6.6, 0) == 6.6
    assert max_hp_for(25.04, 0) == 25.0


def test_max_hp_redondea_como_mathf_roundtoint():
    assert max_hp_for(6.5, 20) == 7
    assert max_hp_for(7.5, 20) == 9
    assert max_hp_for(5.5, 20) == 7
    assert max_hp_for(6.5, 0) == 6.5


def test_max_hp_usa_el_mismo_redondeo_en_ambas_ramas():
    assert max_hp_for(6.25, 0) == 6.2
    assert max_hp_for(6.75, 0) == 6.8
    assert max_hp_for(6.25, 20) == 7
