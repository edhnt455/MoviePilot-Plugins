"""Run directly with fastapi and httpx installed."""

import sys
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from test_plugin import plugin


def require_admin(role: str = Header("")):
    if role != "admin":
        raise HTTPException(status_code=403)


if __name__ == "__main__":
    instance = plugin.VarietyLink()
    auth = SimpleNamespace(get_current_active_superuser=require_admin)
    with patch.dict(sys.modules, {"app.api.dependencies.auth": auth}):
        route = instance.get_api()[0]
    assert route.pop("auth") == "bear"
    route["path"] = "/plugin/VarietyLink" + route["path"]
    app = FastAPI()
    app.router.add_api_route(**route)
    request = {"action": "refresh", "token": ""}
    with TestClient(app) as client:
        assert client.post(route["path"], json=request).status_code == 403
        client.headers["role"] = "admin"
        assert client.post(route["path"], json=request).status_code == 409
        assert (
            client.post(route["path"], json={**request, "path": "/other"}).status_code
            == 400
        )
        from threading import Event, Lock

        instance._stop = Event()
        instance._scan_lock = Lock()
        with (
            patch.object(instance, "get_state", return_value=True),
            patch.object(instance, "_scan") as scan,
        ):
            assert client.post(route["path"], json=request).status_code == 200
            scan.assert_called_once_with(set())
            assert (
                client.post(
                    route["path"], json={"action": "merge", "token": "invalid"}
                ).status_code
                == 409
            )
    print("管理接口权限依赖、状态校验、路径拒绝及重查通过")
