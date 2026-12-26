"""Serve the 16 Mic Array V0.4 Web UI, video and acoustic maps on one origin."""

import argparse
from pathlib import Path

from aiohttp import web

from server import Service, favicon
from video import Video

HERE = Path(__file__).resolve().parent


async def assets(req):
    name = req.match_info.get("name", "index.html")
    if name not in (
        "index.html",
        "i18n.js",
        "app.js",
        "app.css",
        "fusion.js",
        "fusion.css",
    ):
        raise web.HTTPNotFound()
    return web.FileResponse(
        HERE / "web" / name,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; connect-src 'self' ws:; media-src 'self' blob:; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'",
        },
    )


def application():
    app = web.Application()
    app.router.add_get("/ws", Service().socket)
    app.router.add_get("/video", Video().socket)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_get("/", assets)
    app.router.add_get("/{name}", assets)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8093)
    args = parser.parse_args()
    web.run_app(
        application(),
        host=args.host,
        port=args.port,
        access_log=None,
        shutdown_timeout=3,
    )
