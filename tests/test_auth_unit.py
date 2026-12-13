import asyncio
import hashlib
import json
import stat
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest

import pss_client.auth as auth_module
from pss_client.auth import (
    CHECKSUM_KEY,
    DEVICE_TYPE_ANDROID,
    SAVY_CHECKSUM,
    PssAuth,
    RefreshTokenRejected,
    UserLogin,
    _session_token_for,
    _to_pss_timestamp,
    _web_device_info,
    create_checksum,
)
from pss_client.transport import PssApiError, PssResponse

FIXED_DT = datetime(2026, 10, 12, 1, 2, 3, tzinfo=timezone.utc)
FIXED_TS = "2026-10-12T01:02:03"


def _md5(payload: str) -> str:
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


def _checksum_reference(device_key: str, timestamp: str, device_type: str) -> str:
    return _md5(f"{device_key}{timestamp}{device_type}{CHECKSUM_KEY}{SAVY_CHECKSUM}")


class FakeHttp:
    def __init__(self, responses=None):
        self.calls = []
        self._responses = responses or {}

    async def request(self, path, method="POST", json_body=None,
                      response_root_tag=None, **params):
        self.calls.append({
            "path": path, "method": method, "params": dict(params),
            "json_body": json_body, "response_root_tag": response_root_tag,
        })
        xml = self._responses.get(path, '<Error errorMessage="sin stub"/>')
        return PssResponse(root=ET.fromstring(xml), raw=xml)

    def calls_to(self, path):
        return [c for c in self.calls if c["path"] == path]


@pytest.fixture
def fake_tokens_file(monkeypatch, tmp_path):
    path = tmp_path / "tokens.json"
    monkeypatch.setattr(auth_module, "TOKENS_FILE", str(path))
    return path


@pytest.fixture
def fixed_now(monkeypatch):
    monkeypatch.setattr(auth_module, "_utc_now", lambda: FIXED_DT)




def test_create_checksum_longitud_md5():
    checksum = create_checksum(str(uuid4()), FIXED_DT, DEVICE_TYPE_ANDROID)
    assert len(checksum) == 32
    int(checksum, 16)


def test_create_checksum_formula_exacta():
    expected = _checksum_reference("device-key-123", FIXED_TS, DEVICE_TYPE_ANDROID)
    assert create_checksum("device-key-123", FIXED_DT, DEVICE_TYPE_ANDROID) == expected


def test_create_checksum_claves_vacias_rechazadas():
    with pytest.raises(ValueError):
        create_checksum("dk", FIXED_DT, DEVICE_TYPE_ANDROID, checksum_key="")
    with pytest.raises(ValueError):
        create_checksum("dk", FIXED_DT, DEVICE_TYPE_ANDROID, savy_checksum="")




def test_to_pss_timestamp_formato():
    assert _to_pss_timestamp(FIXED_DT) == FIXED_TS


def test_session_token_aleatorio_persistido_y_estable(fake_tokens_file):
    token = asyncio.run(_session_token_for("Mail@Example.com", 42))
    assert token.startswith("sess_42_")
    assert asyncio.run(_session_token_for("  mail@example.com ", 42)) == token
    saved = json.loads(fake_tokens_file.read_text())
    assert saved["mail@example.com"]["session_token"] == token
    derivable = f"sess_42_{uuid5(NAMESPACE_URL, 'pss-client:session:mail@example.com')}"
    assert token != derivable
    assert asyncio.run(_session_token_for("otra@example.com", 43)) != token


def test_tokens_file_permisos_restrictivos(fake_tokens_file):
    asyncio.run(_session_token_for("mail@example.com", 42))
    assert stat.S_IMODE(fake_tokens_file.stat().st_mode) == 0o600


def test_web_device_info_emula_cliente_web():
    info = _web_device_info()
    assert info == {
        "OsVersion": "AD12",
        "OSBuild": "0",
        "DeviceName": "AD123",
        "Locale": "en",
        "ClientBuild": "17180",
        "ClientVersion": "0.999.43",
    }




def test_device_login_raw_construye_checksum_y_params(fixed_now):
    auth = PssAuth()
    auth._http = FakeHttp({
        "UserService/DeviceLogin17":
            '<UserService><UserLogin UserId="1" accessToken="tok"/></UserService>',
    })

    node = asyncio.run(auth._device_login_raw("dk-1", refresh_token="ref-9"))

    call = auth._http.calls_to("UserService/DeviceLogin17")[0]
    assert call["method"] == "POST"
    assert call["response_root_tag"] == "UserService"
    expected = _checksum_reference("dk-1", call["params"]["ClientDateTime"],
                                   DEVICE_TYPE_ANDROID)
    assert call["params"]["Checksum"] == expected
    assert call["params"]["DeviceKey"] == "dk-1"
    assert call["params"]["RefreshToken"] == "ref-9"
    assert call["json_body"]["Checksum"] == expected
    assert call["json_body"]["UserDeviceInfo"] == _web_device_info()
    assert node.attrib["accessToken"] == "tok"


def test_device_login_raw_sin_access_token_lanza_linked_account():
    auth = PssAuth()
    auth._http = FakeHttp({
        "UserService/DeviceLogin17":
            '<UserService><UserLogin errorCode="400" errorMessage="user@example.com"/>'
            "<User/></UserService>",
    })

    with pytest.raises(PssApiError) as excinfo:
        asyncio.run(auth._device_login_raw("dk-1"))
    payload = json.loads(str(excinfo.value))
    assert payload["reason"] == "linked_account"




def test_refresh_access_token_ok():
    auth = PssAuth()
    auth._http = FakeHttp({
        "UserService/DeviceLogin17":
            '<UserService><UserLogin UserId="42" accessToken="token-nuevo"/></UserService>',
    })

    login = asyncio.run(auth.refresh_access_token("dk-1", "ref-1"))

    assert isinstance(login, UserLogin)
    assert login.access_token == "token-nuevo"
    assert login.user_id == 42


def test_refresh_access_token_devuelve_none_si_no_hay_user_id():
    auth = PssAuth()
    auth._http = FakeHttp({
        "UserService/DeviceLogin17":
            '<UserService><UserLogin UserId="0" accessToken="token-huerfano"/></UserService>',
    })

    assert asyncio.run(auth.refresh_access_token("dk-1", "ref-1")) is None




def _fake_http_flujo_completo():
    return FakeHttp({
        "UserService/DeviceLogin17":
            '<UserService><UserLogin UserId="111" accessToken="token-temporal"/></UserService>',
        "UserService/UserEmailPasswordAuthorize4":
            '<UserEmailPasswordAuthorize UserId="42" refreshToken="refresh-xyz" '
            'PreviousLastLoginDate="2026-01-01T00:00:00"/>',
    })


def test_email_password_login_flujo_completo(fake_tokens_file, fixed_now):
    email = "user@example.com"
    auth = PssAuth()
    auth._http = _fake_http_flujo_completo()

    login = asyncio.run(auth.email_password_login(email, "secreto"))

    assert login.user_id == 42
    assert login.access_token == "refresh-xyz"
    assert login.previous_last_login_date == "2026-01-01T00:00:00"

    a4 = auth._http.calls_to("UserService/UserEmailPasswordAuthorize4")[0]
    dk = str(uuid5(NAMESPACE_URL, f"pss-client:{email}"))
    assert a4["params"]["deviceKey"] == dk
    expected = _md5(f"{dk}{email}{a4['params']['clientDateTime']}"
                    f"{a4['params']['accessToken']}{CHECKSUM_KEY}{SAVY_CHECKSUM}")
    assert a4["params"]["checksum"] == expected
    assert a4["params"]["password"] == "secreto"
    assert a4["params"]["isWeb"] == "True"

    saved = json.loads(fake_tokens_file.read_text())
    assert saved[email]["refresh_token"] == "refresh-xyz"
    assert saved[email]["user_id"] == 42


def test_email_password_login_credenciales_incorrectas(fake_tokens_file, fixed_now):
    auth = PssAuth()
    auth._http = FakeHttp({
        "UserService/DeviceLogin17":
            '<UserService><UserLogin UserId="111" accessToken="token-temporal"/></UserService>',
        "UserService/UserEmailPasswordAuthorize4":
            '<UserEmailPasswordAuthorize errorMessage="Email or password is incorrect." '
            'errorCode="401"/>',
    })

    with pytest.raises(PssApiError, match="contrase"):
        asyncio.run(auth.email_password_login("user@example.com", "mal"))
    assert not fake_tokens_file.exists()


def test_refresh_token_rejected_es_subclase_de_pssapierror():
    assert issubclass(RefreshTokenRejected, PssApiError)


def test_device_login_con_refresh_rechazado_lanza_refresh_token_rejected(monkeypatch):
    # PSS rechaza el canje con errorCode 401 y SIN accessToken: es una
    # respuesta autoritativa de que el refreshToken murió, no un fallo de
    # transporte. Debe distinguirse para no borrar credenciales por fallos
    # transitorios (issue #9).
    class _Resp:
        root = ET.fromstring(
            '<UserService><UserLogin errorCode="401" '
            'errorMessage="Refresh token is invalid or expired.">'
            '<User Id="7000" Name="Ada"/></UserLogin></UserService>')

    async def _request(self, path, **kwargs):
        return _Resp()

    monkeypatch.setattr(auth_module.PssHttpClient, "request", _request)
    auth = auth_module.PssAuth()
    with pytest.raises(RefreshTokenRejected):
        asyncio.run(auth._device_login_raw("dk", refresh_token="rt_muerto"))


def test_device_login_con_error_de_red_no_es_refresh_rejected(monkeypatch):
    # Un error de transporte NO debe clasificarse como refresh rechazado.
    async def _request(self, path, **kwargs):
        raise PssApiError("Respuesta no-XML de UserService: nada")

    monkeypatch.setattr(auth_module.PssHttpClient, "request", _request)
    auth = auth_module.PssAuth()
    with pytest.raises(PssApiError) as excinfo:
        asyncio.run(auth._device_login_raw("dk", refresh_token="rt_bueno"))
    assert not isinstance(excinfo.value, RefreshTokenRejected)
