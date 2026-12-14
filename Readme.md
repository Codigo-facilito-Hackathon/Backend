# Docuvia AI · Backend

> Para probar la demo y conocer el problema que resuelve Docuvia, vea la [página del proyecto](https://github.com/Codigo-facilito-Hackathon).

Backend serverless de **Docuvia AI**, un asistente de trámites que le dice a una persona **qué documentos
debe presentar, cuáles ya tiene, cuáles le faltan y qué debe corregir**. Analiza los documentos con
inteligencia artificial y evalúa el **expediente completo**, no solo cada documento por separado.

Está construido 100 % sobre servicios administrados de AWS y se despliega con un solo comando (AWS SAM).

---

## Servicios de AWS utilizados

| Servicio | Para qué lo usamos |
|---|---|
| **Amazon API Gateway** (REST) | Expone la API. Aplica CORS, límite de peticiones (10/s, ráfagas de 20) y valida el token de Cognito en las rutas de revisor. |
| **AWS Lambda** (Python 3.14) | Tres funciones: la API, el inicio del OCR y el análisis con IA. Sin servidores que administrar. |
| **Amazon S3** | Guarda los documentos que sube el ciudadano, directo desde el navegador con URL prefirmadas, y el resultado crudo del OCR. Bucket privado y cifrado. |
| **Amazon Textract** | OCR asíncrono con detección de formularios (`FORMS`): extrae el texto y los pares clave-valor de PDF e imágenes. |
| **Amazon SNS** | Avisa cuándo Textract terminó, para continuar el proceso sin consultas repetidas. |
| **Amazon Bedrock** | El modelo de lenguaje (API Converse con *tool use*) identifica el trámite a partir del texto libre, clasifica cada documento, extrae sus campos y redacta la recomendación final. |
| **Amazon DynamoDB** | Expedientes y documentos en una sola tabla, con borrado automático por TTL. |
| **Amazon Cognito** | Autenticación de los **revisores**. El ciudadano no necesita cuenta. |
| **Amazon CloudWatch Logs** | Registros de las Lambdas, con retención limitada. |
| **AWS IAM** | Permisos mínimos por función. Textract publica en SNS con un rol propio. |
| **AWS CloudFormation / SAM** | Toda la infraestructura definida como código en `template.yaml`. |

---

## Arquitectura

```mermaid
flowchart LR
    subgraph Usuario
        C[Ciudadano<br/>sin cuenta]
        R[Revisor<br/>con Cognito]
    end

    C -->|HTTPS| APIGW[API Gateway]
    R -->|HTTPS + ID token| APIGW
    R -. inicia sesión .-> COG[Cognito]
    APIGW -. valida token<br/>rutas de revisor .-> COG

    APIGW --> API[Lambda<br/>api.py]
    API <--> DDB[(DynamoDB)]
    API -->|identificar trámite<br/>recomendación| BR[Bedrock]
    API -->|URL prefirmada| C

    C -->|sube el archivo directo| S3[(S3<br/>uploads/)]
    S3 -->|evento ObjectCreated| L1[Lambda<br/>iniciar_textract.py]
    L1 -->|StartDocumentAnalysis| TX[Textract]
    TX -->|terminó| SNS[SNS]
    SNS --> L2[Lambda<br/>procesar_resultado.py]
    L2 -->|GetDocumentAnalysis| TX
    L2 -->|clasificar + extraer campos| BR
    L2 --> DDB
    L2 -->|OCR crudo| S3R[(S3<br/>resultados/)]
```

---

## Flujo del ciudadano (sin login)

```mermaid
sequenceDiagram
    autonumber
    actor P as Ciudadano
    participant F as Frontend
    participant A as API (Lambda)
    participant B as Bedrock
    participant S as S3
    participant T as Textract + SNS
    participant L as Lambda análisis
    participant D as DynamoDB

    P->>F: Elige categoría (Salud / Educación)<br/>y escribe "necesito que la EPS me autorice una resonancia"
    F->>A: POST /tramites/identificar {texto, categoria}
    A->>B: ¿Qué trámite es? ¿Qué respuestas se deducen?
    B-->>A: autorizacion_servicio_medico + respuestas
    A-->>F: Trámite + checklist preliminar
    F->>A: POST /expedientes
    A->>D: Crea el expediente
    loop Por cada archivo
        F->>A: POST /expedientes/{id}/documentos
        A-->>F: URL prefirmada de S3
        F->>S: Sube el archivo directo
        S->>T: Evento → inicia Textract
        T->>L: SNS: "terminó"
        L->>B: Texto del OCR → tipo de documento + campos
        L->>D: Guarda el resultado validado
    end
    F->>A: GET /expedientes/{id} (cada 2,5 s)
    A-->>F: Checklist: recibido / pendiente / por corregir
    F->>A: POST /expedientes/{id}/evaluar
    A->>B: Redacta la recomendación
    A-->>F: Recomendación + siguiente paso
```

1. **Identificación del trámite.** Bedrock recibe el texto libre y los trámites de la categoría elegida, y
   devuelve el trámite junto con las respuestas que ya se pueden deducir (por ejemplo, "mi hijo de 8 años"
   → `edad_estudiante = 8`).
2. **Preguntas condicionales.** Unas pocas preguntas (¿viene de otro colegio?, ¿lo remitieron?) activan o
   desactivan requisitos. Si falta una respuesta, el requisito queda "por confirmar".
3. **Carga directa a S3.** El archivo no pasa por la Lambda: el navegador lo sube a S3 con una URL
   prefirmada que restringe el tipo de archivo y el tamaño (máximo 10 MB).
4. **OCR asíncrono.** El evento de S3 lanza Textract, y SNS avisa al terminar. Así se soportan PDF de varias
   páginas sin bloquear nada.
5. **Análisis con IA.** Bedrock clasifica el documento entre 16 tipos y extrae sus campos con un JSON Schema
   obligatorio (*tool use*). Si el JSON no es válido, se reintenta una vez.
6. **Validación determinista.** El código, no la IA, decide:
   - qué campos obligatorios faltan;
   - si la evidencia que cita la IA aparece realmente en el texto del OCR (detecta datos inventados);
   - si el OCR leyó esa zona con baja confianza;
   - formatos, fechas futuras, vigencias, afiliación activa y antigüedad máxima del documento.
7. **Evaluación del expediente completo.** Cada documento se asigna al requisito que cubre y se comparan
   datos **entre documentos** (por ejemplo, el número de cédula del paciente en la cédula, la EPS y la orden
   médica). El resultado es un checklist con acciones concretas.
8. **Recomendación.** Bedrock redacta un texto breve en español a partir de la evaluación. Si Bedrock
   falla, se usa un texto de respaldo generado por código.

## Flujo del revisor (con Cognito)

1. Inicia sesión con una cuenta creada por un administrador (grupo `revisores` de Cognito). En el primer
   ingreso cambia la contraseña temporal.
2. Elige la categoría que va a revisar y ve solo los expedientes de esa categoría.
3. Para cada documento ve los campos extraídos, la evidencia en el texto, la confianza y las validaciones.
   Puede abrir el archivo original con un enlace temporal de 5 minutos.
4. Puede **corregir campos** o **reasignar el tipo de documento**. La corrección se vuelve a validar con
   las mismas reglas, y se guarda aparte del resultado original de la IA (trazabilidad).
5. Puede volver a evaluar el expediente y generar una recomendación nueva.

---

## Estructura

```
backend/
├── template.yaml              Infraestructura completa (SAM): API, Lambdas, S3, DynamoDB, SNS, Cognito, logs
├── servidor_local.py          API simulada para desarrollar sin AWS (moto + IA de ejemplo)
└── src/
    ├── api.py                 Lambda de la API: enrutador, validación de entrada y permisos
    ├── tramites.py            Identificar trámite, evaluar el expediente completo, recomendación
    ├── analisis.py            Un documento: OCR → Bedrock → validación determinista
    ├── iniciar_textract.py    Lambda: evento de S3 → inicia Textract
    ├── procesar_resultado.py  Lambda: aviso de SNS → texto del OCR → Bedrock → DynamoDB
    ├── comun.py               Utilidades de DynamoDB y respuestas HTTP
    ├── config_tramites.json   Categorías y trámites: preguntas, requisitos, condiciones, coincidencias
    ├── config_documentos.json 16 tipos de documento: campos y validaciones
    └── requirements.txt
```

### Configuración sin código
Agregar un trámite o un tipo de documento **no requiere programar**: se edita un JSON.

- **`config_tramites.json`:** cada trámite define sus preguntas, sus requisitos (documentos o datos), las
  condiciones que los activan (`{"pregunta": "edad_estudiante", "op": ">=", "valor": 7}`) y qué datos
  deben coincidir entre documentos.
- **`config_documentos.json`:** cada tipo de documento define sus campos (obligatorios u opcionales,
  texto o fecha) y sus validaciones (`documento_legible`, `vigencia_verificable`,
  `fecha_expedicion_max_dias: 30`, etc.).

Al arrancar, el backend valida la configuración y avisa si un trámite usa un documento o una pregunta que
no existe.

---

## API

| Método | Ruta | Acceso | Descripción |
|---|---|---|---|
| GET | `/tramites?categoria=` | Público | Categorías y trámites |
| POST | `/tramites/identificar` | Público | Texto libre → trámite + respuestas deducidas |
| POST | `/expedientes` | Público | Crea un expediente |
| GET | `/expedientes/{id}` | Público | Expediente, documentos y checklist actualizado |
| PUT | `/expedientes/{id}` | Público | Actualiza las respuestas |
| POST | `/expedientes/{id}/documentos` | Público | URL prefirmada para subir un archivo |
| DELETE | `/expedientes/{id}/documentos/{docId}` | Público | Quita un documento |
| GET | `/expedientes/{id}/documentos/{docId}/archivo` | Público | Enlace temporal al archivo original |
| POST | `/expedientes/{id}/evaluar` | Público | Evaluación + recomendación de Bedrock |
| GET | `/expedientes?categoria=` | **Revisor** | Lista de expedientes de una categoría |
| PUT | `/expedientes/{id}/documentos/{docId}` | **Revisor** | Corrección humana de campos o tipo |
| GET | `/tipos-documento` | **Revisor** | Catálogo de tipos de documento |
| GET | `/yo` | **Revisor** | Usuario actual |

Las rutas públicas identifican el expediente por su ID (un UUID imposible de adivinar). Las rutas de
revisor exigen el ID token de Cognito y pertenecer al grupo `revisores`.

### Modelo de datos (DynamoDB, una sola tabla)

| `expedienteId` (PK) | `sk` (SK) | Contenido |
|---|---|---|
| `uuid` | `META` | Trámite, categoría, respuestas, última evaluación y recomendación |
| `uuid` | `DOC#<docId>` | Archivo, estado (`EXTRAYENDO → ANALIZANDO → ANALIZADO`), resultado de la IA, correcciones |

---

## Seguridad y privacidad

- **Borrado automático a los 7 días** (configurable con `DiasRetencion`): S3 con reglas de ciclo de vida,
  DynamoDB con TTL y logs de CloudWatch con retención.
- Bucket **privado y cifrado**. Los archivos solo se suben o se ven con URL prefirmadas de corta duración.
- **Límite de peticiones** en API Gateway, para evitar abuso de una API pública que invoca IA.
- Cognito **sin auto-registro**: solo un administrador crea cuentas de revisor.
- **La IA no decide sola:** los faltantes, las validaciones y el estado del expediente los calcula el
  código. El revisor puede corregir, y la corrección queda registrada aparte.
- Los textos aclaran que Docuvia **no reemplaza** a la entidad: la orden la emite el médico, la
  autorización la decide la EPS.

---

## Despliegue

Requisitos: AWS CLI configurada, [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html),
Python 3.14 y acceso al modelo de Bedrock habilitado en la región.

```bash
cd backend
sam build
sam deploy --guided
```

Parámetros:
| Parámetro | Ejemplo | Descripción |
|---|---|---|
| `ModeloBedrock` | `amazon.nova-lite-v1:0` o `us.amazon.nova-lite-v1:0` | Modelo o perfil de inferencia de Bedrock |
| `OrigenFrontend` | `*` o `https://main.xxxx.amplifyapp.com` | Origen permitido por CORS |
| `DiasRetencion` | `7` | Días que se conservan documentos, expedientes y logs |

Al final, los *Outputs* muestran `ApiUrl`, `UserPoolId` y `UserPoolClientId`, que necesita el frontend.

**Crear un revisor:**
```bash
aws cognito-idp admin-create-user --user-pool-id <UserPoolId> --username revisor@correo.com \
  --user-attributes Name=email,Value=revisor@correo.com Name=email_verified,Value=true Name=name,Value="Nombre Apellido"
aws cognito-idp admin-add-user-to-group --user-pool-id <UserPoolId> --username revisor@correo.com --group-name revisores
```

> Si se cambia `OrigenFrontend` en un despliegue posterior, hay que forzar un nuevo despliegue de la API:
> `aws apigateway create-deployment --rest-api-id <id> --stage-name Prod`.

## Desarrollo y pruebas locales

```bash
pip install "moto[dynamodb,s3]" boto3 jsonschema
python backend/servidor_local.py        # API simulada en http://localhost:8000
```

`servidor_local.py` usa el código real de `src/` con DynamoDB y S3 emulados en memoria. Textract y Bedrock
se reemplazan por respuestas de ejemplo: el tipo de documento se deduce del nombre del archivo
(`cedula.jpg`, `eps_retirado.pdf`, `tarjeta_otro.png`…).

En la raíz del proyecto también hay scripts de prueba contra AWS real:
- `prueba_fase1.py`: un documento (Textract + Bedrock), sin desplegar.
- `prueba_tramite.py`: un trámite completo con varios documentos, sin desplegar.
- `probar_carga.py`: de extremo a extremo contra la API desplegada.
