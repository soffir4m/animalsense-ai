# AnimalSense AI

**Sistema inteligente de monitoreo animal mediante visión computacional, IoT y retroalimentación humana.**

AnimalSense AI es un prototipo académico funcional que convierte observaciones de video en registros consultables. Una Raspberry Pi procesa fotogramas de una cámara IP, estima apariciones de animales y conserva evidencias cuando las condiciones de privacidad lo permiten. Desde Streamlit, una persona revisora puede corregir predicciones y validar anotaciones que servirán para preparar datos de entrenamiento. Un informe independiente en Power BI analiza una exportación de los registros.

## Índice

- [Problema, preguntas y objetivos](#problema-preguntas-y-objetivos)
- [Arquitectura y tecnologías](#arquitectura-y-tecnologías)
- [Funcionamiento y criterios de detección](#funcionamiento-y-criterios-de-detección)
- [Modelo de datos](#modelo-de-datos)
- [Aplicación Streamlit](#aplicación-streamlit)
- [Retroalimentación humana y dataset](#retroalimentación-humana-y-dataset)
- [Análisis en Power BI](#análisis-en-power-bi)
- [Resultados y pruebas](#resultados-y-pruebas)
- [Seguridad y privacidad](#seguridad-y-privacidad)
- [Instalación y ejecución](#instalación-y-ejecución)
- [Estructura del repositorio](#estructura-del-repositorio)
- [Limitaciones actuales](#limitaciones-actuales)
- [Roadmap](#roadmap)
- [Aplicaciones potenciales](#aplicaciones-potenciales)
- [Interacción Persona-Máquina](#interacción-persona-máquina)
- [Autoría](#autoría)

## Problema, preguntas y objetivos

Vigilar animales de forma continua requiere atención que un usuario difícilmente puede mantener. Una grabación convencional conserva imágenes, pero encontrar una aparición puntual exige recorrer el video si el sistema carece de un índice de acontecimientos. AnimalSense AI agrega registros por especie predicha, intervalo, confianza y evidencia para consultar lo ocurrido. Los errores de un detector preentrenado en un entorno concreto motivan la revisión humana y la preparación de ejemplos especializados.

Los usuarios potenciales incluyen propietarios de mascotas y fincas, investigadores y personas interesadas en el monitoreo animal o ambiental. El prototipo se validó con perros y gatos como clases principales. Las aplicaciones ganaderas y de fauna requieren datos y validaciones específicas.

### Preguntas de investigación

1. ¿Cómo puede la visión computacional facilitar el monitoreo, identificación y conteo automatizado de animales en diferentes entornos?
2. ¿Cómo desarrollar un sistema adaptable de reconocimiento animal que mejore mediante la retroalimentación humana?

En esta versión, la identificación se realiza a nivel de especie y el conteo se refiere a apariciones estimadas. El reconocimiento individual y el conteo fiable de animales únicos quedan para trabajo futuro.

### Objetivos

**Objetivo general.** Desarrollar y validar un prototipo que detecte animales en video desde un dispositivo IoT, registre apariciones y permita supervisar las predicciones para preparar futuras mejoras del modelo.

- Integrar una cámara IP y una Raspberry Pi para recibir y procesar video mediante RTSP.
- Detectar animales, asociar observaciones en el tiempo y registrar sus metadatos.
- Conservar eventos localmente y sincronizar registros y evidencias autorizadas con almacenamiento estructurado en la nube.
- Facilitar la consulta, revisión y corrección de predicciones mediante una interfaz con controles de privacidad.
- Preparar anotaciones verificadas para datasets especializados y analizar los registros de monitoreo y revisión. Utilizar estos insumos para un futuro reentrenamiento evaluado.

## Arquitectura y tecnologías

La cámara y la Raspberry Pi se comunican en la red local. Las pruebas iniciales utilizaron Ethernet directo para RTSP y Wi-Fi para SSH e Internet. En un montaje con router, el flujo sigue siendo local y el router proporciona la conectividad necesaria entre equipos y hacia Supabase.

```mermaid
flowchart LR
    subgraph RED["Red local"]
        CAM["Cámara IP Reolink"]
        ROUTER["Router de la red local"]
        subgraph PI["Raspberry Pi 4 · Python"]
            OPEN["OpenCV y FFmpeg · último fotograma"]
            YOLO["YOLO26n NCNN · detección de animales y evaluación de presencia humana"]
            EVT["Asociación temporal · eventos"]
            IMG["PNG local autorizado"]
            SQLITE[("SQLite · cola persistente")]
            SYNC["Trabajador de sincronización"]
            LIVE["Servidor local · última vista permitida"]
            OPEN --> YOLO --> EVT
            YOLO -->|"Fotograma asociado a un evento confirmado"| IMG
            EVT --> SQLITE --> SYNC
            IMG -->|"Referencia y huella"| SQLITE
            IMG -->|"PNG revisados y autorizados"| SYNC
            YOLO --> LIVE
        end
        CAM -->|"RTSP sobre TCP"| OPEN
        ROUTER --- PI
    end

    subgraph CLOUD["Supabase"]
        DB[("PostgreSQL · eventos y metadatos")]
        STORAGE[("Storage privado · evidencias PNG")]
        AUTH["Supabase Auth"]
    end

    SYNC -->|"HTTPS · autenticación del dispositivo"| AUTH
    SYNC -->|"HTTPS · registros"| DB
    SYNC -->|"HTTPS · evidencias autorizadas"| STORAGE
    LIVE -->|"Túnel SSH · vista previa efímera"| APP["Streamlit · consulta y revisión"]
    AUTH -->|"Sesión revisora"| APP
    DB -->|"Metadatos autorizados"| APP
    STORAGE -->|"Descarga autenticada"| APP
    APP -->|"Revisiones y versiones de anotación"| DB
    USER["Persona revisora"] <--> APP
    DB -->|"Exportación puntual de tablas autorizadas"| CSV["Archivos CSV externos"]
    CSV --> BI["Power BI · informe académico independiente"]
    APP --> ZIP["ZIP de originales y etiquetas YOLO"]
    ZIP -.-> FUT["Futuro · reentrenamiento y evaluación independiente"]

    classDef actual fill:#EAF0EC,stroke:#426556,color:#183B30
    classDef futuro fill:#FFF4DC,stroke:#9A6424,color:#563B18,stroke-dasharray:5 4
    class CAM,ROUTER,OPEN,YOLO,EVT,IMG,SQLITE,SYNC,LIVE,DB,STORAGE,AUTH,APP,USER,CSV,BI,ZIP actual
    class FUT futuro
```

El trabajador de sincronización funciona en un proceso separado de la inferencia. SQLite conserva los recursos pendientes si falla Internet. Streamlit consulta Supabase para el historial y utiliza un túnel independiente para la vista previa. Power BI importa CSV externos con Power Query y calcula indicadores con DAX.

| Área | Tecnologías utilizadas |
| --- | --- |
| Hardware y red | Raspberry Pi 4 Model B de 8 GB, cámara Reolink RLC-810A, Ethernet, Wi-Fi, router y RTSP sobre TCP. |
| Visión computacional | Python, OpenCV, FFmpeg, Ultralytics y YOLO26n. PyTorch en Windows para pruebas locales y NCNN FP32 en CPU para Raspberry Pi. |
| Persistencia y acceso | SQLite, PostgreSQL, Supabase Auth y Supabase Storage privado. |
| Análisis | Pandas para datos de las vistas, Power BI Desktop, Power Query y DAX en el informe externo. |
| Interfaz y desarrollo | Streamlit, Git y GitHub. |

## Funcionamiento y criterios de detección

1. **Adquisición.** OpenCV recibe video RTSP desde la cámara. La Raspberry Pi conserva una sola imagen pendiente en el búfer de la aplicación. Si llega otra antes de iniciar la inferencia, sustituye a la anterior. La tasa de recepción describe el flujo de entrada y la tasa de inferencia describe los fotogramas analizados.
2. **Predicción.** YOLO26n procesa los fotogramas seleccionados. Los perfiles usan tamaño de inferencia **640** en CPU, con metas de **2 FPS** en Raspberry Pi y **5 FPS** en Windows. El detector aplica un mínimo de **0,25** y marca para revisión las detecciones animales conservadas por debajo de **0,60** o de otras especies distintas de perro y gato. Una detección de perro o gato a partir de **0,60** se puede aceptar en el nivel de predicción. La evaluación de personas utiliza el umbral mínimo para activar el control de privacidad.
3. **Asociación.** El gestor usa la superposición de cajas, la distancia entre centros y la compatibilidad de tamaño para vincular detecciones de fotogramas sucesivos. Confirma una aparición con **dos observaciones compatibles en fotogramas distintos**. Una ausencia superior a **3 segundos** puede cerrar el evento. Una desconexión separa tramos de adquisición. La duración observada va de la primera a la última observación vinculada.
4. **Revisión del evento.** La clase predominante se elige por número de observaciones y, en caso de empate, por la suma de sus confianzas. Un evento confirmado se acepta automáticamente si la clase predominante es principal, tiene **al menos dos detecciones aceptadas** y representa **al menos dos tercios** de las observaciones del evento. Los demás se marcan para revisión humana. La confianza promedio y máxima del evento corresponden a su clase predominante.
5. **Evidencia y privacidad.** Con el guardado habilitado, un evento confirmado puede asociarse con una captura original y su versión anotada. Una captura puede servir a varios eventos. Una señal humana positiva o indeterminada bloquea el guardado de la evidencia visual. La vista en vivo utiliza el mismo principio y expira cuando el fotograma deja de estar vigente.
6. **Persistencia y sincronización.** SQLite conserva los eventos confirmados y cerrados. Si hay una captura dependiente, el trabajador debe confirmar su envío antes del evento. La sincronización exige habilitación explícita y cada captura necesita autorización individual de envío. Los reintentos reutilizan los UUID y comprueban las evidencias por SHA-256.
7. **Consulta y análisis.** Streamlit presenta registros, evidencias privadas y decisiones humanas. El informe de Power BI analiza una versión exportada de los datos. El flujo de AnimalSense AI conserva eventos y capturas seleccionadas en lugar de una grabación continua.

| Término | Unidad de análisis |
| --- | --- |
| Fotograma | Una imagen de la secuencia de video. Puede recibirse sin llegar a procesarse. |
| Detección | Una predicción de YOLO en un fotograma analizado, con clase, caja delimitadora y confianza. |
| Observación | Una detección vinculada por el gestor a una aparición temporal. |
| Evento | Una aparición estimada a partir de observaciones asociadas, con intervalo, especie predominante y estado de revisión. |
| Captura | Una evidencia puntual guardada según la política de privacidad. Puede incluir una imagen original y una anotada. |
| Animal individual | Una identidad persistente que permitiría reconocer al mismo animal entre apariciones. El prototipo trabaja con apariciones. |

## Modelo de datos

PostgreSQL conserva los metadatos y las referencias a objetos. Los archivos PNG se guardan en Supabase Storage. La relación entre evento y captura admite ausencia de evidencia y comprueba, mediante una clave foránea compuesta, que ambos registros correspondan al mismo dispositivo.

```mermaid
erDiagram
    DISPOSITIVOS ||--o{ EVENTOS : registra
    DISPOSITIVOS ||--o{ CAPTURAS : produce
    CAPTURAS |o--o{ EVENTOS : respalda
    EVENTOS ||--o{ REVISIONES : recibe
    CAPTURAS ||--o{ VALIDACIONES_DATASET : versiona

    DISPOSITIVOS {
        text id_dispositivo PK
        uuid usuario_autorizado FK
        text nombre
        boolean activo
    }
    EVENTOS {
        uuid id_evento PK
        text id_dispositivo FK
        uuid id_captura FK
        text especie_predominante
        timestamptz fecha_inicio
        timestamptz fecha_fin
        text estado_revision
    }
    CAPTURAS {
        uuid id_captura PK
        text id_dispositivo FK
        timestamptz fecha_observacion
        text ruta_original
        text ruta_anotada
        boolean presencia_humana_detectada
    }
    REVISIONES {
        uuid id_revision PK
        uuid id_evento FK
        uuid usuario_revisor FK
        text resultado_validacion
        text especie_corregida
        timestamptz fecha_revision
    }
    VALIDACIONES_DATASET {
        uuid id_validacion PK
        uuid id_captura FK
        uuid usuario_validador FK
        text estado
        text sha256_original
        jsonb objetos
        jsonb contexto_revisiones
        timestamptz fecha_validacion
    }
```

| Tabla | Finalidad y campos principales |
| --- | --- |
| `dispositivos` | Inventario de equipos. `id_dispositivo` es la clave primaria y `usuario_autorizado` enlaza con `auth.users`. También conserva nombre, ubicación opcional y estado activo. |
| `eventos` | Predicción original de una aparición. Guarda especie y categoría, fechas de observación, duración, número de observaciones, confianza promedio y máxima, estado de revisión y motivo de cierre. Su clave primaria es `id_evento`. Referencia el dispositivo y, cuando existe, la captura del mismo dispositivo. |
| `capturas` | Metadatos de la evidencia, con `id_captura` como clave primaria y una referencia al dispositivo. Incluye fecha, dimensiones, fotograma, tramo, señal de privacidad y referencias del original y la imagen anotada. |
| `revisiones` | Historial de confirmaciones, correcciones y falsos positivos. Cada `id_revision` enlaza con un evento y una cuenta revisora en `auth.users`. Guarda fecha y observaciones opcionales. La decisión más reciente se usa en la interfaz sin sobrescribir el evento. |
| `validaciones_dataset` | Versiones de una anotación o su retirada. Cada `id_validacion` enlaza con una captura y un usuario de `auth.users`. Conserva cajas, dimensiones, huella del PNG original, contexto de revisiones y confirmaciones humanas de privacidad y cobertura. |

La definición se encuentra en [el esquema base](sql/crear_tablas.sql) y [la migración de validaciones](sql/validaciones_dataset.sql).

## Aplicación Streamlit

Streamlit es la interfaz principal de interacción persona-máquina. Una cuenta revisora autorizada inicia sesión mediante Supabase Auth y puede registrar decisiones desde la aplicación, sin editar directamente la base de datos.

| Página | Funcionalidades implementadas |
| --- | --- |
| Monitoreo en vivo | Vista autorizada del último fotograma procesado, con detecciones, cajas, confianzas, conteos visibles y tasas de recepción e inferencia. Ofrece pausa de visualización y avisos de desconexión, expiración y privacidad. |
| Resumen | Indicadores y gráficos de eventos, capturas, disponibilidad de evidencia y estado de revisión. |
| Eventos | Tabla paginada, detalles, búsqueda por UUID, filtros y accesos directos a evidencias y revisiones. |
| Evidencias | Galería y tabla de capturas privadas. Permite comparar original y anotada, elegir el evento vinculado y abrir su validación cuando corresponde. |
| Revisiones | Bandejas de pendientes, aceptación automática y revisados. Permite confirmar, corregir o rechazar, consultar el historial y avanzar al siguiente pendiente. |
| Estadísticas | Distribuciones por especie, fecha, hora y dispositivo, confianza media y resultados de revisión humana. |
| Dataset de entrenamiento | Edición manual de cajas, revisión de privacidad y cobertura, estados de validación, análisis y exportación selectiva en formato YOLO. |

Los filtros disponibles según la vista incluyen fecha y hora de observación en Costa Rica, especie original o corregida, dispositivo, confianza, revisión, evidencia y estado de validación. La búsqueda se aplica al conjunto autorizado antes de paginar.

## Retroalimentación humana y dataset

La **predicción original** identifica la clase asignada por el modelo y la **confianza original** conserva su puntuación. Una **confirmación** respalda esa clase, una **corrección** registra otra especie y un **falso positivo** descarta la aparición como detección válida según la persona revisora. Cada decisión agrega un registro. Las predicciones, las puntuaciones originales y los pesos del modelo se conservan.

```mermaid
flowchart LR
    P["Predicción y confianza originales"] --> R["Confirmar, corregir o marcar falso positivo"]
    R --> H["Historial de revisiones en Supabase"]
    H --> A["Cajas manuales sobre el PNG original"]
    A --> V["Validación humana de privacidad y cobertura"]
    V --> COMP["Comprobar versión vigente, revisiones y huella"]
    COMP --> ZIP["Exportación YOLO · originales y etiquetas"]
    ZIP -.-> E["Futuro · dataset dividido por sesión y evaluación"]
    classDef futuro fill:#FFF4DC,stroke:#9A6424,color:#563B18,stroke-dasharray:5 4
    class E futuro
```

Una **anotación validada** describe los objetos en la imagen original mediante cajas revisadas. La interfaz admite cajas para perro y gato y negativos explícitamente verificados. Una corrección de especie, por sí sola, no aporta una caja ni certifica la cobertura de toda la imagen. Antes de exportar, el sistema vuelve a comprobar la validación vigente, el contexto de revisiones, la privacidad, las dimensiones y la huella del original. Una retirada, una revisión posterior o un cambio del archivo pueden dejar una captura fuera del lote. Por eso, el número de capturas con estado validado y el número efectivamente exportable pueden diferir.

El ZIP genera originales PNG, archivos de etiquetas, `manifest.csv`, `dataset.yaml` y sus instrucciones. Cada línea de una etiqueta de detección contiene cinco campos.

```text
class_id x_center y_center width height
```

`class_id` identifica la clase (`0` perro, `1` gato). El centro, ancho y alto se normalizan entre 0 y 1 con las dimensiones de la imagen. Una etiqueta vacía representa un negativo verificado. La exportación reutiliza una sola imagen si los bytes y etiquetas coinciden, y bloquea duplicados exactos con etiquetas incompatibles. Las anotaciones quedan preparadas sin particiones de entrenamiento y validación, porque el esquema actual no identifica con fiabilidad sesiones independientes.

## Análisis en Power BI

**AnimalSense-PowerBI** es un entregable académico independiente. Su modelo semántico importa exportaciones CSV, transforma los datos con Power Query y calcula indicadores con DAX. Una nueva instantánea requiere nuevas exportaciones y una actualización del informe. Sus archivos de proyecto y sus datos se mantienen fuera de este repositorio. [Documentación del conector de texto y CSV](https://learn.microsoft.com/power-query/connectors/text-csv)

| Página | Enfoque |
| --- | --- |
| **Monitoring Intelligence** | Eventos registrados, cobertura de evidencia, especies predichas, distribución de confianza y necesidad de revisión. |
| **Animal Event Explorer** | Consulta de acontecimientos mediante filtros de especie, fecha y hora, con duración, confianza y disponibilidad de evidencia. |
| **Model Learning & Human Feedback** | Revisiones, correcciones de especie, capturas validadas y señales para orientar la preparación de datos y las mejoras del modelo. |

El informe demuestra la utilidad analítica de los registros para explorar apariciones y supervisar el modelo. El tamaño y la cobertura temporal de la muestra son insuficientes para conclusiones longitudinales sólidas sobre comportamiento animal.

## Resultados y pruebas

### Instantánea del informe analítico

Los valores se comprobaron con consultas agregadas de solo lectura al modelo semántico de Power BI. Describen la exportación de la etapa de validación y pueden diferir de un inventario posterior en Supabase.

| Indicador | Resultado |
| --- | ---: |
| Eventos registrados | 105 |
| Capturas | 85 |
| Eventos con referencia de evidencia | 85 |
| Eventos sin evidencia | 20 |
| Cobertura de evidencia | 80,95 % |
| Registros históricos de revisión | 4 |
| Eventos distintos revisados | 3 |
| Eventos corregidos según su última revisión | 2 |
| Capturas validadas según su último registro | 2 |

La cobertura corresponde a 85 de 105 eventos con evidencia referenciada. Una revisión adicional del mismo evento cuenta en el historial y conserva el mismo UUID de evento.

### Ensayos individuales documentados

| Ensayo | Resultado respaldado |
| --- | --- |
| Inferencia repetida en Raspberry Pi | YOLO26n NCNN FP32 a 640 promedió 383,99 ms y PyTorch a 640 promedió 935,66 ms sobre la misma imagen. El ensayo sostenido con NCNN obtuvo 774 inferencias y 2,58 FPS en cinco minutos. [Validación multiplataforma](docs/validacion_multiplataforma.md) |
| Video local en Windows | En la segunda prueba del programa principal se recibieron 605 fotogramas y se procesaron 94 a 4,61 FPS. Se registraron 3 eventos y 3 capturas locales. [Validación del programa principal](docs/validacion_programa_principal.md#4-validación-experimental-desde-windows) |
| RTSP en Raspberry Pi | En una prueba de 120 s del programa principal se recibieron 1 117 fotogramas y se procesaron 211. Las tasas fueron 9,75 FPS de recepción y 1,84 FPS de inferencia. Se confirmaron 2 eventos. [Resultados RTSP](docs/validacion_programa_principal.md#5-validación-experimental-desde-raspberry-pi) |
| Privacidad y reconexión | En el ensayo de privacidad se bloquearon 36 de 36 intentos de captura. En otro ensayo se observó una reconexión y se separó la sesión en dos tramos. [Validación en tiempo real](docs/validacion_integracion_tiempo_real.md) |
| Persistencia y sincronización | Se verificaron envíos, reenvíos sin duplicados y recuperación de pendientes después de restaurar HTTPS y reiniciar el trabajador. [Persistencia y Supabase](docs/validacion_supabase_persistencia.md) · [Ensayo de interrupción HTTPS](docs/validacion_programa_principal.md#6-interrupción-controlada-del-acceso-https) |

Se reportó una sesión adicional de aproximadamente dos horas con router. La revisión local encontró metadatos de capturas, pero no un informe agregado de esa sesión que permitiera comprobar duración efectiva, FPS, fotogramas, eventos, estabilidad, errores RTSP y sincronización. Los totales del informe de Power BI no se atribuyen a esa sesión.

La confianza es una puntuación del modelo y no mide su exactitud, precisión, recall ni mAP. Queda pendiente una evaluación formal con un dataset etiquetado e independiente del entorno de ajuste.

## Seguridad y privacidad

- **Credenciales.** El sistema recibe las variables de conexión del entorno. [`.env.example`](.env.example) documenta los nombres y [`.gitignore`](.gitignore) excluye las configuraciones privadas locales.
- **Autorización.** Supabase Auth identifica por separado al dispositivo y a los revisores. Las políticas RLS limitan los registros permitidos por rol. El dispositivo usa una cuenta autorizada para su propio identificador. La cuenta revisora consulta y agrega decisiones o validaciones dentro de sus permisos. Las evidencias se descargan desde un bucket privado. [Políticas de datos](sql/politicas_seguridad.sql) · [Políticas de Storage](sql/politicas_storage.sql)
- **Evidencias.** La presencia humana detectada o indeterminada bloquea la captura y la vista previa. La revisión visual antes del envío y la validación de privacidad del dataset añaden controles humanos. Una persona que quede fuera de la detección automática puede aparecer en un fotograma, por lo que el mecanismo no garantiza anonimato.
- **Trazabilidad.** Los eventos originales permanecen disponibles junto con su historial. Los metadatos potencialmente editados por usuarios se presentan como texto literal en las fichas de Streamlit. La vista previa efímera usa una interfaz local y un túnel SSH.

Las pruebas de seguridad documentan los casos realizados y los que quedaron pendientes. Las exportaciones CSV, copias de la cola SQLite y ZIP de dataset siguen siendo material privado aunque se generen fuera de Supabase. [Validación de seguridad](docs/validacion_supabase_persistencia.md#4-validación-funcional-de-seguridad)

## Instalación y ejecución

**Requisitos.** Git, un entorno virtual de Python, los pesos locales de YOLO26n y una fuente de prueba autorizada. Los entornos verificados utilizaron **Python 3.12.10 en Windows** y **Python 3.13.5 en Raspberry Pi OS de 64 bits**. Las rutas del modelo y de la fuente, así como los umbrales, se seleccionan con [el perfil de Windows](config/config.yaml) o [el perfil de Raspberry Pi](config/config.raspberry.yaml).

### Windows · PowerShell

```powershell
git clone https://github.com/soffir4m/animalsense-ai.git
Set-Location animalsense-ai
py -3.12 -m venv .venv
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -m pip install -r requirements.txt
& $python -m pip check

if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }

$imagen = Read-Host 'Ruta de una imagen de prueba autorizada'
& $python -B -m scripts.probar_detector --config config/config.yaml --imagen $imagen

$video = Read-Host 'Ruta de un video de prueba autorizado'
& $python -B -m main --config config/config.yaml --video $video --solo-local
```

Coloca los pesos `yolo26n.pt` en la ruta indicada por el perfil antes de ejecutar el detector. Los pesos y los datos de prueba se preparan por separado.

### Cámara y Supabase

Para RTSP, asigna `CAMERA_RTSP_URL`, `CAMERA_ID` y `DEVICE_ID` en el `.env` local. Usa el identificador del dispositivo registrado cuando vayas a sincronizar. Para una instalación nueva de Supabase, aplica [el esquema](sql/crear_tablas.sql), seguido de [las políticas de tablas](sql/politicas_seguridad.sql). Configura un bucket privado `animal-captures` que admita PNG y un máximo de 5 MB por archivo, y aplica [las políticas de Storage](sql/politicas_storage.sql). Habilita el módulo de anotaciones mediante [la migración de validaciones](sql/validaciones_dataset.sql). Da de alta una cuenta de dispositivo vinculada a su registro y una cuenta revisora activa. Configura con la plantilla las variables de Supabase y utiliza una clave publicable junto con la sesión autenticada.

### Raspberry Pi · bash

Clona el mismo repositorio y sigue la [guía de Raspberry Pi](docs/instalacion_raspberry.md) para crear el entorno, instalar las dependencias ARM64 y preparar el modelo NCNN FP32. Desde la raíz, con el entorno virtual activo y el perfil preparado:

```bash
if [ ! -e .env ]; then cp .env.example .env; fi
python -m dotenv run -- python -B -m main \
  --config config/config.raspberry.yaml --rtsp --solo-local --duracion 60
```

Para guardar evidencias locales, agrega `--guardar-capturas`. Para la vista en vivo, agrega `--monitoreo-en-vivo` y abre un túnel desde el equipo donde se ejecuta Streamlit. Este ejemplo de PowerShell pide el destino SSH sin incorporarlo a la documentación.

```powershell
$raspberry = Read-Host 'Destino SSH de la Raspberry (usuario@equipo)'
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 $raspberry
```

### Streamlit y sincronización

Desde Windows, con `$python` definido como en el primer bloque:

```powershell
& $python -B -m dotenv run -- $python -B -m streamlit run app/streamlit_app.py --server.address 127.0.0.1
```

Inicia sesión con la cuenta revisora. La vista en vivo requiere que la Raspberry esté ejecutando el monitor y que el túnel siga abierto. Los registros históricos se consultan en Supabase.

El envío puede ejecutarse de forma independiente con `--solo-sincronizar`. Usa la misma configuración, identificación y carpetas con las que se generaron los pendientes. Este ejemplo en Raspberry Pi presupone que usaste las carpetas del perfil y que ya revisaste visualmente la captura.

```bash
read -r -p 'UUID de la captura revisada: ' captura
python -m dotenv run -- python -B -m main \
  --config config/config.raspberry.yaml --sincronizar --solo-sincronizar \
  --autorizar-captura "$captura" --duracion 60
```

Cada `--autorizar-captura` corresponde a un UUID. Los eventos con capturas no autorizadas conservan su dependencia en SQLite. Consulta [los modos del programa y casos de recuperación](docs/validacion_programa_principal.md#2-modos-de-funcionamiento) para usar carpetas aisladas o reanudar una cola pausada.

### Diagnósticos

```powershell
& $python -B -m main --help
& $python -B -m scripts.probar_integracion --help
& $python -B -m scripts.probar_cola_persistente --simular --simular-desconexion --simular-interrupcion
```

La simulación usa una cola temporal si se omite `--cola`. También existen diagnósticos separados de [cámara](scripts/probar_camara.py), [seguimiento](scripts/probar_eventos.py), [autenticación](scripts/probar_supabase.py), [envío](scripts/probar_envio_supabase.py) y [permisos](scripts/probar_seguridad_supabase.py). Consulta primero su ayuda para distinguir las opciones locales de las que interactúan con Supabase.

## Estructura del repositorio

```text
animalsense-ai/
├── main.py                         # Supervisa la adquisición y la sincronización
├── src/
│   ├── config.py                   # Carga perfiles y variables
│   ├── camara.py                   # Adquisición, tiempos y reconexión
│   ├── detector.py                 # Inferencia YOLO y señal de presencia humana
│   ├── eventos.py                  # Asociación temporal y reglas de revisión
│   ├── capturas.py                 # Evidencias locales y privacidad
│   ├── operacion.py                # Integra visión, eventos y persistencia
│   ├── cola_persistente.py         # Cola SQLite y recuperación de pendientes
│   ├── sincronizacion.py           # Trabajador de envíos y reintentos
│   ├── supabase_cliente.py         # Sesión, validación e idempotencia remota
│   └── monitoreo.py                # Vista previa local en memoria
├── app/
│   ├── streamlit_app.py            # Acceso y navegación
│   ├── repositorio.py              # Consultas y escritura bajo sesión revisora
│   ├── vistas.py                   # Eventos, evidencias, revisiones y estadísticas
│   ├── filtros.py                  # Filtros y navegación contextual
│   ├── monitoreo_vista.py          # Estado y fotograma vivo autorizado
│   ├── dataset_vista.py            # Interfaz de anotación y validación
│   └── dataset.py                  # Integridad de cajas y exportación YOLO
├── config/                         # Perfiles para Windows y Raspberry Pi
├── scripts/                        # Diagnósticos de los subsistemas
├── sql/                            # Esquema, políticas y migración de validaciones
├── docs/                           # Guía de instalación y validaciones públicas
├── .env.example                    # Plantilla pública de variables
├── requirements.txt
└── requirements-raspberry.txt
```

Los archivos `scripts/preparar_dataset.py`, `scripts/entrenar.py`, `scripts/evaluar.py` y `scripts/exportar_csv.py` están reservados y no contienen un flujo ejecutable. La exportación YOLO implementada está en Streamlit. Los CSV de Power BI se preparan fuera del repositorio.

## Limitaciones actuales

- El volumen y la cobertura de los datos son limitados. YOLO26n utiliza pesos preentrenados y puede cometer errores de clase, falsos positivos y falsos negativos, incluidos errores en la detección de presencia humana.
- La resolución, la iluminación, la distancia y el ángulo de la cámara influyen en la detección. La capacidad de la Raspberry Pi limita la tasa de inferencia y obliga a seleccionar fotogramas.
- Oclusiones, detecciones inconsistentes y desconexiones pueden dividir una aparición. Los eventos no permiten identificar animales individuales ni estimar un total fiable de individuos únicos.
- La corrección y la validación de cajas necesitan intervención humana. El ZIP prepara datos para trabajo posterior y carece de una división experimental verificada.
- El programa puede operar mientras la fuente esté disponible. Todavía faltan una validación operativa sostenida 24/7, una política automática de retención y el almacenamiento de fragmentos de video. El informe analítico depende de exportaciones estáticas.
- Quedan por completar pruebas de seguridad, recuperación e inferencia bajo condiciones diferentes de las documentadas. El prototipo no cuenta con un pipeline de reentrenamiento automático.

## Roadmap

Las líneas siguientes son propuestas. El avance depende de los datos, los resultados de las pruebas y la capacidad de operación.

### Corto plazo

**A. Recopilación inteligente de datos.** Validar operación 24/7 con registro de sesiones, horas efectivas, pausas y desconexiones. Evaluar fragmentos de video asociados a eventos y fotogramas muestreados independientemente del detector. Ese muestreo permite buscar falsos negativos fuera de las escenas que ya activaron una captura. Definir autorización, retención y límites de almacenamiento antes de ampliar las evidencias. Medir redundancia y seleccionar muestras representativas por cámara, horario, iluminación y escenario.

**B. Active Learning y Smart Review.** Priorizar baja confianza, desacuerdo temporal y ejemplos difíciles. Auditar también una muestra aleatoria de alta confianza para detectar errores confiados. Con cientos de capturas diarias, una bandeja inteligente de Streamlit podría combinar prioridades y revisión por lotes. Explorar embeddings de CLIP o DINOv2, clustering con K-Means o HDBSCAN y detección de duplicados visuales para proponer casos representativos. La similitud visual facilita organizar la revisión, pero no demuestra que todas las cajas o clases del grupo sean correctas.

### Mediano plazo

**C. Validación con un modelo secundario.** Evaluar una arquitectura *teacher-student* con un detector ligero en la Raspberry Pi y un modelo más capaz en una estación de trabajo o nube autorizada. Comparar cajas y clases, señalar discrepancias y proponer anotaciones. Usar *pseudo-labeling* solo con controles de calidad y revisión humana selectiva. La alta confianza del segundo modelo tampoco garantiza que su predicción sea correcta.

**D. Reentrenamiento especializado.** Recopilar imágenes diversas, validar clases y cajas, y versionar el dataset. Separar `train`, `validation` y `test` por sesiones y, cuando se pueda, por cámara, ubicación o periodo para evitar *data leakage*. Aplicar *transfer learning* y *fine-tuning* de YOLO y comparar la versión nueva con la base mediante precisión, recall, mAP50, mAP50–95, matrices de confusión y tiempo de inferencia. Medir rendimiento, memoria y estabilidad de la versión exportada en Raspberry Pi. Mantener una detección de personas para privacidad, incluso si el nuevo detector animal se entrena sin esa clase.

**G. Analítica avanzada.** Calcular actividad por hora efectiva y frecuencia de apariciones por ubicación. Evaluar posibles patrones atípicos con variables ambientales y comprobación independiente. Incorporar métricas por versión del modelo, tasa de correcciones y carga de revisión, y comparar el desempeño antes y después del reentrenamiento sobre muestras equivalentes.

### Largo plazo

**E. Reconocimiento y conteo individual.** Explorar *Animal Re-Identification* con evidencia de identidad y *multi-object tracking* para trayectorias. Estudiar zonas de interés, conteo simultáneo y de entradas y salidas, prevención de duplicados, última aparición y alertas sobre acontecimientos relevantes. Validar reidentificación y conteos con referencia anotada antes de extender las conclusiones a nuevos entornos.

**F. Arquitectura escalable y MLOps.** Validar primero varias cámaras, aislamiento por dispositivo, capacidad de red y costos. Si el volumen lo justifica, evaluar procesamiento distribuido y *streaming* de eventos con AWS Kinesis o Apache Kafka, Amazon S3 para video autorizado y AWS Lambda para operaciones por evento. Considerar MLflow para experimentos, versionado de modelos y datasets, pipelines de evaluación, despliegues validados y *rollback*. Estas alternativas quedan fuera de las dependencias y la arquitectura actuales.

## Aplicaciones potenciales

| Contexto | Alcance |
| --- | --- |
| Mascotas domésticas | Se demostraron detección de perros y gatos, registro de apariciones y revisión de evidencias. Un sistema futuro podría reconocer mascotas y producir alertas. |
| Fincas y agricultura inteligente | Una adaptación podría registrar tránsito o actividad en zonas delimitadas. Habría que validar las clases ganaderas, la colocación de cámaras y las condiciones de campo. |
| Fauna silvestre y biodiversidad | Un despliegue adaptado podría indexar apariciones y facilitar la revisión de cámaras de campo. La estimación de abundancia exigiría un diseño de muestreo y validación independiente. |
| Comportamiento animal y observación inteligente | El historial podría apoyar búsquedas por hora y ubicación y orientar la anotación de conductas. Las conclusiones dependerían de una cobertura temporal suficiente y de etiquetas validadas. |

## Interacción Persona-Máquina

El usuario objetivo necesita encontrar y evaluar una aparición sin observar toda la transmisión. Streamlit agrupa tareas en vistas de monitoreo, búsqueda, evidencia, revisión y anotación. Los filtros y enlaces contextuales reducen los pasos para pasar de un evento a su captura y revisión. La comparación entre original y anotada permite contrastar lo observado con la caja y la clase asignadas.

La interfaz hace visible si la conexión está activa, si una imagen expiró y si la privacidad bloqueó la vista. Distingue predicción, confianza y decisión humana. Una corrección conserva el historial, y el borrador de una escritura incierta permite reintentar con el mismo identificador. Las confirmaciones de privacidad y cobertura, el control de permisos y la justificación exigida cuando se decide sin evidencia revisada ayudan a prevenir errores. Frente a una cámara convencional, el aporte es un índice de apariciones con evidencia y una forma de registrar correcciones trazables. Estos son principios de diseño aplicados al prototipo. Su impacto en usabilidad queda pendiente de un estudio con usuarios.

## Autoría

**Melany Sofía Ramírez Anchia**

Proyecto de Interacción Persona-Máquina · Ingeniería en Ciencias de Datos · LEAD University · Costa Rica.

La licencia de la tipografía Poppins se conserva junto a las [fuentes incluidas](app/static/poppins/OFL.txt).
