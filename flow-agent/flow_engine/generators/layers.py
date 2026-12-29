"""Nano Banana 3 layer decomposition through Flow's "Image Extract" RPC.

Splits one Flow image (by media id) into full-canvas transparent PNG layers
that stay registered to the original: a repainted background plus separated
objects. Each layer is a new Flow media item whose signed URL is resolved
through the extension.
"""

import logging
import uuid

log = logging.getLogger("flow_engine.layers")

# Flow web RPC ids (flow.google.com batchexecute), observed 2026-12-09.
DECOMPOSE_RPC = "b7qELb"
# Operation code Flow sends for layer decomposition (FLOW_DECOMPOSE_IMAGE_LAYERS).
DECOMPOSE_OPERATION = 22
RECAPTCHA_PLACEHOLDER = "__FLOW_AGENT_RECAPTCHA__"
RECAPTCHA_WEB = 1


def _build_args(media_id: str, project_id: str) -> list:
    return [
        media_id,
        None,
        [None, DECOMPOSE_OPERATION, None, None, None, project_id, None, None, None, None,
         [RECAPTCHA_PLACEHOLDER, RECAPTCHA_WEB]],
        None,
        str(uuid.uuid4()).upper(),
    ]


def _parse_layers(data) -> list[dict]:
    """Extract [{media_id, width, height, mime}] from the RPC payload."""
    layers = []
    entries = data[0] if isinstance(data, list) and data and isinstance(data[0], list) else []
    for entry in entries:
        if not isinstance(entry, list) or not entry or not isinstance(entry[0], str):
            continue
        layer = {"media_id": entry[0], "width": None, "height": None, "mime": None}
        meta = entry[6] if len(entry) > 6 and isinstance(entry[6], list) else None
        if meta:
            if isinstance(meta[0], list) and len(meta[0]) > 18 and isinstance(meta[0][18], str):
                layer["mime"] = meta[0][18]
            if len(meta) > 2 and isinstance(meta[2], list) and len(meta[2]) == 2:
                layer["width"], layer["height"] = meta[2]
        layers.append(layer)
    return layers


async def decompose_layers(bridge, media_id: str, project_id: str) -> list[dict]:
    """Split a Flow image into layers. Returns [{media_id, url, width, height, mime}].

    Layer order is the order Flow returns (it is not guaranteed to be z-order);
    callers that composite should sort by coverage or inspect the PNGs.
    """
    result = await bridge.flow_rpc(
        DECOMPOSE_RPC,
        _build_args(media_id, project_id),
        captcha_action="IMAGE_GENERATION",
    )
    if result.get("error") or result.get("data") is None:
        raise ValueError(f"Layer decomposition failed: {result.get('error') or 'empty response'}")
    layers = _parse_layers(result["data"])
    if not layers:
        raise ValueError("Layer decomposition returned no layers")
    client_id = result.get("_client_id")
    for layer in layers:
        layer["url"] = await bridge.request_media_url(layer["media_id"], client_id=client_id, kind="image")
    log.info("Decomposed %s into %d layers", media_id[:8], len(layers))
    return layers
