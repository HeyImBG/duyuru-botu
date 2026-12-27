"""Çalıştırma: python -m unittest -v (ağ, e-posta ve Teams kullanmaz)"""
import json
import os
import tempfile
import unittest
from unittest import mock

import tracker

URL = "https://www.gtu.edu.tr/tr/icerik/4302/1/display.aspx"
SIBER = next(p for p in tracker.PAGES if p.get("watch_content"))


def page(place, version="v3"):
    return (f'<nav><p>Menü</p></nav><div class="rich-text-content"><table><tr><td><p>SGM 101</p></td>'
            f"<td><p>4 Ocak 2027</p><p>10:00 - 12:00</p></td><td><p>{place}</p></td></tr>"
            f"<tr><td>SGM 103</td><td>11 Ocak 2027</td><td>Derslik 5</td></tr></table><p>{version}</p></div>"
            "<span>Son güncelleme: 27 Aralık 2026</span>")


class Reply:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


class ContentTest(unittest.TestCase):
    def check(self, reply, known):
        get = mock.Mock(side_effect=reply) if isinstance(reply, Exception) else mock.Mock(return_value=Reply(reply))
        items = [{"title": "Final Sınav Programı", "url": URL}, {"title": "Temsilci Seçimi", "url": URL + "2"}]
        with mock.patch.object(tracker.requests, "get", get), \
             mock.patch.object(tracker, "TEAMS_WEBHOOK_URL", "x"), \
             mock.patch.object(tracker, "send_teams_message") as teams:
            return tracker.check_content(SIBER, items, known, "", ""), teams

    def test_changed_place_is_reported_with_old_and_new_row(self):
        known, teams = self.check(page("Lab 2"), {})
        teams.assert_not_called()  # ilk görüş sessiz
        self.assertEqual(list(known), [URL])  # yalnızca program duyurusu izlenir
        known, teams = self.check(page("Amfi 2", "v4"), known)
        teams.assert_called_once()
        text = teams.call_args.args[2]
        self.assertIn("Eski: SGM 101 | 4 Ocak 2027 10:00 - 12:00 | Lab 2", text)
        self.assertIn("Yeni: SGM 101 | 4 Ocak 2027 10:00 - 12:00 | Amfi 2", text)
        self.assertNotIn("SGM 103", text)
        self.check(page("Amfi 2", "v4"), known)[1].assert_not_called()

    def test_link_inside_a_table_counts(self):
        text = '<div class="rich-text-content"><table><tr><td><a href="/fileman/v2.pdf">Program</a></td></tr></table></div>'
        self.assertEqual(tracker.extract_content(text), ["Program", "https://www.gtu.edu.tr/fileman/v2.pdf"])

    def test_error_or_empty_page_keeps_old_content(self):
        known, _ = self.check(page("Lab 2"), {})
        for reply in (tracker.requests.ConnectionError("yok"), "<html></html>"):
            after, teams = self.check(reply, known)
            self.assertEqual(after, known)
            teams.assert_not_called()

    def test_main_keeps_link_history_and_stores_content(self):
        items = [{"title": "Final Sınav Programı", "url": URL}]
        with tempfile.TemporaryDirectory() as d:
            data = os.path.join(d, "seen.json")
            with open(data, "w") as f:
                json.dump({p["url"]: [URL] for p in tracker.PAGES}, f)
            with mock.patch.object(tracker, "DATA_FILE", data), mock.patch("sys.argv", ["tracker.py"]), \
                 mock.patch.object(tracker, "fetch_announcements", return_value=items), \
                 mock.patch.object(tracker.requests, "get", return_value=Reply(page("Lab 2"))), \
                 mock.patch.object(tracker, "send_teams_message") as teams, \
                 mock.patch.object(tracker, "send_email") as mail:
                tracker.main()
            saved = json.load(open(data))
        teams.assert_not_called()
        mail.assert_not_called()
        self.assertEqual(saved[SIBER["url"]], [URL])
        self.assertIn(URL, saved[tracker.CONTENT_KEY])


class UnrelatedFilterTest(unittest.TestCase):
    def test_staff_titles_are_skipped(self):
        for title in ("Öğretim Üyesi Alım İlanı (25.12.2026)", "Öğreti\u0307m Elemanı Alım İlanı Ön Değerlendi\u0307rme Sonuçları",
                      "ÖĞRETİM ÜYESİ ALIM İLANI", "Öğretim Elemanı Atamalarına İlişkin İstenilen Belgeler",
                      "Sözleşmeli Personel Alım İlanı", "2026 Yılı Bilimsel Araştırma Proje Çağrısı"):
            self.assertTrue(tracker.is_unrelated(title), title)

    def test_graduate_titles_are_skipped(self):
        for title in ("2026-2027 Bahar Dönemi Lisansüstü Başvurusu", "Lisansüstü Giriş Sınavı (Mülakat Sınavı) Hakkı Kazananlar",
                      "2024-2025 Bahar Dönemi Lisansüstü Öğrenci Başvuruları", "Doktora Sonrası Araştırmacı Çağrısı"):
            self.assertTrue(tracker.is_unrelated(title), title)
        for title in ("TÜBİTAK 3501 Projesi Kapsamında Yüksek Lisans Bursiyeri Alımı", "TÜBİTAK 3501 Kari\u0307yer Bursi\u0307yer Alım İlanı",
                      "Lisans ve Lisansüstü Kayıt Yenileme", "Lisans Af Yatay Geçiş Duyurusu"):
            self.assertFalse(tracker.is_unrelated(title), title)

    def test_student_titles_are_sent(self):
        for title in ("GTÜ Erasmus Yabancı Dil Sınavı", "2026 - 2027 Burs Duyurusu", "2026 Yılı İŞKUR Gençlik Programı Sonuçları",
                      "12 Ocak 2026 Tarihli Sınavların Ertelenmesi Hakkında", "Öğretim Elemanı Değerlendirme Anketi",
                      "Kısmi Zamanlı Öğrenci Personel Alımı", "TÜBİTAK 2209-A ve 2209-B Başvuru Sonuçları Açıklandı"):
            self.assertFalse(tracker.is_unrelated(title), title)

    def test_skipped_title_is_not_sent_but_remembered(self):
        genel = next(p for p in tracker.PAGES if p.get("skip_unrelated"))
        items = [{"title": "Öğretim Üyesi Alım İlanı", "url": URL + "a"}, {"title": "Burs Duyurusu", "url": URL + "b"}]
        with tempfile.TemporaryDirectory() as d:
            data = os.path.join(d, "seen.json")
            with open(data, "w") as f:
                json.dump({genel["url"]: []}, f)
            with mock.patch.object(tracker, "DATA_FILE", data), mock.patch("sys.argv", ["tracker.py"]), \
                 mock.patch.object(tracker, "PAGES", [genel]), mock.patch.object(tracker.time, "sleep"), \
                 mock.patch.object(tracker, "TEAMS_WEBHOOK_URL", "x"), \
                 mock.patch.object(tracker, "fetch_announcements", return_value=items), \
                 mock.patch.object(tracker, "send_email"), \
                 mock.patch.object(tracker, "send_teams_message") as teams:
                tracker.main()
            saved = json.load(open(data))
        self.assertEqual([c.args[2] for c in teams.call_args_list], ["Burs Duyurusu"])
        self.assertEqual(len(saved[genel["url"]]), 2)


if __name__ == "__main__":
    unittest.main()
