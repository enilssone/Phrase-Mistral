"""Koppelt een bestand (base64) als reference aan een Phrase-project via multipart upload."""

import json

import mistralai.workflows as workflows

PHRASE_BASE = "https://cloud.memsource.com/web/api2/v2/projects"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@workflows.activity(name="phrase-ref-upload")
async def phrase_ref_upload(payload: dict) -> dict:
    import base64
    import os

    import httpx

    project_uid = payload["project_uid"]
    filename = payload["filename"]
    file_b64 = payload["file_b64"]
    note = payload.get("note", "")

    data = base64.b64decode(file_b64)
    json_part = {"note": note} if note else {}
    tokens = [
        t
        for t in (
            os.environ.get("PHRASE_API_TOKEN", ""),
            os.environ.get("PHRASE_TOKEN_ALT", ""),
        )
        if t
    ]
    last = {"ok": False, "error": "no Phrase token available"}
    async with httpx.AsyncClient(timeout=120) as http:
        for i, token in enumerate(tokens):
            try:
                r = await http.post(
                    f"{PHRASE_BASE}/{project_uid}/references",
                    headers={"Authorization": f"ApiToken {token}"},
                    files={"file": (filename, data, XLSX_MIME)},
                    data={"json": json.dumps(json_part)} if json_part else None,
                )
            except Exception as exc:
                last = {"ok": False, "error": f"request failed: {exc}", "token_index": i}
                continue
            if r.status_code in (200, 201):
                return {
                    "ok": True,
                    "status": r.status_code,
                    "response": r.text[:2000],
                    "token_index": i,
                }
            last = {
                "ok": False,
                "status": r.status_code,
                "response": r.text[:1000],
                "token_index": i,
            }
            if r.status_code != 401:
                break
    return last


@workflows.workflow.define(
    name="phrase-reference-upload",
    workflow_display_name="Phrase reference upload",
    workflow_description="Koppelt een base64-gecodeerd bestand als reference aan een Phrase-project (directe multipart API).",
)
class PhraseReferenceUploadWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, project_uid: str, filename: str, file_b64: str, note: str) -> str:
        result = await phrase_ref_upload(
            {
                "project_uid": project_uid,
                "filename": filename,
                "file_b64": file_b64,
                "note": note,
            }
        )
        return json.dumps(result, ensure_ascii=False)
