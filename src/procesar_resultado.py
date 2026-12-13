"""Disparada por SNS cuando Textract termina: recupera el texto, llama a Bedrock y guarda el documento."""
import json
import os

import boto3

from analisis import analizar_documento, obtener_bloques_textract, parsear_textract
from comun import BUCKET, actualizar_doc

textract = boto3.client("textract")
bedrock = boto3.client("bedrock-runtime")
s3 = boto3.client("s3")
MODELO = os.environ["MODELO_BEDROCK"]


def handler(event, context):
    for registro in event["Records"]:
        mensaje = json.loads(registro["Sns"]["Message"])
        expediente_id, doc_id = mensaje["JobTag"].split(".", 1)
        if mensaje["Status"] not in ("SUCCEEDED", "PARTIAL_SUCCESS"):
            actualizar_doc(expediente_id, doc_id, "ERROR", error=f"Textract terminó en {mensaje['Status']}")
            continue
        try:
            actualizar_doc(expediente_id, doc_id, "ANALIZANDO")
            bloques = obtener_bloques_textract(textract, mensaje["JobId"])

            # El JSON crudo va a S3 (DynamoDB tiene límite de 400 KB por ítem)
            key_crudo = f"resultados/{expediente_id}/{doc_id}/textract.json"
            s3.put_object(Bucket=BUCKET, Key=key_crudo, Body=json.dumps(bloques).encode())

            extraido = parsear_textract(bloques)
            resultado = analizar_documento(extraido, MODELO, bedrock)
            actualizar_doc(expediente_id, doc_id, "ANALIZADO", resultado=resultado,
                           paginas=extraido["paginas"], textractS3=key_crudo)
            print(f"{expediente_id}/{doc_id}: {resultado['tipo_documento']}, faltantes={resultado['faltantes']}")
        except Exception as e:
            print(f"ERROR procesando {expediente_id}/{doc_id}: {e}")
            actualizar_doc(expediente_id, doc_id, "ERROR", error=str(e)[:500])
