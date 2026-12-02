from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from controllers import person_controller
from dependencies import get_sessions
from routes._request_json import json_body
from services.dataset_session import DatasetSessionManager

router = APIRouter()


@router.get("/persons")
async def get_persons(request: Request, sessions: DatasetSessionManager = Depends(get_sessions)):
    return await person_controller.get_persons(sessions, dict(request.query_params))


@router.post("/persons/label")
async def label_person(request: Request, sessions: DatasetSessionManager = Depends(get_sessions)):
    data = await json_body(request)
    return await person_controller.label_person(sessions, data)
