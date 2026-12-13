"""Disparada por S3 al subir un archivo a uploads/: lanza Textract asíncrono."""
import os
from urllib.parse import unquote_plus

import boto3

from comun import actualizar_doc

textract = boto3.client("textract")
TEMA = os.environ["TEMA_TEXTRACT_ARN"]
ROL = os.environ["ROL_TEXTRACT_ARN"]


def handler(event, context):
    for registro in event["Records"]:
        bucket = registro["s3"]["bucket"]["name"]
        key = unquote_plus(registro["s3"]["object"]["key"])  # S3 envía la clave codificada
        _, expediente_id, doc_id, _ = key.split("/", 3)       # uploads/{expediente}/{doc}/{archivo}
        try:
            r = textract.start_document_analysis(
                DocumentLocation={"S3Object": {"Bucket": bucket, "Name": key}},
                FeatureTypes=["FORMS"],
                JobTag=f"{expediente_id}.{doc_id}",  # vuelve en la notificación de SNS (máx. 64 caracteres)
                NotificationChannel={"SNSTopicArn": TEMA, "RoleArn": ROL},
            )
            actualizar_doc(expediente_id, doc_id, "EXTRAYENDO", textractJobId=r["JobId"])
            print(f"Textract iniciado: {expediente_id}/{doc_id} job={r['JobId']}")
        except Exception as e:  # no relanzamos: evitaría reintentos que no van a funcionar
            print(f"ERROR iniciando Textract para {expediente_id}/{doc_id}: {e}")
            actualizar_doc(expediente_id, doc_id, "ERROR", error=f"Textract: {str(e)[:500]}")
