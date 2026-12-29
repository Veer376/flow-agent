"""Flow Engine — Video upload via GCS resumable upload.

Uploads a video file to Google Flow using the tRPC session URL
and curl for the binary PUT.
"""

import asyncio
import json
import logging
import os
import subprocess
import uuid

from .bridge import ExtensionBridge
from .config import DEFAULT_PROJECT
from flow_server.media_history import get_revalidated_upload_id, record_uploaded_media
from flow_server.media_types import sniff_media_type


log = logging.getLogger("flow_engine.upload")

DEFAULT_PROJECT_ID = DEFAULT_PROJECT


async def upload_video(
    video_path: str,
    project_id: str = DEFAULT_PROJECT_ID,
    bridge: ExtensionBridge = None,
    *,
    force_upload: bool = False,
) -> dict:
    """Upload a video file to Google Flow.

    If bridge is provided, uses it (caller manages lifecycle).
    Otherwise creates and closes its own bridge.

    Returns dict with mediaId, media, workflow on success.
    """
    video_path = os.path.abspath(video_path)
    if not os.path.isfile(video_path):
        raise FileNotFoundError(f"Video not found: {video_path}")

    video_size = os.path.getsize(video_path)
    mime_type = sniff_media_type(video_path)
    if not mime_type.startswith("video/"):
        raise ValueError(
            f"Expected a video file, but {os.path.basename(video_path)} contains {mime_type}."
        )
    log.info("Video: %s (%d bytes, %.1fMB)",
             os.path.basename(video_path), video_size, video_size / 1024 / 1024)

    # Manage bridge lifecycle
    own_bridge = bridge is None
    if own_bridge:
        bridge = ExtensionBridge()
        await bridge.start()
        if not await bridge.wait_for_extension(timeout=30):
            await bridge.close()
            raise ConnectionError("Extension did not connect")
        await asyncio.sleep(2)

    if not force_upload:
        try:
            cached_media_id = await get_revalidated_upload_id(
                video_path, bridge, project_id=project_id
            )
        except Exception:
            if own_bridge:
                await bridge.close()
            raise
        if cached_media_id:
            if own_bridge:
                await bridge.close()
            return {"mediaId": cached_media_id, "cached": True}

    # Flow's web app uploads videos with a Scotty resumable upload to
    # /upload/v1/flow/upload/video/{projectId} on flow.google.com (seen in
    # Flow's bundle 2026-12-12). The extension runs it inside the Flow tab so
    # the session cookies apply. The old labs.google upload-video + bearer
    # flow was retired with the move to cookie auth.
    import base64
    with open(video_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
    log.info("Uploading video through the Flow tab (%d bytes)...", video_size)
    try:
        result = await bridge.page_upload_video(
            project_id, b64, mime_type, os.path.basename(video_path))
    finally:
        if own_bridge:
            await bridge.close()

    data = result.get("data")
    media_id = None
    if isinstance(data, dict):
        media_id = data.get("mediaId") or data.get("media_id")
        media = data.get("media")
        if not media_id and isinstance(media, dict):
            media_id = media.get("name") or media.get("mediaId")
    if result.get("error") or not media_id:
        raise RuntimeError("Video upload failed. Verify the selected project and your access in Flow.")
    data = {"mediaId": media_id, "raw": data}

    if media_id:
        log.info("SUCCESS! media_id = %s", media_id)
        record_uploaded_media(
            video_path,
            media_id,
            project_id=project_id,
            mime_type=mime_type,
        )
    else:
        log.warning("Upload succeeded but no media_id found")
        log.info("Response: %s", json.dumps(data, indent=2)[:1000])

    return data
