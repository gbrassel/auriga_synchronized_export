import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BASE = "https://auriga.isae-supaero.fr"
API = BASE + "/api"
PLANNING_URL = BASE + "/#/mainContent/menuEntry/227/planning"

SCHEMA_VERSION = 1
RECENTLY_REMOVED_RETENTION_DAYS = 14
TRACKED_FIELDS = (
    "start",
    "end",
    "title",
    "description",
    "rooms",
    "instructors",
    "groups",
    "status",
    "is_exam",
)
FIELD_LABELS = {
    "start": "Début",
    "end": "Fin",
    "title": "Titre",
    "description": "Description",
    "rooms": "Salle(s)",
    "instructors": "Intervenant(s)",
    "groups": "Groupe(s)",
    "status": "Statut",
    "is_exam": "Examen",
}
CHANGELOG_HEADER = (
    "# 📋 Historique des modifications — Planning Auriga\n\n"
    "> Ce journal est généré automatiquement par GitHub Actions. "
    "Les modifications les plus récentes apparaissent en haut.\n\n"
)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def get_paris_tz() -> dt.tzinfo:
    try:
        return ZoneInfo("Europe/Paris")
    except ZoneInfoNotFoundError:
        return dt.timezone.utc


def parse_utc_iso(s: str) -> dt.datetime:
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(s)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def format_utc_iso(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_ics_utc(value: dt.datetime | str) -> str:
    dt_val = parse_utc_iso(value) if isinstance(value, str) else value.astimezone(dt.timezone.utc)
    return dt_val.strftime("%Y%m%dT%H%M%SZ")


def format_paris_dt(value: dt.datetime | str) -> str:
    dt_val = parse_utc_iso(value) if isinstance(value, str) else value.astimezone(dt.timezone.utc)
    tz = get_paris_tz()
    local = dt_val.astimezone(tz)
    tz_label = local.tzname() or "UTC"
    return local.strftime(f"%Y-%m-%d %H:%M ({tz_label})")


def format_event_slot(start_iso: str, end_iso: str) -> str:
    tz = get_paris_tz()
    start_local = parse_utc_iso(start_iso).astimezone(tz)
    end_local = parse_utc_iso(end_iso).astimezone(tz)
    if start_local.date() == end_local.date():
        return f"{start_local.strftime('%d/%m/%Y')} {start_local.strftime('%H:%M')}–{end_local.strftime('%H:%M')}"
    return f"{start_local.strftime('%d/%m/%Y %H:%M')} → {end_local.strftime('%d/%m/%Y %H:%M')}"


# --------------------------------------------------------------------------
# 1. Authentification SSO et interception du Token avec Playwright
# --------------------------------------------------------------------------
def grab_token() -> str:
    from playwright.sync_api import sync_playwright

    user = os.environ.get("ISAE_USER")
    password = os.environ.get("ISAE_PASS")

    if not user or not password:
        raise ValueError("Variables d'environnement ISAE_USER ou ISAE_PASS manquantes.")

    token_box = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()

        def handle_request(request):
            if "/api/" in request.url:
                auth = request.headers.get("authorization", "")
                if auth.lower().startswith("bearer "):
                    token_box.append(auth)

        page.on("request", handle_request)

        log("Navigation vers Auriga...")
        page.goto(PLANNING_URL)

        # Clic sur le bouton SSO ISAE-SUPAERO
        try:
            log("Recherche du bouton SSO...")
            page.get_by_text("SSO ISAE-SUPAERO").click(timeout=10000)
            log("Bouton cliqué. En attente du portail ISAE...")
            page.wait_for_load_state("networkidle")
        except Exception:
            log("Bouton SSO non trouvé, on tente de remplir directement...")

        # Remplissage des identifiants sur le portail CAS de l'ISAE-SUPAERO
        try:
            log("Remplissage des identifiants SSO...")
            page.locator("#username").fill(user)
            page.locator("#password").fill(password)
            page.keyboard.press("Enter")
            page.wait_for_url("**/auriga.isae-supaero.fr/**", timeout=15000)
            log("Redirection réussie.")
        except Exception as e:
            log(f"Avertissement lors de la connexion SSO : {e}")

        log("Attente de l'interception du token OIDC (30s max)...")
        for i in range(30):
            if token_box:
                break
            page.wait_for_timeout(1000)

            if i == 10 and not token_box:
                log("Forçage de l'URL vers la vue planning...")
                page.goto(PLANNING_URL)

        if not token_box:
            page.screenshot(path="error.png")
            browser.close()
            raise RuntimeError(
                "Impossible de récupérer le token OIDC. Consultez error.png pour comprendre le blocage."
            )

        browser.close()
        return token_box[0]


# --------------------------------------------------------------------------
# 2. Publication sur le Gist GitHub
# --------------------------------------------------------------------------
def publish_to_gist(ics_content: str) -> bool:
    gist_id = os.environ.get("GIST_ID")
    github_token = os.environ.get("GIST_TOKEN")

    if not gist_id or not github_token:
        log("Variables GIST_ID ou GIST_TOKEN manquantes. Publication GitHub ignorée.")
        return False

    log(f"Mise à jour du Gist {gist_id}...")
    req = urllib.request.Request(
        f"https://api.github.com/gists/{gist_id}",
        method="PATCH",
        headers={
            "Authorization": f"Bearer {github_token}",
            "Accept": "application/vnd.github.v3+json",
            "Content-Type": "application/json",
            "User-Agent": "auriga-synchronized-export/2.0",
        },
        data=json.dumps({"files": {"auriga.ics": {"content": ics_content}}}).encode("utf-8"),
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            if response.status == 200:
                log("✅ Gist mis à jour avec succès. Outlook va se synchroniser automatiquement.")
                return True
            log(f"⚠️ Réponse inattendue du Gist : HTTP {response.status}")
            return False
    except Exception as e:
        log(f"❌ Erreur lors de la mise à jour du Gist : {e}")
        raise


# --------------------------------------------------------------------------
# 3. Récupération et normalisation Auriga
# --------------------------------------------------------------------------
def fetch_window(token: str, start: str, end: str, timeout: float = 60.0) -> dict:
    qs = urllib.parse.urlencode([("days", d) for d in range(1, 8)] + [("startDate", start), ("endDate", end)])
    req = urllib.request.Request(
        f"{API}/plannings/me?{qs}",
        headers={
            "Authorization": token,
            "x-scope": "frontend",
            "Accept": "application/json",
            "accept-language": "fr",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def daterange_chunks(start: dt.date, end: dt.date, days: int):
    cur = start
    while cur <= end:
        stop = min(cur + dt.timedelta(days=days - 1), end)
        yield cur.isoformat(), stop.isoformat()
        cur = stop + dt.timedelta(days=1)


def normalise(iv: dict) -> dict:
    def txt(multi, default=""):
        if isinstance(multi, dict):
            return multi.get("fr") or multi.get("en") or default
        return default

    # 1. Ressources (Salles) - on accepte toutes les salles, y compris les "COUPLEES"
    rooms = []
    for r_link in iv.get("interventionResources") or []:
        res = r_link.get("resource") or {}
        if res.get("isRoom"):
            caption = txt(res.get("caption")) or res.get("code") or ""
            if caption:
                rooms.append(caption)

    # 2. Intervenants
    instructors = []
    for i_link in iv.get("interventionInstructors") or []:
        pers = i_link.get("person") or {}
        name = " ".join(filter(None, [pers.get("currentFirstName"), pers.get("currentLastName")])).title()
        if name:
            instructors.append(name)

    # 3. Groupes et Populations
    groups = []
    for p_link in iv.get("interventionPopulations") or []:
        pop = p_link.get("population") or {}
        label = txt(pop.get("caption")) or pop.get("code") or ""
        if label:
            groups.append(label)

    # 4. Modules Pédagogiques
    modules = []
    for pu_link in iv.get("interventionPedagogicalUnits") or []:
        pu = pu_link.get("pedagogicalUnit") or {}
        mod_name = txt(pu.get("caption"))
        if mod_name:
            modules.append(mod_name)

    # 5. Extraction des métadonnées de base
    at = iv.get("activityType") or {}
    type_label = txt(at.get("caption"), "Activité")
    field_label = txt((iv.get("field") or {}).get("caption"))
    description_raw = (iv.get("description") or "").strip()
    status = txt((iv.get("interventionStatus") or {}).get("caption"))

    is_exam = bool(iv.get("isExam")) or ("exam" in type_label.lower())

    # 6. Logique de construction du Titre Explicite
    main_subject = ""
    if modules:
        main_subject = modules[0]
    elif field_label:
        main_subject = field_label
    elif description_raw:
        main_subject = description_raw.split("\n")[0]

    if main_subject:
        title = f"{main_subject} ({type_label})"
    else:
        title = type_label

    # 7. Ajout des alertes critiques dans le titre (sans doublon)
    if is_exam:
        title = f"[EXAMEN] {title}"
    if status and "annulé" in status.lower():
        title = f"[ANNULÉ] {title}"

    # 8. Nettoyage de la description pour éviter les doublons
    final_desc = description_raw
    if main_subject and description_raw and main_subject == description_raw.split("\n")[0]:
        final_desc = "\n".join(description_raw.split("\n")[1:]).strip()

    ev_id = str(iv["id"])
    return {
        "id": ev_id,
        "uid": f"auriga-{ev_id}@isae-supaero.fr",
        "start": format_utc_iso(parse_utc_iso(iv["startDateTime"])),
        "end": format_utc_iso(parse_utc_iso(iv["endDateTime"])),
        "title": title,
        "description": final_desc,
        "rooms": sorted(set(rooms)),
        "instructors": sorted(set(instructors)),
        "groups": sorted(set(groups)),
        "status": status,
        "is_exam": is_exam,
    }


# --------------------------------------------------------------------------
# 4. Persistance d'état, moteur de diff et détection de changement d'UID
# --------------------------------------------------------------------------
def load_state(state_path: Path) -> dict | None:
    if not state_path.exists():
        return None
    with state_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def _base_title(title: str) -> str:
    cleaned = re.sub(r"^(?:\[(?:ANNULÉ|EXAMEN)\]\s*)+", "", title, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _events_overlap(ev_a: dict, ev_b: dict) -> bool:
    a_start, a_end = parse_utc_iso(ev_a["start"]), parse_utc_iso(ev_a["end"])
    b_start, b_end = parse_utc_iso(ev_b["start"]), parse_utc_iso(ev_b["end"])
    return a_start < b_end and b_start < a_end


def _same_local_day(ev_a: dict, ev_b: dict) -> bool:
    tz = get_paris_tz()
    return (
        parse_utc_iso(ev_a["start"]).astimezone(tz).date()
        == parse_utc_iso(ev_b["start"]).astimezone(tz).date()
    )


def _field_diffs(old_ev: dict, new_ev: dict) -> dict:
    changes = {}
    for field in TRACKED_FIELDS:
        if old_ev.get(field) != new_ev.get(field):
            changes[field] = {"old": old_ev.get(field), "new": new_ev.get(field)}
    return changes


def _detect_uid_replacements(
    added: list[dict],
    removed: list[dict],
    prev_recently_removed: dict,
) -> list[dict]:
    """Détecte les créations qui ressemblent à un remplacement d'ID Auriga (risque de doublon Outlook)."""
    candidates: list[tuple[str, str | None, dict]] = []
    for item in removed:
        candidates.append(("same_run", None, item["event"]))
    for old_id, entry in prev_recently_removed.items():
        if all(r["event"]["id"] != old_id for r in removed):
            candidates.append(("cross_run", entry.get("removed_at"), entry["event"]))

    used_old_ids: set[str] = set()
    replacements: list[dict] = []

    for added_item in added:
        new_ev = added_item["event"]
        new_base = _base_title(new_ev["title"])
        new_rooms = set(new_ev.get("rooms") or [])
        new_instructors = set(new_ev.get("instructors") or [])

        best_score = -1
        best_match = None

        for source, removed_at, old_ev in candidates:
            old_id = old_ev["id"]
            if old_id in used_old_ids or old_id == new_ev["id"]:
                continue

            same_slot = old_ev["start"] == new_ev["start"] and old_ev["end"] == new_ev["end"]
            overlaps = _events_overlap(old_ev, new_ev)
            same_title = bool(new_base) and _base_title(old_ev["title"]) == new_base
            shared_instructor = bool(new_instructors & set(old_ev.get("instructors") or []))
            shared_room = bool(new_rooms & set(old_ev.get("rooms") or []))
            same_day = _same_local_day(old_ev, new_ev)

            reason = None
            score = -1
            if same_slot and same_title:
                score = 100
                reason = "même créneau et même cours"
            elif same_slot:
                score = 80
                reason = "même créneau horaire"
            elif overlaps and same_title:
                score = 70
                reason = "créneaux chevauchants et même cours"
            elif overlaps and (shared_instructor or shared_room):
                score = 55
                reason = "créneaux chevauchants et même intervenant/salle"
            elif same_day and same_title:
                score = 45
                reason = "même journée et même cours (horaire déplacé)"

            if score >= 0:
                if source == "same_run":
                    score += 10
                if score > best_score:
                    best_score = score
                    best_match = (source, removed_at, old_ev, reason)

        if best_match is not None:
            source, removed_at, old_ev, reason = best_match
            used_old_ids.add(old_ev["id"])
            replacements.append(
                {
                    "source": source,
                    "removed_at": removed_at,
                    "reason": reason,
                    "old_uid": old_ev["uid"],
                    "new_uid": new_ev["uid"],
                    "old_event": old_ev,
                    "new_event": new_ev,
                    "changes": _field_diffs(old_ev, new_ev),
                    "is_upcoming": added_item["is_upcoming"],
                }
            )

    return replacements


def compute_diff(prev_state: dict | None, current_events: list[dict], now_utc: dt.datetime) -> tuple[dict, dict]:
    now_iso = format_utc_iso(now_utc)
    is_initial = prev_state is None
    prev_events = (prev_state or {}).get("events", {})
    prev_recently_removed = (prev_state or {}).get("recently_removed", {})

    new_state_events: dict[str, dict] = {}
    added: list[dict] = []
    modified: list[dict] = []
    removed: list[dict] = []

    current_by_id = {ev["id"]: ev for ev in current_events}

    for ev_id, ev in sorted(current_by_id.items(), key=lambda kv: (kv[1]["start"], kv[0])):
        is_upcoming = parse_utc_iso(ev["end"]) >= now_utc
        prev_ev = prev_events.get(ev_id)

        if prev_ev is None:
            stored = {
                **ev,
                "sequence": 0,
                "first_seen": now_iso,
                "last_modified": now_iso,
            }
            new_state_events[ev_id] = stored
            if not is_initial:
                added.append({"event": stored, "is_upcoming": is_upcoming})
        else:
            changes = _field_diffs(prev_ev, ev)
            if changes:
                old_seq = int(prev_ev.get("sequence", 0))
                new_seq = old_seq + 1
                stored = {
                    **ev,
                    "sequence": new_seq,
                    "first_seen": prev_ev.get("first_seen", now_iso),
                    "last_modified": now_iso,
                }
                new_state_events[ev_id] = stored
                modified.append(
                    {
                        "event": stored,
                        "old_sequence": old_seq,
                        "new_sequence": new_seq,
                        "changes": changes,
                        "is_upcoming": is_upcoming,
                    }
                )
            else:
                new_state_events[ev_id] = {
                    **ev,
                    "sequence": int(prev_ev.get("sequence", 0)),
                    "first_seen": prev_ev.get("first_seen", now_iso),
                    "last_modified": prev_ev.get("last_modified", now_iso),
                }

    # Événements supprimés depuis le dernier run
    if not is_initial:
        for ev_id, prev_ev in sorted(prev_events.items(), key=lambda kv: (kv[1]["start"], kv[0])):
            if ev_id not in current_by_id:
                is_upcoming = parse_utc_iso(prev_ev["end"]) >= now_utc
                removed.append({"event": prev_ev, "is_upcoming": is_upcoming})

    # Détection des changements d'UID suspectés
    uid_replacements = (
        [] if is_initial else _detect_uid_replacements(added, removed, prev_recently_removed)
    )

    # Mise à jour du tampon recently_removed (rétention 14 jours)
    cutoff = now_utc - dt.timedelta(days=RECENTLY_REMOVED_RETENTION_DAYS)
    new_recently_removed: dict[str, dict] = {}
    for ev_id, entry in prev_recently_removed.items():
        if ev_id in current_by_id:
            continue
        removed_at = entry.get("removed_at")
        if removed_at and parse_utc_iso(removed_at) >= cutoff:
            new_recently_removed[ev_id] = entry

    for item in removed:
        ev = item["event"]
        new_recently_removed[ev["id"]] = {"removed_at": now_iso, "event": ev}

    # Retirer du tampon les anciens événements déjà appariés lors d'un remplacement d'UID
    for rep in uid_replacements:
        new_recently_removed.pop(rep["old_event"]["id"], None)

    new_state = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": now_iso,
        "events": new_state_events,
        "recently_removed": new_recently_removed,
    }

    has_changes = bool(added or modified or removed)
    diff = {
        "timestamp_utc": now_iso,
        "timestamp_paris": format_paris_dt(now_utc),
        "is_initial": is_initial,
        "has_changes": has_changes,
        "total_events": len(new_state_events),
        "counts": {
            "added": len(added),
            "modified": len(modified),
            "removed": len(removed),
            "uid_replacements": len(uid_replacements),
        },
        "added": added,
        "modified": modified,
        "removed": removed,
        "uid_replacements": uid_replacements,
    }
    return new_state, diff


# --------------------------------------------------------------------------
# 5. Génération iCalendar conforme RFC 5545
# --------------------------------------------------------------------------
def escape_ics_text(text: str) -> str:
    text = text.replace("\\", "\\\\")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\n", "\\n")
    text = text.replace(",", "\\,").replace(";", "\\;")
    return text


def fold_ics_line(line: str, limit: int = 75) -> str:
    if len(line.encode("utf-8")) <= limit:
        return line
    parts: list[str] = []
    current: list[str] = []
    current_bytes = 0
    for ch in line:
        ch_bytes = len(ch.encode("utf-8"))
        if current_bytes + ch_bytes > limit and current:
            parts.append("".join(current))
            current = [" ", ch]
            current_bytes = 1 + ch_bytes
        else:
            current.append(ch)
            current_bytes += ch_bytes
    if current:
        parts.append("".join(current))
    return "\r\n".join(parts)


def build_ics(state_events: list[dict]) -> str:
    ordered = sorted(state_events, key=lambda ev: (ev["start"], ev["id"]))
    raw_lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//auriga-export//ISAE-SUPAERO//FR",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Planning ISAE",
        "X-WR-TIMEZONE:Europe/Paris",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
    ]

    for ev in ordered:
        desc_parts = []
        if ev.get("description"):
            desc_parts.append(ev["description"])
        if ev.get("instructors"):
            desc_parts.append("Intervenant(s) : " + ", ".join(ev["instructors"]))
        if ev.get("groups"):
            desc_parts.append("Groupe(s) : " + ", ".join(ev["groups"]))
        if ev.get("status"):
            desc_parts.append(f"Statut : {ev['status']}")

        desc_text = escape_ics_text("\n\n".join(desc_parts))
        title_text = escape_ics_text(ev["title"])
        loc_text = escape_ics_text(", ".join(ev.get("rooms") or []))
        stamp = format_ics_utc(ev["last_modified"])
        is_cancelled = bool(ev.get("status")) and "annulé" in ev["status"].lower()
        ics_status = "CANCELLED" if is_cancelled else "CONFIRMED"

        raw_lines += [
            "BEGIN:VEVENT",
            f"UID:{ev['uid']}",
            f"DTSTAMP:{stamp}",
            f"LAST-MODIFIED:{stamp}",
            f"SEQUENCE:{int(ev.get('sequence', 0))}",
            f"DTSTART:{format_ics_utc(ev['start'])}",
            f"DTEND:{format_ics_utc(ev['end'])}",
            f"SUMMARY:{title_text}",
            f"LOCATION:{loc_text}",
            f"DESCRIPTION:{desc_text}",
            f"STATUS:{ics_status}",
            "END:VEVENT",
        ]

    raw_lines.append("END:VCALENDAR")
    folded = [fold_ics_line(line) for line in raw_lines]
    return "\r\n".join(folded) + "\r\n"


# --------------------------------------------------------------------------
# 6. Formatage des logs (changelog.md, history.jsonl, Step Summary, Commit)
# --------------------------------------------------------------------------
def _format_field_value(field: str, value) -> str:
    if field in ("start", "end") and isinstance(value, str):
        return format_paris_dt(value)
    if isinstance(value, list):
        return ", ".join(value) if value else "(aucune)"
    if isinstance(value, bool):
        return "Oui" if value else "Non"
    if value is None or value == "":
        return "(vide)"
    compact = " ".join(str(value).splitlines()).strip()
    if len(compact) > 120:
        return compact[:117] + "..."
    return compact


def _horizon_tag(is_upcoming: bool) -> str:
    return "À venir" if is_upcoming else "Passé"


def _sort_items_upcoming_first(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda x: (not x["is_upcoming"], x["event"]["start"], x["event"]["id"]))


def render_changelog_entry(diff: dict, gist_status: str) -> str:
    lines: list[str] = []
    ts = diff["timestamp_paris"]
    counts = diff["counts"]

    if diff["is_initial"]:
        lines.append(f"## {ts} — Initialisation")
        lines.append("")
        lines.append(f"- **Événements enregistrés** : {diff['total_events']}")
        lines.append(f"- **Gist** : {gist_status}")
        lines.append("")
        return "\n".join(lines)

    summary_parts = [
        f"+{counts['added']} ajout(s)",
        f"~{counts['modified']} modif(s)",
        f"-{counts['removed']} suppression(s)",
    ]
    if counts["uid_replacements"]:
        summary_parts.append(f"⚠️ {counts['uid_replacements']} changement(s) d'UID")

    lines.append(f"## {ts} — {' · '.join(summary_parts)}")
    lines.append("")
    lines.append(f"- **Total suivi** : {diff['total_events']} événements · **Gist** : {gist_status}")
    lines.append("")

    if diff["uid_replacements"]:
        lines.append("### ⚠️ Changements d'UID suspectés (risque de doublon Outlook)")
        lines.append("")
        for rep in diff["uid_replacements"]:
            new_ev = rep["new_event"]
            slot = format_event_slot(new_ev["start"], new_ev["end"])
            origin = (
                "même exécution"
                if rep["source"] == "same_run"
                else f"supprimé le {format_paris_dt(rep['removed_at'])}"
            )
            lines.append(
                f"- **[{_horizon_tag(rep['is_upcoming'])}] {slot} — {new_ev['title']}** "
                f"(`{rep['old_uid']}` → `{rep['new_uid']}`, {rep['reason']}, {origin})"
            )
            for field, delta in rep["changes"].items():
                label = FIELD_LABELS.get(field, field)
                lines.append(
                    f"  - {label} : `{_format_field_value(field, delta['old'])}` → "
                    f"`{_format_field_value(field, delta['new'])}`"
                )
        lines.append("")

    if diff["modified"]:
        lines.append("### 🔄 Événements modifiés")
        lines.append("")
        for item in _sort_items_upcoming_first(diff["modified"]):
            ev = item["event"]
            slot = format_event_slot(ev["start"], ev["end"])
            lines.append(
                f"- **[{_horizon_tag(item['is_upcoming'])}] {slot} — {ev['title']}** "
                f"(`{ev['uid']}`, `SEQUENCE: {item['old_sequence']} → {item['new_sequence']}`)"
            )
            for field, delta in item["changes"].items():
                label = FIELD_LABELS.get(field, field)
                lines.append(
                    f"  - {label} : `{_format_field_value(field, delta['old'])}` → "
                    f"`{_format_field_value(field, delta['new'])}`"
                )
        lines.append("")

    if diff["added"]:
        lines.append("### ➕ Événements ajoutés")
        lines.append("")
        for item in _sort_items_upcoming_first(diff["added"]):
            ev = item["event"]
            slot = format_event_slot(ev["start"], ev["end"])
            rooms = ", ".join(ev["rooms"]) if ev["rooms"] else "aucune salle"
            lines.append(
                f"- **[{_horizon_tag(item['is_upcoming'])}] {slot} — {ev['title']}** "
                f"· Salle(s) : `{rooms}` (`{ev['uid']}`, `SEQUENCE: 0`)"
            )
        lines.append("")

    if diff["removed"]:
        lines.append("### 🗑️ Événements supprimés")
        lines.append("")
        for item in _sort_items_upcoming_first(diff["removed"]):
            ev = item["event"]
            slot = format_event_slot(ev["start"], ev["end"])
            rooms = ", ".join(ev["rooms"]) if ev["rooms"] else "aucune salle"
            lines.append(
                f"- **[{_horizon_tag(item['is_upcoming'])}] {slot} — {ev['title']}** "
                f"· Salle(s) : `{rooms}` (`{ev['uid']}`, dernier `SEQUENCE: {ev.get('sequence', 0)}`)"
            )
        lines.append("")

    return "\n".join(lines)


def prepend_changelog(changelog_path: Path, entry_md: str) -> None:
    changelog_path.parent.mkdir(parents=True, exist_ok=True)
    existing_body = ""
    if changelog_path.exists():
        raw = changelog_path.read_text(encoding="utf-8")
        if raw.startswith(CHANGELOG_HEADER):
            existing_body = raw[len(CHANGELOG_HEADER):]
        else:
            existing_body = raw.lstrip()

    content = CHANGELOG_HEADER + entry_md.rstrip() + "\n"
    if existing_body.strip():
        content += "\n---\n\n" + existing_body.lstrip()
    changelog_path.write_text(content, encoding="utf-8")


def append_history_jsonl(history_path: Path, diff: dict, gist_updated: bool) -> None:
    history_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp_utc": diff["timestamp_utc"],
        "timestamp_paris": diff["timestamp_paris"],
        "is_initial": diff["is_initial"],
        "gist_updated": gist_updated,
        "total_events": diff["total_events"],
        "counts": diff["counts"],
        "uid_replacements": [
            {
                "source": r["source"],
                "removed_at": r["removed_at"],
                "reason": r["reason"],
                "old_uid": r["old_uid"],
                "new_uid": r["new_uid"],
                "title": r["new_event"]["title"],
                "start": r["new_event"]["start"],
                "end": r["new_event"]["end"],
                "changes": r["changes"],
                "is_upcoming": r["is_upcoming"],
            }
            for r in diff["uid_replacements"]
        ],
        "modified": [
            {
                "uid": m["event"]["uid"],
                "title": m["event"]["title"],
                "start": m["event"]["start"],
                "end": m["event"]["end"],
                "old_sequence": m["old_sequence"],
                "new_sequence": m["new_sequence"],
                "changes": m["changes"],
                "is_upcoming": m["is_upcoming"],
            }
            for m in diff["modified"]
        ],
        "added": [
            {
                "uid": a["event"]["uid"],
                "title": a["event"]["title"],
                "start": a["event"]["start"],
                "end": a["event"]["end"],
                "rooms": a["event"]["rooms"],
                "is_upcoming": a["is_upcoming"],
            }
            for a in diff["added"]
        ],
        "removed": [
            {
                "uid": r["event"]["uid"],
                "title": r["event"]["title"],
                "start": r["event"]["start"],
                "end": r["event"]["end"],
                "rooms": r["event"]["rooms"],
                "last_sequence": r["event"].get("sequence", 0),
                "is_upcoming": r["is_upcoming"],
            }
            for r in diff["removed"]
        ],
    }
    with history_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def build_commit_message(diff: dict) -> str:
    if diff["is_initial"]:
        return f"chore(logs): initialisation du suivi ({diff['total_events']} événements)"
    if not diff["has_changes"]:
        return "chore(logs): purge des suppressions expirées"
    c = diff["counts"]
    msg = f"chore(logs): +{c['added']} ~{c['modified']} -{c['removed']} événements"
    if c["uid_replacements"]:
        msg += f" ({c['uid_replacements']} UID modifié)"
    return msg


def render_step_summary(diff: dict, gist_status: str) -> str:
    c = diff["counts"]
    lines = [
        "## 📅 Synchronisation Auriga",
        "",
        "| Métrique | Valeur |",
        "| --- | --- |",
        f"| Horodatage | {diff['timestamp_paris']} |",
        f"| Événements suivis | {diff['total_events']} |",
        f"| Ajouts / Modifs / Suppressions | +{c['added']} / ~{c['modified']} / -{c['removed']} |",
        f"| Changements d'UID suspectés | {c['uid_replacements']} |",
        f"| Statut du Gist | {gist_status} |",
        "",
    ]
    if diff["is_initial"] or diff["has_changes"]:
        lines.append(render_changelog_entry(diff, gist_status))
    else:
        lines.append("Aucune modification détectée depuis la dernière synchronisation.")
    return "\n".join(lines) + "\n"


def write_github_outputs(diff: dict, gist_status: str, logs_updated: bool) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(render_step_summary(diff, gist_status))

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        commit_msg = build_commit_message(diff).replace("\n", " ")
        with open(output_path, "a", encoding="utf-8") as f:
            f.write(f"logs_updated={'true' if logs_updated else 'false'}\n")
            f.write(f"has_changes={'true' if diff['has_changes'] else 'false'}\n")
            f.write(f"commit_message={commit_msg}\n")


# --------------------------------------------------------------------------
# 7. Notifications automatiques (Discord Webhook et ntfy)
# --------------------------------------------------------------------------
def format_notification_body(diff: dict, max_chars: int = 3500) -> str:
    """Produit un résumé compact des changements (priorité aux cours à venir)."""
    lines: list[str] = []

    if diff["uid_replacements"]:
        lines.append("⚠️ **Changement(s) d'UID détecté(s) (risque de doublon Outlook) :**")
        for rep in diff["uid_replacements"]:
            ev = rep["new_event"]
            slot = format_event_slot(ev["start"], ev["end"])
            lines.append(
                f"• {slot} — {ev['title']} ({rep['old_uid']} → {rep['new_uid']}, {rep['reason']})"
            )
        lines.append("")

    def _append_section(header: str, items: list[dict], formatter):
        if not items:
            return
        upcoming = [i for i in items if i["is_upcoming"]]
        past = [i for i in items if not i["is_upcoming"]]
        chosen = upcoming if upcoming else past
        lines.append(header)
        for item in sorted(chosen, key=lambda x: (x["event"]["start"], x["event"]["id"])):
            lines.append(formatter(item))
        if upcoming and past:
            lines.append(f"  _(+ {len(past)} événement(s) passé(s) dans logs/changelog.md)_")
        lines.append("")

    def _fmt_mod(item: dict) -> str:
        ev = item["event"]
        slot = format_event_slot(ev["start"], ev["end"])
        details = []
        for field, delta in item["changes"].items():
            label = FIELD_LABELS.get(field, field)
            details.append(
                f"{label}: {_format_field_value(field, delta['old'])} → {_format_field_value(field, delta['new'])}"
            )
        return f"• {slot} — **{ev['title']}** ({'; '.join(details)})"

    def _fmt_simple(item: dict) -> str:
        ev = item["event"]
        slot = format_event_slot(ev["start"], ev["end"])
        rooms = ", ".join(ev["rooms"]) if ev["rooms"] else "sans salle"
        return f"• {slot} — **{ev['title']}** ({rooms})"

    _append_section("🔄 **Modifiés :**", diff["modified"], _fmt_mod)
    _append_section("➕ **Ajoutés :**", diff["added"], _fmt_simple)
    _append_section("🗑️ **Supprimés :**", diff["removed"], _fmt_simple)

    body = "\n".join(lines).strip()
    if len(body) > max_chars:
        suffix = "\n… (voir logs/changelog.md pour le détail complet)"
        body = body[: max_chars - len(suffix)].rstrip() + suffix
    return body


def build_discord_payload(diff: dict) -> dict:
    c = diff["counts"]
    has_uid_alert = c["uid_replacements"] > 0
    title = (
        f"Planning ISAE : +{c['added']} ~{c['modified']} -{c['removed']}"
        + (f" · ⚠️ {c['uid_replacements']} UID modifié(s)" if has_uid_alert else "")
    )
    return {
        "embeds": [
            {
                "title": title[:256],
                "description": format_notification_body(diff, max_chars=3800),
                "color": 0xF39C12 if has_uid_alert else 0x3498DB,
                "timestamp": diff["timestamp_utc"],
                "footer": {
                    "text": f"Auriga Sync · {diff['total_events']} événements suivis",
                },
            }
        ]
    }


def send_discord_notification(webhook_url: str, diff: dict) -> None:
    payload = build_discord_payload(diff)
    req = urllib.request.Request(
        webhook_url,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "auriga-synchronized-export/2.0",
        },
        data=json.dumps(payload).encode("utf-8"),
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        log(f"🔔 Notification Discord envoyée (HTTP {resp.status}).")


def build_ntfy_request_parts(diff: dict) -> tuple[dict[str, str], bytes]:
    c = diff["counts"]
    title = f"Planning ISAE: +{c['added']} ~{c['modified']} -{c['removed']}"
    if c["uid_replacements"]:
        title += f" ({c['uid_replacements']} UID)"
    tags = "calendar,warning" if c["uid_replacements"] else "calendar"
    headers = {
        "Title": title,
        "Tags": tags,
        "Priority": "high" if c["uid_replacements"] else "default",
        "Markdown": "yes",
        "User-Agent": "auriga-synchronized-export/2.0",
    }
    body = format_notification_body(diff, max_chars=3500).encode("utf-8")
    return headers, body


def send_ntfy_notification(ntfy_url: str, diff: dict, token: str | None = None) -> None:
    headers, body = build_ntfy_request_parts(diff)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(ntfy_url, method="POST", headers=headers, data=body)
    with urllib.request.urlopen(req, timeout=15) as resp:
        log(f"🔔 Notification ntfy envoyée (HTTP {resp.status}).")


def notify_changes(diff: dict) -> None:
    if diff["is_initial"] or not diff["has_changes"]:
        return

    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    ntfy_url = os.environ.get("NTFY_URL", "").strip()
    ntfy_token = os.environ.get("NTFY_TOKEN", "").strip() or None

    if discord_url:
        try:
            send_discord_notification(discord_url, diff)
        except Exception as e:
            log(f"⚠️ Échec de la notification Discord : {e}")

    if ntfy_url:
        try:
            send_ntfy_notification(ntfy_url, diff, token=ntfy_token)
        except Exception as e:
            log(f"⚠️ Échec de la notification ntfy : {e}")


# --------------------------------------------------------------------------
# 8. Point d'entrée principal
# --------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Synchronise le planning Auriga vers un Gist ICS avec suivi Git.")
    parser.add_argument(
        "--logs-dir",
        default="logs",
        help="Répertoire contenant state.json, changelog.md et history.jsonl (défaut : logs).",
    )
    parser.add_argument(
        "--output-ics",
        default="auriga.ics",
        help="Chemin du fichier .ics généré localement (défaut : auriga.ics).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Exécute le diff et génère l'ICS localement sans modifier logs/, sans publier le Gist et sans notifier.",
    )
    parser.add_argument(
        "--force-publish",
        action="store_true",
        help="Force la mise à jour du Gist même si aucune modification n'a été détectée.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    logs_dir = Path(args.logs_dir)
    state_path = logs_dir / "state.json"
    changelog_path = logs_dir / "changelog.md"
    history_path = logs_dir / "history.jsonl"

    today = dt.date.today()
    start = dt.date(today.year if today.month >= 8 else today.year - 1, 8, 1)
    end = dt.date(start.year + 1, 8, 31)

    log("Démarrage de la récupération Auriga...")
    token = grab_token()
    log("Token obtenu avec succès.")

    events = []
    for s, e in daterange_chunks(start, end, 7):
        data = fetch_window(token, s, e)
        events.extend([normalise(iv) for iv in data.get("interventions", [])])
        time.sleep(0.1)

    # Dé-doublonnage par ID (car les fenêtres glissantes peuvent se chevaucher)
    events = list({ev["id"]: ev for ev in events}.values())

    if not events:
        log("Aucun événement trouvé. Abandon pour éviter d'écraser l'état existant.")
        return

    now_utc = dt.datetime.now(dt.timezone.utc)
    prev_state = load_state(state_path)
    new_state, diff = compute_diff(prev_state, events, now_utc)

    ics = build_ics(list(new_state["events"].values()))
    Path(args.output_ics).write_bytes(ics.encode("utf-8"))

    c = diff["counts"]
    log(
        f"{diff['total_events']} événements générés "
        f"(+{c['added']} ~{c['modified']} -{c['removed']}, {c['uid_replacements']} UID suspect)."
    )

    should_publish = diff["is_initial"] or diff["has_changes"] or args.force_publish
    gist_updated = False

    if args.dry_run:
        gist_status = "ignoré (--dry-run)"
        log("Mode --dry-run actif : aucune écriture dans logs/, aucune publication Gist ni notification.")
        print(render_changelog_entry(diff, gist_status) if (diff["is_initial"] or diff["has_changes"]) else "Aucun changement détecté.")
        return

    if should_publish:
        gist_updated = publish_to_gist(ics)
        gist_status = "publié" if gist_updated else "non configuré"
    else:
        gist_status = "inchangé (non republié)"
        log("Aucune modification détectée : mise à jour du Gist ignorée.")

    logs_updated = diff["is_initial"] or diff["has_changes"]
    if logs_updated:
        save_state(state_path, new_state)
        prepend_changelog(changelog_path, render_changelog_entry(diff, gist_status))
        append_history_jsonl(history_path, diff, gist_updated)
        log(f"📝 Logs mis à jour dans {logs_dir}/.")
    elif prev_state is not None and new_state["recently_removed"] != prev_state.get("recently_removed", {}):
        # Purge des entrées expirées de recently_removed si nécessaire
        save_state(state_path, new_state)
        logs_updated = True

    notify_changes(diff)
    write_github_outputs(diff, gist_status, logs_updated)


if __name__ == "__main__":
    main()
