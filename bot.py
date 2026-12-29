#!/usr/bin/env python3
"""YTÜ OBS not takip botu.

Modlar:
  discover : login/menü/not sayfalarının HTML + ekran görüntülerini out/discover'a kaydeder.
  run      : giriş yapar, notları çeker, önceki notlarla karşılaştırır, Telegram'a bildirir.

Gizli bilgiler env'den gelir: OBS_USER, OBS_PASS, TG_TOKEN, TG_CHAT_ID. Hiçbiri loglanmaz.
"""
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from collections import Counter

from PIL import Image, ImageFilter, ImageOps

# --------------------------------------------------------------------------
# Ayarlar. Discover çıktısına bakarak buradaki SELECTORS kesinleşti.
# None = sezgisel (heuristic) bulma kullanılır.
# --------------------------------------------------------------------------
BASE_URL = "https://obs.yildiz.edu.tr/oibs/std/"
LOGIN_URL = BASE_URL

SELECTORS = {
    "username": "#txtParamT01",
    "password": "#txtParamT02",
    "captcha_img": "#imgCaptchaImg",
    "captcha_input": "#txtSecCode",
    "submit": "#btnLogin",
    "logged_in": None,  # giriş sonrası görünen bir element; None ise "şifre alanı yok" kontrolü
}


OUT_DIR = Path(os.environ.get("OUT_DIR", "out"))
STATE_DIR = Path(os.environ.get("STATE_DIR", "state"))
GRADES_FILE = STATE_DIR / "grades.json"
STATUS_FILE = STATE_DIR / "status.json"

MAX_LOGIN_ATTEMPTS = 8
FAIL_ALERT_THRESHOLD = 3
NAV_TIMEOUT = 45_000


def log(msg):
    print(msg, flush=True)


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------
def telegram(text, html=False):
    token, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not token or not chat:
        log("Telegram bilgileri yok, mesaj atlanıyor.")
        return False
    ok = True
    chunks = [text[i:i + 3800] for i in range(0, len(text), 3800)] or [""]
    for chunk in chunks:
        params = {"chat_id": chat, "text": chunk}
        if html:
            params["parse_mode"] = "HTML"
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        try:
            urllib.request.urlopen(req, timeout=30).read()
        except urllib.error.HTTPError as e:
            # URL token içerdiği için exception metnini değil, sadece Telegram'ın açıklamasını basıyoruz
            try:
                desc = json.loads(e.read().decode()).get("description", "")
            except Exception:
                desc = ""
            log(f"Telegram gönderimi başarısız: HTTP {e.code} {desc}")
            ok = False
        except Exception as e:
            log(f"Telegram gönderimi başarısız ({type(e).__name__}).")
            ok = False
    return ok


# --------------------------------------------------------------------------
# Captcha
# --------------------------------------------------------------------------
# OBS captcha'sı: gri "A + B = ?" yazısı, renkli gürültü çizgileri/daireler, sağda hoparlör ikonu.
CAPTCHA_CROP = 0.84          # sağdaki hoparlör ikonunu kes
CAPTCHA_MIN_VOTES = 6        # bu kadar varyant aynı sonucu vermezse gönderme, sayfayı yenile
CAPTCHA_MIN_MARGIN = 2       # birinci ile ikinci sonuç arasındaki en az oy farkı
CAPTCHA_MASKS = [(30, 170), (30, 185), (40, 170), (40, 185)]   # (max doygunluk, max parlaklık)
CAPTCHA_VARIANTS = [(sc, dil, bl) for sc in (3, 4) for dil in (0, 3) for bl in (0, 2)]


def captcha_mask(src: Path, sat: int, lum: int, min_size: int = 8):
    """Gri ton maske: sadece doygunluğu düşük ve koyu pikseller (yazı) siyah kalır,
    renkli gürültü atılır; küçük bağlı bileşenler (nokta gürültüsü) silinir."""
    im = Image.open(src).convert("RGB")
    im = im.crop((0, 0, int(im.width * CAPTCHA_CROP), im.height))
    w, h = im.size
    px = im.load()
    on = [[False] * w for _ in range(h)]
    for y in range(h):
        for x in range(w):
            r, g, b = px[x, y]
            on[y][x] = max(r, g, b) - min(r, g, b) <= sat and (r + g + b) / 3 <= lum
    seen = [[False] * w for _ in range(h)]
    out = Image.new("L", (w, h), 255)
    o = out.load()
    for y in range(h):
        for x in range(w):
            if not on[y][x] or seen[y][x]:
                continue
            stack, comp = [(x, y)], []
            seen[y][x] = True
            while stack:
                cx, cy = stack.pop()
                comp.append((cx, cy))
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        nx, ny = cx + dx, cy + dy
                        if 0 <= nx < w and 0 <= ny < h and on[ny][nx] and not seen[ny][nx]:
                            seen[ny][nx] = True
                            stack.append((nx, ny))
            if len(comp) >= min_size:
                for cx, cy in comp:
                    o[cx, cy] = 0
    return out


def captcha_variant(mask, scale, dilate, blur):
    """Büyütme (3x/4x), isteğe bağlı yumuşatma, threshold ve kalınlaştırma."""
    m = mask.resize((mask.width * scale, mask.height * scale),
                    Image.NEAREST if blur else Image.LANCZOS)
    if blur:
        m = m.filter(ImageFilter.GaussianBlur(blur))
    m = m.point(lambda p: 255 if p > 128 else 0)
    if dilate:
        m = m.filter(ImageFilter.MinFilter(dilate))
    return ImageOps.expand(m, border=20, fill=255)


def _tesseract(path: Path):
    r = subprocess.run(
        ["tesseract", str(path), "stdout", "--psm", "7",
         "-c", "tessedit_char_whitelist=0123456789+=?"],
        capture_output=True, text=True, timeout=30)
    return r.stdout.strip()


def solve_captcha(src: Path, work: Path, keep_debug=False):
    """Birden çok ön işleme varyantını OCR'lar, 'A+B' sonuçlarını oylar.
    (özet_metin, toplam|None) döndürür; oy yetersizse toplam None."""
    votes = Counter()
    tmp = work / "_variant.png"
    for i, (sat, lum) in enumerate(CAPTCHA_MASKS):
        mask = captcha_mask(src, sat, lum)
        for j, (sc, dil, bl) in enumerate(CAPTCHA_VARIANTS):
            captcha_variant(mask, sc, dil, bl).save(tmp)
            if keep_debug and i == 0 and j == 0:
                captcha_variant(mask, sc, dil, bl).save(src.with_name(src.stem + "_processed.png"))
            # İkinci sayı her zaman tek haneli (gözlenen tüm captcha'larda); "= ?" bazen rakam
            # okunduğu için ("25+67") yalnızca ilk haneyi al.
            m = re.search(r"(\d{1,2})\+(\d)", _tesseract(tmp))
            if m:
                votes[(int(m.group(1)), int(m.group(2)))] += 1
    tmp.unlink(missing_ok=True)
    top = votes.most_common(2)
    desc = ", ".join(f"{a}+{b}:{n}" for (a, b), n in top) or "okunamadı"
    if not top or top[0][1] < CAPTCHA_MIN_VOTES or (len(top) > 1 and top[0][1] - top[1][1] < CAPTCHA_MIN_MARGIN):
        return desc, None
    a, b = top[0][0]
    return desc, a + b


# --------------------------------------------------------------------------
# Sayfa yardımcıları
# --------------------------------------------------------------------------
def save_page(page, name, folder):
    folder.mkdir(parents=True, exist_ok=True)
    try:
        (folder / f"{name}.html").write_text(page.content(), encoding="utf-8")
    except Exception as e:
        log(f"{name}: html alınamadı ({type(e).__name__})")
    try:
        page.screenshot(path=str(folder / f"{name}.png"), full_page=True)
    except Exception as e:
        log(f"{name}: screenshot alınamadı ({type(e).__name__})")
    # iframe'ler (eski OBS sayfaları sık kullanır)
    for i, fr in enumerate(page.frames[1:], 1):
        try:
            (folder / f"{name}_frame{i}.html").write_text(
                f"<!-- frame url: {fr.url} -->\n" + fr.content(), encoding="utf-8")
        except Exception:
            pass


def _loc(page, key, fallback):
    return page.locator(SELECTORS[key] or fallback).first


def find_login_fields(page):
    pw = _loc(page, "password", "input[type=password]:visible")
    if SELECTORS["username"] and SELECTORS["captcha_input"]:
        return _loc(page, "username", ""), pw, _loc(page, "captcha_input", "")
    inputs = page.locator(
        "input:visible:not([type=hidden]):not([type=password]):not([type=submit])"
        ":not([type=button]):not([type=checkbox]):not([type=image])")
    n = inputs.count()
    if n == 0:
        raise RuntimeError("Login sayfasında text input bulunamadı")
    user = _loc(page, "username", "") if SELECTORS["username"] else inputs.nth(0)
    cap = None
    for i in range(n):
        attrs = " ".join(filter(None, [inputs.nth(i).get_attribute("id"),
                                       inputs.nth(i).get_attribute("name")]))
        if re.search(r"captcha|guvenlik|güvenlik|kod|code|security|image", attrs, re.I):
            cap = inputs.nth(i)
            break
    if SELECTORS["captcha_input"]:
        cap = _loc(page, "captcha_input", "")
    if cap is None:
        cap = inputs.nth(n - 1)
    return user, pw, cap


def find_captcha_img(page):
    if SELECTORS["captcha_img"]:
        return page.locator(SELECTORS["captcha_img"]).first
    imgs = page.locator("img:visible")
    best = None
    for i in range(imgs.count()):
        el = imgs.nth(i)
        desc = " ".join(filter(None, [el.get_attribute("src"), el.get_attribute("id"),
                                      el.get_attribute("alt"), el.get_attribute("class")]))
        if re.search(r"captcha|guvenlik|güvenlik|security|kod|code|image\.aspx|verify", desc, re.I):
            return el
        box = el.bounding_box()
        if box and box["width"] < 300 and box["height"] < 120 and best is None:
            best = el
    if best is None:
        raise RuntimeError("Captcha resmi bulunamadı")
    return best


def login_form_present(page):
    return page.locator(SELECTORS["password"] or "input[type=password]:visible").count() > 0


def is_logged_in(page):
    if SELECTORS["logged_in"]:
        return page.locator(SELECTORS["logged_in"]).count() > 0
    return not login_form_present(page)


def settle(page):
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except Exception:
        pass


def fill_field(el, value):
    """OBS alanları onfocus'a kadar readonly; kilidi kaldırıp doldur."""
    el.evaluate("e => { e.removeAttribute('readonly'); e.readOnly = false; }")
    el.click()
    el.fill(value)


def login(page, discover_dir=None):
    """Captcha çözerek giriş yapar. discover_dir verilirse her denemenin captcha'sını kaydeder."""
    user, pw_ = os.environ["OBS_USER"], os.environ["OBS_PASS"]
    for attempt in range(1, MAX_LOGIN_ATTEMPTS + 1):
        page.goto(LOGIN_URL, timeout=NAV_TIMEOUT)  # her denemede sayfayı yenile
        settle(page)
        if is_logged_in(page) and not login_form_present(page):
            log("Zaten giriş yapılmış görünüyor.")
            return True
        try:
            u_el, p_el, c_el = find_login_fields(page)
            img_el = find_captcha_img(page)
            work = (discover_dir or OUT_DIR / "tmp")
            work.mkdir(parents=True, exist_ok=True)
            raw_png = work / f"captcha_{attempt}.png"
            img_el.screenshot(path=str(raw_png))
            raw, total = solve_captcha(raw_png, work, keep_debug=bool(discover_dir))
        except Exception as e:
            log(f"Deneme {attempt}: login alanları/captcha hatası: {type(e).__name__}: {str(e).splitlines()[0]}")
            continue
        log(f"Deneme {attempt}: OCR oyları [{raw}] toplam={total}")
        if discover_dir:
            (discover_dir / f"captcha_{attempt}.txt").write_text(f"votes={raw} sum={total}\n")
        else:
            raw_png.unlink(missing_ok=True)
        if total is None:
            continue
        fill_field(u_el, user)
        fill_field(p_el, pw_)
        fill_field(c_el, str(total))
        if SELECTORS["submit"] or page.locator("button[type=submit], input[type=submit]").count():
            _loc(page, "submit", "button[type=submit], input[type=submit]").click()
        else:
            c_el.press("Enter")
        settle(page)
        if is_logged_in(page):
            log(f"Giriş başarılı (deneme {attempt}).")
            return True
        msg = login_error_text(page)
        log(f"Deneme {attempt}: giriş başarısız. Sayfa mesajı: {msg!r}")
        if discover_dir:
            save_page(page, f"login_fail_{attempt}", discover_dir)
        if re.search(r"şifre|parola|kullanıcı|kilit|bloke", msg, re.I) and \
                not re.search(r"güvenlik|kod", msg, re.I):
            log("Kimlik bilgisi hatası görünüyor; hesap kilitlenmesin diye tekrar denenmiyor.")
            return False
    return False


def login_error_text(page):
    parts = []
    for sel in ("#lblSonuclar", "#UtModal_message", "#UtModal_msgBox"):
        try:
            loc = page.locator(sel)
            if loc.count():
                t = loc.first.inner_text(timeout=2000).strip()
                if t:
                    parts.append(t)
        except Exception:
            pass
    return " | ".join(parts)[:300]


NOTES_MENU_TEXT = "Not Listesi"   # Ders ve Dönem İşlemleri > Not Listesi
NOTES_HREF_JS = """(label) => {
  for (const a of document.querySelectorAll('a.nav-link')) {
    const p = a.querySelector('p');
    if (p && p.textContent.trim() === label) {
      const m = (a.getAttribute('onclick') || '').match(/'(\\/oibs\\/[^']+)'/);
      if (m) return m[1];
    }
  }
  return null;
}"""


def notes_frame(page):
    return page.frame(name="IFRAME1")


class SurveyRequired(Exception):
    """OBS, notları göstermeden önce ders değerlendirme anketinin doldurulmasını istiyor."""


class SurveyFillError(Exception):
    """Anket otomatik doldurulamadı (yapı tanınmadı); hiçbir şey gönderilmedi."""


# Ders değerlendirme anketini otomatik doldurma (her soruya "Kesinlikle katılıyorum").
# Yalnızca AUTO_SURVEY=1 iken; workflow bunu sadece asıl repo'da varsayılan olarak açar.
AUTO_SURVEY = os.environ.get("AUTO_SURVEY", "0") == "1"
SURVEY_TARGET = "kesinlikle katılıyorum"
SURVEY_SUBMIT_RE = r"kaydet|gönder|tamamla|bitir|onayla|sonraki|ileri|devam"
SURVEY_START_RE = r"değerlendir|ankete|doldur|başla"
SURVEY_AVOID_RE = r"iptal|vazgeç|geri|çıkış|temizle|sıfırla"

SURVEY_JS = """(target) => {
  const norm = s => (s || '').replace(/İ/g, 'i').replace(/I/g, 'ı').toLowerCase()
                             .replace(/\\s+/g, ' ').trim();
  const radios = [...document.querySelectorAll('input[type=radio]')]
      .filter(r => !r.disabled && r.offsetParent !== null);
  const onlyRadio = (el, r) => el && el.querySelectorAll('input[type=radio]').length === 1;
  const labelsOf = r => {
    const t = [];
    if (r.id) { const l = document.querySelector('label[for="' + CSS.escape(r.id) + '"]'); if (l) t.push(l.innerText); }
    const pl = r.closest('label'); if (onlyRadio(pl)) t.push(pl.innerText);
    if (r.title) t.push(r.title);
    if (r.getAttribute('aria-label')) t.push(r.getAttribute('aria-label'));
    const n = r.nextSibling; if (n && n.nodeType === 3) t.push(n.textContent);
    const cell = r.closest('td,th');
    if (onlyRadio(cell)) {
      t.push(cell.innerText);
      const row = cell.parentElement, table = cell.closest('table');
      const idx = [...row.cells].indexOf(cell);
      if (table) for (const hr of [...table.rows].slice(0, 4)) {
        if (hr !== row && hr.cells.length === row.cells.length) { t.push(hr.cells[idx].innerText); break; }
      }
    }
    return t.map(norm).filter(Boolean);
  };
  const groups = {};
  radios.forEach((r, i) => {
    r.setAttribute('data-obsbot-r', String(i));
    const k = r.name || ('_' + i);
    (groups[k] = groups[k] || []).push({i, checked: r.checked, labels: labelsOf(r)});
  });
  return Object.entries(groups).map(([name, opts]) => {
    const pick = opts.find(o => o.labels.some(l => l.includes(target)));
    return {name, n: opts.length, pick: pick ? pick.i : null, done: pick ? pick.checked : false,
            labels: [...new Set(opts.map(o => o.labels[0] || '?'))]};
  });
}"""

CLICKABLE_JS = """([want, avoid]) => {
  const norm = s => (s || '').replace(/İ/g, 'i').replace(/I/g, 'ı').toLowerCase().replace(/\\s+/g, ' ').trim();
  const els = [...document.querySelectorAll('button, input[type=submit], input[type=button], a')]
      .filter(e => e.offsetParent !== null && !e.disabled);
  const texts = els.map(e => norm(e.innerText || e.value || e.title || ''));
  const i = texts.findIndex(t => t && new RegExp(want).test(t) && !new RegExp(avoid).test(t));
  if (i >= 0) els[i].setAttribute('data-obsbot-b', '1');
  return {found: i >= 0, text: i >= 0 ? texts[i] : null, all: texts.filter(Boolean).slice(0, 15)};
}"""


def _survey_signature(groups):
    return tuple(sorted((g["name"], g["n"]) for g in groups))


def _click_marked(fr, selector):
    fr.locator(selector).first.click(force=True)
    try:
        fr.wait_for_load_state("load", timeout=10_000)
    except Exception:
        pass
    fr.page.wait_for_timeout(400)


def fill_survey_page(fr):
    """Mevcut anket sayfasındaki tüm soruları 'Kesinlikle katılıyorum' yapıp gönderir.
    Bir soruda bile bu şık bulunamazsa hiçbir şey göndermeden SurveyFillError atar."""
    groups = fr.evaluate(SURVEY_JS, SURVEY_TARGET)
    if not groups:
        btn = fr.evaluate(CLICKABLE_JS, [SURVEY_START_RE, SURVEY_AVOID_RE])
        if btn["found"]:
            log(f"Anket listesi: '{btn['text']}' tıklanıyor.")
            _click_marked(fr, "[data-obsbot-b]")
            return "opened"
        raise SurveyFillError(f"soru bulunamadı; butonlar={btn['all']}")
    missing = [g for g in groups if g["pick"] is None]
    if missing:
        raise SurveyFillError(f"{len(missing)}/{len(groups)} soruda '{SURVEY_TARGET}' şıkkı yok; "
                              f"örnek şıklar={missing[0]['labels'][:8]}")
    log(f"Anket: {len(groups)} soru dolduruluyor.")
    for _ in range(len(groups) + 5):     # autopostback sayfayı yenileyebilir: her seferinde yeniden oku
        todo = [g for g in fr.evaluate(SURVEY_JS, SURVEY_TARGET) if not g["done"]]
        if not todo:
            break
        if todo[0]["pick"] is None:
            raise SurveyFillError("soru yapısı doldururken değişti")
        _click_marked(fr, f'[data-obsbot-r="{todo[0]["pick"]}"]')
    else:
        raise SurveyFillError("seçimler işaretlenemedi")
    btn = fr.evaluate(CLICKABLE_JS, [SURVEY_SUBMIT_RE, SURVEY_AVOID_RE])
    if not btn["found"]:
        raise SurveyFillError(f"gönder butonu bulunamadı; butonlar={btn['all']}")
    log(f"Anket gönderiliyor: '{btn['text']}'")
    _click_marked(fr, "[data-obsbot-b]")
    _confirm_dialogs(fr.page)
    return "submitted"


def _confirm_dialogs(page):
    """SweetAlert gibi onay pencerelerini onayla (üst sayfada ya da iframe'de)."""
    page.wait_for_timeout(800)
    for f in [page] + page.frames:
        try:
            loc = f.locator(".swal2-confirm:visible")
            if loc.count():
                loc.first.click()
                page.wait_for_timeout(1000)
        except Exception:
            pass


def fill_surveys(page):
    """Not sayfası anket istedikçe anketleri doldurur. Doldurulan form sayısını döndürür."""
    page.on("dialog", lambda d: d.accept())          # JS confirm/alert pencereleri
    filled, last_sig, same = 0, None, 0
    for _ in range(25):
        fr = notes_frame(page)
        sig = _survey_signature(fr.evaluate(SURVEY_JS, SURVEY_TARGET))
        same = same + 1 if sig == last_sig and sig else 0
        if same >= 2:
            raise SurveyFillError("anket gönderildi ama sayfa ilerlemiyor (zorunlu alan olabilir)")
        last_sig = sig
        if fill_survey_page(fr) == "submitted":
            filled += 1
        try:
            open_notes(page)
            return filled
        except SurveyRequired:
            continue
    raise SurveyFillError("çok fazla anket sayfası")


PAGE_DIAG_JS = """() => {
  const vis = e => e.offsetParent !== null;
  const txt = (e, n) => (e.innerText || e.value || e.title || '').replace(/\\s+/g, ' ').trim().slice(0, n);
  const pick = (sel, n, max) => [...new Set([...document.querySelectorAll(sel)].filter(vis)
      .map(e => txt(e, n)).filter(Boolean))].slice(0, max);
  return {
    path: location.pathname,
    title: document.title.slice(0, 80),
    headings: pick('h1,h2,h3,h4,h5,legend,.modal-title,.card-title,.panel-heading,.page-title', 70, 10),
    labels: pick('label', 40, 15),
    buttons: pick('button,input[type=submit],input[type=button]', 40, 15),
    inputs: [...document.querySelectorAll('input,select,textarea')].filter(vis)
      .filter(e => !['hidden','submit','button'].includes(e.type)).slice(0, 15).map(e => e.id || e.name || e.type),
  };
}"""
# Not: yalnızca başlık/etiket/buton yazıları ve alan id'leri; alan değerleri ASLA okunmaz (repo public, log herkese açık).
CONTACT_RE = r"iletişim|telefon|e-?posta|cep|adres bilgi"
SKIP_RE = r"^(daha sonra.*|sonra hatırlat.*|şimdi değil|atla|geç|kapat|×|x)$"


class ContactUpdateRequired(Exception):
    """OBS, devam etmeden önce iletişim bilgilerinin güncellenmesini istiyor."""


def page_diag(page):
    """Ana sayfa ve iframe'lerin yapısını (değer içermeden) log'a yazar, birleşik metni döndürür."""
    alltext = []
    for f in page.frames:
        if f.url in ("", "about:blank"):
            continue
        try:
            d = f.evaluate(PAGE_DIAG_JS)
        except Exception as e:
            log(f"SAYFA_YAPISI okunamadı: {type(e).__name__}")
            continue
        d["frame"] = f.name or "(ana)"
        log("SAYFA_YAPISI " + json.dumps(d, ensure_ascii=False))
        alltext += [d["title"], *d["headings"], *d["labels"], *d["buttons"]]
    return " | ".join(alltext)


def try_skip(page):
    """'Daha sonra' / 'Kapat' gibi bir buton varsa tıklar (ana sayfa + iframe'ler)."""
    for f in page.frames:
        try:
            r = f.evaluate(CLICKABLE_JS, [SKIP_RE, SURVEY_AVOID_RE])
            if r["found"]:
                log(f"Ara ekran geçiliyor: '{r['text']}' butonuna basılıyor.")
                f.locator("[data-obsbot-b]").first.click(timeout=5000)
                settle(page)
                page.wait_for_timeout(1500)
                return True
        except Exception as e:
            log(f"Geçme denemesi hatası: {type(e).__name__}")
    return False


def _load_notes(page):
    href = page.evaluate(NOTES_HREF_JS, NOTES_MENU_TEXT)
    if not href:
        return None
    before = notes_frame(page).url if notes_frame(page) else ""
    page.evaluate("u => { document.getElementById('IFRAME1').src = u; }", href)
    deadline = time.time() + 30
    while time.time() < deadline:
        fr = notes_frame(page)
        if fr and fr.url != before and "start.aspx" not in fr.url and fr.url != "about:blank":
            return fr
        page.wait_for_timeout(500)
    return None


def open_notes(page):
    """Menüdeki 'Not Listesi' linkinin (oturuma özel gkm token'lı) adresini alıp IFRAME1'e yükler.
    Arada OBS'nin zorunlu ekranı (ör. iletişim bilgisi güncelleme) çıkarsa geçmeyi dener.
    Not sayfasının frame'ini döndürür."""
    fr = None
    for attempt in range(3):
        try:
            fr = _load_notes(page)
        except Exception as e:
            log(f"Not sayfası yükleme hatası: {type(e).__name__}: {str(e).splitlines()[0][:150]}")
            fr = None
        if fr:
            break
        log(f"Not sayfası açılamadı (deneme {attempt + 1}); sayfa yapısı:")
        text = page_diag(page)
        if attempt < 2 and try_skip(page):
            continue
        if re.search(CONTACT_RE, text, re.I):
            raise ContactUpdateRequired(text[:200])
        if attempt < 2:
            continue
        raise RuntimeError("Not sayfası iframe'e yüklenmedi")
    try:
        fr.wait_for_load_state("networkidle", timeout=20_000)
    except Exception:
        pass
    page.wait_for_timeout(1500)
    path = urllib.parse.urlsplit(fr.url).path
    log(f"Not sayfası açıldı: {path}")
    if "eva_form" in path.lower():
        raise SurveyRequired(path)
    return fr


# --------------------------------------------------------------------------
# Not tablosu -> {ders: {sınav: not}}
# --------------------------------------------------------------------------
TABLES_JS = """() => Array.from(document.querySelectorAll('table')).map(t =>
  Array.from(t.rows).map(r => Array.from(r.cells).map(c => c.innerText.trim().replace(/\\s+/g,' '))))"""


COURSE_TITLE_RE = re.compile(
    r"^(?P<code>[A-ZÇĞİÖŞÜ]{2,}\d+[A-Z]?)\(\d+\)\s*-\s*(?P<name>.+?)\s*\|\s*"
    r"Ort:\s*(?P<ort>.*?)\s*Not:\s*(?P<harf>.*?)\s*Durumu:", re.S)
EMPTY_VALUES = {"", "-", "—", "–"}


def parse_tables(tables):
    """not_listesi_op.aspx yapısı: her ders için
       1) başlık tablosu: 'KOD(şube) - Ders Adı | Ort: x Not: y Durumu: ...'
       2) sınav tablosu: 'Sınav Adı | Not | İlan Tarihi | Sınıf Ort. | Detay'
    Dönüş: {ders: {sınav: not}}. Henüz notu olmayan dersler boş dict ile yer alır.
    Ders başlığı hiç bulunamazsa ValueError."""
    result, current, found = {}, None, False
    for rows in tables:
        if not rows:
            continue
        m = COURSE_TITLE_RE.match(rows[0][0]) if len(rows) == 1 and rows[0] else None
        if m:
            found = True
            name = m.group("name").strip()
            current = name if name not in result else f"{m.group('code')} {name}"
            result[current] = {}
            if m.group("ort").strip() not in EMPTY_VALUES:
                result[current]["Ortalama"] = m.group("ort").strip()
            if m.group("harf").strip() not in EMPTY_VALUES:
                result[current]["Harf Notu"] = m.group("harf").strip()
            continue
        header = [c.strip().lower() for c in rows[0]]
        if current is None or "sınav adı" not in header or "not" not in header:
            continue
        i_name, i_grade = header.index("sınav adı"), header.index("not")
        for row in rows[1:]:
            if len(row) <= max(i_name, i_grade):
                continue
            exam, grade = row[i_name].strip(), row[i_grade].strip()
            if exam and grade not in EMPTY_VALUES:
                result[current][exam] = grade
        current = None
    if not found:
        raise ValueError("Not sayfasında ders başlığı bulunamadı")
    return result


def scrape_grades(frame):
    tables = frame.evaluate(TABLES_JS)
    return parse_tables(tables)


def diff_grades(old, new):
    msgs = []
    for course, exams in new.items():
        for exam, val in exams.items():
            prev = old.get(course, {}).get(exam)
            if prev is None:
                msgs.append(f"📢 {course} – {exam}: {val}")
            elif prev != val:
                msgs.append(f"📢 {course} – {exam}: {val} (önceki: {prev})")
    return msgs


def summary(grades):
    lines = ["📋 OBS not takibi başladı. Mevcut notlar:"]
    for course, exams in grades.items():
        detail = ", ".join(f"{e} {v}" for e, v in exams.items()) or "henüz not yok"
        lines.append(f"• {course}: {detail}")
    return "\n".join(lines)


def _cut(text, width):
    return text if len(text) <= width else text[:width - 1] + "…"


def grades_table(grades):
    """Notu olan dersler için eş aralıklı (monospace) tablo, Telegram HTML <pre> içinde."""
    rows = [(c, e, v) for c, exams in grades.items() for e, v in exams.items()]
    if not rows:
        return ""
    wc = min(16, max(len(r[0]) for r in rows))
    we = min(11, max(len(r[1]) for r in rows))
    wv = max(3, max(len(r[2]) for r in rows))
    lines = [f"{'Ders':<{wc}} {'Sınav':<{we}} {'Not':>{wv}}", "-" * (wc + we + wv + 2)]
    prev = None
    for c, e, v in rows:
        name = _cut(c, wc) if c != prev else ""
        lines.append(f"{name:<{wc}} {_cut(e, we):<{we}} {v:>{wv}}")
        prev = c
    return "<pre>" + html.escape("\n".join(lines)) + "</pre>"


def new_grades_message(msgs, grades):
    text = "\n".join(html.escape(m) for m in msgs)
    table = grades_table(grades)
    if table and len(text) + len(table) < 3800:
        text += "\n\n📊 Tüm notlar:\n" + table
    return text


# --------------------------------------------------------------------------
# Durum (cache içinde tutulur, repoya commit edilmez)
# --------------------------------------------------------------------------
def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def describe_error(e):
    """Hata mesajını kullanıcının anlayacağı bir açıklamaya çevirir."""
    msg = str(e)
    if "ERR_CERT" in msg:
        return ("OBS sitesinin güvenlik (SSL) sertifikası geçersiz; sorun üniversite tarafında. "
                "Şifren güvende kalsın diye bu durumda giriş yapılmıyor; sertifika "
                "yenilenince takip kendiliğinden devam edecek.")
    if any(k in msg for k in ("ERR_CONNECTION", "ERR_NAME_NOT_RESOLVED", "ERR_TIMED_OUT", "Timeout")):
        return "OBS sitesine ulaşılamıyor (site kapalı ya da çok yavaş olabilir)."
    return f"{type(e).__name__}: {msg.splitlines()[0][:200]}"


def record_failure(reason):
    st = load_json(STATUS_FILE, {})
    st["fails"] = st.get("fails", 0) + 1
    st.setdefault("alerted", False)
    log(f"Başarısız çalıştırma #{st['fails']} üst üste: {reason}")
    if st["fails"] >= FAIL_ALERT_THRESHOLD and not st["alerted"]:
        if telegram(f"⚠️ OBS botu {st['fails']} çalıştırmadır üst üste başarısız: {reason}"):
            st["alerted"] = True
    save_json(STATUS_FILE, st)


def handle_survey_required():
    """Anket bir bot hatası değil: arıza sayacını sıfırla, kullanıcıya bir kez haber ver."""
    st = load_json(STATUS_FILE, {})
    st["fails"], st["alerted"] = 0, False
    if not st.get("survey_alerted"):
        if telegram("📝 OBS, notlarını göstermeden önce ders değerlendirme anketlerini "
                    "doldurmanı istiyor; bu yüzden şu an notlarını kontrol edemiyorum.\n\n"
                    "OBS'ye girip anketleri doldurduğunda takip kendiliğinden devam edecek."):
            st["survey_alerted"] = True
    save_json(STATUS_FILE, st)


def handle_contact_required():
    """Zorunlu iletişim bilgisi ekranı: arıza sayılmaz, kullanıcıya bir kez haber ver."""
    st = load_json(STATUS_FILE, {})
    st["fails"], st["alerted"] = 0, False
    if not st.get("contact_alerted"):
        if telegram("📇 OBS, girişten sonra iletişim bilgilerini (telefon/e-posta) güncellemeni "
                    "istiyor ve bu ekran geçilmeden notlar açılmıyor.\n\n"
                    "OBS'ye girip bilgilerini onaylaman/güncellemen yeterli; takip kendiliğinden devam edecek."):
            st["contact_alerted"] = True
    save_json(STATUS_FILE, st)


def record_success():
    st = load_json(STATUS_FILE, {})
    if st.get("contact_alerted"):
        telegram("✅ İletişim bilgisi ekranı geçildi, not takibi yeniden çalışıyor.")
    elif st.get("survey_alerted"):
        telegram("✅ Anketler tamamlanmış, not takibi yeniden çalışıyor.")
    elif st.get("alerted"):
        telegram("✅ OBS botu tekrar çalışıyor.")
    save_json(STATUS_FILE, {"fails": 0, "alerted": False, "initialized": True})


# --------------------------------------------------------------------------
# Modlar
# --------------------------------------------------------------------------
def launch(p):
    browser = p.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1366, "height": 900}, locale="tr-TR")
    ctx.set_default_timeout(20_000)
    return browser, ctx.new_page()


def mode_discover():
    from playwright.sync_api import sync_playwright
    d = OUT_DIR / "discover"
    d.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser, page = launch(p)
        try:
            page.goto(LOGIN_URL, timeout=NAV_TIMEOUT)
            settle(page)
            log(f"Login sayfası URL: {page.url}")
            save_page(page, "01_login", d)
            summ = {
                "url": page.url,
                "inputs": page.eval_on_selector_all(
                    "input,button,select",
                    "els => els.map(e => ({tag:e.tagName,type:e.type,id:e.id,name:e.name,cls:e.className,value:e.type==='password'?'':e.value}))"),
                "images": page.eval_on_selector_all(
                    "img", "els => els.map(e => ({src:e.src,id:e.id,alt:e.alt,w:e.width,h:e.height}))"),
                "frames": [f.url for f in page.frames],
            }
            save_json(d / "01_login_summary.json", summ)
            # Hassas bilgi içermeyen özet; uzun değerler (ViewState vb.) kısaltılır.
            for x in summ["inputs"]:
                if x.get("value") and len(x["value"]) > 40:
                    x["value"] = x["value"][:40] + "..."
            log("LOGIN_SUMMARY " + json.dumps(summ, ensure_ascii=False))
            try:
                find_captcha_img(page).screenshot(path=str(d / "captcha_page_load.png"))
            except Exception as e:
                log(f"Captcha resmi alınamadı: {e}")

            ok = False
            if os.environ.get("OBS_USER") and os.environ.get("OBS_PASS"):
                try:
                    ok = login(page, discover_dir=d)
                except Exception as e:
                    log(f"Login hatası: {type(e).__name__}: {str(e).splitlines()[0]}")
            else:
                log("OBS_USER/OBS_PASS yok; sadece login sayfası kaydedildi.")
            log(f"Giriş sonucu: {ok}")
            if not ok:
                save_page(page, "02_after_failed_login", d)
                return
            save_page(page, "02_menu", d)
            links = page.eval_on_selector_all(
                "a", "els => els.map(e => ({text:e.innerText.trim(),href:e.getAttribute('href'),id:e.id,target:e.target}))")
            save_json(d / "02_links.json", links)
            try:
                fr = open_notes(page)
                save_page(page, "03_notes", d)
                (d / "03_notes_iframe.html").write_text(fr.content(), encoding="utf-8")
                tables = fr.evaluate(TABLES_JS)
                save_json(d / "03_notes_tables.json", tables)
                # Log'a sadece yapı: tablo boyutları ve ilk satır (başlık) - not değerleri yok
                log(f"{len(tables)} tablo bulundu (ayrıntı artifact'te).")
                try:
                    g = parse_tables(tables)
                    log(f"Ayrıştırıcı {len(g)} ders, {sum(len(v) for v in g.values())} not buldu.")
                    # Satır yapısı (değerler yerine tipler): ilk sınav tablosunun 2. satırı
                    for t in tables:
                        if len(t) > 1 and t[0] and t[0][0] == "Sınav Adı":
                            log("ORNEK_SATIR_YAPISI " + json.dumps(
                                [("sayı" if re.fullmatch(r"[\d.,]+", c) else ("boş" if not c else c[:20]))
                                 for c in t[1]], ensure_ascii=False))
                            break
                except Exception as e:
                    log(f"Ayrıştırma hatası: {type(e).__name__}: {e}")
                selects = fr.eval_on_selector_all(
                    "select", "els => els.map(e => ({id:e.id,name:e.name,options:Array.from(e.options).map(o=>o.text+(o.selected?' *':''))}))")
                log("SELECTS " + json.dumps(selects, ensure_ascii=False))
            except Exception as e:
                log(f"Not sayfası açılamadı: {type(e).__name__}: {e}")
                save_page(page, "03_notes_failed", d)
        finally:
            browser.close()


def mode_run():
    from playwright.sync_api import sync_playwright
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser, page = launch(p)
        try:
            if not login(page):
                save_page(page, "run_login_failed", OUT_DIR / "error")
                record_failure("giriş yapılamadı (captcha/kimlik bilgisi)")
                return 1
            try:
                fr = open_notes(page)
            except SurveyRequired:
                if not AUTO_SURVEY:
                    raise
                log("Anket otomatik dolduruluyor (AUTO_SURVEY=1).")
                n = fill_surveys(page)
                telegram(f"📝 Ders değerlendirme anketi otomatik dolduruldu ({n} form; "
                         f"tüm sorular: Kesinlikle katılıyorum). Not takibi devam ediyor.")
                fr = open_notes(page)
            try:
                grades = scrape_grades(fr)
            except Exception:
                save_page(page, "run_notes_parse_failed", OUT_DIR / "error")
                raise
        except SurveyFillError as e:
            log(f"Anket otomatik doldurulamadı, hiçbir şey gönderilmedi: {e}")
            handle_survey_required()
            return 0
        except SurveyRequired as e:
            log(f"OBS ders değerlendirme anketine yönlendirdi ({e}); notlar okunamıyor.")
            handle_survey_required()
            return 0
        except ContactUpdateRequired:
            log("OBS iletişim bilgisi güncelleme ekranı gösteriyor; geçilemedi.")
            handle_contact_required()
            return 0
        except Exception as e:
            try:
                save_page(page, "run_error", OUT_DIR / "error")
            except Exception:
                pass
            record_failure(describe_error(e))
            return 1
        finally:
            browser.close()

    old = load_json(GRADES_FILE, None)
    status = load_json(STATUS_FILE, {})
    if old is None or not status.get("initialized"):
        sent = telegram(summary(grades))
    else:
        msgs = diff_grades(old, grades)
        log(f"{len(msgs)} yeni/değişen not.")
        sent = telegram(new_grades_message(msgs, grades), html=True) if msgs else True
    if not sent:
        # Mesaj gitmediyse durumu güncelleme; bir sonraki çalıştırma tekrar dener.
        record_failure("Telegram mesajı gönderilemedi")
        return 1
    save_json(GRADES_FILE, grades)
    record_success()
    return 0


# --------------------------------------------------------------------------
# pages modu: uygulama geliştirmek için OBS sayfalarının YAPISINI log'a yazar.
# Hücre değerleri yazılmaz, yalnızca tipleri (sayı/harf/metin/boş). Repo public.
# --------------------------------------------------------------------------
MENU_JS = r"""() => [...document.querySelectorAll('a.nav-link')].map(a => {
  const p = a.querySelector('p');
  const m = (a.getAttribute('onclick') || '').match(/'(\/oibs\/[^'?]+)/);
  return p && m ? {label: p.textContent.trim(), path: m[1]} : null;
}).filter(Boolean)"""

MENU_HREF_JS = r"""(label) => {
  for (const a of document.querySelectorAll('a.nav-link')) {
    const p = a.querySelector('p');
    if (p && p.textContent.trim() === label) {
      const m = (a.getAttribute('onclick') || '').match(/'(\/oibs\/[^']+)'/);
      if (m) return m[1];
    }
  }
  return null;
}"""

STRUCT_JS = r"""() => {
  const kind = t => {
    t = (t || '').replace(/\s+/g, ' ').trim();
    if (!t) return 'boş';
    if (/^[\d.,\/:\- ]+$/.test(t)) return 'sayı';
    if (/^(AA|BA|BB|CB|CC|DC|DD|FD|FF|[A-F][A-F+\-]?|G|K|M|Y|YT|YZ|EK|DZ|MU|NA)$/.test(t)) return 'harf';
    return 'metin' + Math.min(t.length, 99);
  };
  const vis = e => e.offsetParent !== null;
  const tables = [...document.querySelectorAll('table')].filter(vis).map(t => {
    const rows = [...t.rows];
    // Başlık yalnızca <th> hücrelerinden; içinde rakam ya da * olanlar kişisel olabilir, gizlenir.
    const hdr = rows.find(r => r.cells.length && [...r.cells].every(c => c.tagName === 'TH'));
    const head = hdr ? [...hdr.cells].map(c => {
      const t = c.innerText.replace(/\s+/g, ' ').trim();
      return /[\d*@]/.test(t) || t.length > 30 ? '[gizli]' : t;
    }) : [];
    const shapes = {};
    rows.filter(r => r !== hdr).forEach(r => {
      const k = [...r.cells].map(c => kind(c.innerText)).join('|');
      shapes[k] = (shapes[k] || 0) + 1;
    });
    return {id: t.id || '', cls: (t.className || '').slice(0, 40), rows: rows.length, head,
            shapes: Object.entries(shapes).sort((a, b) => b[1] - a[1]).slice(0, 4)};
  }).filter(t => t.rows > 1);
  const selects = [...document.querySelectorAll('select')].filter(vis).map(e => ({
    id: e.id, n: e.options.length,
    options: [...e.options].slice(0, 12).map(o => o.text.trim().slice(0, 40) + (o.selected ? ' *' : ''))}));
  const buttons = [...document.querySelectorAll('button,input[type=submit],input[type=button],a.btn')]
    .filter(vis).map(e => (e.innerText || e.value || '').trim().slice(0, 30)).filter(Boolean).slice(0, 20);
  const heads = [...document.querySelectorAll('h1,h2,h3,h4,h5,legend,.card-title,.panel-title')]
    .filter(vis).map(e => e.innerText.trim().slice(0, 60)).filter(Boolean).slice(0, 10);
  const iframes = [...document.querySelectorAll('iframe')].map(f => f.id || f.name);
  return {path: location.pathname, title: document.title.slice(0, 60), heads, selects, buttons, iframes, tables};
}"""

PAGES_WANTED = r"transkript|ders program|devams|not listesi|sınav program|sınav takvim|ağırlıklı|ortalama|mezuniyet|kayıtlı ders|ders kayıt|akademik takvim"


def mode_pages():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser, page = launch(p)
        try:
            if not login(page):
                log("Giriş yapılamadı.")
                return 1
            menu = page.evaluate(MENU_JS)
            log("MENU " + json.dumps(menu, ensure_ascii=False))
            labels = [m["label"] for m in menu if re.search(PAGES_WANTED, m["label"], re.I)]
            log(f"İncelenecek sayfalar: {labels}")
            for label in labels:
                try:
                    href = page.evaluate(MENU_HREF_JS, label)
                    page.evaluate("u => { document.getElementById('IFRAME1').src = u; }", href)
                    deadline = time.time() + 30
                    fr = None
                    while time.time() < deadline:
                        fr = notes_frame(page)
                        if fr and "start.aspx" not in fr.url and fr.url != "about:blank":
                            break
                        page.wait_for_timeout(500)
                    try:
                        fr.wait_for_load_state("networkidle", timeout=15_000)
                    except Exception:
                        pass
                    page.wait_for_timeout(1500)
                    for f in [fr] + [c for c in fr.child_frames if c.url not in ("", "about:blank")]:
                        st = f.evaluate(STRUCT_JS)
                        log(f"PAGE [{label}] " + json.dumps(st, ensure_ascii=False))
                    page.evaluate("() => { document.getElementById('IFRAME1').src = 'about:blank'; }")
                    page.wait_for_timeout(500)
                except Exception as e:
                    log(f"PAGE [{label}] hata: {type(e).__name__}: {str(e).splitlines()[0][:150]}")
            return 0
        finally:
            browser.close()


def mode_captchas(n=int(os.environ.get("CAPTCHA_SAMPLES", "25"))):
    """Captcha örnekleri toplar (mobil uygulamanın çözücüsünü ayarlamak için).
    Her örnekte: captcha resmi (base64), botun cevabı ve o cevapla girişin tutup tutmadığı.
    Captcha resimleri kişisel bilgi içermez; şifre/kullanıcı adı log'a yazılmaz."""
    import base64
    from playwright.sync_api import sync_playwright
    user, pw_ = os.environ["OBS_USER"], os.environ["OBS_PASS"]
    work = OUT_DIR / "tmp"
    work.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for i in range(n):
                ctx = browser.new_context(viewport={"width": 1366, "height": 900}, locale="tr-TR")
                page = ctx.new_page()
                try:
                    page.goto(LOGIN_URL, timeout=NAV_TIMEOUT)
                    settle(page)
                    u_el, p_el, c_el = find_login_fields(page)
                    img = find_captcha_img(page)
                    png = work / f"s{i}.png"
                    img.screenshot(path=str(png))
                    # Ham resim (ekran görüntüsü değil): uygulama canvas ile bunu görür.
                    raw = page.evaluate("""() => { const i = document.getElementById('imgCaptchaImg');
                        const c = document.createElement('canvas'); c.width = i.naturalWidth; c.height = i.naturalHeight;
                        c.getContext('2d').drawImage(i, 0, 0); return c.toDataURL('image/png'); }""")
                    desc, total = solve_captcha(png, work)
                    ok = None
                    if total is not None:
                        fill_field(u_el, user); fill_field(p_el, pw_); fill_field(c_el, str(total))
                        _loc(page, "submit", "button[type=submit], input[type=submit]").click()
                        settle(page)
                        ok = is_logged_in(page)
                    log(f"CAPTCHA {i} total={total} ok={ok} votes=[{desc}] {raw}")
                except Exception as e:
                    log(f"CAPTCHA {i} hata: {type(e).__name__}: {str(e).splitlines()[0][:120]}")
                finally:
                    ctx.close()
        finally:
            browser.close()
    return 0


def mode_jscaptcha(n=int(os.environ.get("CAPTCHA_SAMPLES", "30"))):
    """Mobil uygulamanın JS captcha çözücüsünü canlı OBS'de, girişle doğrulayarak ölçer."""
    from playwright.sync_api import sync_playwright
    js = (Path(__file__).parent / "scripts" / "captcha_solver.js").read_text(encoding="utf-8")
    user, pw_ = os.environ["OBS_USER"], os.environ["OBS_PASS"]
    stats = Counter()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for i in range(n):
                ctx = browser.new_context(viewport={"width": 1366, "height": 900}, locale="tr-TR")
                page = ctx.new_page()
                try:
                    page.goto(LOGIN_URL, timeout=NAV_TIMEOUT)
                    settle(page)
                    page.evaluate(js)
                    r = page.evaluate("""() => { const i = document.getElementById('imgCaptchaImg');
                        const r = window.__obsSolveCaptcha(i);
                        const c = document.createElement('canvas'); c.width = i.naturalWidth; c.height = i.naturalHeight;
                        c.getContext('2d').drawImage(i, 0, 0); r.raw = c.toDataURL('image/png'); return r; }""")
                    ok = None
                    if r["answer"] is not None:
                        u_el, p_el, c_el = find_login_fields(page)
                        fill_field(u_el, user); fill_field(p_el, pw_); fill_field(c_el, str(r["answer"]))
                        _loc(page, "submit", "button[type=submit], input[type=submit]").click()
                        settle(page)
                        ok = is_logged_in(page)
                    stats[ok] += 1
                    raw = r.pop("raw") if not ok else ""
                    log(f"JSCAPTCHA {i} ok={ok} {json.dumps(r)} {raw}")
                except Exception as e:
                    stats["hata"] += 1
                    log(f"JSCAPTCHA {i} hata: {type(e).__name__}: {str(e).splitlines()[0][:120]}")
                finally:
                    ctx.close()
        finally:
            browser.close()
    log(f"JSCAPTCHA SONUÇ: doğru={stats[True]} yanlış={stats[False]} okunamadı={stats[None]} hata={stats['hata']} / {n}")
    return 0

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Mobile/15E148")  # iOS WKWebView'in (react-native-webview) gönderdiği UA
MOBILE_DIAG_JS = """() => {
  // Yalnızca yapı: yol, başlık, iframe'ler, element id'leri, menü sayısı. Ad/numara gibi metinler okunmaz.
  const ids = [...document.querySelectorAll('[id]')].map(e => e.id).filter(i => i && !/\\d{5,}/.test(i));
  return {
    path: location.pathname + location.search.replace(/=[^&]*/g, '=…'),
    iframes: [...document.querySelectorAll('iframe')].map(f => (f.id || f.name || '?') + ':' + (f.getAttribute('src') || '').split('?')[0]),
    hasIFRAME1: !!document.getElementById('IFRAME1'),
    navLinks: document.querySelectorAll('a.nav-link').length,
    menuClose: document.querySelectorAll('[onclick*="menu_close"]').length,
    ids: [...new Set(ids)].slice(0, 60),
  };
}"""


def js_login(page, tries=10):
    """Mobil uygulamanın JS captcha çözücüsüyle giriş (uygulamanın yaptığının aynısı)."""
    js = (Path(__file__).parent / "scripts" / "captcha_solver.js").read_text(encoding="utf-8")
    user, pw_ = os.environ["OBS_USER"], os.environ["OBS_PASS"]
    for i in range(tries):
        page.goto(LOGIN_URL, timeout=NAV_TIMEOUT)
        settle(page)
        page.evaluate(js)
        r = page.evaluate("() => window.__obsSolveCaptcha(document.getElementById('imgCaptchaImg'))")
        if r["answer"] is None or r["conf"] < 0.35:
            continue
        u_el, p_el, c_el = find_login_fields(page)
        fill_field(u_el, user); fill_field(p_el, pw_); fill_field(c_el, str(r["answer"]))
        _loc(page, "submit", "button[type=submit], input[type=submit]").click()
        settle(page)
        if is_logged_in(page):
            log(f"JS çözücüyle giriş başarılı (deneme {i + 1}).")
            return True
        log(f"JS deneme {i + 1}: {login_error_text(page)!r}")
    return False


def mode_mobile():
    """Uygulamanın sayfa getirme kodunu (fetchPageJs) gerçek OBS'de, iPhone ekranıyla dener.
    Log'a yalnızca yapı yazılır (yol, tablo/satır sayıları); not veya kişisel bilgi yazılmaz."""
    from playwright.sync_api import sync_playwright
    fetch_js = (Path(__file__).parent / "scripts" / "fetchpage_test.js").read_text(encoding="utf-8")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(locale="tr-TR", user_agent=MOBILE_UA, viewport={"width": 390, "height": 760},
                                      is_mobile=True, has_touch=True, device_scale_factor=3)
            ctx.set_default_timeout(20_000)
            page = ctx.new_page()
            if not js_login(page):
                log("MOBIL giriş yapılamadı.")
                return 0
            page.wait_for_timeout(3000)
            wait = int(os.environ.get("MOBILE_WAIT", "0"))
            if wait:
                log(f"MOBIL oturumun düşmesi için {wait} sn bekleniyor…")
                for _ in range(wait // 60):
                    page.wait_for_timeout(60_000)
                r = page.evaluate("""async () => {
                  let href = null;
                  for (const a of document.querySelectorAll('a.nav-link')) {
                    const p = a.querySelector('p');
                    if (p && p.textContent.trim() === 'Not Listesi') {
                      const m = (a.getAttribute('onclick') || '').match(/'(\\/oibs\\/[^']+)'/); if (m) href = m[1];
                    }
                  }
                  const res = await fetch(href, {credentials: 'include'});
                  const t = await res.text();
                  const d = new DOMParser().parseFromString(t, 'text/html');
                  const body = (d.body ? d.body.textContent : '').replace(/\\s+/g, ' ').trim().slice(0, 300);
                  return {status: res.status, url: new URL(res.url).pathname, len: t.length,
                          tables: d.querySelectorAll('table').length, selects: d.querySelectorAll('select').length,
                          login: !!d.getElementById('txtParamT01'), title: d.title.slice(0, 60),
                          body: body.replace(/[A-ZÇĞİÖŞÜ]/g, 'A').replace(/[a-zçğıöşü]/g, 'a').replace(/\\d/g, '9'),
                          mainHasMenu: !!document.getElementById('IFRAME1')};
                }""")
                log("MOBIL bekleme sonrası fetch: " + json.dumps(r, ensure_ascii=False))
                return 0
            page.evaluate("() => { window.ReactNativeWebView = {postMessage: m => window.__msgs.push(JSON.parse(m))}; }")
            labels = [x.strip() for x in os.environ.get("MOBILE_PAGES", "Ders Programı,Sınav Takvimi").split(",") if x.strip()]

            def kind(v):
                v = (v or "").strip()
                if not v:
                    return "boş"
                if re.fullmatch(r"[\d.,:\- ]+", v):
                    return "sayı"
                return f"metin{len(v)}" + ("+satır" if "\n" in v else "")

            def safe(v):
                v = (v or "").strip()
                return v if v and len(v) <= 25 and not re.search(r"[\d@*]", v) else kind(v)

            for label in labels:
                page.evaluate("() => { window.__msgs = []; }")
                t0 = time.time()
                page.evaluate(fetch_js.replace("__LABEL__", label).replace("__TERM__", ""))
                while time.time() - t0 < 60 and not page.evaluate("() => window.__msgs.length"):
                    page.wait_for_timeout(500)
                msgs = page.evaluate("() => window.__msgs")
                if not msgs:
                    log(f"MOBIL [{label}] sonuç gelmedi")
                for m in msgs:
                    d = m.get("data") or {}
                    log(f"MOBIL [{label}] {time.time() - t0:.1f}s " + json.dumps({
                        "type": m.get("type"), "code": m.get("code"), "path": d.get("path"),
                        "selects": [[x["id"], len(x["options"]), x["value"]] for x in d.get("selects", [])]}, ensure_ascii=False))
                    for i, t in enumerate(d.get("tables", [])):
                        rows = t["rows"]
                        log(f"MOBIL [{label}] tablo {i} id={t['id']!r} cls={t['cls']!r} nested={t['nested']} satır={len(rows)} "
                            f"baş={[safe(c) for c in rows[0]] if rows else []} "
                            f"örnek={[[kind(c) for c in r] for r in rows[1:4]]}")
                        # Hücre içi düzen: harfler A/a, rakamlar 9 (içerik değil yalnızca kalıp)
                        cells = [c for r in rows for c in r if c and not re.fullmatch(r"[\d.,:\- ]+", c)][:4]
                        for c in cells:
                            masked = re.sub(r"[A-ZÇĞİÖŞÜ]", "A", re.sub(r"[a-zçğıöşü]", "a", re.sub(r"\d", "9", c)))
                            log(f"MOBIL [{label}] tablo {i} hücre kalıbı: {masked[:160]!r}")
        finally:
            browser.close()
    return 0

def mode_test():
    """Örnek notlarla mesaj biçimini Telegram'a gönderir; OBS'ye girmez, durumu değiştirmez."""
    old = {"Matematik 1": {"Vize 1": "70"}, "Medical Informatics": {}}
    new = {"Matematik 1": {"Vize 1": "78", "Ödev 1": "90"},
           "Medical Informatics": {"Ara Sınav": "65"},
           "Sosyal Politikalar İktisadı": {"Vize": "82"}}
    msg = "🧪 DENEME MESAJI (gerçek notlar değil)\n\n" + new_grades_message(diff_grades(old, new), new)
    return 0 if telegram(msg, html=True) else 1


def main():
    mode = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("MODE", "run")).strip()
    if mode == "discover":
        mode_discover()
        return 0
    if mode == "run":
        # Arızalar Telegram'dan (3 başarısızlıkta bir kez) bildiriliyor. Çalıştırmayı "failed"
        # göstermek GitHub'ın her 10 dakikada bir e-posta atmasına yol açtığı için başarılı
        # bitiriyoruz; durum Actions'ta uyarı (sarı not) olarak görünür.
        if mode_run():
            print("::warning::Kontrol başarısız oldu (ayrıntı yukarıdaki log'da); Telegram'dan bildiriliyor.")
        return 0
    if mode == "mobile":
        return mode_mobile()
    if mode == "jscaptcha":
        return mode_jscaptcha()
    if mode == "captchas":
        return mode_captchas()
    if mode == "pages":
        return mode_pages()
    if mode == "test":
        return mode_test()
    log(f"Bilinmeyen mod: {mode}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
