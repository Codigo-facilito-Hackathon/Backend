"""Lógica compartida de análisis: Textract -> texto limpio -> Bedrock -> validación.

Lo usan tanto el script de prueba local (prueba_fase1.py) como la Lambda
procesar_resultado.py, para que el prompt que ajusten en la prueba sea el mismo
que corre en producción.
"""
import json
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import boto3
from jsonschema import Draft202012Validator

CONFIG = json.loads((Path(__file__).parent / "config_documentos.json").read_text(encoding="utf-8"))
TIPOS = CONFIG["documentos"]
NIVELES = ["alta", "media", "baja"]
UMBRAL_CONFIANZA_TEXTRACT = 80.0  # por debajo de esto, el campo se marca para revisión
MAX_CARACTERES_PROMPT = 60000
UMBRAL_LEGIBILIDAD = 85.0  # confianza promedio del OCR para "documento_legible"
ZONA_COLOMBIA = timezone(timedelta(hours=-5))

# ---------------------------------------------------------------------------
# Esquema de salida que se le exige a Bedrock (vía tool use)
# ---------------------------------------------------------------------------
ESQUEMA_SALIDA = {
    "type": "object",
    "properties": {
        "tipo_documento": {"type": "string", "enum": list(TIPOS.keys()) + ["desconocido"]},
        "confianza_tipo": {"type": "string", "enum": NIVELES},
        "campos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "nombre": {"type": "string"},
                    "valor": {"type": ["string", "null"]},
                    "evidencia": {
                        "type": ["string", "null"],
                        "description": "Fragmento literal del texto del documento donde aparece el valor",
                    },
                    "confianza": {"type": "string", "enum": NIVELES},
                },
                "required": ["nombre", "valor", "evidencia", "confianza"],
            },
        },
        "recomendaciones": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["tipo_documento", "confianza_tipo", "campos", "recomendaciones"],
}
_VALIDADOR = Draft202012Validator(ESQUEMA_SALIDA)

SISTEMA = (
    "Eres un analista que revisa documentos para armar expedientes. "
    "Recibes texto extraído por OCR, que puede tener errores. "
    "Nunca inventes valores: si un dato no aparece en el texto, devuélvelo como null. "
    "Responde únicamente usando la herramienta registrar_analisis."
)


# ---------------------------------------------------------------------------
# 1. Textract
# ---------------------------------------------------------------------------
def obtener_bloques_textract(cliente_textract, job_id):
    """Recupera TODOS los bloques de un trabajo asíncrono (recorre NextToken)."""
    bloques, token = [], None
    while True:
        params = {"JobId": job_id, "MaxResults": 1000}
        if token:
            params["NextToken"] = token
        r = cliente_textract.get_document_analysis(**params)
        if r["JobStatus"] not in ("SUCCEEDED", "PARTIAL_SUCCESS"):
            raise RuntimeError(f"Trabajo de Textract en estado {r['JobStatus']}: {r.get('StatusMessage', '')}")
        bloques.extend(r["Blocks"])
        token = r.get("NextToken")
        if not token:
            return bloques


def _texto_hijos(bloque, por_id):
    palabras = []
    for rel in bloque.get("Relationships", []):
        if rel["Type"] != "CHILD":
            continue
        for hijo_id in rel["Ids"]:
            hijo = por_id.get(hijo_id)
            if not hijo:
                continue
            if hijo["BlockType"] == "WORD":
                palabras.append(hijo["Text"])
            elif hijo["BlockType"] == "SELECTION_ELEMENT":
                palabras.append("[X]" if hijo.get("SelectionStatus") == "SELECTED" else "[ ]")
    return " ".join(palabras)


def parsear_textract(bloques):
    """Reduce el JSON enorme de Textract a líneas de texto y pares clave-valor."""
    por_id = {b["Id"]: b for b in bloques}
    lineas = [
        {"texto": b["Text"], "pagina": b.get("Page", 1), "confianza": round(b.get("Confidence", 0), 1)}
        for b in bloques
        if b["BlockType"] == "LINE"
    ]
    pares = []
    for b in bloques:
        if b["BlockType"] != "KEY_VALUE_SET" or "KEY" not in b.get("EntityTypes", []):
            continue
        valor, conf_valor = "", 0.0
        for rel in b.get("Relationships", []):
            if rel["Type"] == "VALUE":
                for vid in rel["Ids"]:
                    vb = por_id.get(vid)
                    if vb:
                        valor = _texto_hijos(vb, por_id)
                        conf_valor = vb.get("Confidence", 0.0)
        pares.append(
            {
                "clave": _texto_hijos(b, por_id),
                "valor": valor,
                "confianza": round(min(b.get("Confidence", 0.0), conf_valor), 1),
                "pagina": b.get("Page", 1),
            }
        )
    paginas = max([l["pagina"] for l in lineas], default=0)
    return {"paginas": paginas, "lineas": lineas, "pares": pares}


def texto_para_prompt(extraido):
    partes, pagina_actual = [], None
    for l in extraido["lineas"]:
        if l["pagina"] != pagina_actual:
            pagina_actual = l["pagina"]
            partes.append(f"\n--- Página {pagina_actual} ---")
        partes.append(l["texto"])
    if extraido["pares"]:
        partes.append("\n--- Pares clave-valor detectados por OCR ---")
        partes.extend(f"{p['clave']}: {p['valor']}" for p in extraido["pares"])
    texto = "\n".join(partes).strip()
    return texto[:MAX_CARACTERES_PROMPT]


# ---------------------------------------------------------------------------
# 2. Bedrock
# ---------------------------------------------------------------------------
def _descripcion_tipos():
    filas = []
    for clave, t in TIPOS.items():
        campos = ", ".join(
            f"{n} ({c['tipo']}{', obligatorio' if c['obligatorio'] else ''})" for n, c in t["campos"].items()
        )
        filas.append(f"- {clave}: {t['nombre']}. {t['descripcion']}. Campos: {campos}")
    return "\n".join(filas)


def llamar_bedrock(texto, model_id, cliente=None):
    cliente = cliente or boto3.client("bedrock-runtime")
    prompt = f"""Analiza el siguiente texto extraído por OCR de un documento.

Tipos de documento posibles:
{_descripcion_tipos()}

Instrucciones:
1. Clasifica el documento en uno de esos tipos, o "desconocido" si no corresponde a ninguno.
2. Extrae los campos de ese tipo usando exactamente esos nombres. Si un campo no aparece, inclúyelo con valor null.
3. En "evidencia" copia el fragmento literal del texto donde encontraste el valor.
4. Normaliza las fechas a AAAA-MM-DD cuando sea posible.
5. Da recomendaciones breves y concretas para completar o corregir el expediente.

<documento>
{texto}
</documento>"""

    respuesta = cliente.converse(
        modelId=model_id,
        system=[{"text": SISTEMA}],
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        toolConfig={
            "tools": [
                {
                    "toolSpec": {
                        "name": "registrar_analisis",
                        "description": "Registra la clasificación y los campos extraídos del documento.",
                        "inputSchema": {"json": ESQUEMA_SALIDA},
                    }
                }
            ],
            "toolChoice": {"tool": {"name": "registrar_analisis"}},
        },
        inferenceConfig={"maxTokens": 4000, "temperature": 0},
    )
    for bloque in respuesta["output"]["message"]["content"]:
        if "toolUse" in bloque:
            return bloque["toolUse"]["input"]
    raise ValueError("El modelo no devolvió la herramienta registrar_analisis")


# ---------------------------------------------------------------------------
# 3. Validación determinista (los faltantes los calcula el código, no el LLM)
# ---------------------------------------------------------------------------
def _normalizar(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s).strip().lower()


def _a_fecha(valor):
    try:
        return date.fromisoformat(valor)
    except (TypeError, ValueError):
        return None


def _buscar_campo(campos, base):
    """Busca 'base' exacto o, si no existe, el primer campo que empiece por 'base' (institucion -> institucion_educativa)."""
    exacto = next((c for c in campos if c["nombre"] == base), None)
    return exacto or next((c for c in campos if c["nombre"].startswith(base)), None)


def _legible(nombre):
    return nombre.replace("_", " ")


def _evaluar_validaciones(reglas, campos, extraido):
    """Ejecuta las 'validaciones' del JSON de documentos.

    Estados: cumple | no_cumple | no_verificable | no_implementada
    Reglas soportadas:
      documento_legible, vigencia_verificable, afiliacion_activa,
      <campo>_no_futura, <campo>_presente, <campo>_identificable,
      <campo>_max_dias: N   (la fecha no puede tener más de N días)
    'mensaje' es un texto listo para mostrarle a la persona.
    """
    hoy = datetime.now(ZONA_COLOMBIA).date()
    resultados = []
    for nombre, parametro in reglas.items():
        if parametro is False or parametro is None:
            continue
        estado, detalle, mensaje = "no_implementada", "Regla sin implementar en analisis.py", None

        if nombre == "documento_legible":
            confs = [l["confianza"] for l in extraido["lineas"]]
            promedio = sum(confs) / len(confs) if confs else 0
            estado = "cumple" if promedio >= UMBRAL_LEGIBILIDAD else "no_cumple"
            detalle = f"Confianza promedio del OCR: {promedio:.0f} %"
            mensaje = "El documento no es suficientemente legible: escanéelo de nuevo o tome la foto con mejor luz"

        elif nombre == "vigencia_verificable":
            campo = _buscar_campo(campos, "fecha_vencimiento")
            fecha = _a_fecha(campo["valor"]) if campo else None
            if fecha is None:
                estado, detalle = "no_verificable", "El documento no tiene una fecha de vencimiento legible"
            elif fecha < hoy:
                estado, detalle = "no_cumple", f"Vencido desde {fecha.isoformat()}"
            else:
                estado, detalle = "cumple", f"Vigente hasta {fecha.isoformat()}"
            mensaje = f"El documento está vencido ({detalle.lower()})"

        elif nombre == "afiliacion_activa":
            campo = _buscar_campo(campos, "estado_afiliacion")
            valor = _normalizar(campo["valor"]) if campo and campo["presente"] else ""
            if not valor:
                estado, detalle = "no_verificable", "El certificado no indica el estado de la afiliación"
            elif any(p in valor for p in ("inactiv", "retirad", "suspend", "cancelad", "desafiliad")):
                estado, detalle = "no_cumple", f"Estado: {campo['valor']}"
            elif "activ" in valor:
                estado, detalle = "cumple", f"Estado: {campo['valor']}"
            else:
                estado, detalle = "no_verificable", f"Estado no reconocido: {campo['valor']}"
            mensaje = "La afiliación a la EPS no aparece como activa"

        elif nombre.endswith("_max_dias"):
            base = nombre.removesuffix("_max_dias")
            campo = _buscar_campo(campos, base)
            fecha = _a_fecha(campo["valor"]) if campo else None
            dias_max = int(parametro)
            if fecha is None:
                estado, detalle = "no_verificable", f"No hay {_legible(base)} para verificar la antigüedad"
            elif (hoy - fecha).days > dias_max:
                estado, detalle = "no_cumple", f"{_legible(base)}: {fecha.isoformat()} ({(hoy - fecha).days} días)"
            else:
                estado, detalle = "cumple", f"{(hoy - fecha).days} días de antigüedad"
            mensaje = f"El documento tiene más de {dias_max} días de expedido: solicite uno reciente"

        elif nombre.endswith("_no_futura"):
            base = nombre.removesuffix("_no_futura")
            campo = _buscar_campo(campos, base)
            fecha = _a_fecha(campo["valor"]) if campo else None
            if fecha is None:
                estado, detalle = "no_verificable", "La fecha no está disponible o no es válida"
            elif fecha > hoy:
                estado, detalle = "no_cumple", f"{fecha.isoformat()} es posterior a hoy"
            else:
                estado, detalle = "cumple", fecha.isoformat()
            mensaje = f"La {_legible(base)} es posterior a la fecha de hoy: revise que esté bien leída"

        elif nombre.endswith("_presente"):
            base = nombre.removesuffix("_presente")
            campo = _buscar_campo(campos, base)
            ok = bool(campo and campo["presente"])
            estado, detalle = ("cumple", "Presente") if ok else ("no_cumple", "No se encontró en el documento")
            mensaje = f"No se encontró {_legible(base)} en el documento"

        elif nombre.endswith("_identificable"):
            base = nombre.removesuffix("_identificable")
            campo = _buscar_campo(campos, base)
            if not campo or not campo["presente"]:
                estado, detalle = "no_cumple", "No se encontró en el documento"
            elif campo["revisar"]:
                estado, detalle = "no_verificable", "Se encontró, pero requiere revisión: " + "; ".join(campo["motivos_revision"])
            else:
                estado, detalle = "cumple", campo["valor"]
            mensaje = f"No se identifica la {_legible(base)} en el documento"

        if estado == "no_verificable":
            mensaje = f"No se pudo verificar {_legible(nombre)}: {detalle}"
        elif estado != "no_cumple":
            mensaje = None
        resultados.append({"nombre": nombre, "estado": estado, "detalle": detalle, "mensaje": mensaje or detalle if estado != "cumple" else None})
    return resultados


def validar_y_completar(resultado, extraido):
    errores = sorted(_VALIDADOR.iter_errors(resultado), key=lambda e: e.path)
    if errores:
        raise ValueError("JSON inválido: " + "; ".join(e.message for e in errores[:5]))

    tipo = resultado["tipo_documento"]
    definicion = TIPOS.get(tipo, {"nombre": "Documento no reconocido", "categoria": None, "campos": {}, "validaciones": {}})
    texto_ocr = _normalizar(" ".join(l["texto"] for l in extraido["lineas"]))
    lineas_baja_conf = [
        _normalizar(l["texto"]) for l in extraido["lineas"] if l["confianza"] < UMBRAL_CONFIANZA_TEXTRACT
    ]
    del_modelo = {c["nombre"]: c for c in resultado["campos"]}

    # Se recorre la DEFINICIÓN, no la respuesta del modelo: así aparecen todos los campos,
    # incluso los que el modelo omitió, con presente=false.
    campos = []
    for nombre, regla in definicion["campos"].items():
        c = del_modelo.get(nombre, {})
        valor = (c.get("valor") or "").strip() or None
        motivos = []
        if valor:
            if c.get("confianza") == "baja":
                motivos.append("El modelo indicó confianza baja")
            evidencia = _normalizar(c.get("evidencia"))
            if evidencia and evidencia not in texto_ocr:
                motivos.append("La evidencia no aparece en el texto del OCR")
            if evidencia and any(evidencia in l or l in evidencia for l in lineas_baja_conf if l):
                motivos.append("El OCR leyó esa zona con baja confianza")
            if regla["tipo"] == "date" and _a_fecha(valor) is None:
                motivos.append("La fecha no tiene formato AAAA-MM-DD")
            patron = regla.get("patron")  # opcional en el JSON: "patron": "^[0-9]+$"
            if patron and not re.match(patron, valor):
                motivos.append("El formato del valor no es válido")
        campos.append(
            {
                "nombre": nombre,
                "obligatorio": regla["obligatorio"],
                "tipo": regla["tipo"],
                "presente": valor is not None,
                "valor": valor,
                "evidencia": c.get("evidencia") if valor else None,
                "confianza": c.get("confianza") if valor else None,
                "revisar": bool(motivos),
                "motivos_revision": motivos,
            }
        )

    faltantes = [c["nombre"] for c in campos if c["obligatorio"] and not c["presente"]]
    validaciones = _evaluar_validaciones(definicion.get("validaciones", {}), campos, extraido)
    # Datos que el modelo devolvió fuera de la definición (útiles para depurar el prompt)
    adicionales = [c for n, c in del_modelo.items() if n not in definicion["campos"] and (c.get("valor") or "").strip()]

    return {
        "tipo_documento": tipo,
        "nombre_documento": definicion["nombre"],
        "categoria": definicion["categoria"],
        "confianza_tipo": resultado["confianza_tipo"],
        "campos": campos,
        "faltantes": faltantes,
        "validaciones": validaciones,
        "campos_adicionales": adicionales,
        "recomendaciones": resultado["recomendaciones"],
        "requiere_revision": tipo == "desconocido"
        or resultado["confianza_tipo"] == "baja"
        or bool(faltantes)
        or any(c["revisar"] for c in campos)
        or any(v["estado"] in ("no_cumple", "no_verificable") for v in validaciones),
    }


def analizar_documento(extraido, model_id, cliente=None, intentos=2):
    """Texto de Textract -> Bedrock -> validación, con un reintento si el JSON no es válido."""
    texto = texto_para_prompt(extraido)
    if not texto:
        raise ValueError("Textract no encontró texto en el documento")
    ultimo_error = None
    for _ in range(intentos):
        try:
            return validar_y_completar(llamar_bedrock(texto, model_id, cliente), extraido)
        except ValueError as e:
            ultimo_error = e
    raise ultimo_error


def aplicar_correccion(resultado, correccion, extraido):
    """Aplica una corrección humana (tipo de documento y/o valores de campos) y vuelve a validar.

    correccion = {"tipo_documento": "...", "campos": {"nombre_campo": "valor corregido"}}
    """
    tipo = correccion.get("tipo_documento") or resultado["tipo_documento"]
    if tipo not in TIPOS:
        raise ValueError(f"tipo_documento desconocido: {tipo}")
    nuevos = {k: (str(v).strip() if v is not None else None) for k, v in (correccion.get("campos") or {}).items()}
    desconocidos = set(nuevos) - set(TIPOS[tipo]["campos"])
    if desconocidos:
        raise ValueError(f"Campos que no existen en {tipo}: {sorted(desconocidos)}")

    previos = {c["nombre"]: c for c in resultado["campos"] if c.get("presente")}
    campos = []
    for nombre in TIPOS[tipo]["campos"]:
        if nombre in nuevos:
            campos.append({"nombre": nombre, "valor": nuevos[nombre] or None, "evidencia": None, "confianza": "alta"})
        elif nombre in previos:
            p = previos[nombre]
            campos.append({"nombre": nombre, "valor": p["valor"], "evidencia": p.get("evidencia"),
                           "confianza": p.get("confianza") or "media"})
    simulado = {
        "tipo_documento": tipo,
        "confianza_tipo": "alta",  # lo confirmó una persona
        "campos": campos,
        "recomendaciones": resultado.get("recomendaciones", []),
    }
    nuevo = validar_y_completar(simulado, extraido)
    for c in nuevo["campos"]:
        c["corregido"] = c["nombre"] in nuevos
    return nuevo
