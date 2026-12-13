"""API de Nexora (una sola Lambda con un enrutador sencillo).

GET    /tramites                                   catálogo
POST   /tramites/identificar                       {texto} -> trámite + respuestas + checklist preliminar
POST   /expedientes                                {tramiteId, descripcion?, respuestas?}
GET    /expedientes                                lista (para el dashboard)
GET    /expedientes/{id}                           expediente + documentos + evaluación (polling)
PUT    /expedientes/{id}                           {respuestas} -> recalcula qué requisitos aplican
POST   /expedientes/{id}/documentos                {nombreArchivo, tipoContenido} -> URL de carga
PUT    /expedientes/{id}/documentos/{docId}        {tipo_documento?, campos?} corrección humana
DELETE /expedientes/{id}/documentos/{docId}        quitar un documento
POST   /expedientes/{id}/evaluar                   evaluación + recomendación redactada por Bedrock
"""
import json
import os
import re
import uuid

import boto3
from botocore.config import Config

import tramites
from analisis import aplicar_correccion, parsear_textract
from comun import (BUCKET, META, TABLA, a_dynamo, actualizar_doc, actualizar_item, ahora, expira,
                   leer_expediente, respuesta, sk_doc)

TIPOS_PERMITIDOS = {"application/pdf", "image/jpeg", "image/png", "image/tiff"}
MAX_BYTES = 10 * 1024 * 1024
MAX_DOCUMENTOS = 15
MODELO = os.environ["MODELO_BEDROCK"]

# Cliente regional + firma v4: evita redirecciones 307 que rompen CORS con buckets nuevos
s3 = boto3.client("s3", region_name=os.environ["AWS_REGION"],
                  config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
bedrock = boto3.client("bedrock-runtime")


class ErrorApi(Exception):
    def __init__(self, status, mensaje):
        super().__init__(mensaje)
        self.status = status


def _cuerpo(event):
    try:
        return json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        raise ErrorApi(400, "El cuerpo debe ser JSON")


def _expediente(expediente_id):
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
def listar_tramites(event, _):
    return 200, {"tramites": tramites.catalogo()}


def identificar(event, _):
    body = _cuerpo(event)
    r = tramites.identificar_tramite(body.get("texto"), MODELO, bedrock)
    if not r["tramite_id"]:
        return 200, {**r, "tramites_disponibles": tramites.catalogo()}
    # Checklist preliminar: lo que va a necesitar, antes de subir nada
    preliminar = tramites.evaluar_expediente(r["tramite_id"], r["respuestas"], [])
    return 200, {**r, "tramite": tramites.publico(r["tramite_id"]), "evaluacion": preliminar}


# ---------------------------------------------------------------- expedientes
def crear_expediente(event, _):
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
    }
    TABLA.put_item(Item=a_dynamo(meta))
    return 201, _vista(meta, [])


def listar_expedientes(event, _):
    items, params = [], {"FilterExpression": "sk = :m", "ExpressionAttributeValues": {":m": META}}
    while True:
        r = TABLA.scan(**params)
        items.extend(r["Items"])
        if "LastEvaluatedKey" not in r:
            break
        params["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    resumen = [
        {"expedienteId": i["expedienteId"], "tramiteId": i["tramiteId"],
         "tramite": tramites.TRAMITES.get(i["tramiteId"], {}).get("nombre"),
         "descripcion": i.get("descripcion"), "creado": i.get("creado"), "actualizado": i.get("actualizado"),
         "estado": (i.get("ultimaEvaluacion") or {}).get("estado")}
        for i in items
    ]
    resumen.sort(key=lambda x: x["creado"] or "", reverse=True)
    return 200, {"expedientes": resumen}


def obtener_expediente(event, _):
    meta, docs = _expediente(event["pathParameters"]["id"])
    return 200, _vista(meta, docs)


def actualizar_respuestas(event, _):
    expediente_id = event["pathParameters"]["id"]
    meta, docs = _expediente(expediente_id)
    nuevas = tramites.normalizar_respuestas(meta["tramiteId"], _cuerpo(event).get("respuestas"))
    meta["respuestas"] = {**meta.get("respuestas", {}), **nuevas}
    actualizar_item(expediente_id, META, respuestas=meta["respuestas"])
    return 200, _vista(meta, docs)


# ---------------------------------------------------------------- documentos
def crear_documento(event, _):
    expediente_id = event["pathParameters"]["id"]
    _, docs = _expediente(expediente_id)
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


def corregir_documento(event, _):
    expediente_id, doc_id = event["pathParameters"]["id"], event["pathParameters"]["docId"]
    meta, docs = _expediente(expediente_id)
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


def eliminar_documento(event, _):
    expediente_id, doc_id = event["pathParameters"]["id"], event["pathParameters"]["docId"]
    meta, docs = _expediente(expediente_id)
    doc = _buscar_doc(docs, doc_id)
    TABLA.delete_item(Key={"expedienteId": expediente_id, "sk": sk_doc(doc_id)})
    if doc.get("archivoS3"):
        s3.delete_object(Bucket=BUCKET, Key=doc["archivoS3"])
    docs.remove(doc)
    return 200, _vista(meta, docs)


def evaluar(event, _):
    expediente_id = event["pathParameters"]["id"]
    meta, docs = _expediente(expediente_id)
    evaluacion = tramites.evaluar_expediente(meta["tramiteId"], meta.get("respuestas", {}), docs)
    evaluacion["recomendacion"] = tramites.generar_recomendacion(evaluacion, MODELO, bedrock)
    meta["ultimaEvaluacion"] = {"fecha": ahora(), "estado": evaluacion["estado"],
                                "etiqueta": evaluacion["etiqueta"], "recomendacion": evaluacion["recomendacion"]}
    actualizar_item(expediente_id, META, ultimaEvaluacion=meta["ultimaEvaluacion"])
    return 200, _vista(meta, docs, evaluacion)


# ---------------------------------------------------------------- enrutador
RUTAS = {
    ("GET", "/tramites"): listar_tramites,
    ("POST", "/tramites/identificar"): identificar,
    ("POST", "/expedientes"): crear_expediente,
    ("GET", "/expedientes"): listar_expedientes,
    ("GET", "/expedientes/{id}"): obtener_expediente,
    ("PUT", "/expedientes/{id}"): actualizar_respuestas,
    ("POST", "/expedientes/{id}/documentos"): crear_documento,
    ("PUT", "/expedientes/{id}/documentos/{docId}"): corregir_documento,
    ("DELETE", "/expedientes/{id}/documentos/{docId}"): eliminar_documento,
    ("POST", "/expedientes/{id}/evaluar"): evaluar,
}


def handler(event, context):
    funcion = RUTAS.get((event.get("httpMethod"), event.get("resource")))
    if not funcion:
        return respuesta(404, {"error": "Ruta no encontrada"})
    try:
        status, cuerpo = funcion(event, context)
        return respuesta(status, cuerpo)
    except ErrorApi as e:
        return respuesta(e.status, {"error": str(e)})
    except ValueError as e:
        return respuesta(400, {"error": str(e)})
    except Exception as e:
        print(f"ERROR en {event.get('httpMethod')} {event.get('resource')}: {e!r}")
        return respuesta(500, {"error": "Error interno"})
