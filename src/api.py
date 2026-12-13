"""API de Docuvia (una sola Lambda con un enrutador sencillo).

El ciudadano NO inicia sesión: accede a su expediente con el ID (UUID imposible de adivinar) que
recibe al crearlo. Las rutas marcadas [R] son solo para revisores: exigen el ID token de Cognito
(autorizador de API Gateway) y pertenecer al grupo "revisores".

GET    /yo                                     [R] usuario actual {sub, email, revisor}
GET    /tramites?categoria=                        categorías + catálogo (filtrado si se da categoría)
GET    /tipos-documento                        [R] tipos de documento (para reasignar en el panel)
POST   /tramites/identificar                       {texto, categoria?} -> trámite + respuestas + checklist preliminar
POST   /expedientes                                {tramiteId, descripcion?, respuestas?}
GET    /expedientes?categoria=                 [R] lista para el panel, filtrada por categoría
GET    /expedientes/{id}                           expediente + documentos + evaluación (polling)
PUT    /expedientes/{id}                           {respuestas} -> recalcula qué requisitos aplican
POST   /expedientes/{id}/documentos                {nombreArchivo, tipoContenido} -> URL de carga
PUT    /expedientes/{id}/documentos/{docId}    [R] {tipo_documento?, campos?} corrección humana
DELETE /expedientes/{id}/documentos/{docId}        quitar un documento
GET    /expedientes/{id}/documentos/{docId}/archivo enlace temporal para ver el archivo original
POST   /expedientes/{id}/evaluar                   evaluación + recomendación redactada por Bedrock
"""
import json
import os
import re
import uuid

import boto3
from botocore.config import Config

import tramites
from analisis import TIPOS, aplicar_correccion, parsear_textract
from comun import (BUCKET, META, TABLA, a_dynamo, actualizar_doc, actualizar_item, ahora, expira,
                   leer_expediente, respuesta, sk_doc)

TIPOS_PERMITIDOS = {"application/pdf", "image/jpeg", "image/png", "image/tiff"}
MAX_BYTES = 10 * 1024 * 1024
MAX_DOCUMENTOS = 15
MODELO = os.environ["MODELO_BEDROCK"]
GRUPO_REVISORES = os.environ.get("GRUPO_REVISORES", "revisores")

# Cliente regional + firma v4: evita redirecciones 307 que rompen CORS con buckets nuevos
s3 = boto3.client("s3", region_name=os.environ["AWS_REGION"],
                  config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
bedrock = boto3.client("bedrock-runtime")


class ErrorApi(Exception):
    def __init__(self, status, mensaje):
        super().__init__(mensaje)
        self.status = status


def _usuario(event):
    """Revisor que validó el autorizador de Cognito (claims del ID token), o None si es un ciudadano."""
    claims = ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}
    if not claims:
        if os.environ.get("AUTH_DESACTIVADA") == "1":  # solo servidor_local.py
            return {"sub": "local", "email": "local@docuvia.dev", "revisor": True}
        return None
    grupos = claims.get("cognito:groups") or ""
    if isinstance(grupos, str):  # llega como "revisores" o "[revisores, otro]"
        grupos = [g for g in re.split(r"[\[\],\s]+", grupos) if g]
    return {"sub": claims["sub"], "email": claims.get("email"), "revisor": GRUPO_REVISORES in grupos}


def _solo_revisor(usuario):
    if not usuario:
        raise ErrorApi(401, "Debe iniciar sesión como revisor")
    if not usuario["revisor"]:
        raise ErrorApi(403, "Su cuenta no pertenece al grupo de revisores")


def _parametro(event, nombre):
    return ((event.get("queryStringParameters") or {}).get(nombre) or "").strip() or None


def _cuerpo(event):
    try:
        return json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        raise ErrorApi(400, "El cuerpo debe ser JSON")


def _expediente(expediente_id, usuario):
    meta, docs = leer_expediente(expediente_id)
    if not meta:
        raise ErrorApi(404, "Expediente no encontrado")
    return meta, docs


def _doc_publico(d):
    return {k: d.get(k) for k in ("docId", "nombreArchivo", "estado", "error", "resultado", "creado", "actualizado")}


def _vista(meta, docs, evaluacion=None):
    evaluacion = evaluacion or tramites.evaluar_expediente(meta["tramiteId"], meta.get("respuestas", {}), docs)
    return {
        "expediente": {k: v for k, v in meta.items() if k != "sk"},
        "tramite": tramites.publico(meta["tramiteId"]),
        "documentos": [_doc_publico(d) for d in docs],
        "evaluacion": evaluacion,
    }


# ---------------------------------------------------------------- trámites
def yo(event, usuario):
    _solo_revisor(usuario)
    return 200, usuario


def listar_tramites(event, usuario):
    categoria = tramites.validar_categoria(_parametro(event, "categoria"))
    return 200, {"categorias": tramites.categorias(), "tramites": tramites.catalogo(categoria)}


def listar_tipos_documento(event, usuario):
    _solo_revisor(usuario)
    tipos = [
        {"id": tid, "nombre": t["nombre"], "categoria": t["categoria"],
         "campos": [{"nombre": n, **c} for n, c in t["campos"].items()]}
        for tid, t in TIPOS.items()
    ]
    return 200, {"tipos": tipos}


def identificar(event, usuario):
    body = _cuerpo(event)
    categoria = tramites.validar_categoria(body.get("categoria"))
    r = tramites.identificar_tramite(body.get("texto"), MODELO, bedrock, categoria=categoria)
    if not r["tramite_id"]:
        return 200, {**r, "tramites_disponibles": tramites.catalogo(categoria)}
    # Checklist preliminar: lo que va a necesitar, antes de subir nada
    preliminar = tramites.evaluar_expediente(r["tramite_id"], r["respuestas"], [])
    return 200, {**r, "tramite": tramites.publico(r["tramite_id"]), "evaluacion": preliminar}


# ---------------------------------------------------------------- expedientes
def crear_expediente(event, usuario):
    body = _cuerpo(event)
    tid = body.get("tramiteId")
    if tid not in tramites.TRAMITES:
        raise ErrorApi(400, f"tramiteId debe ser uno de {list(tramites.TRAMITES)}")
    expediente_id = str(uuid.uuid4())
    meta = {
        "expedienteId": expediente_id, "sk": META, "tramiteId": tid,
        "descripcion": (body.get("descripcion") or "")[:1000],
        "respuestas": tramites.normalizar_respuestas(tid, body.get("respuestas")),
        "creado": ahora(), "actualizado": ahora(), "expira": expira(),
        "categoria": tramites.TRAMITES[tid]["categoria"],
    }
    TABLA.put_item(Item=a_dynamo(meta))
    return 201, _vista(meta, [])


def listar_expedientes(event, usuario):
    _solo_revisor(usuario)
    categoria = tramites.validar_categoria(_parametro(event, "categoria"))
    params = {"FilterExpression": "sk = :m", "ExpressionAttributeValues": {":m": META}}
    items = []
    while True:
        r = TABLA.scan(**params)
        items.extend(r["Items"])
        if "LastEvaluatedKey" not in r:
            break
        params["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    resumen = [
        {"expedienteId": i["expedienteId"], "tramiteId": i["tramiteId"],
         "tramite": tramites.TRAMITES.get(i["tramiteId"], {}).get("nombre"),
         "categoria": tramites.TRAMITES.get(i["tramiteId"], {}).get("categoria"),
         "descripcion": i.get("descripcion"), "creado": i.get("creado"), "actualizado": i.get("actualizado"),

         "estado": (i.get("ultimaEvaluacion") or {}).get("estado")}
        for i in items
    ]
    if categoria:
        resumen = [x for x in resumen if x["categoria"] == categoria]
    resumen.sort(key=lambda x: x["creado"] or "", reverse=True)
    return 200, {"expedientes": resumen}


def obtener_expediente(event, usuario):
    meta, docs = _expediente(event["pathParameters"]["id"], usuario)
    return 200, _vista(meta, docs)


def actualizar_respuestas(event, usuario):
    expediente_id = event["pathParameters"]["id"]
    meta, docs = _expediente(expediente_id, usuario)
    nuevas = tramites.normalizar_respuestas(meta["tramiteId"], _cuerpo(event).get("respuestas"))
    meta["respuestas"] = {**meta.get("respuestas", {}), **nuevas}
    actualizar_item(expediente_id, META, respuestas=meta["respuestas"])
    return 200, _vista(meta, docs)


# ---------------------------------------------------------------- documentos
def crear_documento(event, usuario):
    expediente_id = event["pathParameters"]["id"]
    _, docs = _expediente(expediente_id, usuario)
    if len(docs) >= MAX_DOCUMENTOS:
        raise ErrorApi(400, f"Máximo {MAX_DOCUMENTOS} documentos por expediente")
    body = _cuerpo(event)
    tipo = body.get("tipoContenido")
    if tipo not in TIPOS_PERMITIDOS:
        raise ErrorApi(400, f"tipoContenido debe ser uno de {sorted(TIPOS_PERMITIDOS)}")

    doc_id = uuid.uuid4().hex[:12]  # corto: el JobTag de Textract admite máximo 64 caracteres
    nombre = body.get("nombreArchivo") or "documento"
    key = f"uploads/{expediente_id}/{doc_id}/{re.sub(r'[^A-Za-z0-9._-]', '_', nombre)[:100]}"
    TABLA.put_item(Item={"expedienteId": expediente_id, "sk": sk_doc(doc_id), "docId": doc_id,
                         "estado": "PENDIENTE_CARGA", "nombreArchivo": nombre, "archivoS3": key,
                         "creado": ahora(), "actualizado": ahora(), "expira": expira()})
    carga = s3.generate_presigned_post(
        Bucket=BUCKET, Key=key, Fields={"Content-Type": tipo},
        Conditions=[{"Content-Type": tipo}, ["content-length-range", 1, MAX_BYTES]], ExpiresIn=300,
    )
    return 201, {"docId": doc_id, "carga": carga}


def _buscar_doc(docs, doc_id):
    doc = next((d for d in docs if d["docId"] == doc_id), None)
    if not doc:
        raise ErrorApi(404, "Documento no encontrado")
    return doc


def corregir_documento(event, usuario):
    _solo_revisor(usuario)
    expediente_id, doc_id = event["pathParameters"]["id"], event["pathParameters"]["docId"]
    meta, docs = _expediente(expediente_id, usuario)
    doc = _buscar_doc(docs, doc_id)
    if doc.get("estado") != "ANALIZADO":
        raise ErrorApi(409, "El documento aún no ha sido analizado")
    body = _cuerpo(event)
    crudo = s3.get_object(Bucket=BUCKET, Key=doc["textractS3"])["Body"].read()
    try:
        nuevo = aplicar_correccion(doc["resultado"], body, parsear_textract(json.loads(crudo)))
    except ValueError as e:
        raise ErrorApi(400, str(e))
    correcciones = doc.get("correcciones", []) + [{**body, "fecha": ahora()}]
    actualizar_doc(expediente_id, doc_id, "ANALIZADO", resultado=nuevo, correcciones=correcciones)
    doc.update(resultado=nuevo, correcciones=correcciones)
    return 200, _vista(meta, docs)


def eliminar_documento(event, usuario):
    expediente_id, doc_id = event["pathParameters"]["id"], event["pathParameters"]["docId"]
    meta, docs = _expediente(expediente_id, usuario)
    doc = _buscar_doc(docs, doc_id)
    TABLA.delete_item(Key={"expedienteId": expediente_id, "sk": sk_doc(doc_id)})
    if doc.get("archivoS3"):
        s3.delete_object(Bucket=BUCKET, Key=doc["archivoS3"])
    docs.remove(doc)
    return 200, _vista(meta, docs)


def ver_archivo(event, usuario):
    expediente_id, doc_id = event["pathParameters"]["id"], event["pathParameters"]["docId"]
    _, docs = _expediente(expediente_id, usuario)
    doc = _buscar_doc(docs, doc_id)
    url = s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": BUCKET, "Key": doc["archivoS3"], "ResponseContentDisposition": "inline"},
        ExpiresIn=300,
    )
    return 200, {"url": url, "expiraEnSegundos": 300}


def evaluar(event, usuario):
    expediente_id = event["pathParameters"]["id"]
    meta, docs = _expediente(expediente_id, usuario)
    evaluacion = tramites.evaluar_expediente(meta["tramiteId"], meta.get("respuestas", {}), docs)
    evaluacion["recomendacion"] = tramites.generar_recomendacion(evaluacion, MODELO, bedrock)
    meta["ultimaEvaluacion"] = {"fecha": ahora(), "estado": evaluacion["estado"],
                                "etiqueta": evaluacion["etiqueta"], "recomendacion": evaluacion["recomendacion"]}
    actualizar_item(expediente_id, META, ultimaEvaluacion=meta["ultimaEvaluacion"])
    return 200, _vista(meta, docs, evaluacion)


# ---------------------------------------------------------------- enrutador
RUTAS = {
    ("GET", "/yo"): yo,
    ("GET", "/tramites"): listar_tramites,
    ("GET", "/tipos-documento"): listar_tipos_documento,
    ("POST", "/tramites/identificar"): identificar,
    ("POST", "/expedientes"): crear_expediente,
    ("GET", "/expedientes"): listar_expedientes,
    ("GET", "/expedientes/{id}"): obtener_expediente,
    ("PUT", "/expedientes/{id}"): actualizar_respuestas,
    ("POST", "/expedientes/{id}/documentos"): crear_documento,
    ("PUT", "/expedientes/{id}/documentos/{docId}"): corregir_documento,
    ("DELETE", "/expedientes/{id}/documentos/{docId}"): eliminar_documento,
    ("GET", "/expedientes/{id}/documentos/{docId}/archivo"): ver_archivo,
    ("POST", "/expedientes/{id}/evaluar"): evaluar,
}


def handler(event, context):
    funcion = RUTAS.get((event.get("httpMethod"), event.get("resource")))
    if not funcion:
        return respuesta(404, {"error": "Ruta no encontrada"})
    try:
        status, cuerpo = funcion(event, _usuario(event))
        return respuesta(status, cuerpo)
    except ErrorApi as e:
        return respuesta(e.status, {"error": str(e)})
    except ValueError as e:
        return respuesta(400, {"error": str(e)})
    except Exception as e:
        print(f"ERROR en {event.get('httpMethod')} {event.get('resource')}: {e!r}")
        return respuesta(500, {"error": "Error interno"})
