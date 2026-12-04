from fastapi import FastAPI, APIRouter, HTTPException, Depends, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import HTMLResponse, RedirectResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
import os
import re
import time
import logging
from pathlib import Path
from pydantic import BaseModel, Field, ConfigDict
from typing import List
from urllib.parse import parse_qs
import uuid
from datetime import datetime, timezone
import iyzipay
import json
import httpx

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# Supabase Ayarları
SUPABASE_URL = os.environ.get('SUPABASE_URL', 'https://ypdtlbmizmqaagskfnlm.supabase.co/rest/v1/').rstrip('/')
SUPABASE_KEY = os.environ.get('SUPABASE_KEY', os.environ.get('SUPABASE_SERVICE_ROLE_KEY', ''))

# Geçici abonelik form HTML deposu (8440 ve 8550 servisleri arasında paylaşılır)
FORM_CACHE_DIR = Path("/tmp/privyalgo_iyzico_forms")
FORM_CACHE_DIR.mkdir(parents=True, exist_ok=True)
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")

app = FastAPI()
api_router = APIRouter(prefix="/api")
security = HTTPBasic()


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


# IYZICO Ayarları (iyzipay SDK HTTPSConnection için https:// olmadan)
iyzico_options = {
    'api_key': os.environ.get('IYZICO_API_KEY', '').strip(),
    'secret_key': os.environ.get('IYZICO_SECRET_KEY', '').strip(),
    'base_url': _clean_base_url(os.environ.get('IYZICO_BASE_URL', 'api.iyzipay.com'))
}

# Plan ID -> .env Abonelik Referans Kodu Eşleşmesi
PLAN_ENV_MAP = {
    # BIST 6 Aylık
    "bist-6m": "IYZICO_PLAN_BIST_6M",
    "plan_g4J6Wi1MAafMB": "IYZICO_PLAN_BIST_6M",
    "sixMonth": "IYZICO_PLAN_BIST_6M",
    # BIST Yıllık
    "bist-yearly": "IYZICO_PLAN_BIST_12M",
    "plan_JeXSEXRXPoExb": "IYZICO_PLAN_BIST_12M",
    "yearly": "IYZICO_PLAN_BIST_12M",
    # WallStreet 6 Aylık
    "ws-6m": "IYZICO_PLAN_WS_6M",
    "plan_Qbox6n2EjRRLY": "IYZICO_PLAN_WS_6M",
    "6-aylik": "IYZICO_PLAN_WS_6M",
    # WallStreet Yıllık
    "ws-yearly": "IYZICO_PLAN_WS_12M",
    "plan_QbVjw794ciU1n": "IYZICO_PLAN_WS_12M",
    "yillik": "IYZICO_PLAN_WS_12M",
    # Hybrid 6 Aylık
    "hybrid-6m": "IYZICO_PLAN_HYBRID_6M",
    "plan_rkyZmqPnxJXEy": "IYZICO_PLAN_HYBRID_6M",
    # Hybrid Yıllık
    "hybrid-yearly": "IYZICO_PLAN_HYBRID_12M",
    "plan_bQSeOmkWDoRl3": "IYZICO_PLAN_HYBRID_12M",
}


def resolve_pricing_plan_ref(plan_id: str, plan_name: str = "") -> str:
    env_key = PLAN_ENV_MAP.get((plan_id or "").strip())
    if not env_key:
        low = f"{plan_id} {plan_name}".lower()
        is_yearly = any(k in low for k in ["year", "yıl", "yil", "12"])
        if "hybrid" in low or "hibrit" in low:
            env_key = "IYZICO_PLAN_HYBRID_12M" if is_yearly else "IYZICO_PLAN_HYBRID_6M"
        elif "ws" in low or "wall" in low:
            env_key = "IYZICO_PLAN_WS_12M" if is_yearly else "IYZICO_PLAN_WS_6M"
        elif "bist" in low:
            env_key = "IYZICO_PLAN_BIST_12M" if is_yearly else "IYZICO_PLAN_BIST_6M"
    return os.environ.get(env_key, "").strip() if env_key else ""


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
    # 2 saatten eski geçici formları temizle
    now = time.time()
    for p in FORM_CACHE_DIR.glob("*.html"):
        try:
            if now - p.stat().st_mtime > 7200:
                p.unlink(missing_ok=True)
        except Exception:
            pass
    (FORM_CACHE_DIR / f"{token}.html").write_text(form_content, encoding="utf-8")


async def update_order_status(token: str, status_text: str) -> None:
    update_url = f"{SUPABASE_URL}/orders?iyzico_token=eq.{token}"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation"
    }
    async with httpx.AsyncClient() as client:
        await client.patch(update_url, json={"payment_status": status_text}, headers=headers)


@api_router.get("/")
async def root():
    return {"message": "PrivyAlgo Subscription API Ready"}


@api_router.post("/status", response_model=StatusCheck)
async def create_status_check(input: StatusCheckCreate):
    status_dict = input.model_dump()
    status_obj = StatusCheck(**status_dict)
    doc = status_obj.model_dump()
    doc['timestamp'] = doc['timestamp'].isoformat()

    url = f"{SUPABASE_URL}/status_checks"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation"
    }
    async with httpx.AsyncClient() as client:
        await client.post(url, json=doc, headers=headers)
    return status_obj


@api_router.get("/status", response_model=List[StatusCheck])
async def get_status_checks():
    url = f"{SUPABASE_URL}/status_checks?select=*"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json"
    }
    async with httpx.AsyncClient() as client:
        response = await client.get(url, headers=headers)
        status_checks = response.json() if response.status_code == 200 else []
    for check in status_checks:
        if isinstance(check.get('timestamp'), str):
            check['timestamp'] = datetime.fromisoformat(check['timestamp'])
    return status_checks


# 1. ADIM: Abonelik Ödeme Formunu Başlatma
@api_router.post("/payment/initialize")
async def initialize_payment(request: PaymentRequest, http_req: Request):
    try:
        pricing_plan_ref = resolve_pricing_plan_ref(request.planId, request.planName)
        if not pricing_plan_ref:
            raise HTTPException(
                status_code=400,
                detail=f"Seçilen plan ({request.planId}) için iyzico abonelik referans kodu bulunamadı."
            )

        full_address = f"{request.address}, {request.district} / {request.city}"
        conversation_id = f"SUB-{uuid.uuid4().hex[:8]}"
        gsm_clean = normalize_gsm(request.gsmNumber)
        tc_clean = normalize_identity(request.identityNumber)

        # Callback her zaman ana backend callback ucuna gelir
        callback_url = os.environ.get(
            "IYZICO_CALLBACK_URL",
            "https://www.privyalgo.com/api/payment/callback"
        ).strip()

        request_data = {
            "locale": "tr",
            "conversationId": conversation_id,
            "callbackUrl": callback_url,
            "pricingPlanReferenceCode": pricing_plan_ref,
            "subscriptionInitialStatus": "ACTIVE",
            "customer": {
                "name": request.name.strip(),
                "surname": request.surname.strip(),
                "identityNumber": tc_clean,
                "email": request.email.strip(),
                "gsmNumber": gsm_clean,
                "billingAddress": {
                    "contactName": f"{request.name.strip()} {request.surname.strip()}",
                    "city": request.city.strip() or "Istanbul",
                    "district": request.district.strip() or "Merkez",
                    "country": "Turkey",
                    "address": full_address,
                    "zipCode": "34000",
                },
                "shippingAddress": {
                    "contactName": f"{request.name.strip()} {request.surname.strip()}",
                    "city": request.city.strip() or "Istanbul",
                    "district": request.district.strip() or "Merkez",
                    "country": "Turkey",
                    "address": full_address,
                    "zipCode": "34000",
                },
            },
        }

        resp = iyzipay.SubscriptionCheckoutForm().create(request_data, iyzico_options)
        result = parse_iyzico_response(resp)

        if result.get('status') != 'success':
            logging.error(f"Iyzico Abonelik Baslatma Hatasi: {result}")
            raise HTTPException(
                status_code=400,
                detail=result.get('errorMessage', 'Abonelik ödeme formu başlatılamadı')
            )

        token = result.get('token')
        form_content = result.get('checkoutFormContent', '')
        if token and form_content:
            save_form_html(token, form_content)

        # Supabase'e "Abonelik Başlatıldı" olarak kaydet
        order_record = {
            "order_id": conversation_id,
            "name": request.name,
            "surname": request.surname,
            "email": request.email,
            "gsmNumber": gsm_clean,
            "identityNumber": tc_clean,
            "address": full_address,
            "planId": request.planId,
            "planName": request.planName,
            "price": request.price,
            "terminal_username": request.username,
            "terminal_password": request.password,
            "payment_status": "Abonelik Başlatıldı",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "iyzico_token": token
        }

        url = f"{SUPABASE_URL}/orders"
        headers = {
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": "return=representation"
        }
        async with httpx.AsyncClient() as client:
            await client.post(url, json=order_record, headers=headers)

        payment_url = result.get('paymentPageUrl') or f"/api/payment/form/{token}"
        return {
            "status": "success",
            "paymentPageUrl": payment_url,
            "token": token
        }

    except HTTPException:
        raise
    except Exception as e:
        logging.exception(f"Sunucu Hatası: {e}")
        raise HTTPException(status_code=500, detail="Sunucu tarafında bir hata oluştu")


# 1.5 ADIM: iyzico Abonelik Formunu Gösteren Sayfa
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
    <title>Güvenli Abonelik Ödemesi · PrivyAlgo</title>
    <style>
        body {{
            margin: 0;
            min-height: 100vh;
            background: #090c12;
            color: #e5e7eb;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            display: flex;
            flex-direction: column;
            align-items: center;
            padding: 28px 16px;
        }}
        .wrap {{
            width: 100%;
            max-width: 560px;
            background: #0f141e;
            border: 1px solid rgba(255,255,255,0.08);
            border-radius: 16px;
            padding: 24px;
            box-shadow: 0 25px 70px rgba(0,0,0,0.6);
        }}
        .head {{
            text-align: center;
            margin-bottom: 18px;
        }}
        .badge {{
            font-size: 11px;
            letter-spacing: 0.2em;
            color: #2dd4bf;
            text-transform: uppercase;
            font-weight: 700;
        }}
        h1 {{
            margin: 8px 0 4px;
            font-size: 20px;
            color: #ffffff;
        }}
        p {{
            margin: 0;
            font-size: 12px;
            color: #94a3b8;
        }}
    </style>
</head>
<body>
    <div class="wrap">
        <div class="head">
            <div class="badge">PRIVYALGO · İYZİCO GÜVENLİ ABONELİK</div>
            <h1>Abonelik Ödeme Formu</h1>
            <p>Kart bilgileriniz iyzico PCI-DSS altyapısı ile korunmaktadır.</p>
        </div>
        <div id="iyzipay-checkout-form" class="responsive"></div>
        {form_html}
    </div>
</body>
</html>"""
    return HTMLResponse(content=page)


# 2. ADIM: iyzico Ödeme Sonrası POST Callback (Tarayıcıyı /odeme-basarili sayfasına yönlendirir)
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
                j = json.loads(raw_body)
                token = str(j.get("token", "")).strip()
            except Exception:
                token = ""

    if not token:
        return RedirectResponse(url="/?payment=missing_token", status_code=303)

    try:
        resp = iyzipay.SubscriptionCheckoutForm().retrieve({'locale': 'tr', 'token': token}, iyzico_options)
        result = parse_iyzico_response(resp)
        sub_data = result.get('data') or {}
        sub_status = (sub_data.get('subscriptionStatus') or '').upper()

        if result.get('status') == 'success' and sub_status == 'ACTIVE':
            await update_order_status(token, "Abonelik Aktif")
            return RedirectResponse(url=f"/odeme-basarili?token={token}", status_code=303)
        else:
            err_msg = result.get('errorMessage') or sub_status or 'Ödeme tamamlanamadı'
            logging.warning(f"Abonelik Callback Basarisiz: token={token} detail={result}")
            await update_order_status(token, f"Başarısız ({err_msg[:40]})")
            return HTMLResponse(
                content=f"""<!DOCTYPE html><html lang="tr"><body style="background:#090c12;color:#f8fafc;font-family:sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;text-align:center;padding:24px;">
                <div style="max-width:460px;background:#111827;border:1px solid #ef444455;border-radius:16px;padding:32px;">
                    <h2 style="color:#f87171;margin-top:0;">Ödeme Tamamlanamadı</h2>
                    <p style="color:#cbd5e1;font-size:14px;">{err_msg}</p>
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
        resp = iyzipay.SubscriptionCheckoutForm().retrieve(
            {'locale': 'tr', 'token': data.token},
            iyzico_options
        )
        result = parse_iyzico_response(resp)
        sub_data = result.get('data') or {}
        sub_status = (sub_data.get('subscriptionStatus') or '').upper()

        if result.get('status') == 'success' and sub_status == 'ACTIVE':
            await update_order_status(data.token, "Abonelik Aktif")
            return {
                "status": "success",
                "subscriptionReferenceCode": sub_data.get("referenceCode"),
                "message": "Abonelik başarıyla onaylandı ve veritabanı güncellendi."
            }
        else:
            return {
                "status": "failure",
                "message": result.get("errorMessage") or "Abonelik henüz tamamlanmadı veya başarısız."
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 4. ADIM: Otomatik Yenileme Webhook Alıcısı (iyzico panelinden tanımlanabilir)
@api_router.post("/payment/iyzico-webhook")
async def iyzico_subscription_webhook(http_req: Request):
    try:
        payload = await http_req.json()
    except Exception:
        payload = {"raw": (await http_req.body()).decode("utf-8", errors="ignore")}
    logging.info(f"IYZICO SUBSCRIPTION WEBHOOK: {json.dumps(payload, ensure_ascii=False)}")
    return {"status": "received"}


# ADMIN SİPARİŞ PANELİ ROTASI
@api_router.get("/admin/orders", response_class=HTMLResponse)
async def get_admin_orders(credentials: HTTPBasicCredentials = Depends(security)):
    if credentials.username != "nFinans" or credentials.password != "Gs1905uA":
        raise HTTPException(
            status_code=401,
            detail="Geçersiz kullanıcı adı veya şifre",
            headers={"WWW-Authenticate": "Basic"},
        )
    try:
        url = f"{SUPABASE_URL}/orders?select=*&order=id.desc"
        headers = {
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json"
        }
        async with httpx.AsyncClient() as client:
            response = await client.get(url, headers=headers)
            orders = response.json() if response.status_code == 200 else []

        rows_html = ""
        for o in orders:
            st = o.get('payment_status', '')
            is_ok = st in ("Ödeme Başarılı", "Abonelik Aktif")
            is_fail = "Başarısız" in st
            if is_ok:
                status_color = "bg-emerald-500/10 text-emerald-400 border-emerald-500/30"
            elif is_fail:
                status_color = "bg-red-500/10 text-red-400 border-red-500/30"
            else:
                status_color = "bg-amber-500/10 text-amber-400 border-amber-500/30"
            rows_html += f"""
            <tr class="border-b border-white/5 hover:bg-white/[0.02] transition-colors">
                <td class="px-4 py-3 font-mono text-xs text-zinc-400">{o.get('created_at', '')[:19].replace('T', ' ')}</td>
                <td class="px-4 py-3 font-medium text-white">{o.get('name', '')} {o.get('surname', '')}</td>
                <td class="px-4 py-3 text-zinc-300 text-xs">{o.get('email', '')}<br/><span class="text-zinc-500">{o.get('gsmNumber', '')}</span></td>
                <td class="px-4 py-3 font-mono text-xs text-amber-300">{o.get('planName', '')}</td>
                <td class="px-4 py-3 font-mono text-white font-bold">{o.get('price', '')} TL</td>
                <td class="px-4 py-3 font-mono text-xs text-teal-300 bg-teal-950/20 rounded">
                    Kullanıcı: <b>{o.get('terminal_username', '')}</b><br/>
                    Şifre: <span class="text-amber-400">{o.get('terminal_password', '')}</span>
                </td>
                <td class="px-4 py-3">
                    <span class="px-2.5 py-1 rounded-full text-[10px] font-mono border {status_color}">
                        {st}
                    </span>
                </td>
            </tr>
            """

        html_content = f"""
        <!DOCTYPE html>
        <html lang="tr" class="dark">
        <head>
            <meta charset="UTF-8">
            <title>PrivyAlgo - Admin Sipariş Paneli</title>
            <script src="https://cdn.tailwindcss.com"></script>
        </head>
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
                                    <th class="px-4 py-3">Terminal Bilgileri</th>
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
        </body>
        </html>
        """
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

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
