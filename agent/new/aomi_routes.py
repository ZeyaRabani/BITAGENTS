"""Developer OAuth + Aomi wallet sync routes for the marketplace API."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field

from aomi_config import DEVELOPER_WALLET, is_developer_wallet
from aomi_oauth import finish_device_login, oauth_status, start_device_login
from aomi_store import ensure_aomi_schema
from aomi_wallets import developer_oauth_ready, ensure_binding, sync_provision


class DevicePollRequest(BaseModel):
    login_id: str = Field(min_length=8)


def attach_aomi_routes(app: Any, require_wallet_session: Any) -> None:
    """Mount Aomi routes onto the main FastAPI app with shared wallet auth."""

    @app.get("/aomi/status")
    def aomi_status(wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
        return {
            "wallet": wallet,
            "is_developer": is_developer_wallet(wallet),
            "developer_wallet_set": bool(DEVELOPER_WALLET),
            "developer_oauth_ready": developer_oauth_ready(),
            "oauth": oauth_status(DEVELOPER_WALLET) if DEVELOPER_WALLET else None,
        }

    @app.post("/aomi/device/start")
    def aomi_device_start(wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
        if not is_developer_wallet(wallet):
            raise HTTPException(403, "Only DEVELOPER_WALLET may Link Aomi device OAuth.")
        try:
            ensure_aomi_schema()
            return start_device_login(wallet)
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post("/aomi/device/finish")
    def aomi_device_finish(
        body: DevicePollRequest,
        wallet: str = Depends(require_wallet_session),
    ) -> dict[str, Any]:
        if not is_developer_wallet(wallet):
            raise HTTPException(403, "Only DEVELOPER_WALLET may finish device OAuth.")
        result = finish_device_login(body.login_id.strip())
        if result.get("error"):
            raise HTTPException(400, str(result["error"]))
        return result

    @app.post("/aomi/sync")
    def aomi_sync(wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
        _ = wallet
        return sync_provision()

    @app.post("/aomi/agents/{agent_id}/ensure")
    def aomi_ensure(agent_id: str, wallet: str = Depends(require_wallet_session)) -> dict[str, Any]:
        try:
            result = ensure_binding(wallet, agent_id)
        except Exception as exc:
            raise HTTPException(400, f"Ensure failed: {exc}") from exc
        if result.get("error") and not result.get("binding"):
            raise HTTPException(400, str(result["error"]))
        return result
