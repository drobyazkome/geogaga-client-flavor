#!/usr/bin/env python3
"""Гейт качества geo-баз: проверка перед публикацией в S3.

Зачем: geogaga-client-flavor собирается из восьми апстримов. Если один из них
отдаст 404 или сменит имя категории, сборка молча пройдёт и выдаст базу
меньшего объёма. Наш s3-sync.sh пушит по смене sha256 и такого не заметит —
клиенты получат обрезанные правила и уедут в туннель мимо роутинга.

Проверяет: наличие и непустоту категорий, пороги по числу записей (у
производной GEOGAGA-PROXY-RU и хвоста — и верхние), падение размера против
прошлого удачного прогона, контрольные домены в нужных категориях и домены,
которых в категории быть не должно. С 23.12.2026 (ревью Codex g-1, g-2, g-3,
g-8): записи шире зоны и защищённые домены в категориях, которые шаблоны ведут
в direct или block первыми; regexp, которого не примет RE2 ядра; полнота
GEOGAGA-PROXY-RU против direct-правил; в geoip — сети шире выдач, /0,
суммарное покрытие и адреса, которым не место в DIRECT. Состояние прошлого прогона — рядом с
файлом, в .geo-gate-state. Нет состояния — первый запуск, усадка не
проверяется; с --require-state это отказ. Флаг ставит workflow форка: там
состояние — размеры опубликованного релиза, и без них публиковать нельзя
(ревью Codex T, 28.09.2026).

Разбор protobuf строгий (хвост ревью 24.09, сделан 11.10.2026): varint не
длиннее 10 байт, длина поля в пределах буфера, неизвестный wire type — ошибка,
файл разбирается до последнего байта, ноль категорий — ошибка. Тем же
разбором пользуются geo-merge.py, geo-combine.py, geo-coverage.py,
normal-direct-candidates.py, templates-build.py и subscription-contract.sh.

Использование:
    geo-gate.py --geosite output/geosite.dat --geoip output/geoip.dat
    geo-gate.py --geosite ... --geoip ... --state /var/lib/geo-gate.json
    geo-gate.py --geosite ... --geoip ... --state base.json --require-state
    geo-gate.py --geosite ... --geoip ... --timeout 120   # предел времени, с; по умолчанию 60

Код возврата: 0 — можно публиковать, 1 — нельзя. Встраивать в s3-sync.sh
ПЕРЕД PUT и в workflow форка ПЕРЕД публикацией релиза.

Копии — tools/gate.py форка geogaga-client-flavor и
/opt/remnawave-geo-updater/gate.py на панели — байт в байт с этим файлом;
правится здесь, копии — после.
"""

import argparse
import functools
import ipaddress
import json
import os
import re
import signal
import sys
import time

# Пороги — примерно 85% от факта на 2026-08-23 (DIRECT 1911 после слияния
# с vahellame, PROXY 74824, BLOCK 832; geoip DIRECT 57644, PROXY 28172).
# Ниже порога — не деградация одного источника, а потеря целого апстрима.
# GEOGAGA-PROXY-RU — производная (tools/derive.py форка, с 26.09.2026): записи
# PROXY, пересекающиеся с DIRECT ∪ EPICGAMES ∪ RIOT; факт на 26.09 — 22168.
MIN_ENTRIES = {
    "geosite": {"GEOGAGA-DIRECT": 1600, "GEOGAGA-PROXY": 63000, "GEOGAGA-BLOCK": 700,
                "GEOGAGA-PROXY-RU": 15000},
    "geoip": {"GEOGAGA-DIRECT": 48000, "GEOGAGA-PROXY": 23000},
}

# Верхняя граница производной: она раздувается, если поплыл фильтр — обвал
# passthrough (21.09 хвост слипся в одну категорию, RIOT/EPICGAMES потянули
# бы за собой пол-PROXY) или DIRECT, распухший чужим списком. Или в
# direct-правиле keyword/regexp, который может совпасть с поддоменом: derive.py
# тогда оставляет все domain: (строка «внимание» в его логе), и в PROXY-RU
# попадают и youtube.com с telegram.org из ABSENT.
MAX_ENTRIES = {"geosite": {"GEOGAGA-PROXY-RU": 35000}}

# Контрольные домены: по одному на смысловую группу источников.
# gosuslugi/alfa-bank — whitelist roscomvpn; app.avito.ru — донор vahellame;
# youtube/rutracker — ru-blocked runetfreedom; doubleclick — category-ads;
# kasparov/ej/tvrain — заблокированные .ru, пересечение PROXY с domain:ru.
CANARIES = {
    "GEOGAGA-DIRECT": ["gosuslugi.ru", "alfa-bank.ru", "nalog.ru", "app.avito.ru", "api.samokat.ru"],
    "GEOGAGA-PROXY": ["youtube.com", "telegram.org", "rutracker.org"],
    "GEOGAGA-BLOCK": ["doubleclick.net"],
    "GEOGAGA-PROXY-RU": ["kasparov.ru", "ej.ru", "tvrain.ru"],
}

# Чего в категории быть не должно. youtube.com и telegram.org лежат в PROXY,
# но не в DIRECT: в PROXY-RU они значат, что фильтр derive.py перевернулся
# или сломался и категория стала копией PROXY.
ABSENT = {"GEOGAGA-PROXY-RU": ["youtube.com", "telegram.org"]}

# Хвост roscomvpn (passthrough `*`→`*`): шаблоны подписки ссылаются на эти
# категории явно, без них правило в клиенте мёртвое. Верхняя граница ловит
# обвал passthrough: слияние с апстримом 21.09.2026 складывало все 22
# категории хвоста в одну (YOUTUBE стал 3056 вместо 177) — гейт по одним
# GEOGAGA-* и минимумам этого не заметил. Факт на 21.09: RIOT 54, EPICGAMES 27,
# YOUTUBE 177, TELEGRAM 26, GITHUB 28, GOOGLE-PLAY 29, TWITCH-ADS 5, TORRENT 418.
TAIL_ENTRIES = {
    "RIOT": (40, 300), "EPICGAMES": (20, 150), "YOUTUBE": (120, 900),
    "TELEGRAM": (20, 150), "GITHUB": (20, 150), "GOOGLE-PLAY": (20, 150),
    "TWITCH-ADS": (3, 40), "TORRENT": (300, 2000),
}

MAX_SHRINK = 0.20   # падение размера больше 20% против прошлого прогона — стоп
# Конфликты категорий разведены: они значат разное.
# DIRECT∩PROXY — противоречие маршрутизации, исход решает порядок правил;
#   таких быть почти не должно, порог жёсткий.
# DIRECT∩BLOCK — реклама и трекеры, попавшие в российские категории
#   (adfox.ru, webvisor.com и подобные). Блок-правило в шаблоне идёт первым,
#   поэтому исход правильный; порог мягкий, ловит только обвал масштаба категории.
MAX_CONFLICTS_PROXY = 25
MAX_CONFLICTS_BLOCK = 400

# Ширина записей (ревью Codex g-1, 23.12.2026). TORRENT шаблоны ведут в direct правилом
# №1, GEOGAGA-BLOCK в block — №3, раньше Instagram, сервисов и proxy (templates-build.py,
# блоки torrent и block-cats); DIRECT_CATS — direct-правило DIRECT_RU. domain:com в TORRENT
# при штатном числе записей увёл бы все .com мимо VPN.
EARLY_CATS = ("TORRENT", "GEOGAGA-BLOCK")
DIRECT_CATS = ("GEOGAGA-DIRECT", "EPICGAMES", "RIOT")
# Зоны, которые GEOGAGA-DIRECT несёт целиком намеренно (domain:ru — решение, DIRECT_RU):
# российские, служебные и yandex. Факт 22.12.2026 — ровно эти 22; xbox и psk пришли от апстрима.
DIRECT_TLDS = {"ru", "su", "xn--p1ai", "moscow", "tatar", "yandex", "xn--80adxhks", "xn--80asehdb",
               "xn--80aswg", "xn--c1avg", "xn--d1acj3b", "xn--p1acf", "example", "internal", "invalid",
               "lan", "local", "localdomain", "localhost", "test", "xbox", "psk"}
# Проба ширины: имя WIDE_PROBE.<зона> не совпадает ни с одной честной записью этих категорий
# ни domain:, ни keyword:, ни regexp: — на живой паре 22.12 совпадений ноль. Зоны — ходовые
# gTLD и ccTLD, публичные суффиксы второго уровня, хостинги с поддоменами пользователей.
WIDE_PROBE = "q7zx9"
WIDE_ZONES = ("com", "net", "org", "io", "info", "biz", "app", "dev", "me", "tv", "co", "xyz", "top",
              "online", "site", "club", "shop", "pro", "cc", "ws", "de", "uk", "co.uk", "org.uk", "ua",
              "com.ua", "kz", "by", "us", "eu", "fr", "nl", "cn", "com.cn", "jp", "co.jp", "br", "com.br",
              "tr", "com.tr", "au", "com.au", "in", "ru", "su", "xn--p1ai", "moscow", "com.ru", "net.ru",
              "org.ru", "pp.ru", "msk.ru", "spb.ru", "github.io", "appspot.com", "cloudfront.net",
              "amazonaws.com", "azureedge.net", "workers.dev", "pages.dev", "herokuapp.com", "blogspot.com",
              "vercel.app", "netlify.app", "web.app", "firebaseapp.com")
# Защищённые домены: прямой маршрут сдаёт адрес подписчика, block ломает сервис. В EARLY_CATS
# к ним добавляются CANARIES DIRECT, PROXY и PROXY-RU; в DIRECT_CATS — только этот список
# (.ru из CANARIES там штатно по domain:ru). graph.instagram.com нет: он бывает в BLOCK, пин
# INSTAGRAM_GRAPH стоит выше. Факт 22.12 — ни одного совпадения.
PROTECTED = ["youtube.com", "www.youtube.com", "googlevideo.com", "i.ytimg.com", "telegram.org",
             "web.telegram.org", "t.me", "instagram.com", "www.instagram.com", "chatgpt.com",
             "chat.openai.com", "api.openai.com", "rutracker.org", "kinozal.tv", "nnmclub.to"]

# Полнота PROXY-RU (ревью Codex g-3, 23.12.2026): запись PROXY, которую накрывает direct-правило
# (DIRECT_CATS и domain:ru, domain:xn--p1ai из DIRECT_RU шаблонов), обязана быть в PROXY-RU, у
# domain: — с поддоменами; keyword: и regexp: PROXY — все: какие совпадут с именем под domain:ru,
# гейт не знает. Добавки normal-direct-extra.lst сверяет templates-build.py. Факт 22.12: накрыто
# 19 941 domain:/full: и 110 keyword:/regexp:, потеряно 0. TEMPLATE_DIRECT — у типов Domain ниже.
MAX_PROXY_RU_LOST = 0

# Regexp ядро Xray компилирует Go-пакетом regexp (RE2); чего он не понимает, роняет загрузку
# маршрутизации клиента (ревью Codex g-8, 23.12.2026). Факт 22.12: 19 regexp, все проходят.
# Go на панели нет — грамматику Go повторяет go_regexp(); сверено 23.12 с regexp.Compile через
# gitleaks 8.30.1 на 19 живых и 60 пограничных выражениях (ревью Codex r1-4).
RE2_ESCAPES = set("afnrtvdDsSwWbBA")    # вне класса; \z, \x, \Q, восьмеричные — разбираются отдельно
RE2_CLASS_ESCAPES = set("afnrtvdDsSwW")
RE2_MAX_REPEAT = 1000                   # и на произведение вложенных {n} — repeatIsValid в Go
# Предел размера программы Go («expression too large») гейт не моделирует — его ловит
# regexp.Compile в workflow форка; здесь только длина (ревью Codex r8-3, 23.12.2026).
# Самый длинный живой regexp 22.12 — 68 символов (^github-production-release-asset-…).
RE2_MAX_LEN = 1000
# Гейт держит блокировку публикации: Python re перебирает с возвратом и на годном для
# Go выражении может работать часами (ревью Codex r8-1, 23.12.2026). Живая пара — 0,7 с.
GATE_TIMEOUT = 60
_MATCHING = [None]                      # (regexp, имя), которое сверяется сейчас, — для отказа по времени
# 23.12.2026, s1-6 и второй проход s1 (7): одно сопоставление — не дольше MATCH_BUDGET; вышло —
# «не знаю» (SlowMatch), а не отказ всего гейта: имя ещё может доказать другая сторона.
MATCH_BUDGET = 1.0
_DEADLINE = [None]                      # time.monotonic() конца общего предела; None — без пределов


class GateTimeout(Exception):
    pass


class SlowMatch(Exception):
    """regexp не сопоставился за MATCH_BUDGET: args — (regexp, имя)."""
POSIX_CLASSES = {"alnum": "0-9A-Za-z", "alpha": "A-Za-z", "ascii": "\\x00-\\x7f", "blank": "\\t ",
                 "cntrl": "\\x00-\\x1f\\x7f", "digit": "0-9", "graph": "!-~", "lower": "a-z", "print": " -~",
                 "punct": "!-/:-@\\[-`{-~", "space": "\\t\\n\\v\\f\\r ", "upper": "A-Z",
                 "word": "0-9A-Za-z_", "xdigit": "0-9A-Fa-f"}
_GO_REPEAT = re.compile(r"\{(0|[1-9][0-9]*)(?:(,)(0|[1-9][0-9]*)?)?\}")
_GO_FLAGS = re.compile(r"\(\?([imsU]*)(?:(-)([imsU]*))?([:)])")

# geoip (ревью Codex g-2, 23.12.2026). Служебные сети — geoip PRIVATE живой базы 22.12 и
# 0.0.0.0/8: GEOGAGA-DIRECT несёт их штатно (224.0.0.0/3, fc00::/7), в ширину и покрытие не идут.
SPECIAL_NETS = ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
                "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.31.196.0/24", "192.52.193.0/24",
                "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
                "224.0.0.0/3", "::1/128", "64:ff9b::/96", "64:ff9b:1::/48", "100::/64", "2001::/23",
                "2001:db8::/32", "2620:4f:8000::/48", "3fff::/20", "5f00::/16", "fc00::/7", "fe80::/10",
                "ff00::/8")
# Самая широкая не служебная сеть, факт 22.12: IPv4 DIRECT /12, PROXY /8 (3.0.0.0/8), IPv6
# DIRECT /29, PROXY /24. Шире /8 и /19 выдач не бывает; /0 — маршрут по умолчанию.
MIN_PREFIX = {4: 8, 16: 19}
# Покрытие без служебных сетей (объединение): IPv4 — адресов, IPv6 — в /32. Факт 22.12: DIRECT
# 81,2 млн и 11 023 /32, PROXY 294,2 млн и 2 537 /32; граница — около ×1,5.
MAX_COVER = {"GEOGAGA-DIRECT": (120_000_000, 16_000), "GEOGAGA-PROXY": (450_000_000, 4_000)}
# Адреса, которым не место в GEOGAGA-DIRECT. Известные пересечения 185.76.151.0/24,
# 185.60.216.0/22, 185.89.217.0/24 (Telegram, Meta) держит FOREIGN_IPS шаблонов, адресов из
# них здесь нет. Факт 22.12 — ни одного в DIRECT.
NOT_DIRECT_IPS = {"8.8.8.8": "Google", "142.250.74.46": "Google", "2001:4860:4860::8888": "Google",
                  "1.1.1.1": "Cloudflare", "104.16.0.1": "Cloudflare", "2606:4700:4700::1111": "Cloudflare",
                  "149.154.167.50": "Telegram", "91.108.56.1": "Telegram", "2001:67c:4e8::1": "Telegram",
                  "157.240.0.1": "Meta", "31.13.64.1": "Meta", "2a03:2880:f000::1": "Meta"}


def read_varint(buf, pos):
    """Varint protobuf → (число, позиция за ним), строго.

    Не длиннее 10 байт и не больше 64 бит; за концом буфера — «файл обрезан».
    До 11.10 цикл шёл до первого байта без старшего бита: за концом буфера
    падал IndexError без причины, а 0xFF любой длины давал число любой
    величины (хвост ревью 24.09).
    """
    value = 0
    for i in range(10):
        if pos >= len(buf):
            raise ValueError("varint оборван — файл обрезан")
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << (7 * i)
        if not byte & 0x80:
            if value >> 64:
                raise ValueError("varint больше 64 бит")
            return value, pos
    raise ValueError("varint длиннее 10 байт")


def split_fields(buf):
    """Один уровень сообщения → [(поле, байты | ("varint", число))], строго.

    Разбор идёт до последнего байта. В router.proto только wire type 0 и 2:
    остальные (1, 5 — fixed, 3, 4 — группы) — ошибка, а не пропуск. Поле 0 и
    номер больше 2^29−1 protobuf не допускает — это не база.
    """
    pos = 0
    out = []
    while pos < len(buf):
        key, pos = read_varint(buf, pos)
        wire, field = key & 7, key >> 3
        if wire not in (0, 2):
            raise ValueError(f"неподдерживаемый wire type {wire}")
        if not 0 < field < 1 << 29:
            raise ValueError(f"номер поля {field} вне 1…2^29−1")
        if wire == 2:
            length, pos = read_varint(buf, pos)
            # срез за концом буфера Python молча укорачивает: обрезанный файл
            # проходил гейт с теми же категориями (ревью Codex 24.09.2026)
            if pos + length > len(buf):
                raise ValueError(f"поле {field}: длина {length}, осталось {len(buf) - pos} байт — файл обрезан")
            out.append((field, buf[pos:pos + length]))
            pos += length
        else:
            value, pos = read_varint(buf, pos)
            out.append((field, ("varint", value)))
    return out


def check_message(chunk):
    """Запись без схемы: только то, что она разбирается до последнего байта."""
    split_fields(chunk)


# Тип правила Domain в router.proto: Plain (ключевое слово) = 0 — в protobuf
# не пишется, поле 1 отсутствует; Regex = 1; Domain (с поддоменами) = 2; Full = 3.
PLAIN, REGEX, DOMAIN, FULL = 0, 1, 2, 3
PREFIXES = {PLAIN: "keyword:", REGEX: "regexp:", DOMAIN: "domain:", FULL: "full:"}
TEMPLATE_DIRECT = {(DOMAIN, "ru"), (DOMAIN, "xn--p1ai")}


def parse_domain(chunk):
    """Запись Domain geosite (router.proto: Type type = 1; string value = 2;
    repeated Attribute attribute = 3) → (тип, значение), строго.

    Тип — число 0–3: другой Xray не загрузит. Значение — непустая строка UTF-8:
    пустое ключевое слово совпало бы с любым доменом. До 11.10 запись без
    значения или с битым UTF-8 молча выпадала из проверки контрольных доменов,
    но входила в счёт записей.
    """
    typ, value = PLAIN, None
    for field, sub in split_fields(chunk):
        if field == 1:
            if not isinstance(sub, tuple):
                raise ValueError("Domain: тип не числом")
            typ = sub[1]
        elif field == 2:
            if not isinstance(sub, bytes):
                raise ValueError("Domain: значение не строкой")
            value = sub.decode()
        elif field == 3:
            if not isinstance(sub, bytes):
                raise ValueError("Domain: атрибут не сообщением")
            check_message(sub)
    if typ not in (PLAIN, REGEX, DOMAIN, FULL):
        raise ValueError(f"Domain: тип {typ}, бывает 0–3")
    if not value:
        raise ValueError("Domain: нет значения")
    return typ, value


def iter_categories(blob, entry=check_message):
    """GeoSiteList или GeoIPList → [(имя, [entry(запись) …], байты категории)].

    Верхний уровень — только поле 1 сообщением: хвост мусора, который
    разобрался как число или чужое поле, — ошибка, а не лишняя запись. Имя у
    категории одно, непустое и не повторяется. Каждая запись (поле 2) идёт
    через entry и разбирается целиком. Ни одной категории — ошибка: это пустой
    ответ вместо базы. Пустая категория — не ошибка: GEOGAGA-BLOCK в geoip
    пуст штатно; обязательные категории и их пороги — MIN_ENTRIES, TAIL_ENTRIES.
    """
    out = []
    seen = set()
    for field, payload in split_fields(blob):
        if field != 1 or not isinstance(payload, bytes):
            raise ValueError(f"верхний уровень: поле {field} — ждали категорию (поле 1, сообщение)")
        name, items = None, []
        for sub_field, chunk in split_fields(payload):
            if sub_field == 1:
                if not isinstance(chunk, bytes):
                    raise ValueError("имя категории не строкой")
                if name is not None:
                    raise ValueError(f"у категории {name} второе имя")
                name = chunk.decode()
            elif sub_field == 2:
                if not isinstance(chunk, bytes):
                    raise ValueError(f"категория {name}: запись не сообщением")
                items.append(entry(chunk))
        if not name:
            raise ValueError(f"категория без имени ({len(items)} записей)")
        if name in seen:
            raise ValueError(f"категория {name} в файле дважды")
        seen.add(name)
        out.append((name, items, payload))
    if not out:
        raise ValueError("ни одной категории — пустой файл или не база")
    return out


def check_cidr(chunk):
    """Запись CIDR geoip — только проверка, значение не нужно (parse_categories)."""
    parse_cidr(chunk)


def parse_cidr(chunk):
    """Запись CIDR geoip (router.proto: bytes ip = 1; uint32 prefix = 2) → (ip, prefix).

    До 02.10 гейт CIDR только считал: база с нужными количествами и
    оборванным protobuf каждой записи проходила (ревью Codex F2). Битая
    запись — ValueError: публиковать такую базу нельзя целиком.
    """
    ip, prefix = None, 0
    for field, value in split_fields(chunk):
        if field == 1:
            if not isinstance(value, bytes):
                raise ValueError("CIDR: адрес не байтами")
            ip = value
        elif field == 2:
            if not isinstance(value, tuple):
                raise ValueError("CIDR: prefix не числом")
            prefix = value[1]
    if ip is None or len(ip) not in (4, 16):
        raise ValueError(f"CIDR: адрес {'нет' if ip is None else f'{len(ip)} байт'}, нужно 4 или 16")
    if prefix > 8 * len(ip):
        raise ValueError(f"CIDR: prefix {prefix} у адреса {len(ip)} байт")
    return ip, prefix


def parse_categories(blob, want_values, cidrs=False):
    """→ {категория: (число записей, {(тип, значение)} | None)}.

    Каждая запись разбирается целиком: cidrs — как CIDR geoip (check_cidr,
    значений нет), want_values — как Domain geosite (parse_domain), иначе —
    как сообщение без схемы. Битая запись — ValueError на всю базу.
    """
    if cidrs:
        entry = check_cidr
    elif want_values:
        entry = parse_domain
    else:
        entry = check_message
    return {name: (len(items), set(items) if entry is parse_domain else None)
            for name, items, _ in iter_categories(blob, entry)}


def covered(domain, entries):
    """Домен совпадает с правилом категории так, как его совпадёт Xray.

    Сборщик geogaga схлопывает `full:app.avito.ru`, если в той же категории
    уже лежит `domain:avito.ru` — покрытие сохраняется, запись исчезает.
    Проверять точным совпадением значит ловить оптимизацию как поломку.
    Но тип важен: `full:avito.ru` поддомен app.avito.ru не покрывает — до
    25.09 гейт смотрел только на строку и такую потерю пропускал (ревью Codex).
    """
    parts = domain.split(".")
    suffixes = {".".join(parts[i:]) for i in range(len(parts))}
    for typ, value in entries:
        if typ == FULL and value == domain:
            return True
        if typ == DOMAIN and value in suffixes:
            return True
        if typ == PLAIN and value and value in domain:
            return True
        if typ == REGEX and _search([(value, go_compile(value))], domain):
            return True
    return False


def _on_alarm(signum, frame):
    if _DEADLINE[0] is None or time.monotonic() >= _DEADLINE[0] - 0.01:
        raise GateTimeout
    raise SlowMatch(*(_MATCHING[0] or ("?", "?")))


def _search(rules, domain):
    """Хоть один regexp из [(текст, скомпилированный | None)] совпал с domain. Ни один не
    совпал, а какой-то не уложился в MATCH_BUDGET, — SlowMatch («не знаю»)."""
    slow = None
    for value, rx in rules:
        if rx is None:
            continue
        _MATCHING[0] = (value, domain)
        if _DEADLINE[0] is not None:
            signal.setitimer(signal.ITIMER_REAL, max(min(MATCH_BUDGET, _DEADLINE[0] - time.monotonic()), 0.001))
        try:
            found = rx.search(domain)
        except SlowMatch as exc:
            slow, found = exc, None
        finally:
            if _DEADLINE[0] is not None:
                signal.setitimer(signal.ITIMER_REAL, max(_DEADLINE[0] - time.monotonic(), 0.001))
            _MATCHING[0] = None
        if found:
            return True
    if slow:
        raise slow
    return False


def domain_matcher(entries):
    """covered() с индексом — для десятков тысяч проверок. subdomains=True — правило
    накрывает и все поддомены: full: тогда не в счёт, regexp: — тоже: что он накроет
    поддомены, гейт не докажет (^site\\.ru$ их не накрывает; ревью Codex r1-10, 23.12.2026)."""
    domains = {v for t, v in entries if t == DOMAIN}
    fulls = {v for t, v in entries if t == FULL}
    keywords = [v for t, v in entries if t == PLAIN]
    # битый regexp отдельно роняет гейт (re2_problem)
    regexes = [(v, go_compile(v)) for t, v in entries if t == REGEX]

    def match(domain, subdomains=False, regex=True):
        parts = domain.split(".")
        return (any(".".join(parts[i:]) in domains for i in range(len(parts)))
                or (not subdomains and domain in fulls)
                or any(k in domain for k in keywords)
                or (regex and not subdomains and _search(regexes, domain)))
    return match


def _known(match, *args):
    try:
        return bool(match(*args))
    except SlowMatch as exc:
        return exc


def goes_direct(name, in_direct, in_ru, subdomains=False):
    """Имя уйдёт напрямую мимо PROXY-RU. Безопасно, если доказано хоть одно: его накрывает
    PROXY-RU или не накрывает direct-правило. Regexp, не уложившийся в MATCH_BUDGET, — «не
    знаю» по своей стороне; SlowMatch — только когда не доказана ни одна (23.12.2026, s1-6 и
    второй проход s1: перестановка вызовов Python re лишь переносила таймаут со стороны PROXY-RU
    на сторону direct)."""
    if in_ru(name, subdomains, regex=False):
        return False
    direct = _known(in_direct, name)
    if direct is False:
        return False
    ru = _known(in_ru, name, subdomains)
    if ru is True:
        return False
    if direct is True and ru is False:
        return True
    raise direct if direct is not True else ru


def _go_escape(pattern, i, in_class):
    """Escape Go с позиции i (там «\\») → (кусок для Python, длина) или ValueError(причина)."""
    nxt = pattern[i + 1:i + 2]
    if not nxt:
        raise ValueError("не компилируется (\\ в конце)")
    if nxt in "pP":
        raise ValueError(f"гейт не проверит: \\{nxt} (в Python re нет классов Юникода) — сверить вручную")
    if nxt == "z" and not in_class:
        return "\\Z", 2                     # конец текста: в Go \z, в Python \Z
    if nxt in (RE2_CLASS_ESCAPES if in_class else RE2_ESCAPES):
        return "\\" + nxt, 2
    char = _go_escape_char(pattern, i)
    if char is None:
        raise ValueError(f"RE2 не умеет: \\{nxt}")
    return _py_char(char[0]), char[1]


def _go_escape_char(pattern, i):
    """Escape Go с позиции i, означающий один символ (parseEscape в Go) → (код, длина);
    не символ (класс, граница, неизвестный) → None."""
    nxt = pattern[i + 1:i + 2]
    if not nxt:
        raise ValueError("не компилируется (\\ в конце)")
    if nxt == "0" or (nxt in "1234567" and pattern[i + 2:i + 3] in tuple("01234567")):
        octal = re.match(r"[0-7]{1,3}", pattern[i + 1:]).group()   # Go: до трёх цифр
        return int(octal, 8), 1 + len(octal)
    if nxt.isdigit():
        raise ValueError(f"RE2 не умеет: обратная ссылка \\{nxt}")
    if nxt == "x":
        hexed = re.match(r"\\x(?:\{([0-9A-Fa-f]{1,8})\}|([0-9A-Fa-f]{2}))", pattern[i:])
        if not hexed or int(hexed.group(1) or hexed.group(2), 16) > 0x10FFFF:
            raise ValueError("RE2 не умеет: \\x")
        return int(hexed.group(1) or hexed.group(2), 16), len(hexed.group())
    if nxt in "afnrtv":
        return ord("\a\f\n\r\t\v"["afnrtv".index(nxt)]), 2
    if nxt.isascii() and not nxt.isalnum():
        return ord(nxt), 2
    return None


def _py_char(code):
    """Символ для Python re: буква и цифра ASCII как есть, прочее — \\x, \\u, \\U: так не
    срабатывают ни метасимволы, ни предупреждения о вложенных множествах в классе."""
    ch = chr(code)
    if ch.isascii() and ch.isalnum():
        return ch
    return f"\\x{code:02x}" if code < 0x100 else (f"\\u{code:04x}" if code < 0x10000 else f"\\U{code:08x}")


def _class_char(pattern, j):
    """Один символ класса Go (parseClassChar) → (код, длина)."""
    if j >= len(pattern):
        raise ValueError("не компилируется (нет ] у класса)")
    if pattern[j] != "\\":
        return ord(pattern[j]), 1
    char = _go_escape_char(pattern, j)
    if char is None:
        raise ValueError(f"RE2 не умеет: \\{pattern[j + 1]} в классе или в диапазоне")
    return char


def _go_class(pattern, i):
    """Класс Go [...] с позиции i → (класс для Python, длина) или ValueError.

    Повторяет parseClass Go: ] первым — литерал, - вне диапазона — литерал ([\\d-z]),
    [:…:] до ближайшего «:]» — только имя из списка Go, в нижнем регистре (ревью Codex
    r4-9, 23.12.2026: [[:DIGIT:]] и [[::]] Go отвергает, гейт пропускал)."""
    j, negate, parts, first = i + 1, False, [], True
    if pattern.startswith("^", j):
        negate, j = True, j + 1
    while first or not pattern.startswith("]", j):
        first = False
        if j >= len(pattern):
            raise ValueError("не компилируется (нет ] у класса)")
        end = pattern.find(":]", j + 2) if pattern.startswith("[:", j) and len(pattern) - j > 2 else -1
        if end >= 0:
            name = pattern[j + 2:end]
            base = name[1:] if name.startswith("^") else name
            if base not in POSIX_CLASSES:
                raise ValueError(f"RE2 не умеет: [:{name}:]")
            if base != name:
                raise ValueError(f"гейт не проверит: [:{name}:] — сверить вручную")
            parts.append(POSIX_CLASSES[base])
            j = end + 2
            continue
        nxt = pattern[j + 1:j + 2] if pattern[j] == "\\" else ""
        if nxt and nxt in "pP":
            raise ValueError(f"гейт не проверит: \\{nxt} (в Python re нет классов Юникода) — сверить вручную")
        if nxt and nxt in "dDsSwW":
            parts.append("\\" + nxt)
            j += 2
            continue
        lo, size = _class_char(pattern, j)
        j += size
        if pattern.startswith("-", j) and pattern[j + 1:j + 2] not in ("", "]"):
            hi, size = _class_char(pattern, j + 1)
            if hi < lo:
                raise ValueError(f"RE2 не умеет: диапазон {chr(lo)}-{chr(hi)} наоборот")
            parts.append(_py_char(lo) + "-" + _py_char(hi))
            j += 1 + size
        else:
            parts.append(_py_char(lo))
    return ("[^" if negate else "[") + "".join(parts) + "]", j + 1 - i


def _repeats_fit(atoms, budget):
    """Произведение вложенных {n} не больше budget — repeatIsValid в Go regexp/syntax."""
    for rep, kids in atoms:
        if rep is None:
            fit = _repeats_fit(kids, budget)
        elif rep == 0:
            fit = _repeats_fit(kids, RE2_MAX_REPEAT)
        else:
            fit = rep <= budget and _repeats_fit(kids, budget // rep)
        if not fit:
            return False
    return True


def go_regexp(pattern):
    """Regexp в грамматике Go (так его компилирует ядро Xray) → (выражение Python re, None)
    или (None, причина отказа).

    Переводит то, что Go понимает, а Python иначе или никак (ревью Codex r1-4, 23.12.2026):
    \\Q…\\E, (?U) — на наличие совпадения жадность не влияет, флаги посреди выражения,
    (?<имя>, \\x{…}, восьмеричные \\123, \\z, [[:alpha:]], {,n} и {01} — литерал. Отвергает,
    чего в RE2 нет: просмотр, обратные ссылки, атомарные группы, притяжательные и вложенные
    повторы, \\Z, \\C, флаг x, \\b в классе, повтор и произведение вложенных повторов больше
    1000, имя группы вне [A-Za-z0-9_], [:…:] не из списка Go. \\p и [:^…:] Python не
    выразит — «гейт не проверит», это отказ, а не пропуск. Сверено с Go 23.12 (r4-9):
    на 249 выражениях вердикт расходится только на \\p и [:^…:].
    """
    if len(pattern) > RE2_MAX_LEN:
        return None, (f"длиннее {RE2_MAX_LEN} символов ({len(pattern)}): размер программы Go гейт не "
                      "считает, а самый длинный живой regexp — 68")
    out = []
    levels = [([], [])]          # уровень группы: (атомы для произведения повторов, флаги-обёртки)
    last, quantified, i = None, False, 0
    try:
        while i < len(pattern):
            c = pattern[i]
            atoms, wrappers = levels[-1]
            rep = _GO_REPEAT.match(pattern, i) if c == "{" else None
            if c in "*+?" or rep:
                if last is None:
                    raise ValueError("не компилируется (повтор без аргумента)")
                if quantified:
                    raise ValueError("RE2 не умеет: притяжательный квантификатор" if c == "+"
                                     else "RE2 не умеет: вложенный повтор")
                if rep:
                    low = int(rep.group(1))
                    high = int(rep.group(3)) if rep.group(3) else (low if not rep.group(2) else None)
                    if low > RE2_MAX_REPEAT or (high or 0) > RE2_MAX_REPEAT or (high is not None and high < low):
                        raise ValueError(f"RE2 не умеет: повтор {rep.group()} (больше {RE2_MAX_REPEAT} или min > max)")
                    # {n,} — делитель n (у {0,} — 1), бюджет не сбрасывает, как {0} (r8-3)
                    last[0] = high if high is not None else max(low, 1)
                out.append(rep.group() if rep else c)
                i += len(rep.group()) if rep else 1
                if pattern.startswith("?", i):            # ленивый — есть и в Go
                    out.append("?")
                    i += 1
                quantified = True
                continue
            quantified = False
            if pattern.startswith("(?", i):
                head = pattern[i + 2:i + 4]
                for start, why in (("=", "просмотр вперёд"), ("!", "просмотр вперёд"), ("<=", "просмотр назад"),
                                   ("<!", "просмотр назад"), (">", "атомарная группа"), ("P=", "обратная ссылка"),
                                   ("(", "условная группа"), ("#", "комментарий")):
                    if head.startswith(start):
                        raise ValueError(f"RE2 не умеет: {why} (?{start}")
                named = re.match(r"\(\?P?<", pattern[i:])
                flags = _GO_FLAGS.match(pattern, i)
                if named:
                    # имя в Go — только [A-Za-z0-9_] (r4-9: (?P<имя>) Go отвергает); с цифры и
                    # повтор имени Go принимает, Python нет — в Python идёт безымянная группа
                    close = pattern.find(">", i)
                    name = pattern[i + len(named.group()):close] if close >= 0 else pattern[i + len(named.group()):]
                    if close < 0 or not re.fullmatch(r"[A-Za-z0-9_]+", name):
                        raise ValueError(f"RE2 не умеет: имя группы «{name}»")
                    out.append("(")
                    levels.append(([], []))
                    i, last = close + 1, None
                    continue
                if not flags or (flags.group(2) and not flags.group(3)):
                    raise ValueError(f"RE2 не умеет: флаги или группа {pattern[i:i + 6]}")
                on, off = flags.group(1).replace("U", ""), flags.group(3) or ""
                py = on + ("-" + off.replace("U", "") if off.replace("U", "") else "")
                if flags.group(4) == ":":
                    out.append(f"(?{py}:" if py else "(?:")
                    levels.append(([], []))
                elif py:                                    # до конца группы, через каждую ветку |
                    out.append(f"(?{py}:")
                    wrappers.append(py)
                i, last = i + len(flags.group()), None
                continue
            if c == "(":
                out.append("(")
                levels.append(([], []))
                i, last = i + 1, None
                continue
            if c == ")":
                if len(levels) == 1:
                    raise ValueError("не компилируется (лишняя ))")
                kids, inner = levels.pop()
                out.append(")" * len(inner) + ")")
                last = [None, kids]
                levels[-1][0].append(last)
                i += 1
                continue
            if c == "|":
                out.append(")" * len(wrappers) + "|" + "".join(f"(?{f}:" for f in wrappers))
                i, last = i + 1, None
                continue
            if pattern.startswith("\\Q", i):
                end = pattern.find("\\E", i + 2)
                literal = pattern[i + 2:] if end < 0 else pattern[i + 2:end]
                for ch in literal:
                    out.append(re.escape(ch))
                    last = [None, []]
                    atoms.append(last)
                i = len(pattern) if end < 0 else end + 2
                continue
            if c == "\\":
                piece, size = _go_escape(pattern, i, in_class=False)
                if pattern[i + 1] in "bBAz":                # граница в группе: Go повторяет её (\b+)
                    piece = f"(?:{piece})"
            elif c == "[":
                piece, size = _go_class(pattern, i)
            elif c in "^$":
                piece, size = f"(?:{c})", 1                # ^* и $+ Go принимает, Python — только в группе
            elif c == ".":
                piece, size = c, 1
            else:
                piece, size = re.escape(c), 1              # в том числе { не повтора: в Go литерал
            out.append(piece)
            last = [None, []]
            atoms.append(last)
            i += size
        if len(levels) > 1:
            raise ValueError("не компилируется (нет ))")
        if not _repeats_fit(levels[0][0], RE2_MAX_REPEAT):
            raise ValueError(f"RE2 не умеет: произведение вложенных повторов больше {RE2_MAX_REPEAT}")
    except ValueError as exc:
        return None, str(exc)
    return "".join(out) + ")" * len(levels[0][1]), None


@functools.lru_cache(maxsize=4096)
def go_compile(pattern):
    """Regexp Go → скомпилированный Python re или None, если RE2 или гейт его не примут."""
    py, why = go_regexp(pattern)
    if why:
        return None
    try:
        return re.compile(py)
    except re.error:
        return None


def re2_problem(pattern):
    """Почему ядро (Go regexp, RE2) выражение не примет или гейт его не проверит →
    строка, годное → None. Грамматика Go — go_regexp(), остальное решает Python re."""
    py, why = go_regexp(pattern)
    if why:
        return why
    try:
        re.compile(py)
    except re.error as exc:
        return f"не компилируется ({exc})"
    return None


def check_domain_rules(cats, failures):
    """g-8, g-1, g-3 ревью Codex 23.12.2026: regexp, ширина записей, полнота PROXY-RU."""
    def values(cat):
        return cats.get(cat, (0, set()))[1] or set()

    for name in list(MIN_ENTRIES["geosite"]) + list(TAIL_ENTRIES):
        for typ, value in sorted(values(name)):
            why = re2_problem(value) if typ == REGEX else None
            if why:
                failures.append(f"geosite: {name}: regexp:{value} — {why}")

    early_protected = list(dict.fromkeys(PROTECTED + [d for c in ("GEOGAGA-DIRECT", "GEOGAGA-PROXY",
                                                                  "GEOGAGA-PROXY-RU") for d in CANARIES[c]]))
    for name in EARLY_CATS + DIRECT_CATS:
        entries = values(name)
        allowed = DIRECT_TLDS if name in DIRECT_CATS else set()
        wide = {f"domain:{v}" for t, v in entries if t == DOMAIN and "." not in v and v not in allowed}
        for zone in WIDE_ZONES:
            probe = f"{WIDE_PROBE}.{zone}"
            if zone.rsplit(".", 1)[-1] not in allowed and covered(probe, entries):
                wide |= {f"{PREFIXES[t]}{v}" for t, v in entries if covered(probe, {(t, v)})}
        if wide:
            failures.append(f"geosite: {name} — записи шире зоны: {', '.join(sorted(wide)[:8])}")
        hit = [d for d in (early_protected if name in EARLY_CATS else PROTECTED) if covered(d, entries)]
        if hit:
            failures.append(f"geosite: в {name} защищённые домены: {', '.join(hit)}")

    if "GEOGAGA-PROXY" not in cats or "GEOGAGA-PROXY-RU" not in cats:
        return   # пропажу категории уже назвал минимум
    direct_rules = set().union(*(values(c) for c in DIRECT_CATS), TEMPLATE_DIRECT)
    in_direct = domain_matcher(direct_rules)
    proxy_ru = values("GEOGAGA-PROXY-RU")
    in_ru = domain_matcher(proxy_ru)
    lost = []
    for typ, value in sorted(values("GEOGAGA-PROXY")):
        if typ in (PLAIN, REGEX):
            if (typ, value) not in proxy_ru:
                lost.append(f"{PREFIXES[typ]}{value}")
        elif goes_direct(value, in_direct, in_ru, subdomains=(typ == DOMAIN)):
            lost.append(f"{PREFIXES[typ]}{value}")
    # Узкая запись direct-правила под domain: из PROXY (full:api.site.net под domain:site.net):
    # корень PROXY direct не накрывает, а имя уходит напрямую (ревью Codex r1-10, 23.12.2026).
    # Факт 22.12: 22 такие пары, все накрыты PROXY-RU.
    proxy_domains = {v for t, v in values("GEOGAGA-PROXY") if t == DOMAIN}
    for typ, value in sorted(direct_rules):
        parts = value.split(".")
        parents = [".".join(parts[i:]) for i in range(1, len(parts)) if ".".join(parts[i:]) in proxy_domains]
        if typ in (DOMAIN, FULL) and parents and not in_ru(value, subdomains=(typ == DOMAIN)):
            lost.append(f"{PREFIXES[typ]}{value} под domain:{parents[0]}")
    # keyword: и regexp: direct-правил (ревью Codex r4-10, 23.12.2026). Доказанное пересечение
    # с domain:p из PROXY — совпадение с p, WIDE_PROBE.p или с именем из самого правила под p
    # (keyword:api.site.net, regexp:^api\.site\.net$): такое имя PROXY-RU обязана держать.
    # Прочее пересечение не доказать и не исключить — правило печатается по имени. Факт
    # 22.12: одно правило (regexp одноярусных имён в DIRECT), доказанных пересечений 0.
    loose = sorted((t, v) for t, v in direct_rules if t in (PLAIN, REGEX))
    for typ, value in loose:
        hit = domain_matcher({(typ, value)})
        own = _rule_name(typ, value)
        for parent in sorted(proxy_domains):
            names = [parent, f"{WIDE_PROBE}.{parent}"]
            if own and own.endswith("." + parent):
                names.append(own)
            name = next((n for n in names if goes_direct(n, hit, in_ru)), None)
            if name:
                lost.append(f"{PREFIXES[typ]}{value} → {name} под domain:{parent}")
    if loose:
        print(f"  внимание: пересечение direct-правил keyword:/regexp: с domain: из PROXY проверено "
              f"по именам p, {WIDE_PROBE}.p и имени из правила, прочее не доказать: "
              f"{', '.join(PREFIXES[t] + v for t, v in loose)}", file=sys.stderr)
    if len(lost) > MAX_PROXY_RU_LOST:
        failures.append(f"geosite: GEOGAGA-PROXY-RU потеряла {len(lost)} записей PROXY, которые без неё "
                        f"уйдут напрямую по direct-правилу: {', '.join(lost[:8])}")


def _rule_name(typ, value):
    """Имя хоста, которое правило keyword:/regexp: называет буквально, или None:
    keyword:api.site.net → api.site.net, regexp:^api\\.site\\.net$ и (^|\\.)… — так же."""
    if typ == PLAIN:
        name = value.strip(".")
    else:
        literal = re.fullmatch(r"(?:\^|\((?:\?:)?\^\|\\\.\))?((?:[a-z0-9-]|\\\.)+)\$?", value)
        name = literal.group(1).replace("\\.", ".") if literal else ""
    return name if re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", name) else None


def _span(ip, prefix):
    """CIDR → (байт в адресе, начало, конец) с обнулёнными битами хоста, как маску кладёт Xray."""
    bits = 8 * len(ip)
    start = int.from_bytes(ip, "big") >> (bits - prefix) << (bits - prefix)
    return len(ip), start, start + (1 << (bits - prefix))


def _union(spans):
    total, end = 0, -1
    for start, stop in sorted(spans):
        if start >= end:
            total, end = total + stop - start, stop
        elif stop > end:
            total, end = total + stop - end, stop
    return total


def check_networks(nets, failures):
    """g-2 ревью Codex 23.12.2026: широкие сети, покрытие, адреса не для DIRECT."""
    special = []
    for text in SPECIAL_NETS:
        net = ipaddress.ip_network(text)
        special.append((net.max_prefixlen // 8, int(net.network_address), int(net.broadcast_address) + 1))
    addr = {4: ipaddress.IPv4Address, 16: ipaddress.IPv6Address}
    notes = []
    for name, (max4, max6) in MAX_COVER.items():
        spans, wide = {4: [], 16: []}, []
        for ip, prefix in nets.get(name, []):
            fam, start, stop = _span(ip, prefix)
            if any(f == fam and s <= start and stop <= e for f, s, e in special):
                continue
            if prefix < MIN_PREFIX[fam]:
                wide.append(f"{addr[fam](start)}/{prefix}")
            spans[fam].append((start, stop))
        if wide:
            failures.append(f"geoip: {name} — сети шире /{MIN_PREFIX[4]} (IPv4) и /{MIN_PREFIX[16]} (IPv6): "
                            f"{', '.join(wide[:8])}")
        cover4, cover6 = _union(spans[4]), _union(spans[16]) / 2 ** 96
        if cover4 > max4:
            failures.append(f"geoip: {name} — IPv4 покрыто {cover4:,} адресов, больше {max4:,}")
        if cover6 > max6:
            failures.append(f"geoip: {name} — IPv6 покрыто {cover6:,.0f} /32, больше {max6:,}")
        notes.append(f"{name} IPv4 {cover4 / 1e6:.1f} млн, IPv6 {cover6:.0f} /32")
    direct = [_span(ip, prefix) for ip, prefix in nets.get("GEOGAGA-DIRECT", [])]
    hit = []
    for text, owner in NOT_DIRECT_IPS.items():
        a = ipaddress.ip_address(text)
        fam, x = (4 if a.version == 4 else 16), int(a)
        if any(f == fam and s <= x < e for f, s, e in direct):
            hit.append(f"{text} ({owner})")
    if hit:
        failures.append(f"geoip: в GEOGAGA-DIRECT адреса, которым там не место: {', '.join(hit)}")
    print("geoip: покрытие без служебных сетей — " + "; ".join(notes), file=sys.stderr)


def check(kind, path, state, failures):
    if not os.path.exists(path):
        failures.append(f"{kind}: файла нет — {path}")
        return
    blob = open(path, "rb").read()
    size = len(blob)

    # Усадка — до разбора: её видно и на файле, который не разобрался (пустой
    # ответ вместо базы — «падение 100%», на это опираются тесты форка).
    previous = state.get(kind, {}).get("size")
    if previous and size < previous * (1 - MAX_SHRINK):
        failures.append(f"{kind}: размер {size} против {previous} в прошлый раз "
                        f"(падение {100 * (1 - size / previous):.0f}%)")

    try:
        if kind == "geoip":
            nets = {name: items for name, items, _ in iter_categories(blob, parse_cidr)}
            cats = {name: (len(items), None) for name, items in nets.items()}
        else:
            cats = parse_categories(blob, want_values=True)
    except (ValueError, IndexError) as exc:
        failures.append(f"{kind}: файл не разбирается ({exc})")
        return

    for name, minimum in MIN_ENTRIES[kind].items():
        if name not in cats:
            failures.append(f"{kind}: нет категории {name}")
            continue
        count = cats[name][0]
        maximum = MAX_ENTRIES.get(kind, {}).get(name)
        if count < minimum:
            failures.append(f"{kind}: {name} — {count} записей, порог {minimum}")
        elif maximum is not None and count > maximum:
            failures.append(f"{kind}: {name} — {count} записей, больше {maximum}: "
                            "категория раздулась, фильтр поплыл")

    if kind == "geosite":
        for name, (low, high) in TAIL_ENTRIES.items():
            count = cats.get(name, (0, None))[0]
            if count < low:
                failures.append(f"geosite: хвост {name} — {count} записей, порог {low}")
            elif count > high:
                failures.append(f"geosite: хвост {name} — {count} записей, больше {high}: "
                                "passthrough свалил категории в одну")

        for name, domains in CANARIES.items():
            values = cats.get(name, (0, set()))[1] or set()
            missing = [d for d in domains if not covered(d, values)]
            if missing:
                failures.append(f"geosite: в {name} нет контрольных доменов: {', '.join(missing)}")

        for name, domains in ABSENT.items():
            values = cats.get(name, (0, set()))[1] or set()
            present = [d for d in domains if covered(d, values)]
            if present:
                failures.append(f"geosite: в {name} домены, которых там быть не должно: "
                                f"{', '.join(present)}")

        # Сборщик geogaga категории между собой НЕ дедуплицирует: домен из двух
        # источников с разным dst попадает в обе категории, и дальше всё решает
        # порядок правил в шаблоне. На 23.08 таких 17 — это состояние апстрима
        # (реклама из category-ads runetfreedom против whitelist roscomvpn),
        # валить на нём сборку нельзя. Порог ловит регресс масштаба категории.
        def plain_values(cat):
            return {v for _, v in cats.get(cat, (0, set()))[1] or set()}

        direct = plain_values("GEOGAGA-DIRECT")
        for other, limit in (("GEOGAGA-PROXY", MAX_CONFLICTS_PROXY),
                             ("GEOGAGA-BLOCK", MAX_CONFLICTS_BLOCK)):
            overlap = direct & plain_values(other)
            if overlap:
                print(f"  внимание: {len(overlap)} доменов сразу в DIRECT и {other}: "
                      f"{', '.join(sorted(overlap)[:8])}", file=sys.stderr)
            if len(overlap) > limit:
                failures.append(f"geosite: {len(overlap)} доменов сразу в DIRECT и {other}, "
                                f"порог {limit} — источник поехал")

        check_domain_rules(cats, failures)
    else:
        check_networks(nets, failures)

    state.setdefault(kind, {})["size"] = size
    print(f"{kind}: {size} байт, " + ", ".join(f"{n}={c}" for n, (c, _) in cats.items()),
          file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--geosite", required=True)
    parser.add_argument("--geoip", required=True)
    parser.add_argument("--state", default=None,
                        help="файл состояния (по умолчанию .geo-gate-state рядом с geosite)")
    parser.add_argument("--require-state", action="store_true",
                        help="нет размера прошлой сборки в состоянии — отказ, а не первый запуск")
    parser.add_argument("--timeout", type=float, default=GATE_TIMEOUT,
                        help=f"предел времени гейта, с (по умолчанию {GATE_TIMEOUT}); вышел — отказ")
    args = parser.parse_args()

    state_path = args.state or os.path.join(os.path.dirname(os.path.abspath(args.geosite)),
                                            ".geo-gate-state")
    try:
        state = json.load(open(state_path))
    except (OSError, ValueError):
        state = {}

    failures = []
    # Без базовой линии усадку не с чем сравнить. В workflow форка это отказ
    # чтения релиза, а не первый запуск: до 28.09 гейт тогда пропускал усадку
    # больше 20 % (ревью Codex T).
    if args.require_state:
        for kind in ("geosite", "geoip"):
            if not state.get(kind, {}).get("size"):
                failures.append(f"{kind}: нет размера прошлой сборки в {state_path} — "
                                "усадку не проверить")
    # Предел времени — SIGALRM: сигнал прерывает и re.search посреди перебора (проверено
    # 23.12 на Python 3.15). Вышел — отказ с названным regexp, а не зависание под блокировкой.
    signal.signal(signal.SIGALRM, _on_alarm)
    _DEADLINE[0] = time.monotonic() + args.timeout
    signal.setitimer(signal.ITIMER_REAL, args.timeout)
    why = " — Python re перебирает с возвратом, Go так не делает; сверить выражение и поменять источник"
    try:
        check("geosite", args.geosite, state, failures)
        check("geoip", args.geoip, state, failures)
    except GateTimeout:
        busy = _MATCHING[0]
        failures.append(f"гейт не уложился в {args.timeout:g} с" + (
            f": regexp:{busy[0]} на {busy[1]}{why}" if busy else ""))
    except SlowMatch as exc:
        failures.append(f"regexp:{exc.args[0]} на {exc.args[1]} не уложился в {MATCH_BUDGET:g} с, "
                        f"а ничем другим имя не доказано{why}")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        _DEADLINE[0] = None

    if failures:
        print("\nГЕЙТ НЕ ПРОЙДЕН — публиковать нельзя:", file=sys.stderr)
        for line in failures:
            print(f"  ✗ {line}", file=sys.stderr)
        return 1

    # Состояние обновляем только на успехе: иначе просевший размер станет
    # новой нормой и следующая просадка пройдёт незамеченной.
    try:
        with open(state_path, "w") as handle:
            json.dump(state, handle)
    except OSError as exc:
        print(f"предупреждение: состояние не записано ({exc})", file=sys.stderr)

    print("гейт пройден", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
