from fastapi import FastAPI, APIRouter, HTTPException, Depends, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import HTMLResponse, RedirectResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
import html
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import parse_qs

import iyzipay
from pydantic import BaseModel, ConfigDict, Field

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

from automation import (  # noqa: E402
    check_username_available,
    extend_terminal_accounts,
    get_plan_meta,
    provision_terminal_accounts,
    send_renewal_email,
    send_welcome_email,
)

DB_PATH = ROOT_DIR / "orders.db"
FORM_CACHE_DIR = Path("/tmp/privyalgo_iyzico_forms")
FORM_CACHE_DIR.mkdir(parents=True, exist_ok=True)
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")

app = FastAPI()
api_router = APIRouter(prefix="/api")
security = HTTPBasic()


def get_db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db_conn() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT,
                name TEXT,
                surname TEXT,
                email TEXT,
                gsmNumber TEXT,
                identityNumber TEXT,
                address TEXT,
                planId TEXT,
                planName TEXT,
                price TEXT,
                terminal_username TEXT,
                terminal_password TEXT,
                payment_status TEXT,
                created_at TEXT,
                iyzico_token TEXT,
                subscription_ref TEXT,
                expires_at TEXT,
                provisioned INTEGER DEFAULT 0,
                welcome_mail_sent INTEGER DEFAULT 0,
                reminder_7d_sent INTEGER DEFAULT 0
            )
            """
        )
        # Mevcut tabloda eksik sütun varsa güvenle ekle
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
        migrations = [
            ("expires_at", "TEXT"),
            ("provisioned", "INTEGER DEFAULT 0"),
            ("welcome_mail_sent", "INTEGER DEFAULT 0"),
            ("reminder_7d_sent", "INTEGER DEFAULT 0"),
        ]
        for col, col_type in migrations:
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {col} {col_type}")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_token ON orders(iyzico_token)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_subref ON orders(subscription_ref)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS status_checks (
                id TEXT PRIMARY KEY,
                client_name TEXT,
                timestamp TEXT
            )
            """
        )
        conn.commit()


init_db()


class StatusCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    client_name: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class StatusCheckCreate(BaseModel):
    client_name: str


class PaymentRequest(BaseModel):
    planId: str
    planName: str
    price: str
    name: str
    surname: str
    email: str
    gsmNumber: str
    identityNumber: str
    address: str
    district: str
    city: str
    username: str
    password: str
    userIp: str = "85.34.78.112"


class VerifyPaymentRequest(BaseModel):
    token: str


def _clean_base_url(url: str) -> str:
    return (url or 'api.iyzipay.com').strip().replace('https://', '').replace('http://', '').rstrip('/')


iyzico_options = {
    'api_key': os.environ.get('IYZICO_API_KEY', '').strip(),
    'secret_key': os.environ.get('IYZICO_SECRET_KEY', '').strip(),
    'base_url': _clean_base_url(os.environ.get('IYZICO_BASE_URL', 'api.iyzipay.com'))
}

# 2027 Resmi Fiyat Tablosu (Sunucu Tarafı Fiyat Kilidi)
PLAN_CATALOG = {
    "bist-6m": ("7000", "BIST · 6 Aylık", "BIST"),
    "plan_g4J6Wi1MAafMB": ("7000", "BIST · 6 Aylık", "BIST"),
    "sixMonth": ("7000", "BIST · 6 Aylık", "BIST"),
    "bist-yearly": ("12500", "BIST · Yıllık", "BIST"),
    "plan_JeXSEXRXPoExb": ("12500", "BIST · Yıllık", "BIST"),
    "yearly": ("12500", "BIST · Yıllık", "BIST"),
    "ws-6m": ("15500", "WallStreet · 6 Aylık", "WallStreet"),
    "plan_Qbox6n2EjRRLY": ("15500", "WallStreet · 6 Aylık", "WallStreet"),
    "6-aylik": ("15500", "WallStreet · 6 Aylık", "WallStreet"),
    "ws-yearly": ("21000", "WallStreet · Yıllık", "WallStreet"),
    "plan_QbVjw794ciU1n": ("21000", "WallStreet · Yıllık", "WallStreet"),
    "yillik": ("21000", "WallStreet · Yıllık", "WallStreet"),
    "hybrid-6m": ("19000", "HYBRID-FLOWCHARTS PRO · 6 Aylık", "HYBRID-FLOWCHARTS PRO"),
    "plan_rkyZmqPnxJXEy": ("19000", "HYBRID-FLOWCHARTS PRO · 6 Aylık", "HYBRID-FLOWCHARTS PRO"),
    "hybrid-yearly": ("26500", "HYBRID-FLOWCHARTS PRO · Yıllık", "HYBRID-FLOWCHARTS PRO"),
    "plan_bQSeOmkWDoRl3": ("26500", "HYBRID-FLOWCHARTS PRO · Yıllık", "HYBRID-FLOWCHARTS PRO"),
}

ENABLED_INSTALLMENTS = [1, 2, 3, 6, 9, 12]


def resolve_official_plan(plan_id: str, plan_name: str = ""):
    hit = PLAN_CATALOG.get((plan_id or "").strip())
    if hit:
        return hit
    low = f"{plan_id} {plan_name}".lower()
    is_yearly = any(k in low for k in ["year", "yıl", "yil", "12", "yillik"])
    if "hybrid" in low or "hibrit" in low or "flowchart" in low:
        return PLAN_CATALOG["hybrid-yearly" if is_yearly else "hybrid-6m"]
    if "ws" in low or "wall" in low:
        return PLAN_CATALOG["ws-yearly" if is_yearly else "ws-6m"]
    if "bist" in low:
        return PLAN_CATALOG["bist-yearly" if is_yearly else "bist-6m"]
    return None


def normalize_gsm(gsm: str) -> str:
    digits = re.sub(r"\D", "", gsm or "")
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("90") and len(digits) >= 12:
        return f"+{digits}"
    if digits.startswith("0") and len(digits) == 11:
        return f"+9{digits}"
    if len(digits) == 10 and digits.startswith("5"):
        return f"+90{digits}"
    return f"+{digits}" if digits else "+905000000000"


def normalize_identity(tc: str) -> str:
    digits = re.sub(r"\D", "", tc or "")
    return digits if len(digits) == 11 else "11111111111"


def parse_iyzico_response(resp) -> dict:
    raw = resp.read()
    if isinstance(raw, bytes):
        return json.loads(raw.decode('utf-8'))
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def save_form_html(token: str, form_content: str) -> None:
    if not TOKEN_RE.match(token):
        return
    now = time.time()
    for p in FORM_CACHE_DIR.glob("*.html"):
        try:
            if now - p.stat().st_mtime > 7200:
                p.unlink(missing_ok=True)
        except Exception:
            pass
    (FORM_CACHE_DIR / f"{token}.html").write_text(form_content, encoding="utf-8")


def db_insert_order(order_record: Dict[str, Optional[str]]) -> None:
    with get_db_conn() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id, name, surname, email, gsmNumber, identityNumber,
                address, planId, planName, price, terminal_username,
                terminal_password, payment_status, created_at, iyzico_token,
                subscription_ref
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_record.get("order_id"),
                order_record.get("name"),
                order_record.get("surname"),
                order_record.get("email"),
                order_record.get("gsmNumber"),
                order_record.get("identityNumber"),
                order_record.get("address"),
                order_record.get("planId"),
                order_record.get("planName"),
                order_record.get("price"),
                order_record.get("terminal_username"),
                order_record.get("terminal_password"),
                order_record.get("payment_status"),
                order_record.get("created_at"),
                order_record.get("iyzico_token"),
                order_record.get("subscription_ref"),
            ),
        )
        conn.commit()


def db_update_order_status(token: str, status_text: str, subscription_ref: Optional[str] = None) -> None:
    with get_db_conn() as conn:
        if subscription_ref:
            conn.execute(
                "UPDATE orders SET payment_status = ?, subscription_ref = ? WHERE iyzico_token = ?",
                (status_text, subscription_ref, token),
            )
        else:
            conn.execute(
                "UPDATE orders SET payment_status = ? WHERE iyzico_token = ?",
                (status_text, token),
            )
        conn.commit()


def db_list_orders() -> List[Dict[str, Optional[str]]]:
    with get_db_conn() as conn:
        rows = conn.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


def finalize_active_subscription(token: str, sub_ref: Optional[str]) -> None:
    """Ödeme onaylandığında tek seferlik olarak hesabı açar ve hoş geldin mailini gönderir."""
    db_update_order_status(token, "Ödeme Başarılı", sub_ref)
    with get_db_conn() as conn:
        row = conn.execute("SELECT * FROM orders WHERE iyzico_token = ?", (token,)).fetchone()
        if not row:
            return
        order = dict(row)

    targets, months = get_plan_meta(order.get("planId") or "", order.get("planName") or "")
    expires_str = order.get("expires_at")

    if not order.get("provisioned"):
        try:
            expires_str = provision_terminal_accounts(
                username=order["terminal_username"],
                password=order["terminal_password"],
                targets=targets,
                months=months,
            )
            with get_db_conn() as conn:
                conn.execute(
                    "UPDATE orders SET provisioned = 1, expires_at = ?, reminder_7d_sent = 0 WHERE id = ?",
                    (expires_str, order["id"]),
                )
                conn.commit()
        except Exception as e:
            logging.exception(f"Otomatik hesap açma hatası (order_id={order['id']}): {e}")

    if not order.get("welcome_mail_sent") and order.get("email"):
        try:
            full_name = f"{order.get('name') or ''} {order.get('surname') or ''}".strip()
            sent = send_welcome_email(
                to_email=order["email"],
                full_name=full_name,
                plan_name=order.get("planName") or "PrivyAlgo",
                targets=targets,
                username=order.get("terminal_username") or "",
                password=order.get("terminal_password") or "",
                expires_str=expires_str or "",
                price=order.get("price") or "",
            )
            if sent:
                with get_db_conn() as conn:
                    conn.execute("UPDATE orders SET welcome_mail_sent = 1 WHERE id = ?", (order["id"],))
                    conn.commit()
        except Exception as e:
            logging.exception(f"Hoş geldin maili hatası (order_id={order['id']}): {e}")


@api_router.get("/")
async def root():
    return {"message": "PrivyAlgo Payment API Ready (2027 · Installments Active)"}


@api_router.post("/status", response_model=StatusCheck)
async def create_status_check(input: StatusCheckCreate):
    status_obj = StatusCheck(**input.model_dump())
    with get_db_conn() as conn:
        conn.execute(
            "INSERT INTO status_checks (id, client_name, timestamp) VALUES (?, ?, ?)",
            (status_obj.id, status_obj.client_name, status_obj.timestamp.isoformat()),
        )
        conn.commit()
    return status_obj


@api_router.get("/status", response_model=List[StatusCheck])
async def get_status_checks():
    with get_db_conn() as conn:
        rows = conn.execute("SELECT id, client_name, timestamp FROM status_checks").fetchall()
    result = []
    for r in rows:
        item = dict(r)
        if isinstance(item.get("timestamp"), str):
            item["timestamp"] = datetime.fromisoformat(item["timestamp"])
        result.append(item)
    return result


# 1. ADIM: Taksitli Ödeme Formunu Başlatma (CheckoutFormInitialize)
@api_router.post("/payment/initialize")
async def initialize_payment(request: PaymentRequest, http_req: Request):
    try:
        plan_info = resolve_official_plan(request.planId, request.planName)
        if not plan_info:
            raise HTTPException(
                status_code=400,
                detail=f"Seçilen plan ({request.planId}) için geçerli 2027 fiyat tanımı bulunamadı."
            )
        official_price, canonical_name, category = plan_info

        # Ödeme başlamadan kullanıcı adı çakışma kontrolü
        targets, _ = get_plan_meta(request.planId, canonical_name)
        ok_user, err_user = check_username_available(request.username, targets)
        if not ok_user:
            raise HTTPException(status_code=400, detail=err_user)

        full_address = f"{request.address}, {request.district} / {request.city}"
        conversation_id = f"ORD-{uuid.uuid4().hex[:8]}"
        gsm_clean = normalize_gsm(request.gsmNumber)
        tc_clean = normalize_identity(request.identityNumber)
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        client_ip = (
            (http_req.headers.get("x-forwarded-for") or "").split(",")[0].strip()
            or (http_req.client.host if http_req.client else "")
            or request.userIp
            or "85.34.78.112"
        )

        callback_url = os.environ.get(
            "IYZICO_CALLBACK_URL",
            "https://www.privyalgo.com/api/payment/callback"
        ).strip()

        request_data = {
            "locale": "tr",
            "conversationId": conversation_id,
            "price": official_price,
            "paidPrice": official_price,
            "currency": "TRY",
            "basketId": request.planId or conversation_id,
            "paymentGroup": "PRODUCT",
            "callbackUrl": callback_url,
            "enabledInstallments": ENABLED_INSTALLMENTS,
            "buyer": {
                "id": f"USR-{uuid.uuid4().hex[:8]}",
                "name": request.name.strip(),
                "surname": request.surname.strip(),
                "gsmNumber": gsm_clean,
                "email": request.email.strip(),
                "identityNumber": tc_clean,
                "lastLoginDate": now_str,
                "registrationDate": now_str,
                "registrationAddress": full_address,
                "ip": client_ip,
                "city": request.city.strip() or "Istanbul",
                "country": "Turkey",
                "zipCode": "34000",
            },
            "shippingAddress": {
                "contactName": f"{request.name.strip()} {request.surname.strip()}",
                "city": request.city.strip() or "Istanbul",
                "country": "Turkey",
                "address": full_address,
                "zipCode": "34000",
            },
            "billingAddress": {
                "contactName": f"{request.name.strip()} {request.surname.strip()}",
                "city": request.city.strip() or "Istanbul",
                "country": "Turkey",
                "address": full_address,
                "zipCode": "34000",
            },
            "basketItems": [
                {
                    "id": request.planId or conversation_id,
                    "name": canonical_name,
                    "category1": category,
                    "itemType": "VIRTUAL",
                    "price": official_price,
                }
            ],
        }

        resp = iyzipay.CheckoutFormInitialize().create(request_data, iyzico_options)
        result = parse_iyzico_response(resp)

        if result.get('status') != 'success':
            logging.error(f"Iyzico Odeme Baslatma Hatasi: {result}")
            raise HTTPException(
                status_code=400,
                detail=result.get('errorMessage', 'Ödeme formu başlatılamadı')
            )

        token = result.get('token')
        form_content = result.get('checkoutFormContent', '')
        if token and form_content:
            save_form_html(token, form_content)

        order_record = {
            "order_id": conversation_id,
            "name": request.name,
            "surname": request.surname,
            "email": request.email,
            "gsmNumber": gsm_clean,
            "identityNumber": tc_clean,
            "address": full_address,
            "planId": request.planId,
            "planName": canonical_name,
            "price": official_price,
            "terminal_username": request.username.strip(),
            "terminal_password": request.password.strip(),
            "payment_status": "Ödeme Başlatıldı",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "iyzico_token": token,
            "subscription_ref": None,
        }

        try:
            db_insert_order(order_record)
        except Exception as db_err:
            logging.exception(f"Sipariş DB Kayıt Hatası (ödeme akışı kesilmedi): {db_err}")

        payment_url = result.get('paymentPageUrl') or f"/api/payment/form/{token}"
        return {"status": "success", "paymentPageUrl": payment_url, "token": token}

    except HTTPException:
        raise
    except Exception as e:
        logging.exception(f"Sunucu Hatası: {e}")
        raise HTTPException(status_code=500, detail="Sunucu tarafında bir hata oluştu")


# 1.5 ADIM: iyzico Ödeme Formunu Gösteren Sayfa (Yedek Gömülü Form)
@api_router.get("/payment/form/{token}", response_class=HTMLResponse)
async def render_subscription_form(token: str):
    if not TOKEN_RE.match(token):
        raise HTTPException(status_code=400, detail="Geçersiz ödeme oturumu")
    form_file = FORM_CACHE_DIR / f"{token}.html"
    if not form_file.exists():
        return HTMLResponse(
            content="""<!DOCTYPE html><html lang="tr"><body style="background:#090c12;color:#e2e8f0;font-family:sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;text-align:center;">
            <div><h2>Ödeme Oturumu Süresi Doldu</h2><p>Lütfen paket sayfasına dönüp yeniden deneyin.</p>
            <a href="/" style="color:#f59e0b;">Anasayfaya Dön</a></div></body></html>""",
            status_code=404
        )
    form_html = form_file.read_text(encoding="utf-8")
    page = f"""<!DOCTYPE html>
<html lang="tr">
<head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>Güvenli Ödeme · PrivyAlgo</title>
    <style>
        body {{
            margin: 0; min-height: 100vh; background: #090c12; color: #e5e7eb;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            display: flex; flex-direction: column; align-items: center; padding: 28px 16px;
        }}
        .wrap {{
            width: 100%; max-width: 560px; background: #0f141e;
            border: 1px solid rgba(255,255,255,0.08); border-radius: 16px;
            padding: 24px; box-shadow: 0 25px 70px rgba(0,0,0,0.6);
        }}
        .head {{ text-align: center; margin-bottom: 18px; }}
        .badge {{ font-size: 11px; letter-spacing: 0.2em; color: #2dd4bf; text-transform: uppercase; font-weight: 700; }}
        h1 {{ margin: 8px 0 4px; font-size: 20px; color: #ffffff; }}
        p {{ margin: 0; font-size: 12px; color: #94a3b8; }}
    </style>
</head>
<body>
    <div class="wrap">
        <div class="head">
            <div class="badge">PRIVYALGO · İYZİCO GÜVENLİ ÖDEME</div>
            <h1>Güvenli Ödeme Formu (Taksitli / Tek Çekim)</h1>
            <p>Kart bilgileriniz iyzico PCI-DSS altyapısı ile korunmaktadır.</p>
        </div>
        <div id="iyzipay-checkout-form" class="responsive"></div>
        {form_html}
    </div>
</body>
</html>"""
    return HTMLResponse(content=page)


# 2. ADIM: iyzico Ödeme Sonrası POST Callback
@api_router.api_route("/payment/callback", methods=["POST", "GET"])
async def payment_callback(http_req: Request):
    token = http_req.query_params.get("token", "").strip()
    if not token:
        raw_body = (await http_req.body()).decode("utf-8", errors="ignore")
        parsed = parse_qs(raw_body)
        if parsed.get("token"):
            token = parsed["token"][0].strip()
        else:
            try:
                token = str(json.loads(raw_body).get("token", "")).strip()
            except Exception:
                token = ""

    if not token:
        return RedirectResponse(url="/?payment=missing_token", status_code=303)

    try:
        resp = iyzipay.CheckoutForm().retrieve({'locale': 'tr', 'token': token}, iyzico_options)
        result = parse_iyzico_response(resp)
        pay_status = (result.get('paymentStatus') or '').upper()
        pay_ref = str(result.get('paymentId') or '')

        if result.get('status') == 'success' and pay_status == 'SUCCESS':
            finalize_active_subscription(token, pay_ref)
            return RedirectResponse(url=f"/odeme-basarili?token={token}", status_code=303)
        else:
            err_msg = result.get('errorMessage') or pay_status or 'Ödeme tamamlanamadı'
            logging.warning(f"Odeme Callback Basarisiz: token={token} detail={result}")
            db_update_order_status(token, f"Başarısız ({err_msg[:40]})")
            safe_err = html.escape(str(err_msg))
            return HTMLResponse(
                content=f"""<!DOCTYPE html><html lang="tr"><body style="background:#090c12;color:#f8fafc;font-family:sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;text-align:center;padding:24px;">
                <div style="max-width:460px;background:#111827;border:1px solid #ef444455;border-radius:16px;padding:32px;">
                    <h2 style="color:#f87171;margin-top:0;">Ödeme Tamamlanamadı</h2>
                    <p style="color:#cbd5e1;font-size:14px;">{safe_err}</p>
                    <a href="/" style="display:inline-block;margin-top:16px;padding:10px 20px;background:#f59e0b;color:#000;border-radius:8px;text-decoration:none;font-weight:700;">Anasayfaya Dön</a>
                </div></body></html>""",
                status_code=200
            )
    except Exception as e:
        logging.exception(f"Callback Hatası: {e}")
        return RedirectResponse(url=f"/odeme-basarili?token={token}", status_code=303)


# 3. ADIM: Frontend /odeme-basarili Sayfası Doğrulama Rotası
@api_router.post("/payment/verify")
async def verify_payment(data: VerifyPaymentRequest):
    try:
        resp = iyzipay.CheckoutForm().retrieve(
            {'locale': 'tr', 'token': data.token},
            iyzico_options
        )
        result = parse_iyzico_response(resp)
        pay_status = (result.get('paymentStatus') or '').upper()
        pay_ref = str(result.get('paymentId') or '')

        if result.get('status') == 'success' and pay_status == 'SUCCESS':
            finalize_active_subscription(data.token, pay_ref)
            return {
                "status": "success",
                "paymentId": pay_ref,
                "subscriptionReferenceCode": pay_ref,
                "installment": result.get("installment"),
                "paidPrice": result.get("paidPrice"),
                "message": "Ödemeniz onaylandı, hesabınız oluşturuldu ve giriş bilgileriniz e-posta adresinize gönderildi."
            }
        return {
            "status": "failure",
            "message": result.get("errorMessage") or "Ödeme henüz tamamlanmadı veya başarısız."
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 4. ADIM: Mevcut Abonelik Yenileme Webhook Alıcısı (Eski Aboneler İçin Korundu)
@api_router.post("/payment/iyzico-webhook")
async def iyzico_subscription_webhook(http_req: Request):
    try:
        payload = await http_req.json()
    except Exception:
        payload = {"raw": (await http_req.body()).decode("utf-8", errors="ignore")}

    logging.info(f"IYZICO SUBSCRIPTION WEBHOOK: {json.dumps(payload, ensure_ascii=False)}")
    event_type = (payload.get("iyziEventType") or "").lower()
    sub_ref = payload.get("subscriptionReferenceCode")

    if sub_ref and event_type == "subscription.order.success":
        with get_db_conn() as conn:
            row = conn.execute("SELECT * FROM orders WHERE subscription_ref = ? ORDER BY id DESC LIMIT 1", (sub_ref,)).fetchone()
        if row:
            order = dict(row)
            targets, months = get_plan_meta(order.get("planId") or "", order.get("planName") or "")
            try:
                new_exp = extend_terminal_accounts(order["terminal_username"], targets, months)
                with get_db_conn() as conn:
                    conn.execute(
                        "UPDATE orders SET payment_status = 'Abonelik Aktif', expires_at = ?, reminder_7d_sent = 0 WHERE id = ?",
                        (new_exp, order["id"]),
                    )
                    conn.commit()
                full_name = f"{order.get('name') or ''} {order.get('surname') or ''}".strip()
                send_renewal_email(order["email"], full_name, order.get("planName") or "PrivyAlgo", new_exp)
            except Exception as e:
                logging.exception(f"Webhook yenileme hatası: {e}")

    elif sub_ref and "failure" in event_type:
        with get_db_conn() as conn:
            conn.execute(
                "UPDATE orders SET payment_status = 'Yenileme Başarısız' WHERE subscription_ref = ?",
                (sub_ref,),
            )
            conn.commit()

    return {"status": "received"}


# ADMIN SİPARİŞ PANELİ ROTASI (Yerel SQLite)
@api_router.get("/admin/orders", response_class=HTMLResponse)
async def get_admin_orders(credentials: HTTPBasicCredentials = Depends(security)):
    if credentials.username != "nFinans" or credentials.password != "Gs1905uA":
        raise HTTPException(
            status_code=401,
            detail="Geçersiz kullanıcı adı veya şifre",
            headers={"WWW-Authenticate": "Basic"},
        )
    try:
        orders = db_list_orders()
        rows_html = ""
        for o in orders:
            st = o.get('payment_status') or ''
            is_ok = st in ("Ödeme Başarılı", "Abonelik Aktif")
            is_fail = "Başarısız" in st
            if is_ok:
                status_color = "bg-emerald-500/10 text-emerald-400 border-emerald-500/30"
            elif is_fail:
                status_color = "bg-red-500/10 text-red-400 border-red-500/30"
            else:
                status_color = "bg-amber-500/10 text-amber-400 border-amber-500/30"

            created = html.escape((o.get('created_at') or '')[:19].replace('T', ' '))
            full_name = html.escape(f"{o.get('name') or ''} {o.get('surname') or ''}".strip())
            email = html.escape(o.get('email') or '')
            gsm = html.escape(o.get('gsmNumber') or '')
            plan_name = html.escape(o.get('planName') or '')
            price = html.escape(str(o.get('price') or ''))
            t_user = html.escape(o.get('terminal_username') or '')
            t_pass = html.escape(o.get('terminal_password') or '')
            exp = html.escape((o.get('expires_at') or '-')[:10])
            prov = "✅" if o.get('provisioned') else "⏳"
            mail = "✅" if o.get('welcome_mail_sent') else "⏳"
            st_esc = html.escape(st)

            rows_html += f"""
            <tr class="border-b border-white/5 hover:bg-white/[0.02] transition-colors">
                <td class="px-4 py-3 font-mono text-xs text-zinc-400">{created}</td>
                <td class="px-4 py-3 font-medium text-white">{full_name}</td>
                <td class="px-4 py-3 text-zinc-300 text-xs">{email}<br/><span class="text-zinc-500">{gsm}</span></td>
                <td class="px-4 py-3 font-mono text-xs text-amber-300">{plan_name}<br/><span class="text-zinc-500">Bitiş: {exp}</span></td>
                <td class="px-4 py-3 font-mono text-white font-bold">{price} TL</td>
                <td class="px-4 py-3 font-mono text-xs text-teal-300 bg-teal-950/20 rounded">
                    Kullanıcı: <b>{t_user}</b><br/>
                    Şifre: <span class="text-amber-400">{t_pass}</span><br/>
                    <span class="text-zinc-400">Hesap:{prov} Mail:{mail}</span>
                </td>
                <td class="px-4 py-3">
                    <span class="px-2.5 py-1 rounded-full text-[10px] font-mono border {status_color}">{st_esc}</span>
                </td>
            </tr>"""

        html_content = f"""<!DOCTYPE html>
        <html lang="tr" class="dark">
        <head><meta charset="UTF-8"><title>PrivyAlgo - Admin Sipariş Paneli</title><script src="https://cdn.tailwindcss.com"></script></head>
        <body class="bg-zinc-950 text-zinc-100 min-h-screen p-6 lg:p-10 font-sans">
            <div class="max-w-7xl mx-auto">
                <div class="flex items-center justify-between mb-8 pb-6 border-b border-white/10">
                    <div>
                        <div class="font-mono text-xs text-amber-500 uppercase tracking-widest">// GÜVENLİ YÖNETİM PANELİ</div>
                        <h1 class="text-3xl font-black text-white tracking-tight mt-1">Siparişler & Abonelik Talepleri</h1>
                    </div>
                    <div class="font-mono text-xs bg-zinc-900 border border-white/10 px-4 py-2 rounded-lg text-zinc-400">
                        Toplam Kayıt: <span class="text-amber-400 font-bold">{len(orders)}</span>
                    </div>
                </div>
                <div class="bg-zinc-900/60 border border-white/10 rounded-2xl overflow-hidden shadow-2xl backdrop-blur">
                    <div class="overflow-x-auto">
                        <table class="w-full text-left border-collapse">
                            <thead>
                                <tr class="border-b border-white/10 bg-zinc-900/90 font-mono text-[11px] text-zinc-400 uppercase tracking-wider">
                                    <th class="px-4 py-3">Tarih (UTC)</th>
                                    <th class="px-4 py-3">Müşteri</th>
                                    <th class="px-4 py-3">İletişim</th>
                                    <th class="px-4 py-3">Seçilen Paket</th>
                                    <th class="px-4 py-3">Tutar</th>
                                    <th class="px-4 py-3">Terminal & Otomasyon</th>
                                    <th class="px-4 py-3">Durum</th>
                                </tr>
                            </thead>
                            <tbody>
                                {rows_html if rows_html else '<tr><td colspan="7" class="text-center py-12 text-zinc-500 font-mono">Henüz kayıt bulunmuyor.</td></tr>'}
                            </tbody>
                        </table>
                    </div>
                </div>
            </div>
        </body></html>"""
        return HTMLResponse(content=html_content)
    except Exception as e:
        logging.exception(f"Admin Paneli Hatası: {e}")
        raise HTTPException(status_code=500, detail="Kayıtlar getirilemedi")


app.include_router(api_router)
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
