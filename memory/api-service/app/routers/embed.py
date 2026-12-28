"""
/embed  — proxy embedding requests to the AI VM.
"""

import httpx
from fastapi import APIRouter, HTTPException

from app.config import get_settings
from app.http_client import get_http_client
from app.routers.memory import parse_embeddings
from app.schemas import EmbedRequest, EmbedResponse

router = APIRouter(prefix="/embed", tags=["embed"])
settings = get_settings()


@router.post("", response_model=EmbedResponse)
async def embed(request: EmbedRequest) -> EmbedResponse:
    """Generate a float32 embedding vector from the AI VM embedding model."""
    url, payload = settings.embed_request(request.text)

    client = get_http_client()
    try:
        resp = await client.post(url, json=payload, timeout=30)
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Embed model returned {exc.response.status_code}: {exc.response.text}",
        )
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Cannot reach AI VM: {exc}")

    try:
        parsed = parse_embeddings(resp.json())
    except (ValueError, AttributeError, TypeError):  # not JSON, or items of another shape
        parsed = []
    if len(parsed) != 1 or not parsed[0]:
        raise HTTPException(status_code=502, detail="No vector in the embed model's response")
    return EmbedResponse(vector=parsed[0], dim=len(parsed[0]))
