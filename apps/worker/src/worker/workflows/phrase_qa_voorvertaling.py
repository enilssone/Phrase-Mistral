"""Kwaliteitscheck direct na Phrase-voorvertaling (Taalcentrum-VU).

Volledig via MCP-connectors (geen losse API-token):
- phrase_9311: Phrase TMS lezen en schrijven (tms_read_api,
  tms_write_api, request_upload_url).
- sharepoint_mcp: Excel-overzicht opslaan in de map "Mistral QA voorvertaling".
- teams: melding in het kanaal "Phrase updates" zonder owner-tag
  (geen persoonlijke meldingen of chats meer, Else 4-12-2026).

Phrase-webhooks kunnen niet rechtstreeks bij Mistral-webhooks komen (Mistral
vereist een HMAC-handtekening, Phrase stuurt die niet). Daarom stuurt de
Phrase-webhook (v2, secretTokenType=AUTHORIZATION, secretToken
"Bearer <Mistral-API-key>") de event-body rechtstreeks naar
POST /v1/workflows/phrase-qa-voorvertaling/execute. De workflow draait dan
on_behalf_of de triggerende user (Else), dus met de user-connectors
(Phrase, SharePoint, Teams). In de run: filter op COMPLETED op workflow
level 1; alleen in projecten die voorvertaald worden met Phrase Language
AI of een MT-profiel van een klant (bijv. Thieme), met of zonder
contentgroep/termbase:
terminologie, tone of voice (domein + doelgroep), consistentie, interpunctie
en doeltaalconventies toetsen; correcties terug naar Phrase
(saveToTransMemory=Confirmed, geen setCompleted, 0 AIU's), Excel naar
SharePoint, melding in het Teams-kanaal zonder owner-tag.

De workflow accepteert óók een enkel event-body (dict) voor handmatige tests.

Stijlgids (Else, 27-11-2026): vaste regels per domein/contenttype, zie
STYLE_GUIDE_* hieronder. Per projectdomein wordt de bijbehorende sectie van
de gids via de LLM-stijlcheck (mistral-small-latest) op de doelsegmenten
getoetst. Regels aanpassen? Dan hieronder editen, pushen en herdeployen.

Rapport (1-12-2026, Else): het Excel-overzicht bevat per bevinding de kolommen
Brontekst, Voorvertaling (na PLAI/MT), Gewijzigde voorvertaling na
kwaliteitscontrole en Toelichting; het Teams-kanaalbericht bevat een directe
link naar het Excel-rapport.
"""

import base64
import os
import re
from datetime import timedelta
from typing import Any

import pydantic

import mistralai.workflows as workflows
from mistralai.workflows import Depends
from mistralai.workflows.plugins.mistralai.connectors import (
    ToolCallClient,
    connector,
    uses_connectors,
)
from mistralai.workflows.plugins.triggers import TriggerEvent

phrase_connector = connector("phrase_9311", run_as="auto")
teams_connector = connector("teams", run_as="auto")
sharepoint_connector = connector("sharepoint_mcp", run_as="auto")

# ---------------------------------------------------------------------------
# Stijlgids Taalcentrum-VU (vast in de code; aanpasbaar door Else)
# ---------------------------------------------------------------------------

STYLE_GUIDE_GENERAL = (
    "Bewaar de betekenis exact; voeg niets toe, laat niets weg en verzin niets. "
    "Volg terminologie, termbases en stijlgidsen met hoogste prioriteit. "
    "Implementeer uitsluitend goedgekeurde terminologie uit de termbase of "
    "MT-glossary; verzin nooit zelf termen, synoniemen of eigen vertalingen. "
    "Houd tags, placeholders, variabelen, markup, links, maten, datums en "
    "productnamen intact. Gebruik consistente terminologie. "
    "De toon moet passen bij contenttype en domein. "
    "Hiërarchie bij conflicten: projectinstructies > contenttyperegels > "
    "domeinregels > algemene stijlregels."
)

STYLE_GUIDE_ENGLISH = (
    "Engels is standaard British English (organisatie-spelling: organisation, "
    "colour, analyse, travelled, programme behalvez software-context). "
    "Geen Oxford comma: geen komma voor 'and'/'or' in een opsomming, tenzij "
    "dat verwarring voorkomt. Projectinstellingen gaan voor."
)

STYLE_GUIDE_CONTENT_TYPES: dict[str, str] = {
    "EDUCATION": (
        "Doelgroep: leerlingen, studiekiezers, ouders, docenten en academisch "
        "personeel. Gebruik heldere, toegankelijke taal en korte zinnen; "
        "vermijd onnodig jargon. Adresleerlingen en studiekiezers direct met "
        "een informele 'jij'-vorm ('you' in het Engels) waar passend. Leg "
        "gespecialiseerde concepten uit in gewone taal. Klink behulpzaam, "
        "aanmoedigend en informatief; vermijd corporatieve of bureaucratische "
        "taal. Toon: behulpzaam, toegankelijk, educatief en betrouwbaar."
    ),
    "MARKETING": (
        "Focus op duidelijkheid, voordelen en betrokkenheid. Gebruik "
        "overtuigende maar geloofwaardige taal; houd zinnen kort en energiek. "
        "Bewerk slogans natuurlijk in plaats van letterlijk. Benadruk waarde, "
        "resultaten en gebruikersvoordelen. Geen overdreven claims die niet in "
        "de bron staan. Behoud merkstem en consistentie. Toon: zelfverzekerd, "
        "boeiend en klantgericht."
    ),
    "LEGAL": (
        "Bewaar de juridische betekenis exact; vereenvoudig nooit als dat de "
        "rechtsbedoeling kan wijzigen. Gebruik gevestigde juridische "
        "terminologie en een formele register; interpreteer, parafraseer of "
        "vat niet samen. Behoud contractuele, regelgevende en compliance-taal. "
        "Toon: formeel, precies, objectief en gezaghebbend."
    ),
    "MEDICAL": (
        "Prioriteit: nauwkeurigheid en patiëntveiligheid. Gebruik erkende "
        "medische terminologie passend bij de doelgroep: voor "
        "patiëntgerichte content heldere gewone taal, voor zorgprofessionals "
        "professionele terminologie. Voeg geen dubbelzinnigheid toe; wees "
        "consistent in medische termen, behandelingen, aandoeningen en "
        "doseringen. Toon: professioneel, nauwkeurig en betrouwbaar."
    ),
    "SOCIAL MEDIA": (
        "Optimaliseer voor leesbaarheid en betrokkenheid. Gebruik natuurlijke, "
        "conversatietaal en pas cultureel aan waar passend. Houd berichten "
        "beknopt en scanbaar. Behoud hashtags, handles, emoji's en "
        "campagneverwijzingen tenzij anders gevraagd. Betrokkenheid gaat boven "
        "letterlijke woordkeuze. Toon: vriendelijk, natuurlijk, "
        "doelgroepgericht."
    ),
}

STYLE_GUIDE_DOMAINS: dict[str, str] = {
    "Higher Education": (
        "Gebruik studentgericht taalgebruik; benadruk duidelijkheid en "
        "toegankelijkheid; leg academische processen natuurlijk uit; vermijd "
        "intern institutioneel jargon waar mogelijk."
    ),
    "Healthcare": (
        "Prioriteer patiëntbegrip en -veiligheid; gebruik erkende "
        "zorgterminologie; vermijd onnodige technische complexiteit voor "
        "publiekspubliek."
    ),
    "Government / Public Sector": (
        "Gebruik heldere, inclusieve en neutrale taal; prioriteer "
        "transparantie en toegankelijkheid; vermijd promotionele bewoordingen."
    ),
    "Technology": (
        "Gebruik standaard industrieterminologie; behoud technische precisie; "
        "vertaal gangbare product- en technologienamen niet tenzij vereist."
    ),
    "Finance": (
        "Gebruik precieze financiële terminologie; bewaar numerieke "
        "nauwkeurigheid; houd een professionele, compliant toon."
    ),
    "NGO / Non-profit": (
        "Gebruik mensgerichte taal; benadruk impact, community en "
        "toegankelijkheid; blijf oprecht en feitelijk; vermijd onnodige "
        "marketingtaal."
    ),
}

# Koppeling Phrase-domeinnaam (lowercase) -> (contenttypes, domeinsecties).
# Meerdere aliassen per regel zijn toegestaan; eerste match wint.
STYLE_GUIDE_MAP: list[tuple[str, list[str], list[str]]] = [
    ("education", ["EDUCATION"], ["Higher Education"]),
    ("educatie", ["EDUCATION"], ["Higher Education"]),
    ("higher education", ["EDUCATION"], ["Higher Education"]),
    ("ho", ["EDUCATION"], ["Higher Education"]),
    ("wo", ["EDUCATION"], ["Higher Education"]),
    ("marketing", ["MARKETING"], []),
    ("advertising", ["MARKETING"], []),
    ("reclame", ["MARKETING"], []),
    ("legal", ["LEGAL"], []),
    ("juridisch", ["LEGAL"], []),
    ("law", ["LEGAL"], []),
    ("medical", ["MEDICAL"], ["Healthcare"]),
    ("medisch", ["MEDICAL"], ["Healthcare"]),
    ("healthcare", ["MEDICAL"], ["Healthcare"]),
    ("life sciences", ["MEDICAL"], ["Healthcare"]),
    ("social media", ["SOCIAL MEDIA"], []),
    ("government", [], ["Government / Public Sector"]),
    ("public sector", [], ["Government / Public Sector"]),
    ("overheid", [], ["Government / Public Sector"]),
    ("technology", [], ["Technology"]),
    ("it", [], ["Technology"]),
    ("tech", [], ["Technology"]),
    ("finance", [], ["Finance"]),
    ("financial", [], ["Finance"]),
    ("financieel", [], ["Finance"]),
    ("ngo", [], ["NGO / Non-profit"]),
    ("non-profit", [], ["NGO / Non-profit"]),
    ("nonprofit", [], ["NGO / Non-profit"]),
]


def style_sections_for(domain: str, sub_domain: str = "") -> list[tuple[str, str]]:
    """Bijbehorende stijlgids-secties bij domein/subdomein, als (label, tekst)."""
    sections: list[tuple[str, str]] = []
    for key in (domain, sub_domain):
        if not isinstance(key, str) or not key.strip():
            continue
        k = key.strip().lower()
        for name, ctypes, doms in STYLE_GUIDE_MAP:
            if name == k or k in name or name in k:
                for ct in ctypes:
                    text = STYLE_GUIDE_CONTENT_TYPES.get(ct)
                    if text:
                        sections.append((f"contenttype {ct}", text))
                for d in doms:
                    text = STYLE_GUIDE_DOMAINS.get(d)
                    if text:
                        sections.append((f"domein {d}", text))
                break
    return sections


# ---------------------------------------------------------------------------
# Klantspecifieke domeinregels (regex = deterministisch, llm = via LLM-check)
# ---------------------------------------------------------------------------

DOMAIN_STYLE_RULES: dict[str, dict] = {
    "planet optik": {
        "regex": [
            {
                "pattern": r"SWAROVSKI\s*[-‑]OPTIK",
                "replacement": "SWAROVSKI OPTIK",
                "reason": "domeinstijl Planet Optik: geen koppelteken aan de merknaam",
            },
        ],
        "llm": [
            "Gebruik de informele je-vorm (je/jouw/jullie), nooit u of U.",
            "Schrijf de merknaam altijd zonder koppeltekens: SWAROVSKI OPTIK.",
        ],
    },
}


def domain_rules_for(*keys: Any) -> dict:
    """Stijlregels horend bij domein/subdomein/klant/contentgroep (eerste match)."""
    for key in keys:
        if isinstance(key, str) and key.strip():
            rules = DOMAIN_STYLE_RULES.get(key.strip().lower())
            if rules:
                return rules
    return {}


class PollerState(pydantic.BaseModel):
    """Carry-forward state voor continue-as-new van de poll-loop."""

    event: Any = None
    processed: Any = None


@workflows.activity(name="qa-sleep", start_to_close_timeout=timedelta(minutes=10))
async def qa_sleep(seconds: int) -> None:
    """Duurzame pauze tussen poll-iteraties."""
    import asyncio

    await asyncio.sleep(min(seconds, 300))

SHAREPOINT_DRIVE_ID = os.environ.get(
    "SHAREPOINT_DRIVE_ID",
    "b!wtpK_VfkVUqsUpZb30cZmwFAQxwrHpdHr8faqcHYMPXW8n3X01D9R4grQUSiahnK",
)
SHAREPOINT_FOLDER_ID = os.environ.get(
    "SHAREPOINT_FOLDER_ID", "013PVE4APMLJAUE6EYSBAYKCLKTU67CFZF"
)
TEAMS_TEAM_ID = os.environ.get(
    "TEAMS_TEAM_ID", "60f99958-3d93-415c-a2ff-7e62f5da25a2"
)
TEAMS_CHANNEL_ID = os.environ.get(
    "TEAMS_CHANNEL_ID", "19:f12365030ece4194a88701a4efcb7b0b@thread.tacv2"
)
PHRASE_WEBHOOK_UID = os.environ.get(
    "PHRASE_WEBHOOK_UID", "9c07dcca-a480-4a3d-938c-baea3e24e161"
)
POLL_STATE_ITEM_ID = os.environ.get(
    "POLL_STATE_ITEM_ID", "013PVE4AJ3M462ISRXKFGYWX55YDOPQPCV"
)
POLL_STATE_FILENAME = "qa-poller-state.json"


def _unwrap(resp: Any) -> Any:
    """ToolCallClient-responses netjes uitpakken naar JSON-data."""
    if isinstance(resp, dict):
        if "content" in resp and isinstance(resp["content"], list):
            parts = []
            for item in resp["content"]:
                if isinstance(item, dict) and item.get("text"):
                    try:
                        import json
                        parts.append(json.loads(item["text"]))
                    except Exception:
                        parts.append(item["text"])
                elif isinstance(item, dict):
                    parts.append(item.get("json", item))
            if len(parts) == 1:
                return parts[0]
            if parts:
                return parts
        return resp
    return resp


def is_relevant_event(payload: dict) -> bool:
    if payload.get("event") != "JOB_STATUS_CHANGED":
        return False
    parts = payload.get("jobParts") or []
    return any(
        str(p.get("status") or "").startswith("COMPLETED") and int(p.get("workflowLevel") or 1) == 1
        for p in parts
    )


EN_GB_PAIRS: list[tuple[str, str]] = [
    ("organize", "organise"), ("organized", "organised"), ("organizing", "organising"),
    ("organization", "organisation"), ("organizations", "organisations"),
    ("recognize", "recognise"), ("realize", "realise"), ("realization", "realisation"),
    ("analyze", "analyse"), ("analyzed", "analysed"), ("catalog", "catalogue"),
    ("dialog", "dialogue"), ("color", "colour"), ("colors", "colours"),
    ("behavior", "behaviour"), ("favor", "favour"), ("honor", "honour"),
    ("neighbor", "neighbour"), ("labor", "labour"),
    ("center", "centre"), ("centers", "centres"), ("theater", "theatre"),
    ("liter", "litre"), ("fiber", "fibre"),
    ("traveled", "travelled"), ("traveling", "travelling"), ("labeled", "labelled"),
    ("counseling", "counselling"), ("enrollment", "enrolment"),
    ("defense", "defence"), ("offense", "offence"), ("pretense", "pretence"),
    ("fulfill", "fulfil"), ("fulfillment", "fulfilment"),
    ("gray", "grey"), ("aluminum", "aluminium"), ("jewelry", "jewellery"),
    ("apologize", "apologise"), ("prioritize", "prioritise"),
    ("criticize", "criticise"), ("skeptic", "sceptic"), ("skeptical", "sceptical"),
    ("skeptics", "sceptics"), ("maneuver", "manoeuvre"), ("esthetics", "aesthetics"),
    ("esthetic", "aesthetic"), ("furor", "furore"),
]

UT_RE_THE_UT = re.compile(r"\bthe UT\b", re.IGNORECASE)
UT_RE_APOSTROPHE_PLURAL = re.compile(r"\b(\d{4})'s\b")
UT_RE_ABBR_DOTS = re.compile(r"\b(U\.T\.|Ph\.D\.)\b")


def _is_english(target_lang: str) -> bool:
    return (target_lang or "").lower().replace("_", "-").startswith("en")


def extract_preferred_terms(terms: list) -> list[str]:
    preferred: list[str] = []
    for entry in terms or []:
        if isinstance(entry, str):
            preferred.append(entry)
            continue
        if not isinstance(entry, dict):
            continue
        items = entry.get("terms") or []
        if items and isinstance(items[0], str):
            preferred.append(items[0])
            continue
        for t in items:
            if isinstance(t, dict) and t.get("term"):
                preferred.append(t["term"])
                break
    return [t for t in preferred if t]


def apply_fixes(
    text: str,
    preferred_terms: list[str],
    target_lang: str,
    domain_rules: list | None = None,
) -> tuple[str, list[str]]:
    reasons: list[str] = []
    out = text

    for rule in domain_rules or []:
        try:
            pattern = re.compile(rule["pattern"])
            m = pattern.search(out)
            if m:
                out = pattern.sub(rule["replacement"], out)
                reasons.append(rule.get("reason") or "domeinstijl")
        except Exception:
            continue

    for term in preferred_terms:
        pattern = re.compile(r"\b" + re.escape(term) + r"\b", re.IGNORECASE)
        m = pattern.search(out)
        if m and m.group(0) != term:
            out = pattern.sub(term, out)
            reasons.append(f"terminologie: '{m.group(0)}' -> '{term}'")

    if _is_english(target_lang):
        for us, gb in EN_GB_PAIRS:
            pattern = re.compile(r"\b" + us + r"\b", re.IGNORECASE)
            m = pattern.search(out)
            if m:
                repl = gb if m.group(0).islower() else gb.capitalize()
                out = pattern.sub(repl, out)
                reasons.append(f"en-GB: '{us}' -> '{gb}'")

    if UT_RE_THE_UT.search(out):
        out = UT_RE_THE_UT.sub("UT", out)
        reasons.append("UT-regel: geen lidwoord voor UT")
    m = UT_RE_APOSTROPHE_PLURAL.search(out)
    if m:
        out = UT_RE_APOSTROPHE_PLURAL.sub(r"\1s", out)
        reasons.append("apostrof in meervoud")
    m = UT_RE_ABBR_DOTS.search(out)
    if m:
        fixed = m.group(1).replace(".", "")
        out = UT_RE_ABBR_DOTS.sub(fixed, out)
        reasons.append(f"afkorting zonder punten: '{m.group(1)}' -> '{fixed}'")
    return out, reasons


def _unescape(t: str) -> str:
    return t.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")


def _escape(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@workflows.activity(name="qa-filter-event")
async def qa_filter_event(event: Any) -> dict:
    """Accepteert een TriggerEvent (webhook) of een gewone dict (schema/input)."""
    if isinstance(event, dict):
        return event
    body = getattr(event, "body", None)
    if isinstance(body, dict):
        return body
    return {}


def _parse_created_at(value: Any):
    """Parse '2026-11-27T12:40:11+0000' naar een bewuste datetime."""
    from datetime import datetime

    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("+0000", "+00:00"))
    except Exception:
        return None


@workflows.activity(name="qa-poll-events")
async def qa_poll_events(
    lookback_minutes: int,
    phrase: ToolCallClient = Depends(phrase_connector),
) -> list:
    """Leest recente JOB_STATUS_CHANGED-leveringen via de Phrase-API."""
    from datetime import datetime, timedelta, timezone

    resp = _unwrap(await phrase.call_tool(
        tool_name="tms_read_api",
        arguments={
            "method": "GET",
            "path": "/api2/v1/webhooksCalls",
            "query_params": {
                "webhookUid": PHRASE_WEBHOOK_UID,
                "events": "JOB_STATUS_CHANGED",
                "pageSize": "50",
            },
        },
    ))
    content: list = []
    if isinstance(resp, dict):
        content = resp.get("content") or (resp.get("response") or {}).get("content") or []
    elif isinstance(resp, list):
        content = resp

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=int(lookback_minutes or 8))
    candidates: list[dict] = []
    for call in content:
        if not isinstance(call, dict) or call.get("forced"):
            continue
        created = _parse_created_at(call.get("createdAt"))
        if not created or created < cutoff:
            continue
        try:
            import json
            body = json.loads(call.get("body") or "{}")
        except Exception:
            continue
        if not isinstance(body, dict) or body.get("event") != "JOB_STATUS_CHANGED":
            continue
        parts = [
            p for p in (body.get("jobParts") or [])
            if isinstance(p, dict)
            and str(p.get("status") or "").startswith("COMPLETED")
            and int(p.get("workflowLevel") or 1) == 1
        ]
        if not parts:
            continue
        meta = ((body.get("metadata") or {}).get("project") or {})
        project_uid = meta.get("uid") or ((parts[0].get("project") or {}).get("uid"))
        if not project_uid:
            continue
        candidates.append({
            "eventUid": body.get("eventUid") or call.get("uid"),
            "payload": {
                "event": "JOB_STATUS_CHANGED",
                "project": {"uid": project_uid, "name": meta.get("name") or ""},
                "jobParts": parts,
            },
        })
    return candidates


@workflows.activity(name="qa-load-state")
async def qa_load_state(
    sp: ToolCallClient = Depends(sharepoint_connector),
) -> dict:
    """Statusbestand (verwerkte events/jobparts) uit SharePoint lezen."""
    import json

    resp = _unwrap(await sp.call_tool(
        tool_name="read_binary_file",
        arguments={"drive_id": SHAREPOINT_DRIVE_ID, "item_id": POLL_STATE_ITEM_ID},
    ))
    file_path = None
    if isinstance(resp, dict):
        file_path = resp.get("file_path") or resp.get("file_name")
    if not file_path or not os.path.exists(file_path):
        return {"processedEvents": [], "processedParts": []}
    try:
        with open(file_path, "r") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"processedEvents": [], "processedParts": []}


@workflows.activity(name="qa-save-state")
async def qa_save_state(
    state: dict,
    sp: ToolCallClient = Depends(sharepoint_connector),
) -> str:
    """Statusbestand (verwerkte events/jobparts) in SharePoint overschrijven."""
    import json

    state["processedEvents"] = (state.get("processedEvents") or [])[-500:]
    state["processedParts"] = (state.get("processedParts") or [])[-2000:]
    local = "/tmp/qa-poller-state.json"
    with open(local, "w") as fh:
        json.dump(state, fh)
    with open(local, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode()
    resp = await sp.call_tool(
        tool_name="create_binary_file",
        arguments={
            "drive_id": SHAREPOINT_DRIVE_ID,
            "folder_id": SHAREPOINT_FOLDER_ID,
            "filename": POLL_STATE_FILENAME,
            "base64_content": b64,
        },
    )
    return str(resp)


@workflows.activity(name="qa-fetch-project-info")
async def qa_fetch_project_info(
    payload: dict,
    phrase: ToolCallClient = Depends(phrase_connector),
) -> dict:
    """Project, contentgroepen en termbases + termen via de Phrase-connector."""
    project = payload.get("project") or {}
    if not project.get("uid"):
        md = payload.get("metadata") or {}
        if isinstance(md.get("project"), dict) and md["project"].get("uid"):
            project = md["project"]
    if not project.get("uid"):
        for part in payload.get("jobParts") or []:
            if isinstance(part, dict) and isinstance(part.get("project"), dict):
                if part["project"].get("uid"):
                    project = part["project"]
                    break
    project_uid = project.get("uid")
    if not project_uid:
        return {"check": False, "reason": "geen project-uid"}

    details = _unwrap(await phrase.call_tool(
        tool_name="tms_read_api",
        arguments={"method": "GET", "path": f"/api2/v1/projects/{project_uid}"},
    ))
    if isinstance(details, dict) and details.get("uid") is None and "id" in details:
        pass  # sommige antwoorden hebben alleen id
    if not isinstance(details, dict):
        details = {}

    # Gate (Else, 2-12-2026): de kwaliteitscheck draait alleen in projecten
    # die voorvertaald worden met Phrase Language AI of een MT-profiel van
    # een klant (bijv. Thieme). Projecten zonder gekoppelde
    # machineTranslateSettings (geen PLAI/MT-voorvertaling) worden overgeslagen.
    mt_profiles: list[str] = []
    for entry in (details.get("mtSettingsPerLanguageList") or []):
        mts = entry.get("machineTranslateSettings") if isinstance(entry, dict) else None
        if isinstance(mts, dict) and mts.get("name"):
            mt_profiles.append(str(mts["name"]))
    if not mt_profiles:
        return {
            "check": False,
            "reason": (
                "geen voorvertaling met PLAI/MT-profiel "
                "(geen machineTranslateSettings gekoppeld)"
            ),
        }

    tb_resp = _unwrap(await phrase.call_tool(
        tool_name="tms_read_api",
        arguments={"method": "GET", "path": f"/api2/v1/projects/{project_uid}/termBases"},
    ))
    term_bases = []
    if isinstance(tb_resp, dict):
        term_bases = tb_resp.get("termBases") or tb_resp.get("content") or []

    tm_resp = _unwrap(await phrase.call_tool(
        tool_name="tms_read_api",
        arguments={
            "method": "GET",
            "path": f"/api2/v1/projects/{project_uid}/transMemories",
        },
    ))
    trans_memories = []
    if isinstance(tm_resp, dict):
        trans_memories = tm_resp.get("transMemories") or tm_resp.get("content") or []

    cg_resp = await phrase.call_tool(
        tool_name="tms_read_api",
        arguments={"method": "GET", "path": f"/api2/v1/projects/{project_uid}/contentGroup"},
    )
    cg = _unwrap(cg_resp)
    content_groups = []
    if isinstance(cg, dict) and cg.get("id"):
        content_groups = [cg]

    raw_terms: list = []
    for tb in term_bases:
        tb_uid = tb.get("id") or tb.get("uid")
        if not tb_uid:
            continue
        try:
            t = _unwrap(await phrase.call_tool(
                tool_name="tms_read_api",
                arguments={
                    "method": "GET",
                    "path": f"/api2/v1/termBases/{tb_uid}/terms",
                    "query_params": {"pageSize": 500},
                }
            ))
            if isinstance(t, dict):
                raw_terms.extend(t.get("terms") or t.get("content") or [])
        except Exception:
            continue

    # Meldingsgate (Else, 2-12-2026): het kanaalbericht + Excel gaan pas
    # uit als ALLE voorvertaalde (workflow level 1) jobs van het project
    # zijn afgerond; de correcties per job worden wél direct teruggeschreven.
    all_pt_done = True
    try:
        page = 0
        while page < 10:
            jr = _unwrap(await phrase.call_tool(
                tool_name="tms_read_api",
                arguments={
                    "method": "GET",
                    "path": f"/api2/v1/projects/{project_uid}/jobs",
                    "query_params": {"pageNumber": page, "pageSize": 50},
                },
            ))
            job_list = []
            total = 0
            if isinstance(jr, dict):
                job_list = jr.get("content") or []
                total = int(jr.get("totalElements") or len(job_list) or 0)
            for j in job_list:
                if not isinstance(j, dict):
                    continue
                if int(j.get("workflowLevel") or 1) == 1 and not str(j.get("status") or "").startswith("COMPLETED"):
                    all_pt_done = False
                    break
            if not all_pt_done or (page + 1) * 50 >= max(total, 1):
                break
            page += 1
    except Exception:
        all_pt_done = True  # bij API-twijfel de melding niet blokkeren

    # De kwaliteitscheck wordt ALTIJD uitgevoerd (geen contentgroep of
    # termbase is geen reden om te skippen): zonder contentgroep gelden de
    # algemene regels (terminologie-consistentie, tone of voice passend bij
    # domein en doelgroep, interpunctie in de doeltaal, en-GB zonder Oxford
    # comma); een gekoppelde termbase voegt de concrete termen toe.
    return {
        "check": True,
        "project": {
            "uid": project_uid,
            "name": details.get("name") or project.get("name") or "?",
        },
        "domain": (
            ((details.get("domain") or {}).get("name"))
            or (((payload.get("metadata") or {}).get("project") or {}).get("domain") or {}).get("name")
            or ""
        ),
        "sub_domain": ((details.get("subDomain") or {}).get("name")) or "",
        "client": ((details.get("client") or {}).get("name")) or "",
        "content_group_name": (
            content_groups[0].get("name") if content_groups else ""
        ),
        "owner": {
            "email": ((details.get("owner") or {}).get("email")) or ((project.get("owner") or {}).get("email")) or "",
            "display_name": " ".join(filter(None, [((details.get("owner") or {}).get("firstName") or ""), ((details.get("owner") or {}).get("lastName") or "")])).strip(),
        },
        "contentGroups": [g.get("id") for g in content_groups if isinstance(g, dict)],
        "termBases": [t.get("id") or t.get("uid") for t in term_bases],
        "hasTm": bool(trans_memories),
        "tmNames": [
            (t.get("transMemory") or {}).get("name") or t.get("name") or ""
            for t in trans_memories
            if isinstance(t, dict)
        ],
        "preferredTerms": extract_preferred_terms(raw_terms),
        "mtProfiles": mt_profiles,
        "allPtDone": all_pt_done,
        "reason": (
            f"contentgroep={bool(content_groups)} termbase={bool(term_bases)} "
            f"mt={','.join(mt_profiles)}"
        ),
    }


def _extract_url(value: Any) -> str | None:
    """Zoekt een downloadbare URL in een tool-respons (resource link)."""
    if isinstance(value, dict):
        for key in ("resource_link", "url", "download_url", "web_url", "uri"):
            v = value.get(key)
            if isinstance(v, str) and v.startswith("http"):
                return v
        for v in value.values():
            found = _extract_url(v)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _extract_url(item)
            if found:
                return found
    elif isinstance(value, str) and value.startswith("http") and " " not in value:
        return value
    return None


def _extract_text(value: Any) -> str | None:
    """Zoekt downloadbare inhoud in een tool-respons."""
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        if isinstance(value.get("content"), str):
            return value["content"]
        for v in value.values():
            found = _extract_text(v)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _extract_text(item)
            if found:
                return found
    elif isinstance(value, str) and len(value) > 100 and "<mrk" in value:
        return value
    return None


@workflows.activity(name="qa-style-llm-check", start_to_close_timeout=timedelta(minutes=5))
async def qa_style_llm_check(
    segments: list[str],
    domain: str,
    target_lang: str,
    project_name: str,
    llm_rules: list[str],
    tm_refs: list[dict | None] | None = None,
) -> list[dict]:
    """Stijlregels toetsen op doelsegmenten via mistral-small-latest.
    Retourneert correcties als lijst dicts {index, original, corrected, reason}."""
    import json

    from mistralai.client import models as mllm_models
    from mistralai.workflows.plugins.mistralai.activities import (
        mistralai_chat_complete,
    )

    if not segments or not llm_rules:
        return []
    tm_lines = []
    tm_instruction = ""
    if tm_refs:
        has_any = any(tm for tm in tm_refs)
        if has_any:
            tm_instruction = (
                "\n\nPer segment kan een TM-referentie zijn meegegeven tussen "
                "[TM ...]: dat is een eerder goedgekeurde vertaling van een "
                "vergelijkbare bronsegment uit het vertaalgeheugen. Gebruik die "
                "als referentie voor terminologie en formulering, maar neem de "
                "TM-tekst ALLEEN over als die volledig in de context van het "
                "huidige segment past en niet strijdig is met de termbase of "
                "andere stijlregels. Sommige segmenten bevatten belangrijke "
                "terminologie: als de TM-match niet past of afwijkt van de "
                "gebruikte terminologie, houd dan de juiste terminologie aan en "
                "stem alleen formulering af."
            )
            for i, t in enumerate(segments):
                tm = (tm_refs or [])[i] if i < len(tm_refs or []) else None
                if tm and tm.get("target"):
                    tm_lines.append(
                        f"{i}: {t}  [TM {int(round((tm.get('score') or 0) * 100))}%: {tm['target']}]"
                    )
                else:
                    tm_lines.append(f"{i}: {t}")
        else:
            tm_lines = [f"{i}: {t}" for i, t in enumerate(segments)]
    else:
        tm_lines = [f"{i}: {t}" for i, t in enumerate(segments)]
    prompt = (
        f"Je bent taaleditor bij Taalcentrum-VU. Controleer onderstaande doelsegmenten "
        f"(doeltaal {target_lang or 'onbekend'}) uit project '{project_name}' (domein: {domain}) "
        f"uitsluitend op deze stijlregels:\n"
        + "\n".join(f"- {r}" for r in llm_rules)
        + tm_instruction
        + "\n\nSegmenten:\n"
        + "\n".join(tm_lines)
        + '\n\nHardelijke terminologie-eis: gebruik uitsluitend goedgekeurde termen uit de termbase/MT-glossary; verzin nooit zelf terminologie of synoniemen. Ontbreekt een goedgekeurde term, laat de terminologie dan ongewijzigd en meld het alleen in reason. '
        '\n\nAntwoord alleen met JSON: {"corrections":[{"index":<getal>,"original":"...","corrected":"...","reason":"..."}]}. '
        "Neem alleen segmenten op die daadwerkelijk tegen de stijlregels ingaan of waar een "
        "TM-referentie een betere, passende formulering geeft; pas verder niets aan "
        "en vertaal niets opnieuw."
    )
    try:
        resp = await mistralai_chat_complete(
            params=mllm_models.ChatCompletionRequest(
                model="mistral-small-latest",
                messages=[{"role": "user", "content": prompt}],
                temperature=0,
                response_format={"type": "json_object"},
            ),
        )
        choices = getattr(resp, "choices", None)
        msg = choices[0].message if choices else None
        txt = getattr(msg, "content", None) or str(resp)
        data = json.loads(txt) if isinstance(txt, str) else txt
        raw = data.get("corrections") if isinstance(data, dict) else []
        out: list[dict] = []
        for c in raw or []:
            try:
                idx = int(c.get("index"))
                if 0 <= idx < len(segments):
                    corrected = str(c.get("corrected") or "").strip()
                    if corrected and corrected != segments[idx]:
                        out.append({
                            "index": idx,
                            "original": segments[idx],
                            "corrected": corrected,
                            "reason": str(c.get("reason") or "stijlregel"),
                        })
            except Exception:
                continue
        return out
    except Exception:
        return []


def _norm_for_tm(text: str) -> str:
    """Normalisatie voor TM-vergelijking: tags eruit, whitespace plat."""
    t = _unescape(text or "")
    t = re.sub(r"\{[a-z0-9]+>|<[a-z0-9]+\}", " ", t)
    t = re.sub(r"<[^>]+>|\{[^}]*\}", " ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip().lower()


# ---------------------------------------------------------------------------
# Scherpe harde checks (Else, 16-12-2026): onvertaalde segmenten, tag-/
# placeholder-integriteit en zichtbare HTML-codes in de doeltekst.
# ---------------------------------------------------------------------------

TAG_TOKEN_RE = re.compile(
    r"</?[a-zA-Z][^<>]{0,60}>|\{[0-9]+/?[0-9]*\}|\{[0-9]+>|</?[0-9]+>"
)
HTML_ENTITY_VISIBLE_RE = re.compile(
    r"&amp;(?:lt|gt|amp|nbsp|quot|apos|#\d+);", re.IGNORECASE
)


def _tag_tokens(text: str) -> list[str]:
    """Genormaliseerde tag-/placeholder-tokens (multiset-vergelijkbaar)."""
    toks: list[str] = []
    for t in TAG_TOKEN_RE.findall(text or ""):
        t = re.sub(r'\s+[a-zA-Z:]+="[^"]*"', "", t)
        t = re.sub(r"\d+", "N", t)
        toks.append(t)
    return sorted(toks)


def _plain_for_compare(text: str) -> str:
    """Alleen letters/cijfers, tags/markup en witruimte eruit, voor de
    bron-doel-vergelijking (detectie onvertaalde segmenten)."""
    t = _unescape(text or "")
    t = TAG_TOKEN_RE.sub(" ", t)
    return re.sub(r"[^0-9A-Za-z\u00C0-\u024F]+", "", t).lower()


async def _qa_tm_lookup(
    phrase: ToolCallClient,
    project_uid: str,
    job_uid: str,
    sources: list[str],
    target_lang: str,
) -> dict[int, dict]:
    """Zoekt per bronsegment de beste TM-match via de job-TM's.

    Retourneert {index: {"score": float, "target": str, "source_tm": str,
    "tm": naam}}. Fouten per segment worden stil genegeerd (lookup is
    advisory)."""
    hits: dict[int, dict] = {}
    if not sources or not target_lang:
        return hits
    for i, seg in enumerate(sources):
        if not seg or not seg.strip():
            continue
        try:
            r = _unwrap(await phrase.call_tool(
                tool_name="tms_read_api",
                arguments={
                    "method": "POST",
                    "path": (
                        f"/api2/v1/projects/{project_uid}/jobs/{job_uid}"
                        "/transMemories/searchSegment"
                    ),
                    "query_params": {},
                    "body": {
                        "segment": seg,
                        "targetLangs": [target_lang],
                        "scoreThreshold": 0.7,
                        "maxSegments": 1,
                    },
                },
            ))
            results = r.get("searchResults") if isinstance(r, dict) else []
            best = None
            for res in results or []:
                score = float(res.get("score") or 0)
                if not best or score > best.get("score", 0):
                    trans = (res.get("translations") or [{}])[0]
                    best = {
                        "score": score,
                        "target": (trans.get("text") or "").strip(),
                        "source_tm": ((res.get("source") or {}).get("text") or "").strip(),
                        "tm": ((res.get("transMemory") or {}).get("name") or ""),
                    }
            if best and best["target"]:
                hits[i] = best
        except Exception:
            continue
    return hits


@workflows.activity(name="qa-check-job", start_to_close_timeout=timedelta(minutes=20))
async def qa_check_job(
    payload: dict,
    info: dict,
    phrase: ToolCallClient = Depends(phrase_connector),
) -> dict:
    """Bilingual file downloaden (via connector), fixes, upload (via connector).
    Per bevinding wordt vastgelegd: brontekst, oorspronkelijke voorvertaling,
    gewijzigde voorvertaling na kwaliteitscontrole en toelichting."""
    import httpx

    project_uid = info["project"]["uid"]
    completed = [
        p
        for p in (payload.get("jobParts") or [])
        if str(p.get("status") or "").startswith("COMPLETED") and int(p.get("workflowLevel") or 1) == 1
    ]
    results: list[dict] = []
    terms = info.get("preferredTerms", [])
    domain = info.get("domain") or ""
    rules = domain_rules_for(
        domain,
        info.get("sub_domain"),
        info.get("client"),
        info.get("content_group_name"),
    )
    rules_label = (
        domain or info.get("sub_domain") or info.get("client")
        or info.get("content_group_name") or "onbekend domein"
    )
    domain_regex = rules.get("regex") or []
    base_llm_rules = list(rules.get("llm") or [])

    # Stijlgids-secties voor dit domein (vast in de code, zie STYLE_GUIDE_*).
    guide_sections = style_sections_for(domain, info.get("sub_domain") or "")
    for label, text in guide_sections:
        base_llm_rules.append(f"{label}: {text}")
    # Algemene kwaliteitsregels gelden ALTIJD, ook zonder domein-secties of
    # contentgroep, zodat terminologie, toon en interpunctie altijd gecheckt
    # worden.
    base_llm_rules.append(f"algemeen: {STYLE_GUIDE_GENERAL}")
    base_llm_rules.append(
        "algemene kwaliteit: check of de gebruikte terminologie correct is "
        "en consistent door de hele tekst, of de tone of voice past bij het "
        "domein en de doelgroep, of de interpunctie correct is volgens de "
        "conventies van de doeltaal (bijv. Brits Engels: enkele aanhalingstekens "
        "voor citaten, geen spatie rond streepjes, komma's alleen waar "
        "grammaticaal nodig) en of formuleringen natuurlijk en idiomatisch "
        "zijn. Corrigeer alleen duidelijke fouten; twijfelgevallen laat je "
        "ongewijzigd en vermeld je als bevinding."
    )
    # Terminologie (Else, 8-12-2026): ALLEEN goedgekeurde termen uit
    # termbase/MT-glossary implementeren, nooit zelf verzinnen.
    if terms:
        base_llm_rules.append(
            "goedgekeurde terminologie (termbase/MT-glossary): "
            + "; ".join(str(t) for t in terms[:120])
        )
    base_llm_rules.append(
        "terminologie-regels (streng): implementeer uitsluitend goedgekeurde "
        "termen uit de termbase of MT-glossary (en alleen als referentie "
        "TM-matches). Verzin NOOIT zelf terminologie of synoniemen en vervang "
        "geen gebruikte term door een eigen keuze. Is er geen goedgekeurde "
        "term voor een begrip, laat de terminologie van de voorvertaling dan "
        "ongewijzigd en vermeld het uitsluitend als bevinding (reason)."
    )
    base_llm_rules.append(
        "scherpe algemene eisen (Else, 16-12-2026): er mag geen brontaal-tekst "
        "onvertaald in de doeltekst achterblijven; het register is consistent "
        "in de hele tekst (geen wisselende formele/informele formuleringen of "
        "samentrekkingen zoals we'll vs. we will); dezelfde bronterm krijgt "
        "altijd dezelfde vertaling; voeg geen onderwerpen of entiteiten toe "
        "die niet in de bron staan; interpunctie, aanhalingstekens en "
        "spelling volgen strikt de conventies van de doeltaal."
    )

    for part in completed:
        part_uid = part.get("uid")
        part_id = part_uid.get("uid") if isinstance(part_uid, dict) else part_uid
        target_lang = part.get("targetLang", "")
        # Engelse doelen: British English + geen Oxford comma via de LLM-check;
        # de deterministische en-GB-woorden worden al in apply_fixes gedaan.
        llm_rules = list(base_llm_rules)
        if _is_english(target_lang):
            llm_rules.append(f"Engels: {STYLE_GUIDE_ENGLISH}")
        try:
            # Downloadroute: POST /jobs/bilingualFile (de per-job GET bestaat niet /
            # geeft 404). De response bevat een resource-link (JWT-URL) die anoniem
            # via httpx opgehaald kan worden; read_resource/open_url werken niet.
            resp = _unwrap(await phrase.call_tool(
                tool_name="tms_write_api",
                arguments={
                    "method": "POST",
                    "path": f"/api2/v1/projects/{project_uid}/jobs/bilingualFile",
                    "query_params": {"format": "MXLF"},
                    "body": {"jobs": [{"uid": part_id}]},
                },
            ))
            xml = _extract_text(resp)
            if not xml:
                url = _extract_url(resp)
                if url:
                    async with httpx.AsyncClient(timeout=120) as http:
                        r = await http.get(url)
                        r.raise_for_status()
                        xml = r.text
            if not xml:
                results.append({"part": part_id, "error": "geen bilingual-inhoud via connector"})
                continue

            part_reasons: list[str] = []
            # Per trans-unit: brontekst vastleggen + fixes op het target,
            # zodat het rapport brontekst, voorvertaling en gewijzigde
            # voorvertaling per segment kan tonen.
            unit_rows: list[dict] = []

            def _fix_unit(m):
                unit = m.group(0)
                src_m = re.search(
                    r"<seg-source>(.*?)</seg-source>", unit, flags=re.S
                )
                src_txt = ""
                if src_m:
                    src_txt = _unescape(
                        re.sub(r"<[^>]+>", " ", src_m.group(1))
                    ).strip()

                src_lang = str(part.get("sourceLang") or "").lower()
                tgt_lang_pfx = str(target_lang or "").lower()[:2]

                def _fix_target(m2):
                    raw_target = m2.group(1)
                    original = _unescape(raw_target)
                    hard_reasons: list[str] = []
                    # Scherpe harde checks (Else, 16-12-2026): geen
                    # onvertaalde segmenten, tags exact overgenomen, geen
                    # zichtbare HTML-codes in de doeltekst.
                    src_plain = _plain_for_compare(
                        src_m.group(1) if src_m else ""
                    )
                    tgt_plain = _plain_for_compare(raw_target)
                    if src_plain and not tgt_plain:
                        hard_reasons.append(
                            "onvertaald segment: doel is leeg terwijl de bron "
                            "tekst bevat; controleer of de voorvertaling dit "
                            "segment heeft overgeslagen"
                        )
                    elif (
                        src_plain
                        and tgt_plain == src_plain
                        and tgt_lang_pfx
                        and not src_lang.startswith(tgt_lang_pfx)
                        and len(tgt_plain) >= 4
                        and re.search(r"[A-Za-z]", tgt_plain)
                    ):
                        hard_reasons.append(
                            "onvertaald segment: doel is (vrijwel) identiek "
                            "aan de brontekst"
                        )
                    if HTML_ENTITY_VISIBLE_RE.search(raw_target):
                        hard_reasons.append(
                            "opmaak: zichtbare HTML-code/entiteit in de doeltekst"
                        )
                    if _tag_tokens(
                        src_m.group(1) if src_m else ""
                    ) != _tag_tokens(raw_target):
                        hard_reasons.append(
                            "tagfout: tags/placeholders in bron en doel "
                            "wijken af; controleer handmatig"
                        )
                    fixed, reasons = apply_fixes(
                        original, terms, target_lang, domain_regex
                    )
                    reasons = hard_reasons + reasons
                    unit_rows.append({
                        "source": src_txt,
                        "original": original,
                        "corrected": fixed if reasons else original,
                        "reasons": list(reasons),
                    })
                    if reasons:
                        part_reasons.extend(reasons)
                        return "<target>" + _escape(fixed) + "</target>"
                    return m2.group(0)

                return re.sub(
                    r"<target>(.*?)</target>", _fix_target, unit, flags=re.S
                )

            new_xml = re.sub(
                r"<trans-unit\b.*?</trans-unit>", _fix_unit, xml, flags=re.S
            )
            holder = {"xml": new_xml}

            # Vertaalgeheugen-consistentie: zoek per bronsegment de beste
            # TM-match (alleen als het project TM's gekoppeld heeft). De
            # TM-match is een REFERENTIE: sommige segmenten bevatten
            # belangrijke terminologie en een match hoeft niet in de
            # context te passen. Bij >=95% en afwijkende vertaling wordt
            # een bevinding toegevoegd (geen automatische correctie); de
            # LLM-check krijgt de matches als context zodat terminologie
            # en formulering daarop afgestemd worden.
            tm_hits: dict[int, dict] = {}
            if info.get("hasTm") and unit_rows:
                try:
                    tm_hits = await _qa_tm_lookup(
                        phrase, project_uid, part_id,
                        [r["source"] for r in unit_rows], target_lang,
                    )
                except Exception:
                    tm_hits = {}
            for i, row in enumerate(unit_rows):
                hit = tm_hits.get(i)
                if not hit:
                    continue
                row["tm"] = hit
                if (hit.get("score") or 0) >= 0.95 and hit.get("target"):
                    if _norm_for_tm(hit["target"]) != _norm_for_tm(row["corrected"]):
                        reason = (
                            "consistentie vertaalgeheugen: eerdere vertaling "
                            f"'{hit['target'][:70]}' (score "
                            f"{int(round((hit.get('score') or 0) * 100))}%, "
                            f"TM {hit.get('tm') or 'onbekend'}) wijkt af; "
                            "controleer of terminologie past in de context"
                        )
                        row["reasons"].append(reason)
                        part_reasons.append(reason)

            # Stijlcheck via LLM (domeinregels + stijlgids), per batch van
            # max 80 segmenten. Correcties worden per segment vastgelegd.
            if llm_rules and unit_rows:
                unescaped = [r["corrected"] for r in unit_rows]
                corrections: dict[int, dict] = {}
                for start in range(0, len(unescaped), 80):
                    batch = unescaped[start : start + 80]
                    batch_tm = [tm_hits.get(start + k) for k in range(len(batch))]
                    corr = await qa_style_llm_check(
                        batch, rules_label, target_lang, info["project"]["name"], llm_rules,
                        tm_refs=batch_tm,
                    )
                    for c in corr:
                        corrections[start + c["index"]] = c
                if corrections:
                    for i, c in sorted(corrections.items()):
                        if i < len(unit_rows):
                            unit_rows[i]["corrected"] = c["corrected"]
                            unit_rows[i]["reasons"].append(
                                f"stijl {rules_label}: {c['reason']}"
                            )
                            part_reasons.append(
                                f"stijl {rules_label}: {c['reason']}"
                            )

                    counter = {"i": 0}

                    def _rebuild_target(m):
                        i = counter["i"]
                        counter["i"] += 1
                        row = unit_rows[i] if i < len(unit_rows) else None
                        if row and row["reasons"]:
                            return "<target>" + _escape(row["corrected"]) + "</target>"
                        return m.group(0)

                    holder["xml"] = re.sub(
                        r"<target>(.*?)</target>", _rebuild_target, holder["xml"], flags=re.S
                    )

            # Detectie (Else, 8-12-2026): lege voorvertaling. Als alle
            # target-segmenten leeg zijn, was er niets te controleren; dat
            # expliciet melden i.p.v. een "schoon" rapport zonder uitleg.
            if unit_rows and not any((r.get("original") or "").strip() for r in unit_rows):
                reason = (
                    "voorvertaling leeg: alle target-segmenten zijn leeg; "
                    "controleer of de PLAI/MT-voorvertaling voor deze job "
                    "daadwerkelijk is uitgevoerd"
                )
                results.append({
                    "part": part_id, "targetLang": target_lang,
                    "rows": [], "reasons": [reason], "uploaded": False,
                    "clean": True, "empty_pretranslation": True,
                })
                continue

            changed_rows = [r for r in unit_rows if r["reasons"]]
            if not part_reasons:
                results.append({
                    "part": part_id, "targetLang": target_lang,
                    "rows": [], "reasons": [], "uploaded": False, "clean": True,
                })
                continue

            # Upload via out-of-band file-handle flow van de Phrase-connector.
            up = _unwrap(await phrase.call_tool(
                tool_name="request_upload_url",
                arguments={
                    "filename": "corrected.mxlf",
                    "content_type": "application/xml",
                },
            ))
            upload_url = _extract_url(up) or (up.get("upload_url") if isinstance(up, dict) else None)
            file_handle = None
            if isinstance(up, dict):
                file_handle = up.get("file_handle") or up.get("fileHandle")
            if not upload_url:
                results.append({"part": part_id, "error": "geen upload-url van connector", "reasons": part_reasons})
                continue
            async with httpx.AsyncClient(timeout=120) as http:
                r = await http.put(upload_url, content=holder["xml"].encode("utf-8"))
                if r.status_code not in (200, 201):
                    results.append({"part": part_id, "error": f"upload bytes {r.status_code}", "reasons": part_reasons})
                    continue
                if not file_handle:
                    try:
                        file_handle = r.json().get("file_handle")
                    except Exception:
                        file_handle = None

            ur = _unwrap(await phrase.call_tool(
                tool_name="tms_write_api",
                arguments={
                    "method": "POST",
                    "path": "/api2/v3/bilingualFiles",
                    "query_params": {
                        "saveToTransMemory": "Confirmed",
                        "setCompleted": "false",
                    },
                    "file_handle": file_handle,
                },
            ))
            ok = isinstance(ur, dict) and ur.get("error") is None
            # v3 is async: wacht kort op de import zodat we een echte fout
            # (errorCode) kunnen zien in plaats van stil succes.
            if ok and isinstance(ur, dict) and ur.get("asyncRequest"):
                try:
                    ar = ur["asyncRequest"].get("id")
                    if ar:
                        wr = _unwrap(await phrase.call_tool(
                            tool_name="tms_wait_async",
                            arguments={"async_request_id": int(ar)},
                        ))
                        if isinstance(wr, dict):
                            resp_env = wr.get("asyncResponse") or {}
                            if resp_env.get("errorCode"):
                                ok = False
                                ur = dict(ur, error=resp_env.get("errorDesc") or resp_env.get("errorCode"))
                except Exception:
                    pass
            results.append({
                "part": part_id,
                "targetLang": target_lang,
                "rows": changed_rows,
                "reasons": part_reasons,
                "uploaded": ok,
                "response": str(ur)[:300],
            })
        except Exception as exc:
            results.append({"part": part_id, "error": str(exc)})

    return {"project": info["project"], "results": results}


@workflows.activity(name="qa-build-xlsx")
async def qa_build_xlsx(report: dict) -> str:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Wijzigingen"
    project = report.get("project", {}).get("name", "")
    ws.append([
        "Project", "Job part", "Doeltaal", "Segment",
        "Brontekst", "Voorvertaling (na PLAI/MT)",
        "Gewijzigde voorvertaling na kwaliteitscontrole",
        "Toelichting", "Teruggeschreven",
    ])
    for row in report["results"]:
        part_rows = row.get("rows") or []
        uploaded = "ja" if row.get("uploaded") else "nee"
        if not part_rows:
            note = "; ".join(row.get("reasons", [])) or row.get("error", "")
            ws.append([
                project, row.get("part"), row.get("targetLang", ""), "-",
                "", "", "", note, uploaded,
            ])
            continue
        for i, r in enumerate(part_rows, start=1):
            ws.append([
                project, row.get("part"), row.get("targetLang", ""), i,
                r.get("source", ""), r.get("original", ""),
                r.get("corrected", ""),
                "; ".join(r.get("reasons", [])), uploaded,
            ])
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(project or "project"))[:60]
    filename = f"QA_voorvertaling_{safe_name}.xlsx"
    wb.save(filename)
    return filename


@workflows.activity(name="qa-upload-sharepoint")
async def qa_upload_sharepoint(
    filename: str,
    sp: ToolCallClient = Depends(sharepoint_connector),
) -> str:
    with open(filename, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode()
    resp = await sp.call_tool(
        tool_name="create_binary_file",
        arguments={
            "drive_id": SHAREPOINT_DRIVE_ID,
            "folder_id": SHAREPOINT_FOLDER_ID,
            "filename": filename,
            "base64_content": b64,
        },
    )
    url = _extract_url(resp) or ""
    if not url:
        m = re.search(r"https://\S+", str(resp))
        if m:
            url = m.group(0).rstrip(").,")
    return url


@workflows.activity(name="qa-notify-teams")
async def qa_notify_teams(
    report: dict,
    teams: ToolCallClient = Depends(teams_connector),
) -> str:
    p = report["project"]["name"]
    owner = report.get("owner") or {}
    owner_name = (owner.get("display_name") or "").strip()
    owner_email = (owner.get("email") or "").strip()
    results = report.get("results", [])
    fixed = [r for r in results if r.get("uploaded")]
    clean = [r for r in results if r.get("clean")]
    # Samenvatting per categorie (top 3 + "e.a."); het volledige rapport per
    # segment staat achter de Excel-link (Else, 2-12-2026: geen volledige
    # bevindingenlijst meer in het kanaalbericht, alleen link + samenvatting).
    cats: dict[str, int] = {}
    for r in results:
        for reason in r.get("reasons", []):
            cat = reason.split(":", 1)[0].strip() or reason
            cats[cat] = cats.get(cat, 0) + 1
    top = sorted(cats.items(), key=lambda kv: -kv[1])
    if top:
        cat_line = ", ".join(f"{c2} ({n}x)" for c2, n in top[:3])
        if len(top) > 3:
            cat_line += " e.a."
        reasons = cat_line
    else:
        reasons = "geen"
    excel = report.get("excel") or {}
    excel_line = (
        f"\n- Excel-rapport (directe link): {excel.get('url')}"
        if excel.get("url")
        else "\n- Excel-overzicht: SharePoint > Vertalen intern > Phrase > Mistral QA voorvertaling."
    )
    content = (
        f"Kwaliteitscheck direct na voorvertaling uitgevoerd voor **{p}**."
        f"\n- Jobs gecontroleerd: {len(results)}"
        f"\n- Jobs met correcties (teruggeschreven naar Phrase): {len(fixed)}"
        f"\n- Jobs zonder bevindingen: {len(clean)}"
        f"\n- Samenvatting correcties: {reasons}"
        + excel_line
    )
    # Geen @owner-mention meer (Else, 4-12-2026): mentions geven de job
    # owners persoonlijke meldingen. Het bericht gaat uitsluitend naar het
    # kanaal "Phrase updates", zonder tag van de owner.
    args = {
        "team_id": TEAMS_TEAM_ID,
        "channel_id": TEAMS_CHANNEL_ID,
        "subject": f"Kwaliteitscheck na voorvertaling: {p}",
        "content": content,
    }
    resp = await teams.call_tool(
        tool_name="post_channel_message",
        arguments=args,
    )
    return str(resp)


@workflows.workflow.define(
    name="phrase-qa-voorvertaling",
    workflow_display_name="Kwaliteitscheck na voorvertaling",
    workflow_description=(
        "Kwaliteitscheck direct na elke Phrase-voorvertaling: langlopende "
        "poller (webhook-log via Phrase-API, ~60 sec), draait on behalf of de "
        "triggerende gebruiker, volledig via MCP-connectors (Phrase, "
        "SharePoint, Teams); contentgroep + termbase, alle talen, 0 AIU's; "
        "domein-afhankelijke stijlgids; kanaalmelding zonder owner-tag (geen persoonlijke meldingen, Else 4-12-2026). "
        "Check draait alleen in projecten die voorvertaald worden met Phrase "
        "Language AI of een MT-profiel van een klant (bijv. Thieme); binnen "
        "die projecten gelden zonder contentgroep/termbase de algemene regels "
        "(terminologie-consistentie, tone of voice, interpunctie)."
    ),
    on_behalf_of=True,
)
@uses_connectors(phrase_connector, teams_connector, sharepoint_connector)
class PhraseQaVoorvertalingWorkflow:
    @workflows.workflow.entrypoint
    async def run(
        self,
        jobParts: Any = None,
        metadata: Any = None,
        event: Any = None,
        timestamp: Any = None,
        eventUid: Any = None,
        processed: Any = None,
    ) -> str:
        # Phrase-webhook v2 stuurt de event-body als raw JSON; de keys mapten
        # direct op deze parameters. Handmatige/poll-aanroepen kunnen ook
        # {"event": {...}} of de losse keys sturen.
        if isinstance(event, dict) and not jobParts:
            payload = await qa_filter_event(event)
        else:
            payload = await qa_filter_event(
                {
                    "jobParts": jobParts,
                    "metadata": metadata,
                    "event": event,
                    "timestamp": timestamp,
                    "eventUid": eventUid,
                }
            )
        # Lege input = gelevering van de Phrase-webhook naar de execute-API
        # (de body wordt daar gestript). Doe dan een korte catch-up-poll zodat
        # het event zelf binnen enkele seconden wordt opgepikt.
        if (
            not payload.get("jobParts")
            and not payload.get("event")
            and not payload.get("poll")
            and not payload.get("poll_loop")
        ):
            payload = {"poll": True, "lookback_minutes": 3}
        if payload.get("poll_loop"):
            if processed is not None:
                payload = dict(payload, processed=processed)
            return await self._poll_loop(payload)
        if payload.get("poll"):
            lookback = int(payload.get("lookback_minutes") or 8)
            candidates = await qa_poll_events(lookback)
            if not candidates:
                return "poll: geen nieuwe COMPLETED-voorvertalingen"
            state = await qa_load_state()
            done_events = set(state.get("processedEvents") or [])
            done_parts = set(state.get("processedParts") or [])
            summaries: list[str] = []
            changed = False
            for cand in candidates:
                ev = cand.get("eventUid")
                if ev and ev in done_events:
                    continue
                pl = cand["payload"]
                parts = [p for p in pl.get("jobParts", []) if p.get("uid") not in done_parts]
                if not parts:
                    continue
                pl = dict(pl, jobParts=parts)
                if ev:
                    done_events.add(ev)
                for p in parts:
                    done_parts.add(p.get("uid"))
                changed = True
                # Markeer direct als verwerkt en sla op VÓÓR de verwerking,
                # zodat een parallelle run (webhook + poll-loop) niet
                # dezelfde job dubbel verwerkt.
                state["processedEvents"] = sorted(done_events)
                state["processedParts"] = sorted(done_parts)
                await qa_save_state(state)
                try:
                    summaries.append(await self._process_one(pl))
                except Exception as exc:
                    summaries.append(f"fout bij verwerken: {exc}")
            if not changed:
                return "poll: niets nieuws te verwerken"
            return "poll: " + " | ".join(summaries)
        # Directe webhook-levering: pas dezelfde dedup-state toe als de
        # poll-pad. Zonder deze check verwerkt de poll-loop dezelfde
        # COMPLETED-job kort na de webhook-run nog een keer, wat tot
        # dubbele Teams-meldingen leidde (2727, 1-12: 2x per job).
        if payload.get("jobParts"):
            rel = [
                p for p in payload["jobParts"]
                if str(p.get("status") or "").startswith("COMPLETED")
                and int(p.get("workflowLevel") or 1) == 1
            ]
            if rel:
                state = await qa_load_state()
                done_parts = set(state.get("processedParts") or [])
                parts = [p for p in rel if p.get("uid") not in done_parts]
                if not parts:
                    return "genegeerd: job-parts al verwerkt (dedup)"
                for p in parts:
                    done_parts.add(p.get("uid"))
                state["processedParts"] = sorted(done_parts)
                await qa_save_state(state)
                payload = dict(payload, jobParts=parts)
        return await self._process_one(payload)

    async def _poll_loop(self, payload: dict) -> str:
        """Langlopende near-realtime poller: elke interval de nieuwste
        JOB_STATUS_CHANGED-leveringen ophalen en direct verwerken.
        Draait onder de triggerende gebruiker (OBO). Continue-as-new houdt
        de execution oneindig draaiend zonder history-limiet."""
        lookback = int(payload.get("lookback_minutes") or 3)
        first_lookback = int(payload.get("first_lookback_minutes") or 0) or lookback
        interval = int(payload.get("interval_seconds") or 60)
        max_iterations = int(payload.get("max_iterations") or 40)
        iterations = 0
        counter = 0
        # In-memory dedup (3-12-2026): de SharePoint-state bleek onbetrouwbaar
        # (item-id verouderd, bestand leeg/unleesbaar), waardoor dezelfde
        # events elke iteratie opnieuw werden verwerkt en dubbele
        # kanaalberichten ontstonden. Verwerkte event- en part-uids blijven
        # nu in het geheugen van deze execution-keten en reizen mee via
        # continue-as-new. De SharePoint-state is nog alleen best-effort,
        # voor dedup tegenover directe webhook-runs; lees- en schrijffouten
        # mogen de verwerking nooit blokkeren.
        mem_done: set = set(payload.get("processed") or [])
        while True:
            candidates = []
            try:
                candidates = await qa_poll_events(
                    first_lookback if iterations == 0 else lookback
                )
            except Exception:
                candidates = []
            if candidates:
                state = {"processedEvents": [], "processedParts": []}
                try:
                    state = await qa_load_state()
                except Exception:
                    state = {"processedEvents": [], "processedParts": []}
                done_events = set(state.get("processedEvents") or [])
                done_parts = set(state.get("processedParts") or [])
                for m in mem_done:
                    if not isinstance(m, str):
                        continue
                    if m.startswith("ev:"):
                        done_events.add(m[3:])
                    elif m.startswith("pt:"):
                        done_parts.add(m[3:])
                for cand in candidates:
                    ev = cand.get("eventUid")
                    if ev and (ev in done_events or f"ev:{ev}" in mem_done):
                        continue
                    pl = cand["payload"]
                    parts = [
                        p for p in pl.get("jobParts", [])
                        if p.get("uid") not in done_parts
                        and f"pt:{p.get('uid')}" not in mem_done
                    ]
                    if not parts:
                        continue
                    pl = dict(pl, jobParts=parts)
                    if ev:
                        done_events.add(ev)
                        mem_done.add(f"ev:{ev}")
                    for p in parts:
                        done_parts.add(p.get("uid"))
                        mem_done.add(f"pt:{p.get('uid')}")
                    # houd de lijsten begrensd
                    if len(done_events) > 2000:
                        done_events = set(sorted(done_events)[-1000:])
                    if len(done_parts) > 4000:
                        done_parts = set(sorted(done_parts)[-2000:])
                    if len(mem_done) > 3000:
                        mem_done = set(sorted(mem_done)[-1500:])
                    # Markeer direct als verwerkt VÓÓR de verwerking.
                    # SharePoint-opslag is best-effort: een fout mag de
                    # verwerking niet blokkeren (dedup blijft via mem_done).
                    state["processedEvents"] = sorted(done_events)
                    state["processedParts"] = sorted(done_parts)
                    try:
                        await qa_save_state(state)
                    except Exception:
                        pass
                    counter += 1
                    try:
                        await self._process_one(pl)
                    except Exception:
                        pass
            iterations += 1
            if (
                workflows.workflow.should_continue_as_new()
                or iterations >= max_iterations
            ):
                workflows.workflow.continue_as_new(
                    PollerState(
                        event=dict(payload, poll_loop=True),
                        processed=sorted(mem_done),
                    )
                )
                return f"poll-loop: {counter} events verwerkt in {iterations} iteraties; continue-as-new"
            await qa_sleep(interval)

    async def _process_one(self, payload: dict) -> str:
        if not is_relevant_event(payload):
            return "genegeerd: geen COMPLETED-voorvertaling"
        info = await qa_fetch_project_info(payload)
        if not info.get("check"):
            return f"genegeerd: {info.get('reason')}"
        report = await qa_check_job(payload, info)
        report["owner"] = info.get("owner") or {}
        project_uid = info["project"]["uid"]
        # Projectbuffer (Else, 2-12-2026): de resultaten per afgeronde job
        # worden bewaard in de poller-state (SharePoint), zodat het slotbericht
        # als alle voorvertaalde jobs klaar zijn het HELE project omvat:
        # één Excel met alle jobs en één kanaalbericht met @owner-tag.
        state = await qa_load_state()
        prj_reports = state.setdefault("projectReports", {}) or {}
        buf = prj_reports.get(project_uid) or {"results": []}
        buf["results"] = list(buf.get("results") or []) + list(report.get("results") or [])
        n_rows = sum(len(r.get("rows") or []) for r in buf["results"])
        if n_rows > 5000:
            buf["results"] = buf["results"][-100:]
        if not info.get("allPtDone", True):
            prj_reports[project_uid] = buf
            state["projectReports"] = prj_reports
            await qa_save_state(state)
            return (
                "correcties teruggeschreven; geen melding: nog niet alle "
                "voorvertaalde jobs in het project zijn afgerond"
            )
        # Slotbericht: alle gebufferde job-resultaten van dit project
        # samenvoegen tot één projectrapport.
        report = dict(report, results=buf["results"])
        prj_reports.pop(project_uid, None)
        state["projectReports"] = prj_reports
        await qa_save_state(state)
        filename = await qa_build_xlsx(report)
        excel_url = await qa_upload_sharepoint(filename)
        report["excel"] = {"filename": filename, "url": excel_url}
        # Geen persoonlijke owner-DM of -mention meer (Else, 4-12-2026): alleen
        # de kanaalmelding in "Phrase updates", zonder owner-tag.
        channel = await qa_notify_teams(report)
        return str(channel)
