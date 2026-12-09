"""Nieuwe Phrase-job met gecorrigeerde vertaling (Taalcentrum-VU).

Gebruik: 2026/2753 Duurzaamheidsstrategie (NWO-I), maar generiek bruikbaar.
Werkt volledig via de phrase_9311 MCP-connector (geen losse API-token) en
httpx voor de anonieme JWT-download/-upload-URL's (de worker heeft
internettoegang; de Vibe-sandbox heeft dat niet).

Modus "copy" (aanbevolen): nieuwe job vanuit de BILINGUAL MXLF van de
bronjob. De MXLF van de bronjob wordt gedownload, alle targets worden
gevuld met de laatste vertaling plus correcties, en dat bestand wordt als
NIEUWE job geïmporteerd. Dit garandeert identieke segmentering,
segment-ids, tags en bevestigingsstatus: geen verschoven of anders
afgebroken segmenten. Een her-import van de DOCX (modus "run") geeft
een andere segmentering en is onbetrouwbaar als de bronjob handmatig
gesplitste of samengevoegde segmenten bevat.

Modus "run" (origineel): DOCX her-importeren en targets via
bilingual-upload vullen.

Modus "inspect": bilingual van een job downloaden en structuur tonen.
"""

import json
import re
from datetime import timedelta
from typing import Any

import mistralai.workflows as workflows
from mistralai.workflows import Depends
from mistralai.workflows.plugins.mistralai.connectors import (
    ToolCallClient,
    connector,
    uses_connectors,
)

phrase_connector = connector('phrase_9311', run_as='auto')

DOCX_MIME = (
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
)

MXLF_MIME = 'application/mxliff'


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _unwrap(resp: Any) -> Any:
    """ToolCallClient-responses netjes uitpakken naar JSON-data."""
    if isinstance(resp, dict):
        if 'content' in resp and isinstance(resp['content'], list):
            parts = []
            for item in resp['content']:
                if isinstance(item, dict) and item.get('text'):
                    try:
                        parts.append(json.loads(item['text']))
                    except Exception:
                        parts.append(item['text'])
                elif isinstance(item, dict):
                    parts.append(item.get('json', item))
            if len(parts) == 1:
                return parts[0]
            if parts:
                return parts
        return resp
    return resp


def _extract_url(value: Any) -> str | None:
    """Zoekt een downloadbare URL in een tool-respons (resource link)."""
    if isinstance(value, dict):
        for key in ('resource_link', 'url', 'download_url', 'web_url', 'uri'):
            v = value.get(key)
            if isinstance(v, str) and v.startswith('http'):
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
    elif isinstance(value, str) and value.startswith('http') and ' ' not in value:
        return value
    return None


def _url_scan(value: Any) -> str | None:
    """URL uit willekeurige tekst halen (bijv. 'File ready ...: https://...')."""
    if isinstance(value, str):
        m = re.search(r'https://[^\s"\'<>]+', value)
        if m:
            return m.group(0).rstrip(').,')
        return None
    if isinstance(value, dict):
        for v in value.values():
            found = _url_scan(v)
            if found:
                return found
    elif isinstance(value, list):
        for v in value:
            found = _url_scan(v)
            if found:
                return found
    return None


def _extract_text(value: Any) -> str | None:
    """Zoekt downloadbare inhoud in een tool-respons."""
    if isinstance(value, dict):
        if isinstance(value.get('text'), str):
            return value['text']
        if isinstance(value.get('content'), str):
            return value['content']
        for v in value.values():
            found = _extract_text(v)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _extract_text(item)
            if found:
                return found
    elif isinstance(value, str) and len(value) > 100 and '<mrk' in value:
        return value
    return None


def _unescape(t: str) -> str:
    return t.replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')


def _escape(t: str) -> str:
    return t.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


async def _phrase(phrase: ToolCallClient, tool: str, arguments: dict) -> Any:
    return _unwrap(await phrase.call_tool(tool_name=tool, arguments=arguments))


async def _read_segments(
    phrase: ToolCallClient, project_uid: str, job_uid: str
) -> dict[int, dict]:
    """Alle segmenten lezen; per index de hoogste workflow-level versie."""
    best: dict[int, dict] = {}
    begin = 0
    for _ in range(60):
        resp = await _phrase(
            phrase,
            'tms_read_api',
            {
                'method': 'GET',
                'path': f'/api2/v1/projects/{project_uid}/jobs/{job_uid}/segments',
                'query_params': {'beginIndex': begin, 'endIndex': begin + 50},
            },
        )
        segs: list = []
        if isinstance(resp, dict):
            segs = resp.get('segments') or []
        elif isinstance(resp, list):
            segs = resp
        if not segs:
            break
        max_idx = -1
        for s in segs:
            if not isinstance(s, dict):
                continue
            try:
                idx = int(str(s.get('id', '')).rsplit(':', 1)[-1])
            except Exception:
                continue
            if idx > max_idx:
                max_idx = idx
            lvl = int(s.get('workflowLevel') or 0)
            cur = best.get(idx)
            if cur is None or lvl > cur['lvl']:
                best[idx] = {
                    'lvl': lvl,
                    'translation': s.get('translation') or '',
                    'source': s.get('source') or '',
                    'confirmed': bool(s.get('confirmed')),
                }
        if max_idx < begin:
            break
        begin += 50
    return best


# ---------------------------------------------------------------------------
# Activities
# ---------------------------------------------------------------------------


@workflows.activity(name='nj-sleep', start_to_close_timeout=timedelta(minutes=5))
async def nj_sleep(seconds: int) -> None:
    import asyncio

    await asyncio.sleep(min(seconds, 240))


@workflows.activity(
    name='nj-fetch-targets', start_to_close_timeout=timedelta(minutes=10)
)
async def nj_fetch_targets(
    project_uid: str,
    job_uid: str,
    corrections: Any = None,
    phrase: ToolCallClient = Depends(phrase_connector),
) -> dict:
    """Laatste vertaling per segmentindex + correcties uit de input."""
    segs = await _read_segments(phrase, project_uid, job_uid)
    targets = {str(k): v['translation'] for k, v in segs.items()}
    corrected: list[int] = []
    for c in corrections or []:
        if not isinstance(c, dict):
            continue
        try:
            idx = int(c.get('index'))
        except Exception:
            continue
        tgt = c.get('target') or ''
        if not str(idx) in targets and not tgt:
            continue
        targets[str(idx)] = tgt
        corrected.append(idx)
    return {
        'targets': targets,
        'corrected': sorted(set(corrected)),
        'count': len(targets),
    }


@workflows.activity(name='nj-job-info', start_to_close_timeout=timedelta(minutes=2))
async def nj_job_info(
    project_uid: str, job_uid: str, phrase: ToolCallClient = Depends(phrase_connector)
) -> dict:
    """Metadata van een job (filename, talen) zonder bestandsdownload."""
    job = await _phrase(
        phrase,
        'tms_read_api',
        {
            'method': 'GET',
            'path': f'/api2/v1/projects/{project_uid}/jobs/{job_uid}',
        },
    )
    if not isinstance(job, dict) or not job.get('uid'):
        return {'error': f'job niet gevonden: {str(job)[:200]}'}
    return {
        'filename': job.get('filename') or 'source.docx',
        'target_lang': job.get('targetLang') or '',
        'source_lang': job.get('sourceLang') or '',
    }


@workflows.activity(
    name='nj-get-original', start_to_close_timeout=timedelta(minutes=5)
)
async def nj_get_original(
    project_uid: str, job_uid: str, phrase: ToolCallClient = Depends(phrase_connector)
) -> dict:
    """Originele bron-DOCX van de bronjob downloaden (JWT-URL is anoniem)."""
    import httpx

    job = await _phrase(
        phrase,
        'tms_read_api',
        {
            'method': 'GET',
            'path': f'/api2/v1/projects/{project_uid}/jobs/{job_uid}',
        },
    )
    if not isinstance(job, dict) or not job.get('uid'):
        return {'error': f'bronjob niet gevonden: {str(job)[:200]}'}
    filename = job.get('filename') or 'source.docx'
    target_lang = job.get('targetLang') or ''
    resp = None
    for tool in ('tms_read_api', 'tms_write_api'):
        try:
            resp = await _phrase(
                phrase,
                tool,
                {
                    'method': 'GET',
                    'path': f'/api2/v1/projects/{project_uid}/jobs/{job_uid}/original',
                },
            )
            if resp and not (isinstance(resp, dict) and resp.get('error')):
                break
        except Exception as exc:  # noqa: BLE001
            resp = {'exc': str(exc)}
    url = _extract_url(resp) or _url_scan(resp)
    data = None
    if url:
        async with httpx.AsyncClient(timeout=300, follow_redirects=True) as http:
            r = await http.get(url)
            r.raise_for_status()
            data = r.content
    if not data:
        return {'error': f'origineel bestand niet gedownload: {str(resp)[:300]}'}
    safe = re.sub(r'[^A-Za-z0-9._ -]+', '_', filename) or 'source.docx'
    path = '/tmp/' + safe
    with open(path, 'wb') as fh:
        fh.write(data)
    return {
        'path': path,
        'filename': filename,
        'target_lang': target_lang,
        'size': len(data),
    }


def _find_job_uid(value: Any) -> str | None:
    """Zoekt een job-object-uid in een create-job-response (heuristic)."""
    if isinstance(value, dict):
        uid = value.get('uid')
        if (
            isinstance(uid, str)
            and len(uid) >= 10
            and ('filename' in value or 'targetLang' in value or 'status' in value)
        ):
            return uid
        for v in value.values():
            found = _find_job_uid(v)
            if found:
                return found
    elif isinstance(value, list):
        for v in value:
            found = _find_job_uid(v)
            if found:
                return found
    return None


@workflows.activity(
    name='nj-create-job', start_to_close_timeout=timedelta(minutes=10)
)
async def nj_create_job(
    project_uid: str,
    docx_path: str,
    filename: str,
    target_lang: str,
    source_job_uid: str,
    phrase: ToolCallClient = Depends(phrase_connector),
) -> dict:
    """Nieuwe job in hetzelfde project van exact het originele DOCX (modus run)."""
    import httpx

    with open(docx_path, 'rb') as fh:
        data = fh.read()
    up = await _phrase(
        phrase,
        'request_upload_url',
        {'filename': filename, 'content_type': DOCX_MIME},
    )
    upload_url = None
    if isinstance(up, dict):
        upload_url = up.get('upload_url')
    upload_url = upload_url or _extract_url(up) or _url_scan(up)
    if not upload_url:
        return {'error': f'geen upload-url: {str(up)[:300]}'}
    file_handle = None
    async with httpx.AsyncClient(timeout=300) as http:
        r = await http.put(upload_url, content=data, headers={'Content-Type': DOCX_MIME})
        if r.status_code not in (200, 201):
            return {'error': f'upload bytes {r.status_code}: {r.text[:200]}'}
        try:
            file_handle = r.json().get('file_handle')
        except Exception:  # noqa: BLE001
            file_handle = None
    if not file_handle:
        return {'error': 'geen file_handle van upload'}
    header = json.dumps(
        {'targetLangs': [target_lang], 'useProjectFileImportSettings': True}
    )
    resp = await _phrase(
        phrase,
        'tms_write_api',
        {
            'method': 'POST',
            'path': f'/api2/v1/projects/{project_uid}/jobs',
            'headers': {'Memsource': header},
            'file_handle': file_handle,
        },
    )
    new_uid = _find_job_uid(resp)
    if not new_uid and isinstance(resp, dict) and isinstance(resp.get('asyncRequest'), dict):
        async_id = resp['asyncRequest'].get('id')
        if async_id:
            wr = await _phrase(
                phrase, 'tms_wait_async', {'async_request_id': int(async_id)}
            )
            new_uid = _find_job_uid(wr)
    if not new_uid:
        # Fallback: nieuwste job met hetzelfde bestand, exclusief de bronjob.
        jl = await _phrase(
            phrase,
            'tms_read_api',
            {
                'method': 'GET',
                'path': f'/api2/v1/projects/{project_uid}/jobs',
                'query_params': {'pageNumber': 0, 'pageSize': 50},
            },
        )
        jobs: list = []
        if isinstance(jl, dict):
            jobs = jl.get('content') or []
        base_name = filename.rsplit('.', 1)[0]
        cands = [
            j
            for j in jobs
            if isinstance(j, dict)
            and j.get('uid') != source_job_uid
            and (j.get('filename') or '').rsplit('.', 1)[0] == base_name
        ]
        if cands:
            cands.sort(key=lambda j: str(j.get('dateCreated') or ''))
            new_uid = cands[-1].get('uid')
    return {'uid': new_uid, 'raw': str(resp)[:300]}


@workflows.activity(
    name='nj-create-job-from-mxlf', start_to_close_timeout=timedelta(minutes=10)
)
async def nj_create_job_from_mxlf(
    project_uid: str,
    xml: str,
    filename: str,
    target_lang: str,
    phrase: ToolCallClient = Depends(phrase_connector),
) -> dict:
    """Nieuwe job aanmaken VANUIT een bilingual MXLF (modus copy).

    Dit garandeert identieke segmentering, segment-ids, tags en
    bevestigingsstatus als de bronjob: geen her-import van de DOCX,
    dus geen verschoven of anders afgebroken segmenten."""
    import httpx

    data = xml.encode('utf-8')
    up = await _phrase(
        phrase,
        'request_upload_url',
        {'filename': filename, 'content_type': MXLF_MIME},
    )
    upload_url = None
    if isinstance(up, dict):
        upload_url = up.get('upload_url')
    upload_url = upload_url or _extract_url(up) or _url_scan(up)
    if not upload_url:
        return {'error': f'geen upload-url: {str(up)[:300]}'}
    file_handle = None
    async with httpx.AsyncClient(timeout=300) as http:
        r = await http.put(upload_url, content=data, headers={'Content-Type': MXLF_MIME})
        if r.status_code not in (200, 201):
            return {'error': f'upload bytes {r.status_code}: {r.text[:200]}'}
        try:
            file_handle = r.json().get('file_handle')
        except Exception:  # noqa: BLE001
            file_handle = None
    if not file_handle:
        return {'error': 'geen file_handle van upload'}
    header = json.dumps({'targetLangs': [target_lang]})
    resp = await _phrase(
        phrase,
        'tms_write_api',
        {
            'method': 'POST',
            'path': f'/api2/v1/projects/{project_uid}/jobs',
            'headers': {'Memsource': header},
            'file_handle': file_handle,
        },
    )
    new_uid = _find_job_uid(resp)
    if not new_uid and isinstance(resp, dict) and isinstance(resp.get('asyncRequest'), dict):
        async_id = resp['asyncRequest'].get('id')
        if async_id:
            wr = await _phrase(
                phrase, 'tms_wait_async', {'async_request_id': int(async_id)}
            )
            new_uid = _find_job_uid(wr)
    return {'uid': new_uid, 'raw': str(resp)[:400]}


@workflows.activity(name='nj-job-status', start_to_close_timeout=timedelta(minutes=2))
async def nj_job_status(
    project_uid: str, job_uid: str, phrase: ToolCallClient = Depends(phrase_connector)
) -> dict:
    job = await _phrase(
        phrase,
        'tms_read_api',
        {'method': 'GET', 'path': f'/api2/v1/projects/{project_uid}/jobs/{job_uid}'},
    )
    if not isinstance(job, dict):
        return {'import': None, 'status': None, 'imported': False}
    imp = job.get('importStatus') or {}
    return {
        'import': imp.get('status'),
        'status': job.get('status'),
        'imported': bool(job.get('imported')),
    }


@workflows.activity(
    name='nj-download-bilingual', start_to_close_timeout=timedelta(minutes=5)
)
async def nj_download_bilingual(
    project_uid: str, job_uid: str, phrase: ToolCallClient = Depends(phrase_connector)
) -> str:
    """Bilingual MXLF van een job downloaden (JWT-URL is anoniem)."""
    import httpx

    resp = await _phrase(
        phrase,
        'tms_write_api',
        {
            'method': 'POST',
            'path': f'/api2/v1/projects/{project_uid}/jobs/bilingualFile',
            'query_params': {'format': 'MXLF'},
            'body': {'jobs': [{'uid': job_uid}]},
        },
    )
    xml = _extract_text(resp)
    if not xml:
        url = _extract_url(resp) or _url_scan(resp)
        if url:
            async with httpx.AsyncClient(timeout=300, follow_redirects=True) as http:
                r = await http.get(url)
                r.raise_for_status()
                xml = r.text
    return xml or ''


def _iter_outer_units(xml: str):
    """Genereert (start, end)-spans van OUTER trans-units.

    Phrase-MXLF bevat geneste trans-units binnen alt-trans (TM/MT-matches);
    alleen de outer units zijn de eigenlijke segmenten. Depth-telling over
    openings- en sluittags geeft de juiste spans."""
    depth = 0
    start = None
    for m in re.finditer(r'<trans-unit\b[^>]*>|</trans-unit>', xml):
        is_close = m.group(0).startswith('</')
        if not is_close:
            depth += 1
            if depth == 1:
                start = m.start()
        else:
            depth -= 1
            if depth == 0 and start is not None:
                yield (start, m.end())
                start = None


def _fill_unit(unit: str, t: str) -> str:
    """Outer target vervangen (vóór de eerste alt-trans) en confirmed zetten.

    In Phrase-MXLF staat de eigenlijke segmenttarget direct na <source>,
    vóór de alt-trans-blokken (MT/TM-matches)."""
    head = unit.split('<alt-trans', 1)[0]
    rest = unit[len(head):]
    if re.search(r'<target\b[^>]*/>', head):
        head = re.sub(r'<target\b[^>]*/>', '<target>' + t + '</target>', head, count=1)
    elif re.search(r'<target\b[^>]*>', head):
        head = re.sub(
            r'(<target\b[^>]*>).*?(</target>)',
            lambda mm: mm.group(1) + t + mm.group(2),
            head,
            count=1,
            flags=re.S,
        )
    elif '</seg-source>' in head:
        head = head.replace(
            '</seg-source>', '</seg-source><target>' + t + '</target>', 1
        )
    else:
        return unit
    new = head + rest
    open_tag = re.search(r'<trans-unit\b[^>]*>', new)
    if open_tag:
        tag = open_tag.group(0)
        if 'm:confirmed' in tag:
            ntag = re.sub(r'm:confirmed="[^"]*"', 'm:confirmed="1"', tag)
        else:
            ntag = tag[:-1] + ' m:confirmed="1">'
        if ntag != tag:
            new = new[:open_tag.start()] + ntag + new[open_tag.end():]
    return new


@workflows.activity(
    name='nj-apply-targets', start_to_close_timeout=timedelta(minutes=5)
)
async def nj_apply_targets(xml: str, targets: dict) -> dict:
    """Alle outer trans-unit targets vullen; tags/marks blijven intact.

    Outer ids in een Phrase-MXLF zijn plain segmentindexen (0..N); ids met
    een dubbele punt horen bij geneste alt-trans-matchunits en worden
    overgeslagen. Gevulde units krijgen m:confirmed="1"."""

    out = []
    pos = 0
    replaced = 0
    unit_count = 0
    for s, e in _iter_outer_units(xml):
        unit_count += 1
        unit = xml[s:e]
        idm = re.search(r'<trans-unit\b[^>]*?\bid="([^"]+)"', unit)
        idx = None
        if idm:
            try:
                idx = int(idm.group(1).rsplit(':', 1)[-1])
            except ValueError:
                idx = None
        tgt = targets.get(str(idx)) if idx is not None else None
        out.append(xml[pos:s])
        if tgt is None:
            out.append(unit)
        else:
            out.append(_fill_unit(unit, _escape(str(tgt))))
            replaced += 1
        pos = e
    out.append(xml[pos:])
    return {'xml': ''.join(out), 'replaced': replaced, 'units': unit_count}


@workflows.activity(
    name='nj-upload-bilingual', start_to_close_timeout=timedelta(minutes=15)
)
async def nj_upload_bilingual(
    xml: str,
    save_tm: bool = True,
    phrase: ToolCallClient = Depends(phrase_connector),
) -> dict:
    """Corrected MXLF uploaden (v3, async) met de bewezen route."""
    import httpx

    up = await _phrase(
        phrase,
        'request_upload_url',
        {'filename': 'corrected.mxlf', 'content_type': 'application/xml'},
    )
    upload_url = None
    if isinstance(up, dict):
        upload_url = up.get('upload_url')
    upload_url = upload_url or _extract_url(up) or _url_scan(up)
    if not upload_url:
        return {'ok': False, 'response': f'geen upload-url: {str(up)[:200]}'}
    file_handle = None
    async with httpx.AsyncClient(timeout=300) as http:
        r = await http.put(upload_url, content=xml.encode('utf-8'))
        if r.status_code not in (200, 201):
            return {'ok': False, 'response': f'upload bytes {r.status_code}'}
        try:
            file_handle = r.json().get('file_handle')
        except Exception:  # noqa: BLE001
            file_handle = None
    if not file_handle and isinstance(up, dict):
        file_handle = up.get('file_handle') or up.get('fileHandle')
    if not file_handle:
        return {'ok': False, 'response': 'geen file_handle van upload'}
    ur = await _phrase(
        phrase,
        'tms_write_api',
        {
            'method': 'POST',
            'path': '/api2/v3/bilingualFiles',
            'query_params': {
                'saveToTransMemory': ('Confirmed' if save_tm else 'None'),
                'setCompleted': 'false',
            },
            'file_handle': file_handle,
        },
    )
    ok = isinstance(ur, dict) and ur.get('error') is None
    if ok and isinstance(ur, dict) and isinstance(ur.get('asyncRequest'), dict):
        async_id = ur['asyncRequest'].get('id')
        if async_id:
            try:
                wr = await _phrase(
                    phrase, 'tms_wait_async', {'async_request_id': int(async_id)}
                )
                if isinstance(wr, dict):
                    env = wr.get('asyncResponse') or {}
                    if env.get('errorCode'):
                        ok = False
                        ur = dict(
                            ur, error=env.get('errorDesc') or env.get('errorCode')
                        )
            except Exception:  # noqa: BLE001
                pass
    return {'ok': ok, 'response': str(ur)[:300]}


@workflows.activity(name='nj-verify', start_to_close_timeout=timedelta(minutes=10))
async def nj_verify(
    project_uid: str,
    job_uid: str,
    targets: dict,
    corrected: Any = None,
    phrase: ToolCallClient = Depends(phrase_connector),
) -> dict:
    """Segmenten van de nieuwe job teruglezen en vergelijken."""
    segs = await _read_segments(phrase, project_uid, job_uid)
    mismatches: list[dict] = []
    for key, want in targets.items():
        try:
            idx = int(key)
        except Exception:
            continue
        got = segs.get(idx, {}).get('translation', '')
        if (got or '') != (want or ''):
            mismatches.append(
                {
                    'index': idx,
                    'expected': (want or '')[:80],
                    'got': (got or '')[:80],
                }
            )
    corrected = [int(i) for i in (corrected or [])]
    corrected_ok = sum(
        1
        for i in corrected
        if segs.get(i, {}).get('translation', '') == (targets.get(str(i)) or '')
    )
    return {
        'segments': len(segs),
        'expected': len(targets),
        'mismatch_count': len(mismatches),
        'mismatches': mismatches[:20],
        'corrected_total': len(corrected),
        'corrected_ok': corrected_ok,
    }


@workflows.activity(
    name='nj-scan-style', start_to_close_timeout=timedelta(minutes=10)
)
async def nj_scan_style(
    project_uid: str,
    new_job: str,
    src_job: str,
    phrase: ToolCallClient = Depends(phrase_connector),
) -> str:
    """Stijlscan (formeel, schrijwwijzer) + vergelijking nieuw t.o.v. bronjob."""
    segs_new = await _read_segments(phrase, project_uid, new_job)
    segs_src = await _read_segments(phrase, project_uid, src_job)
    diffs = []
    for k, v in segs_new.items():
        sv = segs_src.get(k)
        if sv is None or sv['translation'] != v['translation']:
            diffs.append(k)
    flags = []
    for k, v in segs_new.items():
        t = v['translation']
        hits = []
        if re.search(r'\b(you|your|yours)\b', t, flags=re.I):
            hits.append('you/your')
        if re.search(
            r"\b(don't|can't|won't|it's|we're|isn't|doesn't|didn't|let's|we've)\b",
            t,
            flags=re.I,
        ):
            hits.append('contractie')
        if re.search(r'\b(stuff|kind of|lots of)\b', t, flags=re.I):
            hits.append('spreektaal')
        if re.search(r'NWO-I\s+Office', t):
            hits.append('Office met hoofdletter')
        if hits:
            flags.append({'index': k, 'hits': hits, 'text': t[:140]})
    return json.dumps(
        {
            'segments_new': len(segs_new),
            'segments_src': len(segs_src),
            'diffs_vs_src': len(diffs),
            'diff_indices': sorted(diffs),
            'stijlflags': flags,
        },
        ensure_ascii=False,
    )


@workflows.activity(
    name='nj-inspect-bilingual', start_to_close_timeout=timedelta(minutes=5)
)
async def nj_inspect_bilingual(
    project_uid: str, job_uid: str, sample_ids: Any = None
) -> str:
    """Bilingual downloaden en outer-structuur inspecteren (ids, targets)."""
    xml = await nj_download_bilingual(project_uid, job_uid)
    if not xml or '<trans-unit' not in xml:
        return json.dumps({'error': 'geen bilingual', 'size': len(xml or '')})
    lvl = re.search(r'm:level="(\d+)"', xml)
    outer = list(_iter_outer_units(xml))
    ids = []
    for s, e in outer:
        m = re.search(r'<trans-unit\b[^>]*?\bid="([^"]+)"', xml[s:e])
        ids.append(m.group(1) if m else None)
    numeric = [i for i in ids if i is not None and i.isdigit()]
    dotted = [i for i in ids if i is not None and not i.isdigit()]
    samples = []
    for want in sample_ids or ['10', '257', '400']:
        for i, (s, e) in enumerate(outer):
            uid_ = ids[i]
            if uid_ is None:
                continue
            if uid_ == str(want) or uid_.rsplit(':', 1)[-1] == str(want):
                unit = xml[s:e]
                if '</alt-trans>' in unit:
                    tail = unit.rsplit('</alt-trans>', 1)[-1]
                else:
                    tail = unit
                tgt = re.search(r'<target\b[^>]*>(.*?)</target>', tail, flags=re.S)
                conf = re.search(r'm:confirmed="([^"]*)"', unit)
                head_part = unit.split('<alt-trans', 1)[0]
                srcm = re.search(r'<source>(.*?)</source>', head_part, flags=re.S)
                tgtm = re.search(r'<target\b[^>]*>(.*?)</target>', head_part, flags=re.S)
                samples.append(
                    {
                        'id': uid_,
                        'target': (tgt.group(1) if tgt else None),
                        'confirmed': (conf.group(1) if conf else None),
                        'alt_trans': unit.count('<alt-trans'),
                        'unit_len': len(unit),
                        'src': (srcm.group(1) if srcm else None),
                        'main_target': (tgtm.group(1) if tgtm else None),
                        'raw_head': unit[:2500],
                    }
                )
                break
    return json.dumps(
        {
            'size': len(xml),
            'm_level': (lvl.group(1) if lvl else None),
            'outer_count': len(outer),
            'first_id': (ids[0] if ids else None),
            'last_id': (ids[-1] if ids else None),
            'numeric_ids': len(numeric),
            'dotted_ids': len(dotted),
            'dotted_examples': dotted[:6],
            'counts': {
                'alt_trans': xml.count('<alt-trans'),
                'target': xml.count('<target'),
                'seg_source': xml.count('<seg-source'),
                'all_trans_unit_opens': len(re.findall(r'<trans-unit\b', xml)),
            },
            'head_xml': xml[:1000],
            'samples': samples,
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# Workflow
# ---------------------------------------------------------------------------


@workflows.workflow.define(
    name='phrase-new-job-corrections',
    workflow_display_name='Nieuwe Phrase-job met correcties',
    workflow_description=(
        'Modus copy (aanbevolen): nieuwe job vanuit de bilingual MXLF van de '
        'bronjob met alle targets gevuld (laatste vertaling + correcties); '
        'identieke segmentering, ids, tags en bevestigingsstatus. Modus run: '
        'her-import van de DOCX (verouderd). Modus inspect: structuur tonen. '
        'Draait via de phrase_9311-connector; httpx voor de anonieme JWT-URLs.'
    ),
    on_behalf_of=True,
)
@uses_connectors(phrase_connector)
class PhraseNewJobCorrectionsWorkflow:
    @workflows.workflow.entrypoint
    async def run(
        self,
        project_uid: str = '',
        job_uid: str = '',
        corrections: Any = None,
        filename_suffix: str = ' - review',
        mode: str = 'copy',
        sample_ids: Any = None,
    ) -> str:
        if mode == 'refill' and sample_ids:
            # Bestaande job opnieuw vullen: targets = hoogste level van de
            # bronjob (sample_ids[0]) + correcties; bilingual-upload in de
            # doeljob (job_uid). Zonder TM-schrijving (nog niet definitief).
            seg = await nj_fetch_targets(project_uid, str(sample_ids[0]), corrections or [])
            if not seg.get('count'):
                return 'geen segmenten gevonden in de bronjob'
            xml = await nj_download_bilingual(project_uid, job_uid)
            if not xml or '<trans-unit' not in xml:
                return 'geen bilingual gedownload van de doeljob'
            filled = await nj_apply_targets(xml, seg['targets'])
            if not filled.get('replaced'):
                return 'geen enkele target vervangen (inspect draaien)'
            up = await nj_upload_bilingual(filled['xml'], save_tm=False)
            if not up.get('ok'):
                return 'bilingual upload faelde: ' + str(up.get('response'))
            # Tweede upload op workflowlevel 2: level-2-segmenten die al
            # confirmed waren blokkeren doorkoppeling van level 1 naar 3.
            # Een bevestigde level-2-target koppelt door naar level 3.
            await nj_sleep(5)
            xml2 = re.sub(r'm:level="\\d+"', 'm:level="2"', filled['xml'], count=1)
            up2 = await nj_upload_bilingual(xml2, save_tm=False)
            if not up2.get('ok'):
                return 'bilingual upload (level 2) faelde: ' + str(up2.get('response'))
            await nj_sleep(10)
            ver = await nj_verify(
                project_uid, job_uid, seg['targets'], seg['corrected']
            )
            return json.dumps(
                {
                    'targets_replaced': filled.get('replaced'),
                    'mxlf_units': filled.get('units'),
                    'corrected_applied': len(seg['corrected']),
                    'upload_ok': up.get('ok'),
                    'verify': ver,
                },
                ensure_ascii=False,
            )
        if mode == 'scan' and sample_ids:
            return await nj_scan_style(project_uid, job_uid, str(sample_ids[0]))
        if mode in ('inspect', 'inspect-new'):
            return await nj_inspect_bilingual(
                project_uid, job_uid, sample_ids or ['10', '257', '400']
            )
        if mode == 'copy':
            # Nieuwe job vanuit de BILINGUAL MXLF van de bronjob:
            # identieke segmentering, ids en tags (geen index-verschuiving,
            # geen andere afbrekingen). Correcties worden in de MXLF-targets
            # gezet voor de import; na de import volgt verificatie, met een
            # vangnet-bilingual-upload in de nieuwe job indien nodig.
            seg = await nj_fetch_targets(project_uid, job_uid, corrections or [])
            if not seg.get('count'):
                return 'geen segmenten gevonden in de bronjob'
            info = await nj_job_info(project_uid, job_uid)
            if info.get('error'):
                return 'fout bij bronjob: ' + str(info['error'])
            fname = info['filename']
            if '.' in fname:
                base = fname.rsplit('.', 1)[0]
            else:
                base = fname
            new_name = f'{base}{filename_suffix}.mxliff'
            xml = await nj_download_bilingual(project_uid, job_uid)
            if not xml or '<trans-unit' not in xml:
                return 'geen bilingual gedownload van de bronjob'
            filled = await nj_apply_targets(xml, seg['targets'])
            if not filled.get('replaced'):
                return (
                    'geen enkele outer target vervangen in de MXLF; '
                    'id-formaat onverwacht (inspect-mode draaien)'
                )
            created = await nj_create_job_from_mxlf(
                project_uid, filled['xml'], new_name, info['target_lang']
            )
            new_uid = created.get('uid')
            if not new_uid:
                return 'job niet aangemaakt: ' + str(created)[:400]
            for _ in range(40):
                await nj_sleep(10)
                st = await nj_job_status(project_uid, new_uid)
                status = st.get('import') or st.get('status') or ''
                if status == 'ERROR':
                    return f'import van de nieuwe job faalde ({new_uid})'
                if status in ('OK',) or st.get('imported'):
                    break
            ver = await nj_verify(
                project_uid, new_uid, seg['targets'], seg['corrected']
            )
            fallback_used = False
            if ver.get('mismatch_count'):
                # Vangnet: bilingual-upload in de nieuwe job (ids zijn
                # identiek aan de bronjob, dus index-matching klopt hier).
                xml2 = await nj_download_bilingual(project_uid, new_uid)
                if xml2 and '<trans-unit' in xml2:
                    filled2 = await nj_apply_targets(xml2, seg['targets'])
                    up = await nj_upload_bilingual(filled2['xml'])
                    if up.get('ok'):
                        fallback_used = True
                        ver = await nj_verify(
                            project_uid, new_uid, seg['targets'], seg['corrected']
                        )
            return json.dumps(
                {
                    'new_job_uid': new_uid,
                    'new_job_filename': new_name,
                    'segments_total': seg['count'],
                    'corrected_applied': len(seg['corrected']),
                    'targets_replaced': filled.get('replaced'),
                    'mxlf_units': filled.get('units'),
                    'fallback_bilingual_upload': fallback_used,
                    'verify': ver,
                },
                ensure_ascii=False,
            )
        if not project_uid or not job_uid:
            return (
                'input vereist: project_uid en job_uid '
                '(corrections: lijst {index, target})'
            )
        seg = await nj_fetch_targets(project_uid, job_uid, corrections or [])
        if not seg.get('count'):
            return 'geen segmenten gevonden in de bronjob'
        orig = await nj_get_original(project_uid, job_uid)
        if orig.get('error'):
            return 'fout bij origineel bestand: ' + str(orig['error'])
        filename = orig['filename']
        if '.' in filename:
            base, ext = filename.rsplit('.', 1)
        else:
            base, ext = filename, 'docx'
        new_name = f'{base}{filename_suffix}.{ext}'
        created = await nj_create_job(
            project_uid, orig['path'], new_name, orig['target_lang'], job_uid
        )
        new_uid = created.get('uid')
        if not new_uid:
            return 'job niet aangemaakt: ' + str(created)[:400]
        status = ''
        for _ in range(40):
            await nj_sleep(10)
            st = await nj_job_status(project_uid, new_uid)
            status = st.get('import') or st.get('status') or ''
            if status == 'ERROR':
                return f'import van de nieuwe job faalde ({new_uid})'
            if status in ('OK',) or st.get('imported'):
                break
        xml = await nj_download_bilingual(project_uid, new_uid)
        if not xml or '<trans-unit' not in xml:
            return f'geen bilingual gedownload voor nieuwe job {new_uid}'
        new_xml = await nj_apply_targets(xml, seg['targets'])
        up = await nj_upload_bilingual(new_xml['xml'])
        if not up.get('ok'):
            return f'bilingual upload faalde voor job {new_uid}: {up.get("response")}'
        ver = await nj_verify(project_uid, new_uid, seg['targets'], seg['corrected'])
        summary = {
            'new_job_uid': new_uid,
            'new_job_filename': new_name,
            'segments_total': seg['count'],
            'corrected_applied': len(seg['corrected']),
            'verify': ver,
        }
        return json.dumps(summary, ensure_ascii=False)
