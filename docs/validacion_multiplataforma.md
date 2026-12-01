# Validación experimental multiplataforma de AnimalSense AI

Este documento reúne los resultados de la fase 3 para inferencia, seguimiento temporal y almacenamiento local de evidencias en Windows y Raspberry Pi.

## 1. Configuración experimental

| Parámetro | Windows | Raspberry Pi |
| --- | --- | --- |
| Equipo | ASUS ROG Strix | Raspberry Pi 4 Model B de 8 GB |
| Sistema operativo | Windows 11 | Raspberry Pi OS de 64 bits |
| Python | 3.12.10 | 3.13.5 |
| Modelo de validación | YOLO26n PyTorch | YOLO26n NCNN FP32 |
| Dispositivo de inferencia | CPU | CPU |
| Tamaño de inferencia (IMGSZ) | 640 | 640 |
| FPS objetivo | 5 | 2 |

| Parámetro compartido | Valor |
| --- | --- |
| Confianza mínima del detector | 0.25 |
| Umbral de aceptación automática del detector | 0.60 |
| Especies principales | Perros (`dog`) y gatos (`cat`) |
| Confirmación de un evento | Dos observaciones compatibles en fotogramas distintos |
| Tolerancia de ausencia | 3 s |
| IoU mínimo de asociación | 0.20 |
| IoU para evitar duplicados | 0.90 |

La IoU mide el área de intersección entre dos cajas delimitadoras dividida por el área de su unión. El umbral de aceptación del detector se aplica a cada predicción. El gestor de eventos asigna su estado de revisión con criterios de consenso temporal.

## 2. Optimización en Raspberry Pi

Se realizaron 20 inferencias por configuración sobre la misma imagen de prueba de un perro. Los FPS de la tabla se estiman a partir del tiempo promedio por inferencia.

| Formato | IMGSZ | Tiempo promedio | FPS estimados |
| --- | ---: | ---: | ---: |
| PyTorch | 640 | 935.66 ms | 1.07 |
| PyTorch | 416 | 450.78 ms | 2.22 |
| PyTorch | 320 | 296.40 ms | 3.37 |
| NCNN FP32 | 640 | 383.99 ms | 2.60 |

Al reducir IMGSZ a 416 y 320 con PyTorch, el perro de la imagen de prueba se clasificó incorrectamente como vaca. Con NCNN FP32 a 640 se obtuvo la clase esperada y una aceleración aproximada de **2.44 veces** frente a PyTorch a 640, calculada como `935.66 / 383.99`.

Los flujos de inferencia de PyTorch y NCNN presentan diferencias en el procesamiento de entrada. La comparación describe el rendimiento observado con una imagen repetida bajo cada configuración. Su alcance se limita a esa imagen y a las condiciones del ensayo.

### Prueba sostenida de cinco minutos con NCNN FP32 a 640

| Indicador | Resultado |
| --- | ---: |
| Inferencias completadas | 774 |
| Tiempo promedio de inferencia | 387.46 ms |
| FPS sostenidos | 2.58 |
| Temperatura máxima | 62.8 °C |
| Memoria máxima del proceso | 494.30 MiB |
| Estado de throttling | `0x0` |

El perfil de Raspberry Pi usa un objetivo de 2 FPS, por debajo de la tasa sostenida con la imagen estática. El procesamiento de video añade lectura, decodificación y gestión de eventos, por lo que su rendimiento se midió por separado.

## 3. Validación del seguimiento temporal

Se procesaron dos videos locales. El video de un perro dura **8.63 s** y el de dos perros dura **20.20 s**.

| Indicador | Windows, 1 perro | Windows, 2 perros | Raspberry Pi, 1 perro | Raspberry Pi, 2 perros |
| --- | ---: | ---: | ---: | ---: |
| Fotogramas procesados | 44 | 101 | 18 | 41 |
| Detecciones `dog` | 28 | 154 | 13 | 68 |
| Eventos `dog` | 1 | 6 | 1 | 5 |
| Eventos de otras especies | 1 | 0 | 0 | 0 |
| Eventos con aceptación automática | 1 | 5 | 1 | 5 |
| Eventos pendientes de revisión humana | 1 | 1 | 0 | 0 |
| Inferencia promedio (ms) | 22.98 | 28.37 | 354.74 | 348.92 |
| FPS efectivos | 4.15 | 4.78 | 1.23 | 1.71 |

Una **detección acumulada** es una predicción en un fotograma procesado. El mismo animal puede generar detecciones repetidas a lo largo del video. Una **aparición estimada** es un evento que el gestor confirma al asociar observaciones compatibles en el espacio y en el tiempo. El **número de individuos únicos** exigiría identificar al mismo animal entre apariciones, algo que queda fuera del alcance de estas pruebas.

Las diferencias de FPS objetivo producen muestras temporales distintas en cada plataforma. Además, las oclusiones, las cajas duplicadas y los cambios de clase entre fotogramas pueden fragmentar o desviar las asociaciones. En el video de dos perros, los seis y cinco eventos `dog` son conteos de apariciones estimadas por cada ejecución. Determinar cuántas corresponden a entradas reales requeriría revisar y anotar las apariciones del video. La reducción de detecciones a eventos mide el efecto de la agrupación y, por sí sola, carece de valor como métrica de precisión.

## 4. Almacenamiento de evidencias

| Indicador | Windows | Raspberry Pi |
| --- | ---: | ---: |
| Eventos confirmados | 2 | 1 |
| Capturas guardadas | 2 | 1 |
| Confianzas observadas en las capturas | 30.06 % y 71.19 % | 72.66 % |
| FPS efectivos | 4.46 | Sin dato registrado |

Estas cifras corresponden a las pruebas de almacenamiento. Las confianzas pertenecen a predicciones en los fotogramas seleccionados. La confirmación de cada evento depende de la asociación temporal de varias observaciones, por lo que la confianza de una sola captura y el estado de revisión del evento pueden diferir.

## Cierre de la fase 3

Las pruebas documentan la ejecución del flujo local en ambas plataformas, desde la inferencia hasta la estimación de apariciones y el guardado de evidencias. NCNN FP32 a 640 fue la configuración seleccionada para Raspberry Pi por el equilibrio observado entre tiempo de inferencia y resultado esperado en la imagen de prueba. La evaluación de precisión con datos anotados y la medición del flujo en condiciones de despliegue quedan fuera del alcance de estos ensayos.
