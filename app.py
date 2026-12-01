"""Local seller console. The WB client only issues GET requests."""
import csv
import io
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=False, interpolate=False)
DB = Path(os.getenv("PROMO_DB", ROOT / "data" / "promo.sqlite3"))
TZ = timezone(timedelta(hours=3))
CAL = "dp-calendar-api.wildberries.ru"
PRICES = "discounts-prices-api.wildberries.ru"
STATS = "statistics-api.wildberries.ru"
PROMOS = "/api/v1/calendar/promotions"


@contextmanager
def database():
    connection = sqlite3.connect(DB)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize():
    DB.parent.mkdir(parents=True, exist_ok=True)
    with database() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS costs (
          nm INTEGER, since TEXT, amount INTEGER NOT NULL, PRIMARY KEY(nm,since)
        );
        CREATE TABLE IF NOT EXISTS floors (nm INTEGER PRIMARY KEY, amount INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS daily_expenses (
          nm INTEGER, day TEXT, ads INTEGER NOT NULL, wb INTEGER NOT NULL, advertising INTEGER NOT NULL,
          PRIMARY KEY(nm,day)
        );
        CREATE TABLE IF NOT EXISTS decisions (
          id INTEGER PRIMARY KEY, promo INTEGER NOT NULL, nm INTEGER NOT NULL,
          action TEXT NOT NULL, reason TEXT NOT NULL, created TEXT NOT NULL,
          start TEXT
        );
        CREATE TABLE IF NOT EXISTS cache (
          key TEXT PRIMARY KEY, payload TEXT NOT NULL, fetched TEXT NOT NULL
        );
        """)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class WBError(Exception):
    pass


def read_wb(host, path, params):
    token = os.environ.get("WB_TOKEN")
    if not token:
        raise WBError("Переменная WB_TOKEN отсутствует")
    url = f"https://{host}{path}?{urlencode(params, doseq=True)}"
    request = Request(url, method="GET", headers={"Authorization": token, "Accept": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            print(f"WB GET {url} HTTP {response.status}", flush=True)
            return json.load(response)
    except HTTPError as exc:
        print(f"WB GET {url} HTTP {exc.code}", flush=True)
        delay = exc.headers.get("Retry-After")
        suffix = f" Повторите через {delay} сек." if delay and delay.isdigit() else ""
        raise WBError(f"WB вернул HTTP {exc.code}.{suffix}") from None
    except (URLError, TimeoutError, ValueError):
        print(f"WB GET {url} failed", flush=True)
        raise WBError("WB не вернул данные в ожидаемом формате") from None


def now():
    return datetime.now(TZ)


def cached(key, refresh, load, ttl=600):
    with database() as db:
        row = db.execute("SELECT payload,fetched FROM cache WHERE key=?", (key,)).fetchone()
    if row and (not refresh or (now() - datetime.fromisoformat(row["fetched"])).total_seconds() < ttl):
        return json.loads(row["payload"]), row["fetched"]
    if not refresh:
        return None, None
    data = load()
    fetched = now().isoformat()
    with database() as db:
        db.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, json.dumps(data), fetched))
    return data, fetched


def calendar():
    start = now().replace(hour=0, minute=0, second=0, microsecond=0)
    offset = 0
    promotions = []
    while True:
        page = read_wb(CAL, PROMOS, {"startDateTime": start.isoformat(),
                       "endDateTime": (start + timedelta(days=14)).isoformat(),
                       "allPromo": "true", "limit": 100, "offset": offset})["data"]["promotions"]
        promotions.extend(page)
        if len(page) < 100:
            return promotions
        offset += len(page)


def detail(promo, kind):
    result = read_wb(CAL, PROMOS + "/details", {"promotionIDs": promo})["data"]["promotions"]
    if not result:
        raise WBError("WB не вернул детали акции")
    details = result[0]
    items = []
    if details.get("type", kind) == "regular":
        for active in ("true", "false"):
            offset = 0
            while True:
                page = read_wb(CAL, PROMOS + "/nomenclatures", {
                    "promotionID": promo, "inAction": active, "limit": 100, "offset": offset
                })["data"]["nomenclatures"]
                items.extend(page)
                if len(page) < 100:
                    break
                offset += len(page)
    return {"details": details, "items": list({item["id"]: item for item in items}.values())}


def get_prices(nm):
    return read_wb(PRICES, "/api/v2/list/goods/filter", {
        "filterNmID": nm, "limit": 1, "offset": 0
    })["data"]["listGoods"]


def sales():
    rows = read_wb(STATS, "/api/v1/supplier/sales", {
        "dateFrom": (now().date() - timedelta(days=35)).isoformat(), "flag": 0
    })
    if not isinstance(rows, list) or len(rows) >= 80000:
        raise WBError("Неполная выгрузка продаж. Для этого объёма нужна постраничная синхронизация.")
    return [{k: row.get(k) for k in ("saleID", "nmId", "date", "forPay")} for row in rows]


def positive(value):
    n = int(value)
    if n < 1:
        raise ValueError("Укажите положительный артикул или ID акции")
    return n


def money(value):
    amount = Decimal(str(value).replace(",", "."))
    if not amount.is_finite() or amount < 0 or amount > 100_000_000 or amount != amount.quantize(Decimal(".01")):
        raise ValueError("Укажите неотрицательную сумму с точностью до копейки")
    return int(amount * 100)


def iso_day(value):
    return date.fromisoformat(str(value)[:10]).isoformat()


def cost_rows(blob, filename):
    if filename.lower().endswith(".xlsx"):
        from openpyxl import load_workbook
        book = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
        try:
            rows = iter(book.active.values)
            headers = next(rows, ())
            records = [dict(zip(headers, row)) for row in rows if any(v is not None for v in row)]
        finally:
            book.close()
    else:
        source = blob.decode("utf-8-sig")
        if not source.strip():
            raise ValueError("Файл себестоимости пуст")
        delimiter = ";" if ";" in source.splitlines()[0] else ","
        reader = csv.DictReader(io.StringIO(source), delimiter=delimiter)
        records, headers = list(reader), reader.fieldnames or ()
    required = {"nm_id", "unit_cost_rub", "effective_from"}
    if not required.issubset(headers) or not records:
        raise ValueError("Нужны строки и колонки nm_id, unit_cost_rub, effective_from")
    parsed = [(positive(r["nm_id"]), iso_day(r["effective_from"]), money(r["unit_cost_rub"])) for r in records]
    if len({r[:2] for r in parsed}) != len(parsed):
        raise ValueError("В файле есть повторяющиеся пары артикула и даты")
    return parsed


def as_datetime(value):
    result = datetime.fromisoformat(value)
    return result.replace(tzinfo=TZ) if result.tzinfo is None else result.astimezone(TZ)


def estimate(nm, start, end, rows, history, expenses, fetched):
    matched = [r for r in rows if r["nmId"] == nm and r["date"]
               and start <= as_datetime(r["date"]) < end]
    matched = list({r["saleID"]: r for r in matched if str(r["saleID"]).startswith(("S", "R"))}.values())
    units, returned, payments, costs = 0, 0, 0, 0
    missing = set()
    for r in matched:
        sign = -1 if r["saleID"].startswith("R") else 1
        units += sign == 1
        returned += sign == -1
        if not r["forPay"]:
            missing.add("предварительные начисления WB")
        else:
            payments += money(abs(Decimal(str(r["forPay"])))) * sign
        day = as_datetime(r["date"]).date().isoformat()
        applicable = next((h["amount"] for h in history if h["since"] <= day), None)
        if applicable is None:
            missing.add("себестоимость")
        else:
            costs += sign * applicable

    ads = wb = 0
    advertising = False
    day = start.date()
    while datetime.combine(day, datetime.min.time(), TZ) < end:
        midnight = datetime.combine(day, datetime.min.time(), TZ)
        next_midnight = midnight + timedelta(days=1)
        hours_fraction = (min(end, next_midnight) - max(start, midnight)) / timedelta(days=1)
        entry = expenses.get(day.isoformat())
        if entry is None:
            missing.add("реклама и дополнительные расходы WB")
        else:
            ads += round(entry["ads"] * hours_fraction)
            wb += round(entry["wb"] * hours_fraction)
            advertising |= bool(entry["advertising"])
        day += timedelta(days=1)
    if not fetched or as_datetime(fetched) < end:
        missing.add("выгрузка продаж до конца периода")
    if fetched and start.date() < as_datetime(fetched).date() - timedelta(days=35):
        missing.add("история продаж за начало периода")
    return {"sales": units, "returns": returned, "ads": ads, "wb": wb, "advertising": advertising,
            "profit": None if missing else payments - costs - ads - wb, "missing": sorted(missing)}


def report(decision_id):
    rows, fetched = cached("sales", False, sales)
    with database() as db:
        decision = db.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()
        if not decision or not decision["start"]:
            raise ValueError("Для отчёта нужно указать время начала участия")
        nm = decision["nm"]
        history = db.execute("SELECT * FROM costs WHERE nm=? ORDER BY since DESC", (nm,)).fetchall()
        expenses = {r["day"]: r for r in db.execute("SELECT * FROM daily_expenses WHERE nm=?", (nm,))}
    start = as_datetime(decision["start"])
    cutoff = start + timedelta(hours=72)
    latest = min(now(), as_datetime(fetched)) if fetched else now()
    end = max(start, min(cutoff, latest))
    duration = end - start
    if not rows and not fetched:
        raise ValueError("Сначала загрузите продажи из WB")
    if not duration:
        raise ValueError("Период ещё не начался или выгрузка продаж старше начала участия")
    base = start - timedelta(days=7)
    baseline = estimate(nm, base, base + duration, rows or [], history, expenses, fetched)
    promo = estimate(nm, start, end, rows or [], history, expenses, fetched)
    return {"start": start.isoformat(), "end": end.isoformat(), "baselineStart": base.isoformat(),
            "complete": end == cutoff, "baseline": baseline, "promotion": promo}


def forecast(data):
    nm = positive(data["nm"])
    price, payment, wb, ads = (money(data[field]) for field in ("price", "payment", "wb", "ads"))
    units = positive(data["units"])
    with database() as db:
        cost = db.execute("SELECT amount FROM costs WHERE nm=? AND since<=? ORDER BY since DESC LIMIT 1",
                          (nm, now().date().isoformat())).fetchone()
        floor = db.execute("SELECT amount FROM floors WHERE nm=?", (nm,)).fetchone()
    unit_profit = payment - wb - ads - cost["amount"] if cost is not None else None
    return {"unitProfit": unit_profit, "profit": unit_profit * units if unit_profit is not None else None,
            "floor": floor["amount"] if floor is not None else None,
            "belowFloor": floor is not None and price < floor["amount"]}


def dashboard():
    calendar_data, fetched = cached("calendar", False, calendar)
    _, sales_fetched = cached("sales", False, sales)
    with database() as db:
        decisions = [dict(row) for row in db.execute("SELECT * FROM decisions ORDER BY id DESC")]
        floors = {row["nm"]: row["amount"] for row in db.execute("SELECT * FROM floors")}
        cost_count = db.execute("SELECT COUNT(*) FROM costs").fetchone()[0]
    alerts = [{"kind": "auto", "promo": p["id"], "name": p["name"]}
              for p in (calendar_data or []) if p["type"] == "auto" and as_datetime(p["endDateTime"]) > now()]
    latest = {}
    for d in decisions:
        latest.setdefault((d["promo"], d["nm"]), d)
    alerts.extend({"kind": "review", "id": d["id"], "nm": d["nm"]} for d in latest.values()
                  if d["action"] in {"enter", "continue"} and d["start"]
                  and as_datetime(d["start"]) + timedelta(hours=72) <= now())
    return {"promotions": calendar_data or [], "decisions": decisions, "floors": floors,
            "calendarFetched": fetched, "salesFetched": sales_fetched, "costCount": cost_count,
            "alerts": alerts, "connected": bool(os.getenv("WB_TOKEN"))}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def respond(self, status, value, mime="application/json"):
        content = json.dumps(value, ensure_ascii=False).encode() if mime == "application/json" else value
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        ancestors = "https://chatgpt.com" if os.getenv("PROMO_PREVIEW") == "1" else "'none'"
        self.send_header("Content-Security-Policy", f"default-src 'self'; frame-ancestors {ancestors}")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def do_GET(self):
        self.dispatch(False)

    def do_HEAD(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)

    def dispatch(self, post):
        url = urlsplit(self.path)
        try:
            if post:
                if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                    return self.respond(403, {"error": "Недопустимый источник запроса"})
                result = self.mutate(url.path)
            else:
                static = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                          "/style.css": ("style.css", "text/css")}
                if url.path in static:
                    name, mime = static[url.path]
                    return self.respond(200, (ROOT / "static" / name).read_bytes(), mime)
                if url.path == "/api/dashboard":
                    result = dashboard()
                elif url.path == "/api/report":
                    result = report(positive(parse_qs(url.query).get("id", [0])[0]))
                else:
                    return self.respond(404, {"error": "Страница не найдена"})
            self.respond(200, result)
        except WBError as exc:
            self.respond(502, {"error": str(exc)})
        except (ValueError, KeyError, TypeError, InvalidOperation, IndexError) as exc:
            self.respond(400, {"error": str(exc) if isinstance(exc, ValueError) else "Проверьте входные данные"})
        except Exception as exc:
            print(type(exc).__name__, flush=True)
            self.respond(500, {"error": "Не удалось выполнить операцию. Проверьте формат данных и журнал приложения."})

    def mutate(self, path):
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0 or length > 4_000_000:
            raise ValueError("Файл слишком большой")
        if path == "/api/costs":
            rows = cost_rows(self.rfile.read(length), parse_qs(urlsplit(self.path).query).get("name", [""])[0])
            with database() as db:
                db.executemany("INSERT OR REPLACE INTO costs VALUES (?,?,?)", rows)
            return {"imported": len(rows)}
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Ожидается JSON")
        data = json.loads(self.rfile.read(length))
        if path == "/api/forecast":
            return forecast(data)
        if path == "/api/sync":
            target = data.get("target")
            if target == "calendar":
                value, fetched = cached("calendar", True, calendar)
            elif target == "sales":
                value, fetched = cached("sales", True, sales, 1800)
                value = {"rows": len(value)}
            elif target == "detail":
                promo = positive(data["promo"])
                value, fetched = cached(f"detail:{promo}", True, lambda: detail(promo, data.get("kind")))
            elif target == "price":
                nm = positive(data["nm"])
                value, fetched = cached(f"price:{nm}", True, lambda: get_prices(nm), 60)
            else:
                raise ValueError("Неизвестный источник")
            return {"data": value, "fetched": fetched}
        nm = positive(data["nm"])
        with database() as db:
            if path == "/api/floor":
                db.execute("INSERT OR REPLACE INTO floors VALUES (?,?)", (nm, money(data["amount"])))
            elif path == "/api/expenses":
                db.execute("INSERT OR REPLACE INTO daily_expenses VALUES (?,?,?,?,?)",
                           (nm, iso_day(data["day"]), money(data["ads"]), money(data["wb"]), bool(data["advertising"])))
            elif path == "/api/decision":
                action = data["action"]
                reason = data["reason"].strip()
                if action not in {"decline", "enter", "continue", "exit"} or not 1 <= len(reason) <= 2000:
                    raise ValueError("Укажите решение и обоснование до 2000 символов")
                start = as_datetime(data["start"]).isoformat() if data.get("start") else None
                if start and as_datetime(start) > now():
                    raise ValueError("Укажите фактическое время начала участия")
                db.execute("INSERT INTO decisions(promo,nm,action,reason,created,start) VALUES (?,?,?,?,?,?)",
                           (positive(data["promo"]), nm, action, reason, now().isoformat(), start))
            else:
                raise ValueError("Неизвестная операция")
        return {"saved": True}


if __name__ == "__main__":
    initialize()
    port = int(os.getenv("PORT", "3000"))
    host = "0.0.0.0" if os.getenv("PROMO_PREVIEW") == "1" else "127.0.0.1"
    with ThreadingHTTPServer((host, port), Handler) as server:
        print(f"Promo WB listening on {host}:{port}", flush=True)
        server.serve_forever()
