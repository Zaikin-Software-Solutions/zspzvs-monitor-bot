"""Месячная квота внешнего трафика Selectel (3 TiB на аккаунт, вход + выход).

Источник правды: API Selectel (статический ключ из профиля, заголовок X-Token).
  GET https://api.selectel.ru/vpc/resell/v2/traffic
      -> traffic.domain.{used,prepaid,paid}.value в байтах за текущий месяц.
         prepaid = бесплатный лимит (3072 GiB), paid = уже платный объём.
  GET https://api.selectel.ru/vpc/resell/v2/traffic/report?start_date&end_date
      -> CSV по часам и серверам (External_Inbound/Outbound_traffic_MiB).
Трафик внутри Selectel и отфильтрованный DDoS Selectel сам не считает, поэтому
цифра совпадает с панелью «Потребление платформы → Внешний трафик».

Фолбэк, если API недоступен: сумма rx+tx нод TRAFFIC_QUOTA_NODES из Prometheus
(remnawave_node_network_*_bytes_total). Она завышена (релей msk↔spb внутри
Selectel посчитан), в сообщении помечается как оценка.

Единицы — GiB, как у Selectel (лимит 3 TiB = 3072 GiB). Уведомление в DM админу
на отметке TRAFFIC_QUOTA_WARN_GB и дальше на каждые TRAFFIC_QUOTA_STEP_GB.
Последняя отправленная ступень хранится в settings (traffic_quota:YYYY-MM):
рестарт бота не дублирует алерты, новый месяц начинает счёт заново. Если
пропущено несколько ступеней — уходит одно сообщение с текущим значением.
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import logging
import os
from collections import defaultdict
from zoneinfo import ZoneInfo

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from ..config import settings
from ..db import Database
from ._prom import prom_query

log = logging.getLogger("check.traffic_quota")

GIB = 1024**3
TZ = ZoneInfo("Europe/Moscow")
SEL_API = "https://api.selectel.ru/vpc/resell/v2"


def _cfg() -> dict:
    return {
        "token": os.environ.get("SELECTEL_API_TOKEN", "").strip(),
        "nodes": [n.strip() for n in os.environ.get("TRAFFIC_QUOTA_NODES", "msk,spb").split(",") if n.strip()],
        "limit": float(os.environ.get("TRAFFIC_QUOTA_LIMIT_GB", "3072")),
        "warn": float(os.environ.get("TRAFFIC_QUOTA_WARN_GB", "2560")),
        "step": float(os.environ.get("TRAFFIC_QUOTA_STEP_GB", "100")),
        "interval": int(os.environ.get("TRAFFIC_QUOTA_INTERVAL", "600")),
    }


def _fmt(v: float) -> str:
    return f"{v:,.0f}".replace(",", " ")


# ---------- Selectel API ----------

async def _selectel(token: str, month_start: dt.date, today: dt.date):
    """-> (used_gib, paid_gib, limit_gib|None, {server: gib}) или None."""
    h = {"X-Token": token}
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.get(f"{SEL_API}/traffic", headers=h)
            r.raise_for_status()
            d = r.json()["traffic"]["domain"]
            # На стыке месяцев API ещё какое-то время отдаёт период прошлого месяца
            # (used.start = 2026-11-01). Такие данные к текущему месяцу не относятся.
            period = str(d["used"].get("start") or "")[:7]
            if period and period != month_start.strftime("%Y-%m"):
                log.info("traffic_quota: API ещё отдаёт период %s, жду нового месяца", period)
                return "stale"
            used = float(d["used"]["value"]) / GIB
            paid = float(d.get("paid", {}).get("value") or 0) / GIB
            prepaid = d.get("prepaid", {}).get("value")
            limit = float(prepaid) / GIB if prepaid else None

            per: dict[str, float] = defaultdict(float)
            try:
                rr = await c.get(
                    f"{SEL_API}/traffic/report",
                    headers=h,
                    params={"start_date": month_start.isoformat(), "end_date": today.isoformat()},
                )
                rr.raise_for_status()
                for row in csv.DictReader(io.StringIO(rr.text)):
                    name = row.get("Object_name") or row.get("Object_IP_Address") or "?"
                    mib = float(row.get("External_Inbound_traffic_MiB") or 0) + float(
                        row.get("External_Outbound_traffic_MiB") or 0
                    )
                    per[name] += mib / 1024
            except Exception as e:
                log.warning("traffic_quota: report failed: %s", e)
    except Exception as e:
        log.warning("traffic_quota: Selectel API failed: %s", e)
        return None
    return used, paid, limit, dict(per)


# ---------- Prometheus fallback ----------

async def _node_uuids(names: list[str]) -> dict[str, str]:
    url = f"{settings.remnawave_base_url.rstrip('/')}/api/nodes"
    headers = {"Authorization": f"Bearer {settings.remnawave_api_token}"} if settings.remnawave_api_token else {}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(url, headers=headers)
            r.raise_for_status()
            nodes = r.json().get("response", [])
    except Exception as e:
        log.warning("traffic_quota: /api/nodes failed: %s", e)
        return {}
    by_name = {n.get("name"): n.get("uuid") for n in nodes}
    return {n: by_name[n] for n in names if by_name.get(n)}


async def _prometheus(names: list[str], window_s: int) -> dict[str, float]:
    per: dict[str, float] = {}
    for name, uuid in (await _node_uuids(names)).items():
        total = 0.0
        for d in ("rx", "tx"):
            res = await prom_query(
                f'sum(increase(remnawave_node_network_{d}_bytes_total{{node_uuid="{uuid}"}}[{window_s}s]))'
            )
            if not res:
                break
            total += float(res[0]["value"][1])
        else:
            per[name] = total / GIB
    return per


# ---------- reset notice ----------

async def _notify_reset(bot: Bot, db: Database, start: dt.datetime, limit: float) -> None:
    """Раз в месяц (1-го числа, МСК) сообщает, что квота Selectel обнулилась.

    Маркер traffic_quota_reset_last хранит месяц, о котором уже знаем. Первый запуск
    (маркера нет) только фиксирует текущий месяц без сообщения, чтобы деплой в середине
    месяца не давал ложного «сброса». Если отправка не удалась, маркер не двигается
    и следующий тик повторит попытку.
    """
    cur = f"{start:%Y-%m}"
    last = await db.get_setting("traffic_quota_reset_last", "")
    if last == cur:
        return
    if last == "":
        await db.set_setting("traffic_quota_reset_last", cur)
        return

    lines = [f"🟢 <b>Трафик Selectel: лимит сброшен</b>",
             f"Новый месяц ({start:%m.%Y}): счётчик внешнего трафика обнулён, "
             f"снова доступно <b>{_fmt(limit)} ГБ</b> бесплатно."]
    prev_raw = await db.get_setting(f"traffic_quota_last:{last}", "")
    if prev_raw:
        try:
            used_s, paid_s = prev_raw.split("|")
            used, paid = float(used_s), float(paid_s)
            tail = f"За {last}: <b>{_fmt(used)} ГБ</b>"
            tail += f", платно {_fmt(paid)} ГБ" if paid > 0 else ", в рамках лимита"
            lines.append(tail)
        except ValueError:
            pass
    lines.append(f"Алерты возобновятся с {_fmt(_cfg()['warn'])} ГБ.")

    try:
        await bot.send_message(settings.admin_tg_id, "\n".join(lines))
    except TelegramAPIError as e:
        log.warning("traffic_quota reset notice failed: %s", e)
        return
    await db.set_setting("traffic_quota_reset_last", cur)


# ---------- check ----------

async def check_traffic_quota(bot: Bot, db: Database) -> None:
    cfg = _cfg()
    now = dt.datetime.now(TZ)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    limit, warn, step = cfg["limit"], cfg["warn"], cfg["step"]

    source = "Selectel API"
    paid = None
    sel = await _selectel(cfg["token"], start.date(), now.date()) if cfg["token"] else None
    if sel == "stale":
        return  # счётчик Selectel ещё не перешёл на новый месяц: ни сброса, ни алертов
    await _notify_reset(bot, db, start, limit)
    if sel:
        used, paid, api_limit, per = sel
        if api_limit:
            limit = api_limit
    else:
        per = await _prometheus(cfg["nodes"], max(int((now - start).total_seconds()), 60))
        if not per:
            return
        used = sum(per.values())
        source = "Prometheus, оценка с запасом"

    log.info("traffic_quota[%s]: used=%.1f GiB paid=%s per=%s", source, used, paid,
             {k: round(v, 1) for k, v in per.items()})
    if source == "Selectel API":
        # итог месяца для сообщения о сбросе (обновляется каждый тик)
        await db.set_setting(f"traffic_quota_last:{start:%Y-%m}", f"{used:.1f}|{paid or 0:.1f}")
    if used < warn:
        return

    level = int((used - warn) // step)  # 0 = отметка warn, 1 = +step, ...
    key = f"traffic_quota:{start:%Y-%m}"
    prev = await db.get_setting(key, "")
    if prev != "" and int(prev) >= level:
        return

    over = used - limit
    next_month = (start + dt.timedelta(days=32)).replace(day=1)
    days_passed = max((now - start).total_seconds() / 86400, 0.01)
    forecast = used / days_passed * ((next_month - start).total_seconds() / 86400)

    head = ("🔴 <b>Трафик Selectel: лимит превышен</b>" if over > 0
            else "🟠 <b>Трафик Selectel приближается к лимиту</b>")
    lines = [f"{head}",
             f"С {start:%d.%m}: <b>{_fmt(used)} ГБ</b> из {_fmt(limit)} ГБ (внешний, вход+выход)"]
    lines += [f"• {n}: {_fmt(v)} ГБ" for n, v in sorted(per.items(), key=lambda x: -x[1])]
    if over > 0:
        lines.append(f"Сверх лимита: <b>{_fmt(paid if paid is not None else over)} ГБ</b> (платно)")
    else:
        lines.append(f"До лимита: <b>{_fmt(-over)} ГБ</b>")
    lines.append(f"Прогноз на месяц: ~{_fmt(forecast)} ГБ")
    lines.append(f"Следующее уведомление: {_fmt(warn + (level + 1) * step)} ГБ")
    lines.append(f"<i>Источник: {source}</i>")

    try:
        await bot.send_message(settings.admin_tg_id, "\n".join(lines))
    except TelegramAPIError as e:
        log.warning("traffic_quota send failed: %s", e)
        return
    await db.set_setting(key, str(level))


async def run_traffic_quota_loop(bot: Bot, db: Database) -> None:
    await asyncio.sleep(20)
    while True:
        try:
            await check_traffic_quota(bot, db)
        except Exception as e:
            log.exception("traffic_quota tick failed: %s", e)
        await asyncio.sleep(_cfg()["interval"])
