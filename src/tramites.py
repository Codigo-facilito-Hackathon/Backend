"""Capa de trámites de Nexora.

1. identificar_tramite: a partir de lo que escribe la persona, elige el trámite y pre-llena respuestas.
2. evaluar_expediente: con las respuestas y los documentos ya analizados, arma el checklist
   (recibido / pendiente / por corregir / opcional / por confirmar / no aplica). Es determinista.
3. generar_recomendacion: Bedrock redacta la recomendación final a partir de la evaluación.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3

from analisis import TIPOS, _normalizar

_CONFIG = json.loads((Path(__file__).parent / "config_tramites.json").read_text(encoding="utf-8"))
TRAMITES = _CONFIG["tramites"]
CATEGORIAS = _CONFIG["categorias"]

ESTADOS_DOC_EN_PROCESO = {"PENDIENTE_CARGA", "EXTRAYENDO", "ANALIZANDO"}
CARGA_ABANDONADA = timedelta(minutes=15)  # un PENDIENTE_CARGA más viejo que esto: la subida nunca llegó
ETIQUETAS = {
    "recibido": "Recibido",
    "pendiente": "Pendiente",
    "por_corregir": "Por corregir",
    "opcional": "Opcional",
    "por_confirmar": "Por confirmar",
    "no_aplica": "No aplica",
}
OPERADORES = {
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
    "en": lambda a, b: a in b,
}


# ---------------------------------------------------------------------------
# Validación de la configuración (falla al arrancar si hay errores en el JSON)
# ---------------------------------------------------------------------------
def _preguntas_de_condicion(cond):
    if not cond:
        return []
    if "alguna" in cond or "todas" in cond:
        return [p for c in cond.get("alguna", cond.get("todas", [])) for p in _preguntas_de_condicion(c)]
    return [cond["pregunta"]]


def _validar_config():
    for tid, t in TRAMITES.items():
        assert t["categoria"] in CATEGORIAS, f"{tid}: la categoría '{t['categoria']}' no está en 'categorias'"
        preguntas = {p["id"] for p in t["preguntas"]}
        requisitos = {r["id"] for r in t["requisitos"]}
        for r in t["requisitos"]:
            assert r["nivel"] in ("obligatorio", "recomendado"), f"{tid}.{r['id']}: nivel inválido"
            if r["tipo"] == "documento":
                for d in r["documentos"]:
                    assert d in TIPOS, f"{tid}.{r['id']}: el documento '{d}' no existe en config_documentos.json"
            else:
                assert r["pregunta"] in preguntas, f"{tid}.{r['id']}: la pregunta '{r['pregunta']}' no existe"
            for clave in ("condicion", "condicion_recomendado"):
                for p in _preguntas_de_condicion(r.get(clave)):
                    assert p in preguntas, f"{tid}.{r['id']}: la condición usa la pregunta '{p}', que no existe"
        for c in t.get("coincidencias", []):
            for ref in c["referencias"]:
                assert ref["requisito"] in requisitos, f"{tid}: coincidencia con requisito '{ref['requisito']}' inexistente"


_validar_config()


# ---------------------------------------------------------------------------
# Catálogo y respuestas
# ---------------------------------------------------------------------------
def categorias():
    return [
        {"id": cid, **c, "tramites": sum(1 for t in TRAMITES.values() if t["categoria"] == cid)}
        for cid, c in CATEGORIAS.items()
    ]


def validar_categoria(categoria):
    if categoria and categoria not in CATEGORIAS:
        raise ValueError(f"categoria debe ser una de {list(CATEGORIAS)}")
    return categoria or None


def catalogo(categoria=None):
    return [
        {"id": tid, "nombre": t["nombre"], "categoria": t["categoria"], "descripcion": t["descripcion"]}
        for tid, t in TRAMITES.items()
        if not categoria or t["categoria"] == categoria
    ]


def publico(tramite_id):
    """Definición del trámite que necesita el frontend (sin detalles internos)."""
    t = TRAMITES[tramite_id]
    return {
        "id": tramite_id,
        "nombre": t["nombre"],
        "categoria": t["categoria"],
        "descripcion": t["descripcion"],
        "nota": t.get("nota"),
        "preguntas": t["preguntas"],
        "requisitos": [
            {k: r[k] for k in ("id", "nombre", "detalle", "tipo", "nivel")} for r in t["requisitos"]
        ],
    }


def normalizar_respuestas(tramite_id, respuestas):
    """Acepta dict {pregunta: valor} o lista [{pregunta_id, valor}] y devuelve un dict limpio y tipado."""
    preguntas = {p["id"]: p for p in TRAMITES[tramite_id]["preguntas"]}
    if isinstance(respuestas, list):
        respuestas = {r.get("pregunta_id"): r.get("valor") for r in respuestas if isinstance(r, dict)}
    salida = {}
    for pid, valor in (respuestas or {}).items():
        p = preguntas.get(pid)
        if p is None or valor is None or str(valor).strip() == "":
            continue
        texto = str(valor).strip()
        if p["tipo"] == "numero":
            try:
                n = float(texto.replace(",", "."))
            except ValueError:
                continue
            if ("min" in p and n < p["min"]) or ("max" in p and n > p["max"]):
                continue
            salida[pid] = int(n) if n.is_integer() else n
        elif p["tipo"] == "si_no":
            v = _normalizar(texto)
            if v in ("si", "s", "true", "1", "yes"):
                salida[pid] = "si"
            elif v in ("no", "n", "false", "0"):
                salida[pid] = "no"
        elif p["tipo"] == "opcion":
            v = re.sub(r"\s+", "_", _normalizar(texto))
            if v in p["opciones"]:
                salida[pid] = v
        else:  # texto
            salida[pid] = texto[:300]
    return salida


def cumple_condicion(cond, respuestas):
    """True / False / None (None = falta una respuesta para decidir)."""
    if not cond:
        return True
    if "alguna" in cond:
        valores = [cumple_condicion(c, respuestas) for c in cond["alguna"]]
        return True if True in valores else (None if None in valores else False)
    if "todas" in cond:
        valores = [cumple_condicion(c, respuestas) for c in cond["todas"]]
        return False if False in valores else (None if None in valores else True)
    valor = respuestas.get(cond["pregunta"])
    if valor is None:
        return None
    try:
        return bool(OPERADORES[cond["op"]](valor, cond["valor"]))
    except TypeError:
        return None


# ---------------------------------------------------------------------------
# Evaluación del expediente completo
# ---------------------------------------------------------------------------
def _minus(texto):
    """Primera letra en minúscula sin dañar siglas: 'Certificado de afiliación EPS' -> 'certificado de afiliación EPS'."""
    return texto[:1].lower() + texto[1:] if texto else texto


def _tipo(doc):
    return doc["resultado"]["tipo_documento"]


def _revisar_documento(resultado):
    """Problemas (bloquean: 'por corregir') y observaciones (avisos) de un documento analizado."""
    problemas, observaciones = [], []
    if resultado["faltantes"]:
        problemas.append("Faltan datos en el documento: " + ", ".join(f.replace("_", " ") for f in resultado["faltantes"]))
    for v in resultado.get("validaciones", []):
        if v["estado"] == "no_cumple":
            problemas.append(v.get("mensaje") or v["detalle"])
        elif v["estado"] == "no_verificable":
            observaciones.append(v.get("mensaje") or v["detalle"])
    for c in resultado["campos"]:
        if c.get("revisar"):
            observaciones.append(f"Verifique {c['nombre'].replace('_', ' ')}: " + "; ".join(c["motivos_revision"]))
    if resultado.get("confianza_tipo") == "baja":
        observaciones.append("No es seguro que este sea el tipo de documento detectado")
    return problemas, observaciones


def _elegir_documento(requisito, libres):
    candidatos = [d for d in libres if _tipo(d) in requisito["documentos"]]
    candidatos.sort(key=lambda d: (requisito["documentos"].index(_tipo(d)), len(_revisar_documento(d["resultado"])[0])))
    return candidatos[0] if candidatos else None


def _valor_referencia(doc, campos):
    valores = {c["nombre"]: c["valor"] for c in doc["resultado"]["campos"] if c.get("presente")}
    partes = [valores[c] for c in campos if valores.get(c)]
    return " ".join(partes) if partes else None


def _coinciden(a, b, modo):
    if modo == "numero":
        return re.sub(r"\D", "", a) == re.sub(r"\D", "", b)
    ta, tb = set(_normalizar(a).split()), set(_normalizar(b).split())
    corto, largo = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return corto <= largo  # "ANA PEREZ" coincide con "ANA MARIA PEREZ GOMEZ"


def _evaluar_coincidencias(tramite, asignados, nombres_requisito):
    resultados = []
    for c in tramite.get("coincidencias", []):
        valores = []
        for ref in c["referencias"]:
            doc = asignados.get(ref["requisito"])
            valor = _valor_referencia(doc, ref["campos"]) if doc else None
            if valor:
                valores.append((nombres_requisito[ref["requisito"]], valor))
        if len(valores) < 2:
            continue  # no hay con qué comparar todavía
        base = valores[0][1]
        distintos = [(n, v) for n, v in valores[1:] if not _coinciden(base, v, c["comparar"])]
        resultados.append({
            "descripcion": c["descripcion"],
            "estado": "no_cumple" if distintos else "cumple",
            "valores": [{"requisito": n, "valor": v} for n, v in valores],
        })
    return resultados


def _marcar_abandonado(doc):
    if doc.get("estado") != "PENDIENTE_CARGA" or not doc.get("creado"):
        return doc
    try:
        creado = datetime.fromisoformat(doc["creado"])
    except ValueError:
        return doc
    if datetime.now(timezone.utc) - creado > CARGA_ABANDONADA:
        return {**doc, "estado": "ERROR", "error": "La subida del archivo no se completó"}
    return doc


def evaluar_expediente(tramite_id, respuestas, documentos):
    """documentos: [{docId, nombreArchivo, estado, resultado?}] (resultado = salida de analisis.py)."""
    t = TRAMITES[tramite_id]
    documentos = [_marcar_abandonado(d) for d in documentos]
    preguntas = {p["id"]: p for p in t["preguntas"]}
    nombres_requisito = {r["id"]: r["nombre"] for r in t["requisitos"]}
    en_proceso = [d for d in documentos if d.get("estado") in ESTADOS_DOC_EN_PROCESO]
    con_error = [d for d in documentos if d.get("estado") == "ERROR"]
    libres = [d for d in documentos if d.get("estado") == "ANALIZADO" and d.get("resultado")]

    # 1. ¿Qué requisitos aplican según las respuestas?
    activacion = {}
    for r in t["requisitos"]:
        aplica, nivel = cumple_condicion(r.get("condicion"), respuestas), r["nivel"]
        if aplica is False and r.get("condicion_recomendado"):
            alterna = cumple_condicion(r["condicion_recomendado"], respuestas)
            if alterna is not False:
                aplica, nivel = alterna, "recomendado"
        activacion[r["id"]] = (aplica, nivel)

    # 2. Asignar documentos: primero a lo que aplica, luego a lo dudoso, luego a lo que no aplica
    asignados = {}
    for grupo in (True, None, False):
        for r in t["requisitos"]:
            if r["tipo"] != "documento" or activacion[r["id"]][0] is not grupo:
                continue
            doc = _elegir_documento(r, libres)
            if doc:
                asignados[r["id"]] = doc
                libres.remove(doc)

    # 3. Estado de cada requisito
    filas = []
    for r in t["requisitos"]:
        aplica, nivel = activacion[r["id"]]
        fila = {
            "id": r["id"], "nombre": r["nombre"], "detalle": r["detalle"], "tipo": r["tipo"],
            "nivel": nivel if aplica is not False else "no_requerido", "aplica": aplica,
            "documento": None, "valor": None, "problemas": [], "observaciones": [],
        }
        if r["tipo"] == "dato":
            fila["valor"] = respuestas.get(r["pregunta"])
            presente = fila["valor"] not in (None, "")
        else:
            doc = asignados.get(r["id"])
            presente = doc is not None
            if doc:
                res = doc["resultado"]
                fila["documento"] = {
                    "docId": doc["docId"], "nombreArchivo": doc.get("nombreArchivo"),
                    "tipo_documento": res["tipo_documento"], "nombre_documento": res["nombre_documento"],
                }
                fila["problemas"], fila["observaciones"] = _revisar_documento(res)

        if aplica is False:
            estado = "no_aplica"
        elif presente:
            estado = "por_corregir" if fila["problemas"] else "recibido"
        elif aplica is None:
            estado = "por_confirmar"
            pendientes = {p for k in ("condicion", "condicion_recomendado") for p in _preguntas_de_condicion(r.get(k))}
            fila["preguntas_pendientes"] = [p for p in pendientes if p not in respuestas]
        elif nivel == "obligatorio":
            estado = "pendiente"
        else:
            estado = "opcional"
        fila["estado"], fila["etiqueta"] = estado, ETIQUETAS[estado]
        filas.append(fila)

    # 4. Coherencia entre documentos y documentos sobrantes
    coincidencias = _evaluar_coincidencias(t, asignados, nombres_requisito)
    sobrantes = [
        {
            "docId": d["docId"], "nombreArchivo": d.get("nombreArchivo"), "tipo_documento": _tipo(d),
            "nombre_documento": d["resultado"]["nombre_documento"],
            "mensaje": "No reconocimos este documento" if _tipo(d) == "desconocido"
            else "Este documento no es necesario para este trámite (o ya hay otro igual)",
        }
        for d in libres
    ]
    errores = [{"docId": d["docId"], "nombreArchivo": d.get("nombreArchivo"), "error": d.get("error")} for d in con_error]

    # 5. Acciones para la persona, en orden de prioridad
    acciones = []
    for f in filas:
        if f["estado"] == "pendiente":
            verbo = "Indicar" if f["tipo"] == "dato" else "Adjuntar"
            acciones.append(f"{verbo} {_minus(f['nombre'])}: {_minus(f['detalle'])}")
    for f in filas:
        if f["estado"] == "por_corregir":
            acciones.append(f"Corregir {_minus(f['nombre'])}: " + "; ".join(_minus(p) for p in f["problemas"]))
    preguntas_sin_responder = []
    for f in filas:
        for p in f.get("preguntas_pendientes", []):
            if p not in preguntas_sin_responder:
                preguntas_sin_responder.append(p)
    acciones += [f"Responder: {preguntas[p]['texto']}" for p in preguntas_sin_responder]
    for c in coincidencias:
        if c["estado"] == "no_cumple":
            detalle = "; ".join(f"{v['requisito']}: {v['valor']}" for v in c["valores"])
            acciones.append(f"Revisar que los datos coincidan ({_minus(c['descripcion'])}). Encontramos: {detalle}")
    acciones += [f"Volver a subir {e['nombreArchivo']}: no se pudo leer" for e in errores]
    acciones += [f"Revisar {s['nombreArchivo']}: {_minus(s['mensaje'])}" for s in sobrantes if s["tipo_documento"] == "desconocido"]
    for f in filas:
        if f["estado"] == "opcional":
            verbo = "indicar" if f["tipo"] == "dato" else "adjuntar"
            acciones.append(f"Si lo tiene, {verbo} {_minus(f['nombre'])} ({_minus(f['detalle'])})")

    # 6. Estado global
    estados = [f["estado"] for f in filas]
    if en_proceso:
        estado, etiqueta = "procesando", "Analizando documentos"
    elif "pendiente" in estados or "por_confirmar" in estados:
        estado, etiqueta = "incompleto", "Pendiente"
    elif "por_corregir" in estados or errores or any(c["estado"] == "no_cumple" for c in coincidencias):
        estado, etiqueta = "por_corregir", "Requiere correcciones"
    else:
        estado, etiqueta = "completo", t["estado_completo"]["etiqueta"]

    return {
        "tramite_id": tramite_id,
        "tramite": t["nombre"],
        "estado": estado,
        "etiqueta": etiqueta,
        "requisitos": filas,
        "pasos_externos": [{**p, "estado": "pendiente", "etiqueta": "Pendiente"} for p in t.get("pasos_externos", [])],
        "coincidencias": coincidencias,
        "documentos_sin_requisito": sobrantes,
        "documentos_con_error": errores,
        "documentos_en_proceso": len(en_proceso),
        "acciones": acciones,
        "siguiente_paso": t["estado_completo"]["siguiente_paso"] if estado == "completo" else (acciones[0] if acciones else None),
        "nota": t.get("nota"),
        "resumen": {e: estados.count(e) for e in ETIQUETAS if estados.count(e)},
    }


# ---------------------------------------------------------------------------
# Bedrock: identificar el trámite y redactar la recomendación
# ---------------------------------------------------------------------------
def _usar_herramienta(cliente, model_id, sistema, prompt, nombre, esquema, max_tokens=1500):
    respuesta = cliente.converse(
        modelId=model_id,
        system=[{"text": sistema}],
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        toolConfig={
            "tools": [{"toolSpec": {"name": nombre, "description": nombre, "inputSchema": {"json": esquema}}}],
            "toolChoice": {"tool": {"name": nombre}},
        },
        inferenceConfig={"maxTokens": max_tokens, "temperature": 0},
    )
    for bloque in respuesta["output"]["message"]["content"]:
        if "toolUse" in bloque:
            return bloque["toolUse"]["input"]
    raise ValueError(f"El modelo no devolvió la herramienta {nombre}")


def identificar_tramite(texto, model_id, cliente=None, categoria=None):
    """Texto libre de la persona -> trámite + respuestas que ya se pueden deducir.

    Con 'categoria', solo se consideran los trámites de esa categoría.
    """
    candidatos = {tid: t for tid, t in TRAMITES.items() if not categoria or t["categoria"] == categoria}
    cliente = cliente or boto3.client("bedrock-runtime")
    texto = (texto or "").strip()[:1000]
    if not texto:
        raise ValueError("Describa el trámite que necesita hacer")

    lineas = []
    for tid, t in candidatos.items():
        preguntas = "; ".join(
            f"{p['id']} ({p['tipo']}{': ' + '/'.join(p['opciones']) if p.get('opciones') else ''})" for p in t["preguntas"]
        )
        lineas.append(f"- {tid}: {t['nombre']}. {t['descripcion']}. Ejemplos: {' | '.join(t['ejemplos'])}. Preguntas: {preguntas}")

    esquema = {
        "type": "object",
        "properties": {
            "tramite_id": {"type": "string", "enum": list(candidatos) + ["ninguno"]},
            "confianza": {"type": "string", "enum": ["alta", "media", "baja"]},
            "explicacion": {"type": "string", "description": "Una frase, dirigida a la persona, de por qué es este trámite"},
            "respuestas": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"pregunta_id": {"type": "string"}, "valor": {"type": "string"}},
                    "required": ["pregunta_id", "valor"],
                },
            },
        },
        "required": ["tramite_id", "confianza", "explicacion", "respuestas"],
    }
    prompt = f"""Una persona en Colombia describe lo que necesita hacer. Elige el trámite que corresponde.

Trámites disponibles:
{chr(10).join(lineas)}

Reglas:
- Si ninguno corresponde, usa "ninguno".
- Distingue bien: "valoracion_medica" es cuando la persona aún NO tiene orden y necesita que un médico la valore;
  "autorizacion_servicio_medico" es cuando YA tiene una orden médica y necesita que la EPS la autorice.
- En "respuestas" incluye solo las preguntas del trámite elegido cuya respuesta la persona dijo explícitamente
  (por ejemplo, "mi hijo de 5 años" -> edad_estudiante = 5). No adivines.

<mensaje_de_la_persona>
{texto}
</mensaje_de_la_persona>"""
    sistema = "Eres Docuvia, un asistente de trámites. Clasificas solicitudes; no das consejos médicos ni legales."
    r = _usar_herramienta(cliente, model_id, sistema, prompt, "identificar_tramite", esquema)
    tid = r.get("tramite_id")
    if tid not in candidatos:
        return {"tramite_id": None, "confianza": r.get("confianza"), "explicacion": r.get("explicacion"), "respuestas": {}}
    return {
        "tramite_id": tid,
        "confianza": r.get("confianza"),
        "explicacion": r.get("explicacion"),
        "respuestas": normalizar_respuestas(tid, r.get("respuestas", [])),
    }


def recomendacion_basica(evaluacion):
    """Texto sin IA (respaldo si Bedrock falla). La nota del trámite se muestra aparte."""
    if evaluacion["estado"] == "completo":
        return f"Su expediente está completo. {evaluacion['siguiente_paso']}"
    if evaluacion["estado"] == "procesando":
        return "Estamos analizando sus documentos. En unos segundos verá el resultado."
    acciones = evaluacion["acciones"][:3]
    texto = "Para continuar: " + "; ".join(a[0].lower() + a[1:] for a in acciones) + "."
    restantes = len(evaluacion["acciones"]) - len(acciones)
    return texto + (f" Hay {restantes} punto(s) más en la lista." if restantes > 0 else "")


def generar_recomendacion(evaluacion, model_id, cliente=None):
    """Bedrock redacta una recomendación breve; si falla, se usa la básica."""
    if evaluacion["estado"] == "procesando":
        return recomendacion_basica(evaluacion)
    cliente = cliente or boto3.client("bedrock-runtime")
    resumen = {
        "tramite": evaluacion["tramite"],
        "estado": evaluacion["etiqueta"],
        "requisitos": [{"nombre": f["nombre"], "estado": f["etiqueta"], "problemas": f["problemas"]}
                       for f in evaluacion["requisitos"] if f["estado"] != "no_aplica"],
        "acciones": evaluacion["acciones"],
        "siguiente_paso_si_esta_completo": evaluacion["siguiente_paso"] if evaluacion["estado"] == "completo" else None,
        "nota": evaluacion.get("nota"),
    }
    prompt = f"""Redacta la recomendación final para la persona a partir de esta evaluación de su expediente:

{json.dumps(resumen, ensure_ascii=False, indent=1)}

Reglas:
- Español de Colombia, trato de usted, 2 a 4 frases, sin listas.
- Empieza por lo más importante que debe hacer. Si falta un documento, sugiere la alternativa razonable
  (por ejemplo, consultar con la institución) cuando la nota lo permita.
- No inventes requisitos que no estén en la evaluación. No des consejos médicos ni legales.
- No prometas resultados: aprobar, autorizar o emitir una orden lo decide la entidad o el profesional."""
    sistema = "Eres Docuvia, un asistente de trámites claro y amable."
    esquema = {"type": "object", "properties": {"recomendacion": {"type": "string"}}, "required": ["recomendacion"]}
    try:
        return _usar_herramienta(cliente, model_id, sistema, prompt, "redactar_recomendacion", esquema, 600)["recomendacion"]
    except Exception as e:  # la recomendación nunca debe tumbar la respuesta
        print(f"Bedrock no generó la recomendación: {e}")
        return recomendacion_basica(evaluacion)
