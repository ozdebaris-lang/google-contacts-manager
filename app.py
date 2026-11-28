"""
Google Contacts Manager — Vibe Edition
Streamlit + st-aggrid frontend for the Google People API.
"""

import csv
import io
import json
import os
import urllib.request
from datetime import datetime

import pandas as pd
import streamlit as st
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from st_aggrid import AgGrid, GridOptionsBuilder, GridUpdateMode, DataReturnMode, JsCode
from st_aggrid.shared import StAggridTheme

import auth
import contacts_api

# ─── Page config ─────────────────────────────────────────────────────────────

st.set_page_config(
    page_title="Kişiler",
    page_icon="static/icon-192.png",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Yer imi / ana ekran ikonu: Streamlit <head>'e apple-touch-icon koymuyor;
# üst sayfaya (Streamlit Cloud'da dış çerçeve dahil) ikon linklerini ekle.
import streamlit.components.v1 as _components
_components.html(
    """<script>
    (function () {
      var base = window.parent.location.origin + window.parent.location.pathname.replace(/\\/?(~\\/\\+\\/?)?$/, "");
      var links = [
        ["icon", "image/png", "32x32", "/app/static/favicon-32.png"],
        ["icon", "image/png", "192x192", "/app/static/icon-192.png"],
        ["apple-touch-icon", "image/png", "180x180", "/app/static/apple-touch-icon.png"]
      ];
      [window.parent, window.top].forEach(function (w) {
        try {
          var d = w.document;
          if (d.getElementById("kisiler-icons")) return;
          var marker = d.createElement("meta"); marker.id = "kisiler-icons"; d.head.appendChild(marker);
          var t = d.createElement("meta"); t.name = "apple-mobile-web-app-title"; t.content = "Kişiler"; d.head.appendChild(t);
          links.forEach(function (l) {
            var e = d.createElement("link");
            e.rel = l[0]; e.type = l[1]; e.sizes = l[2]; e.href = base + l[3];
            d.head.appendChild(e);
          });
        } catch (err) { /* farklı origin: atla */ }
      });
    })();
    </script>""",
    height=0,
)

# ─── Session state ────────────────────────────────────────────────────────────

def init_state():
    defaults = {
        "authenticated": False,
        "service": None,
        "df": None,
        "df_original": None,
        "groups_map": {},       # {resourceName: displayName}
        "groups_map_inv": {},   # {displayName: resourceName}
        "active_filter": "Tümü",
        "search_query": "",
        "selected_rows": [],
        "show_delete_confirm": False,
        "delete_resource_names": [],
        "data_version": 0,       # load_data her çağrıldığında artar → grid reload tetiklenir
        "_grid_state": {},       # önceki filter/search/version → reload kararı için
        "grid_data": None,       # AgGrid'e geçilen son veri
        "pending_edits": {},     # {resource_name: {field: yeni_değer}} — VALUE_CHANGED'da dolar
        "force_grid_reload": False,  # bulk op sonrası grid'i yenile
        "visible_cols": ["Ad", "Soyad", "Cep Telefonu", "E-posta", "Etiketler"],
        "detail_shown_for": None,  # en son dialog açılan rn — aynı satır için tekrar açılmaz
        "_clear_sel": False,  # İşlem sonrası seçimleri sıfırla
        "last_backup": None,     # {"name", "data", "count"} — son silme işleminin CSV yedeği
        "view_snapshot": None,   # {"key": (filtre, etiket, arama), "rns": [...]} — sabit çalışma listesi
        "view_version": 0,       # "Listeyi güncelle" → grid yeniden yüklensin
        "grid_ui_state": None,   # tablo kolon filtresi/sıralama/kaydırma — yeniden yüklemede korunur
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v



# ─── Auth ─────────────────────────────────────────────────────────────────────

def handle_auth_page():
    _, mid, _ = st.columns([1, 1.2, 1])
    with mid:
        st.markdown(
            "<div style='margin-top:4rem;text-align:center;'>"
            "<div style='font-size:1.6rem;font-weight:700;'>Kişiler</div>"
            "<div style='color:#6b7280;margin:0.3rem 0 1.4rem;'>"
            "Google rehberini tablo rahatlığında düzenle, temizle ve etiketle.</div></div>",
            unsafe_allow_html=True,
        )

        cloud_token = auth.has_cloud_token()
        has_creds = os.path.exists("credentials.json")

        if auth.IS_CLOUD and not cloud_token:
            st.error(
                "**Web ortamında token tanımlı değil.**\n\n"
                "Streamlit Cloud → App settings → Secrets içine `REFRESH_TOKEN`, "
                "`CLIENT_ID`, `CLIENT_SECRET` ekle."
            )
            return
        if not auth.IS_CLOUD and not cloud_token and not has_creds:
            st.error(
                "**credentials.json bulunamadı.**\n\n"
                "GCP Console'dan bir OAuth Desktop App credential oluşturup "
                "bu klasöre koy."
            )
            return

        if st.button("Google ile giriş yap", icon=":material/login:", type="primary",
                     use_container_width=True):
            try:
                with st.spinner("Bağlanıyor…"):
                    creds = auth.get_credentials()
            except auth.AuthExpiredError as e:
                st.error(str(e))
                return
            if creds:
                st.session_state.service = contacts_api.build_service(creds)
                st.session_state.authenticated = True
                st.rerun()
            else:
                st.error("Giriş başarısız.")


# ─── Data loading ─────────────────────────────────────────────────────────────

def load_data(show_spinner: bool = True):
    service = st.session_state.service
    ctx = st.spinner("Kişiler yükleniyor…") if show_spinner else _noop_ctx()
    with ctx:
        groups_map = contacts_api.fetch_groups(service)
        st.session_state.groups_map = groups_map
        st.session_state.groups_map_inv = {v: k for k, v in groups_map.items()}

        raw = contacts_api.fetch_all_contacts(service)
        df = contacts_api.contacts_to_df(raw, groups_map)
        st.session_state.df = df
        st.session_state.df_original = df.copy()
        st.session_state.show_delete_confirm = False
        st.session_state.pending_edits = {}
        st.session_state.grid_data = None
        st.session_state.data_version += 1


class _noop_ctx:
    def __enter__(self): return self
    def __exit__(self, *_): pass


def safe_load_data(show_spinner: bool = True) -> bool:
    """load_data'yı çağırır; oturum/API hatalarında traceback yerine anlaşılır mesaj gösterir."""
    try:
        load_data(show_spinner)
        return True
    except (RefreshError, auth.AuthExpiredError):
        st.error(auth.EXPIRED_MSG)
        # Bir sonraki denemede giriş ekranına dönülsün
        st.session_state.authenticated = False
        st.session_state.service = None
        if st.button("🔑 Giriş ekranına dön"):
            st.rerun()
    except HttpError as e:
        st.error(f"Google API hatası ({e.resp.status}): {e.reason}")
    except Exception as e:  # ağ kopması vb.
        st.error(f"Kişiler yüklenemedi: {e}")
    return False


# ─── Kişi Detay Dialog ────────────────────────────────────────────────────────

@st.dialog("Kişi detayı", width="large")
def contact_detail_dialog(resource_name: str):
    df_orig = st.session_state.df_original
    rows = df_orig[df_orig["_resource_name"] == resource_name]
    if rows.empty:
        st.warning("Kayıt bulunamadı.")
        return
    row = rows.iloc[0]

    def v(col): return str(row.get(col, "") or "").strip()

    def field(label: str, value: str, link: str | None = None):
        st.caption(label)
        if not value:
            st.markdown('<span class="muted">—</span>', unsafe_allow_html=True)
        elif link:
            st.markdown(f"[{value}]({link})")
        else:
            st.markdown(value)

    def tel_link(num: str) -> str:
        return "tel:" + "".join(ch for ch in num if ch.isdigit() or ch == "+")

    full_name = f"{v('Ad')} {v('Soyad')}".strip()
    st.markdown(f"### {full_name or '(İsimsiz)'}")
    org = " · ".join(x for x in (v("Ünvan"), v("Şirket")) if x)
    if org:
        st.markdown(f'<span class="muted">{org}</span>', unsafe_allow_html=True)
    st.divider()

    cep, tel2, primary = v("Cep Telefonu"), v("2. Telefon"), v("_primary_phone_col")
    c1, c2 = st.columns(2)
    with c1:
        field("Cep telefonu" + ("  · ana numara" if primary == "Cep Telefonu" and cep else ""),
              cep, tel_link(cep) if cep else None)
    with c2:
        field("2. telefon" + ("  · ana numara" if primary == "2. Telefon" and tel2 else ""),
              tel2, tel_link(tel2) if tel2 else None)

    # Ana numara değiştirici (ikisi de doluysa)
    if cep and tel2:
        options = {"Cep Telefonu": cep, "2. Telefon": tel2}
        cur_idx = 0 if primary == "Cep Telefonu" else 1
        new_primary_label = st.radio(
            "Ana numara", list(options.keys()), index=cur_idx,
            format_func=lambda k: f"{k}: {options[k]}", horizontal=True,
            key=f"primary_radio_{resource_name}",
        )
        if new_primary_label != primary:
            if st.button("Ana numarayı güncelle", type="primary", use_container_width=True,
                         key=f"primary_save_{resource_name}"):
                target_val = cep if new_primary_label == "Cep Telefonu" else tel2
                phones_raw = json.loads(row.get("_phones_raw") or "[]")
                etag = str(row.get("_etag", ""))
                try:
                    with st.spinner("Güncelleniyor…"):
                        contacts_api.set_primary_phone(
                            st.session_state.service, resource_name, etag, phones_raw, target_val
                        )
                    load_data(show_spinner=False)
                    st.success(f"Ana numara '{new_primary_label}' olarak güncellendi.")
                except Exception as e:
                    st.error(f"Hata: {e}")

    c3, c4 = st.columns(2)
    with c3:
        field("E-posta", v("E-posta"), f"mailto:{v('E-posta')}" if v("E-posta") else None)
    with c4:
        field("2. e-posta", v("2. E-posta"), f"mailto:{v('2. E-posta')}" if v("2. E-posta") else None)

    labels = [l.strip() for l in v("Etiketler").split(",") if l.strip()]
    st.caption("Etiketler")
    st.markdown("  ".join(f"`{l}`" for l in labels) if labels else '<span class="muted">—</span>',
                unsafe_allow_html=True)

    if v("Adres"):
        field("Adres", v("Adres"))
    if v("Notlar"):
        st.caption("Notlar")
        st.info(v("Notlar"))


# ─── Yeni Kişi Dialog ─────────────────────────────────────────────────────────

@st.dialog("Yeni kişi", width="large")
def new_contact_dialog():
    service = st.session_state.service
    with st.form("new_contact_form_dlg", clear_on_submit=False, border=False):
        c1, c2 = st.columns(2)
        ad     = c1.text_input("Ad")
        soyad  = c2.text_input("Soyad")
        c3, c4 = st.columns(2)
        cep    = c3.text_input("Cep telefonu", placeholder="+90 5xx xxx xx xx")
        eposta = c4.text_input("E-posta")
        c5, c6 = st.columns(2)
        sirket = c5.text_input("Şirket")
        unvan  = c6.text_input("Ünvan")
        adres  = st.text_input("Adres")
        notlar = st.text_area("Notlar", height=80)
        submitted = st.form_submit_button("Kişiyi kaydet", icon=":material/save:",
                                          use_container_width=True, type="primary")

    if submitted:
        if not (ad.strip() or soyad.strip()):
            st.error("En az bir ad veya soyad gir.")
            return
        if eposta.strip() and "@" not in eposta:
            st.error("E-posta adresi geçerli görünmüyor.")
            return
        try:
            with st.spinner("Ekleniyor…"):
                contacts_api.create_contact(
                    service,
                    {"Ad": ad, "Soyad": soyad, "Cep Telefonu": cep, "E-posta": eposta,
                     "Şirket": sirket, "Ünvan": unvan, "Adres": adres, "Notlar": notlar},
                )
        except Exception as e:
            st.error(f"Kişi eklenemedi: {e}")
            return
        st.toast(f"{ad} {soyad} eklendi.".strip(), icon=":material/person_add:")
        load_data(show_spinner=False)
        st.rerun()


# ─── Türkçe karakter düzeltme ─────────────────────────────────────────────────

_TR_CHARS = set("şğçöüıŞĞÇÖÜİ")

# Soyadlar için hardcoded fallback sözlüğü (anahtar: ascii-normalize edilmiş küçük harf)
_TR_SURNAMES: dict[str, str] = {
    "ozturk": "Öztürk", "ozdemir": "Özdemir", "ozkul": "Özkul", "ozay": "Özay",
    "ozyurt": "Özyurt", "ozyilmaz": "Özyılmaz", "ozmen": "Özmen", "ozer": "Özer",
    "yilmaz": "Yılmaz", "yildiz": "Yıldız", "yildirim": "Yıldırım",
    "simsek": "Şimşek", "sahin": "Şahin",
    "celik": "Çelik", "cetin": "Çetin", "cakmak": "Çakmak", "cinar": "Çınar",
    "coban": "Çoban", "coskun": "Coşkun",
    "kose": "Köse", "kocer": "Köçer", "koroglu": "Köroğlu", "kucuk": "Küçük",
    "gumus": "Gümüş", "gul": "Gül", "guler": "Güler", "gunduz": "Gündüz",
    "gunay": "Günay", "gurel": "Gürel",
    "dagci": "Dağcı", "karadag": "Karadağ", "karakus": "Karakuş",
    "sarac": "Saraç", "ates": "Ateş", "atas": "Ataş", "erdas": "Erdaş",
    "avci": "Avcı", "topcu": "Topçu",
    "ucar": "Uçar", "unlu": "Ünlü", "unsal": "Ünsal",
    "akturk": "Aktürk", "turk": "Türk", "turker": "Türker",
    "yuce": "Yüce", "tas": "Taş", "tasci": "Taşcı", "sari": "Sarı",
    "erdogan": "Erdoğan", "dogan": "Doğan", "aydin": "Aydın",
}

_TR_NAMES_CACHE_PATH = os.path.join(os.path.dirname(__file__), "data", "tr_names_cache.json")
_TR_NAMES_DICT: dict[str, str] | None = None   # oturum boyunca bellekte tutulur


def _ascii_key(s: str) -> str:
    """Türkçe harfleri ASCII'ye indir + küçük harf — sözlük araması için.
    Not: İ.lower() Python'da 'i\u0307' üretir, bu yüzden önce replace yapılır."""
    s = s.replace("İ", "i")          # büyük İ → küçük i (lower()'dan önce)
    return (s.lower()
            .replace("ö", "o").replace("ü", "u").replace("ş", "s")
            .replace("ğ", "g").replace("ç", "c").replace("ı", "i"))


def _get_tr_names() -> dict[str, str]:
    """Cache dosyasını + hardcoded soyadları birleştirerek döndür."""
    global _TR_NAMES_DICT
    if _TR_NAMES_DICT is not None:
        return _TR_NAMES_DICT
    merged = dict(_TR_SURNAMES)
    if os.path.exists(_TR_NAMES_CACHE_PATH):
        try:
            with open(_TR_NAMES_CACHE_PATH, encoding="utf-8") as f:
                merged.update(json.load(f))
        except Exception:
            pass
    _TR_NAMES_DICT = merged
    return merged


def _download_tr_names() -> int:
    """Gist'ten ~9.700 Türkçe ismi indir, Türkçe char içerenleri cache'e kaydet."""
    global _TR_NAMES_DICT
    url = "https://gist.githubusercontent.com/kvtoraman/f300ae077828c6940d96cd3b19181b3f/raw"
    with urllib.request.urlopen(url, timeout=15) as r:
        content = r.read().decode("utf-8")
    mapping: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(content)):
        name = row.get("name", "").strip()
        if name and any(c in _TR_CHARS for c in name) and " " not in name:
            key = _ascii_key(name)
            if key not in mapping:
                mapping[key] = name
    os.makedirs(os.path.dirname(_TR_NAMES_CACHE_PATH), exist_ok=True)
    with open(_TR_NAMES_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False)
    _TR_NAMES_DICT = {**mapping, **_TR_SURNAMES}
    return len(mapping)


def _suggest_tr(phrase: str) -> str:
    """Her kelime için sözlükten Türkçe öneri döndür; bilinmeyeni olduğu gibi bırak."""
    if not phrase.strip():
        return phrase
    names = _get_tr_names()
    return " ".join(names.get(_ascii_key(w), w) for w in phrase.split())


@st.dialog("Türkçe karakter önerileri", width="large")
def turkish_fix_dialog(resource_names: list):
    # İsim veritabanı yoksa otomatik indir
    if not os.path.exists(_TR_NAMES_CACHE_PATH):
        with st.spinner("İsim veritabanı indiriliyor (ilk açılış, ~2 sn)…"):
            try:
                n = _download_tr_names()
                st.toast(f"✅ {n} Türkçe isim yüklendi.", icon="🇹🇷")
            except Exception as e:
                st.warning(f"Veritabanı indirilemedi, sınırlı öneri kullanılıyor. ({e})")

    original_df = st.session_state.df_original
    pending     = st.session_state.pending_edits

    # Her kişi için: (rn, cur_ad, cur_soyad, sug_ad, sug_soyad, orig_ad, orig_soyad)
    to_fix = []
    for rn in resource_names:
        rows = original_df[original_df["_resource_name"] == rn]
        if rows.empty:
            continue
        row = rows.iloc[0]
        cur_ad    = pending.get(rn, {}).get("Ad",    _s(row.get("Ad",    "")))
        cur_soyad = pending.get(rn, {}).get("Soyad", _s(row.get("Soyad", "")))
        full = cur_ad + cur_soyad
        if full.strip() and not any(c in _TR_CHARS for c in full):
            sug_ad    = _suggest_tr(cur_ad)
            sug_soyad = _suggest_tr(cur_soyad)
            to_fix.append((rn, cur_ad, cur_soyad, sug_ad, sug_soyad,
                           _s(row.get("Ad", "")), _s(row.get("Soyad", ""))))

    if not to_fix:
        st.success("Seçili kişilerin tümünde zaten Türkçe karakter var.")
        return

    n_with_sug = sum(1 for _, a, b, sa, sb, *_ in to_fix if sa != a or sb != b)
    n_total    = len(to_fix)
    st.caption(
        f"**{n_total}** kişi incelendi — **{n_with_sug}** kişi için otomatik öneri bulundu, "
        f"geri kalanlar için manuel giriş yapabilirsiniz."
    )
    st.divider()

    edits = {}  # {rn: (final_ad, final_soyad, orig_ad, orig_soyad)}

    for rn, cur_ad, cur_soyad, sug_ad, sug_soyad, orig_ad, orig_soyad in to_fix:
        ad_has_sug    = sug_ad    != cur_ad
        soyad_has_sug = sug_soyad != cur_soyad

        with st.container(border=True):
            # Başlık: orijinal → öneri özeti
            if ad_has_sug or soyad_has_sug:
                full_sug = f"{sug_ad} {sug_soyad}".strip()
                st.markdown(
                    f"**{cur_ad} {cur_soyad}** &nbsp;"
                    f'<span style="color:#1d64d8;font-size:0.85rem;">→ {full_sug}</span>',
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    f"**{cur_ad} {cur_soyad}** &nbsp;"
                    f'<span style="color:#94a3b8;font-size:0.75rem;">öneri bulunamadı</span>',
                    unsafe_allow_html=True,
                )

            c1, c2 = st.columns(2)

            # ── Ad ────────────────────────────────────────────────────────────
            with c1:
                if ad_has_sug:
                    accept = st.checkbox(
                        f'Ad: **{cur_ad}** → **{sug_ad}**',
                        value=True, key=f"tr_acc_ad_{rn}",
                    )
                    if accept:
                        final_ad = sug_ad
                    else:
                        final_ad = st.text_input(
                            "Ad (düzenle)", value=cur_ad,
                            key=f"tr_man_ad_{rn}", label_visibility="collapsed",
                        )
                else:
                    final_ad = st.text_input("Ad", value=cur_ad, key=f"tr_man_ad_{rn}")

            # ── Soyad ─────────────────────────────────────────────────────────
            with c2:
                if soyad_has_sug:
                    accept_s = st.checkbox(
                        f'Soyad: **{cur_soyad}** → **{sug_soyad}**',
                        value=True, key=f"tr_acc_sy_{rn}",
                    )
                    if accept_s:
                        final_soyad = sug_soyad
                    else:
                        final_soyad = st.text_input(
                            "Soyad (düzenle)", value=cur_soyad,
                            key=f"tr_man_sy_{rn}", label_visibility="collapsed",
                        )
                else:
                    final_soyad = st.text_input("Soyad", value=cur_soyad, key=f"tr_man_sy_{rn}")

            edits[rn] = (final_ad, final_soyad, orig_ad, orig_soyad)

    st.divider()
    if st.button("✅ Seçilenleri Uygula", type="primary", use_container_width=True):
        count = 0
        for rn, (new_ad, new_soyad, orig_ad, orig_soyad) in edits.items():
            if new_ad != orig_ad:
                _mark_bulk_edit(rn, "Ad", new_ad)
                count += 1
            if new_soyad != orig_soyad:
                _mark_bulk_edit(rn, "Soyad", new_soyad)
                count += 1
        if count:
            st.success(f"✅ {count} alan güncellendi. Kaydetmek için **Kaydet**'e bas.")
        else:
            st.info("Değiştirilecek alan bulunamadı.")
        st.session_state.selected_rows = []
        st.session_state["_clear_sel"] = True
        st.session_state["grid_epoch"] = st.session_state.get("grid_epoch", 0) + 1
        st.rerun()


# ─── Seçenekler menüsü (eski sidebar'ın yerini aldı) ──────────────────────────

INTERNAL_COLS = [
    "_resource_name", "_etag", "_phones_raw", "_emails_raw", "_addresses_raw", "_primary_phone_col",
]
ALL_COLS = [
    "Ad", "Soyad", "Cep Telefonu", "2. Telefon", "E-posta", "2. E-posta",
    "Etiketler", "Şirket", "Ünvan", "Notlar", "Adres", "Oluşturulma",
]


def _csv_bytes(df: pd.DataFrame) -> bytes:
    return df.drop(columns=INTERNAL_COLS, errors="ignore").to_csv(index=False).encode("utf-8-sig")


def render_options_menu():
    """Sağ üstteki 'Seçenekler' menüsü: sütunlar, yeni etiket, dışa aktar, yenile, çıkış."""
    service = st.session_state.service

    with st.popover("Seçenekler", icon=":material/tune:", use_container_width=True):
        with st.container(key="menu_options"):
            st.caption("GÖRÜNEN SÜTUNLAR")
            if "col_selector" not in st.session_state:
                st.session_state["col_selector"] = list(st.session_state.visible_cols)
            selected_cols = st.multiselect(
                "Sütunlar", options=ALL_COLS, label_visibility="collapsed", key="col_selector",
            )
            new_val = selected_cols if selected_cols else ALL_COLS
            if new_val != st.session_state.visible_cols:
                st.session_state.visible_cols = new_val

            st.divider()
            st.caption("YENİ ETİKET")
            with st.form("new_group_form", clear_on_submit=True, border=False):
                group_name = st.text_input(
                    "Etiket adı", placeholder="Örn: İş, Aile…", label_visibility="collapsed",
                )
                grp_submitted = st.form_submit_button(
                    "Etiket oluştur", icon=":material/new_label:", use_container_width=True,
                )
            if grp_submitted:
                name_clean = group_name.strip()
                if not name_clean:
                    st.error("Etiket adı boş olamaz.")
                elif name_clean in st.session_state.groups_map_inv:
                    st.warning(f"'{name_clean}' etiketi zaten var.")
                else:
                    try:
                        rn, name = contacts_api.create_group(service, name_clean)
                    except Exception as e:
                        st.error(f"Etiket oluşturulamadı: {e}")
                    else:
                        st.session_state.groups_map[rn] = name
                        st.session_state.groups_map_inv[name] = rn
                        st.toast(f"'{name}' etiketi oluşturuldu.", icon=":material/check_circle:")

            st.divider()
            st.download_button(
                "Tüm kişileri dışa aktar (CSV)", data=_csv_bytes(st.session_state.df),
                file_name=f"kisiler_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
                mime="text/csv", icon=":material/download:", type="tertiary",
                use_container_width=True, key="export_all_btn",
            )
            lb = st.session_state.get("last_backup")
            if lb:
                st.download_button(
                    f"Silinen {lb['count']} kişinin yedeği", data=lb["data"],
                    file_name=lb["name"], mime="text/csv", icon=":material/history:",
                    type="tertiary", use_container_width=True, key="last_backup_dl",
                )
            if st.button("Google'dan yeniden yükle", icon=":material/refresh:", type="tertiary",
                         use_container_width=True, key="reload_btn"):
                _reset_view_snapshot()
                if safe_load_data():
                    st.rerun()

            st.divider()
            if st.button("Çıkış yap", icon=":material/logout:", type="tertiary",
                         use_container_width=True, key="logout_btn"):
                auth.revoke()
                for k in list(st.session_state.keys()):
                    del st.session_state[k]
                st.rerun()

# ─── Grid ─────────────────────────────────────────────────────────────────────

DISPLAY_COLS = [
    "Ad", "Soyad", "Cep Telefonu", "2. Telefon",
    "E-posta", "2. E-posta", "Etiketler", "Şirket", "Ünvan", "Notlar", "Adres",
    "Oluşturulma",
]
COL_WIDTHS = {
    "Ad": 110, "Soyad": 110,
    "Cep Telefonu": 130, "2. Telefon": 130,
    "E-posta": 190, "2. E-posta": 190,
    "Etiketler": 150, "Şirket": 140, "Ünvan": 130,
    "Notlar": 200, "Adres": 220,
    "Oluşturulma": 160,
}


def build_grid_options(df: pd.DataFrame):
    gb = GridOptionsBuilder.from_dataframe(df)
    gb.configure_default_column(
        editable=True,
        resizable=True,
        sortable=True,
        filter=True,
        wrapText=False,
        autoHeight=False,
    )
    # _resource_name: response'da kalması için hide yerine invisible style kullan
    invisible_style = JsCode("function(p){return {'color':'transparent','userSelect':'none'}}")
    empty_renderer = JsCode("function(p){return '';}")
    gb.configure_column(
        "_resource_name", headerName="", width=1, minWidth=1, maxWidth=1,
        editable=False, sortable=False, filter=False, resizable=False,
        suppressMovable=True, cellStyle=invisible_style, cellRenderer=empty_renderer,
    )
    for hidden in ("_etag", "_phones_raw", "_emails_raw", "_addresses_raw", "_primary_phone_col"):
        gb.configure_column(hidden, hide=True)

    # Oluşturulma: salt okunur
    gb.configure_column("Oluşturulma", editable=False)

    # Primary telefon vurgusu
    primary_style = JsCode("""
function(p){
    if(p.data&&p.data._primary_phone_col===p.colDef.field&&p.value)
        return{'fontWeight':'600','color':'#1d64d8'};
    return null;
}""")
    gb.configure_column("Cep Telefonu", cellStyle=primary_style)
    gb.configure_column("2. Telefon",   cellStyle=primary_style)

    # Ad: checkbox burada — ayrı sütun yok, layout temiz kalır
    gb.configure_column("Ad", checkboxSelection=True, headerCheckboxSelection=True,
                        headerCheckboxSelectionFilteredOnly=True, width=130)

    # Etiketler pill renderer
    pill_renderer = JsCode("""
(function(){
    function P(){}
    P.prototype.init=function(params){
        var palette=[['#1d64d8','#e8f0fd'],['#047857','#e6f6ef'],['#b45309','#fdf3e1'],['#6d28d9','#f1ebfd'],['#be123c','#fdebef'],['#0e7490','#e5f6f9']];
        function pick(s){var h=0;for(var k=0;k<s.length;k++){h=(h*31+s.charCodeAt(k))|0;}return palette[Math.abs(h)%palette.length];}
        this.eGui=document.createElement('div');
        this.eGui.style.cssText='display:flex;align-items:center;flex-wrap:wrap;gap:4px;height:100%;';
        if(!params.value)return;
        var self=this;
        params.value.split(',').map(function(s){return s.trim();}).filter(Boolean).forEach(function(lbl,i){
            var c=pick(lbl),span=document.createElement('span');
            span.textContent=lbl;
            span.style.cssText='background:'+c[1]+';color:'+c[0]+';border-radius:999px;padding:1px 8px;font-size:12px;line-height:18px;font-weight:500;white-space:nowrap;';
            self.eGui.appendChild(span);
        });
    };
    P.prototype.getGui=function(){return this.eGui;};
    P.prototype.refresh=function(){return false;};
    return P;
})()""")
    gb.configure_column("Etiketler", cellRenderer=pill_renderer, wrapText=False)

    # Kullanıcının gizlediği display kolonlarını hide=True yap
    # (DataFrame'i kesmek yerine gridOptions'da gizlemek grid state'ini korur)
    visible_set = set(st.session_state.get("visible_cols", DISPLAY_COLS))
    for col in DISPLAY_COLS:
        if col not in visible_set and col in df.columns:
            gb.configure_column(col, hide=True)

    # Column widths
    for col, width in COL_WIDTHS.items():
        if col in df.columns:
            gb.configure_column(col, width=width)

    if st.session_state.get("_clear_sel"):
        st.session_state["_clear_sel"] = False
        pre_sel = []
    else:
        pre_sel = st.session_state.get("selected_rows", [])
    gb.configure_selection(
        selection_mode="multiple",
        use_checkbox=False,
        header_checkbox=False,
        pre_selected_rows=pre_sel,
    )
    # initialState: silme/kaydetme sonrası tablo yeniden kurulunca kullanıcının kolon
    # filtreleri, sıralaması ve kaydırma konumu geri gelsin.
    # DİKKAT: initialState verildiğinde AG Grid kolonlardaki hide=True ayarını yok sayıp
    # state'teki görünürlüğü kullanıyor. Görünürlük/sıra state'te yoksa TÜM kolonlar
    # (_etag, _phones_raw gibi dahili alanlar dahil) açılıyordu. Bu yüzden ikisi de her
    # zaman bizim ayarımızdan açıkça verilir.
    hidden_ids = [c for c in INTERNAL_COLS if c != "_resource_name" and c in df.columns]
    hidden_ids += [c for c in DISPLAY_COLS if c not in visible_set and c in df.columns]
    initial_state = dict(st.session_state.get("grid_ui_state") or {})
    initial_state["columnVisibility"] = {"hiddenColIds": hidden_ids}
    initial_state["columnOrder"] = {"orderedColIds": list(df.columns)}

    gb.configure_pagination(enabled=False)
    gb.configure_grid_options(
        domLayout="normal",
        suppressRowClickSelection=False,
        rowHeight=40,
        headerHeight=42,
        rowStyle={"cursor": "pointer"},
        initialState=initial_state,
        # NOT: getRowId VERİLMEMELİ. st-aggrid düzenlenen/seçilen satırları geri döndürürken
        # kendi "::auto_unique_id::" kimliğiyle eşleştiriyor; getRowId verilince bu eşleşme
        # bozuluyor ve düzenlemeler boş dönüyor ("Kaydedilecek değişiklik yok").
    )
    return gb.build()


# Modern, sade tablo teması — ana renk .streamlit/config.toml'daki primaryColor ile aynı
GRID_THEME = StAggridTheme(base="quartz").withParams(
    accentColor="#1d64d8",
    fontFamily="-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif",
    fontSize=14,
    headerFontSize=13,
    headerFontWeight=600,
    headerBackgroundColor="#ffffff",
    headerTextColor="#4b5563",
    foregroundColor="#1f2937",
    borderColor="#e3e7ee",
    rowHoverColor="#f3f7fe",
    selectedRowBackgroundColor="#e8f0fd",
    wrapperBorderRadius=0,
    spacing=6,
)


def render_grid(df_display: pd.DataFrame, reload: bool = True, grid_key: str = "main_grid"):
    """
    reload=True  → AgGrid veriyi sıfırdan yükler (filter değişimi, kayıt sonrası yenileme)
    reload=False → Grid mevcut state'ini korur; kullanıcı editlerini kaybetmez
    grid_key     → Sütun listesi değişince key değişir; AgGrid cache'i temizlenir
    """
    # st-aggrid verilen DataFrame'e "::auto_unique_id::" kolonunu YERİNDE ekliyor.
    # Kopya veriyoruz ki bizim verimize (grid_data) yazılmasın; yazılırsa bir sonraki
    # turda gerçek kolon gibi tabloda/menüde görünüyordu. Kalmışsa da temizle.
    df_display = df_display.drop(columns=["::auto_unique_id::"], errors="ignore")
    grid_options = build_grid_options(df_display)
    response = AgGrid(
        df_display.copy(),
        gridOptions=grid_options,
        update_mode=GridUpdateMode.VALUE_CHANGED | GridUpdateMode.SELECTION_CHANGED,
        data_return_mode=DataReturnMode.FILTERED_AND_SORTED,
        fit_columns_on_grid_load=False,
        reload_data=reload,
        theme=GRID_THEME,
        height=680,
        allow_unsafe_jscode=True,
        enable_enterprise_modules=False,
        key=grid_key,
    )

    # Tablonun o anki durumunu sakla (bir sonraki yeniden yüklemede initialState olarak verilir).
    # Seçim ve kolon görünürlüğü/sırası bizde yönetildiği için dahil edilmez.
    try:
        gs = response.grid_state
    except Exception:
        gs = None
    if isinstance(gs, dict) and gs:
        kept = {k: gs[k] for k in ("filter", "sort", "scroll", "columnSizing") if gs.get(k)}
        st.session_state["grid_ui_state"] = kept

    # Normalise response (dict vs AgGridReturn object)
    try:
        raw_data = response["data"]
        raw_sel = response["selected_rows"]
    except (TypeError, KeyError):
        raw_data = response.data if response.data is not None else df_display
        raw_sel = response.selected_rows

    if isinstance(raw_data, pd.DataFrame):
        edited_df = raw_data.fillna("")
    elif raw_data is not None:
        edited_df = pd.DataFrame(raw_data).fillna("")
    else:
        edited_df = df_display.copy()

    # selected_rows may be a DataFrame, list, or None — always normalise to list
    if raw_sel is None:
        selected_rows = []
    elif isinstance(raw_sel, pd.DataFrame):
        selected_rows = raw_sel.to_dict("records")
    else:
        selected_rows = list(raw_sel) if raw_sel else []

    return edited_df, selected_rows


# ─── Turkish text helpers ────────────────────────────────────────────────────

def turkish_upper(s: str) -> str:
    """'i'→'İ', 'ı'→'I', diğerleri normal upper."""
    return s.replace("i", "İ").replace("ı", "I").upper()


def turkish_title(s: str) -> str:
    """Her kelimenin ilk harfini Türkçe kurallarla büyütür, geri kalanı küçültür."""
    def _cap_word(w: str) -> str:
        if not w:
            return w
        first = w[0]
        rest  = w[1:]
        first_up = "İ" if first == "i" else ("I" if first == "ı" else first.upper())
        # Büyük I'yı küçültürken ı yapmalıyız; İ→i Python'da zaten doğru
        rest_low = rest.replace("I", "ı").lower()
        return first_up + rest_low
    return " ".join(_cap_word(word) for word in s.split(" "))


def _mark_bulk_edit(rn: str, col: str, new_val: str):
    """pending_edits'e yazar VE grid_data'yı günceller.
    Bu sayede _sync_pending_edits grid'den gelen eski veriyle değişikliği silmez."""
    st.session_state.pending_edits.setdefault(rn, {})[col] = new_val
    gd = st.session_state.grid_data
    if gd is not None and col in gd.columns and "_resource_name" in gd.columns:
        gd.loc[gd["_resource_name"] == rn, col] = new_val
    st.session_state.force_grid_reload = True


def _apply_email_lowercase(resource_names: list) -> int:
    """E-posta ve 2. E-posta alanlarındaki büyük harfleri küçültür (bekleyen değişiklik olarak).

    Önceki sürüm df_original'ı da değiştiriyordu; bu yüzden kaydederken orijinal ile yeni
    değer aynı görünüyor ve değişiklik Google'a hiç gönderilmiyordu.
    """
    original_df = st.session_state.df_original
    pending     = st.session_state.pending_edits
    count = 0
    for rn in resource_names:
        rows = original_df[original_df["_resource_name"] == rn]
        if rows.empty:
            continue
        row = rows.iloc[0]
        changed = False
        for col in ["E-posta", "2. E-posta"]:
            cur = pending.get(rn, {}).get(col, _s(row.get(col, "")))
            if cur.lower() != cur:
                _mark_bulk_edit(rn, col, cur.lower())
                changed = True
        if changed:
            count += 1
    return count


def _apply_bulk_case(resource_names: list, mode: str) -> int:
    """Seçili kişilerin Ad & Soyad alanlarına toplu harf dönüşümü uygular.
    mode: 'title' | 'upper'
    """
    original_df = st.session_state.df_original
    pending     = st.session_state.pending_edits
    fn = turkish_title if mode == "title" else turkish_upper
    count = 0
    for rn in resource_names:
        rows = original_df[original_df["_resource_name"] == rn]
        if rows.empty:
            continue
        row = rows.iloc[0]
        cur_ad    = pending.get(rn, {}).get("Ad",    _s(row.get("Ad",    "")))
        cur_soyad = pending.get(rn, {}).get("Soyad", _s(row.get("Soyad", "")))
        new_ad    = fn(cur_ad)
        new_soyad = fn(cur_soyad)
        changed = False
        if new_ad != _s(row.get("Ad", "")):
            _mark_bulk_edit(rn, "Ad", new_ad)
            changed = True
        if new_soyad != _s(row.get("Soyad", "")):
            _mark_bulk_edit(rn, "Soyad", new_soyad)
            changed = True
        if changed:
            count += 1
    return count


# ─── Edit tracking ────────────────────────────────────────────────────────────

EDITABLE_COLS = [
    "Ad", "Soyad", "Cep Telefonu", "2. Telefon",
    "E-posta", "2. E-posta", "Etiketler", "Şirket", "Ünvan", "Notlar", "Adres",
]


def _s(val) -> str:
    return str(val or "").strip()


def _search_norm(s: str) -> str:
    """Arama için küçük harf. 'İ'.lower() Python'da 'i̇' (noktalı) ürettiği için
    önce 'İ'→'i' yapılır; böylece 'istanbul' araması 'İstanbul'u bulur."""
    return s.replace("İ", "i").lower()


def _sync_pending_edits(edited_df: pd.DataFrame):
    """VALUE_CHANGED rerun'ında çağrılır.
    edited_df ile df_original arasındaki farkları pending_edits'e yazar.
    Bu sayede save butonuna basınca AgGrid'den bağımsız olarak doğru veri kullanılır."""
    original_df = st.session_state.df_original
    pending = st.session_state.pending_edits

    for _, row in edited_df.iterrows():
        rn = _s(row.get("_resource_name", ""))
        if not rn:
            continue
        orig_rows = original_df[original_df["_resource_name"] == rn]
        if orig_rows.empty:
            continue
        orig_row = orig_rows.iloc[0]

        for col in EDITABLE_COLS:
            new_val = _s(row.get(col, ""))
            orig_val = _s(orig_row.get(col, ""))
            if new_val != orig_val:
                if rn not in pending:
                    pending[rn] = {}
                pending[rn][col] = new_val
            elif rn in pending and col in pending[rn]:
                # Kullanıcı değeri geri aldı
                del pending[rn][col]
                if not pending[rn]:
                    del pending[rn]


# ─── Save ─────────────────────────────────────────────────────────────────────

def save_changes():
    """pending_edits'teki değişiklikleri Google API'ye gönderir."""
    service = st.session_state.service
    original_df = st.session_state.df_original
    pending = st.session_state.pending_edits
    groups_map_inv = st.session_state.groups_map_inv

    if not pending:
        return 0, [], []

    saved = 0
    errors = []
    details = []  # [(isim, gönderilen_alanlar, yeni_etag)]

    for rn, changes in list(pending.items()):
        orig_rows = original_df[original_df["_resource_name"] == rn]
        if orig_rows.empty:
            continue
        orig_row = orig_rows.iloc[0]
        etag = _s(orig_row.get("_etag", ""))
        name_str = f"{orig_row.get('Ad', '')} {orig_row.get('Soyad', '')}".strip() or rn

        # Orijinal satırın üstüne değişiklikleri uygula
        new_row = orig_row.to_dict()
        new_row.update(changes)

        try:
            field_result = contacts_api.update_contact(
                service, rn, etag, new_row, orig_row.to_dict()
            )

            old_labels = _s(orig_row.get("Etiketler", ""))
            new_labels = _s(new_row.get("Etiketler", old_labels))
            new_created = contacts_api.sync_contact_labels(
                service, rn, old_labels, new_labels, groups_map_inv,
            )
            for grn, name in new_created:
                st.session_state.groups_map[grn] = name

            labels_changed = old_labels != new_labels
            if field_result is not None or labels_changed:
                saved += 1
                updated_fields = field_result.get("_updated_fields", []) if field_result else []
                if labels_changed:
                    updated_fields.append("labels")
                new_etag = field_result.get("etag", "?") if field_result else "labels-only"
                details.append((name_str, updated_fields, new_etag))

        except Exception as exc:
            errors.append(f"{name_str}: {exc}")

    return saved, errors, details


# ─── Seçili kişiler: işlemler ─────────────────────────────────────────────────

def _after_bulk_op():
    """Toplu işlem sonrası: seçimi temizle, grid'i yeni değerlerle yeniden çiz."""
    st.session_state.selected_rows = []
    st.session_state["_clear_sel"] = True
    st.session_state["grid_epoch"] = st.session_state.get("grid_epoch", 0) + 1
    st.session_state.force_grid_reload = True


def _open_dialog(kind: str, arg=None):
    """Dialog'u bir sonraki adımda (popover dışında, sayfa seviyesinde) aç."""
    st.session_state["_open_dialog"] = (kind, arg)


def _render_pending_dialog():
    req = st.session_state.pop("_open_dialog", None)
    if not req:
        return
    kind, arg = req
    if kind == "new":
        new_contact_dialog()
    elif kind == "detail":
        contact_detail_dialog(arg)
    elif kind == "tr":
        turkish_fix_dialog(arg)
    elif kind == "delete":
        confirm_delete_dialog(arg)


def _apply_label_change(resource_names: list, label: str, add: bool):
    service = st.session_state.service
    grn = st.session_state.groups_map_inv.get(label)
    if grn is None:
        st.error(f"'{label}' etiketi bulunamadı. Seçenekler → Google'dan yeniden yükle.")
        return
    try:
        if add:
            contacts_api.assign_labels_to_contacts(service, resource_names, grn)
        else:
            contacts_api.remove_label_from_contacts(service, resource_names, grn)
    except Exception as exc:
        st.error(f"Etiket {'eklenemedi' if add else 'çıkarılamadı'}: {exc}")
        return

    dfs_to_update = [st.session_state.df, st.session_state.df_original]
    if st.session_state.grid_data is not None:
        dfs_to_update.append(st.session_state.grid_data)
    for rn in resource_names:
        for df_ref in dfs_to_update:
            mask = df_ref["_resource_name"] == rn
            if mask.any():
                cur = str(df_ref.loc[mask, "Etiketler"].iloc[0] or "").strip()
                lbls = {l.strip() for l in cur.split(",") if l.strip()}
                lbls = lbls | {label} if add else lbls - {label}
                df_ref.loc[mask, "Etiketler"] = ", ".join(sorted(lbls))
        # Etiketler alanındaki eski bekleyen düzenleme, kaydette bu işlemi geri almasın
        if rn in st.session_state.pending_edits:
            st.session_state.pending_edits[rn].pop("Etiketler", None)
            if not st.session_state.pending_edits[rn]:
                del st.session_state.pending_edits[rn]

    verb = "eklendi" if add else "çıkarıldı"
    st.toast(f"'{label}' etiketi {len(resource_names)} kişiye {verb}.", icon=":material/label:")
    _after_bulk_op()
    st.rerun()


@st.dialog("Kişileri sil")
def confirm_delete_dialog(resource_names: list):
    service = st.session_state.service
    df_all = st.session_state.df
    rows = df_all[df_all["_resource_name"].isin(resource_names)]
    names = [f"{a} {s}".strip() or "(İsimsiz)" for a, s in zip(rows["Ad"], rows["Soyad"])]
    n = len(resource_names)

    st.markdown(f"**{n} kişi** Google Kişiler'den silinecek.")
    preview = ", ".join(names[:8]) + (f" ve {n - 8} kişi daha" if n > 8 else "")
    st.caption(preview)
    st.caption("Silmeden önce yedek alınır; **Seçenekler** menüsünden indirebilirsin.")

    c1, c2 = st.columns(2)
    if c1.button("Vazgeç", use_container_width=True, key="del_cancel"):
        st.rerun()
    with c2:
        if st.button("Sil", type="primary", icon=":material/delete:",
                     use_container_width=True, key="danger_delete"):
            try:
                # Lokalde tüm rehberin yedeği backups/ klasörüne yazılır (web'de disk geçici).
                if not auth.IS_CLOUD:
                    contacts_api.backup_csv(df_all, write_to_disk=True)
                # Her iki ortamda: silinen kişilerin yedeği menüden indirilebilir.
                _, deleted_bytes = contacts_api.backup_csv(rows, write_to_disk=False)
                st.session_state.last_backup = {
                    "name": f"silinenler_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
                    "data": deleted_bytes,
                    "count": n,
                }
                with st.spinner("Siliniyor…"):
                    contacts_api.delete_contacts(service, resource_names)
            except Exception as e:
                st.error(f"Silinemedi: {e}")
                return
            st.session_state.df = df_all[~df_all["_resource_name"].isin(resource_names)]
            for rn in resource_names:
                st.session_state.pending_edits.pop(rn, None)
            st.session_state.selected_rows = []
            st.session_state["_clear_sel"] = True
            st.session_state["grid_epoch"] = st.session_state.get("grid_epoch", 0) + 1
            st.session_state.grid_data = None
            st.session_state.data_version += 1
            st.toast(f"{n} kişi silindi.", icon=":material/delete:")
            st.rerun()


def _render_actions_menu(selected_rows: list, resource_names: list):
    """'İşlemler' menüsü — seçili kişilere uygulanan her şey tek yerde."""
    n = len(selected_rows)
    with st.popover("İşlemler", icon=":material/more_horiz:", disabled=(n == 0),
                    use_container_width=True):
        with st.container(key="menu_actions"):
            if n == 1:
                if st.button("Kişi detayını göster", icon=":material/person:", type="tertiary",
                             use_container_width=True, key="act_detail"):
                    _open_dialog("detail", resource_names[0])
                st.divider()

            st.caption("ETİKET")
            sel_group = st.selectbox(
                "Etiket", sorted(st.session_state.groups_map_inv.keys()), index=None,
                placeholder="Etiket seç…", label_visibility="collapsed", key="bulk_label_sel",
            )
            b1, b2 = st.columns(2)
            if b1.button("Ekle", icon=":material/add:", disabled=sel_group is None,
                         use_container_width=True, key="act_label_add"):
                _apply_label_change(resource_names, sel_group, add=True)
            if b2.button("Çıkar", icon=":material/remove:", disabled=sel_group is None,
                         use_container_width=True, key="act_label_remove"):
                _apply_label_change(resource_names, sel_group, add=False)

            st.divider()
            st.caption("METİN DÜZELTME")
            if st.button("Baş harfleri büyük yap  ·  Ali Yılmaz", icon=":material/text_fields:",
                         type="tertiary", use_container_width=True, key="act_title"):
                cnt = _apply_bulk_case(resource_names, "title")
                _after_bulk_op()
                st.toast(f"{cnt} kişi düzenlendi — kaydetmeyi unutma.", icon=":material/edit:")
                st.rerun()
            if st.button("Tümünü büyük harf yap  ·  ALİ YILMAZ", icon=":material/format_size:",
                         type="tertiary", use_container_width=True, key="act_upper"):
                cnt = _apply_bulk_case(resource_names, "upper")
                _after_bulk_op()
                st.toast(f"{cnt} kişi düzenlendi — kaydetmeyi unutma.", icon=":material/edit:")
                st.rerun()
            if st.button("Türkçe karakterleri düzelt  ·  Yilmaz → Yılmaz", icon=":material/translate:",
                         type="tertiary", use_container_width=True, key="act_tr"):
                st.session_state.selected_rows = []
                st.session_state["_clear_sel"] = True
                st.session_state["grid_epoch"] = st.session_state.get("grid_epoch", 0) + 1
                _open_dialog("tr", resource_names)
            if st.button("E-postaları küçük harf yap", icon=":material/alternate_email:",
                         type="tertiary", use_container_width=True, key="act_email_lower"):
                cnt = _apply_email_lowercase(resource_names)
                if cnt:
                    _after_bulk_op()
                    st.toast(f"{cnt} kişinin e-postası düzenlendi — kaydetmeyi unutma.",
                             icon=":material/edit:")
                    st.rerun()
                else:
                    st.toast("E-postalarda büyük harf bulunamadı.", icon=":material/info:")

            st.divider()
            df_all = st.session_state.df
            st.download_button(
                "Seçilenleri dışa aktar (CSV)",
                data=_csv_bytes(df_all[df_all["_resource_name"].isin(resource_names)]),
                file_name=f"secilen_kisiler_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
                mime="text/csv", icon=":material/download:", type="tertiary",
                use_container_width=True, key="act_export_sel",
            )

            st.divider()
            if st.button("Sil", icon=":material/delete:", type="tertiary",
                         use_container_width=True, key="act_delete"):
                _open_dialog("delete", resource_names)


# ─── Durum çubuğu (tablonun hemen üstü) ───────────────────────────────────────

def render_status_bar(selected_rows: list, n_visible: int, list_stale: bool = False):
    """Her zaman aynı yerde ve aynı yükseklikte durur — seçim yapınca sayfa zıplamaz.
    Sol: seçim/kayıt sayısı · Orta: kaydedilmemiş değişiklikler · Sağ: işlemler."""
    n_sel = len(selected_rows)
    n_pending = len(st.session_state.pending_edits)
    resource_names = [r["_resource_name"] for r in selected_rows if r.get("_resource_name")]

    with st.container(key="statusbar"):
        c_info, c_cancel, c_pend, c_disc, c_save, c_act = st.columns(
            [2.2, 1.1, 2.4, 0.9, 1.2, 1.2], vertical_alignment="center",
        )
        if n_sel == 1:
            row = selected_rows[0]
            name = f"{row.get('Ad', '')} {row.get('Soyad', '')}".strip() or "İsimsiz"
            c_info.markdown(f"**{name}** seçili")
        elif n_sel > 1:
            c_info.markdown(f"**{n_sel} kişi seçili**")
        else:
            c_info.markdown(f'<span class="muted">{n_visible} kişi gösteriliyor</span>',
                            unsafe_allow_html=True)

        if c_cancel.button("Seçimi kaldır", type="tertiary", disabled=(n_sel == 0),
                           key="clear_sel_btn"):
            _after_bulk_op()
            st.rerun()

        if n_pending:
            c_pend.markdown(
                f":orange[:material/edit_note:] **{n_pending} kişide kaydedilmemiş değişiklik**"
            )
        elif list_stale:
            if c_pend.button("Listeyi güncelle", icon=":material/refresh:", type="tertiary",
                             help="Silme/kaydetme sonrası filtreye artık uymayan kişileri çıkarır, "
                                  "yeni uyanları ekler.", key="refresh_view_btn"):
                _reset_view_snapshot()
                st.rerun()

        discard = c_disc.button("Vazgeç", type="tertiary", disabled=(n_pending == 0),
                                use_container_width=True, key="discard_btn")
        # Kaydet her zaman tıklanabilir: hücre düzenlenirken doğrudan Kaydet'e basılırsa
        # tıklama kaybolmasın. Bekleyen değişiklik varsa mavi (primary) olur.
        save = c_save.button(
            f"Kaydet ({n_pending})" if n_pending else "Kaydet", icon=":material/save:",
            type="primary" if n_pending else "secondary",
            use_container_width=True, key="save_btn",
        )
        with c_act:
            _render_actions_menu(selected_rows, resource_names)

    if discard:
        st.session_state.pending_edits = {}
        st.session_state.grid_data = None
        st.session_state.data_version += 1
        _after_bulk_op()
        st.toast("Değişiklikler geri alındı.", icon=":material/undo:")
        st.rerun()

    if save:
        with st.spinner("Kaydediliyor…"):
            saved, errors, _details = save_changes()
        if errors:
            # Toast birkaç saniyede kaybolur; hatalar kalıcı gösterilsin.
            st.session_state["_save_errors"] = errors
        if saved > 0:
            st.toast(f"{saved} kişi kaydedildi.", icon=":material/check_circle:")
            st.session_state.pending_edits = {}
            _after_bulk_op()
            load_data(show_spinner=False)
            st.rerun()
        elif not errors:
            st.toast("Kaydedilecek değişiklik yok.", icon=":material/info:")

    errs = st.session_state.get("_save_errors")
    if errs:
        st.error("**Bazı kişiler kaydedilemedi:**\n\n" + "\n".join(f"- {e}" for e in errs))
        if st.button("Tamam", key="dismiss_errors"):
            st.session_state["_save_errors"] = None
            st.rerun()


# ─── Üst bar ──────────────────────────────────────────────────────────────────

FILTER_OPTIONS = [
    "Tümü", "Telefonu olmayanlar", "E-postası olmayanlar", "Şirketi olmayanlar",
    "Yinelenen isimler", "Yinelenen telefonlar", "Birden fazla etiketli",
]
ALL_LABELS = "Tüm etiketler"


def render_top_bar(n_total: int):
    with st.container(key="topbar"):
        # Buton kolonları (Seçenekler / Kişi ekle) ikon + yazıya yetecek genişlikte
        c_title, c_search, c_filter, c_label, c_opts, c_add = st.columns(
            [1.1, 3.4, 1.7, 1.6, 1.6, 1.4], vertical_alignment="center",
        )
        c_title.markdown(
            f'<div class="app-title">Kişiler</div><div class="app-sub">{n_total} kişi</div>',
            unsafe_allow_html=True,
        )
        st.session_state.search_query = c_search.text_input(
            "Ara", placeholder="Ad, telefon, e-posta veya not ara…", icon=":material/search:",
            label_visibility="collapsed", key="search_input",
        )
        st.session_state.active_filter = c_filter.selectbox(
            "Filtre", FILTER_OPTIONS, label_visibility="collapsed", key="filter_select",
            format_func=lambda f: "Tüm kişiler" if f == "Tümü" else f,
        )
        c_label.selectbox(
            "Etiket", [ALL_LABELS] + sorted(st.session_state.groups_map_inv.keys()),
            label_visibility="collapsed", key="label_select",
        )
        with c_opts:
            render_options_menu()
        if c_add.button("Kişi ekle", icon=":material/person_add:", type="primary",
                        use_container_width=True, key="add_contact_btn"):
            _open_dialog("new")


# ─── Stil ─────────────────────────────────────────────────────────────────────
# Renk/yazı tipi temel olarak .streamlit/config.toml'dan gelir; burada sadece düzen.
# Seçiciler Streamlit'in kararlı `st-key-<key>` sınıflarını kullanır.

APP_CSS = """
<style>
header[data-testid="stHeader"] { display: none !important; }
.block-container { padding-top: 1.1rem !important; padding-bottom: 1rem !important; }

.app-title { font-size: 1.4rem; font-weight: 700; line-height: 1.15; }
.app-sub   { font-size: 0.85rem; color: #6b7280; }
.muted     { color: #6b7280; }

/* Durum çubuğu: tablonun başlığına yapışık açık gri şerit */
.st-key-statusbar {
    background: #f6f8fb;
    border: 1px solid #e3e7ee;
    border-bottom: none;
    border-radius: 10px 10px 0 0;
    padding: 4px 12px;
    margin-bottom: -1rem;
    min-height: 50px;
}

/* Üst bar ve durum şeridinde buton yazıları asla alt satıra kaymasın;
   yer daralırsa sığmayan kısım "…" ile kısalsın */
.st-key-topbar button, .st-key-statusbar button { min-width: 0; }
.st-key-topbar button p, .st-key-statusbar button p {
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}

/* Menü öğeleri sola yaslı, liste gibi */
.st-key-menu_actions .stButton button,
.st-key-menu_actions .stDownloadButton button,
.st-key-menu_options .stButton button,
.st-key-menu_options .stDownloadButton button { justify-content: flex-start; }
.st-key-menu_actions [data-testid="stCaptionContainer"],
.st-key-menu_options [data-testid="stCaptionContainer"] {
    font-size: 0.7rem; letter-spacing: 0.06em; font-weight: 600; margin-bottom: -0.4rem;
}
.st-key-menu_actions hr, .st-key-menu_options hr { margin: 0.35rem 0 !important; }

/* Tehlikeli işlemler kırmızı */
.st-key-act_delete button, .st-key-act_delete button p { color: #dc2626 !important; }
.st-key-danger_delete button {
    background: #dc2626 !important; border-color: #dc2626 !important; color: #fff !important;
}
.st-key-danger_delete button:hover { background: #b91c1c !important; border-color: #b91c1c !important; }
</style>
"""


# ─── Görünüm (filtre + etiket + arama) ────────────────────────────────────────

def _compute_view(df: pd.DataFrame, active_filter: str, active_label: str, raw_query: str) -> pd.DataFrame:
    df_view = contacts_api.apply_filter(df, active_filter)
    if active_label != ALL_LABELS and not df_view.empty:
        has_label = df_view["Etiketler"].map(
            lambda x: active_label in [l.strip() for l in str(x).split(",")]
        )
        df_view = df_view[has_label].reset_index(drop=True)
    query = _search_norm(raw_query)
    if query and not df_view.empty:
        # Sadece görünen veri kolonlarında ara (gizli JSON kolonları sahte eşleşme üretiyordu).
        # regex=False: "+90", "(", "." gibi karakterler güvenli.
        search_cols = [c for c in DISPLAY_COLS if c in df_view.columns]
        haystack = df_view[search_cols].astype(str).agg("\x1f".join, axis=1).map(_search_norm)
        df_view = df_view[haystack.str.contains(query, regex=False)].reset_index(drop=True)
    return df_view


def _reset_view_snapshot():
    st.session_state.view_snapshot = None
    st.session_state.view_version = st.session_state.get("view_version", 0) + 1


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    init_state()

    if not st.session_state.authenticated:
        handle_auth_page()
        return

    if st.session_state.df is None:
        if not safe_load_data():
            return

    st.markdown(APP_CSS, unsafe_allow_html=True)

    render_top_bar(len(st.session_state.df))

    # ── Filtre + etiket + arama ─────────────────────────────────────────────
    df_all = st.session_state.df
    active_label = st.session_state.get("label_select", ALL_LABELS)
    raw_query = st.session_state.search_query.strip()
    df_fresh = _compute_view(df_all, st.session_state.active_filter, active_label, raw_query)

    # Çalışma listesi: filtre/etiket/arama ile oluşan alt liste, kriterler değişene kadar
    # SABİT kalır. Böylece kayıt silince veya düzeltip kaydedince (ör. "Yinelenen
    # telefonlar"da eşi silinen kayıt artık yinelenen sayılmasa da) liste dağılmaz.
    crit_key = (st.session_state.active_filter, active_label, raw_query)
    if st.session_state.get("_last_crit_key") not in (None, crit_key):
        # Kriter değişti → yeni liste en baştan görünsün (eski kaydırma konumu taşınmasın)
        (st.session_state.get("grid_ui_state") or {}).pop("scroll", None)
    st.session_state["_last_crit_key"] = crit_key
    has_criteria = crit_key != ("Tümü", ALL_LABELS, "")
    list_stale = False
    if has_criteria:
        snap = st.session_state.get("view_snapshot")
        if snap and snap["key"] == crit_key:
            keep = set(snap["rns"])
            df_view = df_all[df_all["_resource_name"].isin(keep)].reset_index(drop=True)
            list_stale = set(df_fresh["_resource_name"]) != set(df_view["_resource_name"])
        else:
            df_view = df_fresh
            st.session_state.view_snapshot = {"key": crit_key,
                                              "rns": list(df_fresh["_resource_name"])}
    else:
        st.session_state.view_snapshot = None
        df_view = df_fresh

    # Dahili kolonlar her zaman grid'e gider; gizli display kolonları gridOptions'da hide=True.
    internal_cols = [c for c in INTERNAL_COLS if c in df_view.columns]
    vis = st.session_state.visible_cols
    display_cols = (
        [c for c in vis if c in df_view.columns] +
        [c for c in DISPLAY_COLS if c not in set(vis) and c in df_view.columns]
    )
    df_view = df_view[internal_cols + display_cols]

    # ── Reload kararı: filtre/etiket/arama/veri/görünür sütunlar değişince ──
    grid_state_key = (
        st.session_state.active_filter,
        active_label,
        st.session_state.search_query,
        st.session_state.data_version,
        st.session_state.get("view_version", 0),
        tuple(st.session_state.visible_cols),
    )
    should_reload = grid_state_key != st.session_state._grid_state
    st.session_state._grid_state = grid_state_key

    force_grid_reload = st.session_state.force_grid_reload
    if force_grid_reload:
        st.session_state.force_grid_reload = False

    if should_reload or st.session_state.grid_data is None:
        st.session_state.grid_data = df_view.copy()

    # Durum çubuğu grid'in ÜSTÜNDE görünür ama grid'den SONRA doldurulur
    # (seçim ve bekleyen değişiklik sayısı o anki grid durumundan gelir).
    status_slot = st.container()

    if df_view.empty:
        no_criteria = (st.session_state.active_filter == "Tümü" and active_label == ALL_LABELS
                       and not st.session_state.search_query.strip())
        with status_slot:
            render_status_bar([], 0, list_stale)
        if no_criteria:
            title, sub = "Henüz kişi yok", "Sağ üstteki **Kişi ekle** ile başlayabilirsin."
        else:
            title, sub = "Sonuç bulunamadı", "Aramayı, filtreyi veya etiketi değiştirmeyi dene."
        st.markdown(f"<div style='text-align:center;padding:3rem 1rem 0.5rem;"
                    f"font-size:1.05rem;font-weight:600;'>{title}</div>", unsafe_allow_html=True)
        st.markdown(f"<div style='text-align:center;color:#6b7280;'>{sub}</div>",
                    unsafe_allow_html=True)
        _render_pending_dialog()
        return

    reload_grid = should_reload or force_grid_reload
    # grid_epoch: silme/toplu işlem sonrası artar → tablo sıfırdan kurulur. AG Grid seçimi
    # satır sırasıyla tuttuğu için, aksi hâlde silinen satırların yerine gelen kayıtlar
    # seçili görünüyordu. Filtre/sıralama/kaydırma grid_ui_state ile geri yüklenir.
    grid_key = f"mg_{st.session_state.get('grid_epoch', 0)}_" + "_".join(st.session_state.visible_cols)
    edited_df, grid_selection = render_grid(
        st.session_state.grid_data, reload=reload_grid, grid_key=grid_key,
    )
    st.session_state.selected_rows = grid_selection

    # Hücre düzenlemelerini bekleyen değişikliklere yaz (sayaç doğru görünsün diye önce)
    if not reload_grid and edited_df is not None and not edited_df.empty:
        _sync_pending_edits(edited_df)

    with status_slot:
        render_status_bar(grid_selection, len(df_view), list_stale)

    _render_pending_dialog()


if __name__ == "__main__":
    main()
