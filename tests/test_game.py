import asyncio
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import pytest

from pss_client.game import PssGameService
from pss_client.transport import PssResponse


class FakeHttp:
    def __init__(self, xml="<HeartBeat/>"):
        self.calls = []
        self._xml = xml

    async def request(self, path, method="POST", json_body=None,
                      response_root_tag=None, **params):
        self.calls.append({
            "path": path, "method": method, "params": dict(params),
        })
        return PssResponse(root=ET.fromstring(self._xml), raw=self._xml)

    async def close(self):
        pass


def _heartbeat(http, access_token):
    return asyncio.run(PssGameService(http).send_heartbeat(access_token))


@pytest.mark.parametrize("access_token", ["", "a", "abc"])
def test_heartbeat_con_access_token_corto_lanza_value_error(access_token):
    http = FakeHttp()

    with pytest.raises(ValueError, match="demasiado corto"):
        _heartbeat(http, access_token)

    assert http.calls == [], (
        "con token corto no debe llegarse a la API: el checksum se calcula "
        "antes y un IndexError dejaba la cuenta sin marcar como Online")


def test_heartbeat_valido_usa_los_caracteres_0_1_y_3(monkeypatch):
    import pss_client.game as game_module

    fixed = datetime(2026, 12, 8, 10, 20, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(game_module, "datetime",
                        type("dt", (), {"now": staticmethod(lambda tz=None: fixed)}))

    http = FakeHttp()
    _heartbeat(http, "abcd")

    # cs_password = ord(0) + ord(1) + ord(3);  cs_time = 30s * 20min
    esperado = ord("a") + ord("b") + ord("d") + 30 * 20
    assert http.calls[0]["path"] == "UserService/HeartBeat4"
    assert http.calls[0]["params"]["checksum"] == esperado
    assert http.calls[0]["params"]["clientDateTime"] == "2026-12-08T10:20:30"