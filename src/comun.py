"""Utilidades compartidas por las Lambdas: DynamoDB y respuestas HTTP.

Modelo de datos (una sola tabla):
  expedienteId (PK) | sk = "META"        -> trámite, descripción, respuestas, última evaluación
  expedienteId (PK) | sk = "DOC#<docId>" -> un documento subido: estado, resultado del análisis
"""
import json
import os
import time
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key

TABLA = boto3.resource("dynamodb").Table(os.environ["TABLA_EXPEDIENTES"])
BUCKET = os.environ["BUCKET_DOCUMENTOS"]
META = "META"
DIAS_RETENCION = int(os.environ.get("DIAS_RETENCION", "7"))


def expira():
    """Fecha (epoch) en que DynamoDB borrará el ítem por TTL; coincide con el borrado de S3."""
    return int(time.time()) + DIAS_RETENCION * 86400


def sk_doc(doc_id):
    return f"DOC#{doc_id}"


def ahora():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def a_dynamo(obj):
    """DynamoDB no acepta float: los convierte a Decimal."""
    return json.loads(json.dumps(obj), parse_float=Decimal)


class _CodificadorDecimal(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, Decimal):
            return int(o) if o % 1 == 0 else float(o)
        return super().default(o)


def a_python(obj):
    """Decimal -> int/float, para trabajar con los datos leídos de DynamoDB."""
    return json.loads(json.dumps(obj, cls=_CodificadorDecimal))


def respuesta(status, cuerpo):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": os.environ.get("ORIGEN_FRONTEND", "*"),
        },
        "body": json.dumps(cuerpo, cls=_CodificadorDecimal, ensure_ascii=False),
    }


def actualizar_item(expediente_id, sk, debe_existir=True, **valores):
    """SET de varios atributos. Con debe_existir no recrea ítems que alguien ya borró."""
    valores = {**valores, "actualizado": ahora()}
    nombres = {f"#k{i}": k for i, k in enumerate(valores)}
    expresion = "SET " + ", ".join(f"#k{i} = :v{i}" for i in range(len(valores)))
    params = dict(
        Key={"expedienteId": expediente_id, "sk": sk},
        UpdateExpression=expresion,
        ExpressionAttributeNames=nombres,
        ExpressionAttributeValues=a_dynamo({f":v{i}": v for i, v in enumerate(valores.values())}),
    )
    if debe_existir:
        params["ConditionExpression"] = "attribute_exists(sk)"
    try:
        TABLA.update_item(**params)
    except TABLA.meta.client.exceptions.ConditionalCheckFailedException:
        print(f"Ítem {expediente_id}/{sk} ya no existe (¿documento eliminado?): se ignora la actualización")


def actualizar_doc(expediente_id, doc_id, estado, **extra):
    actualizar_item(expediente_id, sk_doc(doc_id), estado=estado, **extra)


def leer_expediente(expediente_id):
    """Devuelve (meta, [documentos]) con lectura consistente, o (None, []) si no existe."""
    items, params = [], {"KeyConditionExpression": Key("expedienteId").eq(expediente_id), "ConsistentRead": True}
    while True:
        r = TABLA.query(**params)
        items.extend(r["Items"])
        if "LastEvaluatedKey" not in r:
            break
        params["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    items = a_python(items)
    meta = next((i for i in items if i["sk"] == META), None)
    docs = sorted((i for i in items if i["sk"].startswith("DOC#")), key=lambda d: d.get("creado", ""))
    return meta, docs
