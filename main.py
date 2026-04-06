"""
============================================================
  OptiBoard License Server
  Serveur central de gestion des licences

  CE SERVEUR EST HEBERGE CHEZ VOUS (kasoft.net)
  Il gere: generation, validation, activation,
           revocation et suivi des licences clients.
============================================================
"""
import csv
import io
import logging
import sys
import hashlib
import hmac
import json
import base64
import time
from datetime import datetime, timedelta

from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, Depends, Header, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional, List
import uvicorn
from collections import defaultdict

from config import get_settings
from database import get_connection, init_database

# Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)

settings = get_settings()

app = FastAPI(
    title="OptiBoard License Server",
    description="Serveur de gestion des licences OptiBoard",
    version="2.0.0",
    docs_url="/docs"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*", "X-Admin-Key"],
)


# ============================================================
# Auth — Protection des routes d'administration
# ============================================================
def require_admin_key(request: Request, x_admin_key: Optional[str] = Header(None)):
    if not x_admin_key or x_admin_key != settings.ADMIN_API_KEY:
        raise HTTPException(
            status_code=401,
            detail="Cle admin invalide ou absente. Fournissez X-Admin-Key."
        )
    return x_admin_key


# ============================================================
# Rate Limiter — Protection de /api/license/validate
# ============================================================
_validate_hits: dict = defaultdict(list)
VALIDATE_RATE_LIMIT = 30
VALIDATE_RATE_WINDOW = 60


def check_validate_rate_limit(request: Request):
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    window_start = now - VALIDATE_RATE_WINDOW
    _validate_hits[ip] = [t for t in _validate_hits[ip] if t > window_start]
    if len(_validate_hits[ip]) >= VALIDATE_RATE_LIMIT:
        raise HTTPException(
            status_code=429,
            detail=f"Trop de requetes. Limite: {VALIDATE_RATE_LIMIT} appels/{VALIDATE_RATE_WINDOW}s"
        )
    _validate_hits[ip].append(now)


# ============================================================
# Schemas
# ============================================================
class CreateClientRequest(BaseModel):
    code: str
    name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    contact_name: Optional[str] = None
    notes: Optional[str] = None


class GenerateLicenseRequest(BaseModel):
    client_id: int
    plan: str = "standard"
    max_users: int = 5
    max_dwh: int = 1
    features: List[str] = ["dashboard", "ventes", "stocks", "recouvrement"]
    expiry_days: int = 365
    machine_id: Optional[str] = None
    deployment_mode: str = "on-premise"
    grace_period_days: int = 0
    max_activations: int = 1


class GenerateTrialRequest(BaseModel):
    client_id: int
    trial_days: int = 14
    max_users: int = 2
    features: List[str] = ["dashboard", "ventes"]
    machine_id: Optional[str] = None


class ValidateLicenseRequest(BaseModel):
    license_key: str
    machine_id: str
    app_version: Optional[str] = "1.0.0"
    hostname: Optional[str] = None


class FloatingHeartbeatRequest(BaseModel):
    license_key: str
    machine_id: str
    hostname: Optional[str] = None


class FloatingReleaseRequest(BaseModel):
    license_key: str
    machine_id: str


class DeactivateLicenseRequest(BaseModel):
    license_key: str
    machine_id: str


class UpdateLicenseStatusRequest(BaseModel):
    status: str


class RenewLicenseRequest(BaseModel):
    expiry_days: int = 365


class BulkOperationRequest(BaseModel):
    license_ids: List[int]
    action: str  # "renew", "suspend", "revoke", "activate"
    expiry_days: Optional[int] = 365


class TransferLicenseRequest(BaseModel):
    new_client_id: int


class WebhookCreateRequest(BaseModel):
    url: str
    events: List[str]
    secret: Optional[str] = None


class IPRuleRequest(BaseModel):
    ip_address: str
    rule_type: str  # "whitelist" ou "blacklist"
    reason: Optional[str] = None


# ============================================================
# Helpers
# ============================================================
def _generate_license_key(payload: dict) -> str:
    payload_json = json.dumps(payload, separators=(',', ':'))
    payload_b64 = base64.urlsafe_b64encode(payload_json.encode()).decode()
    signature = hmac.new(
        settings.LICENSE_SIGNING_SECRET.encode(),
        payload_b64.encode(),
        hashlib.sha256
    ).hexdigest()
    return f"{payload_b64}.{signature}"


def _verify_license_signature(license_key: str) -> bool:
    try:
        parts = license_key.split(".")
        if len(parts) != 2:
            return False
        payload_b64, provided_sig = parts
        expected_sig = hmac.new(
            settings.LICENSE_SIGNING_SECRET.encode(),
            payload_b64.encode(),
            hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(provided_sig, expected_sig)
    except Exception:
        return False


def _decode_payload(license_key: str) -> Optional[dict]:
    try:
        payload_b64 = license_key.split(".")[0]
        padding = 4 - len(payload_b64) % 4
        if padding != 4:
            payload_b64 += "=" * padding
        return json.loads(base64.urlsafe_b64decode(payload_b64).decode())
    except Exception:
        return None


LOG_RETENTION_DAYS = 3


def _log_validation(license_id, action, machine_id, ip_address, hostname, app_version, status, message):
    """Enregistre un log de validation et purge les logs de plus de LOG_RETENTION_DAYS jours"""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO LIC_Validation_Log
            (license_id, action, machine_id, ip_address, hostname, app_version, status, message)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (license_id, action, machine_id, ip_address, hostname, app_version, status, message))
        cursor.execute(
            "DELETE FROM LIC_Validation_Log WHERE date_action < DATEADD(day, ?, GETDATE())",
            (-LOG_RETENTION_DAYS,)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Error logging validation: {e}")


def _audit(action: str, entity_type: str, entity_id: Optional[int], details: str, ip: str = ""):
    """Enregistre une action admin dans le journal d'audit"""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO LIC_AuditLog (action, entity_type, entity_id, details, ip_address)
            VALUES (?, ?, ?, ?, ?)
        """, (action, entity_type, entity_id, details, ip))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Error writing audit log: {e}")


def _get_client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _check_ip_rules(ip: str) -> Optional[str]:
    """Retourne 'blacklist' si l'IP est bloquee, 'whitelist' si autorisee, None sinon"""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT rule_type FROM LIC_IPRules WHERE ip_address = ? AND actif = 1",
            (ip,)
        )
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else None
    except Exception:
        return None


async def _fire_webhook(event: str, payload: dict):
    """Envoie un webhook a toutes les URLs abonnees a cet evenement"""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT url, secret FROM LIC_Webhooks WHERE actif = 1 AND events LIKE ?",
            (f"%{event}%",)
        )
        hooks = cursor.fetchall()
        conn.close()
    except Exception:
        return

    body = json.dumps({"event": event, "timestamp": datetime.utcnow().isoformat(), "data": payload})
    async with httpx.AsyncClient(timeout=5) as client:
        for url, secret in hooks:
            headers = {"Content-Type": "application/json"}
            if secret:
                sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
                headers["X-Webhook-Signature"] = sig
            try:
                await client.post(url, content=body, headers=headers)
            except Exception as e:
                logger.warning(f"Webhook {url} failed: {e}")


def _expire_floating_sessions():
    """Libere les sessions flottantes inactives depuis plus de FLOATING_SESSION_TIMEOUT minutes"""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            DELETE FROM LIC_FloatingSessions
            WHERE last_heartbeat < DATEADD(minute, ?, GETDATE())
        """, (-settings.FLOATING_SESSION_TIMEOUT,))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Error expiring floating sessions: {e}")


# ============================================================
# ENDPOINTS: Gestion des Clients
# ============================================================
@app.get("/api/clients", dependencies=[Depends(require_admin_key)])
async def list_clients():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT c.*,
               (SELECT COUNT(*) FROM LIC_Licenses WHERE client_id = c.id AND actif = 1) as license_count
        FROM LIC_Clients c
        WHERE c.actif = 1
        ORDER BY c.name
    """)
    columns = [col[0] for col in cursor.description]
    clients = [dict(zip(columns, row)) for row in cursor.fetchall()]
    conn.close()
    return {"success": True, "data": clients}


@app.post("/api/clients", dependencies=[Depends(require_admin_key)])
async def create_client(req: CreateClientRequest, request: Request):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO LIC_Clients (code, name, email, phone, address, contact_name, notes)
            OUTPUT INSERTED.id
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (req.code, req.name, req.email, req.phone, req.address, req.contact_name, req.notes))
        client_id = cursor.fetchone()[0]
        conn.commit()
        _audit("create_client", "client", client_id, f"Client {req.name} ({req.code}) cree", _get_client_ip(request))
        return {"success": True, "client_id": client_id, "message": f"Client {req.name} cree"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()


@app.get("/api/clients/{client_id}", dependencies=[Depends(require_admin_key)])
async def get_client(client_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM LIC_Clients WHERE id = ?", (client_id,))
    columns = [col[0] for col in cursor.description]
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Client non trouve")

    client = dict(zip(columns, row))

    cursor.execute("""
        SELECT id, [plan], max_users, max_dwh, features, machine_id,
               expiry_date, status, activated_at, last_check, check_count,
               hostname, ip_address, app_version, date_creation,
               is_trial, grace_period_days, max_activations
        FROM LIC_Licenses
        WHERE client_id = ? AND actif = 1
        ORDER BY date_creation DESC
    """, (client_id,))
    lic_columns = [col[0] for col in cursor.description]
    licenses = [dict(zip(lic_columns, r)) for r in cursor.fetchall()]
    conn.close()

    client["licenses"] = licenses
    return {"success": True, "data": client}


@app.delete("/api/clients/{client_id}", dependencies=[Depends(require_admin_key)])
async def delete_client(client_id: int, request: Request):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE LIC_Clients SET actif = 0 WHERE id = ?", (client_id,))
    cursor.execute("UPDATE LIC_Licenses SET actif = 0, status = 'revoked' WHERE client_id = ?", (client_id,))
    conn.commit()
    conn.close()
    _audit("delete_client", "client", client_id, "Client desactive et licences revoquees", _get_client_ip(request))
    return {"success": True, "message": "Client desactive et licences revoquees"}


# ============================================================
# ENDPOINTS: Generation et Gestion des Licences
# ============================================================
@app.post("/api/licenses/generate", dependencies=[Depends(require_admin_key)])
async def generate_license(req: GenerateLicenseRequest, request: Request, background_tasks: BackgroundTasks):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM LIC_Clients WHERE id = ? AND actif = 1", (req.client_id,))
    client_row = cursor.fetchone()
    if not client_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Client non trouve")

    columns = [col[0] for col in cursor.description]
    client = dict(zip(columns, client_row))

    expiry_date = datetime.now() + timedelta(days=req.expiry_days)
    effective_machine_id = "*" if req.deployment_mode == "saas" else (req.machine_id or "*")

    payload = {
        "org": client["name"],
        "mid": effective_machine_id,
        "plan": req.plan,
        "max_u": req.max_users,
        "max_d": req.max_dwh,
        "feat": req.features,
        "exp": expiry_date.strftime("%Y-%m-%d"),
        "iat": int(time.time()),
        "mode": req.deployment_mode,
        "trial": False,
    }
    license_key = _generate_license_key(payload)

    try:
        cursor.execute("""
            INSERT INTO LIC_Licenses
            (license_key, client_id, [plan], max_users, max_dwh, features, machine_id,
             expiry_date, status, deployment_mode, grace_period_days, max_activations, is_trial)
            OUTPUT INSERTED.id
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'valid', ?, ?, ?, 0)
        """, (
            license_key, req.client_id, req.plan, req.max_users, req.max_dwh,
            json.dumps(req.features), effective_machine_id,
            expiry_date.strftime("%Y-%m-%d %H:%M:%S"), req.deployment_mode,
            req.grace_period_days, req.max_activations
        ))
        license_id = cursor.fetchone()[0]
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=str(e))

    _log_validation(license_id, "generate", req.machine_id, None, None, None, "valid",
                    f"Licence generee pour {client['name']}")
    _audit("generate_license", "license", license_id,
           f"Licence {req.plan} generee pour {client['name']}", _get_client_ip(request))
    conn.close()

    mode_label = "SaaS" if req.deployment_mode == "saas" else "On-Premise"
    background_tasks.add_task(_fire_webhook, "license.generated", {
        "license_id": license_id, "client": client["name"], "plan": req.plan,
        "expiry_date": expiry_date.strftime("%Y-%m-%d")
    })
    return {
        "success": True,
        "license_id": license_id,
        "license_key": license_key,
        "client": client["name"],
        "plan": req.plan,
        "deployment_mode": req.deployment_mode,
        "expiry_date": expiry_date.strftime("%Y-%m-%d"),
        "message": f"Licence {mode_label} generee pour {client['name']} - Expire le {expiry_date.strftime('%d/%m/%Y')}"
    }


@app.post("/api/licenses/trial", dependencies=[Depends(require_admin_key)])
async def generate_trial(req: GenerateTrialRequest, request: Request, background_tasks: BackgroundTasks):
    """Genere une licence d'essai limitee"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM LIC_Clients WHERE id = ? AND actif = 1", (req.client_id,))
    client_row = cursor.fetchone()
    if not client_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Client non trouve")

    columns = [col[0] for col in cursor.description]
    client = dict(zip(columns, client_row))

    # Verifier qu'il n'y a pas deja un trial actif pour ce client
    cursor.execute("""
        SELECT COUNT(*) FROM LIC_Licenses
        WHERE client_id = ? AND is_trial = 1 AND status = 'valid' AND actif = 1
    """, (req.client_id,))
    if cursor.fetchone()[0] > 0:
        conn.close()
        raise HTTPException(status_code=400, detail="Ce client a deja un essai actif")

    expiry_date = datetime.now() + timedelta(days=req.trial_days)
    effective_machine_id = req.machine_id or "*"

    payload = {
        "org": client["name"],
        "mid": effective_machine_id,
        "plan": "trial",
        "max_u": req.max_users,
        "max_d": 1,
        "feat": req.features,
        "exp": expiry_date.strftime("%Y-%m-%d"),
        "iat": int(time.time()),
        "mode": "on-premise",
        "trial": True,
    }
    license_key = _generate_license_key(payload)

    try:
        cursor.execute("""
            INSERT INTO LIC_Licenses
            (license_key, client_id, [plan], max_users, max_dwh, features, machine_id,
             expiry_date, status, deployment_mode, grace_period_days, max_activations, is_trial)
            OUTPUT INSERTED.id
            VALUES (?, ?, 'trial', ?, 1, ?, ?, ?, 'valid', 'on-premise', 0, 1, 1)
        """, (
            license_key, req.client_id, req.max_users,
            json.dumps(req.features), effective_machine_id,
            expiry_date.strftime("%Y-%m-%d %H:%M:%S")
        ))
        license_id = cursor.fetchone()[0]
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=str(e))

    _log_validation(license_id, "generate_trial", req.machine_id, None, None, None, "valid",
                    f"Trial {req.trial_days}j genere pour {client['name']}")
    _audit("generate_trial", "license", license_id,
           f"Trial {req.trial_days}j pour {client['name']}", _get_client_ip(request))
    conn.close()

    background_tasks.add_task(_fire_webhook, "license.trial_generated", {
        "license_id": license_id, "client": client["name"], "trial_days": req.trial_days,
        "expiry_date": expiry_date.strftime("%Y-%m-%d")
    })
    return {
        "success": True,
        "license_id": license_id,
        "license_key": license_key,
        "client": client["name"],
        "plan": "trial",
        "trial_days": req.trial_days,
        "expiry_date": expiry_date.strftime("%Y-%m-%d"),
        "message": f"Licence d'essai {req.trial_days}j generee pour {client['name']}"
    }


@app.get("/api/licenses", dependencies=[Depends(require_admin_key)])
async def list_licenses():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT l.id, l.[plan], l.max_users, l.max_dwh, l.features,
               l.machine_id, l.expiry_date, l.status, l.activated_at,
               l.last_check, l.check_count, l.hostname, l.ip_address,
               l.app_version, l.date_creation, l.deployment_mode,
               l.is_trial, l.grace_period_days, l.max_activations,
               c.code as client_code, c.name as client_name, c.email as client_email
        FROM LIC_Licenses l
        JOIN LIC_Clients c ON l.client_id = c.id
        WHERE l.actif = 1
        ORDER BY l.date_creation DESC
    """)
    columns = [col[0] for col in cursor.description]
    licenses = [dict(zip(columns, row)) for row in cursor.fetchall()]
    conn.close()
    return {"success": True, "data": licenses}


@app.get("/api/licenses/{license_id}", dependencies=[Depends(require_admin_key)])
async def get_license(license_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT l.*, c.code as client_code, c.name as client_name, c.email as client_email
        FROM LIC_Licenses l
        JOIN LIC_Clients c ON l.client_id = c.id
        WHERE l.id = ? AND l.actif = 1
    """, (license_id,))
    columns = [col[0] for col in cursor.description]
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Licence non trouvee")

    license_data = dict(zip(columns, row))

    cursor.execute("""
        SELECT TOP 20 * FROM LIC_Validation_Log
        WHERE license_id = ?
        ORDER BY date_action DESC
    """, (license_id,))
    log_cols = [col[0] for col in cursor.description]
    logs = [dict(zip(log_cols, r)) for r in cursor.fetchall()]

    # Activations
    cursor.execute("""
        SELECT * FROM LIC_Activations WHERE license_id = ? AND actif = 1
        ORDER BY last_seen DESC
    """, (license_id,))
    act_cols = [col[0] for col in cursor.description]
    activations = [dict(zip(act_cols, r)) for r in cursor.fetchall()]

    conn.close()
    license_data["logs"] = logs
    license_data["activations"] = activations
    return {"success": True, "data": license_data}


@app.put("/api/licenses/{license_id}/status", dependencies=[Depends(require_admin_key)])
async def update_license_status(license_id: int, req: UpdateLicenseStatusRequest,
                                request: Request, background_tasks: BackgroundTasks):
    valid_statuses = ["valid", "suspended", "revoked"]
    if req.status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Statut invalide. Valides: {valid_statuses}")

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE LIC_Licenses
        SET status = ?, date_modification = GETDATE()
        WHERE id = ? AND actif = 1
    """, (req.status, license_id))
    conn.commit()

    _log_validation(license_id, f"status_{req.status}", None, None, None, None, req.status,
                    f"Statut change a {req.status}")
    _audit("update_status", "license", license_id, f"Statut -> {req.status}", _get_client_ip(request))
    conn.close()

    background_tasks.add_task(_fire_webhook, f"license.{req.status}", {"license_id": license_id, "status": req.status})

    status_messages = {
        "valid": "Licence activee",
        "suspended": "Licence suspendue",
        "revoked": "Licence revoquee definitivement"
    }
    return {"success": True, "message": status_messages[req.status]}


@app.put("/api/licenses/{license_id}/renew", dependencies=[Depends(require_admin_key)])
async def renew_license(license_id: int, req: RenewLicenseRequest,
                        request: Request, background_tasks: BackgroundTasks):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM LIC_Licenses WHERE id = ? AND actif = 1", (license_id,))
    columns = [col[0] for col in cursor.description]
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Licence non trouvee")

    old_license = dict(zip(columns, row))
    old_payload = _decode_payload(old_license["license_key"])
    if not old_payload:
        conn.close()
        raise HTTPException(status_code=500, detail="Erreur decodage licence existante")

    new_expiry = datetime.now() + timedelta(days=req.expiry_days)
    old_payload["exp"] = new_expiry.strftime("%Y-%m-%d")
    old_payload["iat"] = int(time.time())
    new_key = _generate_license_key(old_payload)

    cursor.execute("""
        UPDATE LIC_Licenses
        SET license_key = ?, expiry_date = ?, status = 'valid', date_modification = GETDATE()
        WHERE id = ?
    """, (new_key, new_expiry.strftime("%Y-%m-%d %H:%M:%S"), license_id))
    conn.commit()

    _log_validation(license_id, "renew", None, None, None, None, "valid",
                    f"Renouvelee jusqu'au {new_expiry.strftime('%d/%m/%Y')}")
    _audit("renew_license", "license", license_id,
           f"Renouvelee {req.expiry_days}j -> {new_expiry.strftime('%Y-%m-%d')}", _get_client_ip(request))
    conn.close()

    background_tasks.add_task(_fire_webhook, "license.renewed", {
        "license_id": license_id, "new_expiry": new_expiry.strftime("%Y-%m-%d")
    })
    return {
        "success": True,
        "new_license_key": new_key,
        "expiry_date": new_expiry.strftime("%Y-%m-%d"),
        "message": f"Licence renouvelee jusqu'au {new_expiry.strftime('%d/%m/%Y')}"
    }


@app.put("/api/licenses/{license_id}/transfer", dependencies=[Depends(require_admin_key)])
async def transfer_license(license_id: int, req: TransferLicenseRequest, request: Request):
    """Transfere une licence vers un autre client"""
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT id, name FROM LIC_Clients WHERE id = ? AND actif = 1", (req.new_client_id,))
    new_client = cursor.fetchone()
    if not new_client:
        conn.close()
        raise HTTPException(status_code=404, detail="Nouveau client non trouve")

    cursor.execute("SELECT * FROM LIC_Licenses WHERE id = ? AND actif = 1", (license_id,))
    columns = [col[0] for col in cursor.description]
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Licence non trouvee")

    old_license = dict(zip(columns, row))
    old_client_id = old_license["client_id"]

    # Regenerer la cle avec le nouveau client
    payload = _decode_payload(old_license["license_key"])
    if not payload:
        conn.close()
        raise HTTPException(status_code=500, detail="Erreur decodage licence")

    payload["org"] = new_client[1]
    payload["iat"] = int(time.time())
    new_key = _generate_license_key(payload)

    cursor.execute("""
        UPDATE LIC_Licenses
        SET client_id = ?, license_key = ?,
            machine_id = '*', activated_at = NULL, hostname = NULL, ip_address = NULL,
            date_modification = GETDATE()
        WHERE id = ?
    """, (req.new_client_id, new_key, license_id))
    # Desactiver les activations precedentes
    cursor.execute("UPDATE LIC_Activations SET actif = 0 WHERE license_id = ?", (license_id,))
    conn.commit()

    _audit("transfer_license", "license", license_id,
           f"Transfere client {old_client_id} -> {req.new_client_id} ({new_client[1]})",
           _get_client_ip(request))
    conn.close()
    return {"success": True, "new_license_key": new_key, "new_client": new_client[1],
            "message": f"Licence transferee vers {new_client[1]}"}


# ============================================================
# ENDPOINTS: Operations en masse
# ============================================================
@app.post("/api/licenses/bulk", dependencies=[Depends(require_admin_key)])
async def bulk_operation(req: BulkOperationRequest, request: Request, background_tasks: BackgroundTasks):
    """Renew/suspend/revoke/activate plusieurs licences en un seul appel"""
    valid_actions = ["renew", "suspend", "revoke", "activate"]
    if req.action not in valid_actions:
        raise HTTPException(status_code=400, detail=f"Action invalide. Valides: {valid_actions}")

    conn = get_connection()
    cursor = conn.cursor()
    results = []

    for lid in req.license_ids:
        try:
            if req.action == "renew":
                cursor.execute("SELECT * FROM LIC_Licenses WHERE id = ? AND actif = 1", (lid,))
                columns = [col[0] for col in cursor.description]
                row = cursor.fetchone()
                if not row:
                    results.append({"id": lid, "success": False, "error": "Non trouvee"})
                    continue
                old_lic = dict(zip(columns, row))
                payload = _decode_payload(old_lic["license_key"])
                if not payload:
                    results.append({"id": lid, "success": False, "error": "Decodage impossible"})
                    continue
                new_expiry = datetime.now() + timedelta(days=req.expiry_days or 365)
                payload["exp"] = new_expiry.strftime("%Y-%m-%d")
                payload["iat"] = int(time.time())
                new_key = _generate_license_key(payload)
                cursor.execute("""
                    UPDATE LIC_Licenses
                    SET license_key = ?, expiry_date = ?, status = 'valid', date_modification = GETDATE()
                    WHERE id = ?
                """, (new_key, new_expiry.strftime("%Y-%m-%d %H:%M:%S"), lid))
                results.append({"id": lid, "success": True, "new_expiry": new_expiry.strftime("%Y-%m-%d")})
            else:
                status_map = {"suspend": "suspended", "revoke": "revoked", "activate": "valid"}
                new_status = status_map[req.action]
                cursor.execute("""
                    UPDATE LIC_Licenses SET status = ?, date_modification = GETDATE()
                    WHERE id = ? AND actif = 1
                """, (new_status, lid))
                results.append({"id": lid, "success": cursor.rowcount > 0})
        except Exception as e:
            results.append({"id": lid, "success": False, "error": str(e)})

    conn.commit()
    conn.close()

    success_count = sum(1 for r in results if r["success"])
    _audit("bulk_operation", "license", None,
           f"Bulk {req.action} sur {len(req.license_ids)} licences ({success_count} OK)",
           _get_client_ip(request))
    return {"success": True, "results": results,
            "summary": {"total": len(req.license_ids), "success": success_count}}


# ============================================================
# ENDPOINTS: Validation (appele par les installations clients)
# ============================================================
@app.post("/api/license/validate", dependencies=[Depends(check_validate_rate_limit)])
async def validate_license(req: ValidateLicenseRequest, request: Request, background_tasks: BackgroundTasks):
    client_ip = _get_client_ip(request)

    # Verification IP rules
    ip_rule = _check_ip_rules(client_ip)
    if ip_rule == "blacklist":
        return {"valid": False, "status": "blocked", "message": "Acces refuse"}

    # Verification signature
    if not _verify_license_signature(req.license_key):
        _log_validation(None, "validate", req.machine_id, client_ip, req.hostname,
                       req.app_version, "invalid", "Signature invalide")
        return {"valid": False, "status": "invalid", "message": "Signature de licence invalide"}

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT l.*, c.name as client_name
        FROM LIC_Licenses l
        JOIN LIC_Clients c ON l.client_id = c.id
        WHERE l.license_key = ? AND l.actif = 1
    """, (req.license_key,))
    columns = [col[0] for col in cursor.description]
    row = cursor.fetchone()

    if not row:
        conn.close()
        _log_validation(None, "validate", req.machine_id, client_ip, req.hostname,
                       req.app_version, "not_found", "Licence non trouvee en base")
        return {"valid": False, "status": "not_found", "message": "Licence non enregistree"}

    lic = dict(zip(columns, row))

    # Statut
    if lic["status"] == "revoked":
        _log_validation(lic["id"], "validate", req.machine_id, client_ip, req.hostname,
                       req.app_version, "revoked", "Licence revoquee")
        conn.close()
        return {"valid": False, "status": "revoked", "message": "Licence revoquee"}

    if lic["status"] == "suspended":
        _log_validation(lic["id"], "validate", req.machine_id, client_ip, req.hostname,
                       req.app_version, "suspended", "Licence suspendue")
        conn.close()
        return {"valid": False, "status": "suspended", "message": "Licence suspendue"}

    # Expiration + grace period
    if lic["expiry_date"] and lic["expiry_date"] < datetime.now():
        grace = lic.get("grace_period_days") or settings.GRACE_PERIOD_DAYS
        grace_end = lic["expiry_date"] + timedelta(days=grace)
        if datetime.now() > grace_end:
            cursor.execute("UPDATE LIC_Licenses SET status = 'expired' WHERE id = ?", (lic["id"],))
            conn.commit()
            _log_validation(lic["id"], "validate", req.machine_id, client_ip, req.hostname,
                           req.app_version, "expired", "Licence expiree")
            conn.close()
            background_tasks.add_task(_fire_webhook, "license.expired", {"license_id": lic["id"]})
            return {"valid": False, "status": "expired", "message": "Licence expiree"}
        else:
            days_grace_left = (grace_end - datetime.now()).days
            _log_validation(lic["id"], "validate", req.machine_id, client_ip, req.hostname,
                           req.app_version, "grace", f"Grace period: {days_grace_left}j restants")

    # Machine binding
    is_saas = lic.get("deployment_mode", "on-premise") == "saas"
    max_act = lic.get("max_activations") or 1

    if is_saas:
        if not lic["activated_at"]:
            cursor.execute("""
                UPDATE LIC_Licenses SET activated_at = GETDATE(), hostname = ?, ip_address = ?
                WHERE id = ?
            """, (req.hostname, client_ip, lic["id"]))
    elif lic["machine_id"] and lic["machine_id"] != "*":
        if lic["machine_id"] != req.machine_id:
            # Verifier dans LIC_Activations si max_activations > 1
            cursor.execute(
                "SELECT COUNT(*) FROM LIC_Activations WHERE license_id = ? AND actif = 1",
                (lic["id"],)
            )
            active_count = cursor.fetchone()[0]

            cursor.execute(
                "SELECT id FROM LIC_Activations WHERE license_id = ? AND machine_id = ? AND actif = 1",
                (lic["id"], req.machine_id)
            )
            existing = cursor.fetchone()

            if not existing:
                if active_count >= max_act:
                    _log_validation(lic["id"], "validate", req.machine_id, client_ip, req.hostname,
                                   req.app_version, "machine_mismatch",
                                   f"Max activations ({max_act}) atteint")
                    conn.close()
                    return {"valid": False, "status": "machine_mismatch",
                            "message": f"Nombre maximum d'activations ({max_act}) atteint"}
                cursor.execute("""
                    INSERT INTO LIC_Activations (license_id, machine_id, hostname, ip_address)
                    VALUES (?, ?, ?, ?)
                """, (lic["id"], req.machine_id, req.hostname, client_ip))
            else:
                cursor.execute("""
                    UPDATE LIC_Activations SET last_seen = GETDATE(), hostname = ?, ip_address = ?
                    WHERE id = ?
                """, (req.hostname, client_ip, existing[0]))
    else:
        if not lic["activated_at"]:
            cursor.execute("""
                UPDATE LIC_Licenses
                SET machine_id = ?, activated_at = GETDATE(), hostname = ?, ip_address = ?
                WHERE id = ?
            """, (req.machine_id, req.hostname, client_ip, lic["id"]))
            cursor.execute("""
                INSERT INTO LIC_Activations (license_id, machine_id, hostname, ip_address)
                VALUES (?, ?, ?, ?)
            """, (lic["id"], req.machine_id, req.hostname, client_ip))

    # Dernier check
    cursor.execute("""
        UPDATE LIC_Licenses
        SET last_check = GETDATE(), check_count = check_count + 1,
            hostname = ?, ip_address = ?, app_version = ?, date_modification = GETDATE()
        WHERE id = ?
    """, (req.hostname, client_ip, req.app_version, lic["id"]))
    conn.commit()

    _log_validation(lic["id"], "validate", req.machine_id, client_ip, req.hostname,
                   req.app_version, "valid", "Validation reussie")
    conn.close()

    days_remaining = (lic["expiry_date"] - datetime.now()).days if lic["expiry_date"] else 0
    return {
        "valid": True,
        "status": "valid",
        "organization": lic.get("client_name", ""),
        "plan": lic["plan"],
        "is_trial": bool(lic.get("is_trial")),
        "deployment_mode": lic.get("deployment_mode", "on-premise"),
        "days_remaining": days_remaining,
        "features": json.loads(lic["features"]) if lic.get("features") else [],
        "max_users": lic["max_users"],
        "message": "Licence valide"
    }


@app.post("/api/license/deactivate")
async def deactivate_license(req: DeactivateLicenseRequest, request: Request):
    client_ip = _get_client_ip(request)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE LIC_Licenses
        SET machine_id = '*', activated_at = NULL, hostname = NULL, ip_address = NULL
        WHERE license_key = ? AND machine_id = ? AND actif = 1
    """, (req.license_key, req.machine_id))
    affected = cursor.rowcount

    if affected > 0:
        cursor.execute("""
            SELECT id FROM LIC_Licenses WHERE license_key = ?
        """, (req.license_key,))
        row = cursor.fetchone()
        if row:
            cursor.execute(
                "UPDATE LIC_Activations SET actif = 0 WHERE license_id = ? AND machine_id = ?",
                (row[0], req.machine_id)
            )
        _log_validation(None, "deactivate", req.machine_id, client_ip, None, None, "deactivated", "Machine deliee")

    conn.commit()
    conn.close()
    return {"success": affected > 0, "message": "Machine deliee" if affected > 0 else "Licence non trouvee"}


# ============================================================
# ENDPOINTS: Licences flottantes
# ============================================================
@app.post("/api/license/floating/acquire", dependencies=[Depends(check_validate_rate_limit)])
async def floating_acquire(req: ValidateLicenseRequest, request: Request):
    """Acquiert un slot de session flottante"""
    client_ip = _get_client_ip(request)
    _expire_floating_sessions()

    if not _verify_license_signature(req.license_key):
        return {"valid": False, "status": "invalid", "message": "Signature invalide"}

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT l.*, c.name as client_name FROM LIC_Licenses l
        JOIN LIC_Clients c ON l.client_id = c.id
        WHERE l.license_key = ? AND l.actif = 1 AND l.status = 'valid'
    """, (req.license_key,))
    columns = [col[0] for col in cursor.description]
    row = cursor.fetchone()
    if not row:
        conn.close()
        return {"valid": False, "status": "not_found", "message": "Licence non trouvee ou invalide"}

    lic = dict(zip(columns, row))

    if lic["expiry_date"] and lic["expiry_date"] < datetime.now():
        conn.close()
        return {"valid": False, "status": "expired", "message": "Licence expiree"}

    # Verifier les slots disponibles (max_users = slots flottants)
    cursor.execute(
        "SELECT COUNT(*) FROM LIC_FloatingSessions WHERE license_id = ?",
        (lic["id"],)
    )
    active_sessions = cursor.fetchone()[0]

    # Session deja active pour cette machine ?
    cursor.execute(
        "SELECT id FROM LIC_FloatingSessions WHERE license_id = ? AND machine_id = ?",
        (lic["id"], req.machine_id)
    )
    existing = cursor.fetchone()

    if existing:
        cursor.execute(
            "UPDATE LIC_FloatingSessions SET last_heartbeat = GETDATE() WHERE id = ?",
            (existing[0],)
        )
        conn.commit()
        conn.close()
        return {"valid": True, "status": "valid", "session": "renewed",
                "slots_used": active_sessions, "slots_total": lic["max_users"]}

    if active_sessions >= lic["max_users"]:
        conn.close()
        return {"valid": False, "status": "no_slot",
                "message": f"Tous les slots sont utilises ({active_sessions}/{lic['max_users']})",
                "slots_used": active_sessions, "slots_total": lic["max_users"]}

    cursor.execute("""
        INSERT INTO LIC_FloatingSessions (license_id, machine_id, hostname, ip_address)
        VALUES (?, ?, ?, ?)
    """, (lic["id"], req.machine_id, req.hostname, client_ip))
    conn.commit()
    conn.close()

    _log_validation(lic["id"], "floating_acquire", req.machine_id, client_ip,
                   req.hostname, req.app_version, "valid", "Slot flottant acquis")
    return {"valid": True, "status": "valid", "session": "acquired",
            "slots_used": active_sessions + 1, "slots_total": lic["max_users"],
            "timeout_minutes": settings.FLOATING_SESSION_TIMEOUT}


@app.post("/api/license/floating/heartbeat")
async def floating_heartbeat(req: FloatingHeartbeatRequest):
    """Renouvelle une session flottante active"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE LIC_FloatingSessions SET last_heartbeat = GETDATE()
        WHERE machine_id = ? AND license_id = (
            SELECT id FROM LIC_Licenses WHERE license_key = ? AND actif = 1
        )
    """, (req.machine_id, req.license_key))
    updated = cursor.rowcount
    conn.commit()
    conn.close()
    return {"success": updated > 0, "message": "Session renouvelee" if updated > 0 else "Session introuvable"}


@app.post("/api/license/floating/release")
async def floating_release(req: FloatingReleaseRequest):
    """Libere un slot flottant"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        DELETE FROM LIC_FloatingSessions
        WHERE machine_id = ? AND license_id = (
            SELECT id FROM LIC_Licenses WHERE license_key = ? AND actif = 1
        )
    """, (req.machine_id, req.license_key))
    released = cursor.rowcount
    conn.commit()
    conn.close()
    return {"success": released > 0, "message": "Slot libere" if released > 0 else "Session introuvable"}


# ============================================================
# ENDPOINTS: Alertes expiration
# ============================================================
@app.get("/api/licenses/expiring", dependencies=[Depends(require_admin_key)])
async def expiring_licenses(days: int = 30):
    """Licences expirant dans les N prochains jours"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT l.id, l.[plan], l.expiry_date, l.status, l.is_trial,
               l.hostname, l.deployment_mode,
               c.name as client_name, c.email as client_email, c.phone as client_phone
        FROM LIC_Licenses l
        JOIN LIC_Clients c ON l.client_id = c.id
        WHERE l.expiry_date BETWEEN GETDATE() AND DATEADD(day, ?, GETDATE())
          AND l.status = 'valid' AND l.actif = 1
        ORDER BY l.expiry_date ASC
    """, (days,))
    columns = [col[0] for col in cursor.description]
    licenses = [dict(zip(columns, row)) for row in cursor.fetchall()]
    conn.close()
    return {"success": True, "days": days, "count": len(licenses), "data": licenses}


# ============================================================
# ENDPOINTS: Webhooks
# ============================================================
@app.get("/api/webhooks", dependencies=[Depends(require_admin_key)])
async def list_webhooks():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id, url, events, actif, date_creation FROM LIC_Webhooks ORDER BY id")
    columns = [col[0] for col in cursor.description]
    hooks = [dict(zip(columns, row)) for row in cursor.fetchall()]
    conn.close()
    return {"success": True, "data": hooks}


@app.post("/api/webhooks", dependencies=[Depends(require_admin_key)])
async def create_webhook(req: WebhookCreateRequest, request: Request):
    events_str = ",".join(req.events)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO LIC_Webhooks (url, events, secret) OUTPUT INSERTED.id
        VALUES (?, ?, ?)
    """, (req.url, events_str, req.secret))
    wid = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    _audit("create_webhook", "webhook", wid, f"Webhook {req.url} pour {events_str}", _get_client_ip(request))
    return {"success": True, "webhook_id": wid,
            "message": f"Webhook cree pour les evenements: {events_str}",
            "available_events": [
                "license.generated", "license.trial_generated", "license.renewed",
                "license.expired", "license.revoked", "license.suspended", "license.valid"
            ]}


@app.delete("/api/webhooks/{webhook_id}", dependencies=[Depends(require_admin_key)])
async def delete_webhook(webhook_id: int, request: Request):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE LIC_Webhooks SET actif = 0 WHERE id = ?", (webhook_id,))
    conn.commit()
    conn.close()
    _audit("delete_webhook", "webhook", webhook_id, "Webhook desactive", _get_client_ip(request))
    return {"success": True, "message": "Webhook desactive"}


# ============================================================
# ENDPOINTS: Regles IP
# ============================================================
@app.get("/api/ip-rules", dependencies=[Depends(require_admin_key)])
async def list_ip_rules():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM LIC_IPRules WHERE actif = 1 ORDER BY rule_type, ip_address")
    columns = [col[0] for col in cursor.description]
    rules = [dict(zip(columns, row)) for row in cursor.fetchall()]
    conn.close()
    return {"success": True, "data": rules}


@app.post("/api/ip-rules", dependencies=[Depends(require_admin_key)])
async def create_ip_rule(req: IPRuleRequest, request: Request):
    if req.rule_type not in ("whitelist", "blacklist"):
        raise HTTPException(status_code=400, detail="rule_type doit etre 'whitelist' ou 'blacklist'")
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO LIC_IPRules (ip_address, rule_type, reason) OUTPUT INSERTED.id
        VALUES (?, ?, ?)
    """, (req.ip_address, req.rule_type, req.reason))
    rid = cursor.fetchone()[0]
    conn.commit()
    conn.close()
    _audit("create_ip_rule", "ip_rule", rid,
           f"{req.rule_type} {req.ip_address}: {req.reason}", _get_client_ip(request))
    return {"success": True, "rule_id": rid, "message": f"IP {req.ip_address} ajoutee en {req.rule_type}"}


@app.delete("/api/ip-rules/{rule_id}", dependencies=[Depends(require_admin_key)])
async def delete_ip_rule(rule_id: int, request: Request):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE LIC_IPRules SET actif = 0 WHERE id = ?", (rule_id,))
    conn.commit()
    conn.close()
    _audit("delete_ip_rule", "ip_rule", rule_id, "Regle IP supprimee", _get_client_ip(request))
    return {"success": True, "message": "Regle IP supprimee"}


# ============================================================
# ENDPOINTS: Journal d'audit
# ============================================================
@app.get("/api/audit", dependencies=[Depends(require_admin_key)])
async def get_audit_log(limit: int = 100):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(f"""
        SELECT TOP {min(limit, 1000)} * FROM LIC_AuditLog
        ORDER BY date_action DESC
    """)
    columns = [col[0] for col in cursor.description]
    logs = [dict(zip(columns, row)) for row in cursor.fetchall()]
    conn.close()
    return {"success": True, "data": logs}


# ============================================================
# ENDPOINTS: Export CSV
# ============================================================
@app.get("/api/export/clients", dependencies=[Depends(require_admin_key)])
async def export_clients_csv():
    """Exporte tous les clients en CSV"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT c.id, c.code, c.name, c.email, c.phone, c.address,
               c.contact_name, c.notes, c.date_creation,
               COUNT(l.id) as license_count
        FROM LIC_Clients c
        LEFT JOIN LIC_Licenses l ON l.client_id = c.id AND l.actif = 1
        WHERE c.actif = 1
        GROUP BY c.id, c.code, c.name, c.email, c.phone, c.address,
                 c.contact_name, c.notes, c.date_creation
        ORDER BY c.name
    """)
    columns = [col[0] for col in cursor.description]
    rows = cursor.fetchall()
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([str(v) if v is not None else "" for v in row])

    output.seek(0)
    filename = f"clients_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@app.get("/api/export/licenses", dependencies=[Depends(require_admin_key)])
async def export_licenses_csv():
    """Exporte toutes les licences en CSV"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT l.id, c.code as client_code, c.name as client_name, c.email as client_email,
               l.[plan], l.max_users, l.max_dwh, l.features,
               l.expiry_date, l.status, l.deployment_mode, l.is_trial,
               l.grace_period_days, l.max_activations,
               l.activated_at, l.last_check, l.check_count,
               l.hostname, l.ip_address, l.app_version, l.date_creation
        FROM LIC_Licenses l
        JOIN LIC_Clients c ON l.client_id = c.id
        WHERE l.actif = 1
        ORDER BY l.date_creation DESC
    """)
    columns = [col[0] for col in cursor.description]
    rows = cursor.fetchall()
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([str(v) if v is not None else "" for v in row])

    output.seek(0)
    filename = f"licenses_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ============================================================
# ENDPOINTS: Dashboard / Statistiques
# ============================================================
@app.get("/api/dashboard", dependencies=[Depends(require_admin_key)])
async def dashboard_stats():
    conn = get_connection()
    cursor = conn.cursor()
    stats = {}

    cursor.execute("SELECT COUNT(*) FROM LIC_Clients WHERE actif = 1")
    stats["total_clients"] = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM LIC_Licenses WHERE actif = 1")
    stats["total_licenses"] = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM LIC_Licenses WHERE status = 'valid' AND actif = 1 AND is_trial = 0")
    stats["active_licenses"] = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM LIC_Licenses WHERE status = 'valid' AND actif = 1 AND is_trial = 1")
    stats["trial_licenses"] = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM LIC_Licenses WHERE status = 'expired' AND actif = 1")
    stats["expired_licenses"] = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM LIC_Licenses WHERE status = 'suspended' AND actif = 1")
    stats["suspended_licenses"] = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM LIC_Licenses WHERE status = 'revoked' AND actif = 1")
    stats["revoked_licenses"] = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM LIC_Licenses
        WHERE expiry_date BETWEEN GETDATE() AND DATEADD(day, 30, GETDATE())
        AND status = 'valid' AND actif = 1
    """)
    stats["expiring_soon"] = cursor.fetchone()[0]

    cursor.execute("""
        SELECT TOP 10 l.id, c.name as client_name, l.[plan], l.last_check,
               l.hostname, l.ip_address, l.status, l.deployment_mode
        FROM LIC_Licenses l
        JOIN LIC_Clients c ON l.client_id = c.id
        WHERE l.last_check IS NOT NULL AND l.actif = 1
        ORDER BY l.last_check DESC
    """)
    columns = [col[0] for col in cursor.description]
    stats["recent_checks"] = [dict(zip(columns, r)) for r in cursor.fetchall()]

    conn.close()
    return {"success": True, "data": stats}


@app.get("/api/logs", dependencies=[Depends(require_admin_key)])
async def get_logs(limit: int = 50):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(f"""
        SELECT TOP {min(limit, 500)} * FROM LIC_Validation_Log
        ORDER BY date_action DESC
    """)
    columns = [col[0] for col in cursor.description]
    logs = [dict(zip(columns, row)) for row in cursor.fetchall()]
    conn.close()
    return {"success": True, "data": logs}


# ============================================================
# Health
# ============================================================
@app.get("/api/health")
async def health():
    try:
        conn = get_connection()
        conn.close()
        return {"status": "healthy", "database": "connected", "version": "2.0.0"}
    except Exception as e:
        return {"status": "unhealthy", "database": str(e)}


# ============================================================
# Startup
# ============================================================
@app.on_event("startup")
async def startup():
    logger.info("[LICENSE SERVER] Starting OptiBoard License Server v2.0...")
    try:
        init_database()
        logger.info("[LICENSE SERVER] Database initialized successfully")
    except Exception as e:
        logger.error(f"[LICENSE SERVER] Database initialization failed: {e}")


# ============================================================
# Admin Panel Frontend
# ============================================================
ADMIN_DIST = Path(__file__).parent / "admin-panel" / "dist"

if ADMIN_DIST.exists():
    app.mount("/assets", StaticFiles(directory=str(ADMIN_DIST / "assets")), name="static-assets")

    @app.get("/{full_path:path}")
    async def serve_admin(full_path: str):
        if full_path.startswith("api/") or full_path.startswith("docs") or full_path.startswith("redoc"):
            raise HTTPException(status_code=404)
        file_path = ADMIN_DIST / full_path
        if file_path.exists() and file_path.is_file():
            return FileResponse(str(file_path))
        return FileResponse(str(ADMIN_DIST / "index.html"))
else:
    @app.get("/")
    async def root():
        return {
            "application": "OptiBoard License Server",
            "version": "2.0.0",
            "status": "running",
            "admin_panel": "Non build. Executez: cd admin-panel && npm install && npm run build"
        }


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=settings.PORT,
        reload=settings.DEBUG
    )
