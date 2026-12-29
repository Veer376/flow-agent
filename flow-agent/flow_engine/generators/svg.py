"""Nano Banana 3 layered SVG generation through Flow's "SVG layers" RPC.

Flow does not add an output-format field to batchGenerateImages. It runs a
separate batchexecute RPC (FLOW_GENERATE_SVG_LAYERS) that returns SVG markup
whose raster plates point at layer display names, plus each layer's signed
URL. The Flow web app then inlines every plate as a data: URI to export one
self-contained image/svg+xml file; this module does the same.

Supports text-to-SVG (prompt only) and image-to-SVG (base_media_id), with
optional reference images. Only Nano Banana 3 (beluga) offers it, and Flow
gates it to paid Google AI plans (error code 11 otherwise).
"""

import asyncio
import base64
import logging
import re

log = logging.getLogger("flow_engine.svg")

# Flow web RPC ids (flow.google.com batchexecute, bundle m=wO1vlb), observed 2026-12-16.
GENERATE_SVG_RPC = "NY6MHc"   # FLOW_GENERATE_SVG_LAYERS, request proto _.fz, response _.gz
GET_SVG_RPC = "IeYTke"        # FLOW_GET_LAYERED_SVG, request proto _.m_a, response _.hz
LIST_APPLETS_RPC = "tRARke"   # APPLETS query: response[0] = applet protos (_.vS)
# Operation code in clientContext, same slot layers.py uses (22).
SVG_OPERATION = 22
RECAPTCHA_PLACEHOLDER = "__FLOW_AGENT_RECAPTCHA__"
RECAPTCHA_WEB = 1

# _.nK aspect ratio enum used by the SVG request (field 2).
SVG_ASPECTS = {
    "square": 1,     # 1:1
    "portrait": 2,   # 9:16
    "landscape": 3,  # 16:9
    "3x4": 4,
    "4x3": 5,
    "2x3": 6,
    "3x2": 7,
    "4x5": 8,
    "5x4": 9,
    "ultrawide": 10,  # 21:9
}

# _.dI image input roles.
INPUT_REFERENCE = 1
INPUT_BASE = 2

ERROR_HINTS = {
    "11": "Flow denied SVG layers for this account (PUBLIC_ERROR_MODEL_ACCESS_DENIED): "
          "it needs a paid Google AI plan (Pro or Ultra).",
}


def build_args(prompt: str, project_id: str, aspect: str = "square",
               base_media_id: str | None = None,
               ref_media_ids: list[str] | None = None,
               applet_context: list | None = None) -> list:
    """Build the NY6MHc args array (proto field N -> index N-1)."""
    if aspect not in SVG_ASPECTS:
        raise ValueError(f"Unknown SVG aspect '{aspect}'. Choose from: {', '.join(SVG_ASPECTS)}")
    inputs = []
    if base_media_id:
        inputs.append([base_media_id, None, None, None, INPUT_BASE])
    for mid in ref_media_ids or []:
        inputs.append([mid, None, None, None, INPUT_REFERENCE])
    if len(inputs) > 14:
        raise ValueError("SVG generation takes at most 14 input images (base + references).")
    client_context = [None, SVG_OPERATION, None, None, None, project_id, None, None, None, None,
                      [RECAPTCHA_PLACEHOLDER, RECAPTCHA_WEB]]
    # Field 7 (_.hy): the Flow applet the call comes from. Flow serves SVG
    # layers only to applets (Flow SDK) and answers FLOW_SDK_REQUIRED without it.
    args = [prompt, SVG_ASPECTS[aspect], None, None, None, client_context, applet_context]
    if inputs:
        args += [None, None, None, inputs]
    while args and args[-1] is None:
        args.pop()
    return args


def applet_context(applet_id: str, version: str | None) -> list:
    """_.mt context, oneof field 3 = _.lWb {1: applet id, 3: applet version}."""
    return [None, None, [applet_id, None, version]]


_KINDS = {0: "self", 1: "self", 2: "preseeded", 3: "community"}


def parse_applets(data) -> list[dict]:
    """tRARke response -> [{id, name, kind, version}] (proto field N at index N-1)."""
    rows = data[0] if isinstance(data, list) and data and isinstance(data[0], list) else []
    applets = []
    for row in rows:
        if not isinstance(row, list) or not _str_at(row, 0):
            continue
        kind = row[12] if len(row) > 12 and isinstance(row[12], int) else 0
        applets.append({
            "id": row[0],
            "name": _str_at(row, 2) or _str_at(row, 11),
            "kind": _KINDS.get(kind, "self"),
            "version": _str_at(row, 5),
        })
    return applets


_applet_cache: dict = {}


async def resolve_applet_context(bridge, client_id: str | None = None) -> list:
    """Pick an applet to send SVG requests from.

    FLOW_SVG_APPLET_ID (+ FLOW_SVG_APPLET_VERSION) override; otherwise the
    first of the account's own applets with a version, then a built-in one.
    """
    import os
    env_id = os.environ.get("FLOW_SVG_APPLET_ID")
    if env_id:
        return applet_context(env_id, os.environ.get("FLOW_SVG_APPLET_VERSION"))
    if "ctx" in _applet_cache:
        return _applet_cache["ctx"]
    result = await bridge.flow_rpc(LIST_APPLETS_RPC, [], client_id=client_id, timeout=60)
    if result.get("error") or result.get("data") is None:
        raise ValueError(f"Listing Flow applets failed: {result.get('error') or 'empty response'}")
    applets = [a for a in parse_applets(result["data"]) if a["version"]]
    applets.sort(key=lambda a: {"self": 0, "preseeded": 1, "community": 2}.get(a["kind"], 3))
    if not applets:
        raise ValueError("Flow serves SVG layers only to Flow Tools (applets), and this account has none "
                         "with a published version. Open flow.google.com, add any Tool, then retry, "
                         "or set FLOW_SVG_APPLET_ID / FLOW_SVG_APPLET_VERSION.")
    pick = applets[0]
    log.info("SVG requests will use applet %s (%s, %s)", pick["name"], pick["kind"], pick["id"])
    _applet_cache["ctx"] = applet_context(pick["id"], pick["version"])
    _applet_cache["applet"] = pick
    return _applet_cache["ctx"]


def _str_at(seq, i):
    return seq[i] if isinstance(seq, list) and len(seq) > i and isinstance(seq[i], str) else None


def _parse_layers(raw) -> list[dict]:
    layers = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, list):
            continue
        layers.append({
            "display_name": _str_at(entry, 0),
            "mime": _str_at(entry, 1),
            "url": _str_at(entry, 2),
            "media_id": _str_at(entry, 3),
        })
    return [layer for layer in layers if layer["display_name"] or layer["url"]]


def parse_generate_response(data) -> dict:
    """_.gz: [svgCode, layers, previewUri, ..., mediaId@7, workflowId@8]."""
    if not isinstance(data, list):
        raise ValueError(f"Unexpected SVG response: {str(data)[:200]}")
    return {
        "svg": _str_at(data, 0),
        "layers": _parse_layers(data[1] if len(data) > 1 else None),
        "preview_url": _str_at(data, 2),
        "media_id": _str_at(data, 7),
        "workflow_id": _str_at(data, 8),
    }


def parse_get_response(data) -> dict:
    """_.hz: [mediaId, workflowId, svgCode, layers, previewUri]."""
    if not isinstance(data, list):
        raise ValueError(f"Unexpected SVG fetch response: {str(data)[:200]}")
    return {
        "media_id": _str_at(data, 0),
        "workflow_id": _str_at(data, 1),
        "svg": _str_at(data, 2),
        "layers": _parse_layers(data[3] if len(data) > 3 else None),
        "preview_url": _str_at(data, 4),
    }


def _fetch_bytes(url: str) -> tuple[bytes, str]:
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=60) as resp:
        return resp.read(), resp.headers.get("Content-Type", "")


async def inline_plates(svg: str, layers: list[dict]) -> tuple[str, list[str]]:
    """Replace href="<displayName>" with data: URIs, like Flow's own export.

    Returns (svg, warnings). A plate that fails to download keeps its signed URL.
    """
    warnings = []
    for layer in layers:
        name, url = layer.get("display_name"), layer.get("url")
        if not name or not url:
            continue
        pattern = re.compile(r'((?:xlink:)?href=)(["\'])' + re.escape(name) + r'\2')
        if not pattern.search(svg):
            continue
        try:
            body, ctype = await asyncio.to_thread(_fetch_bytes, url)
            mime = layer.get("mime") or ctype.split(";")[0].strip() or "image/png"
            replacement = f"data:{mime};base64,{base64.b64encode(body).decode('ascii')}"
        except Exception as exc:  # keep the signed URL so the SVG still renders for a while
            warnings.append(f"plate '{name}' not inlined ({exc}); kept its signed URL")
            replacement = url
        svg = pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}{replacement}{m.group(2)}", svg)
    if "xmlns=" not in svg[:500]:
        svg = svg.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
    if "xlink:href" in svg and "xmlns:xlink" not in svg[:800]:
        svg = svg.replace("<svg", '<svg xmlns:xlink="http://www.w3.org/1999/xlink"', 1)
    return svg, warnings


def _rpc_error(result: dict) -> str:
    err = str(result.get("error") or "empty response")
    for code, hint in ERROR_HINTS.items():
        if re.search(rf"\b{code}\b", err):
            return f"{hint} (raw: {err[:200]})"
    return err


async def fetch_svg(bridge, media_id: str, client_id: str | None = None) -> dict:
    context = await resolve_applet_context(bridge, client_id=client_id)
    result = await bridge.flow_rpc(GET_SVG_RPC, [media_id, context], client_id=client_id, timeout=120)
    if result.get("error") or result.get("data") is None:
        raise ValueError(f"Fetching layered SVG failed: {_rpc_error(result)}")
    return parse_get_response(result["data"])


async def generate_svg(bridge, prompt: str, project_id: str, aspect: str = "square",
                       base_media_id: str | None = None,
                       ref_media_ids: list[str] | None = None,
                       inline: bool = True) -> dict:
    """Generate a layered SVG. Returns {svg, layers, preview_url, media_id, workflow_id, warnings}.

    Generation composes several layers and can take a few minutes.
    """
    context = await resolve_applet_context(bridge)
    result = await bridge.flow_rpc(
        GENERATE_SVG_RPC,
        build_args(prompt, project_id, aspect, base_media_id, ref_media_ids, context),
        captcha_action="IMAGE_GENERATION",
        timeout=420,
    )
    if result.get("error") or result.get("data") is None:
        raise ValueError(f"SVG generation failed: {_rpc_error(result)}")
    out = parse_generate_response(result["data"])
    client_id = result.get("_client_id")

    # Some responses may carry only the media id; read the stored SVG back.
    if not out["svg"] and out["media_id"]:
        for attempt in range(6):
            fetched = await fetch_svg(bridge, out["media_id"], client_id=client_id)
            if fetched["svg"]:
                out.update({k: v for k, v in fetched.items() if v})
                break
            await asyncio.sleep(10 * (attempt + 1))
    if not out["svg"]:
        raise ValueError(f"SVG generation returned no SVG markup: {str(result['data'])[:300]}")

    out["warnings"] = []
    if inline and out["layers"]:
        out["svg"], out["warnings"] = await inline_plates(out["svg"], out["layers"])
    log.info("Generated layered SVG %s (%d layers, %d chars)",
             (out["media_id"] or "?")[:8], len(out["layers"]), len(out["svg"]))
    return out
