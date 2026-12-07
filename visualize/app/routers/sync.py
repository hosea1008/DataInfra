from contextlib import contextmanager
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, SecretStr

router = APIRouter(prefix="/api/sync", tags=["sync"])


class SyncCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ak: SecretStr = SecretStr("")
    sk: SecretStr = SecretStr("")
    proxy_url: str | None = None
    proxy_username: SecretStr = SecretStr("")
    proxy_password: SecretStr = SecretStr("")


class StartSync(SyncCredentials):
    action: Literal["backup", "restore"]
    confirmed: bool = False


@router.get("/status")
def status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return request.app.state.sync_jobs.status()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(503, detail=str(exc)) from exc


@contextmanager
def checked_request(request):
    origin = request.headers.get("origin")
    if (
        origin
        and urlsplit(origin).netloc != request.headers.get("host")
        or request.headers.get("sec-fetch-site") == "cross-site"
    ):
        raise HTTPException(403, detail="请从当前面板发起操作")
    try:
        yield request.app.state.sync_jobs
    except BlockingIOError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(503, detail=str(exc)) from exc


@router.post("/diagnose")
def diagnose(request: Request, body: SyncCredentials, response: Response):
    response.headers["Cache-Control"] = "no-store"
    with checked_request(request) as jobs:
        return jobs.diagnose(
            body.ak.get_secret_value(),
            body.sk.get_secret_value(),
            body.proxy_url,
            body.proxy_username.get_secret_value(),
            body.proxy_password.get_secret_value(),
        )


@router.post("/start", status_code=202)
def start(request: Request, body: StartSync):
    with checked_request(request) as jobs:
        jobs.start(
            body.action,
            body.ak.get_secret_value(),
            body.sk.get_secret_value(),
            body.confirmed,
            body.proxy_url,
            body.proxy_username.get_secret_value(),
            body.proxy_password.get_secret_value(),
        )
    return {"accepted": True}
