"""Servidor local SIMULADO de la API de Nexora, para desarrollar el frontend sin AWS.

Usa el código real de backend/src (api.py, tramites.py, analisis.py) con DynamoDB y S3 emulados en
memoria (moto). Textract y Bedrock se reemplazan por respuestas de ejemplo:
  - El trámite se identifica por palabras clave ("matricular", "autorización", "certificado", "orden"...).
  - El tipo de documento se deduce del NOMBRE DEL ARCHIVO: cedula.jpg, tarjeta.png, registro_civil.pdf,
    certificado_estudios.pdf, boletin.pdf, eps.pdf, orden.pdf, remision.pdf, historia.pdf, examen.pdf,
    vacunas.jpg, pago.pdf, formulario.pdf. Agregue "borroso" o "retirado" al nombre para simular problemas
    (ej. eps_retirado.pdf, cedula_borrosa.jpg) y "otro" para un nombre que no coincide (tarjeta_otro.png).

Uso:
    pip install "moto[dynamodb,s3]" boto3 jsonschema
    python backend/servidor_local.py            # http://localhost:8000
    # frontend/.env.local -> NEXT_PUBLIC_API_URL=http://localhost:8000
Los datos se pierden al cerrar el servidor.
"""
import json
import os
import re
import sys
import threading
import time
from datetime import date, timedelta
from email.parser import BytesParser
from email.policy import default as politica_email
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PUERTO = int(os.environ.get("PUERTO", "8000"))
os.environ.update(
    AWS_DEFAULT_REGION="us-east-1", AWS_REGION="us-east-1", AWS_ACCESS_KEY_ID="local", AWS_SECRET_ACCESS_KEY="local",
    TABLA_EXPEDIENTES="expedientes-local", BUCKET_DOCUMENTOS="documentos-local", MODELO_BEDROCK="simulado",
    ORIGEN_FRONTEND="*", DIAS_RETENCION="7", AUTH_DESACTIVADA="1",
)
sys.path.insert(0, str(Path(__file__).parent / "src"))

from moto import mock_aws  # noqa: E402

simulacion = mock_aws()
simulacion.start()

import boto3  # noqa: E402

boto3.client("dynamodb").create_table(
    TableName="expedientes-local", BillingMode="PAY_PER_REQUEST",
    AttributeDefinitions=[{"AttributeName": "expedienteId", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}],
    KeySchema=[{"AttributeName": "expedienteId", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
)
boto3.client("s3").create_bucket(Bucket="documentos-local")

import api  # noqa: E402
import tramites  # noqa: E402
from analisis import validar_y_completar  # noqa: E402
from comun import actualizar_doc  # noqa: E402

ARCHIVOS: dict[str, tuple[bytes, str]] = {}
HOY = date.today()


# ---------------------------------------------------------------- IA simulada
def identificar_simulado(texto, model_id, cliente=None, categoria=None):
    t = texto.lower()
    if re.search(r"matricul|inscrib|colegio|cupo", t):
        tid = "matricula_escolar"
    elif re.search(r"autori[zc]", t):
        tid = "autorizacion_servicio_medico"
    elif re.search(r"certificado|constancia|notas|estudi", t):
        tid = "solicitud_certificado_estudios"
    elif re.search(r"orden|m[eé]dic|cita|ex[aá]men|doctor", t):
        tid = "valoracion_medica"
    else:
        tid = None
    if tid is None or (categoria and tramites.TRAMITES[tid]["categoria"] != categoria):
        return {"tramite_id": None, "confianza": "baja", "explicacion": "No reconocimos el trámite en esta categoría (modo simulado).", "respuestas": {}}
    respuestas = {}
    if m := re.search(r"(\d{1,2})\s*a[nñ]os", t):
        respuestas["edad_estudiante"] = m.group(1)
    if re.search(r"otro colegio|traslado|cambiar .*colegio", t):
        respuestas["es_traslado"] = "si"
    if m := re.search(r"\b(preescolar|transici[oó]n|primaria|secundaria|media)\b", t):
        respuestas["grado"] = "preescolar" if m.group(1).startswith("transi") else m.group(1)
    return {
        "tramite_id": tid, "confianza": "alta",
        "explicacion": f"(Simulado) Por su descripción, corresponde a: {tramites.TRAMITES[tid]['nombre'].lower()}.",
        "respuestas": tramites.normalizar_respuestas(tid, respuestas),
    }


def recomendacion_simulada(evaluacion, model_id=None, cliente=None):
    time.sleep(0.8)
    return tramites.recomendacion_basica(evaluacion)


tramites.identificar_tramite = identificar_simulado
tramites.generar_recomendacion = recomendacion_simulada

# Datos de ejemplo por tipo de documento (todos ficticios)
EJEMPLOS = {
    "cedula_ciudadania": {"numero_documento": "1.020.304.050", "nombres": "JUAN CARLOS", "apellidos": "PEREZ GOMEZ", "fecha_nacimiento": "1988-03-14", "fecha_expedicion": "2006-04-02", "lugar_expedicion": "BOGOTA D.C."},
    "tarjeta_identidad": {"numero_documento": "1.012.345.678", "nombres": "SOFIA", "apellidos": "RUIZ LOPEZ", "fecha_nacimiento": "2017-05-20", "fecha_expedicion": "2024-06-11"},
    "registro_civil_nacimiento": {"nombres": "SOFIA", "apellidos": "RUIZ LOPEZ", "fecha_nacimiento": "2017-05-20", "nuip": "1012345678", "lugar_nacimiento": "MEDELLIN", "nombre_madre": "MARTA LUCIA LOPEZ", "nombre_padre": "ANDRES RUIZ"},
    "certificado_estudios": {"nombres": "SOFIA", "apellidos": "RUIZ LOPEZ", "institucion_educativa": "COLEGIO SAN JOSE", "programa_academico": "EDUCACION BASICA PRIMARIA", "periodo_academico": "2025", "fecha_expedicion": "2025-11-28"},
    "boletin_notas": {"nombres": "SOFIA", "apellidos": "RUIZ LOPEZ", "institucion_educativa": "COLEGIO SAN JOSE", "grado": "SEGUNDO", "periodo_academico": "CUARTO PERIODO", "ano_lectivo": "2025"},
    "certificado_afiliacion_eps": {"nombre_afiliado": "JUAN CARLOS PEREZ GOMEZ", "numero_documento_afiliado": "1020304050", "entidad_eps": "EPS SALUD TOTAL", "estado_afiliacion": "ACTIVO", "regimen": "CONTRIBUTIVO", "fecha_expedicion": (HOY - timedelta(days=4)).isoformat()},
    "carne_vacunacion": {"nombre_paciente": "SOFIA RUIZ LOPEZ", "vacunas_registradas": "BCG, POLIO, DPT, TRIPLE VIRAL", "fecha_nacimiento": "2017-05-20"},
    "concepto_medico": {"nombre_paciente": "SOFIA RUIZ LOPEZ", "condicion_o_diagnostico": "ASMA LEVE", "profesional_tratante": "DR. LUIS MORA", "fecha_emision": "2026-10-03"},
    "historia_clinica": {"nombre_paciente": "JUAN CARLOS PEREZ GOMEZ", "numero_documento_paciente": "1020304050", "fecha_atencion": "2026-09-15", "institucion_prestadora": "CLINICA DEL NORTE", "diagnostico": "GONALGIA DERECHA"},
    "resultados_examenes": {"nombre_paciente": "JUAN CARLOS PEREZ GOMEZ", "numero_documento_paciente": "1020304050", "tipo_examen": "RADIOGRAFIA DE RODILLA", "fecha_examen": "2026-09-20", "laboratorio_o_institucion": "IMAGENES DIAGNOSTICAS SAS"},
    "remision_medica": {"nombre_paciente": "JUAN CARLOS PEREZ GOMEZ", "numero_documento_paciente": "1020304050", "especialidad_o_servicio_destino": "ORTOPEDIA", "motivo_remision": "DOLOR PERSISTENTE EN RODILLA", "profesional_remitente": "DRA. ANA GIL", "fecha_emision": "2026-11-20"},
    "orden_medica": {"nombre_paciente": "JUAN CARLOS PEREZ GOMEZ", "numero_documento_paciente": "1020304050", "servicio_o_procedimiento": "RESONANCIA MAGNETICA DE RODILLA", "profesional_tratante": "DRA. ANA GIL", "fecha_emision": "2026-12-01", "codigo_cups": "883522"},
    "comprobante_pago": {"valor": "$ 25.000", "fecha_pago": (HOY - timedelta(days=1)).isoformat(), "referencia_o_numero": "PSE-884512", "nombre_pagador": "JUAN CARLOS PEREZ", "concepto": "CERTIFICADO DE NOTAS"},
    "formulario_solicitud": {"nombre_solicitante": "JUAN CARLOS PEREZ GOMEZ", "numero_documento": "1020304050", "tipo_solicitud": "CERTIFICADO DE NOTAS", "fecha_solicitud": HOY.isoformat()},
}
PALABRAS = [
    (r"cedula|cédula|\bcc\b", "cedula_ciudadania"), (r"tarjeta|\bti\b", "tarjeta_identidad"),
    (r"registro", "registro_civil_nacimiento"), (r"certificado.?(de.?)?estudio|notas", "certificado_estudios"),
    (r"boletin|boletín", "boletin_notas"), (r"eps|afiliaci", "certificado_afiliacion_eps"),
    (r"vacun|carn", "carne_vacunacion"), (r"concepto|diagnostico", "concepto_medico"),
    (r"historia", "historia_clinica"), (r"examen|laboratorio|resultado", "resultados_examenes"),
    (r"remisi", "remision_medica"), (r"orden", "orden_medica"), (r"pago|recibo", "comprobante_pago"),
    (r"formulario", "formulario_solicitud"),
]


def analizar_simulado(expediente_id, doc_id, nombre):
    """Simula Textract + Bedrock con tiempos realistas."""
    time.sleep(1.2)
    actualizar_doc(expediente_id, doc_id, "EXTRAYENDO", textractJobId="simulado")
    time.sleep(1.8)
    actualizar_doc(expediente_id, doc_id, "ANALIZANDO")
    time.sleep(2.0)
    n = nombre.lower()
    tipo = next((t for patron, t in PALABRAS if re.search(patron, n)), "desconocido")
    campos = dict(EJEMPLOS.get(tipo, {}))
    if "retirad" in n and "estado_afiliacion" in campos:
        campos["estado_afiliacion"] = "RETIRADO"
    if "otro" in n:
        for clave in ("apellidos", "nombre_paciente", "numero_documento_paciente"):
            if clave in campos:
                campos[clave] = {"apellidos": "MARTINEZ DIAZ", "nombre_paciente": "PEDRO MARTINEZ", "numero_documento_paciente": "79111222"}[clave]
    confianza = 55 if "borros" in n else 97
    lineas = [{"texto": f"{k.upper()} {v}", "pagina": 1, "confianza": confianza} for k, v in campos.items()]
    extraido = {"paginas": 1, "lineas": lineas, "pares": []}
    salida = {
        "tipo_documento": tipo, "confianza_tipo": "alta" if tipo != "desconocido" else "baja",
        "campos": [{"nombre": k, "valor": v, "evidencia": f"{k.upper()} {v}", "confianza": "alta"} for k, v in campos.items()],
        "recomendaciones": [],
    }
    resultado = validar_y_completar(salida, extraido)
    key = f"resultados/{expediente_id}/{doc_id}/textract.json"
    bloques = [{"Id": str(i), "BlockType": "LINE", "Text": l["texto"], "Page": 1, "Confidence": confianza} for i, l in enumerate(lineas)]
    boto3.client("s3").put_object(Bucket="documentos-local", Key=key, Body=json.dumps(bloques).encode())
    actualizar_doc(expediente_id, doc_id, "ANALIZADO", resultado=resultado, paginas=1, textractS3=key)


# Las URL prefirmadas apuntan a este mismo servidor
api.s3.generate_presigned_post = lambda Bucket, Key, **kw: {
    "url": f"http://localhost:{PUERTO}/_subir", "fields": {"key": Key, **(kw.get("Fields") or {})},
}
api.s3.generate_presigned_url = lambda op, Params, **kw: f"http://localhost:{PUERTO}/_archivo?key={Params['Key']}"

# ---------------------------------------------------------------- servidor HTTP
RUTAS = [(m, r, re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", r) + "$")) for m, r in api.RUTAS]


class Manejador(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type,Authorization")

    def _enviar(self, status, cuerpo=b"", tipo="application/json"):
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_OPTIONS(self):
        self._enviar(204)

    def _leer(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def _api(self, metodo):
        url = urlparse(self.path)
        ruta = url.path.rstrip("/") or "/"
        consulta = {k: v[0] for k, v in parse_qs(url.query).items()} or None
        cuerpo = self._leer() if metodo in ("POST", "PUT") else b""
        for m, recurso, patron in RUTAS:
            if m == metodo and (coincide := patron.match(ruta)):
                evento = {"httpMethod": m, "resource": recurso, "pathParameters": coincide.groupdict() or None,
                          "queryStringParameters": consulta, "body": cuerpo.decode() if cuerpo else None}
                r = api.handler(evento, None)
                return self._enviar(r["statusCode"], r["body"].encode())
        self._enviar(404, b'{"error": "Ruta no encontrada"}')

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/_archivo":
            datos, tipo = ARCHIVOS.get(parse_qs(url.query).get("key", [""])[0], (b"No encontrado", "text/plain"))
            return self._enviar(200, datos, tipo)
        self._api("GET")

    def do_PUT(self):
        self._api("PUT")

    def do_DELETE(self):
        self._api("DELETE")

    def do_POST(self):
        if self.path.startswith("/_subir"):
            mensaje = BytesParser(policy=politica_email).parsebytes(
                f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode() + self._leer())
            campos, archivo = {}, None
            for parte in mensaje.iter_parts():
                nombre = parte.get_param("name", header="content-disposition")
                if nombre == "file":
                    archivo = (parte.get_payload(decode=True), parte.get_content_type(), parte.get_filename() or "archivo")
                else:
                    campos[nombre] = parte.get_content()
            key = campos.get("key", "")
            _, expediente_id, doc_id, _ = key.split("/", 3)
            ARCHIVOS[key] = (archivo[0], archivo[1]) if archivo else (b"", "text/plain")
            threading.Thread(target=analizar_simulado, args=(expediente_id, doc_id, archivo[2] if archivo else key), daemon=True).start()
            return self._enviar(204)
        self._api("POST")

    def log_message(self, formato, *args):
        print(f"  {self.command} {self.path} → {args[1] if len(args) > 1 else ''}")


if __name__ == "__main__":
    print(f"API simulada de Docuvia en http://localhost:{PUERTO}  (Ctrl+C para salir)")
    ThreadingHTTPServer(("0.0.0.0", PUERTO), Manejador).serve_forever()
