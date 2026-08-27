"""Vercel entry point.

Vercel's Python runtime imports `app` from this module and serves it as an ASGI
application. Everything ReqPilot needs at runtime is import-safe without the
speech stack: `src.server` imports numpy and sherpa-onnx lazily, so a
deployment with neither still starts and simply advertises browser capture.

Session storage follows the same rule. With `KV_REST_API_URL` and
`KV_REST_API_TOKEN` set — what linking a Vercel KV / Upstash store provides —
sessions persist. Without them the app still runs on the instance's temporary
directory and says plainly, in the UI and in /api/config/status, that history
will not survive.
"""
from src.server import app

__all__ = ["app"]
