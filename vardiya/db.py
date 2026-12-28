"""Mobil ve servis panelleri için ortak DB bağlantısı."""
DB_MODULE_VERSION = "2026.12.25-1"  # panellerde gösterilir; dağıtım tazeliğini doğrular

import calendar
import math
import streamlit as st
import psycopg2
from datetime import datetime, timedelta, date
from typing import Optional
from psycopg2.extras import RealDictCursor

RETENTION_DAYS = 6  # servis: son 7 gün (bugün dahil) + tarihsiz kotalar
MOBIL_HISTORY_MONTHS = 2  # mobil geçmiş görüntüleme: son 2 ay

JOB_INSERT_SQL = """
    INSERT INTO jobs (
        group_id, date, customer_id, job_type, price_worker, price_customer,
        job_tag, is_prepaid, contact_phone, location_url, staff_name, staff_phone
    ) VALUES %s
"""


def job_musteri_telefon(job):
    """Telefon: müşteri profili öncelikli."""
    return (job.get("customer_phone") or job.get("contact_phone") or "").strip()


def job_musteri_konum(job):
    """Konum linki: müşteri profili öncelikli."""
    return (job.get("customer_location") or job.get("location_url") or "").strip()


def render_action_link(label, url=None, new_tab=False):
    """link_button eski Streamlit sürümlerinde key desteklemez; HTML link kullan."""
    if url:
        tgt = ' target="_blank" rel="noopener"' if new_tab else ""
        st.markdown(
            f'<a class="action-link" href="{url}"{tgt}>{label}</a>',
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            f'<span class="action-link-disabled">{label}</span>',
            unsafe_allow_html=True,
        )


TIP_LABELS = {"pro": "Profesyonel", "student": "Öğrenci"}

JOB_TAGS = {
    "one_time": {
        "label": "Tek seferlik", "icon": "🔹", "css": "job-once",
        "color": "#1565c0", "bg": "#e3f2fd", "border": "#90caf9",
    },
    "hotel": {
        "label": "Otel", "icon": "🏨", "css": "job-hotel",
        "color": "#6a1b9a", "bg": "#f3e5f5", "border": "#ce93d8",
    },
    "turnkey": {
        "label": "Anahtar teslim", "icon": "🔑", "css": "job-anahtar",
        "color": "#2e7d32", "bg": "#e8f5e9", "border": "#81c784",
    },
    "subscription": {
        "label": "Abonelik", "icon": "🔄", "css": "job-subs",
        "color": "#e65100", "bg": "#fff3e0", "border": "#ffcc80",
    },
}
JOB_TAG_ORDER = ("one_time", "hotel", "turnkey", "subscription")
JOB_TAG_ADD_LABELS = (
    "Tek seferlik",
    "Otel",
    "Anahtar teslim",
    "Abonelik (kota)",
)
# Eski kayıtlar için karşılıklar (DB'de kalmış etiketler bozulmasın)
JOB_TAG_ALIASES = {"construction": "turnkey", "insaat": "turnkey"}


def normalize_job_tag(tag) -> str:
    t = (tag or "").strip()
    t = JOB_TAG_ALIASES.get(t, t)
    return t if t in JOB_TAGS else "one_time"


def is_subscription_tag(tag) -> bool:
    return normalize_job_tag(tag) == "subscription"


def job_tag_meta(tag):
    return JOB_TAGS[normalize_job_tag(tag)]


def job_tag_label(tag) -> str:
    return job_tag_meta(tag)["label"]


def job_tag_icon(tag) -> str:
    return job_tag_meta(tag)["icon"]


def job_tag_css(tag) -> str:
    return job_tag_meta(tag)["css"]


def job_tag_from_label(label) -> str:
    t = (label or "").strip().casefold()
    if t.startswith("abonelik"):
        return "subscription"
    if t.startswith("otel"):
        return "hotel"
    if t.startswith("anahtar") or t.startswith("inşaat") or t.startswith("insaat"):
        return "turnkey"
    return "one_time"


def job_tag_db_values(tag) -> list:
    """Etiketin DB'de bulunabilecek tüm yazımları (eski kayıtlar dahil)."""
    key = normalize_job_tag(tag)
    vals = [key] + [old for old, new in JOB_TAG_ALIASES.items() if new == key]
    if key == "one_time":
        vals.append("")
    return vals


def job_tag_option_index(tag) -> int:
    key = normalize_job_tag(tag)
    try:
        return JOB_TAG_ORDER.index(key)
    except ValueError:
        return 0


def job_tag_css_block() -> str:
    parts = []
    for meta in JOB_TAGS.values():
        parts.append(
            f".{meta['css']} {{ background-color: {meta['bg']}; border: 1px solid {meta['border']}; "
            f"color: {meta['color']} !important; padding: 4px 8px; border-radius: 6px; "
            f"font-size: 13px; display: inline-block; margin-bottom: 4px; font-weight: 700; }}"
        )
        parts.append(f".{meta['css']} * {{ color: {meta['color']} !important; }}")
        parts.append(
            f".servis-card.card-{meta['css']} {{ border-left: 6px solid {meta['color']}; }}"
        )
    return "\n    ".join(parts)


def ciro_by_tag(summaries):
    totals = {}
    for s in summaries:
        key = normalize_job_tag(s.get("job_tag"))
        totals[key] = totals.get(key, 0.0) + float(s.get("ciro") or 0)
    return totals


def lighten_hex(color, factor):
    """Rengi beyaza doğru açar — aynı etiketteki müşteriler ayırt edilsin."""
    h = (color or "#888888").lstrip("#")
    if len(h) != 6:
        return color
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    f = max(0.0, min(0.75, float(factor)))
    r, g, b = (int(v + (255 - v) * f) for v in (r, g, b))
    return f"#{r:02x}{g:02x}{b:02x}"


def customer_ciro_slices(summaries):
    """Her müşteri için bir dilim; dilimler etiketine göre sıralı ve renklendirilmiş."""
    totals = {}
    for s in summaries:
        val = float(s.get("ciro") or 0)
        if val <= 0:
            continue
        tag = normalize_job_tag(s.get("job_tag"))
        cust = (s.get("customer") or s.get("name") or "").strip() or "—"
        totals[(tag, cust)] = totals.get((tag, cust), 0.0) + val

    slices = []
    for tag in JOB_TAG_ORDER:
        items = sorted(
            ((c, v) for (t, c), v in totals.items() if t == tag),
            key=lambda x: (-x[1], x[0].casefold()),
        )
        meta = JOB_TAGS[tag]
        for i, (cust, val) in enumerate(items):
            slices.append({
                "tag": tag,
                "Etiket": meta["label"],
                "Müşteri": cust,
                "Ciro": val,
                "renk": lighten_hex(meta["color"], min(0.6, 0.13 * i)),
            })
    return slices


def _arc_angles(rows, toplam):
    """Dilimlere sıralı başlangıç/bitiş açısı (radyan) ver."""
    acc = 0.0
    for r in rows:
        r["theta"] = acc
        acc += 2 * math.pi * (r["Ciro"] / toplam if toplam else 0)
        r["theta2"] = acc
    return rows


def render_ciro_pie(summaries, title="Ay sonu ciro kaynağı"):
    """Dış halka: müşteri dilimleri. İç halka: etiket grupları."""
    dilimler = customer_ciro_slices(summaries)
    if not dilimler:
        st.caption("Bu dönemde ciro yok — pasta grafik için ziyaret kaydı gerekir.")
        return

    toplam = sum(r["Ciro"] for r in dilimler)
    for r in dilimler:
        r["Pay"] = (r["Ciro"] / toplam * 100) if toplam else 0
    _arc_angles(dilimler, toplam)

    etiketler = []
    for tag in JOB_TAG_ORDER:
        val = sum(r["Ciro"] for r in dilimler if r["tag"] == tag)
        if val <= 0:
            continue
        etiketler.append({
            "tag": tag,
            "Etiket": JOB_TAGS[tag]["label"],
            "Ciro": val,
            "Pay": (val / toplam * 100) if toplam else 0,
            "renk": JOB_TAGS[tag]["color"],
            "Müşteri sayısı": sum(1 for r in dilimler if r["tag"] == tag),
        })
    _arc_angles(etiketler, toplam)

    try:
        import pandas as pd
        import altair as alt

        def halka(rows, r0, r1, tooltip):
            return (
                alt.Chart(pd.DataFrame(rows))
                .mark_arc(innerRadius=r0, outerRadius=r1, stroke="#ffffff", strokeWidth=1)
                .encode(
                    theta=alt.Theta("theta:Q", scale=None),
                    theta2="theta2:Q",
                    color=alt.Color("renk:N", scale=None, legend=None),
                    tooltip=tooltip,
                )
            )

        ic = halka(etiketler, 0, 62, [
            alt.Tooltip("Etiket:N"),
            alt.Tooltip("Ciro:Q", format=",.0f", title="Etiket cirosu"),
            alt.Tooltip("Pay:Q", format=".1f", title="Pay %"),
            alt.Tooltip("Müşteri sayısı:Q"),
        ])
        dis = halka(dilimler, 68, 120, [
            alt.Tooltip("Müşteri:N"),
            alt.Tooltip("Etiket:N"),
            alt.Tooltip("Ciro:Q", format=",.0f"),
            alt.Tooltip("Pay:Q", format=".1f", title="Pay %"),
        ])
        st.altair_chart(
            alt.layer(ic, dis).properties(title=title, height=340),
            width="stretch",
        )
    except Exception:
        st.caption("Grafik çizilemedi — dağılım aşağıda listelenmiştir.")

    for e in etiketler:
        st.markdown(
            f"{job_tag_icon(e['tag'])} **{e['Etiket']}:** "
            f"{e['Ciro']:,.0f} ₺ (%{e['Pay']:.0f}) · {e['Müşteri sayısı']} müşteri"
        )
        for r in [d for d in dilimler if d["tag"] == e["tag"]]:
            st.caption(f"　• {r['Müşteri']} — {r['Ciro']:,.0f} ₺ (%{r['Pay']:.0f})")


def subscription_session_no(group_id) -> Optional[int]:
    """Abonelik oturum sırası: abc123_2 → 3 (group_id son eki + 1)."""
    gid = (group_id or "").strip()
    if not gid:
        return None
    parts = gid.rsplit("_", 1)
    if len(parts) == 2 and parts[1].isdigit():
        return int(parts[1]) + 1
    return None


def subscription_session_key(group_id):
    """Oturum anahtarı: (paket_id, oturum_indeksi)."""
    gid = (group_id or "").strip()
    if not gid:
        return None
    parts = gid.rsplit("_", 1)
    if len(parts) == 2 and parts[1].isdigit():
        return (parts[0], parts[1])
    return (gid, "")


def build_subscription_calendar_meta(rows):
    """Takvim ile aynı kota mantığı: toplam paket + tarih sırasına göre adım."""
    pkg_totals = {}
    pkg_sessions = {}
    for row in rows:
        if isinstance(row, dict):
            gid = (row.get("group_id") or "").strip()
            d = (row.get("date") or "").strip()
        else:
            gid = (row[0] or "").strip()
            d = (row[1] or "").strip() if len(row) > 1 else ""
        if not gid:
            continue
        pid = gid.split("_")[0]
        pkg_totals.setdefault(pid, set()).add(gid)
        if d:
            pkg_sessions.setdefault(pid, {})[gid] = d

    session_steps = {}
    for sessions_dict in pkg_sessions.values():
        sorted_sessions = sorted(
            sessions_dict.items(),
            key=lambda x: (
                datetime.strptime(x[1], "%d.%m.%Y") if x[1] else datetime.min,
                x[0],
            ),
        )
        for step, (gid, _) in enumerate(sorted_sessions, 1):
            session_steps[gid] = step

    return {
        "pkg_totals": {pid: len(sessions) for pid, sessions in pkg_totals.items()},
        "session_steps": session_steps,
    }


def subscription_label(job, meta=None) -> str:
    """Kota etiketi: [3/4] — admin takvimi ile aynı."""
    if not is_subscription_tag(job.get("job_tag")):
        return ""
    gid = (job.get("group_id") or "").strip()
    if not gid:
        return ""
    meta = meta or {}
    pid = gid.split("_")[0]
    total = meta.get("pkg_totals", {}).get(pid, 0)
    step = meta.get("session_steps", {}).get(gid)
    if step and total:
        return f" [{step}/{total}]"
    return ""


def job_visit_key(job):
    """Aynı ziyarete ait satırları grupla.

    - Abonelik: aynı müşteri + gün + paket → tek kart (2/4, 3/4 birlikte)
    - Tek seferlik: aynı müşteri + gün → tek kart
    """
    date = job.get("date") or ""
    gid = (job.get("group_id") or "").strip()
    cid = job.get("customer_id")
    tag = normalize_job_tag(job.get("job_tag"))

    if is_subscription_tag(tag):
        pid = gid.split("_")[0] if gid else ""
        if date and cid is not None and pid:
            return (date, "subpkg", str(cid), pid)
        sess = subscription_session_key(gid)
        if date and cid is not None and sess and sess[1]:
            return (date, "sub", str(cid), sess[1])
        if sess and sess[1]:
            return (date, "sub", sess[0], sess[1])
        if gid:
            return (date, "sub", gid)
        if cid is not None:
            return (date, "sub", f"c{cid}")
        return (date, "sub", str(job.get("id")))

    if cid is not None and date:
        return (date, tag, str(cid))
    if gid:
        return (date, tag, gid)
    return (date, tag, str(job.get("id")))


def visit_delete_action(group):
    """Ziyaret grubunun tamamını silmek için SQL."""
    j = visit_group_label(group)
    tag = normalize_job_tag(j.get("job_tag"))
    gid = (j.get("group_id") or "").strip()
    date = j.get("date") or ""
    cid = j.get("customer_id")

    if is_subscription_tag(tag):
        gids = {(r.get("group_id") or "").strip() for r in group if (r.get("group_id") or "").strip()}
        if len(gids) == 1:
            return ("DELETE FROM jobs WHERE group_id=%s", (next(iter(gids)),))
        if len(gids) > 1:
            return ("DELETE FROM jobs WHERE group_id = ANY(%s)", (list(gids),))
        ids = [r["id"] for r in group if r.get("id")]
        if ids:
            return ("DELETE FROM jobs WHERE id = ANY(%s)", (ids,))
    if date and cid is not None:
        return (
            "DELETE FROM jobs WHERE customer_id=%s AND COALESCE(date, '')=%s "
            "AND COALESCE(job_tag, '') = ANY(%s)",
            (cid, date, job_tag_db_values(tag)),
        )
    if gid:
        return (
            "DELETE FROM jobs WHERE group_id=%s AND COALESCE(date, '')=%s",
            (gid, date),
        )
    return None


def group_jobs_by_visit(jobs):
    """İş satırlarını ziyaret gruplarına ayır."""
    groups, order = {}, []
    for j in jobs:
        k = job_visit_key(j)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(j)
    return [groups[k] for k in order]


def summarize_personnel(rows):
    """Gruptaki personeli tip ve sayıya göre özetle."""
    counts = {"pro": 0, "student": 0}
    ucret = {"pro": 0.0, "student": 0.0}
    names = {"pro": [], "student": []}
    phones = {"pro": [], "student": []}
    for r in rows:
        tip = r.get("job_type") or "pro"
        if tip not in counts:
            tip = "pro"
        counts[tip] += 1
        ucret[tip] = float(r.get("price_worker") or 0)
        if r.get("staff_name"):
            names[tip].append(r.get("staff_name"))
        if r.get("staff_phone") is not None:
            phones[tip].append(r.get("staff_phone") or "")
    return counts, ucret, names, phones


def format_personnel_badge(counts, ucret=None):
    parts = []
    for tip in ("pro", "student"):
        n = counts.get(tip, 0)
        if n > 0:
            lbl = TIP_LABELS[tip]
            u = ""
            if ucret is not None and ucret.get(tip):
                u = f" · {ucret[tip]:,.0f} ₺/kişi"
            parts.append(f"**{n}** {lbl}{u}")
    return " · ".join(parts) if parts else "Personel yok"


def format_personnel_html(counts, ucret=None, names=None, phones=None):
    parts = []
    for tip in ("pro", "student"):
        n = counts.get(tip, 0)
        if n > 0:
            lbl = TIP_LABELS[tip]
            u = f" · {ucret[tip]:,.0f} ₺/kişi" if ucret and ucret.get(tip) else ""
            parts.append(f"<b>{n}</b> {lbl}{u}")
    line = " · ".join(parts) if parts else "Personel yok"
    if names:
        det = []
        for tip in ("pro", "student"):
            for nm, ph in zip(names.get(tip, []), phones.get(tip, [])):
                det.append(f"{nm}" + (f" ({ph})" if ph else ""))
        if det:
            line += "<br><span style='opacity:0.85'>" + ", ".join(det) + "</span>"
    return line


def personel_listesi_ozet(personeller):
    counts = {"pro": 0, "student": 0}
    ucret = {"pro": 0.0, "student": 0.0}
    for p in personeller:
        tip = p.get("tip") or "pro"
        counts[tip] = counts.get(tip, 0) + 1
        ucret[tip] = float(p.get("ucret") or 0)
    return format_personnel_badge(counts, ucret)


def expand_personnel_by_type(pro_n, pro_ucret, student_n, student_ucret, existing=None):
    """Tip ve sayıdan personel listesi oluştur."""
    existing = existing or {"pro": [], "student": [], "phones": {"pro": [], "student": []}}
    result = []
    for i in range(int(pro_n)):
        name = existing["pro"][i] if i < len(existing["pro"]) else f"Profesyonel {i + 1}"
        phone = existing["phones"]["pro"][i] if i < len(existing["phones"]["pro"]) else ""
        result.append({"tip": "pro", "ucret": float(pro_ucret), "name": name, "phone": phone})
    for i in range(int(student_n)):
        name = existing["student"][i] if i < len(existing["student"]) else f"Öğrenci {i + 1}"
        phone = existing["phones"]["student"][i] if i < len(existing["phones"]["student"]) else ""
        result.append({"tip": "student", "ucret": float(student_ucret), "name": name, "phone": phone})
    return result


def build_visit_db_rows(group_id, date_str, customer_id, job_tag, price_customer, personeller):
    """Tek ziyaret için DB insert satırları."""
    rows = []
    ilk = True
    for p in personeller:
        cut = float(price_customer) if ilk else 0.0
        ilk = False
        prepaid = 1 if cut > 0 else 0
        rows.append((
            group_id, date_str, customer_id, p["tip"], p["ucret"], cut, job_tag, prepaid,
            None, None, p.get("name"), p.get("phone") or None,
        ))
    return rows


def visit_group_label(group):
    """Grup temsil satırı."""
    return group[0] if group else {}


def subscription_labels_merged(group, meta=None) -> str:
    """Birleşik kart için kota etiketleri: [2/4, 3/4]."""
    meta = meta or {}
    j = visit_group_label(group)
    if not is_subscription_tag(j.get("job_tag")):
        return ""
    gid_steps = []
    seen = set()
    for row in group:
        gid = (row.get("group_id") or "").strip()
        if not gid or gid in seen:
            continue
        seen.add(gid)
        step = meta.get("session_steps", {}).get(gid)
        if not step:
            continue
        pid = gid.split("_")[0]
        total = meta.get("pkg_totals", {}).get(pid, 0)
        if total:
            gid_steps.append((step, f"{step}/{total}"))
    if not gid_steps:
        return subscription_label(j, meta)
    gid_steps.sort(key=lambda x: x[0])
    unique = []
    for _, label in gid_steps:
        if label not in unique:
            unique.append(label)
    return " [" + ", ".join(unique) + "]"


def visit_has_pro(group) -> bool:
    counts, _, _, _ = summarize_personnel(group)
    return counts.get("pro", 0) > 0


def visit_customer_name(group) -> str:
    return (visit_group_label(group).get("name") or "").casefold()


def sort_visit_groups(groups):
    """Önce profesyonelli işler (A-Z), sonra yalnızca öğrencili işler (A-Z)."""
    return sorted(groups, key=lambda g: (0 if visit_has_pro(g) else 1, visit_customer_name(g)))


def split_group_by_session(group):
    """Abonelik kartını kota (group_id) bazında alt gruplara ayır."""
    j = visit_group_label(group)
    if not is_subscription_tag(j.get("job_tag")):
        return [(j.get("group_id") or "visit", group)]
    by_gid, order = {}, []
    for r in group:
        gid = (r.get("group_id") or "").strip()
        if not gid:
            continue
        if gid not in by_gid:
            by_gid[gid] = []
            order.append(gid)
        by_gid[gid].append(r)
    if not order:
        return [("visit", group)]
    return [(gid, by_gid[gid]) for gid in order]


def count_subscription_sessions(jobs):
    """Benzersiz abonelik kota (group_id) sayısı."""
    return len({(j.get("group_id") or "").strip() for j in jobs if (j.get("group_id") or "").strip()})


def visit_customer_revenue(group) -> float:
    """Ziyarette müşteriden alınan toplam (gruptaki tüm satırlar)."""
    return sum(float(r.get("price_customer") or 0) for r in group)


def ay_ziyaret_cirosu(jobs_list, sm: int, sy: int) -> float:
    """Ay içindeki ziyaret gruplarından müşteri cirosu (çift sayım önlenir)."""
    arama = f".{sm:02d}.{sy}"
    month_jobs = [j for j in jobs_list if j.get("date") and arama in j["date"]]
    return sum(visit_customer_revenue(g) for g in group_jobs_by_visit(month_jobs))


def visit_worker_cost(group) -> float:
    """Ziyarette personel maliyeti toplamı."""
    return sum(float(r.get("price_worker") or 0) for r in group)


def yillik_rapor_ozeti(db, jobs_list, trans_list, sy: int, aktif_ay=None, aktif_parametreler=None):
    """Rapor & Analiz tanımıyla yılın 12 ayı için ciro, maliyet, kâr ve ziyaret sayısı.

    Otomatik kalemler her ay için sistemden hesaplanır: saha personel maliyeti
    (iş satırlarındaki price_worker) ve günlük giderler (expenses). Aktif ay için
    düzenlenebilir parametreler (maaş/saha/diğer) verilirse onlar kullanılır;
    diğer aylarda varsayılanlar geçerlidir (maaş 0, saha otomatik, diğer 0).
    """
    expenses = (db or {}).get("expenses", []) or []
    satirlar = []
    for ay in range(1, 13):
        arama = f".{ay:02d}.{sy}"
        ay_isleri = [j for j in (jobs_list or []) if j.get("date") and arama in j["date"]]
        gruplar = group_jobs_by_visit(ay_isleri)
        ciro = sum(visit_customer_revenue(g) for g in gruplar)
        ciro += sum(
            float(t.get("amount") or 0)
            for t in (trans_list or [])
            if t.get("date") and t.get("type") == "income" and arama in t["date"]
        )
        otomatik_saha = sum(float(j.get("price_worker") or 0) for j in ay_isleri)
        gunluk_gider = sum(
            float(e.get("amount") or 0)
            for e in expenses
            if e.get("date") and arama in e["date"]
        )
        if ay == aktif_ay and aktif_parametreler is not None:
            maas = float(aktif_parametreler.get("maas") or 0)
            saha = float(aktif_parametreler.get("saha") or 0)
            diger = float(aktif_parametreler.get("diger") or 0)
        else:
            maas, saha, diger = 0.0, otomatik_saha, 0.0
        maliyet = maas + saha + diger + gunluk_gider
        satirlar.append({
            "ay": ay,
            "ay_adi": calendar.month_name[ay],
            "ziyaret": len(gruplar),
            "ciro": ciro,
            "maliyet": maliyet,
            "kar": ciro - maliyet,
        })
    return satirlar


def resolve_row_staff_name(row, pros_by_id=None, students_by_id=None):
    """Satır için görüntülenecek personel adı."""
    pros_by_id = pros_by_id or {}
    students_by_id = students_by_id or {}
    if row.get("assigned_pro_id") is not None:
        p = pros_by_id.get(row["assigned_pro_id"])
        if p:
            return p.get("name") or "Profesyonel", "pro"
    if row.get("assigned_student_id") is not None:
        s = students_by_id.get(row["assigned_student_id"])
        if s:
            return s.get("name") or "Öğrenci", "student"
    if row.get("staff_name"):
        return row["staff_name"], row.get("job_type") or "pro"
    tip = row.get("job_type") or "pro"
    return TIP_LABELS.get(tip, tip), tip


PERSON_KIND_ICONS = {"pro": "👔", "student": "🎓", "service": "🧹"}
MANUAL_NAME_OPTION = "✍️ Elle isim yaz"
EMPTY_NAME_OPTION = "— Atanmadı —"


def personnel_name_pool(data, day_str=None):
    """Profesyonel + öğrenci + servis personelini tek isim listesinde topla."""
    availability = data.get("availability") or []
    ready = {
        int(a["person_id"]) for a in availability
        if (not day_str or a.get("date") == day_str)
        and a.get("status") == "available"
        and str(a.get("person_id", "")).lstrip("-").isdigit()
    }

    pool, seen = [], set()
    for kind, rows in (("pro", data.get("pros")), ("student", data.get("students"))):
        for p in rows or []:
            name = (p.get("name") or "").strip()
            if not name:
                continue
            musait = p.get("id") in ready
            pool.append({
                "name": name, "kind": kind, "id": p.get("id"),
                "phone": p.get("phone"), "available": musait,
                "label": f"{PERSON_KIND_ICONS[kind]} {name}" + (" ✅" if musait else ""),
            })
            seen.add(name.casefold())

    for s in data.get("service_personnel") or []:
        name = (s.get("name") or "").strip()
        if not name or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        pool.append({
            "name": name, "kind": "service", "id": None,
            "phone": s.get("phone"), "available": False,
            "label": f"{PERSON_KIND_ICONS['service']} {name}",
        })

    pool.sort(key=lambda p: (not p["available"], p["kind"] != "pro", p["name"].casefold()))

    # Aynı isim iki listede varsa seçim kutusunda ayırt edilebilsin
    used = set()
    for p in pool:
        base, lbl, n = p["label"], p["label"], 2
        while lbl in used:
            lbl = f"{base} ({n})"
            n += 1
        used.add(lbl)
        p["label"] = lbl
    return pool


def personnel_assign_sql(person, row_id):
    """Seçilen kişiyi işe bağlayan UPDATE (isim her zaman yazılır)."""
    name = (person.get("name") or "").strip()
    phone = person.get("phone") or None
    kind = person.get("kind")
    if kind == "pro" and person.get("id") is not None:
        return (
            "UPDATE jobs SET assigned_pro_id=%s, assigned_student_id=NULL, "
            "staff_name=%s, staff_phone=%s WHERE id=%s",
            (person["id"], name, phone, row_id),
        )
    if kind == "student" and person.get("id") is not None:
        return (
            "UPDATE jobs SET assigned_student_id=%s, assigned_pro_id=NULL, "
            "staff_name=%s, staff_phone=%s WHERE id=%s",
            (person["id"], name, phone, row_id),
        )
    return (
        "UPDATE jobs SET assigned_pro_id=NULL, assigned_student_id=NULL, "
        "staff_name=%s, staff_phone=%s WHERE id=%s",
        (name, phone, row_id),
    )


def personnel_clear_sql(row_id):
    return (
        "UPDATE jobs SET assigned_pro_id=NULL, assigned_student_id=NULL, "
        "staff_name=NULL, staff_phone=NULL WHERE id=%s",
        (row_id,),
    )


def apply_person_to_row(row, person):
    """Kuyruk beklemeden ekranda güncel isim görünsün."""
    if person is None:
        row["assigned_pro_id"] = None
        row["assigned_student_id"] = None
        row["staff_name"] = None
        row["staff_phone"] = None
        return
    row["assigned_pro_id"] = person["id"] if person.get("kind") == "pro" else None
    row["assigned_student_id"] = person["id"] if person.get("kind") == "student" else None
    row["staff_name"] = person.get("name")
    row["staff_phone"] = person.get("phone")


def render_name_assignment(group, key_prefix, day_str, data, queue_fn, use_expander=True):
    """Her personel slotuna isimle atama yap (listeden seç veya elle yaz)."""
    pool = personnel_name_pool(data, day_str)
    pros_by_id = {p["id"]: p for p in (data.get("pros") or [])}
    students_by_id = {s["id"]: s for s in (data.get("students") or [])}
    by_label = {p["label"]: p for p in pool}
    options = [EMPTY_NAME_OPTION] + list(by_label.keys()) + [MANUAL_NAME_OPTION]

    box = st.expander("🎯 Personel ata") if use_expander else st.container()
    with box:
        if not use_expander:
            st.markdown("**🎯 Personel ata (isimle)**")
        for ri, row in enumerate(group):
            rid = row.get("id")
            ico = PERSON_KIND_ICONS.get(row.get("job_type"), "👤")
            mevcut, _ = resolve_row_staff_name(row, pros_by_id, students_by_id)
            atanmis = bool(
                row.get("staff_name") or row.get("assigned_pro_id") is not None
                or row.get("assigned_student_id") is not None
            )
            st.caption(f"**{ico} #{ri + 1}** → {mevcut if atanmis else 'atanmadı'}")

            if rid is None or str(rid).startswith("tmp_"):
                st.caption("Kaydettikten sonra atama yapılabilir.")
                continue

            k = f"{key_prefix}_{rid}_{ri}"
            idx = 0
            for pi, p in enumerate(pool):
                if p["name"].casefold() == (row.get("staff_name") or "").casefold():
                    idx = pi + 1
                    break
            sec = st.selectbox("Personel", options, index=idx, key=f"pa_sel_{k}")

            person = None
            if sec == MANUAL_NAME_OPTION:
                mc1, mc2 = st.columns(2)
                el_ad = mc1.text_input("İsim", value="", key=f"pa_name_{k}")
                el_tel = mc2.text_input("Telefon", value="", key=f"pa_tel_{k}")
                if el_ad.strip():
                    person = {
                        "name": el_ad.strip(), "kind": "manual",
                        "id": None, "phone": el_tel.strip() or None,
                    }
            elif sec != EMPTY_NAME_OPTION:
                person = by_label.get(sec)

            b1, b2 = st.columns([2, 1])
            if b1.button("✅ Ata", key=f"pa_ok_{k}", width="stretch"):
                if person is None:
                    st.warning("Önce bir personel seçin ya da isim yazın.")
                else:
                    q, params = personnel_assign_sql(person, rid)
                    queue_fn(f"Atama: {person['name']}", q, params)
                    apply_person_to_row(row, person)
                    st.rerun()
            if b2.button("🧹 Kaldır", key=f"pa_clr_{k}", width="stretch"):
                q, params = personnel_clear_sql(rid)
                queue_fn("Atama kaldırıldı", q, params)
                apply_person_to_row(row, None)
                st.rerun()


def format_kadro_isimleri(kadro) -> str:
    """Kadrodaki isimleri okunabilir metne çevir."""
    if not kadro:
        return "—"
    parts = []
    for k in kadro:
        ico = "👔" if k.get("tip") == "pro" else "🎓"
        parts.append(f"{ico} {k.get('name', '—')}")
    return ", ".join(parts)


def visit_summary(group, meta=None, pros=None, students=None):
    """Tek ziyaret için özet sözlük."""
    j = visit_group_label(group)
    counts, ucret, names, phones = summarize_personnel(group)
    pros_by_id = {p["id"]: p for p in (pros or [])}
    students_by_id = {s["id"]: s for s in (students or [])}

    kadro = []
    for r in group:
        nm, tip = resolve_row_staff_name(r, pros_by_id, students_by_id)
        kadro.append({
            "name": nm,
            "tip": tip,
            "ucret": float(r.get("price_worker") or 0),
        })

    revenue = visit_customer_revenue(group)
    cost = visit_worker_cost(group)
    tag = normalize_job_tag(j.get("job_tag"))
    has_charge = any(float(r.get("price_customer") or 0) > 0 for r in group)
    if has_charge:
        tahsil = all(
            bool(r.get("is_collected"))
            for r in group
            if float(r.get("price_customer") or 0) > 0
        )
    else:
        tahsil = None

    return {
        "date": j.get("date") or "",
        "customer": j.get("name") or "—",
        "customer_id": j.get("customer_id"),
        "job_tag": tag,
        "tag_label": job_tag_label(tag),
        "sub_label": subscription_labels_merged(group, meta) if is_subscription_tag(tag) else "",
        "kisi": len(group),
        "counts": counts,
        "kadro_badge": format_personnel_badge(counts, ucret),
        "kadro_isimleri": format_kadro_isimleri(kadro),
        "kadro": kadro,
        "ciro": revenue,
        "maliyet": cost,
        "kar": revenue - cost,
        "tahsil": tahsil,
        "has_pro": visit_has_pro(group),
        "_sort_date": parse_tr_date_str(j.get("date")) or date.min,
    }


def build_visit_summaries(
    jobs_list,
    customer_id=None,
    date_from=None,
    date_to=None,
    job_tag=None,
    meta=None,
    pros=None,
    students=None,
):
    """Filtrelenmiş ziyaret özetleri (yeniden eskiye)."""
    dated = [j for j in jobs_list if (j.get("date") or "").strip()]
    if customer_id is not None:
        dated = [j for j in dated if j.get("customer_id") == customer_id]

    summaries = []
    for group in group_jobs_by_visit(dated):
        s = visit_summary(group, meta, pros, students)
        d = s["_sort_date"]
        if date_from and d < date_from:
            continue
        if date_to and d > date_to:
            continue
        if job_tag and s["job_tag"] != job_tag:
            continue
        summaries.append(s)

    summaries.sort(key=lambda x: (x["_sort_date"], x["customer"]), reverse=True)
    return summaries


def aggregate_visit_summaries(summaries):
    """Özet listesinden toplam metrikler."""
    if not summaries:
        return {"visits": 0, "ciro": 0.0, "maliyet": 0.0, "kar": 0.0, "kisi": 0}
    return {
        "visits": len(summaries),
        "ciro": sum(s["ciro"] for s in summaries),
        "maliyet": sum(s["maliyet"] for s in summaries),
        "kar": sum(s["kar"] for s in summaries),
        "kisi": sum(s["kisi"] for s in summaries),
    }


def customer_ranking_from_summaries(summaries):
    """Müşteri bazında ziyaret/kâr sıralaması."""
    by_cust = {}
    for s in summaries:
        key = s.get("customer_id") if s.get("customer_id") is not None else s["customer"]
        if key not in by_cust:
            by_cust[key] = {
                "customer_id": s.get("customer_id"),
                "name": s["customer"],
                "visits": 0,
                "ciro": 0.0,
                "maliyet": 0.0,
                "kar": 0.0,
                "kisi": 0,
            }
        row = by_cust[key]
        row["visits"] += 1
        row["ciro"] += s["ciro"]
        row["maliyet"] += s["maliyet"]
        row["kar"] += s["kar"]
        row["kisi"] += s["kisi"]
    return sorted(by_cust.values(), key=lambda x: (-x["kar"], -x["visits"], x["name"]))


def sonraki_ay(sm: int, sy: int):
    if sm >= 12:
        return 1, sy + 1
    return sm + 1, sy


def hesapla_abonelik_yukumluluk(jobs_list, sm: int, sy: int):
    """Sonraki ay planlı abonelik yükü + havuzdaki bekleyen kotalar."""
    nsm, nsy = sonraki_ay(sm, sy)
    next_arama = f".{nsm:02d}.{nsy}"

    next_jobs = [
        j for j in jobs_list
        if j.get("job_tag") == "subscription" and j.get("date") and next_arama in j["date"]
    ]
    unscheduled = [
        j for j in jobs_list
        if j.get("job_tag") == "subscription" and not (j.get("date") or "").strip()
    ]

    next_gids = {(j.get("group_id") or "").strip() for j in next_jobs if j.get("group_id")}
    pool_gids = {(j.get("group_id") or "").strip() for j in unscheduled if j.get("group_id")}

    return {
        "sonraki_ay": f"{calendar.month_name[nsm]} {nsy}",
        "sonraki_ay_kota": len(next_gids),
        "sonraki_ay_maliyet": sum(float(j.get("price_worker") or 0) for j in next_jobs),
        "havuz_kota": len(pool_gids),
        "havuz_maliyet": sum(float(j.get("price_worker") or 0) for j in unscheduled),
    }


def shift_months(d: date, months: int) -> date:
    """Takvim ayı kaydırır; ay sonu taşmasını kırpar (31 Mart − 1 ay = 28/29 Şubat)."""
    idx = d.month - 1 + months
    year = d.year + idx // 12
    month = idx % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def min_visible_date(days: int | None = None, months: int | None = None) -> date:
    """Görülebilir en eski gün. Varsayılan: servis (son 7 gün). Mobil için months=MOBIL_HISTORY_MONTHS."""
    if months:
        return shift_months(date.today(), -int(months))
    span = RETENTION_DAYS if days is None else int(days)
    return date.today() - timedelta(days=span)


def _history_cutoff_sql(retention_days: int | None = None, retention_months: int | None = None) -> str:
    if retention_months:
        return f"CURRENT_DATE - INTERVAL '{int(retention_months)} months'"
    span = RETENTION_DAYS if retention_days is None else int(retention_days)
    return f"CURRENT_DATE - INTERVAL '{span} days'"


def parse_tr_date_str(ds) -> Optional[date]:
    if not ds or not str(ds).strip():
        return None
    try:
        return datetime.strptime(str(ds).strip(), "%d.%m.%Y").date()
    except ValueError:
        return None


def is_date_visible(ds, admin: bool = False) -> bool:
    """Tarihli kayıt görünür mü? Tarihsiz işler (bekleyen kota) her zaman görünür."""
    if admin:
        return True
    d = parse_tr_date_str(ds)
    if d is None:
        return True
    return d >= min_visible_date()


def _job_date_filter_sql(
    admin: bool,
    retention_days: int | None = None,
    retention_months: int | None = None,
) -> str:
    if admin:
        return ""
    cutoff = _history_cutoff_sql(retention_days, retention_months)
    return f"""
        AND (
            j.date IS NULL OR TRIM(j.date) = ''
            OR (
                j.date ~ '^[0-9]{{2}}\\.[0-9]{{2}}\\.[0-9]{{4}}$'
                AND TO_DATE(j.date, 'DD.MM.YYYY') >= {cutoff}
            )
        )
    """


def _expense_date_filter_sql(
    admin: bool,
    retention_days: int | None = None,
    retention_months: int | None = None,
) -> str:
    if admin:
        return ""
    cutoff = _history_cutoff_sql(retention_days, retention_months)
    return f"""
        AND e.date ~ '^[0-9]{{2}}\\.[0-9]{{2}}\\.[0-9]{{4}}$'
        AND TO_DATE(e.date, 'DD.MM.YYYY') >= {cutoff}
    """


def get_db_connection():
    s = st.secrets["supabase"]
    denemeler = [(s["host"], s["user"])]
    if s.get("pooler_host") and s.get("pooler_user"):
        denemeler.append((s["pooler_host"], s["pooler_user"]))
    son_hata = None
    for host, user in denemeler:
        try:
            conn = psycopg2.connect(
                host=host, database=s["dbname"], user=user, password=s["password"],
                port=int(s.get("port", 5432)), cursor_factory=RealDictCursor,
                sslmode="require", connect_timeout=10,
            )
            return conn
        except Exception as e:
            son_hata = e
    st.error(f"Bağlantı hatası: {son_hata}")
    st.stop()


def db_diagnostics(conn=None):
    """Bağlantı ve tablo satır sayılarını döndür (teşhis)."""
    s = st.secrets.get("supabase", {})
    host_label = s.get("host") or "?"
    counts = {}
    errors = {}
    if conn is None:
        return {"host": host_label, "counts": counts, "errors": {"conn": "Bağlantı yok"}}
    tables = ("jobs", "customers", "students", "professionals")
    with conn.cursor() as c:
        for tbl in tables:
            try:
                c.execute(f"SELECT COUNT(*) AS n FROM {tbl}")
                counts[tbl] = int(c.fetchone()["n"])
            except Exception as e:
                counts[tbl] = None
                errors[tbl] = str(e)
    return {"host": host_label, "counts": counts, "errors": errors}


def ensure_schema(conn):
    with conn.cursor() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS service_personnel (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                phone TEXT DEFAULT ''
            )
        """)
        for col, typ in [
            ("contact_phone", "TEXT"),
            ("location_url", "TEXT"),
            ("staff_name", "TEXT"),
            ("staff_phone", "TEXT"),
        ]:
            c.execute(f"""
                ALTER TABLE jobs ADD COLUMN IF NOT EXISTS {col} {typ}
            """)
        c.execute("""
            ALTER TABLE customers ADD COLUMN IF NOT EXISTS location TEXT DEFAULT ''
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS expenses (
                id SERIAL PRIMARY KEY,
                date TEXT NOT NULL,
                name TEXT DEFAULT '',
                description TEXT DEFAULT '',
                amount NUMERIC DEFAULT 0
            )
        """)
        c.execute("""
            ALTER TABLE expenses ADD COLUMN IF NOT EXISTS name TEXT DEFAULT ''
        """)
    conn.commit()


def load_panel_data(
    admin: bool = False,
    retention_days: int | None = None,
    retention_months: int | None = None,
):
    """admin=True → tam veri. admin=False → pencere + tarihsiz işler.

    Varsayılan pencere son 7 gündür (servis). Mobil geçmiş için retention_months=MOBIL_HISTORY_MONTHS.
    """
    conn = get_db_connection()
    try:
        ensure_schema(conn)
        job_filter = _job_date_filter_sql(admin, retention_days, retention_months)
        exp_filter = _expense_date_filter_sql(admin, retention_days, retention_months)
        with conn.cursor() as c:
            data = {"admin_mode": admin}
            c.execute(f"""
                SELECT j.*, c.name, c.phone AS customer_phone, c.location AS customer_location
                FROM jobs j JOIN customers c ON j.customer_id = c.id
                WHERE 1=1 {job_filter}
            """)
            data["jobs"] = c.fetchall()
            c.execute("SELECT * FROM customers ORDER BY name")
            data["customers"] = c.fetchall()
            c.execute("SELECT * FROM service_personnel ORDER BY name")
            data["service_personnel"] = c.fetchall()
            try:
                c.execute("SELECT * FROM students ORDER BY name")
                data["students"] = c.fetchall()
            except Exception:
                data["students"] = []
            try:
                c.execute("SELECT * FROM professionals ORDER BY name")
                data["pros"] = c.fetchall()
            except Exception:
                data["pros"] = []
            try:
                c.execute("SELECT * FROM personnel_availability")
                data["availability"] = c.fetchall()
            except Exception:
                data["availability"] = []
            try:
                c.execute(f"""
                    SELECT * FROM expenses e
                    WHERE 1=1 {exp_filter}
                    ORDER BY date DESC, id DESC
                """)
                data["expenses"] = c.fetchall()
            except Exception:
                data["expenses"] = []
            c.execute("""
                SELECT group_id, date FROM jobs
                WHERE job_tag = 'subscription'
                  AND group_id IS NOT NULL AND TRIM(group_id) <> ''
            """)
            data["subscription_meta"] = build_subscription_calendar_meta(c.fetchall())
            return data
    finally:
        conn.close()


# Geriye dönük uyumluluk (eski import adları)
build_subscription_meta = build_subscription_calendar_meta
