

"""Koppelt een rapportbestand uit SharePoint als reference aan een Phrase-project.

Route: sharepoint_mcp connector (read_binary_file) voor de bestandsbytes,
phrase_9311 connector (request_upload_url + tms_write_api) voor de upload,
httpx voor de anonieme PUT naar de JWT-upload-URL.
"""

import base64
import json
from typing import Any

import mistralai.workflows as workflows
from mistralai.workflows import Depends
from mistralai.workflows.plugins.mistralai.connectors import (
    ToolCallClient,
    connector,
    uses_connectors,
)

phrase_connector = connector('phrase_9311', run_as='auto')
sharepoint_connector = connector('sharepoint_mcp', run_as='auto')

XLSX_MIME = (
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
)


def _unwrap(resp: Any) -> Any:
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
    elif isinstance(value, str) and value.startswith('http'):
        return value
    return None


async def _call(phrase: ToolCallClient, tool: str, arguments: dict) -> Any:
    return _unwrap(await phrase.call_tool(tool_name=tool, arguments=arguments))


@workflows.activity(name='phrase-ref-upload')
async def phrase_ref_upload(
    project_uid: str,
    filename: str,
    note: str,
    sp_drive_id: str,
    sp_item_id: str,
    phrase: ToolCallClient = Depends(phrase_connector),
    sharepoint: ToolCallClient = Depends(sharepoint_connector),
) -> dict:
    import httpx

    # 1. Bestandsbytes uit SharePoint
    sf = await _call(
        sharepoint,
        'read_binary_file',
        {'drive_id': sp_drive_id, 'item_id': sp_item_id},
    )
    data = None
    raw: Any = sf
    if isinstance(raw, dict):
        raw = raw.get('content')
    if isinstance(raw, list):
        parts = []
        for p in raw:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and isinstance(p.get('text'), str):
                parts.append(p['text'])
        raw = "".join(parts)
    if isinstance(raw, str) and len(raw) > 100 and not raw.lstrip().startswith('{'):
        data = base64.b64decode(raw)
    if data is None:
        link = _extract_url(sf)
        if not link:
            return {'ok': False, 'error': f'geen bestandsinhoud van SharePoint: {str(sf)[:200]}'}
        async with httpx.AsyncClient(timeout=300) as http:
            r = await http.get(link)
            if r.status_code != 200:
                return {'ok': False, 'error': f'SharePoint-download HTTP {r.status_code}'}
            data = r.content
    if not data:
        return {'ok': False, 'error': 'SharePoint-bestand is leeg'}

    # 2. Upload-URL en PUT
    up = await _call(
        phrase,
        'request_upload_url',
        {'filename': filename, 'content_type': XLSX_MIME},
    )
    upload_url = None
    if isinstance(up, dict):
        upload_url = up.get('upload_url')
    upload_url = upload_url or _extract_url(up)
    if not upload_url:
        return {'ok': False, 'error': f'geen upload-url: {str(up)[:200]}'}

    file_handle = None
    async with httpx.AsyncClient(timeout=300) as http:
        r = await http.put(
            upload_url,
            content=data,
            headers={'Content-Type': XLSX_MIME},
        )
        if r.status_code not in (200, 201):
            return {
                'ok': False,
                'error': f'upload bytes HTTP {r.status_code}: {r.text[:200]}',
            }
        try:
            file_handle = r.json().get('file_handle')
        except Exception:
            file_handle = None
    if not file_handle:
        return {'ok': False, 'error': 'geen file_handle van upload'}

    # 3. Reference koppelen
    ur = await _call(
        phrase,
        'tms_write_api',
        {
            'method': 'POST',
            'path': f'/api2/v2/projects/{project_uid}/references',
            'file_handle': file_handle,
            'body': {'note': note},
        },
    )
    return {
        'ok': not (isinstance(ur, dict) and ur.get('error')),
        'bytes': len(data),
        'response': str(ur)[:400],
    }


@workflows.workflow.define(
    name='phrase-reference-upload',
    workflow_display_name='Phrase reference upload',
    workflow_description='Koppelt een SharePoint-bestand als reference aan een Phrase-project.',
    on_behalf_of=True,
)
@uses_connectors(phrase_connector, sharepoint_connector)
class PhraseReferenceUploadWorkflow:
    @workflows.workflow.entrypoint
    async def run(
        self,
        project_uid: str,
        filename: str,
        note: str,
        sp_drive_id: str,
        sp_item_id: str,
    ) -> str:
        result = await phrase_ref_upload(
            project_uid, filename, note, sp_drive_id, sp_item_id
        )
        return json.dumps(result, ensure_ascii=False)
