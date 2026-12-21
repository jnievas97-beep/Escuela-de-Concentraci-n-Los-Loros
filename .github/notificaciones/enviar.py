"""Notificaciones públicas Los Loros. Sin Apps Script; no imprime tokens ni claves."""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

PROJECT = "escuela-los-loros"
ACCOUNT = "notificaciones-los-loros@escuela-los-loros.iam.gserviceaccount.com"
ORIGIN = "https://concentracionlosloros.cl/"
BASE = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)/documents"
FCM = f"https://fcm.googleapis.com/v1/projects/{PROJECT}/messages:send"
EVENTS = "eventos_notificaciones"
INVALID = "tokens_fcm_invalidos"
# Evita volver a anunciar avisos antiguos de la etapa Apps Script.
CUTOVER = date(2026, 12, 21)
TOKEN_RE = re.compile(r"[A-Za-z0-9:_-]{20,4096}")
COMM = re.compile(r"comunicados/COMUNICADO\s+([0-9]+(?:-[0-9]+)?)\.pdf", re.I)
NEWS = re.compile(r"noticias/noticia([0-9]+)\.(?:png|jpe?g|webp)", re.I)
NEWS_TXT = re.compile(r"noticias/noticia-[a-zA-Z0-9_-]+/noticia\.txt", re.I)
INFO = re.compile(r"informacion-importante/infoimportante([0-9]+)\.(?:pdf|png|jpe?g)", re.I)
NOTICE = re.compile(r"avisos/aviso\s*([0-9]+)(?:_desde_(\d{4}-\d{2}-\d{2}))?(?:_hasta_(\d{4}-\d{2}-\d{2}))?\.(?:pdf|png|jpe?g)", re.I)


def sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def now():
    return datetime.now(timezone.utc)


def today():
    return datetime.now(ZoneInfo("America/Santiago")).date()


def iso():
    return now().isoformat()


class SafeError(Exception):
    pass


def metadata(path):
    """Identical eligible filenames to the previous workflow."""
    match = COMM.fullmatch(path)
    if match:
        return {"tipo": "Comunicado", "cuerpo": f"Nuevo comunicado N.º {match[1]}. Revísalo en nuestra página.", "desde": "", "hasta": ""}
    match = NEWS.fullmatch(path)
    if match:
        return {"tipo": "Noticias", "cuerpo": "Una nueva noticia de nuestra escuela está disponible.", "desde": "", "hasta": ""}
    if NEWS_TXT.fullmatch(path):
        title = ""
        try:
            with Path(path).open(encoding="utf-8-sig") as file:
                first = file.readline()
                if first.upper().startswith("TITULO:"):
                    title = first.split(":", 1)[1].strip()[:180]
        except (OSError, UnicodeError):
            pass
        return {"tipo": "Noticias", "cuerpo": title or "Una nueva noticia de nuestra escuela está disponible.", "desde": "", "hasta": ""}
    match = INFO.fullmatch(path)
    if match and int(match[1]) not in (1, 2):
        return {"tipo": "Noticias", "cuerpo": "Hay nueva información de nuestra escuela.", "desde": "", "hasta": ""}
    match = NOTICE.fullmatch(path)
    if match:
        try:
            start = date.fromisoformat(match[2]) if match[2] else None
            end = date.fromisoformat(match[3]) if match[3] else None
        except ValueError:
            return None
        if start and end and start > end:
            return None
        return {"tipo": "Avisos importantes", "cuerpo": f"Nuevo aviso importante N.º {match[1]}. Revísalo en nuestra página.",
                "desde": match[2] or "", "hasta": match[3] or ""}
    return None


def encode(v):
    if isinstance(v, bool): return {"booleanValue": v}
    if isinstance(v, int): return {"integerValue": str(v)}
    if isinstance(v, str): return {"stringValue": v}
    if isinstance(v, list): return {"arrayValue": {"values": [encode(x) for x in v]}}
    if isinstance(v, dict): return {"mapValue": {"fields": {k: encode(x) for k, x in v.items()}}}
    raise TypeError("Tipo no admitido")


def decode(v):
    if "stringValue" in v: return v["stringValue"]
    if "integerValue" in v: return int(v["integerValue"])
    if "booleanValue" in v: return v["booleanValue"]
    if "timestampValue" in v: return v["timestampValue"]
    if "arrayValue" in v: return [decode(x) for x in v["arrayValue"].get("values", [])]
    if "mapValue" in v: return {k: decode(x) for k, x in v["mapValue"].get("fields", {}).items()}
    return None


def fields(data):
    return {"fields": {k: encode(v) for k, v in data.items()}}


def unpack(doc):
    return {k: decode(v) for k, v in doc.get("fields", {}).items()}


class Store:
    def __init__(self, session):
        self.session = session

    def list(self, collection, mask=None):
        params = {"pageSize": 300}
        if mask: params["mask.fieldPaths"] = mask
        while True:
            r = self.session.get(f"{BASE}/{collection}", params=params, timeout=40)
            if r.status_code != 200:
                raise SafeError(f"Firestore lista {collection}: HTTP {r.status_code}")
            data = r.json()
            for doc in data.get("documents", []):
                yield doc["name"].rsplit("/", 1)[-1], unpack(doc)
            if not data.get("nextPageToken"): break
            params["pageToken"] = data["nextPageToken"]

    def get(self, collection, key):
        r = self.session.get(f"{BASE}/{collection}/{quote(key, safe='')}", timeout=40)
        if r.status_code == 404: return None
        if r.status_code != 200: raise SafeError(f"Firestore consulta {collection}: HTTP {r.status_code}")
        return unpack(r.json())

    def create(self, collection, key, data):
        r = self.session.post(f"{BASE}/{collection}", params={"documentId": key}, json=fields(data), timeout=40)
        if r.status_code in (200, 201): return True
        if r.status_code == 409 and r.json().get("error", {}).get("status") == "ALREADY_EXISTS": return False
        raise SafeError(f"Firestore creación {collection}: HTTP {r.status_code}")

    def update(self, collection, key, data):
        r = self.session.patch(f"{BASE}/{collection}/{quote(key, safe='')}",
                               params={"currentDocument.exists": "true"}, json=fields(data), timeout=40)
        if r.status_code != 200: raise SafeError(f"Firestore actualización {collection}: HTTP {r.status_code}")

    def pending(self):
        query = {"structuredQuery": {
            "from": [{"collectionId": EVENTS}],
            "where": {"fieldFilter": {"field": {"fieldPath": "estado"}, "op": "EQUAL", "value": {"stringValue": "pendiente"}}}
        }}
        r = self.session.post(f"{BASE}:runQuery", json=query, timeout=40)
        if r.status_code != 200: raise SafeError(f"Firestore cola: HTTP {r.status_code}")
        for row in r.json():
            doc = row.get("document")
            if doc:
                yield doc["name"].rsplit("/", 1)[-1], unpack(doc)


def register_event(db, path, manual=False):
    m = metadata(path)
    if m is None:
        if manual: raise SafeError("La ruta no corresponde a un archivo notificable.")
        return
    if not Path(path).is_file():
        if manual: raise SafeError("El archivo indicado no existe.")
        return
    if m["hasta"] and m["hasta"] < today().isoformat():
        print("Aviso vencido omitido:", path)
        return
    event = {"archivo": path, **m, "estado": "pendiente", "creadoEn": iso(),
             "destinatarios": [], "inicializado": False, "resultados": {}}
    if db.create(EVENTS, sha(path), event):
        print("Publicación registrada:", path)
    else:
        print("Publicación ya registrada:", path)


def discover(db, event_name):
    # Recuperar publicaciones de pushes previos cuyo deploy o notificación falló.
    if event_name in ("push", "schedule", "workflow_dispatch"):
        after = os.environ.get("AFTER_SHA", "")
        cursor = db.get("config_notificaciones", "cursor_main")
        if cursor:
            before = cursor.get("sha", "")
        else:
            # Primer commit que añadió este nuevo remitente. Debe instalarse sin
            # publicar noticias/avisos/comunicados entre los pasos de instalación.
            history = subprocess.check_output(["git", "log", "--diff-filter=A", "--format=%H", "--",
                                               ".github/notificaciones/enviar.py"], text=True).splitlines()
            before = history[-1] if history else ""
        if not re.fullmatch(r"[a-f0-9]{40}", before) or not re.fullmatch(r"[a-f0-9]{40}", after):
            raise SafeError("No se pudo identificar el rango Git; no se notifican archivos históricos.")
        if subprocess.run(["git", "merge-base", "--is-ancestor", before, after],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
            raise SafeError("El cursor de notificaciones no pertenece a la historia actual de main.")
        if before != after:
            raw = subprocess.check_output(["git", "diff", "--diff-filter=A", "--name-only", "-z", before, after, "--"])
            for path in raw.decode("utf-8").split("\0"):
                if path: register_event(db, path)
        if cursor:
            db.update("config_notificaciones", "cursor_main", {"sha": after})
        else:
            db.create("config_notificaciones", "cursor_main", {"sha": after})
    if event_name == "workflow_dispatch":
        path = os.environ.get("ARCHIVO_MANUAL", "").strip()
        if path: register_event(db, path, True)
    if event_name == "schedule":
        # Avisos futuros que se publicaron antes del cambio; incluye retrasos del cron.
        for file in sorted(Path("avisos").glob("*")):
            path = file.as_posix()
            m = metadata(path)
            if m and m["desde"] and CUTOVER.isoformat() < m["desde"] <= today().isoformat() and (not m["hasta"] or m["hasta"] >= today().isoformat()):
                register_event(db, path)

def subscribers(db):
    tokens = {}
    for col in ("suscriptores_migrados", "suscriptores_web"):
        for _, doc in db.list(col, "token"):
            token = doc.get("token")
            if isinstance(token, str) and TOKEN_RE.fullmatch(token):
                tokens[sha(token)] = token
    for key, _ in db.list(INVALID):
        tokens.pop(key, None)
    return tokens


def send(fcm, token, category, body, tag):
    """Return only bounded status, never error body or token."""
    page = {"Noticias": "#noticias", "Comunicado": "#comunicados", "Avisos importantes": "#inicio"}.get(category, "")
    data = {"titulo": "Escuela de Concentración Los Loros", "cuerpo": body, "enlace": ORIGIN + page,
            "tipo": category, "tag": tag}
    payload = {"message": {"token": token, "data": data,
                           "webpush": {"headers": {"TTL": "86400", "Urgency": "high"}}}}
    try:
        r = fcm.post(FCM, json=payload, timeout=45)
    except Exception:
        return "revisar", 0
    if r.status_code == 200:
        return "enviado", 0
    try:
        e = r.json().get("error", {})
        code = next((d.get("errorCode") for d in e.get("details", []) if d.get("errorCode")), e.get("status"))
    except Exception:
        code = None
    if code == "UNREGISTERED" and r.status_code == 404:
        return "invalido", 0
    if r.status_code in (429, 500, 503) and code in ("QUOTA_EXCEEDED", "UNAVAILABLE", "INTERNAL"):
        # FCM rechazó la solicitud explícitamente. Aplazar el reintento, respetando Retry-After.
        try: delay = max(60, int(r.headers.get("Retry-After", "60")))
        except ValueError:
            try:
                from email.utils import parsedate_to_datetime
                delay = max(60, int((parsedate_to_datetime(r.headers["Retry-After"]) - now()).total_seconds()))
            except Exception: delay = 60
        return "pendiente", delay
    # No arriesgar repetir solicitudes con resultados no interpretables.
    print(f"FCM requiere revisión: HTTP {r.status_code}")
    return "revisar", 0


def process_event(db, fcm, key, event, tokens):
    path = event["archivo"]
    if event["desde"] and event["desde"] > today().isoformat(): return False
    if not Path(path).is_file() or (event["hasta"] and event["hasta"] < today().isoformat()):
        event["estado"] = "vencido"
        db.update(EVENTS, key, event)
        return False
    if not event["inicializado"]:
        if len(tokens) > 3000:
            raise SafeError("Más de 3000 registros; se requiere dividir los envíos para proteger la cuota diaria.")
        if not tokens:
            print("No hay suscriptores válidos; publicación quedará pendiente:", path)
            return True
        event["destinatarios"] = sorted(tokens)
        event["inicializado"] = True
        db.update(EVENTS, key, event)
    results = event["resultados"]
    pending = False
    for token_hash in event["destinatarios"]:
        previous = results.get(token_hash, {})
        state = previous.get("estado", "")
        if state in ("enviado", "invalido", "omitido", "revisar"):
            continue
        if state == "en_proceso":
            # Se interrumpió después de reservar: no duplicar un envío posiblemente entregado.
            results[token_hash] = {"estado": "revisar", "intentos": previous.get("intentos", 1)}
            db.update(EVENTS, key, event)
            continue
        if token_hash not in tokens:
            results[token_hash] = {"estado": "omitido", "intentos": previous.get("intentos", 0)}
            db.update(EVENTS, key, event)
            continue
        if previous.get("reintentarEn", "") > iso():
            pending = True
            continue
        attempts = previous.get("intentos", 0) + 1
        results[token_hash] = {"estado": "en_proceso", "intentos": attempts}
        db.update(EVENTS, key, event)
        result, delay = send(fcm, tokens[token_hash], event["tipo"], event["cuerpo"], "los-loros-" + key[:32])
        if result == "invalido":
            db.create(INVALID, token_hash, {"registradoEn": iso()})
            tokens.pop(token_hash, None)
        if result == "pendiente" and attempts >= 5:
            result = "revisar"
        entry = {"estado": result, "intentos": attempts}
        if result == "pendiente":
            entry["reintentarEn"] = (now() + timedelta(seconds=max(delay, 60 * 2**(attempts-1)))).isoformat()
            pending = True
        results[token_hash] = entry
        db.update(EVENTS, key, event)
    counts = Counter(v["estado"] for v in results.values())
    event["estado"] = "pendiente" if pending else "revisar" if counts["revisar"] else "completado"
    event["actualizadoEn"] = iso()
    db.update(EVENTS, key, event)
    print(f"{path}: FCM aceptados {counts['enviado']}; inválidos {counts['invalido']}; pendientes {counts['pendiente']}; revisar {counts['revisar']}; omitidos {counts['omitido']}")
    return pending or bool(counts["revisar"])


def test_device(db, fcm):
    target = os.environ.get("FCM_UID_PRUEBA", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,128}", target):
        raise SafeError("Falta el secreto FCM_UID_PRUEBA con el ID del documento de tu propio teléfono.")
    doc = db.get("suscriptores_web", target)
    token = doc.get("token") if doc else None
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise SafeError("No se encontró una suscripción web válida para el teléfono de prueba.")
    status, _ = send(fcm, token, "Prueba", "Prueba del nuevo sistema automático de notificaciones de Los Loros.", "los-loros-prueba-" + sha(iso())[:15])
    print("Prueba a un único dispositivo:", status)
    return 0 if status == "enviado" else 1


def main():
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
    info = json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])
    if info.get("project_id") != PROJECT or info.get("client_email") != ACCOUNT:
        raise SafeError("La credencial no pertenece a la cuenta de servicio esperada.")
    db = Store(AuthorizedSession(service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/datastore"])))
    fcm = AuthorizedSession(service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/firebase.messaging"]))
    event_name = os.environ["EVENT_NAME"]
    if event_name == "workflow_dispatch" and os.environ.get("PRUEBA_DISPOSITIVO", "").lower() == "true":
        return test_device(db, fcm)
    discover(db, event_name)
    pending = list(db.pending())
    eligible = [(k, v) for k, v in pending if not v["desde"] or v["desde"] <= today().isoformat()]
    if not eligible:
        print("No hay nuevas publicaciones notificables.")
        return 0
    tokens = subscribers(db)
    print(f"Suscriptores únicos no descartados: {len(tokens)}")
    failed = False
    for key, event in sorted(eligible, key=lambda item: (item[1]["creadoEn"], item[0])):
        failed = process_event(db, fcm, key, event, tokens) or failed
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SafeError as exc:
        print("ERROR:", exc, file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        # Excepciones externas pueden contener credenciales; mostrar solo su tipo.
        print("ERROR técnico:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
