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
  <CharacterDesign CharacterDesignId="13" CharacterDesignName="Corto"
                   Hp="1" FinalHp="2" MaxCharacterLevel="39.9" />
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


def test_max_level_decimal_se_trunca():
    stats = _character_stats(ET.fromstring(_CATALOG))

    assert stats[13]["max_level"] == 39


def test_stats_no_utilizables_omiten_el_design_y_avisan(caplog):
    stats = _character_stats(ET.fromstring(_CATALOG))

    assert 11 not in stats
    assert 12 not in stats
    assert "CharacterDesign 11" in caplog.text
    assert "CharacterDesign 12" in caplog.text


def test_design_sin_id_entero_se_omite_y_avisa(caplog):
    stats = _character_stats(ET.fromstring(_CATALOG))

    assert sorted(stats) == [10, 13]
    assert "id no entero" in caplog.text
