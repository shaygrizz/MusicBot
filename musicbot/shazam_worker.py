"""Запускается отдельным процессом в окружении Python 3.12 (.venv312), где есть готовая сборка ShazamIO.
Использование: python shazam_worker.py <путь к wav>. Печатает одну строку JSON."""

import asyncio
import json
import sys
from urllib.request import getproxies, proxy_bypass

from aiohttp import ClientError


async def identify(shazam, path: str, proxy: str | None, retry: bool):
    kwargs = {"proxy": proxy} if proxy else {}
    modern = getattr(shazam, "recognize", None)
    if not modern:
        return await shazam.recognize_song(path, **kwargs)
    result = await modern(path, **kwargs)
    # Старый генератор отпечатка на части коротких записей находит трек, пропущенный новым.
    alternate = getattr(shazam, "recognize_song", None)
    if (
        retry
        and alternate
        and isinstance(result, dict)
        and not any(result.get(key) for key in ("track", "error", "errors"))
    ):
        return await alternate(path, **kwargs)
    return result


async def main(path: str) -> None:
    from shazamio import Shazam
    from shazamio.exceptions import FailedDecodeJson

    shazam = Shazam()
    # aiohttp игнорирует системный HTTPS_PROXY по умолчанию.
    proxy = None if proxy_bypass("amp.shazam.com") else getproxies().get("https")
    try:
        result = await identify(shazam, path, proxy, "--alternate" in sys.argv)
    except (ClientError, TimeoutError, FailedDecodeJson, json.JSONDecodeError) as e:
        print(json.dumps({"error": type(e).__name__}))
        return
    if not isinstance(result, dict) or result.get("error") or result.get("errors"):
        print(json.dumps({"error": "Shazam API error"}))
        return
    track = (result or {}).get("track") or {}
    print(
        json.dumps(
            {
                "title": track.get("title"),
                "artist": track.get("subtitle"),
                "cover": (track.get("images") or {}).get("coverart", ""),
                "url": track.get("url", ""),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
