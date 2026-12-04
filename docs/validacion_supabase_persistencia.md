# Validación experimental de Supabase y persistencia local de AnimalSense AI

Este documento reúne los resultados de cierre de la fase 5, con corte al 4 de diciembre de 2026. Se realizaron envíos explícitos a Supabase desde Windows y Raspberry Pi. La recuperación de la cola SQLite se evaluó por separado mediante servicios simulados.

## Configuración experimental y fuentes

| Parámetro | Windows | Raspberry Pi |
| --- | --- | --- |
| Plataforma | Windows 11 | Raspberry Pi 4 Model B de 8 GB con Raspberry Pi OS de 64 bits |
| Python | 3.12.10 | 3.13.5 |
| SDK de Supabase para Python | 2.34.1 | 2.34.1 |
| SQLite | — | 3.46.1 |
| Modelo | YOLO26n PyTorch | YOLO26n NCNN |
| Fuente del ensayo de integración | Video local | Cámara Reolink RLC-810A mediante RTSP |

Los informes JSON disponibles en `runs/` permitieron contrastar las pruebas de integración, diagnóstico, envío y seguridad de Windows, además de una simulación de la cola con un evento sintético. Las pruebas con cuatro eventos en SQLite, los ensayos de Raspberry Pi y el conteo final remoto se documentan a partir de los resultados confirmados por la usuaria. Los informes de Raspberry Pi no estaban disponibles en el entorno local de documentación y el conteo remoto no se volvió a consultar.

## 1. Infraestructura de almacenamiento

Supabase Authentication verifica la identidad de las cuentas de dispositivo y de revisor. PostgreSQL conserva los metadatos de los recursos y el historial de revisiones. Supabase Storage guarda las imágenes originales y anotadas.

| Tabla | Datos y relaciones |
| --- | --- |
| `dispositivos` | Identifica cada dispositivo de monitoreo, indica si está activo y lo vincula con su cuenta autorizada de Authentication. |
| `capturas` | Registra cada evidencia por UUID y dispositivo. Conserva el fotograma y el tramo cuando se conocen, los datos temporales, la señal de privacidad y las rutas de los objetos en Storage. |
| `eventos` | Registra apariciones confirmadas y cerradas. Cada evento pertenece a un dispositivo y puede referenciar una captura. Una clave foránea compuesta exige que ambos recursos pertenezcan al mismo dispositivo. Varios eventos pueden compartir una captura. |
| `revisiones` | Conserva el historial de confirmaciones, correcciones y falsos positivos. Cada revisión referencia un evento y la cuenta del revisor. Las predicciones originales permanecen en `eventos`. |

Las políticas de seguridad a nivel de fila (RLS) restringen el acceso en las cuatro tablas principales, en la tabla privada de revisores autorizados y, mediante políticas específicas, en `storage.objects`. Las políticas de la aplicación se basan en la identidad autenticada y en el estado activo de la cuenta autorizada.

| Rol | PostgreSQL | Storage |
| --- | --- | --- |
| Dispositivo activo | Consulta su propio dispositivo, eventos y capturas. Inserta eventos y capturas asociados a su dispositivo. | Lista, descarga y sube archivos en la carpeta de su dispositivo. La carga habilitada es la estándar, sin sobrescritura. |
| Revisor activo | Consulta los dispositivos, eventos, capturas y revisiones del proyecto. Puede insertar una revisión asociada a su propia identidad. | Consulta y descarga las evidencias autorizadas de todos los dispositivos registrados. |
| Anónimo | Sin acceso a las tablas de la aplicación. | Sin acceso a las evidencias privadas. |

El bucket `animal-captures` es privado y admite `image/png`, con un límite de 5 MB por archivo. El cliente aplica un máximo de 5 000 000 bytes y las políticas restringen las rutas a `dispositivo/uuid_hex/original.png` o `dispositivo/uuid_hex/anotada.png`. Las políticas de la aplicación no habilitan actualización ni eliminación de filas, ni sobrescritura o eliminación de objetos del bucket para los roles evaluados.

Las credenciales del dispositivo se obtienen de variables de entorno, separadas de los perfiles YAML. El cliente usa una clave publicable y autentica la cuenta del dispositivo. Mantiene los datos de sesión en memoria. El diagnóstico del revisor solicita sus credenciales de forma interactiva y oculta con `getpass`.

## 2. Validación y envío de recursos

El cliente confirma la vigencia de la sesión y verifica su identidad ante Authentication. Después consulta el inventario para comprobar que el dispositivo esté activo y asociado al usuario de la sesión. `probar_envio_supabase.py` admite informes de integración completos con cierre confirmado y distingue la simulación local del envío autorizado. Las evidencias visuales requieren autorización explícita.

1. El cliente valida los eventos confirmados y cerrados. Para cada captura verifica el UUID, el dispositivo, las referencias a archivos PNG y la correspondencia con el tramo y las observaciones del evento.
2. Antes de subir imágenes, exige una evaluación local de presencia humana explícitamente negativa y consistente con las detecciones. Una señal positiva, indeterminada o contradictoria bloquea la evidencia. Los eventos pueden conservarse sin imágenes. La ausencia de detección humana puede incluir falsos negativos y RLS controla el acceso a los objetos sin examinar sus píxeles.
3. Para una captura válida, el cliente confirma primero las imágenes en Storage mediante SHA-256. Si un objeto no existe, lo sube sin sobrescritura y lo descarga para verificar sus bytes. Después registra los metadatos de la captura y confirma el evento que la referencia. Los eventos sin evidencia se registran con la referencia nula.
4. Cada reenvío conserva el UUID original. El cliente compara las columnas enviadas según su tipo. Normaliza la representación de los UUID y de las fechas con zona horaria y delega a PostgreSQL la igualdad de los campos `double precision`. El resultado permite reutilizar coincidencias y detectar diferencias reales de contenido en filas u objetos.

Los errores recuperables dejan abierta la posibilidad de verificar el mismo recurso en un intento posterior. Los conflictos de contenido y los rechazos permanentes se registran por separado. Una carga puede completarse antes de que se confirme la fila correspondiente. La verificación de los objetos ya cargados permite retomar ese envío parcial sin reemplazar archivos ni descartar la referencia de la captura.

## 3. Resultados de Windows

El último diagnóstico de autenticación registró nueve comprobaciones exitosas, entre ellas la verificación de la sesión y del dispositivo activo y autorizado. Los dos ensayos de integración usaron el mismo material de video.

| Indicador | Eventos sin capturas | Eventos con capturas |
| --- | ---: | ---: |
| Fotogramas recibidos | 605 | 605 |
| Inferencias exitosas | 91 | 95 |
| Inferencias fallidas | 0 | 0 |
| FPS de inferencia | 4.46 | 4.68 |
| Eventos confirmados y cerrados | 4 | 3 |
| Aceptación automática | 3 | 3 |
| Revisión humana | 1 | 0 |
| Capturas guardadas | 0 | 3 |
| Errores de escritura de capturas | 0 | 0 |
| Tiempo promedio de guardado | No aplica | 53.97 ms |

En la primera inserción, la usuaria confirmó que los cuatro eventos quedaron almacenados, aunque el cliente reportó cuatro conflictos durante la verificación posterior. Se corrigió la comparación semántica y se consideraron las diferencias de representación de `double precision`, UUID y fechas. La causa exacta del falso conflicto original quedó sin confirmación directa. El reenvío confirmó los cuatro UUID como reutilizados y no agregó duplicados.

En la prueba con evidencias se revisaron visualmente seis imágenes PNG. La simulación validó tres eventos y tres capturas. El envío real confirmó las seis operaciones de registro de metadatos y eventos. El reenvío confirmó la reutilización de las tres capturas y los tres eventos. El total acumulado al terminar los ensayos de Windows fue de **7 eventos, 3 capturas, 6 imágenes y 0 revisiones**.

Los informes locales consultados incluyen `diagnostico_supabase_windows_prueba5.json`, `eventos_integracion_dos_perros_windows.json`, `eventos_integracion_capturas_windows.json` y los resultados de simulación, envío y reenvío de ambos lotes.

## 4. Validación funcional de seguridad

| Rol | Aprobadas | Fallidas | Pendientes | No concluyentes | Total |
| --- | ---: | ---: | ---: | ---: | ---: |
| Dispositivo | 14 | 0 | 4 | 1 | 19 |
| Revisor | 18 | 0 | 1 | 1 | 20 |
| Anónimo | 7 | 0 | 0 | 0 | 7 |
| **Total** | **39** | **0** | **5** | **2** | **46** |

El informe local `seguridad_todos.json` registra las 46 comprobaciones. Las cuatro pendientes del dispositivo requieren un segundo dispositivo con datos cuya existencia pueda verificarse. Cubren el aislamiento de la fila del dispositivo, la lectura de eventos ajenos, la lectura de capturas ajenas y la descarga de imágenes ajenas. Sigue pendiente verificar la inserción de una revisión por la cuenta de revisor mediante un evento sintético existente y autorización para conservar la revisión de prueba.

La eliminación de imágenes fue no concluyente para el dispositivo y el revisor. Ambos intentos utilizaron claves sintéticas sin un objeto existente y devolvieron una respuesta vacía. El diagnóstico documenta la cobertura alcanzada y deja abiertas esas comprobaciones.

## 5. Persistencia local y recuperación

La cola usa SQLite en `data/pendientes_envio/`. Conserva las operaciones antes de sincronizarlas y permite procesar lotes acotados fuera del flujo de inferencia. Sus estadísticas incluyen los recuentos por recurso y estado, los intentos, las dependencias pendientes, el tamaño de SQLite con sus archivos auxiliares y el espacio libre del volumen.

| Tabla local | Propósito |
| --- | --- |
| `recursos` | Guarda el UUID original, el dispositivo, los datos validados, la referencia a la captura, el estado y las fechas del intento y de la confirmación. Las evidencias se mantienen como rutas relativas y huellas. |
| `intentos` | Registra el inicio, el fin y el resultado de cada intento mediante códigos sanitizados. |
| `pausas` | Conserva la causa y la fecha de una suspensión por dispositivo, incluso después de reabrir la base. |

Una operación pasa de `pendiente` o `reintento` a `en_proceso` y termina en `sincronizado`, `reintento`, `conflicto` o `rechazado`. Las transacciones conservan la consistencia entre el recurso y su historial. Un bloqueo del sistema operativo admite un solo trabajador por base. Tras la salida del proceso, el siguiente trabajador puede recuperar un intento abandonado con el mismo UUID. El evento queda pendiente mientras su captura no se confirme, incluso si varios eventos comparten la evidencia. Los archivos se mantienen en su ubicación original y vuelven a verificarse antes del envío.

Ambos perfiles fijan tres reintentos adicionales con esperas de 10, 20 y 40 segundos. Si persiste un fallo recuperable, se programa otro ciclo después de 300 segundos con el límite predeterminado. Las credenciales inválidas y los fallos de autorización identificados por el trabajador suspenden los envíos del dispositivo hasta la reanudación explícita.

| Ensayo | Resultado | Fuente |
| --- | --- | --- |
| Pruebas controladas de desarrollo | 25 escenarios reportados como exitosos | Resultado de desarrollo comunicado |
| Desconexión e interrupción en Windows | Recuperación exitosa con una reutilización remota simulada | `cola_simulacion.json`, ensayo de un evento sintético |
| Importación y reapertura en Windows | Cuatro eventos importados, cuatro reinserciones locales sin cambios y cuatro registros conservados tras reabrir SQLite | Resultado confirmado por la usuaria |
| Recuperación en Raspberry Pi OS | Recuperación exitosa con una reutilización remota simulada | Resultado confirmado por la usuaria |

Los ensayos de la cola usaron servicios simulados. Los envíos reales se realizaron mediante el diagnóstico de envío explícito. La sincronización automática de la cola con Supabase real y su integración en `main.py` quedan pendientes.

## 6. Resultados de Raspberry Pi

La usuaria confirmó nueve comprobaciones exitosas de autenticación y conexión, la lectura de cinco eventos en una muestra limitada, la lectura de tres capturas y el cierre correcto de sesión. El primer envío usó `eventos_gato_60s.json`. El informe contenía un evento de gato sin captura que superó la simulación y el envío real.

En la prueba de evidencias históricas se rechazaron dos capturas por pertenecer a un identificador de dispositivo distinto del autorizado. También se rechazaron los tres eventos que dependían de ellas. Se conservaron los metadatos históricos y se generaron nuevas evidencias bajo el identificador autorizado.

El primer intento de generar evidencias nuevas recibió cero fotogramas y registró tres fallos de apertura RTSP. El proceso cerró cooperativamente. La comunicación con la cámara se recuperó después, sin que se estableciera la causa exacta de la indisponibilidad.

| Indicador | Segundo ensayo de nuevas capturas |
| --- | ---: |
| Duración solicitada | 60 s |
| Tiempo total | 62.076 s |
| Fotogramas recibidos | 525 |
| Inferencias exitosas | 89 |
| Inferencias fallidas | 0 |
| FPS de recepción | 9.415 |
| FPS de inferencia | 1.596 |
| Tiempo promedio de inferencia | 450.47 ms |
| Tiempo promedio después de la primera inferencia | 381.04 ms |
| Detecciones acumuladas de perro | 89 |
| Confianza promedio de las detecciones | 74.95 % |
| Fotogramas con presencia humana detectada | 0 |
| Eventos confirmados y cerrados | 1 |
| Eventos con aceptación automática | 1 |
| Capturas guardadas | 1 |
| Errores de escritura | 0 |
| Tiempo de guardado | 102.12 ms |
| Cierre cooperativo | Exitoso |
| Totales de fotogramas | Conciliados |

Se verificó el identificador autorizado. La usuaria revisó visualmente las imágenes original y anotada. El lote de un evento y una captura superó la simulación y el envío real confirmó ambas operaciones.

## 7. Inventario remoto al cierre

| Recurso | Total confirmado al 4 de diciembre de 2026 |
| --- | ---: |
| Eventos | 9 |
| Eventos con captura | 4 |
| Eventos sin captura | 5 |
| Capturas | 4 |
| Archivos PNG en Storage | 8 |
| Revisiones humanas | 0 |

Los totales proceden de la verificación mediante SQL reportada por la usuaria. Los eventos representan apariciones estimadas en pruebas experimentales. Las dos ejecuciones de Windows reutilizaron el mismo video, por lo que son ejecuciones sobre material compartido y carecen de independencia como observaciones de una población animal.

## 8. Incidencias y medidas adoptadas

| Incidencia | Resultado |
| --- | --- |
| Configuración incompleta o credenciales rechazadas | Los informes iniciales de Windows identificaron variables faltantes y, en intentos posteriores, credenciales inválidas. Tras corregir la configuración, el diagnóstico completó las nueve comprobaciones. |
| Diferencias de configuración entre equipos | Se conciliaron los valores locales de Windows y Raspberry Pi. Las variables necesarias se transfirieron mediante un canal SSH cifrado y se verificó la autenticación en Raspberry Pi. |
| Formato histórico de informes JSON | El formato anterior guardaba las listas de eventos y capturas en una estructura distinta y falló la validación. Se usó el informe completo de integración, con el cierre confirmado y los registros en el formato esperado. |
| Falsos conflictos posteriores a la inserción | Se corrigió la comparación por tipo de dato y el reenvío reutilizó las filas. La causa particular del primer conflicto quedó sin confirmar. |
| Identificador histórico incompatible | Se mantuvo el rechazo de capturas y eventos dependientes. Las nuevas evidencias se generaron con el dispositivo autorizado. |
| Indisponibilidad temporal de la cámara | El primer ensayo cerró cooperativamente tras tres fallos de apertura. Se repitió la adquisición después de recuperar la comunicación. La causa de la indisponibilidad quedó sin confirmar. |

## 9. Conclusiones y trabajo futuro

La fase 5 comprobó la autenticación del dispositivo, el almacenamiento de eventos con y sin evidencias y el envío de imágenes a un bucket privado. Los reenvíos de Windows confirmaron la reutilización de registros, y Raspberry Pi completó envíos reales de eventos y capturas. En un flujo experimental separado, la cola SQLite conservó y recuperó operaciones con servicios simulados.

- **Seguridad funcional.** Quedan por ejecutar las pruebas de aislamiento con múltiples dispositivos reales y de inserción de revisiones por el revisor. La eliminación de imágenes requiere un control con un objeto sintético existente para resolver los dos resultados no concluyentes.
- **Sincronización continua.** La fase 6 deberá integrar el trabajador en `main.py` y validar la recuperación de la cola con Supabase real después de una desconexión o un reinicio.
- **Almacenamiento local.** La capacidad de la microSD limita cuánto pueden crecer la cola, su historial y las imágenes. La medición del espacio está disponible y la política automática de retención queda por definir.
- **Privacidad y uso de los datos.** El detector puede omitir la presencia de personas. La revisión visual de las evidencias aporta un control adicional. Los datos experimentales deben distinguirse de los operativos al preparar conjuntos de revisión o indicadores.
- **Consulta y análisis.** Streamlit y Power BI quedan pendientes. El modelo de datos permite incorporar revisiones sin sobrescribir las predicciones originales y consultar por dispositivo, evento o período.
