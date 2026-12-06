#!/usr/bin/env python3
"""Build a merged public IPTV playlist and XMLTV guide."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError
import gzip
import json
import re
import time
import xml.etree.ElementTree as ET

OUT = Path("docs")
PLAYLIST_SOURCES = [
    ("iptv-org RU", "https://iptv-org.github.io/iptv/countries/ru.m3u"),
]
EPG_SOURCES = [
    "https://iptv-epg.org/files/epg-ru.xml.gz",
    "https://iptv-org.github.io/epg/guides/ru/tv.yandex.ru.epg.xml",
]
USER_AGENT = "TV-SMART-LAB-FREE-TV/1.0 (+https://github.com/lysenko794-ai/tv-smart-lab-free-tv)"
TIMEOUT = 20
MAX_EPG_BYTES = 40 * 1024 * 1024


def fetch(url, timeout=TIMEOUT, limit=None):
    req = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=timeout) as response:
        data = response.read(limit + 1 if limit else -1)
        if limit and len(data) > limit:
            raise ValueError(f"Response exceeds {limit} bytes")
        return data


def parse_m3u(text, source_name):
    lines = [line.strip() for line in text.replace("\r", "").split("\n")]
    entries, pending = [], None
    for line in lines:
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            pending = line
        elif not line.startswith("#") and line.startswith(("http://", "https://")):
            if pending:
                entries.append({"info": pending, "url": line, "source": source_name})
            pending = None
    return entries


def is_reachable(entry):
    # A small ranged GET is more informative than HEAD for many HLS servers.
    req = Request(entry["url"], headers={
        "User-Agent": USER_AGENT,
        "Range": "bytes=0-1023",
    })
    try:
        with urlopen(req, timeout=12) as response:
            return response.status in (200, 206)
    except HTTPError as exc:
        return exc.code in (200, 206)
    except (URLError, TimeoutError, ValueError):
        return False


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc)
    all_entries, source_report, warnings = [], [], []

    for source_name, url in PLAYLIST_SOURCES:
        try:
            raw = fetch(url).decode("utf-8-sig", errors="replace")
            entries = parse_m3u(raw, source_name)
            all_entries.extend(entries)
            source_report.append({"name": source_name, "url": url, "entries": len(entries), "ok": True})
        except Exception as exc:
            warnings.append(f"Playlist source failed ({source_name}): {exc}")
            source_report.append({"name": source_name, "url": url, "entries": 0, "ok": False})

    # Deduplicate by stream URL while preserving the first source's metadata.
    unique, seen = [], set()
    for item in all_entries:
        if item["url"] not in seen:
            seen.add(item["url"])
            unique.append(item)

    checked = []
    with ThreadPoolExecutor(max_workers=24) as pool:
        futures = {pool.submit(is_reachable, item): item for item in unique}
        for future in as_completed(futures):
            item = futures[future]
            try:
                if future.result():
                    checked.append(item)
            except Exception:
                pass
    # Restore source order after concurrent checks.
    checked_urls = {item["url"] for item in checked}
    checked = [item for item in unique if item["url"] in checked_urls]

    m3u_lines = ['#EXTM3U url-tvg="https://lysenko794-ai.github.io/tv-smart-lab-free-tv/epg.xml"']
    for item in checked:
        m3u_lines.extend([item["info"], item["url"]])
    (OUT / "tv-smart-lab.m3u").write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")

    # Select the valid EPG with the best exact tvg-id coverage.
    playlist_ids = set()
    for item in checked:
        match = re.search(r'tvg-id="([^"]+)"', item["info"], re.IGNORECASE)
        if match and match.group(1).strip():
            playlist_ids.add(match.group(1).strip())

    epg_ok, epg_bytes, epg_url = False, 0, None
    epg_channel_count, epg_program_count = 0, 0
    epg_match_count, epg_coverage = 0, 0.0
    best_epg = None
    for url in EPG_SOURCES:
        try:
            downloaded = fetch(url, limit=MAX_EPG_BYTES)
            data = gzip.decompress(downloaded) if downloaded[:2] == bytes((31, 139)) else downloaded
            if len(data) > 200 * 1024 * 1024:
                raise ValueError("Decompressed EPG exceeds 200 MiB safety limit")
            root = ET.fromstring(data)
            channel_ids = {
                node.attrib.get("id", "").strip()
                for node in root.findall("channel")
                if node.attrib.get("id", "").strip()
            }
            program_count = len(root.findall("programme"))
            matches = len(playlist_ids.intersection(channel_ids))
            coverage = round(matches / len(playlist_ids) * 100, 1) if playlist_ids else 0.0
            candidate = (matches, program_count, data, url, len(channel_ids), coverage)
            if best_epg is None or candidate[:2] > best_epg[:2]:
                best_epg = candidate
        except Exception as exc:
            warnings.append(f"EPG source failed ({url}): {exc}")

    if best_epg is not None:
        epg_match_count, epg_program_count, data, epg_url, epg_channel_count, epg_coverage = best_epg
        (OUT / "epg.xml").write_bytes(data)
        epg_ok, epg_bytes = True, len(data)
        if epg_match_count == 0:
            warnings.append("EPG loaded, but no exact tvg-id matches were found.")
    else:
        empty = b'<?xml version="1.0" encoding="UTF-8"?>\n<tv></tv>\n'
        (OUT / "epg.xml").write_bytes(empty)

    finished = datetime.now(timezone.utc)
    status = {
        "project": "TV SMART LAB FREE TV",
        "updated_at": finished.isoformat(),
        "duration_seconds": round((finished - started).total_seconds(), 2),
        "playlist_sources": source_report,
        "playlist": {
            "source_entries": len(all_entries),
            "unique_entries": len(unique),
            "reachable_entries": len(checked),
            "url": "tv-smart-lab.m3u",
        },
        "epg": {
            "ok": epg_ok,
            "bytes": epg_bytes,
            "source": epg_url,
            "channels": epg_channel_count,
            "programmes": epg_program_count,
            "playlist_ids": len(playlist_ids),
            "matched_channels": epg_match_count,
            "coverage_percent": epg_coverage,
            "url": "epg.xml",
        },
        "warnings": warnings,
        "notice": "HTTP reachability is not a guarantee of playback or redistribution rights.",
    }
    (OUT / "status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    html = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TV SMART LAB FREE TV</title>
<style>
:root{color-scheme:dark}body{margin:0;background:#101827;color:#edf2f7;font:16px system-ui,sans-serif}
main{max-width:760px;margin:8vh auto;padding:24px}h1{font-size:clamp(28px,6vw,44px);margin-bottom:8px}
p{color:#bac7d8;line-height:1.6}.links{display:grid;gap:12px;margin:28px 0}
a{display:block;padding:18px;border:1px solid #34445d;border-radius:14px;color:#8bd5ff;text-decoration:none;background:#18263a}
small{color:#9eacc0}.notice{border-left:3px solid #e4b65b;padding-left:14px}
</style></head><body><main>
<h1>TV SMART LAB FREE TV</h1><p>Открытый каталог IPTV с автоматической сборкой плейлиста и телепрограммы.</p>
<div class="links"><a href="./tv-smart-lab.m3u">Скачать единый M3U-плейлист</a>
<a href="./epg.xml">Открыть XMLTV EPG</a><a href="./status.json">Статус последнего обновления</a></div>
<section><h2>Последняя сборка</h2>
<p>Каналов в итоговом плейлисте: <b>{len(checked)}</b>. Успешная HTTP-проверка: <b>{len(checked)}</b>.</p>
<p>EPG: <b>{epg_program_count}</b> передач, каналов в справочнике: <b>{epg_channel_count}</b>, совпадений по tvg-id: <b>{epg_match_count} из {len(playlist_ids)}</b> ({epg_coverage}%).</p></section>
<p class="notice">Публичная доступность потока не подтверждает право на его ретрансляцию. Проверка URL — техническая и не гарантирует воспроизведение в вашем регионе или на конкретном устройстве. Условия использования EPG необходимо проверять у поставщика данных.</p>
<small>Обновление запускается GitHub Actions примерно каждые 6 часов. Подробная статистика: <a href="./status.json">status.json</a>.</small>
</main></body></html>"""
    html = html.replace("{len(checked)}", str(len(checked)), 1)
    html = html.replace("{len(checked)}", str(len(checked)), 1)
    html = html.replace("{epg_program_count}", str(epg_program_count))
    html = html.replace("{epg_channel_count}", str(epg_channel_count))
    html = html.replace("{epg_match_count}", str(epg_match_count))
    html = html.replace("{len(playlist_ids)}", str(len(playlist_ids)))
    html = html.replace("{epg_coverage}", str(epg_coverage))
    (OUT / "index.html").write_text(html, encoding="utf-8")
    print(json.dumps(status, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
