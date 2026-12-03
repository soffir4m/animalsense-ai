-- Esquema inicial de AnimalSense AI para un proyecto Supabase con Auth.
-- Si ya existe alguna de estas tablas, la transacción falla sin alterar sus datos.
BEGIN;

-- DEVICE_ID es el identificador de inventario y el prefijo de los objetos en Storage.
CREATE TABLE public.dispositivos (
    id_dispositivo text PRIMARY KEY CHECK (id_dispositivo ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$'),
    nombre text NOT NULL CHECK (btrim(nombre) <> ''),
    ubicacion text CHECK (btrim(ubicacion) <> ''),
    activo boolean NOT NULL DEFAULT true,
    usuario_autorizado uuid UNIQUE REFERENCES auth.users (id) ON DELETE SET NULL,
    fecha_creacion timestamptz NOT NULL DEFAULT now() CHECK (isfinite(fecha_creacion))
);

-- Admitir solo capturas guardadas cuya evaluación humana sea explícitamente false.
-- El futuro cliente debe obtener esa señal de los metadatos de la captura.
-- En animal-captures, las claves siguen dispositivo/uuid_hex/archivo.png.
CREATE TABLE public.capturas (
    id_captura uuid PRIMARY KEY,
    id_dispositivo text NOT NULL REFERENCES public.dispositivos (id_dispositivo),
    fecha_observacion timestamptz,
    fecha_guardado timestamptz NOT NULL,
    numero_fotograma bigint CHECK (numero_fotograma > 0),
    tramo integer CHECK (tramo > 0),
    id_camara text CHECK (id_camara ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$'),
    ancho integer CHECK (ancho > 0),
    alto integer CHECK (alto > 0),
    ruta_original text,
    ruta_anotada text,
    -- Si se habilitan los recortes, sus claves usan recorte_1.png, recorte_2.png, etc.
    cantidad_recortes integer NOT NULL DEFAULT 0 CHECK (cantidad_recortes >= 0),
    presencia_humana_detectada boolean NOT NULL CHECK (presencia_humana_detectada IS FALSE),
    CONSTRAINT capturas_dispositivo_id_unicos UNIQUE (id_dispositivo, id_captura),
    CONSTRAINT capturas_fechas_validas CHECK (
        isfinite(fecha_guardado)
        AND (fecha_observacion IS NULL OR (isfinite(fecha_observacion) AND fecha_observacion <= fecha_guardado))
    ),
    CONSTRAINT capturas_dimensiones_completas CHECK ((ancho IS NULL) = (alto IS NULL)),
    CONSTRAINT capturas_evidencia_disponible CHECK (
        ruta_original IS NOT NULL OR ruta_anotada IS NOT NULL OR cantidad_recortes > 0
    ),
    CONSTRAINT capturas_claves_storage CHECK (
        (ruta_original IS NULL OR ruta_original = id_dispositivo || '/' || replace(id_captura::text, '-', '') || '/original.png')
        AND (ruta_anotada IS NULL OR ruta_anotada = id_dispositivo || '/' || replace(id_captura::text, '-', '') || '/anotada.png')
    )
);

-- Los UUID originales de Python identifican registros entre reintentos.
-- Los tramos se reinician por ejecución. El fin es la última observación del animal.
CREATE TABLE public.eventos (
    id_evento uuid PRIMARY KEY,
    id_dispositivo text NOT NULL REFERENCES public.dispositivos (id_dispositivo),
    id_fuente text NOT NULL CHECK (
        btrim(id_fuente) <> '' AND id_fuente !~ '[/:]' AND strpos(id_fuente, chr(92)) = 0
    ),
    tramo integer CHECK (tramo > 0),
    especie_predominante text NOT NULL CHECK (
        especie_predominante ~ '^[a-z][a-z0-9_]*$' AND especie_predominante NOT IN ('person', 'persona')
    ),
    categoria text NOT NULL CHECK (categoria IN ('principal', 'otra_especie')),
    fecha_inicio timestamptz,
    fecha_fin timestamptz,
    duracion_observada_segundos double precision NOT NULL CHECK (
        duracion_observada_segundos >= 0 AND duracion_observada_segundos < 'Infinity'::double precision
    ),
    cantidad_observaciones integer NOT NULL CHECK (cantidad_observaciones >= 2),
    confianza_promedio double precision NOT NULL CHECK (confianza_promedio BETWEEN 0 AND 1),
    confianza_maxima double precision NOT NULL CHECK (confianza_maxima BETWEEN 0 AND 1),
    estado_revision text NOT NULL CHECK (estado_revision IN ('aceptacion_automatica', 'revision_humana')),
    estado text NOT NULL CHECK (estado = 'cerrado'),
    confirmado boolean NOT NULL CHECK (confirmado IS TRUE),
    motivo_cierre text CHECK (motivo_cierre IN (
        'tolerancia_ausencia', 'desconexion', 'fin_video', 'detenida',
        'limite_duracion', 'limite_fotogramas', 'interrumpida', 'error'
    )),
    coincidencia_presencia_humana boolean,
    -- Conservar el código del último bloqueo y su fecha, aunque luego haya evidencia válida.
    ultimo_bloqueo_captura text CHECK (ultimo_bloqueo_captura IN (
        'omitida_por_presencia_humana', 'omitida_por_privacidad_indeterminada',
        'omitida_sin_animales', 'almacenamiento_desactivado'
    )),
    fecha_ultimo_bloqueo timestamptz,
    id_captura uuid,
    fecha_registro timestamptz NOT NULL DEFAULT now() CHECK (isfinite(fecha_registro)),
    CONSTRAINT eventos_captura_del_dispositivo FOREIGN KEY (id_dispositivo, id_captura)
        REFERENCES public.capturas (id_dispositivo, id_captura),
    CONSTRAINT eventos_fechas_validas CHECK (
        (fecha_inicio IS NULL OR isfinite(fecha_inicio))
        AND (fecha_fin IS NULL OR isfinite(fecha_fin))
        AND (fecha_inicio IS NULL OR fecha_fin IS NULL OR fecha_inicio <= fecha_fin)
        AND (fecha_ultimo_bloqueo IS NULL OR (ultimo_bloqueo_captura IS NOT NULL AND isfinite(fecha_ultimo_bloqueo)))
    ),
    -- El promedio calculado con floats puede exceder el máximo por redondeo.
    CONSTRAINT eventos_confianzas_coherentes CHECK (confianza_promedio <= confianza_maxima + 1e-12),
    CONSTRAINT eventos_revision_otras_especies CHECK (categoria = 'principal' OR estado_revision = 'revision_humana')
);

-- Cada revisión crea una fila independiente. El cliente conserva su UUID en los reintentos.
CREATE TABLE public.revisiones (
    id_revision uuid PRIMARY KEY,
    id_evento uuid NOT NULL REFERENCES public.eventos (id_evento),
    usuario_revisor uuid NOT NULL REFERENCES auth.users (id),
    especie_corregida text CHECK (btrim(especie_corregida) <> ''),
    resultado_validacion text NOT NULL CHECK (resultado_validacion IN ('confirmacion', 'correccion', 'falso_positivo')),
    observaciones text CHECK (btrim(observaciones) <> ''),
    fecha_revision timestamptz NOT NULL DEFAULT now() CHECK (isfinite(fecha_revision)),
    CONSTRAINT revisiones_especie_segun_resultado CHECK (
        (resultado_validacion = 'correccion') = (especie_corregida IS NOT NULL)
    )
);

CREATE INDEX capturas_dispositivo_fecha_idx ON public.capturas (id_dispositivo, fecha_observacion DESC NULLS LAST);
CREATE INDEX eventos_dispositivo_fecha_idx ON public.eventos (id_dispositivo, fecha_inicio DESC NULLS LAST);
CREATE INDEX eventos_especie_fecha_idx ON public.eventos (especie_predominante, fecha_inicio DESC NULLS LAST);
CREATE INDEX eventos_revision_fecha_idx ON public.eventos (estado_revision, fecha_inicio DESC NULLS LAST);
CREATE INDEX eventos_captura_idx ON public.eventos (id_captura, id_dispositivo) WHERE id_captura IS NOT NULL;
CREATE INDEX revisiones_evento_fecha_idx ON public.revisiones (id_evento, fecha_revision DESC);
CREATE INDEX revisiones_usuario_idx ON public.revisiones (usuario_revisor);

-- La siguiente etapa definirá permisos y políticas para dispositivos y revisores.
ALTER TABLE public.dispositivos ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.capturas ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.eventos ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.revisiones ENABLE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE public.dispositivos, public.capturas, public.eventos, public.revisiones
    FROM PUBLIC, anon, authenticated;

-- Si un rol conserva permisos sobre estas tablas por membresía, cancelar la migración.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_roles AS rol
        CROSS JOIN pg_class AS tabla
        CROSS JOIN LATERAL aclexplode(coalesce(tabla.relacl, acldefault('r', tabla.relowner))) AS permiso
        WHERE rol.rolname IN ('anon', 'authenticated')
          AND tabla.oid IN ('public.dispositivos'::regclass, 'public.capturas'::regclass,
                            'public.eventos'::regclass, 'public.revisiones'::regclass)
          AND CASE WHEN permiso.grantee = 0 THEN true ELSE pg_has_role(rol.oid, permiso.grantee, 'USAGE') END
    ) THEN
        RAISE EXCEPTION 'Existen permisos efectivos de anon o authenticated sobre las tablas de AnimalSense AI.';
    END IF;
END;
$$;

COMMIT;
