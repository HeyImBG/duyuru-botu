#!/usr/bin/env python3
"""
GTÜ Duyuru Takip Botu (E-posta & Telegram Destekli)
Gebze Teknik Üniversitesi Genel, Siber Güvenlik MYO ve Şehir ve Bölge Planlama
duyurularını takip eder, yeni duyuru tespit ettiğinde ilgili kişilerin e-posta adreslerine
bildirim gönderir.
"""

import difflib
import html
import json
import logging
import os
import re
import smtplib
import sys
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Dict, List, Tuple
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# Loglama ayarları
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)

# Alıcı e-postaları ortam değişkenlerinden (GitHub Secrets) alınır (gizlilik için)
EMAIL_ZEYNEP = os.getenv("EMAIL_ZEYNEP", "").strip()
TEAMS_WEBHOOK_URL = os.getenv("TEAMS_WEBHOOK_URL", "").strip()

# Takip edilecek sayfalar ve bildirim hedefleri
PAGES = [
    {
        "name": "GTÜ Genel Duyurular",
        "url": "https://www.gtu.edu.tr/kategori/9/0/display.aspx",
        "recipients": [e for e in [EMAIL_ZEYNEP] if e],
        "send_to_teams": True,
        "skip_unrelated": True,  # personel ve lisansüstü duyuruları gönderilmez
    },
    {
        "name": "GTÜ Siber Güvenlik MYO",
        "url": "https://www.gtu.edu.tr/kategori/4302/0/display.aspx",
        "recipients": [],  # Teams kanalına bildirim gidiyor, e-posta alıcısı yok
        "send_to_teams": True,
        "watch_content": True,  # sınav ve ders programları aynı bağlantıda güncelleniyor
    },
    {
        "name": "GTÜ Şehir ve Bölge Planlama",
        "url": "https://www.gtu.edu.tr/kategori/755/0/display.aspx",
        "recipients": [e for e in [EMAIL_ZEYNEP] if e],
        "send_to_teams": False,
    },
]

# İçeriği de izlenecek duyurular ("watch_content" açık sayfalarda, en yeni WATCH_LIMIT tanesi)
WATCH_TITLE = re.compile(r"sınav|program|derslik", re.IGNORECASE)
WATCH_LIMIT = 4
CONTENT_KEY = "_icerik"  # seen_announcements.json içinde: duyuru adresi -> son görülen satırlar

# Yalnızca personeli ilgilendiren duyurular ("skip_unrelated" açık sayfalarda bildirilmez).
# Kelimeler bilerek dar tutuldu: emin olunamayan duyuru gönderilir.
STAFF_TITLE = re.compile(
    r"öğretim (üyesi|elemanı|görevlisi) (alım|atama)|personel|memurlar|görevde yükselme|akademik teşvik"
    r"|yükseltme ve atama|şartname|banka promosyon|maaş ve banka|hizmet içi eğitim"
    r"|idare kurulu|idare faaliyet|performans programı"
    r"|bilimsel araştırma proje|\bbap\b|araştırma üniversite(si|leri) destek"
)
STUDENT_WORD = re.compile(r"öğrenci")  # "kısmi zamanlı öğrenci personel" gibi başlıklar elenmez
# Lisansüstü duyuruları da elenir. Lisansı da kapsayanlar ve bursiyer ilanları gönderilir.
GRADUATE_WORD = re.compile(r"lisans ?üstü|yüksek lisans|doktora")
GRADUATE_KEEP = re.compile(r"\blisans\b|önlisans|bursiyer")

BASE_URL = "https://www.gtu.edu.tr"
DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen_announcements.json")

# HTTP İstek Başlıkları
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
}


def load_seen_announcements() -> Tuple[Dict[str, List[str]], bool]:
    """Kayıtlı duyuruları diskten yükler."""
    if not os.path.exists(DATA_FILE):
        return {}, True

    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data, False
    except Exception as e:
        logger.error(f"Geçmiş duyuru dosyası okunurken hata oluştu: {e}")
        return {}, False


def save_seen_announcements(data: Dict[str, List[str]]) -> None:
    """Güncel duyuru listesini JSON dosyasına yazar."""
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        logger.info(f"Duyuru geçmişi '{DATA_FILE}' dosyasına kaydedildi.")
    except Exception as e:
        logger.error(f"Duyuru geçmişi kaydedilirken hata: {e}")


def fetch_announcements(page_url: str) -> List[Dict[str, str]]:
    """Verilen GTÜ duyuru sayfasını indirir ve duyuruları ayıklar."""
    logger.info(f"Sayfa taranıyor: {page_url}")
    try:
        response = requests.get(page_url, headers=HEADERS, timeout=20)
        response.raise_for_status()
    except requests.RequestException as e:
        logger.error(f"Sayfa indirilirken hata ({page_url}): {e}")
        return []

    soup = BeautifulSoup(response.text, "html.parser")
    announcements = []

    # GTÜ duyuru listesi yapısı: ul.list-disc li a
    links = soup.select("ul.list-disc li a")
    if not links:
        links = soup.select("li.hover\\:underline a") or soup.select("li a")

    if not links:
        pattern = re.compile(
            r'<li[^>]*class="[^"]*hover:underline[^"]*"[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            re.DOTALL | re.IGNORECASE,
        )
        for href, raw_title in pattern.findall(response.text):
            clean_title = re.sub(r'<[^>]+>', '', raw_title).strip()
            clean_href = href.strip()
            if clean_title and clean_href:
                announcements.append({
                    "title": clean_title,
                    "url": urljoin(BASE_URL, clean_href),
                })
        if announcements:
            logger.info(f"{page_url} adresinde regex ile {len(announcements)} adet duyuru bulundu.")
            return announcements

    for a in links:
        title = a.get_text(strip=True)
        raw_href = a.get("href", "").strip()

        if not title or not raw_href:
            continue

        full_url = urljoin(BASE_URL, raw_href)
        announcements.append({
            "title": title,
            "url": full_url,
        })

    logger.info(f"{page_url} adresinde {len(announcements)} adet duyuru bulundu.")
    return announcements


def is_unrelated(title: str) -> bool:
    """Başlık yalnızca personeli ya da lisansüstü öğrencilerini mi ilgilendiriyor?"""
    # Sitedeki bazı başlıklarda "i" harfi noktası ayrı bir karakter olarak yazılmış ("Öğreti̇m")
    text = " ".join(title.replace("İ", "i").replace("I", "ı").lower().replace("\u0307", "").split())
    if STAFF_TITLE.search(text) and not STUDENT_WORD.search(text):
        return True
    rest = GRADUATE_WORD.sub("", text)
    return rest != text and not GRADUATE_KEEP.search(rest)


def extract_content(page_html: str) -> List[str]:
    """Duyuru metnini satır satır döndürür; tablo satırları tek satır olur (ders | tarih | yer)."""
    box = BeautifulSoup(page_html, "html.parser").select_one("div.rich-text-content")
    if box is None:
        return []

    def clean(node) -> str:
        return " ".join(node.get_text(" ", strip=True).split())

    # Dosya olarak yüklenen programlar: bağlantı değişirse bu da bir güncellemedir
    links = [urljoin(BASE_URL, a["href"]) for a in box.find_all("a", href=True)]
    lines = []
    for row in box.find_all("tr"):
        cells = [clean(cell) for cell in row.find_all(["td", "th"])]
        lines.append(" | ".join(cell for cell in cells if cell))
    for table in box.find_all("table"):
        table.decompose()
    lines += [clean(p) for p in box.find_all(["p", "li", "h1", "h2", "h3", "h4"])] or [clean(box)]
    lines += links
    return [line for line in lines if line]


def describe_changes(old: List[str], new: List[str], limit: int = 8) -> List[str]:
    """İki sürüm arasındaki farkı okunur satırlara çevirir."""
    changes = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if op != "equal":
            changes += [f"Eski: {line}" for line in old[i1:i2]] + [f"Yeni: {line}" for line in new[j1:j2]]
    if len(changes) > limit:
        changes = changes[:limit] + [f"… ve {len(changes) - limit} satır daha"]
    return changes


def check_content(page: Dict, items: List[Dict[str, str]], known: Dict[str, List[str]],
                  smtp_user: str, smtp_pass: str) -> Dict[str, List[str]]:
    """Aynı bağlantıda güncellenen duyuruları bulur ve bildirir. Güncel içerik kaydını döndürür."""
    result = {}
    for item in [i for i in items if WATCH_TITLE.search(i["title"])][:WATCH_LIMIT]:
        url, old = item["url"], known.get(item["url"])
        try:
            response = requests.get(url, headers=HEADERS, timeout=20)
            response.raise_for_status()
            new = extract_content(response.text)
        except requests.RequestException as e:
            logger.error(f"Duyuru içeriği indirilirken hata ({url}): {e}")
            new = []
        if not new:  # hata ya da boş sayfa "her şey silindi" sayılmaz
            if old:
                result[url] = old
            continue

        result[url] = new
        if old is None or old == new:  # ilk kez görülen içerik sessizce kaydedilir
            continue

        logger.info(f"İçerik GÜNCELLENDİ: {item['title']}")
        title = f"{item['title']} GÜNCELLENDİ"
        changes = describe_changes(old, new)
        if page["recipients"]:
            body = build_announcement_email_html(page["name"], " • ".join([title] + changes), url)
            send_email(smtp_user, smtp_pass, page["recipients"], f"✏️ {page['name']}: {title}", body)
        if page.get("send_to_teams") and TEAMS_WEBHOOK_URL:
            send_teams_message(TEAMS_WEBHOOK_URL, page["name"], "\n\n".join([title] + changes), url)
    return result


def send_email(smtp_user: str, smtp_pass: str, recipients: List[str], subject: str, html_body: str) -> bool:
    """Gmail SMTP üzerinden şık HTML e-posta gönderir."""
    if not smtp_user or not smtp_pass or not recipients:
        logger.warning(f"E-posta bilgileri veya alıcı eksik. Alıcılar: {recipients}")
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"GTÜ Duyuru Takipçisi <{smtp_user}>"
    msg["To"] = ", ".join(recipients)

    msg.attach(MIMEText(html_body, "html", "utf-8"))

    # Önce SSL (Port 465), gerekirse TLS (Port 587) dener
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, recipients, msg.as_string())
        logger.info(f"E-posta başarıyla gönderildi: {recipients} -> {subject}")
        return True
    except Exception as e_ssl:
        logger.warning(f"SSL (465) ile gönderilemedi ({e_ssl}), TLS (587) deneniyor...")
        try:
            with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as server:
                server.starttls()
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_user, recipients, msg.as_string())
            logger.info(f"E-posta TLS (587) ile başarıyla gönderildi: {recipients} -> {subject}")
            return True
        except Exception as e_tls:
            logger.error(f"E-posta gönderim hatası: {e_tls}")
            return False


def build_announcement_email_html(page_name: str, title: str, url: str) -> str:
    """Yeni duyuru için modern ve duyarlı HTML e-posta şablonu."""
    safe_page = html.escape(page_name)
    safe_title = html.escape(title)
    safe_url = html.escape(url)

    return f"""\
<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{safe_title}</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
      background-color: #f3f4f6;
      margin: 0;
      padding: 24px;
      color: #1f2937;
    }}
    .email-card {{
      max-width: 580px;
      margin: 0 auto;
      background: #ffffff;
      border-radius: 12px;
      overflow: hidden;
      box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1), 0 2px 4px -1px rgba(0, 0, 0, 0.06);
      border: 1px solid #e5e7eb;
    }}
    .header {{
      background: linear-gradient(135deg, #1e3a8a 0%, #1e40af 100%);
      color: #ffffff;
      padding: 22px 28px;
    }}
    .header h1 {{
      margin: 0;
      font-size: 18px;
      font-weight: 700;
    }}
    .content {{
      padding: 28px;
    }}
    .tag {{
      display: inline-block;
      background-color: #dbeafe;
      color: #1e40af;
      font-size: 12px;
      font-weight: 700;
      padding: 4px 12px;
      border-radius: 9999px;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      margin-bottom: 16px;
    }}
    .announcement-title {{
      font-size: 17px;
      font-weight: 700;
      line-height: 1.5;
      color: #111827;
      margin: 0 0 24px 0;
    }}
    .btn {{
      display: inline-block;
      background-color: #dc2626;
      color: #ffffff !important;
      text-decoration: none;
      font-weight: 600;
      font-size: 14px;
      padding: 12px 24px;
      border-radius: 8px;
    }}
    .footer {{
      background-color: #f9fafb;
      padding: 16px 28px;
      font-size: 12px;
      color: #6b7280;
      border-top: 1px solid #f3f4f6;
      text-align: center;
    }}
  </style>
</head>
<body>
  <div class="email-card">
    <div class="header">
      <h1>🎓 Gebze Teknik Üniversitesi Duyuru Takibi</h1>
    </div>
    <div class="content">
      <div class="tag">{safe_page}</div>
      <div class="announcement-title">{safe_title}</div>
      <div>
        <a href="{safe_url}" class="btn" target="_blank">Duyuruyu Görüntüle &rarr;</a>
      </div>
    </div>
    <div class="footer">
      Bu bildirim GTÜ Duyuru Otomasyonu tarafından otomatik olarak gönderilmiştir.
    </div>
  </div>
</body>
</html>
"""


def build_welcome_email_html(page_name: str) -> str:
    """Yeni bir sayfa takibe eklendiğinde gönderilen teyit e-postası."""
    safe_page = html.escape(page_name)
    return f"""\
<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8">
  <title>GTÜ Duyuru Takibi Aktif Edildi</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background-color: #f3f4f6; padding: 24px; color: #1f2937; }}
    .email-card {{ max-width: 580px; margin: 0 auto; background: #ffffff; border-radius: 12px; overflow: hidden; border: 1px solid #e5e7eb; }}
    .header {{ background: #1e3a8a; color: #ffffff; padding: 22px; text-align: center; }}
    .header h2 {{ margin: 0; font-size: 18px; }}
    .content {{ padding: 28px; line-height: 1.6; }}
    .footer {{ background: #f9fafb; padding: 16px; font-size: 12px; color: #6b7280; text-align: center; border-top: 1px solid #f3f4f6; }}
  </style>
</head>
<body>
  <div class="email-card">
    <div class="header">
      <h2>🎉 GTÜ Duyuru Takibi Aktif Edildi!</h2>
    </div>
    <div class="content">
      <p>Merhaba,</p>
      <p><b>{safe_page}</b> sayfası için e-posta bildirim sisteminiz başarıyla devreye alındı.</p>
      <p>Okul web sitesinde bu kategoriye yeni bir duyuru eklendiğinde doğrudan bu adrese bilgilendirme e-postası iletilecektir.</p>
    </div>
    <div class="footer">
      GTÜ Duyuru Otomasyon Sistemi
    </div>
  </div>
</body>
</html>
"""


def send_teams_message(webhook_url: str, page_name: str, title: str, url: str) -> bool:
    """Microsoft Teams kanalına Adaptive Card veya MessageCard formatında bildirim gönderir."""
    if not webhook_url:
        return False

    # 1. Modern Teams Workflows (Power Automate) için Adaptive Card formatı
    adaptive_card_payload = {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": [
                        {
                            "type": "TextBlock",
                            "size": "Medium",
                            "weight": "Bolder",
                            "color": "Accent",
                            "text": f"📢 {page_name}"
                        },
                        {
                            "type": "TextBlock",
                            "size": "Default",
                            "weight": "Bolder",
                            "text": title,
                            "wrap": True
                        }
                    ],
                    "actions": [
                        {
                            "type": "Action.OpenUrl",
                            "title": "Duyuruyu Görüntüle ↗",
                            "url": url
                        }
                    ]
                }
            }
        ]
    }

    # 2. Klasik Connector / Webhook için MessageCard formatı
    message_card_payload = {
        "@type": "MessageCard",
        "@context": "http://schema.org/extensions",
        "themeColor": "0076D7",
        "summary": f"{page_name}: {title}",
        "sections": [{
            "activityTitle": f"📢 {page_name}",
            "activitySubtitle": title,
            "potentialAction": [{
                "@type": "OpenUri",
                "name": "Duyuruyu Görüntüle",
                "targets": [{"os": "default", "uri": url}]
            }]
        }]
    }

    headers = {"Content-Type": "application/json"}

    try:
        # Önce Adaptive Card dener (Modern Teams)
        res = requests.post(webhook_url, json=adaptive_card_payload, headers=headers, timeout=15)
        if res.status_code in (200, 202):
            logger.info(f"Teams bildirimi iletildi (Adaptive Card): {title}")
            return True

        # Desteklenmiyorsa MessageCard dener
        res2 = requests.post(webhook_url, json=message_card_payload, headers=headers, timeout=15)
        if res2.status_code in (200, 202):
            logger.info(f"Teams bildirimi iletildi (MessageCard): {title}")
            return True

        # En son düz metin dener
        res3 = requests.post(
            webhook_url,
            json={"text": f"📢 **{page_name}**\n\n📌 **{title}**\n\n🔗 [Duyuruyu Görüntüle]({url})"},
            headers=headers,
            timeout=15,
        )
        if res3.status_code in (200, 202):
            logger.info(f"Teams bildirimi iletildi (Plain Text): {title}")
            return True

        logger.error(f"Teams webhook hatası (HTTP {res.status_code}): {res.text}")
        return False
    except Exception as e:
        logger.error(f"Teams mesajı gönderilemedi: {e}")
        return False


def main():
    smtp_user = os.getenv("GMAIL_USER") or os.getenv("SMTP_EMAIL", "").strip()
    smtp_pass = os.getenv("GMAIL_APP_PASSWORD") or os.getenv("SMTP_PASSWORD", "").strip()

    is_test_siber = (
        "--test-siber" in sys.argv
        or os.getenv("TEST_SIBER", "").strip().lower() in ("true", "1", "yes")
    )

    if is_test_siber:
        logger.info("🧪 Test Modu Aktif: Sadece Siber Güvenlik MYO için test gönderiliyor...")
        siber_page = next((p for p in PAGES if "Siber" in p["name"]), None)
        if siber_page:
            items = fetch_announcements(siber_page["url"])
            if items:
                sample = items[0]
                logger.info(f"Test için seçilen güncel duyuru: {sample['title']}")
                subject = f"🧪 [TEST] {siber_page['name']}: {sample['title']}"
                html_body = build_announcement_email_html(
                    siber_page["name"],
                    f"[TEST BİLDİRİMİ] {sample['title']}",
                    sample["url"],
                )

                # E-posta testi (eğer alıcı tanımlıysa)
                if siber_page.get("recipients"):
                    send_email(smtp_user, smtp_pass, siber_page["recipients"], subject, html_body)

                # Teams testi
                if TEAMS_WEBHOOK_URL:
                    send_teams_message(TEAMS_WEBHOOK_URL, f"🧪 [TEST] {siber_page['name']}", sample["title"], sample["url"])
                else:
                    logger.warning("TEAMS_WEBHOOK_URL tanımlı değil, Teams mesajı gönderilemedi.")

                logger.info("🧪 Siber Güvenlik MYO test bildirimi tamamlandı!")
            else:
                logger.error("Siber Güvenlik duyuruları çekilemedi!")
        return

    seen_data, _ = load_seen_announcements()
    total_new_announcements = 0
    updated_seen_data = dict(seen_data)

    for page in PAGES:
        page_name = page["name"]
        page_url = page["url"]
        recipients = page["recipients"]
        send_to_teams = page.get("send_to_teams", False)

        current_items = fetch_announcements(page_url)
        if not current_items:
            continue

        # Eğer bu sayfa ilk kez taranıyorsa (örn: yeni eklenen Şehir ve Bölge Planlama):
        if page_url not in seen_data:
            logger.info(f"'{page_name}' ilk kez taranıyor. Mevcut duyurular kaydediliyor (anti-spam)...")
            updated_seen_data[page_url] = [item["url"] for item in current_items]
            # Sadece hoş geldiniz / aktif edildi maili gönder
            if recipients:
                welcome_subject = f"✅ {page_name} - Duyuru Takibi Başlatıldı"
                welcome_html = build_welcome_email_html(page_name)
                send_email(smtp_user, smtp_pass, recipients, welcome_subject, welcome_html)
            continue

        seen_urls = set(seen_data.get(page_url, []))
        new_items = [item for item in current_items if item["url"] not in seen_urls]

        if new_items:
            logger.info(f"'{page_name}' için {len(new_items)} YENİ duyuru bulundu!")
            # Eski tarihliden yeniye doğru gönder
            for item in reversed(new_items):
                if page.get("skip_unrelated") and is_unrelated(item["title"]):
                    logger.info(f"İlgisiz duyuru, bildirilmedi: {item['title']}")
                    continue

                subject = f"📢 {page_name}: {item['title']}"
                html_body = build_announcement_email_html(page_name, item["title"], item["url"])

                # E-posta bildirimi gönder (eğer alıcı tanımlıysa)
                if recipients:
                    send_email(smtp_user, smtp_pass, recipients, subject, html_body)

                # Teams kanalına bildirim gönder
                if send_to_teams and TEAMS_WEBHOOK_URL:
                    send_teams_message(TEAMS_WEBHOOK_URL, page_name, item["title"], item["url"])

                total_new_announcements += 1
                time.sleep(1)

            all_page_urls = list(dict.fromkeys([item["url"] for item in current_items] + list(seen_urls)))
            updated_seen_data[page_url] = all_page_urls
        else:
            logger.info(f"'{page_name}' için yeni duyuru yok.")

        if page.get("watch_content"):
            contents = dict(updated_seen_data.get(CONTENT_KEY, {}))
            contents.update(check_content(page, current_items, contents, smtp_user, smtp_pass))
            updated_seen_data[CONTENT_KEY] = contents

    if updated_seen_data != seen_data:
        save_seen_announcements(updated_seen_data)
        logger.info(f"İşlem tamamlandı, veriler güncellendi (Yeni duyuru: {total_new_announcements}).")
    else:
        logger.info("Herhangi bir değişiklik olmadı.")


if __name__ == "__main__":
    main()
