import html
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from typing import List, Tuple

import httpx
import pymssql
from werkzeug.security import generate_password_hash

RESEND_API_URL = "https://api.resend.com/emails"


def get_plan_meta(plan_id: str, plan_name: str = "") -> Tuple[List[str], int]:
    """Plan kodundan hedef terminalleri (['bist'], ['ws'] veya ikisi) ve süreyi (6/12 ay) döndürür."""
    low = f"{plan_id} {plan_name}".lower()
    months = 12 if any(k in low for k in ("year", "yıl", "yil", "12", "yillik")) else 6
    if "hybrid" in low or "hibrit" in low or plan_id in ("plan_rkyZmqPnxJXEy", "plan_bQSeOmkWDoRl3"):
        targets = ["bist", "ws"]
    elif "ws" in low or "wall" in low or plan_id in ("plan_Qbox6n2EjRRLY", "plan_QbVjw794ciU1n", "6-aylik", "yillik"):
        targets = ["ws"]
    else:
        targets = ["bist"]
    return targets, months


def _bist_conn():
    return pymssql.connect(
        server=os.environ.get("BIST_DB_HOST", "166.1.94.62"),
        port=os.environ.get("BIST_DB_PORT", "1433"),
        user=os.environ.get("BIST_DB_USER", "privyalgodeveloper"),
        password=os.environ.get("BIST_DB_PASS", ""),
        database=os.environ.get("BIST_DB_NAME", "tradedev"),
        login_timeout=10,
        timeout=15,
    )


def _ws_db_path() -> str:
    return os.environ.get("WS_DB_PATH", "/home/nfinans/privy_v3/app/v3_database.db")


def check_username_available(username: str, targets: List[str]) -> Tuple[bool, str]:
    """Ödeme başlamadan önce kullanıcı adının hedef terminallerde boşta olup olmadığını kontrol eder."""
    uname = (username or "").strip()
    if len(uname) < 3:
        return False, "Terminal kullanıcı adı en az 3 karakter olmalıdır."

    if "ws" in targets:
        try:
            conn = sqlite3.connect(_ws_db_path(), timeout=10)
            row = conn.execute("SELECT 1 FROM users WHERE LOWER(username) = LOWER(?)", (uname,)).fetchone()
            conn.close()
            if row:
                return False, f"'{uname}' kullanıcı adı WallStreet terminalinde zaten kayıtlı. Lütfen farklı bir kullanıcı adı seçin."
        except Exception as e:
            logging.warning(f"WS kullanıcı adı kontrol hatası: {e}")

    if "bist" in targets and os.environ.get("BIST_DB_PASS"):
        conn = None
        try:
            conn = _bist_conn()
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM dbo.PrivyKullanicilar WHERE LOWER(KullaniciAdi) = LOWER(%s)", (uname,))
            if cur.fetchone():
                return False, f"'{uname}' kullanıcı adı BIST terminalinde zaten kayıtlı. Lütfen farklı bir kullanıcı adı seçin."
        except Exception as e:
            logging.warning(f"BIST kullanıcı adı kontrol hatası: {e}")
        finally:
            if conn:
                conn.close()

    return True, ""


def provision_terminal_accounts(username: str, password: str, targets: List[str], months: int) -> str:
    """Ödeme onaylandığında BIST ve/veya WallStreet hesabını oluşturur (varsa süresini uzatır)."""
    uname = username.strip()
    days = 365 if months >= 12 else 183
    expires_dt = datetime.now() + timedelta(days=days)
    expires_str = expires_dt.strftime("%Y-%m-%d %H:%M:%S")
    pw_hash = generate_password_hash(password.strip(), method="pbkdf2:sha256:120000")

    if "ws" in targets:
        conn = sqlite3.connect(_ws_db_path(), timeout=15)
        try:
            row = conn.execute("SELECT username FROM users WHERE LOWER(username) = LOWER(?)", (uname,)).fetchone()
            if row:
                conn.execute(
                    "UPDATE users SET password = ?, active = 1, expires_at = ? WHERE username = ?",
                    (pw_hash, expires_str, row[0]),
                )
            else:
                conn.execute(
                    "INSERT INTO users (username, password, active, expires_at, is_admin) VALUES (?, ?, 1, ?, 0)",
                    (uname, pw_hash, expires_str),
                )
            conn.commit()
            logging.info(f"WS hesabi acildi/guncellendi: {uname} -> {expires_str}")
        finally:
            conn.close()

    if "bist" in targets:
        conn = _bist_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT KullaniciAdi FROM dbo.PrivyKullanicilar WHERE LOWER(KullaniciAdi) = LOWER(%s)", (uname,))
            row = cur.fetchone()
            if row:
                cur.execute(
                    "UPDATE dbo.PrivyKullanicilar SET Sifre = %s, BitisTarihi = %s, AktifMi = 1 WHERE KullaniciAdi = %s",
                    (pw_hash, expires_str, row[0]),
                )
            else:
                cur.execute(
                    "INSERT INTO dbo.PrivyKullanicilar (KullaniciAdi, Sifre, BitisTarihi, AktifMi) VALUES (%s, %s, %s, 1)",
                    (uname, pw_hash, expires_str),
                )
            conn.commit()
            logging.info(f"BIST hesabi acildi/guncellendi: {uname} -> {expires_str}")
        finally:
            conn.close()

    return expires_str


def extend_terminal_accounts(username: str, targets: List[str], months: int) -> str:
    """Otomatik yenileme (webhook) geldiğinde mevcut hesabın süresini uzatır."""
    uname = username.strip()
    days = 365 if months >= 12 else 183
    new_expires = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

    if "ws" in targets:
        conn = sqlite3.connect(_ws_db_path(), timeout=15)
        try:
            conn.execute(
                "UPDATE users SET active = 1, expires_at = ? WHERE LOWER(username) = LOWER(?)",
                (new_expires, uname),
            )
            conn.commit()
        finally:
            conn.close()

    if "bist" in targets:
        conn = _bist_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE dbo.PrivyKullanicilar SET BitisTarihi = %s, AktifMi = 1 WHERE LOWER(KullaniciAdi) = LOWER(%s)",
                (new_expires, uname),
            )
            conn.commit()
        finally:
            conn.close()

    return new_expires


def _send_resend_email(to_email: str, subject: str, html_body: str) -> bool:
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    if not api_key:
        logging.error("RESEND_API_KEY tanımlı değil, mail gönderilemedi.")
        return False

    payload = {
        "from": os.environ.get("MAIL_FROM", "PrivyAlgo <noreply@privyalgo.com>"),
        "to": [to_email.strip()],
        "reply_to": os.environ.get("MAIL_REPLY_TO", "destek@privyalgo.com"),
        "subject": subject,
        "html": html_body,
    }
    try:
        r = httpx.post(
            RESEND_API_URL,
            json=payload,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=15.0,
        )
        if r.status_code in (200, 201):
            logging.info(f"Mail gönderildi -> {to_email} | {subject}")
            return True
        logging.error(f"Resend API hatası ({r.status_code}): {r.text}")
        return False
    except Exception as e:
        logging.exception(f"Mail gönderim istisnası: {e}")
        return False


def _email_shell(badge: str, title: str, subtitle: str, body_html: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="tr">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background-color:#07090f;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#e2e8f0;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#07090f;padding:32px 14px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:580px;background-color:#0f141e;border:1px solid #1e293b;border-radius:16px;overflow:hidden;">
          <tr>
            <td style="padding:28px 32px 20px;border-bottom:1px solid #1e293b;background:linear-gradient(135deg,#0f172a 0%,#090c12 100%);">
              <div style="font-family:monospace;font-size:11px;letter-spacing:2px;color:#2dd4bf;text-transform:uppercase;font-weight:700;">// {badge}</div>
              <h1 style="margin:10px 0 6px;font-size:22px;line-height:1.3;color:#ffffff;font-weight:800;">{title}</h1>
              <p style="margin:0;font-size:13px;color:#94a3b8;line-height:1.5;">{subtitle}</p>
            </td>
          </tr>
          <tr>
            <td style="padding:26px 32px;">
              {body_html}
            </td>
          </tr>
          <tr>
            <td style="padding:18px 32px;background-color:#090c12;border-top:1px solid #1e293b;text-align:center;font-size:11px;color:#64748b;line-height:1.6;">
              <strong style="color:#cbd5e1;">nFinans · PrivyAlgo Kantitatif Analiz Terminali</strong><br>
              Destek ve abonelik işlemleri için bu e-postayı yanıtlayabilir veya
              <a href="mailto:destek@privyalgo.com" style="color:#f59e0b;text-decoration:none;">destek@privyalgo.com</a> adresine yazabilirsiniz.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def send_welcome_email(
    to_email: str,
    full_name: str,
    plan_name: str,
    targets: List[str],
    username: str,
    password: str,
    expires_str: str,
    price: str,
) -> bool:
    safe_name = html.escape(full_name or "Değerli Üyemiz")
    safe_plan = html.escape(plan_name or "PrivyAlgo Abonelik")
    safe_user = html.escape(username)
    safe_pass = html.escape(password)
    safe_exp = html.escape(expires_str[:10])
    safe_price = html.escape(str(price))

    buttons = ""
    if "bist" in targets:
        buttons += """
        <a href="https://bist.privyalgo.com/app/" style="display:inline-block;margin:6px 8px 6px 0;padding:12px 22px;background-color:#14b8a6;color:#04110f;text-decoration:none;border-radius:8px;font-weight:700;font-size:13px;">
          BIST Terminaline Giriş Yap →
        </a>"""
    if "ws" in targets:
        buttons += """
        <a href="https://wallstreet.privyalgo.com/app" style="display:inline-block;margin:6px 8px 6px 0;padding:12px 22px;background-color:#f59e0b;color:#090c12;text-decoration:none;border-radius:8px;font-weight:700;font-size:13px;">
          WallStreet Terminaline Giriş Yap →
        </a>"""

    body = f"""
      <p style="margin:0 0 18px;font-size:14px;color:#cbd5e1;line-height:1.6;">
        Merhaba <strong style="color:#ffffff;">{safe_name}</strong>,<br>
        PrivyAlgo ödemeniz başarıyla tamamlandı ve terminal hesabınız otomatik olarak oluşturuldu. Aşağıdaki bilgilerle hemen giriş yapabilirsiniz.
      </p>

      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#090c12;border:1px solid #1e293b;border-radius:12px;margin-bottom:20px;">
        <tr>
          <td style="padding:16px 20px;border-bottom:1px solid #1e293b;">
            <div style="font-family:monospace;font-size:11px;color:#64748b;text-transform:uppercase;">Terminal Giriş Bilgileriniz</div>
          </td>
        </tr>
        <tr>
          <td style="padding:16px 20px;font-family:monospace;font-size:13px;line-height:1.9;">
            <div><span style="color:#94a3b8;">Kullanıcı Adı :</span> <strong style="color:#2dd4bf;">{safe_user}</strong></div>
            <div><span style="color:#94a3b8;">Şifre         :</span> <strong style="color:#f59e0b;">{safe_pass}</strong></div>
            <div><span style="color:#94a3b8;">Paket         :</span> <span style="color:#ffffff;">{safe_plan} ({safe_price} TL)</span></div>
            <div><span style="color:#94a3b8;">Yenileme Tarihi:</span> <span style="color:#ffffff;">{safe_exp}</span></div>
          </td>
        </tr>
      </table>

      <div style="margin:22px 0;">{buttons}</div>

      <p style="margin:18px 0 0;font-size:12px;color:#94a3b8;line-height:1.6;">
        Güvenliğiniz için bu bilgileri saklamanızı öneririz. Aboneliğiniz bitiş tarihinden 7 gün önce size tekrar e-posta ile hatırlatılacaktır.
      </p>
    """
    html_doc = _email_shell(
        badge="PRIVYALGO · HESABINIZ AKTİF",
        title="Ödemeniz Onaylandı, Hoş Geldiniz!",
        subtitle="Terminal erişiminiz tanımlandı ve kullanıma hazır.",
        body_html=body,
    )
    return _send_resend_email(to_email, "PrivyAlgo Ödemeniz Tamamlandı · Terminal Giriş Bilgileriniz", html_doc)


def send_reminder_email(to_email: str, full_name: str, plan_name: str, expires_str: str, price: str) -> bool:
    safe_name = html.escape(full_name or "Değerli Üyemiz")
    safe_plan = html.escape(plan_name or "PrivyAlgo Abonelik")
    safe_exp = html.escape(expires_str[:10])
    safe_price = html.escape(str(price))

    body = f"""
      <p style="margin:0 0 18px;font-size:14px;color:#cbd5e1;line-height:1.6;">
        Merhaba <strong style="color:#ffffff;">{safe_name}</strong>,<br>
        <strong style="color:#f59e0b;">{safe_plan}</strong> aboneliğinizin mevcut döneminin bitmesine <strong>7 gün</strong> kaldı.
      </p>

      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#090c12;border:1px solid #f59e0b44;border-radius:12px;margin-bottom:20px;">
        <tr>
          <td style="padding:16px 20px;font-family:monospace;font-size:13px;line-height:1.9;">
            <div><span style="color:#94a3b8;">Aktif Paket     :</span> <strong style="color:#ffffff;">{safe_plan}</strong></div>
            <div><span style="color:#94a3b8;">Yenileme Tarihi :</span> <strong style="color:#f59e0b;">{safe_exp}</strong></div>
            <div><span style="color:#94a3b8;">Yenileme Tutarı :</span> <strong style="color:#2dd4bf;">{safe_price} TL</strong></div>
          </td>
        </tr>
      </table>

      <p style="margin:0;font-size:13px;color:#94a3b8;line-height:1.6;">
        Erişiminizin kesintisiz devam etmesi için herhangi bir işlem yapmanıza gerek yoktur; yenileme tarihinde kayıtlı kartınızdan otomatik tahsilat yapılacaktır.
        Aboneliğinizi iptal etmek veya plan değiştirmek isterseniz bu e-postayı yanıtlayarak <strong style="color:#ffffff;">destek@privyalgo.com</strong> üzerinden bize ulaşabilirsiniz.
      </p>
    """
    html_doc = _email_shell(
        badge="PRIVYALGO · ABONELİK HATIRLATMASI",
        title="Aboneliğinizin Yenilenmesine 7 Gün Kaldı",
        subtitle="Kesintisiz erişim için yaklaşan dönem bilgilendirmesi.",
        body_html=body,
    )
    return _send_resend_email(to_email, f"PrivyAlgo Hatırlatma · Aboneliğinizin Yenilenmesine 7 Gün Kaldı ({safe_exp})", html_doc)


def send_renewal_email(to_email: str, full_name: str, plan_name: str, new_expires_str: str) -> bool:
    safe_name = html.escape(full_name or "Değerli Üyemiz")
    safe_plan = html.escape(plan_name or "PrivyAlgo Abonelik")
    safe_exp = html.escape(new_expires_str[:10])

    body = f"""
      <p style="margin:0 0 16px;font-size:14px;color:#cbd5e1;line-height:1.6;">
        Merhaba <strong style="color:#ffffff;">{safe_name}</strong>,<br>
        <strong style="color:#2dd4bf;">{safe_plan}</strong> aboneliğiniz başarıyla yenilendi ve terminal erişim süreniz otomatik olarak uzatıldı.
      </p>
      <div style="background-color:#090c12;border:1px solid #14b8a644;border-radius:12px;padding:16px 20px;font-family:monospace;font-size:13px;">
        <span style="color:#94a3b8;">Yeni Bitiş / Yenileme Tarihi:</span> <strong style="color:#2dd4bf;">{safe_exp}</strong>
      </div>
    """
    html_doc = _email_shell(
        badge="PRIVYALGO · ABONELİK YENİLENDİ",
        title="Aboneliğiniz Başarıyla Yenilendi",
        subtitle="Terminal erişiminiz kesintisiz olarak uzatıldı.",
        body_html=body,
    )
    return _send_resend_email(to_email, "PrivyAlgo Aboneliğiniz Yenilendi", html_doc)
