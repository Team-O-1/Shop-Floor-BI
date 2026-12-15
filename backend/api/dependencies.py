from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request

from backend.runtime import Runtime, Session

SessionHeader = Annotated[str, Header(alias="X-Session-Token", min_length=32, max_length=32)]


def require_session(request: Request, x_session_token: SessionHeader) -> Session:
    runtime: Runtime = request.app.state.runtime
    session = runtime.find_session(x_session_token)
    if session is None:
        raise HTTPException(401, "Откройте новую демосессию.")
    return session


ActiveSession = Annotated[Session, Depends(require_session)]
