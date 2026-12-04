# Validación experimental del programa principal de AnimalSense AI

Este documento reúne los resultados de la fase 6 para el commit de implementación `64934b4`. Las pruebas evaluaron la adquisición de video, la persistencia incremental de eventos y la sincronización automática de la cola SQLite con Supabase. El inventario remoto tiene fecha de corte del 4 de diciembre de 2026.

## Configuración experimental y fuentes

| Parámetro | Windows | Raspberry Pi |
| --- | --- | --- |
| Equipo | ASUS ROG Strix | Raspberry Pi 4 Model B de 8 GB |
| Sistema operativo | Windows 11 | Raspberry Pi OS de 64 bits |
| Python | 3.12.10 | 3.13.5 |
| Modelo | YOLO26n PyTorch | YOLO26n NCNN |
| Fuente en los ensayos | Videos locales | Cámara Reolink RLC-810A mediante RTSP |
| FPS objetivo del perfil | 5 | 2 |
| SDK de Supabase para Python | 2.34.1 | 2.34.1 |
| Conectividad | Servicio remoto durante las pruebas de envío | Ethernet directa a la cámara y WiFi independiente para servicios remotos |

Los informes disponibles en `runs/` permitieron contrastar las métricas de Windows y consultar el diagnóstico de seguridad de la fase 5. Los resultados de Raspberry Pi, la revisión visual de las imágenes y los inventarios SQL se basan en las verificaciones comunicadas por la usuaria. Los informes de ejecución de Raspberry Pi no estaban disponibles localmente. La elaboración de este documento se limitó a revisar código, configuración e informes existentes.

## 1. Arquitectura y flujo de ejecución

```mermaid
flowchart LR
    S["main.py · CLI y supervisor"]
    F["RTSP, video local o webcam"]
    Q[("Cola SQLite")]
    P["PostgreSQL · capturas y eventos"]
    B["Storage privado · PNG"]
    J["Terminal e informe JSON sanitizado"]

    subgraph V["Proceso de visión · src/operacion.py"]
        L["LectorCamara"] --> R["Ranura de un fotograma"]
        R --> Y["DetectorAnimales · una instancia YOLO"]
        Y --> G["GestorEventos"]
        G --> C["AlmacenCapturas · filtro de privacidad"]
        C --> D["Archivos locales y huellas SHA-256"]
    end

    subgraph W["Proceso de sincronización · opcional"]
        T["Sincronizador"] --> U["ClienteSupabase"]
    end

    F --> L
    S --> V
    S --> W
    G -->|"Eventos cerrados"| Q
    D -->|"Referencias en la cola"| Q
    Q -->|"Lotes elegibles"| T
    T -->|"Estado y reintentos"| Q
    U --> B
    U --> P
    V -->|"Métricas agregadas"| S
    W -->|"Métricas agregadas"| S
    S --> J
```

1. `main.py` valida los argumentos y supervisa el proceso de visión. Cuando se habilita la sincronización, inicia otro proceso para consumir la cola. En modo `--solo-sincronizar` arranca únicamente el trabajador.
2. `src/operacion.py` coordina la adquisición y la inferencia. El receptor entrega el fotograma disponible más reciente en una ranura de capacidad uno. Si llega un fotograma nuevo mientras el anterior aún espera, lo reemplaza. El proceso carga el modelo una sola vez y limita los intentos de inferencia según el perfil.
3. El gestor asocia detecciones a lo largo del tiempo y separa las apariciones por tramo cuando se produce una desconexión. Si se habilitan capturas, el almacén aplica las reglas de privacidad antes de guardar los PNG. Cada evento puede referenciar una captura y varios eventos pueden compartirla.
4. Los cierres confirmados se escriben en SQLite durante la ejecución. Las transacciones conservan el UUID y la dependencia de captura. El proceso libera los datos de los eventos cerrados después de intentar persistirlos. Si la escritura local falla, detiene la adquisición y distingue los eventos cerrados cuya persistencia quedó sin confirmar.
5. El trabajador opera en lotes acotados. Verifica la sesión y el dispositivo autorizado, confirma las imágenes y registra la captura antes de confirmar el evento que depende de ella. Los UUID originales, la comparación semántica de las filas y la verificación SHA-256 de los objetos permiten reconocer reenvíos sin duplicar filas ni sobrescribir imágenes.

Los intentos recuperables conservan su próxima fecha de ejecución. Con los perfiles usados, las esperas dentro de un ciclo son de 10, 20 y 40 segundos, y el siguiente ciclo puede comenzar después de 300 segundos. Los errores de configuración o autorización sujetos a pausa suspenden al dispositivo sin descartar su cola. El siguiente trabajador puede recuperar operaciones abandonadas en `en_proceso` al adquirir el bloqueo exclusivo del sistema operativo asociado a la cola.

El supervisor solicita un cierre cooperativo por fin de video, límite de duración o señales de parada. Dispone de hasta 12 segundos para el cierre y hasta un segundo adicional de recolección tras una terminación forzada. El informe distingue los cierres completos de las métricas parciales. Las instantáneas incluyen recepción, inferencia, detecciones, eventos, capturas, conectividad, estado de la cola y espacio del volumen, sin exponer identificadores de autenticación ni direcciones de conexión.

## 2. Modos de funcionamiento

El modo predeterminado es local y el guardado de imágenes está desactivado. Los perfiles incluidos se distribuyen con una fuente de imagen estática, por lo que para estas pruebas se seleccionó explícitamente video o RTSP. Para sincronizar se usa el mismo `DEVICE_ID` con el que se encolaron los recursos.

| Argumento | Función |
| --- | --- |
| `--config YAML` | Selecciona el perfil. El valor predeterminado es `config/config.yaml`. |
| `--video ARCHIVO` | Usa un video local como fuente. |
| `--webcam INDICE` | Usa una webcam por índice. |
| `--rtsp` | Usa la fuente RTSP configurada en el entorno del proceso. |
| `--duracion SEGUNDOS` | Limita la ejecución desde el arranque. Sin límite, una fuente en vivo puede operar continuamente. |
| `--max-fotogramas N` | Detiene la adquisición después de `N` intentos de inferencia. |
| `--solo-local` | Selecciona explícitamente la persistencia local sin Supabase. |
| `--sincronizar` | Autoriza al trabajador a enviar recursos elegibles a Supabase. Sin autorización de evidencia, procesa eventos sin captura. |
| `--solo-sincronizar` | Procesa la cola existente sin abrir una fuente de video ni cargar YOLO. Requiere `--sincronizar`. |
| `--reanudar-sincronizacion` | Levanta una pausa persistente después de corregir el acceso. Requiere `--sincronizar`. |
| `--guardar-capturas` | Habilita el guardado local de imágenes que superan el control de privacidad. |
| `--autorizar-captura UUID` | Autoriza el envío de una captura revisada. Puede repetirse una vez por captura y requiere `--sincronizar`. |
| `--directorio-cola CARPETA` | Selecciona el directorio de la base `animalsense.sqlite3`. |
| `--directorio-capturas CARPETA` | Selecciona la raíz de las evidencias locales. |
| `--salida-json ARCHIVO` | Escribe un informe nuevo dentro de `runs/`. Los informes existentes se conservan. |

`--video`, `--webcam` y `--rtsp` se excluyen entre sí. `--solo-sincronizar` es incompatible con las opciones de adquisición, `--max-fotogramas` y `--guardar-capturas`. La autorización de captura local y la autorización de envío cumplen funciones distintas. Los eventos con una captura aún sin autorizar mantienen su dependencia en SQLite.

### Comandos de reproducción

Ejecutar desde la raíz del repositorio. Los directorios y nombres de informes son ejemplos para ensayos nuevos. En Windows, la primera cola queda aislada de la prueba con capturas.

```powershell
$python = ".\.venv\Scripts\python.exe"
& $python -B -m main --video data/videos/prueba_perro.mp4 --solo-local --directorio-cola data/pendientes_envio/fase6_video1 --salida-json runs/fase6_windows_video1.json
& $python -m dotenv run -- $python -B -m main --video data/videos/prueba_dos_perros.mp4 --solo-local --guardar-capturas --directorio-cola data/pendientes_envio/fase6_video2 --directorio-capturas data/capturas/fase6_video2 --salida-json runs/fase6_windows_video2.json
```

Para reproducir el envío desde Windows, revisar primero ambas imágenes de cada captura. Sustituir los marcadores por los UUID revisados. Este comando usa el ejecutable del entorno virtual tanto para `dotenv` como para el proceso que ejecuta `main.py`. Agregar `--reanudar-sincronizacion` si se corrigió una causa de pausa persistente.

```powershell
& $python -m dotenv run -- $python -B -m main --sincronizar --solo-sincronizar --directorio-cola data/pendientes_envio/fase6_video2 --directorio-capturas data/capturas/fase6_video2 --autorizar-captura UUID_REVISADO_1 --autorizar-captura UUID_REVISADO_2 --autorizar-captura UUID_REVISADO_3 --duracion 60 --salida-json runs/fase6_windows_sync.json
```

En Raspberry Pi, con el entorno virtual activo, la primera línea ejecuta una prueba RTSP local. La segunda sincroniza la misma cola después de revisar y autorizar la captura.

```bash
python -m dotenv run -- python -B -m main --config config/config.raspberry.yaml --rtsp --solo-local --guardar-capturas --duracion 120 --directorio-cola data/pendientes_envio/fase6_rtsp --directorio-capturas data/capturas/fase6_rtsp --salida-json runs/fase6_raspberry_local.json
python -m dotenv run -- python -B -m main --config config/config.raspberry.yaml --sincronizar --solo-sincronizar --duracion 60 --directorio-cola data/pendientes_envio/fase6_rtsp --directorio-capturas data/capturas/fase6_rtsp --autorizar-captura UUID_REVISADO --salida-json runs/fase6_raspberry_sync.json
```

## 3. Pruebas controladas de desarrollo

Durante el desarrollo se reportaron **22 escenarios controlados exitosos**. Estos ensayos utilizaron simulaciones e inyección de fallos. Su alcance es distinto al de los ensayos de campo con la cámara y Supabase.

| Área | Escenarios cubiertos |
| --- | --- |
| Visión y persistencia | Escritura incremental, capturas compartidas y fallos de cámara o SQLite. |
| Privacidad | Señales positivas, indeterminadas o contradictorias y autorización individual de imágenes. |
| Sincronización | Recuperación simulada de red, prevención de duplicados, pausa por credenciales y reanudación. |
| Supervisión | Ctrl+C y `SIGTERM` simulados, cierre forzado y exportación de un JSON sanitizado. |
| Compatibilidad | Ejecución de los diagnósticos existentes en sus modalidades de prueba o ayuda. |

## 4. Validación experimental desde Windows

| Indicador | `prueba_perro.mp4` | `prueba_dos_perros.mp4` |
| --- | ---: | ---: |
| Informe | `main_video_local_prueba1.json` | `main_video_local_prueba2.json` |
| Fotogramas recibidos | 259 | 605 |
| Fotogramas procesados | 38 | 94 |
| FPS de recepción | 29.69 | 29.65 |
| FPS de inferencia | 4.36 | 4.61 |
| Detecciones acumuladas de perro | 28 | 141 |
| Detecciones acumuladas de persona | 5 | 4 |
| Eventos confirmados y cerrados | 1 | 3 |
| Eventos con aceptación automática | 1 | 3 |
| Capturas guardadas | 0 | 3 |
| Bloqueos de captura por privacidad | 0 | 0 |
| Eventos bloqueados por dependencia de captura | 0 | 3 |
| Recursos pendientes en SQLite | 1 | 6 |
| Intentos de sincronización | 0 | 0 |
| Errores registrados | 0 | 0 |
| Tiempo total | 11.56 s | 22.96 s |
| Finalización | Correcta, por fin de video | Correcta, por fin de video |

El evento de la primera prueba permaneció en una cola de diagnóstico independiente y no se envió a Supabase. En la segunda prueba, los tres eventos y sus tres capturas quedaron pendientes. Las seis imágenes se revisaron visualmente antes de autorizar su envío. Las cuatro detecciones de persona se acumularon a lo largo del video. El conteo de bloqueos corresponde únicamente a los fotogramas candidatos a captura.

### Sincronización y reinicio del trabajador

La primera ejecución de envío registró un intento fallido por `variables_faltantes`, un dispositivo en pausa y seis recursos conservados. La disponibilidad de las seis variables requeridas se verificó mediante `dotenv` sin imprimir sus valores. En un intento posterior, la usuaria reportó `ModuleNotFoundError` para `cv2` al dejar implícito el intérprete interno de Python. El problema se resolvió ejecutando `dotenv` y `main.py` con el intérprete explícito del entorno virtual. Después se levantó la pausa con `--reanudar-sincronizacion`.

| Indicador | Después de reanudar | Después de reiniciar el trabajador |
| --- | ---: | ---: |
| Eventos en estado sincronizado | 3 | 3 |
| Capturas en estado sincronizado | 3 | 3 |
| Recursos en estado sincronizado | 6 | 6 |
| Intentos acumulados | 7 | 7 |
| Nuevos intentos desde el inicio de esa ejecución | 6 | 0 |
| Recursos pendientes | 0 | 0 |
| Dispositivos en pausa | 0 | 0 |
| Errores activos | 0 | 0 |
| Tiempo total | 60.06 s | 15.08 s |

Los archivos locales `main_sincronizacion_windows_20261204_090436.json`, `main_sincronizacion_recuperacion_20261204_090846.json` y `main_verificacion_reinicio_20261204_091213.json` respaldan la pausa, la reanudación y la verificación posterior. El reinicio confirmó que SQLite conservó el estado de recursos ya sincronizados sin abrir nuevos intentos. La recuperación de una escritura remota interrumpida antes de confirmar su resultado queda pendiente de una prueba real específica.

## 5. Validación experimental desde Raspberry Pi

La usuaria confirmó las siguientes métricas de los tres ensayos con RTSP. El guion en la tabla indica que el valor no fue informado o que no aplica.

| Indicador | Primera prueba | Segunda prueba | Prueba integral con animales |
| --- | ---: | ---: | ---: |
| Informe | `main_rtsp_local_prueba1.json` | `main_rtsp_local_prueba2.json` | `main_rtsp_local_prueba4.json` |
| Duración solicitada | — | — | 120 s |
| Fotogramas recibidos | 0 | 523 | 1 117 |
| Fotogramas procesados | 0 | 92 | 211 |
| FPS de recepción | — | 9.58 | 9.75 |
| FPS de inferencia | — | 1.69 | 1.84 |
| Detecciones acumuladas de perro | — | 0 | 192 |
| Detecciones acumuladas de persona | — | 0 | 21 |
| Eventos confirmados y cerrados | 0 | 0 | 2 |
| Eventos con aceptación automática | — | — | 2 |
| Capturas guardadas | — | 0 | 1 |
| Bloqueos de captura por privacidad | — | — | 2 |
| Eventos bloqueados por dependencia de captura | — | — | 1 |
| Recursos pendientes en SQLite | — | — | 3 |
| Intentos de sincronización | — | — | 0 |
| Fallos de conectividad con la cámara | 3 de apertura RTSP | 0 | 0 |
| Tiempo total | 61.75 s | 61.96 s | 121.98 s |
| Cierre | Correcto | Correcto | Correcto |

En la primera prueba, SQLite se inicializó correctamente. Se observó una interfaz Ethernet inactiva y un 100 % de pérdida de paquetes hacia la cámara. Al recuperar la conexión Ethernet, el ping registró un 0 % de pérdida y una latencia promedio de 0.398 ms. La causa exacta de la indisponibilidad inicial quedó sin confirmar.

En la segunda prueba, el modelo no produjo detecciones en los fotogramas procesados. La ausencia física de animales quedó sin verificar. En la prueba integral, los reportes parciales mostraron eventos persistidos antes de finalizar el programa. La imagen original y la anotada se transfirieron mediante SCP y se revisaron visualmente antes de autorizar su envío.

| Indicador | Sincronización desde Raspberry Pi |
| --- | ---: |
| Informe | `main_sincronizacion_raspberry_prueba4.json` |
| Eventos sincronizados | 2 |
| Capturas sincronizadas | 1 |
| Intentos exitosos | 3 |
| Recursos pendientes | 0 |
| Eventos bloqueados por dependencia de captura | 0 |
| Dispositivos en pausa | 0 |
| Errores registrados | 0 |
| Tiempo total | 60.40 s |

## 6. Interrupción controlada del acceso HTTPS

El ensayo mantuvo operativas las conexiones WiFi, Ethernet, SSH y RTSP. Se creó una tabla temporal independiente con `nftables` para bloquear las conexiones TCP salientes al puerto 443. También se programó una restauración automática de seguridad mediante `systemd-run`. Se ejecutó `main.py` con sincronización habilitada y sin capturas. Después se eliminó la tabla temporal, se verificó la restauración del firewall y se inició únicamente el trabajador de sincronización con la misma cola SQLite.

El bloqueo interrumpió el acceso HTTPS real. El alcance del ensayo fue el tráfico saliente TCP por el puerto 443 y el acceso a la cámara siguió disponible. Las siguientes ejecuciones reproducen los modos de la aplicación en los dos momentos del ensayo, con el entorno virtual activo y una cola de diagnóstico compartida. El comando de recuperación se ejecuta tras verificar la restauración del firewall.

```bash
python -m dotenv run -- python -B -m main --config config/config.raspberry.yaml --rtsp --sincronizar --duracion 120 --directorio-cola data/pendientes_envio/fase6_https --salida-json runs/fase6_https_interrupcion.json
python -m dotenv run -- python -B -m main --config config/config.raspberry.yaml --sincronizar --solo-sincronizar --duracion 360 --directorio-cola data/pendientes_envio/fase6_https --salida-json runs/fase6_https_recuperacion.json
```

| Indicador | Durante el bloqueo HTTPS | Después de restaurar HTTPS |
| --- | ---: | ---: |
| Informe | `main_rtsp_sin_internet.json` | `main_recuperacion_internet.json` |
| Duración solicitada | 120 s | 360 s |
| Tiempo total | 122.51 s | 360.40 s |
| Fotogramas recibidos | 1 102 | — |
| Fotogramas procesados | 209 | — |
| FPS de recepción | 9.56 | — |
| FPS de inferencia | 1.81 | — |
| Detecciones acumuladas de perro | 8 | — |
| Eventos confirmados y cerrados | 2 | — |
| Eventos con aceptación automática | 0 | — |
| Eventos para revisión humana | 2 | — |
| Capturas | 0 | — |
| Fallos de sincronización por conexión | 7 | 7 previos, 0 nuevos |
| Intentos acumulados | 7 | 9 |
| Intentos exitosos | 0 | 2 |
| Eventos en reintento al cierre | 2 | 0 |
| Recursos esperando el próximo ciclo | 1 | 0 |
| Eventos sincronizados | 0 | 2 |
| Recursos pendientes al cierre | 2 | 0 |
| Dispositivos en pausa | 0 | 0 |
| Fallos de conectividad con la cámara | 0 | — |
| Errores activos después de la recuperación | — | 0 |
| Cierre | Correcto | Correcto |

La recuperación respetó los plazos persistentes de reintento. Se reutilizó la misma base sin editar sus registros ni usar `--reanudar-sincronizacion`. Los 360.40 segundos corresponden a la duración total de la ejecución configurada. La latencia exacta de recuperación quedó sin medir. La prueba confirmó la recuperación tras reiniciar el trabajador y dejó pendiente verificarla dentro de una misma ejecución continua.

## 7. Inventario remoto al cierre

| Etapa | Eventos | Capturas | Imágenes PNG | Eventos con captura | Eventos sin captura | Revisiones |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cierre de fase 5 | 9 | 4 | 8 | 4 | 5 | 0 |
| Sincronización de `main.py` desde Windows | 12 | 7 | 14 | 7 | 5 | 0 |
| Sincronización de `main.py` desde Raspberry Pi | 14 | 8 | 16 | 8 | 6 | 0 |
| Recuperación después de la interrupción HTTPS | **16** | **8** | **16** | **8** | **8** | **0** |

El inventario final del **4 de diciembre de 2026** procede de la verificación mediante SQL reportada por la usuaria. Los totales reúnen registros experimentales acumulados. Las detecciones son predicciones por fotograma y los eventos estiman apariciones temporales. El mismo animal puede generar varios registros y los ensayos carecen de un diseño de muestreo poblacional independiente.

## 8. Privacidad y seguridad

El almacén bloquea el guardado de imágenes ante presencia humana detectada, privacidad indeterminada o señales contradictorias. Los eventos de animales pueden conservarse sin evidencia visual. Para los envíos de esta fase se revisaron visualmente las imágenes locales y se autorizó cada captura mediante su UUID. Las credenciales se mantienen en el entorno del proceso, separadas del código y de los informes. Las cuentas de dispositivo y revisor conservan los permisos separados mediante las políticas de base de datos y Storage.

El diagnóstico de la fase 5 registró **39 comprobaciones aprobadas, 0 fallidas, 5 pendientes y 2 no concluyentes**. Quedan pendientes las pruebas de aislamiento con un segundo dispositivo real y la inserción de revisiones por la cuenta revisora. Los dos ensayos de eliminación de imágenes siguen siendo no concluyentes. La cobertura de seguridad se limita a las operaciones y condiciones ensayadas.

## 9. Conclusiones y limitaciones

Los ensayos validaron el uso de un único programa principal en Windows y Raspberry Pi, la persistencia incremental, el control de privacidad de las evidencias y la sincronización automática con Supabase real. En Windows se confirmó la recuperación de una pausa de configuración y la conservación del estado de la cola después de reiniciar. En Raspberry Pi, la adquisición continuó durante el bloqueo HTTPS y el trabajador sincronizó los eventos conservados al volver a ejecutar la misma cola.

- **Detección y seguimiento.** Pueden ocurrir falsos positivos, falsos negativos y fragmentación de apariciones. Queda pendiente evaluar precisión, sensibilidad (*recall*) y mAP con un conjunto de datos etiquetado. La identificación individual de animales está fuera del alcance de estas pruebas.
- **Recuperación y durabilidad.** La recuperación de red se confirmó tras reiniciar el trabajador. Faltan pruebas reales de recuperación dentro de una misma ejecución y de interrupción abrupta entre una escritura remota y su confirmación local. Una pérdida súbita de energía puede dejar fuera de la cola eventos abiertos o escrituras locales aún sin confirmar.
- **Dependencias y almacenamiento.** El modo exclusivamente de sincronización sigue dependiendo de OpenCV por las importaciones del programa y la validación de PNG. La capacidad de la microSD limita el crecimiento de SQLite y de las imágenes, cuya retención automática queda pendiente.
- **Privacidad y seguridad.** La detección automática puede omitir personas y la revisión visual es un control adicional. Siguen abiertas las pruebas de seguridad descritas y el inventario final tiene cero revisiones humanas registradas.
- **Revisión y análisis.** El desarrollo de Streamlit y Power BI queda pendiente. Los registros de estos ensayos deben distinguirse de los datos operativos al incorporar validaciones humanas e indicadores.
