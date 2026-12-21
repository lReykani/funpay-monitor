#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Монитор FunPay (категория «Аккаунты ChatGPT», lots/1355) -> Telegram.

Как работает:
  1. Раз в poll_interval_sec забирает страницу категории.
  2. Отбирает лоты: тип Plus/Trial, тип предложения «Продажа», цена <= max_price,
     рейтинг продавца >= min_rating.
  3. Для каждого кандидата открывает страницу лота и читает «Тип предложения»,
     «Тип подписки», «Краткое описание» и «Подробное описание».
  4. Отбрасывает лоты со стоп-словами (общий, shared, аренда, family и т.д.).
  5. О подходящих НОВЫХ лотах присылает сообщение в Telegram.
     Лоты, которые уже были в категории на момент первого запуска, не присылаются.

Запуск:
  python funpay_monitor.py            — постоянный мониторинг
  python funpay_monitor.py --once     — один цикл и выход
  python funpay_monitor.py --dry-run --once  — проверить без отправки в Telegram
  python funpay_monitor.py --test     — отправить тестовое сообщение в Telegram
  python funpay_monitor.py --whoami   — узнать chat_id (напишите боту любое сообщение)
"""

from __future__ import annotations

import argparse
import bisect
import html
import json
import logging
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_STATE_PATH = BASE_DIR / "state.json"
DEFAULT_LOG_PATH = BASE_DIR / "monitor.log"

USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
)

DEFAULT_STOP_WORDS = [
    # общий / совместный аккаунт
    "общий", "общая", "общее", "общие", "общего", "общему", "общим", "общем",
    "общую", "общей", "общих", "общак",
    "shared", "joint",
    "шаринг", "шеринг",
    "совместн",
    "складчин",
    "трио",
    "на двоих", "на троих", "на двух", "на трех", "на несколько человек",
    "на 2 человек", "на 3 человек",
    "командн",
    "долев",
    "доступ по расширению", "через расширение",
    # семейная подписка
    "family", "фэмили", "фемили", "семейн",
    # аренда
    "аренд",
    # подписка/активация на чужой (ваш) аккаунт — это не продажа аккаунта
    "на ваш аккаунт", "на твой аккаунт", "в ваш аккаунт", "в твой аккаунт",
    "на вашем аккаунте", "на твоем аккаунте",
]

DEFAULT_CONFIG = {
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "category_url": "https://funpay.com/lots/1355/",
    "poll_interval_sec": 180,
    "max_price": 200,
    "min_price": 0,
    "min_rating": 4,
    "allowed_types": ["plus", "trial"],
    "request_delay_sec": 0.8,
    "max_description_chars": 600,
    "stop_words": DEFAULT_STOP_WORDS,
}

OFFER_RE = re.compile(
    r'<a href="(https://funpay\.com/lots/offer\?id=(\d+))" class="([^"]*tc-item[^"]*)"([^>]*)>(.*?)</a>',
    re.S,
)
TITLE_SUFFIX_RE = re.compile(r",\s*(?:Продажа|Аренда)(?:,\s*[^,]+)?\s*$")

log = logging.getLogger("funpay_monitor")


class LotNotFound(Exception):
    """Лот удалён или недоступен (HTTP 404)."""


class TelegramError(Exception):
    """Ошибка Telegram Bot API."""


# --------------------------------------------------------------------------
# Утилиты
# --------------------------------------------------------------------------

def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ").replace("\u200b", "")).strip()


def normalize_block(text: str) -> str:
    """Текст описания: сохраняем переносы строк, убираем лишние пробелы."""
    text = text.replace("\xa0", " ").replace("\u200b", "")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def fold(text: str) -> str:
    """Нормализация для поиска стоп-слов: нижний регистр, ё->е, один пробел."""
    return re.sub(r"\s+", " ", text.lower().replace("ё", "е")).strip()


def fmt_price(price: float) -> str:
    s = f"{price:.2f}"
    if s.endswith(".00"):
        s = s[:-3]
    else:
        s = s.rstrip("0").rstrip(".")
    return s.replace(".", ",")


def truncate(text: str, limit: int) -> str:
    text = clean_text(text)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def plural_reviews(n: int) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return "отзыв"
    if 2 <= n10 <= 4 and not (12 <= n100 <= 14):
        return "отзыва"
    return "отзывов"


def setup_logging(log_path: Path) -> None:
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    try:
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except OSError:
        pass
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("Не удалось прочитать %s: %s", path, exc)
        return {}


def save_state(state: dict, path: Path) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_config(path: Path) -> dict:
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
        raise SystemExit(
            f"Создан файл настроек {path}.\n"
            "Впишите telegram_bot_token и telegram_chat_id и запустите снова."
        )
    user_cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(user_cfg)
    # приводим типы на случай ручных правок
    cfg["poll_interval_sec"] = max(30, int(cfg["poll_interval_sec"]))
    cfg["max_price"] = float(cfg["max_price"])
    cfg["min_price"] = float(cfg["min_price"])
    cfg["min_rating"] = int(cfg["min_rating"])
    cfg["request_delay_sec"] = max(0.0, float(cfg["request_delay_sec"]))
    cfg["max_description_chars"] = max(50, int(cfg["max_description_chars"]))
    cfg["allowed_types"] = [str(t).strip().lower() for t in cfg["allowed_types"]]
    cfg["stop_words"] = [str(w) for w in (cfg.get("stop_words") or [])]
    cfg["telegram_bot_token"] = str(cfg.get("telegram_bot_token") or "").strip()
    cfg["telegram_chat_id"] = str(cfg.get("telegram_chat_id") or "").strip()
    return cfg


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def fetch_html(url: str, timeout: int = 30, retries: int = 3) -> str:
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.7,en;q=0.6",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            # Принудительно рубли: без этой cookie FunPay отдаёт цены в валюте по IP
            # (например, на зарубежных серверах GitHub Actions — в долларах).
            "Cookie": "cy=rub",
        }
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, "replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise LotNotFound(url) from exc
            last_error = exc
        except Exception as exc:  # сеть, таймауты и т.п.
            last_error = exc
        if attempt < retries:
            time.sleep(1.0 * attempt)
    raise last_error if last_error is not None else RuntimeError(f"Не удалось загрузить {url}")


# --------------------------------------------------------------------------
# Парсинг страницы категории
# --------------------------------------------------------------------------

def parse_category(page: str) -> list[dict]:
    offers: list[dict] = []
    for m in OFFER_RE.finditer(page):
        url, offer_id, _cls, attrs, body = m.groups()

        def attr(name: str, src: str = attrs) -> str | None:
            am = re.search(r'data-%s="([^"]*)"' % re.escape(name), src)
            return am.group(1) if am else None

        title_m = re.search(r'<div class="tc-desc-text">(.*?)</div>', body, re.S)
        title = ""
        if title_m:
            title = clean_text(html.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))))
            title = TITLE_SUFFIX_RE.sub("", title).strip()

        price_m = re.search(r'class="tc-price"[^>]*data-s="([\d.]+)"', body)
        price = float(price_m.group(1)) if price_m else None

        unit_m = re.search(r'<span class="unit">([^<]*)</span>', body)
        currency = html.unescape(unit_m.group(1)).strip() if unit_m else ""

        seller_m = re.search(r'class="media-user-name">\s*(.*?)\s*</div>', body, re.S)
        seller = clean_text(html.unescape(re.sub(r"<[^>]+>", "", seller_m.group(1)))) if seller_m else ""

        rating_m = re.search(r"rating-stars rating-(\d)", body)
        rating = int(rating_m.group(1)) if rating_m else 0

        reviews_m = re.search(r'rating-mini-count">(\d+)', body)
        reviews = int(reviews_m.group(1)) if reviews_m else 0

        offers.append(
            {
                "id": offer_id,
                "url": url,
                "title": title,
                "price": price,
                "currency": currency,
                "seller": seller,
                "rating": rating,
                "reviews": reviews,
                "ftype": (attr("f-type") or "").strip().lower() or None,
                "ftype2": attr("f-type2"),
                "online": attr("online") == "1",
                "auto": attr("auto") == "1",
            }
        )
    return offers


# --------------------------------------------------------------------------
# Парсинг страницы лота
# --------------------------------------------------------------------------

class LotParamsParser(HTMLParser):
    """Собирает пары <h5>Заголовок</h5><div>Значение</div> со страницы лота."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.params: dict[str, str] = {}
        self._in_h5 = False
        self._h5_buf: list[str] = []
        self._label: str | None = None
        self._awaiting_value = False
        self._value_depth = 0
        self._value_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "h5":
            self._in_h5 = True
            self._h5_buf = []
            self._label = None
            self._awaiting_value = False
        elif tag == "div":
            if self._awaiting_value and self._label is not None and self._value_depth == 0:
                self._awaiting_value = False
                self._value_depth = 1
                self._value_buf = []
            elif self._value_depth > 0:
                self._value_depth += 1
        elif tag == "br" and self._value_depth > 0:
            self._value_buf.append("\n")

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag == "br" and self._value_depth > 0:
            self._value_buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "h5" and self._in_h5:
            self._in_h5 = False
            label = clean_text("".join(self._h5_buf))
            if label:
                self._label = label
                self._awaiting_value = True
        elif tag == "div" and self._value_depth > 0:
            self._value_depth -= 1
            if self._value_depth == 0:
                if self._label is not None:
                    self.params[self._label] = normalize_block("".join(self._value_buf))
                self._label = None
                self._awaiting_value = False
                self._value_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_h5:
            self._h5_buf.append(data)
        elif self._value_depth > 0:
            self._value_buf.append(data)


def parse_lot_page(page: str) -> dict:
    parser = LotParamsParser()
    parser.feed(page)
    parser.close()
    return parser.params


# --------------------------------------------------------------------------
# Фильтрация
# --------------------------------------------------------------------------

TOKEN_RE = re.compile(r"[0-9a-zа-я]+")
NEGATIONS = {"не", "без", "нет", "not", "no", "never"}


def find_active_stop_words(haystack: str, stop_words: list[str]) -> list[str]:
    """
    Ищем стоп-слова в уже нормализованном тексте (fold), игнорируя отрицания:
    «не общий», «не семейный», «без аренды» и т.п. не считаются стоп-словами.
    """
    tokens = [(m.group(0), m.start(), m.end()) for m in TOKEN_RE.finditer(haystack)]
    starts = [t[1] for t in tokens]
    found: list[str] = []
    for word in stop_words:
        if not word:
            continue
        single = " " not in word
        active = False
        for m in re.finditer(re.escape(word), haystack):
            idx = bisect.bisect_left(starts, m.start())
            # вхождение должно начинаться с целого слова («патриот» != «трио»)
            if idx >= len(tokens) or tokens[idx][1] != m.start():
                continue
            if not single:
                # фраза из нескольких слов должна заканчиваться на границе слова
                j = idx
                while j < len(tokens) and tokens[j][2] < m.end():
                    j += 1
                if j >= len(tokens) or tokens[j][2] != m.end():
                    continue
            prev_tokens = [tokens[i][0] for i in range(max(0, idx - 2), idx)]
            if any(t in NEGATIONS for t in prev_tokens):
                continue
            active = True
            break
        if active:
            found.append(word)
    return found


def prefilter(offer: dict, cfg: dict) -> tuple[bool, str]:
    """Быстрый отбор по данным из списка категории (без открытия лота)."""
    if offer["currency"] and offer["currency"] != "₽":
        return False, f"валюта «{offer['currency']}»"
    if offer["ftype"] not in cfg["allowed_types"]:
        return False, f"тип «{offer['ftype']}»"
    if (offer["ftype2"] or "").strip().lower() != "продажа":
        return False, f"тип предложения «{offer['ftype2']}»"
    if offer["price"] is None:
        return False, "цена не найдена"
    if not (cfg["min_price"] <= offer["price"] <= cfg["max_price"]):
        return False, "цена вне диапазона"
    if offer["rating"] < cfg["min_rating"]:
        return False, f"рейтинг {offer['rating']}"
    return True, ""


def check_lot(offer: dict, cfg: dict, stop_words: list[str]) -> dict:
    """Открывает страницу лота и проверяет описание и тип предложения."""
    page = fetch_html(offer["url"])
    params = parse_lot_page(page)

    offer_type = params.get("Тип предложения", "")
    sub_type = params.get("Тип подписки", "")
    short_desc = params.get("Краткое описание", "")
    full_desc = params.get("Подробное описание", "")

    reasons: list[str] = []
    if offer_type.strip().lower() != "продажа":
        reasons.append(f"тип предложения «{offer_type or 'не указан'}»")
    if sub_type.strip().lower() not in cfg["allowed_types"]:
        reasons.append(f"тип подписки «{sub_type or 'не указан'}»")

    haystack = fold(" ".join([offer["title"], short_desc, full_desc]))
    matched = find_active_stop_words(haystack, stop_words)
    if matched:
        reasons.append("стоп-слова: " + ", ".join(matched[:5]))

    return {
        "passed": not reasons,
        "reasons": reasons,
        "offer_type": offer_type,
        "sub_type": sub_type,
        "short_desc": short_desc,
        "full_desc": full_desc,
    }


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------

def telegram_call(token: str, method: str, payload: dict | None = None, timeout: int = 30, attempts: int = 3):
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    body: dict | None = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
            break
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8", "replace"))
            except Exception:
                body = {"ok": False, "description": f"HTTP {exc.code}"}
            # 5xx — временный сбой Telegram, пробуем ещё раз; 4xx — окончательный ответ
            if exc.code >= 500 and attempt < attempts:
                time.sleep(1.5 * attempt)
                continue
            break
        except Exception as exc:  # сеть/SSL/таймаут — пробуем ещё раз
            if attempt < attempts:
                time.sleep(1.5 * attempt)
                continue
            raise TelegramError(str(exc)) from exc
    if not body or not body.get("ok"):
        raise TelegramError(str((body or {}).get("description") or "неизвестная ошибка Telegram"))
    return body.get("result")


def parse_chat_ids(raw) -> list[str]:
    """chat_id из config.json: один ID или несколько через запятую/точку с запятой/пробел."""
    return [x.strip() for x in re.split(r"[,;\s]+", str(raw or "")) if x.strip()]


def send_telegram(token: str, chat_ids, text: str) -> tuple[list[str], list[tuple[str, str]]]:
    """
    Отправляет сообщение во все чаты из chat_ids (строка со списком или список).
    Возвращает (кому доставлено, [(кому не доставлено, причина), ...]).
    Исключение выбрасывает, только если не доставлено ни в один чат.
    """
    ids = [str(x) for x in chat_ids] if isinstance(chat_ids, (list, tuple)) else parse_chat_ids(chat_ids)
    sent: list[str] = []
    failed: list[tuple[str, str]] = []
    for chat_id in ids:
        try:
            telegram_call(
                token,
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            sent.append(chat_id)
        except Exception as exc:
            failed.append((chat_id, str(exc)))
    if ids and not sent:
        raise TelegramError("; ".join(f"{cid}: {err}" for cid, err in failed))
    return sent, failed


def format_message(offer: dict, check: dict, cfg: dict) -> str:
    sub_type = check["sub_type"].strip() or (offer["ftype"] or "")
    type_label = {"plus": "ChatGPT Plus", "trial": "ChatGPT Trial"}.get(sub_type.lower(), sub_type)
    title = check["short_desc"] or offer["title"]
    desc = truncate(check["full_desc"] or check["short_desc"] or offer["title"], cfg["max_description_chars"])
    now = datetime.now().strftime("%d.%m.%Y %H:%M")
    lines = [
        f"🟢 <b>Новый подходящий лот — {html.escape(type_label)}</b>",
        "",
        f"<b>{html.escape(title)}</b>",
        "",
        f"💰 Цена: <b>{fmt_price(offer['price'])} ₽</b>",
        f"📦 Тип: {html.escape(sub_type)} · продажа",
        (
            f"👤 Продавец: {html.escape(offer['seller'])} · ★ {offer['rating']} "
            f"({offer['reviews']} {plural_reviews(offer['reviews'])})"
        ),
        f"🕒 Найдено: {now}",
        "",
        "📄 <b>Описание:</b>",
        html.escape(desc),
        "",
        f'🔗 <a href="{html.escape(offer["url"], quote=True)}">Открыть лот на FunPay</a>',
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Цикл мониторинга
# --------------------------------------------------------------------------

def run_cycle(cfg: dict, state: dict, state_path: Path, stop_words: list[str], dry_run: bool = False) -> None:
    page = fetch_html(cfg["category_url"])
    offers = parse_category(page)
    if not offers:
        log.warning("В категории не найдено ни одного лота — проверьте разметку/доступность страницы")
        return

    ids = {o["id"] for o in offers}

    # Первый запуск: все текущие лоты считаем «старыми», уведомления по ним не шлём.
    if not state.get("baseline_done"):
        state["baseline_done"] = True
        state["initialized_at"] = int(time.time())
        state["seen"] = sorted(ids)
        state["last_run"] = int(time.time())
        save_state(state, state_path)
        log.info(
            "Первый запуск: %d существующих лотов взяты за базу, уведомления по ним не отправляются. Ждём новые.",
            len(ids),
        )
        return

    seen = set(state.get("seen", []))
    new_offers = [o for o in offers if o["id"] not in seen]
    stats = {"new": len(new_offers), "sent": 0, "rejected": 0, "errors": 0}
    skip_reasons: Counter = Counter()

    for offer in new_offers:
        ok, reason = prefilter(offer, cfg)
        if not ok:
            seen.add(offer["id"])
            reason_key = re.sub(r"рейтинг \d+", f"рейтинг < {cfg['min_rating']}", reason)
            skip_reasons[reason_key] += 1
            log.debug("Пропуск %s: %s", offer["url"], reason)
            continue

        log.info(
            "Кандидат: %s | %s ₽ | продавец %s (★%s) | %s",
            offer["title"][:90], fmt_price(offer["price"]), offer["seller"], offer["rating"], offer["url"],
        )
        try:
            check = check_lot(offer, cfg, stop_words)
        except LotNotFound:
            seen.add(offer["id"])
            log.info("  лот уже удалён (404) — пропускаем")
            continue
        except Exception as exc:
            stats["errors"] += 1
            log.warning("  не удалось проверить лот: %s (повторим в следующем цикле)", exc)
            continue
        finally:
            time.sleep(cfg["request_delay_sec"])

        if not check["passed"]:
            seen.add(offer["id"])
            stats["rejected"] += 1
            log.info("  отклонён: %s", "; ".join(check["reasons"]))
            continue

        message = format_message(offer, check, cfg)
        if dry_run:
            print("\n" + "=" * 64)
            print(message)
            print("=" * 64 + "\n")
            seen.add(offer["id"])
            stats["sent"] += 1
            log.info("  ПОДХОДИТ (dry-run, в Telegram не отправлено)")
            continue

        try:
            sent_to, failed_to = send_telegram(cfg["telegram_bot_token"], cfg["telegram_chat_id"], message)
        except Exception as exc:
            stats["errors"] += 1
            log.error("  не удалось отправить в Telegram: %s (повторим в следующем цикле)", exc)
            continue
        for chat_id, err in failed_to:
            log.warning("  не доставлено в чат %s: %s", chat_id, err)

        seen.add(offer["id"])
        stats["sent"] += 1
        log.info(
            "  ОТПРАВЛЕНО в Telegram (чатов: %d): %s | %s ₽ | %s",
            len(sent_to), offer["title"][:90], fmt_price(offer["price"]), offer["seller"],
        )

    state["seen"] = sorted(seen)
    state["last_run"] = int(time.time())
    save_state(state, state_path)
    log.info(
        "Цикл завершён: лотов в категории %d, новых %d, отправлено %d, отклонено после проверки %d, ошибок %d",
        len(offers), stats["new"], stats["sent"], stats["rejected"], stats["errors"],
    )
    if skip_reasons:
        log.info(
            "  не прошли быстрый отбор (%d): %s",
            sum(skip_reasons.values()),
            ", ".join(f"{r} — {n}" for r, n in skip_reasons.most_common(8)),
        )


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def cmd_whoami(token: str) -> None:
    if not token:
        raise SystemExit("В config.json не заполнен telegram_bot_token.")
    updates = telegram_call(token, "getUpdates", {"timeout": 0}) or []
    chats: dict[str, str] = {}
    for upd in updates:
        for key in ("message", "edited_message", "channel_post", "my_chat_member", "callback_query"):
            obj = upd.get(key) or {}
            chat = obj.get("chat") or {}
            if chat.get("id") is not None:
                name = chat.get("title") or " ".join(
                    p for p in (chat.get("first_name"), chat.get("last_name")) if p
                )
                username = f" @{chat['username']}" if chat.get("username") else ""
                chats[str(chat["id"])] = f"{chat.get('type', '?')} | {name}{username}"
    if not chats:
        print("Сообщений боту пока нет. Напишите боту любое сообщение в Telegram и повторите --whoami.")
        return
    print("Найденные чаты (впишите нужный chat_id в config.json):")
    for cid, info in chats.items():
        print(f"  chat_id: {cid}  ({info})")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Монитор FunPay (ChatGPT Plus/Trial) -> Telegram")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="путь к config.json")
    parser.add_argument("--state", default=str(DEFAULT_STATE_PATH), help="путь к state.json")
    parser.add_argument("--log", default=str(DEFAULT_LOG_PATH), help="путь к файлу лога")
    parser.add_argument("--once", action="store_true", help="выполнить один цикл и выйти")
    parser.add_argument("--dry-run", action="store_true", help="не отправлять в Telegram, печатать сообщения в консоль")
    parser.add_argument("--test", action="store_true", help="отправить тестовое сообщение в Telegram и выйти")
    parser.add_argument("--whoami", action="store_true", help="показать chat_id из последних сообщений боту")
    args = parser.parse_args()

    config_path = Path(args.config)
    state_path = Path(args.state)
    setup_logging(Path(args.log))
    cfg = load_config(config_path)

    if args.whoami:
        cmd_whoami(cfg["telegram_bot_token"])
        return

    if args.test:
        if not cfg["telegram_bot_token"] or not cfg["telegram_chat_id"]:
            raise SystemExit("В config.json не заполнены telegram_bot_token и/или telegram_chat_id.")
        sent_to, failed_to = send_telegram(
            cfg["telegram_bot_token"],
            cfg["telegram_chat_id"],
            "✅ Монитор FunPay подключён. Проверка связи прошла успешно.",
        )
        for chat_id, err in failed_to:
            print(f"Не доставлено в чат {chat_id}: {err}")
        print(f"Тестовое сообщение отправлено (чатов: {len(sent_to)}) — проверьте Telegram.")
        return

    if not args.dry_run and (not cfg["telegram_bot_token"] or not cfg["telegram_chat_id"]):
        raise SystemExit(
            "В config.json не заполнены telegram_bot_token и/или telegram_chat_id.\n"
            "Заполните их (или запустите с --dry-run, чтобы проверить без Telegram)."
        )

    stop_words = [fold(w) for w in cfg["stop_words"] if str(w).strip()]
    state = load_json(state_path)
    state.setdefault("seen", [])

    log.info("=== Монитор FunPay запущен ===")
    log.info(
        "Категория: %s | интервал: %d с | цена: %s–%s ₽ | рейтинг >= %s | типы: %s | стоп-слов: %d",
        cfg["category_url"], cfg["poll_interval_sec"], fmt_price(cfg["min_price"]), fmt_price(cfg["max_price"]),
        cfg["min_rating"], ", ".join(cfg["allowed_types"]), len(stop_words),
    )

    try:
        while True:
            try:
                run_cycle(cfg, state, state_path, stop_words, dry_run=args.dry_run)
            except Exception as exc:
                log.exception("Ошибка цикла: %s", exc)
            if args.once:
                break
            time.sleep(cfg["poll_interval_sec"])
    except KeyboardInterrupt:
        log.info("Остановлено пользователем.")


if __name__ == "__main__":
    main()
