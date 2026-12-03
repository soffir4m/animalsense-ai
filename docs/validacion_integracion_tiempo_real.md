# Validación experimental de la integración en tiempo real de AnimalSense AI

Este documento reúne los resultados de cierre de la fase 4 en el commit `17610da`. Las pruebas integraron la recepción RTSP, la inferencia local, el seguimiento temporal y el almacenamiento opcional de evidencias en Raspberry Pi.

## Configuración experimental

| Parámetro | Valor |
| --- | --- |
| Equipo | Raspberry Pi 4 Model B de 8 GB |
| Cámara | Reolink RLC-810A |
| Conexión de la cámara | Ethernet directa con la Raspberry Pi |
| Conexión de la Raspberry Pi | WiFi para acceso SSH e Internet |
| Flujo de video | Transmisión secundaria RTSP de 640 × 360 píxeles |
| Modelo y dispositivo | YOLO26n NCNN en CPU |
| Tamaño de inferencia (IMGSZ) | 640 |
| FPS objetivo de procesamiento | 2 |
| Confianza mínima del detector | 0.25 |
| Umbral de aceptación automática del detector | 0.60 |
| Búfer de recepción de la aplicación | Un fotograma pendiente |
| Presupuesto para el cierre cooperativo | 12 s |
| Confirmación de un evento | Dos observaciones compatibles en fotogramas distintos |
| Tolerancia de ausencia | 3 s |

El receptor entrega al consumidor el fotograma pendiente más reciente. Si llega otro antes de iniciar la inferencia, reemplaza al anterior. Las tasas de recepción e inferencia describen etapas distintas del flujo. El umbral de aceptación del detector se aplica a cada predicción y el estado de revisión del evento depende del consenso temporal.

## 1. Validación del cierre cooperativo

| Prueba | Fotogramas recibidos | Inferencias exitosas | FPS de inferencia | Primera inferencia (ms) | Promedio posterior (ms) | Cierre (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Escena vacía, 30 s | 221 | 32 | 1.248 | 4210.60 | 383.16 | 2.072 |
| Escena vacía, 120 s | 1130 | 215 | 1.858 | 4134.51 | 381.81 | 1.924 |
| Reconexión, 90 s | 488 | 84 | 0.985 | 4117.52 | 382.75 | 1.769 |

Las tres pruebas terminaron mediante cierre cooperativo, sin inferencias fallidas y con los totales de fotogramas conciliados. Antes de corregir el procedimiento de cierre, las pruebas de 30 y 120 segundos finalizaron de forma forzada. La instrumentación añadida en las pruebas posteriores permitió comprobar que la primera inferencia fue considerablemente más lenta que las siguientes. Las mediciones muestran la diferencia de tiempos y dejan abierta su causa específica.

## 2. Detección en vivo

| Escenario | Inferencias | Detecciones `dog` | Detecciones `cat` | Confianza promedio `dog` | Confianza promedio `cat` |
| --- | ---: | ---: | ---: | ---: | ---: |
| Persona y perro | 80 | 80 | 0 | 64.31 % | No aplica |
| Perro, prueba 1 | 93 | 17 | 0 | 27.42 % | No aplica |
| Perro, prueba 2 | 94 | 54 | 3 | 62.92 % | 33.16 % |
| Perro, prueba 3 | 93 | 58 | 15 | 48.77 % | 42.07 % |
| Gato | 96 | 0 | 96 | No aplica | 76.84 % |
| Dos animales | 98 | 187 | 5 | 55.94 % | 34.34 % |

También se observaron predicciones de otras especies, algunas potencialmente incorrectas. La iluminación, la distancia, la postura y la visibilidad variaron entre ensayos, por lo que los resultados son descriptivos. La confianza promedio resume las puntuaciones asignadas por el modelo a las detecciones de cada clase. Estimar qué proporción de esas detecciones fue correcta requeriría una referencia etiquetada.

## 3. Validación del gestor de eventos

| Indicador | Gato | Dos animales | Perro, 90 s |
| --- | ---: | ---: | ---: |
| Fotogramas recibidos | 523 | 539 | 835 |
| Inferencias exitosas | 93 | 96 | 156 |
| Detecciones reportadas | 45 de gato | 112 de animales | 154 de perro |
| Confianza promedio de las detecciones indicadas | 79.46 % | Sin dato reportado | 86.08 % |
| Eventos confirmados y cerrados | 1 | 3 | 1 |
| Eventos con aceptación automática | 1 | 2 | 1 |
| Eventos pendientes de revisión humana | 0 | 1 | 0 |

El evento del gato reunió 44 observaciones en 21.498 s, con una confianza promedio de 79.39 % y una máxima de 85.35 %. Se aceptó automáticamente y se cerró por `tolerancia_ausencia`. El promedio de 79.46 % corresponde a las 45 detecciones de gato de la prueba y tiene un denominador distinto al promedio del evento.

En la prueba con dos animales, la clasificación final de los tres eventos fue dos `dog` y uno `cat`. Se observaron hasta dos eventos confirmados en un mismo fotograma. En la prueba prolongada con perro se confirmó una aparición y no se observó desconexión.

Una **detección** es una predicción en un fotograma. Un **evento** estima una aparición al asociar observaciones compatibles a lo largo del tiempo. Contar **individuos únicos** exigiría reconocer al mismo animal entre apariciones. El conteo de eventos caracteriza la agrupación temporal y requiere anotaciones de referencia para evaluar su exactitud.

## 4. Capturas y privacidad

| Indicador | Primera prueba de capturas | Prueba controlada de privacidad |
| --- | ---: | ---: |
| Fotogramas recibidos | 517 | 513 |
| Inferencias exitosas | 92 | 91 |
| Eventos confirmados y cerrados | 4 | 3 |
| Intentos de captura | 5 | 36 |
| Capturas guardadas | 2 | 0 |
| Bloqueos por privacidad | 3 | 36 |
| Errores de escritura | 0 | 0 |
| Tiempo promedio de escritura | 66.10 ms | No aplica |

En la primera prueba, tres eventos quedaron con evidencia asociada porque una captura se compartió entre dos eventos. Se comprobó que un evento podía obtener una captura en un fotograma posterior después de un bloqueo. La revisión local de las imágenes anotadas mostró ejemplos de baja confianza y un perro clasificado incorrectamente como vaca.

En la prueba controlada se detectó presencia humana en 91 de los 91 fotogramas procesados. El 100 % de bloqueo corresponde a los 36 intentos de captura de esa prueba. El módulo bloquea el guardado visual cuando detecta presencia humana o la evaluación es indeterminada. Una evaluación sin detección humana puede contener falsos negativos, por lo que la ausencia de detección no garantiza la ausencia real de personas.

## 5. Reconexión con eventos

| Indicador | Prueba de 120 s |
| --- | ---: |
| Fotogramas recibidos | 718 |
| Inferencias exitosas | 131 |
| FPS de recepción | 6.206 |
| FPS de inferencia | 1.132 |
| Tiempo promedio de inferencia posterior a la primera | 387.01 ms |
| Fallos de apertura | 1 |
| Fallos de lectura | 1 |
| Reconexiones exitosas | 1 |
| Tramos de recepción | 2 |
| Eventos confirmados y cerrados | 5 |
| Cierres por tolerancia de ausencia | 3 |
| Cierres por desconexión | 1 |
| Cierres por límite de duración | 1 |
| Eventos pendientes de revisión humana | 5 |
| Tiempo de cierre cooperativo | 1.982 s |
| Informe | Completo |
| Totales de fotogramas | Conciliados |

La recuperación separó la sesión en dos tramos. El gestor cerró la aparición activa del tramo anterior por desconexión y comenzó a asociar detecciones en el tramo recuperado. Esta separación evita dar por observada la continuidad de un animal durante la interrupción y puede dividir en dos eventos una misma presencia física.

Las dos pruebas previas de reconexión con eventos se registraron como ensayos de monitoreo sin desconexión confirmada. En ellas no se observaron pérdidas de conexión que permitieran verificar una recuperación.

## 6. Conclusiones y limitaciones

Los ensayos muestran que la Raspberry Pi 4 puede ejecutar localmente el flujo integrado de recepción, inferencia, gestión de apariciones y almacenamiento opcional. Los promedios de inferencia posteriores a la primera llamada fueron similares en las pruebas que reportaron esta métrica. Los FPS efectivos dependen del flujo completo y de las interrupciones observadas. Los 2 FPS del perfil son un objetivo de procesamiento.

- **Seguimiento y revisión humana.** Las oclusiones, las detecciones intermitentes y los cambios de clase pueden fragmentar una aparición o llevar a una asociación incorrecta. La revisión humana permite corregir clases y examinar la evidencia disponible. La evaluación formal de precisión, sensibilidad (*recall*) y mAP queda pendiente de contar con datos etiquetados.
- **Privacidad.** El bloqueo se basa en la evaluación del fotograma y está sujeto a falsos negativos del detector. El resultado de la prueba controlada describe solo las condiciones y los intentos registrados en ese ensayo.
- **Búfer y tiempos.** La ranura de la aplicación limita los fotogramas pendientes después de recibirlos. FFmpeg puede mantener su propio búfer antes de entregarlos. La espera local mide el tiempo entre la recepción en la aplicación y el inicio de la inferencia. Medir la latencia de extremo a extremo exigiría conocer también el momento de captura en la cámara.
- **Funcionamiento continuo.** Los eventos cerrados se conservan en memoria hasta exportar el informe de la sesión. Una ejecución prolongada necesita persistencia incremental para acotar la memoria y conservar registros ante una interrupción.
- **Mejoras futuras.** El reentrenamiento con datos revisados y etiquetados y la identificación individual de animales requieren evaluaciones separadas. La validación de la fase 4 cubre la integración local.
