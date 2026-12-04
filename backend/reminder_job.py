"""Günlük çalışır: bitişine 7 gün veya daha az kalmış aktif aboneliklere hatırlatma maili atar."""
import logging
import sqlite3
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

from automation import send_reminder_email  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
DB_PATH = ROOT_DIR / "orders.db"


def run():
    if not DB_PATH.exists():
        logging.info("orders.db bulunamadı.")
        return

    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT id, name, surname, email, planName, price, expires_at
        FROM orders
        WHERE payment_status = 'Abonelik Aktif'
          AND COALESCE(reminder_7d_sent, 0) = 0
          AND expires_at IS NOT NULL
        """
    ).fetchall()

    now = datetime.now()
    sent_count = 0
    for r in rows:
        try:
            exp_dt = datetime.strptime(r["expires_at"][:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        days_left = (exp_dt - now).days
        if 0 <= days_left <= 7:
            full_name = f"{r['name'] or ''} {r['surname'] or ''}".strip()
            ok = send_reminder_email(
                to_email=r["email"],
                full_name=full_name,
                plan_name=r["planName"],
                expires_str=r["expires_at"],
                price=r["price"],
            )
            if ok:
                conn.execute("UPDATE orders SET reminder_7d_sent = 1 WHERE id = ?", (r["id"],))
                conn.commit()
                sent_count += 1

    conn.close()
    logging.info(f"Hatırlatma taraması tamamlandı. Gönderilen mail sayısı: {sent_count}")


if __name__ == "__main__":
    run()
