import xml.etree.ElementTree as ET

from pss_client.designs import _character_stats

_CATALOG = """<StaticDesigns>
  <CharacterDesign CharacterDesignId="10" CharacterDesignName="Ninja"
                   Hp="6" FinalHp="6.4" MaxCharacterLevel="40"
                   ProgressionType="Linear" />
  <CharacterDesign CharacterDesignId="11" CharacterDesignName="Roto"
                   Hp="N/A" FinalHp="inf" MaxCharacterLevel="N/A"
                   ProgressionType="EaseIn" />
  <CharacterDesign CharacterDesignId="12" CharacterDesignName="Vacio"
                   Hp="" FinalHp="" MaxCharacterLevel="" />
  <CharacterDesign CharacterDesignName="Sin id" Hp="1" />
</StaticDesigns>"""


def test_normaliza_hp_y_max_level_a_numeros():
    stats = _character_stats(ET.fromstring(_CATALOG))

    assert stats[10] == {
        "name": "Ninja",
        "hp": 6.0,
        "final_hp": 6.4,
        "max_level": 40,
        "progression": "Linear",
    }


def test_stats_no_utilizables_quedan_en_none_y_no_lanzan():
    stats = _character_stats(ET.fromstring(_CATALOG))

    assert stats[11]["hp"] is None
    assert stats[11]["final_hp"] is None
    assert stats[11]["max_level"] == 40
    assert stats[12]["hp"] is None
    assert stats[12]["final_hp"] is None
    assert stats[12]["max_level"] == 40


def test_design_sin_id_entero_se_omite():
    stats = _character_stats(ET.fromstring(_CATALOG))

    assert sorted(stats) == [10, 11, 12]
